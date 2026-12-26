"""Generate a single AI fixture batch for year/price smoke tests."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from prediction.spec_price_data import dump

ENDPOINT = "https://aiapi.mglee.dev/v1/chat/completions"
FIXTURES = [
    ("굴착기", "VOLVO", "EC300E", (2016, 2020, 2023), 7000),
    ("굴착기", "VOLVO", "EC480E", (2017, 2020, 2023), 7500),
    ("굴착기", "VOLVO", "EC550E", (2021, 2023, 2025), 3500),
    ("굴착기", "VOLVO", "ECR145E", (2017, 2020, 2023), 6500),
    ("굴착기", "CATERPILLAR", "330D", (2007, 2009, 2011), 11000),
    ("불도저", "CATERPILLAR", "D6H", (1987, 1989, 1990), 13000),
    ("불도저", "CATERPILLAR", "D9N", (1988, 1991, 1994), 14000),
    ("불도저", "CATERPILLAR", "D6R", (1997, 1999, 2001), 11500),
]
SYSTEM = (
    "Generate mock asking-price fixtures for an offline heavy equipment software test. "
    "The values are entirely fictional, never market evidence. Do not browse or cite any listing. "
    "Use hypothetical Korean used-equipment asking prices in integer KRW. For each item return "
    "{id,lowKrw,midKrw,highKrw}, with 1000000 <= lowKrw <= midKrw <= highKrw <= 10000000000. "
    "Maintain a plausible age curve within a model at fixed hours. "
    "Return only a JSON object with items containing all requested ids once. "
    "Include no seller data, explanation or source."
)


def scenarios():
    return [
        {"id": f"{maker}-{model}-{year}", "category": category, "maker": maker, "model": model,
         "manufacturedYear": year, "operatingHours": hours}
        for category, maker, model, years, hours in FIXTURES
        for year in years
    ]


def validate_prices(content, cases):
    content = re.sub(r"^\s*<think>[\s\S]*?</think>\s*", "", content, count=1).strip()
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content)
    items = json.loads(content)["items"]
    prices = {}
    for row in items:
        if not isinstance(row, dict) or set(row) != {"id", "lowKrw", "midKrw", "highKrw"}:
            raise ValueError("Unexpected fixture fields")
        values = [row[key] for key in ("lowKrw", "midKrw", "highKrw")]
        if any(type(value) is not int for value in values) or not 1_000_000 <= values[0] <= values[1] <= values[2] <= 10_000_000_000:
            raise ValueError("Invalid fictional KRW range")
        if row["id"] in prices:
            raise ValueError("Duplicate scenario id")
        prices[row["id"]] = row
    if prices.keys() != {case["id"] for case in cases}:
        raise ValueError("Fixture response and request IDs differ")
    return [{**case, **prices[case["id"]], "source": "ai_synthetic_fixture"} for case in cases]


def credential(env_file):
    if env_file:
        value = next((line.partition("=")[2] for line in env_file.read_text().splitlines() if line.startswith("OPENAI_API_KEY=")), "")
        return value.strip().strip("\"'")
    return os.environ.get("SCANNER_AI_API_KEY", "")


def generate_prices(cases, env_file, model):
    os.umask(0o077)
    key = credential(env_file)
    if not key or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", key):
        raise ValueError("No compatible AI API credential")
    payload = {
        "model": model, "reasoning_effort": "low", "stream": False,
        "messages": [{"role": "system", "content": SYSTEM},
                     {"role": "user", "content": json.dumps({"items": cases}, ensure_ascii=False)}],
    }
    # Send authentication via stdin so it never appears in the process arguments.
    with tempfile.TemporaryDirectory(prefix="scanner-scenario-") as directory:
        body = Path(directory) / "request.json"
        dump(body, payload)
        response = subprocess.run(
            ["curl", "--config", "-", "--silent", "--show-error", "--fail", "--max-time", "150",
             "--header", "Content-Type: application/json", "--data-binary", f"@{body}", ENDPOINT],
            input=f'header = "Authorization: Bearer {key}"\n', capture_output=True, text=True,
        )
    if response.returncode:
        raise RuntimeError(f"AI API failed (curl status {response.returncode})")
    result = json.loads(response.stdout)
    content = result["choices"][0]["message"]["content"]
    return validate_prices(content, cases)


def run(output, env_file, model):
    rows = generate_prices(scenarios(), env_file, model)
    dump(output, {"data_class": "synthetic_test_only", "provider": "aiapi.mglee.dev", "model": model,
                  "requests": 1, "items": rows})
    print(json.dumps({"scenarios": len(rows), "requests": 1, "model": model}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--credential-env-file", type=Path)
    parser.add_argument("--model", default="gpt-6.2-sol")
    args = parser.parse_args()
    run(args.output, args.credential_env_file, args.model)
