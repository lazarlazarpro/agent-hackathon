"""
Job application agent.

Pipeline:
  1. Pull live job postings from Greenhouse boards (companies in TARGET_COMPANIES).
  2. Filter by user criteria (location, keywords).
  3. Use Claude (via TokenRouter) to score fit and draft a personalized cover letter.
  4. Print a ranked report of best matches with drafts.
  5. Optional: submit (DRY-RUN by default — actual submission requires --submit + --confirm).

Anti-spam guardrails:
  - DAILY_SUBMIT_CAP per run.
  - PER_COMPANY_CAP — never more than N applications to one company per day.
  - Sleeps between submissions.
  - Skips if cover letter looks generic (too short, no company-specific token).
"""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

# ---------------------------------------------------------------- config
USER_PROFILE_PATH = Path(__file__).parent / "profile.json"
COMPANIES_PATH = Path(__file__).parent / "companies.json"


def _load_companies() -> list[str]:
    return json.loads(COMPANIES_PATH.read_text())["companies"]


TARGET_COMPANIES = _load_companies()

# Anti-spam / safety.
DAILY_SUBMIT_CAP = 5
PER_COMPANY_CAP = 1
SLEEP_BETWEEN_SUBMITS_SEC = 10
MIN_COVER_LEN = 400  # chars

# Pre-filter: how many jobs to send to LLM (cost guard).
PREFILTER_LIMIT = 30


# ---------------------------------------------------------------- types
@dataclass
class Job:
    company: str
    job_id: int
    title: str
    location: str
    url: str
    updated_at: str


@dataclass
class ScoredJob:
    job: Job
    score: int  # 1-10 fit
    rationale: str
    cover_letter: str


# ---------------------------------------------------------------- io
def load_profile() -> dict:
    if not USER_PROFILE_PATH.exists():
        # Bootstrap a profile file the user can edit.
        sample = {
            "name": "Lazar Pejic",
            "email": "pejiclazar95@gmail.com",
            "summary": "Software engineer with 6 years of backend + infra experience. Recently shipped agentic systems on TokenRouter / Anthropic stack.",
            "wants": [
                "remote-first or EU-based roles",
                "backend / platform / infra / agent-related",
                "Series B+ companies, $150k+",
            ],
            "must_avoid": ["pure frontend", "consulting", "junior roles"],
            "skills": ["Python", "Go", "Postgres", "Kafka", "AWS", "agent infra"],
        }
        USER_PROFILE_PATH.write_text(json.dumps(sample, indent=2))
        print(f"Bootstrapped {USER_PROFILE_PATH} — edit it and re-run.")
    return json.loads(USER_PROFILE_PATH.read_text())


def make_llm() -> OpenAI:
    return OpenAI(
        api_key=os.environ["TOKENROUTER_API_KEY"],
        base_url=os.environ.get("TOKENROUTER_BASE_URL", "https://api.tokenrouter.com/v1"),
    )


def get_model() -> str:
    return os.environ.get("TOKENROUTER_MODEL", "anthropic/claude-opus-4.7")


# ---------------------------------------------------------------- scrape
def fetch_company_jobs(company: str) -> list[Job]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{company}/jobs"
    try:
        r = httpx.get(url, timeout=10)
        if r.status_code != 200:
            return []
    except httpx.HTTPError:
        return []

    jobs = []
    for j in r.json().get("jobs", []):
        jobs.append(
            Job(
                company=company,
                job_id=j["id"],
                title=j["title"],
                location=j.get("location", {}).get("name", ""),
                url=j["absolute_url"],
                updated_at=j.get("updated_at", ""),
            )
        )
    return jobs


def fetch_all_jobs_parallel(companies: list[str]) -> list[Job]:
    out: list[Job] = []
    skipped = 0
    with ThreadPoolExecutor(max_workers=15) as pool:
        futures = {pool.submit(fetch_company_jobs, c): c for c in companies}
        for fut in as_completed(futures):
            jobs = fut.result()
            if jobs:
                out.extend(jobs)
            else:
                skipped += 1
    if skipped:
        print(f"  ({skipped} boards unreachable / not on Greenhouse, skipped)")
    return out


def fetch_job_detail(company: str, job_id: int) -> str:
    """Returns the job description (HTML stripped). Returns '' on failure."""
    url = f"https://boards-api.greenhouse.io/v1/boards/{company}/jobs/{job_id}"
    for attempt in range(2):
        try:
            r = httpx.get(url, timeout=15)
            if r.status_code != 200:
                return ""
            content = r.json().get("content", "")
            import re
            text = re.sub(r"<[^>]+>", " ", content)
            text = re.sub(r"\s+", " ", text).strip()
            return text[:6000]
        except httpx.HTTPError:
            if attempt == 0:
                time.sleep(1)
                continue
            return ""
    return ""


