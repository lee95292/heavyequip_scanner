"""Expand one batch of AI model-year prices into reproducible synthetic fixtures."""

import argparse
import json
import math
import os
from pathlib import Path
import random

from prediction.spec_price_data import dump
from prediction.spec_price_scenarios import generate_prices

ROWS_PER_ANCHOR = 50
MODEL = "gpt-6.2-sol"
# Assumed years and hours for controlled tests, using exact catalog model names.
MODELS = (
    ("굴착기", "VOLVO", "EC300E", (2016, 2020, 2023), 7000),
    ("굴착기", "VOLVO", "EC480E", (2017, 2020, 2023), 7500),
    ("굴착기", "VOLVO", "EC550E", (2021, 2023, 2025), 3500),
    ("굴착기", "VOLVO", "ECR145E", (2017, 2020, 2023), 6500),
    ("굴착기", "VOLVO", "EC300", (2023, 2024, 2025), 3400),
    ("굴착기", "VOLVO", "ECR145", (2023, 2024, 2025), 2500),
    ("굴착기", "VOLVO", "EC400", (2023, 2024, 2025), 3500),
    ("굴착기", "VOLVO", "EWR150", (2020, 2022, 2024), 5000),
    ("굴착기", "CATERPILLAR", "330", (2019, 2022, 2024), 5000),
    ("굴착기", "CATERPILLAR", "330D", (2007, 2009, 2011), 11000),
    ("굴착기", "CATERPILLAR", "336D", (2008, 2010, 2012), 10500),
    ("굴착기", "KOBELCO", "SK75SR", (2019, 2021, 2023), 4500),
    ("불도저", "CATERPILLAR", "D3C", (1988, 1990, 1993), 9000),
    ("불도저", "CATERPILLAR", "D4", (2021, 2023, 2025), 3200),
    ("불도저", "CATERPILLAR", "D6H", (1987, 1989, 1990), 13000),
    ("불도저", "CATERPILLAR", "D6R", (1997, 1999, 2001), 11500),
    ("불도저", "CATERPILLAR", "D7H", (1988, 1991, 1994), 13500),
    ("불도저", "CATERPILLAR", "D8N", (1988, 1991, 1994), 15000),
    ("불도저", "CATERPILLAR", "D9N", (1988, 1991, 1994), 14000),
    ("불도저", "CATERPILLAR", "D10N", (1988, 1991, 1994), 16000),
)


def anchor_cases():
    return [
        {"id": f"{maker}-{model}-{year}", "category": category, "maker": maker, "model": model,
         "manufacturedYear": year, "operatingHours": hours, "priceAsOf": "2026-10-28"}
        for category, maker, model, years, hours in MODELS for year in years
    ]


def attach_anchors(prices):
    """Restore the compact price-range payload using its fixed scenario order."""
    cases = anchor_cases()
    if len(prices) != len(cases):
        raise ValueError("Expected one price range per input anchor")
    result = []
    for case, amounts in zip(cases, prices, strict=True):
        if len(amounts) != 3 or any(type(amount) is not int for amount in amounts):
            raise ValueError("Prices must be integer KRW triples")
        low, mid, high = amounts
        if not 1_000_000 <= low <= mid <= high <= 10_000_000_000:
            raise ValueError("Invalid anchor price range")
        result.append({**case, "lowKrw": low, "midKrw": mid, "highKrw": high})
    return result


def expand(anchors):
    rng = random.Random(20261227)
    for case in anchors:
        span = min(3675, int(case["operatingHours"] * .8))
        for index in range(ROWS_PER_ANCHOR):
            offset = round((index * 2 / (ROWS_PER_ANCHOR - 1) - 1) * span)
            hours = case["operatingHours"] + offset
            # Price bands come from the AI. Hours adjustment and within-band noise are scenario assumptions.
            price = rng.triangular(case["lowKrw"], case["highKrw"], case["midKrw"]) * math.exp(-.000025 * offset)
            yield {
                "source": "ai_synthetic_fixture", "anchor_id": case["id"], "id": f"{case['id']}-{index:02d}",
                "category": case["category"], "maker": case["maker"], "model": case["model"],
                "manufacturedYear": case["manufacturedYear"], "operatingHours": hours if index % 10 != 0 else None,
                "priceAsOf": case["priceAsOf"], "askingPriceKrw": max(1_000_000, round(price / 100_000) * 100_000),
            }


def run(output, env_file, model):
    os.umask(0o077)
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    prices = generate_prices(anchor_cases(), env_file, model)
    ranges = [[p["lowKrw"], p["midKrw"], p["highKrw"]] for p in prices]
    anchors = attach_anchors(ranges)
    fixtures = list(expand(anchors))
    assert len(fixtures) == 3000 and len({row["id"] for row in fixtures}) == 3000
    dump(output / "ai-anchors.json", {"model": model, "provider": "aiapi.mglee.dev", "requests": 1, "items": anchors})
    (output / "anchor-ranges.json").write_text(json.dumps(ranges, separators=(",", ":")) + "\n")
    with (output / "ai-cv-3000.jsonl").open("w", encoding="utf-8") as handle:
        for row in fixtures:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(json.dumps({"anchors": len(anchors), "synthetic_rows": len(fixtures), "requests": 1}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--credential-env-file", type=Path)
    parser.add_argument("--model", default=MODEL)
    args = parser.parse_args()
    run(args.output, args.credential_env_file, args.model)
