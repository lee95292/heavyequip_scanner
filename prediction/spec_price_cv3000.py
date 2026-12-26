"""Compare 3,000 actual out-of-fold listings and 3,000 AI fixtures to a fixed holdout."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path

import numpy as np
import pandas as pd

from prediction.spec_price_backtest import (
    CORE, OPTIONAL, clean_fit, group_masks, predict_partition, read_observations, sliced_metrics,
)
from prediction.spec_price_data import dump, read_catalog, series_key
from prediction.spec_price_large_fixtures import attach_anchors, expand

FOLDS = 5
SAMPLE_SIZE = 3000


def evaluation_cohort(development):
    # Explicitly retain actual dozers on the latest observed dozer day, where the existing
    # data otherwise vanishes from a recent 3,000-row window. Prices play no role in selection.
    first = development.drop_duplicates("entity", keep="first")
    dozers = development[development["category"] == "dozer"]
    latest_dozer_day = dozers["date"].max()
    dozer_test = first[(first["category"] == "dozer") & (first["date"] == latest_dozer_day)]
    excavators = first[first["category"] == "excavator"].tail(SAMPLE_SIZE - len(dozer_test))
    cohort = pd.concat([dozer_test, excavators]).sort_values(["date", "source_id"], kind="stable")
    if len(cohort) != SAMPLE_SIZE or not cohort["entity"].is_unique:
        raise ValueError("Insufficient independent observations for the requested validation size")
    return cohort


def forward_windows(cohort):
    starts = sorted({cohort.iloc[(len(cohort) * i) // FOLDS]["date"] for i in range(FOLDS)})
    if len(starts) != FOLDS:
        raise ValueError("Insufficient distinct dates for five forward validation windows")
    return zip(starts, [*starts[1:], pd.Timestamp.max], strict=True)


def by_series(train, test, config, manifest, multiplier):
    outputs = []
    fold_counts = []
    for held in group_masks(test, FOLDS):
        partition = test[test["series"].isin(held)]
        history = train[~train["series"].isin(held)]
        prediction = predict_partition(history, partition, config, manifest, cold=True, multiplier=multiplier)
        assert prediction["prior_count"].eq(0).all()
        outputs.append(prediction)
        fold_counts.append({"test_rows": len(prediction), "test_series": len(held), "training_rows": len(history)})
    result = pd.concat(outputs, ignore_index=True)
    assert len(result) == len(test) and result["source_id"].is_unique
    return result, fold_counts


def rolling_cv(development, cohort, config, manifest, multiplier):
    temporal = []
    masked = []
    windows = []
    for number, (first_day, next_day) in enumerate(forward_windows(cohort), start=1):
        test = cohort[(cohort["date"] >= first_day) & (cohort["date"] < next_day)]
        past = clean_fit(development[development["date"] < first_day])
        assert set(past["entity"]).isdisjoint(test["entity"])
        natural = predict_partition(past, test, config, manifest, multiplier=multiplier)
        cold, folds = by_series(past, test, config, manifest, multiplier)
        temporal.append(natural.assign(window=number))
        masked.append(cold.assign(window=number))
        windows.append({
            "window": number, "begin": str(first_day.date()), "end": str(test["date"].max().date()),
            "training": len(past), "validation": len(test), "spec_eligible": int(test["spec_eligible"].sum()),
            "dozer": int(test["category"].eq("dozer").sum()), "series_folds": folds,
        })
        print(json.dumps(windows[-1], ensure_ascii=False), flush=True)
    natural, cold = pd.concat(temporal, ignore_index=True), pd.concat(masked, ignore_index=True)
    for outcome in (natural, cold):
        assert len(outcome) == SAMPLE_SIZE and outcome["source_id"].is_unique
    return natural, cold, windows


def synthetic_frame(anchor_ranges, catalog, cutoff):
    _, profiles = read_catalog(catalog, supplement=True)
    anchors = attach_anchors(json.loads(anchor_ranges.read_text()))
    mapped = {}
    outputs = []
    for record in expand(anchors):
        maker, model = record["maker"], record["model"]
        group = "excavator" if record["category"] == "굴착기" else "dozer"
        key = (maker, model)
        if key not in mapped:
            options = [row for row in profiles.get(key, []) if row["category"] == group]
            matched = options[0] if len(options) == 1 else {}
            features = {name: matched.get(name) for name in CORE + OPTIONAL}
            drive = matched.get("drive", "unknown")
            valid = drive != "unknown" and features["weight"] is not None and any(features[x] is not None for x in CORE[1:])
            mapped[key] = {
                "category": group, "maker": maker, "model_identity": f"{maker}::{model}",
                "series": series_key(maker, model, group), "drive": drive, "lgp": int("LGP" in model),
                "weight_basis": matched.get("weight_basis"), "spec_eligible": bool(valid), **features,
            }
        year = record["manufacturedYear"]
        outputs.append({
            "source_id": record["id"], "entity": "synthetic:" + record["id"],
            "date": cutoff, "manufactured_year": year, "age": max(0, cutoff.year - year),
            "operating_hours": record["operatingHours"], "price_krw": record["askingPriceKrw"],
            **mapped[key],
        })
    frame = pd.DataFrame(outputs)
    assert len(frame) == SAMPLE_SIZE and frame["entity"].is_unique
    for column in ("operating_hours", *CORE, *OPTIONAL):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame["log_hours"] = np.log1p(frame["operating_hours"])
    return frame


def summarized(rows, radius):
    sizes = rows["prior_count"]
    subsets = {
        "all": rows,
        "mapped": rows[rows["spec_eligible"]],
        "unseen": rows[sizes.eq(0)],
        "sparse_1_9": rows[sizes.between(1, 9)],
        **{kind: group for kind, group in rows.groupby("category")},
    }
    return {kind: sliced_metrics(subset, radius) for kind, subset in subsets.items()}


def run(observations_path, bundle, primary_manifest, catalog, anchors, output):
    os.umask(0o077)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    previous = json.loads((bundle / "backtest.json").read_text())
    if sha256(observations_path.read_bytes()).hexdigest() != previous["source_sha256"]:
        raise ValueError("Observation artifact differs from the earlier holdout run")
    manifest = json.loads(primary_manifest.read_text())
    if sha256(primary_manifest.read_bytes()).hexdigest() != previous["primary_manifest_sha256"]:
        raise ValueError("Primary model settings changed")
    cutoff = pd.Timestamp(previous["observations"]["holdout_start"])
    config = previous["spec_model"]["config"]
    multiplier = previous["spec_model"]["residual_multiplier"]
    radius = previous["evaluation"]["held_series"]["all"]["interval_90_target"]["radius_log"]
    observations = read_observations(observations_path)
    development = observations[observations["date"] < cutoff]
    fixed_natural = pd.read_csv(bundle / "natural-rows.csv.gz")
    fixed_cold = pd.read_csv(bundle / "held-series-rows.csv.gz")
    actual_cohort = evaluation_cohort(development)
    assert len(fixed_natural) == len(fixed_cold) == previous["observations"]["holdout"]
    assert set(fixed_natural["source_id"]) == set(fixed_cold["source_id"])
    assert set(fixed_natural["source_id"]).isdisjoint(actual_cohort["source_id"])
    holdout_entities = observations.loc[observations["source_id"].isin(fixed_natural["source_id"]), "entity"]
    assert set(holdout_entities).isdisjoint(actual_cohort["entity"])
    actual, actual_cold, temporal_windows = rolling_cv(development, actual_cohort, config, manifest, multiplier)
    real_train = clean_fit(development)
    synthetic = synthetic_frame(anchors, catalog, cutoff)
    ai_conditional = predict_partition(real_train, synthetic, config, manifest, multiplier=multiplier)
    ai_cold, synthetic_folds = by_series(real_train, synthetic, config, manifest, multiplier)
    result_sets = {
        "actual_validation": (actual, actual_cold),
        "synthetic_validation": (ai_conditional, ai_cold),
        "fixed_actual_test": (fixed_natural, fixed_cold),
    }
    for label, (natural, cold) in result_sets.items():
        if label != "fixed_actual_test":
            natural.to_csv(output / f"{label}-natural.csv.gz", index=False)
            cold.to_csv(output / f"{label}-series-held-out.csv.gz", index=False)
    metrics = {
        "holdout_start": str(cutoff.date()), "holdout_end": previous["observations"]["holdout_end"],
        "config": config, "multiplier": multiplier, "synthetic_rows_in_training": 0,
        "synthetic_anchor_count": synthetic["source_id"].str.rsplit("-", n=1).str[0].nunique(),
        "actual_cv_start": str(actual_cohort["date"].min().date()), "actual_cv_end": str(actual_cohort["date"].max().date()),
        "actual_cv_windows": temporal_windows, "synthetic_series_folds": synthetic_folds,
        "metrics": {label: {"natural": summarized(natural, radius), "held_series": summarized(cold, radius)}
                    for label, (natural, cold) in result_sets.items()},
    }
    metrics["synthetic_anchor_count"] = int(metrics["synthetic_anchor_count"])
    dump(output / "comparison.json", metrics)
    for label, data in metrics["metrics"].items():
        for mode, slices in data.items():
            v = slices["all"]
            print(json.dumps({
                "dataset": label, "mode": mode, "spec_eligible": v["spec_eligible_rows"],
                "primary": v["primary"], "hybrid": v["hybrid"], "assist": v["tuned_assist"],
            }), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=Path)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("primary_manifest", type=Path)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("anchors", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    run(args.observations, args.bundle, args.primary_manifest, args.catalog, args.anchors, args.output)
