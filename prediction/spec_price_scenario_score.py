"""Smoke-test a frozen offline auxiliary model on explicit model-year fixtures."""

import argparse
import json
import math
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from prediction.spec_price_backtest import Comparables, assist_price
from prediction.spec_price_data import dump, read_catalog
from prediction.spec_price_scenarios import scenarios


def run(bundle, catalog, output, as_of):
    metadata = json.loads((bundle / "backtest.json").read_text())
    fields = metadata["spec_model"]["features"]
    categories = metadata["spec_model"]["categories"]
    multiplier = metadata["spec_model"].get("residual_multiplier", 1.0)
    version, profiles = read_catalog(catalog, supplement=True)
    parts = pd.read_csv(bundle / "references.csv.gz", parse_dates=["date"])
    baseline = lgb.Booster(model_file=str(bundle / "spec-model.txt"))
    reference = Comparables(parts)
    rows = []
    for case in scenarios():
        match = profiles.get((case["maker"], case["model"]), [])
        profile = match[0] if len(match) == 1 else None
        row = {"id": case["id"], "catalog_version": version, "estimateKrw": None,
               "specRegressionKrw": None, "effectiveComparables": 0.0}
        if profile and profile["weight"] and profile["drive"] != "unknown":
            features = {
                **profile, "age": max(0, as_of.year - case["manufacturedYear"]),
                "log_hours": math.log1p(case["operatingHours"]),
                "operating_hours": case["operatingHours"], "date": as_of,
                "model_identity": f"{case['maker']}::{case['model']}",
                "entity": "synthetic:" + case["id"], "spec_eligible": True,
            }
            frame = pd.DataFrame([features])[fields].copy()
            for col, values in categories.items():
                frame[col] = pd.Categorical(frame[col], categories=values)
            for col in frame.columns.difference(categories):
                frame[col] = pd.to_numeric(frame[col], errors="coerce")
            price_base = float(np.exp(baseline.predict(frame)[0]))
            case_row = next(pd.DataFrame([features]).itertuples(index=False))
            estimate, samples = assist_price(case_row, price_base, reference, multiplier)
            row.update(
                estimateKrw=round(estimate) if math.isfinite(estimate) else None,
                specRegressionKrw=round(price_base), effectiveComparables=round(samples, 2),
            )
        rows.append(row)
    dump(output, {"data_class": "synthetic_test_inputs", "asOf": as_of.date().isoformat(), "items": rows})
    print(json.dumps({"scenarios": len(rows), "withComparables": sum(row["estimateKrw"] is not None for row in rows)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--as-of", required=True, type=pd.Timestamp)
    args = parser.parse_args()
    run(args.bundle, args.catalog, args.output, args.as_of)