# ---------------------------------------------------------------- query parser
QUERY_PARSE_PROMPT = """Parse a freeform job search query into structured filters.

Query: "{query}"

Return JSON only, in this exact shape:
{{
  "title_keywords": ["list", "of", "lowercase", "title", "keywords", "that", "must", "appear", "in", "or", "near"],
  "location_keywords": ["list", "of", "acceptable", "lowercase", "location", "substrings"],
  "seniority": "<one of: any | junior | mid | senior | staff | exec>",
  "summary": "<one-line restatement of intent>"
}}

Examples:
  "remote backend python staff" → {{"title_keywords":["backend","engineer","python"],"location_keywords":["remote"],"seniority":"staff","summary":"Remote staff backend engineer roles, Python preferred"}}
  "AI/ML engineer in EU" → {{"title_keywords":["ai","ml","machine learning","engineer"],"location_keywords":["europe","berlin","london","amsterdam","paris","remote eu"],"seniority":"any","summary":"AI/ML engineering roles in Europe"}}
"""


def parse_query(client: OpenAI, model: str, query: str) -> dict:
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": QUERY_PARSE_PROMPT.format(query=query)}],
        response_format={"type": "json_object"},
    )
    return json.loads(resp.choices[0].message.content)


def cheap_match(job: Job, filters: dict) -> bool:
    """Cheap string-level pre-filter before sending to LLM."""
    title_l = job.title.lower()
    loc_l = job.location.lower()
    title_hit = any(k.lower() in title_l for k in filters.get("title_keywords", []))
    locs = filters.get("location_keywords") or []
    location_hit = (not locs) or any(loc.lower() in loc_l for loc in locs)
    return title_hit and location_hit


# ---------------------------------------------------------------- scoring + drafting
SCORE_PROMPT = """You are filtering job postings for a candidate against their search intent.

Candidate profile:
{profile}

Search intent: "{query}"

Job posting:
- Company: {company}
- Title: {title}
- Location: {location}
- Description (truncated): {description}

Return JSON only, no prose, in this exact shape:
{{
  "score": <int 1-10, how strong the fit is given the search intent AND profile>,
  "rationale": "<one sentence>",
  "cover_letter": "<300-500 word personalized cover letter, addressed to the hiring team, referencing 1-2 specific things from the job description and the candidate's matching skills. NO generic platitudes.>"
}}
"""


def score_job(client: OpenAI, model: str, profile: dict, query: str, job: Job, description: str) -> ScoredJob | None:
    prompt = SCORE_PROMPT.format(
        profile=json.dumps(profile, indent=2),
        query=query,
        company=job.company,
        title=job.title,
        location=job.location,
        description=description,
    )
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
        )
        data = json.loads(resp.choices[0].message.content)
        return ScoredJob(
            job=job,
            score=int(data["score"]),
            rationale=data["rationale"],
            cover_letter=data["cover_letter"],
        )
    except Exception as e:
        print(f"  [!] LLM score failed for {job.company}/{job.job_id}: {e}")
        return None


# ---------------------------------------------------------------- safety
def is_quality_cover(scored: ScoredJob) -> bool:
    cl = scored.cover_letter
    if len(cl) < MIN_COVER_LEN:
        return False
    # Cover letter must mention the company name — proxy for "actually personalized".
    if scored.job.company.lower() not in cl.lower():
        return False
    return True


# ---------------------------------------------------------------- submit
def submit_application(scored: ScoredJob, profile: dict) -> dict:
    """
    Submit via Greenhouse application endpoint.
    NOTE: requires CV file at profile['resume_path']. Many boards have additional
    required custom fields — if so, this returns an error and you must apply manually.
    """
    job = scored.job
    url = f"https://boards-api.greenhouse.io/v1/boards/{job.company}/jobs/{job.job_id}"
    # Fetch the form schema to know required fields.
    r = httpx.get(url, timeout=20)
    r.raise_for_status()
    job_data = r.json()

    if not profile.get("resume_path"):
        return {"ok": False, "error": "No resume_path in profile.json"}

    submit_url = f"https://boards-api.greenhouse.io/v1/boards/{job.company}/jobs/{job.job_id}/applications"
    files = {"resume": open(profile["resume_path"], "rb")}
    data = {
        "first_name": profile["name"].split()[0],
        "last_name": profile["name"].split()[-1],
        "email": profile["email"],
        "cover_letter_text": scored.cover_letter,
    }
    try:
        r = httpx.post(submit_url, data=data, files=files, timeout=30)
        return {"ok": r.status_code in (200, 201), "status": r.status_code, "body": r.text[:500]}
    except httpx.HTTPError as e:
        return {"ok": False, "error": str(e)}


