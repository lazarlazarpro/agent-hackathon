import json
from pathlib import Path
from openai import OpenAI


def load_config() -> dict:
    config_path = Path(__file__).parent / "config.json"
    with open(config_path) as f:
        return json.load(f)


def make_client(cfg: dict) -> OpenAI:
    tr = cfg["tokenrouter"]
    return OpenAI(api_key=tr["api_key"], base_url=tr["base_url"])


def chat(client: OpenAI, model: str, prompt: str) -> str:
    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
    )
    return response.choices[0].message.content


def main() -> None:
    cfg = load_config()
    client = make_client(cfg)
    model = cfg["tokenrouter"]["default_model"]

    answer = chat(client, model, "Reci mi jednom rečenicom šta je TokenRouter.")
    print(answer)


if __name__ == "__main__":
    main()