# ---------------------------------------------------------------- driver
def run(query: str, *, submit: bool = False, confirm: bool = False) -> None:
    profile = load_profile()
    client = make_llm()
    model = get_model()

    print(f"\nSearch: {query!r}")
    print(f"\n[1/5] Parsing query into filters…")
    filters = parse_query(client, model, query)
    print(f"  → {filters['summary']}")
    print(f"  title keywords: {filters['title_keywords']}")
    print(f"  locations: {filters['location_keywords']}")

    print(f"\n[2/5] Scanning {len(TARGET_COMPANIES)} Greenhouse boards in parallel…")
    all_jobs = fetch_all_jobs_parallel(TARGET_COMPANIES)
    print(f"  → {len(all_jobs)} total open postings")

    print(f"\n[3/5] Cheap pre-filter (string match)…")
    matched = [j for j in all_jobs if cheap_match(j, filters)]
    print(f"  → {len(matched)} pass pre-filter")

    if not matched:
        print("Nothing to score. Try a broader query.")
        return

    matched = matched[:PREFILTER_LIMIT]

    print(f"\n[4/5] Scoring + drafting cover letters with {model} (top {len(matched)}) in parallel…")
    def _score_one(j: Job) -> ScoredJob | None:
        desc = fetch_job_detail(j.company, j.job_id)
        return score_job(client, model, profile, query, j, desc)

    scored: list[ScoredJob] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for s in pool.map(_score_one, matched):
            if s:
                scored.append(s)
                print(f"  · [{s.score}/10] {s.job.company}: {s.job.title}")

    scored.sort(key=lambda s: s.score, reverse=True)

    print(f"\n[5/5] Ranked report:\n")
    for s in scored:
        print(f"  [{s.score}/10] {s.job.company} — {s.job.title}")
        print(f"        {s.job.location}")
        print(f"        {s.job.url}")
        print(f"        Why: {s.rationale}")
        print(f"        Cover ({len(s.cover_letter)} chars): {s.cover_letter[:140]}…")
        print()

    if not submit:
        print("DRY RUN — no applications submitted. Re-run with --submit --confirm to send.")
        return

    if not confirm:
        print("Refusing to submit without explicit --confirm flag (safety).")
        return

    # Anti-spam gates.
    submitted = 0
    per_company: dict[str, int] = {}
    print("\n[SUBMIT] Sending applications with safety throttle…")
    for s in scored:
        if submitted >= DAILY_SUBMIT_CAP:
            print(f"  Daily cap ({DAILY_SUBMIT_CAP}) reached, stopping.")
            break
        if per_company.get(s.job.company, 0) >= PER_COMPANY_CAP:
            print(f"  · {s.job.company} — per-company cap reached, skipping.")
            continue
        if not is_quality_cover(s):
            print(f"  · {s.job.company} {s.job.title} — cover letter failed quality check, skipping.")
            continue
        if s.score < 7:
            print(f"  · {s.job.company} {s.job.title} — score {s.score} below threshold, skipping.")
            continue

        print(f"  → submitting to {s.job.company} {s.job.title}…")
        result = submit_application(s, profile)
        print(f"     {result}")

        per_company[s.job.company] = per_company.get(s.job.company, 0) + 1
        if result.get("ok"):
            submitted += 1
            time.sleep(SLEEP_BETWEEN_SUBMITS_SEC)

    print(f"\nDone. Submitted: {submitted}")


if __name__ == "__main__":
    import sys
    args = sys.argv[1:]
    flags = {a for a in args if a.startswith("--")}
    positional = [a for a in args if not a.startswith("--")]
    if positional:
        query = " ".join(positional)
    else:
        try:
            query = input("Job search query (e.g. 'remote staff backend python'): ").strip()
        except EOFError:
            query = ""
    if not query:
        print("No query provided. Example: python job_agent.py 'remote AI engineer Series B+'")
        sys.exit(1)
    run(query, submit="--submit" in flags, confirm="--confirm" in flags)
