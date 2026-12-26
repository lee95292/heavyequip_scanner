"""Backtest a specification-based peer transfer on the frozen real-listing holdout."""

import argparse
from collections import Counter
import json
import math
import os
from pathlib import Path

import numpy as np
import pandas as pd

from prediction.spec_price_backtest import after_cutoff, boundary, clean_fit, group_masks, price_metrics, read_observations
from prediction.spec_price_data import digest, dump
from prediction.spec_price_transfer import PROFILES, TransferEstimator, enrich

ESTIMATES = ["primary_refit", "previous_assist", "previous_hybrid", "peer_unadjusted", "peer_transfer", "new_hybrid", "coverage_hybrid", "peer_full_age"]


def calibrated_predictions(rows, strength, *, retain_previous=False):
    # Calibrate the age correction on earlier data using only pairs with an anchor.
    result = rows.copy()
    unadjusted = result["peer_unadjusted"]
    full = result["peer_transfer"]
    result["peer_full_age"] = full
    result["peer_transfer"] = np.exp(np.log(unadjusted) + strength * np.log(full / unadjusted))
    active = result["peer_transfer"].notna() & result["primary_share"].lt(1.)
    transfer_only = active & result["primary_share"].eq(0.)
    shared = active & ~transfer_only
    result["new_hybrid"] = result["primary_refit"]
    result.loc[transfer_only, "new_hybrid"] = result.loc[transfer_only, "peer_transfer"]
    share = result.loc[shared, "primary_share"]
    result.loc[shared, "new_hybrid"] = np.exp(
        share * np.log(result.loc[shared, "primary_refit"])
        + (1. - share) * np.log(result.loc[shared, "peer_transfer"])
    )
    if retain_previous:
        # Extend the existing auxiliary policy only where it had no comparable evidence.
        result["coverage_hybrid"] = result["previous_hybrid"].where(result["previous_assist"].notna(), result["new_hybrid"])
    return result


def validation_strength(development, manifest, folds):
    edges = sorted({boundary(development, fraction) for fraction in (.50, .65, .80)})
    end = development["date"].max() + pd.Timedelta(days=1)
    chronological, family_held = [], []
    for cutoff, stop in zip(edges, [*edges[1:], end], strict=True):
        earlier = development[development["date"] < cutoff]
        future = after_cutoff(development[development["date"] < stop], cutoff, earlier)
        if future.empty:
            continue
        fit = clean_fit(earlier)
        chronological.append(TransferEstimator(fit, manifest).predict(future))
    cutoff = edges[-1]
    earlier = development[development["date"] < cutoff]
    future = after_cutoff(development, cutoff, earlier)
    for series in group_masks(future, folds):
        fit = clean_fit(earlier[~earlier["series"].isin(series)])
        target = future[future["series"].isin(series)]
        assert set(fit["series"]).isdisjoint(target["series"])
        family_held.append(TransferEstimator(fit, manifest).predict(target))
    details = {}
    for label, partitions in (("natural", chronological), ("held_series", family_held)):
        rows = pd.concat(partitions, ignore_index=True)
        comparable = rows["peer_transfer"].notna() & (
            (rows["peer_transfer"] / rows["peer_unadjusted"] - 1.).abs().gt(.01)
        )
        used = rows.loc[comparable]
        strengths = (0., .25, .50, .75, 1.)
        scores = {}
        for strength in strengths:
            results = calibrated_predictions(used, strength)
            # Take the mean of model-specific errors so popular models cannot set the attenuation alone.
            values = metrics(results, "peer_transfer")
            scores[strength] = values
        picked = min(strengths, key=lambda strength: scores[strength].get("macro_mae_krw", math.inf)) if len(used) >= 20 else .5
        details[label] = {"strength": picked, "rows": len(used), "total": len(rows), "scores": {str(k): v for k,v in scores.items()}}
    return details


def metrics(rows, column):
    actual = rows["actual"].to_numpy()
    values = rows[column].to_numpy()
    result = price_metrics(actual, values, rows["model_identity"].to_numpy())
    available = np.isfinite(values)
    if available.any():
        ape = np.abs(values[available] / actual[available] - 1.)
        result.update(within_10=float((ape <= .10).mean()), within_20=float((ape <= .20).mean()))
    return result


def comparisons(rows):
    report = {key: metrics(rows, key) for key in ESTIMATES}
    for left, right in (("primary_refit", "new_hybrid"), ("previous_hybrid", "new_hybrid"),
                        ("primary_refit", "peer_transfer"), ("previous_assist", "peer_transfer"),
                        ("previous_hybrid", "coverage_hybrid"),
                        ("peer_unadjusted", "peer_transfer")):
        common = rows.loc[rows[left].notna() & rows[right].notna()]
        report[f"paired_{left}_{right}"] = {name: metrics(common, name) for name in (left, right)}
    used = rows["peer_transfer"].notna() & rows["primary_share"].lt(1)
    affected = rows[used & rows["primary_refit"].notna()]
    report["peer_used"] = int(used.sum())
    report["peer_used_paired"] = {key: metrics(affected, key) for key in ("primary_refit", "new_hybrid")}
    report["new_only"] = metrics(rows[rows["previous_hybrid"].isna()], "new_hybrid")
    report["previous_spec_eligible"] = int(rows["previous_spec_eligible"].sum())
    report["spec_eligible"] = int(rows["spec_eligible"].sum())
    return report


def evaluate(fit, test, manifest, previous, *, strength=1., hold_series=False):
    assert set(fit["entity"]).isdisjoint(test["entity"])
    assert fit["date"].max() < test["date"].min()
    if hold_series:
        assert set(fit["series"]).isdisjoint(test["series"])
    estimator = TransferEstimator(fit, manifest)
    predicted = estimator.predict(test)
    joined = predicted.merge(
        previous[["source_id", "actual", "prior_count", "model_identity", "spec_eligible", "primary", "tuned_assist", "hybrid"]]
        .rename(columns={"actual": "previous_actual", "prior_count": "previous_prior_count",
                         "model_identity": "previous_identity", "spec_eligible": "previous_spec_eligible",
                         "primary": "previous_primary", "tuned_assist": "previous_assist", "hybrid": "previous_hybrid"}),
        on="source_id", how="left", validate="one_to_one",
    )
    assert joined["actual"].eq(joined["previous_actual"]).all()
    assert joined["prior_count"].eq(joined["previous_prior_count"]).all()
    assert joined["model_identity"].eq(joined["previous_identity"]).all()
    assert np.allclose(joined["primary_refit"], joined["previous_primary"], equal_nan=True)
    protected = joined["primary_share"].eq(1.)
    assert np.allclose(joined.loc[protected, "new_hybrid"], joined.loc[protected, "primary_refit"])
    joined["age_adjustment_used"] = joined["peers"].map(lambda peers: any(abs(peer["factor"] - 1.) > 1e-6 for peer in peers))
    return calibrated_predictions(joined, strength, retain_previous=True), estimator


def cohort_report(rows, sparse=False):
    scopes = {"all": rows, **{name: subset for name, subset in rows.groupby("category")}}
    if sparse:
        count = rows["prior_count"]
        scopes.update(unseen=rows[count.eq(0)], sparse_1_4=rows[count.between(1, 4)],
                      sparse_5_9=rows[count.between(5, 9)], sparse_1_9=rows[count.between(1, 9)],
                      well_supported=rows[rows["primary_share"].eq(1.)])
    scopes["different_reference_age"] = rows[rows["age_adjustment_used"]]
    return {name: comparisons(subset) for name, subset in scopes.items()}


def write_rows(rows, output):
    rows = rows.copy()
    rows["peers"] = rows["peers"].map(lambda group: json.dumps(group, allow_nan=False))
    rows.to_csv(output, index=False)


def match_counts(rows):
    return {
        category: {
            "rows": len(group), "matched": int(group["spec_eligible"].sum()),
            "matched_models": int(group.loc[group["spec_eligible"], "model_identity"].nunique()),
        }
        for category, group in rows.groupby("category")
    }


def run(source, primary_manifest, baseline, output):
    os.umask(0o077)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    original = read_observations(source)
    data, additions = enrich(original)
    manifest = json.loads(primary_manifest.read_text())
    baseline_manifest = json.loads((baseline / "backtest.json").read_text())
    cutoff = pd.Timestamp(baseline_manifest["observations"]["holdout_start"])
    fit_all = data[data["date"] < cutoff]
    fit = clean_fit(fit_all)
    test = after_cutoff(data, cutoff, fit_all)
    old = {label: pd.read_csv(baseline / f"{label}-rows.csv.gz")
           for label in ("natural", "held-series")}
    assert len(test) == len(old["natural"]) and set(test["source_id"]) == set(old["natural"]["source_id"])

    print(json.dumps({"profiles_used": len(additions), "fit": match_counts(fit), "holdout_rows": len(test)}), flush=True)
    calibration = validation_strength(fit_all, manifest, baseline_manifest["cv"]["requested_folds"])
    print(json.dumps({"age_calibration": {kind: result["strength"] for kind, result in calibration.items()}}), flush=True)
    natural, estimator = evaluate(fit, test, manifest, old["natural"], strength=calibration["natural"]["strength"])
    write_rows(natural, output / "natural-rows.csv.gz")
    held = []
    for series in group_masks(test, baseline_manifest["cv"]["requested_folds"]):
        held_fit = clean_fit(fit_all[~fit_all["series"].isin(series)])
        results, _ = evaluate(held_fit, test[test["series"].isin(series)], manifest, old["held-series"],
                              strength=calibration["held_series"]["strength"], hold_series=True)
        held.append(results)
        print(json.dumps({"held_fold": len(held), "rows": len(results), "predicted": int(results["peer_transfer"].notna().sum())}), flush=True)
    held = pd.concat(held, ignore_index=True)
    assert set(held["source_id"]) == set(test["source_id"]) and held["prior_count"].eq(0).all()
    write_rows(held, output / "held-series-rows.csv.gz")

    summary = {
        "status": "offline_candidate", "holdout_start": str(cutoff.date()), "holdout_end": str(test["date"].max().date()),
        "input_sha256": {"observations": digest(source), "primary_manifest": digest(primary_manifest),
                         "frozen_backtest": digest(baseline / "backtest.json"), "profile_overlay": digest(PROFILES)},
        "matching": {"training_before": match_counts(original.loc[fit.index]), "training_after": match_counts(fit),
                     "observations_before": match_counts(original), "observations_after": match_counts(data),
                     "assets_before": match_counts(original.drop_duplicates("entity", keep="last")),
                     "assets_after": match_counts(data.drop_duplicates("entity", keep="last")), "sources": additions},
        "age_calibration": calibration,
        "curves": {f"{category}/{drive}": curve.summary() for (category, drive), curve in estimator.curves.items()},
        "training_reference_models": dict(Counter(reference.category for reference, _ in estimator.evidence.values())),
        "natural": cohort_report(natural, sparse=True), "held_series": cohort_report(held),
        "holdout_series_folds": baseline_manifest["cv"]["requested_folds"],
    }
    old_dozer = baseline / "dozer-diagnostic-rows.csv.gz"
    if old_dozer.exists():
        past = pd.read_csv(old_dozer)
        dozer_cutoff = pd.Timestamp(past["date"].min())
        earlier = data[data["date"] < dozer_cutoff]
        early_test = after_cutoff(data[data["category"].eq("dozer")], dozer_cutoff, earlier)
        assert set(early_test["source_id"]) == set(past["source_id"])
        earlier_fit = clean_fit(earlier)
        dozer, early_estimator = evaluate(earlier_fit, early_test, manifest, past)
        write_rows(dozer, output / "dozer-diagnostic-rows.csv.gz")
        summary["dozer_diagnostic"] = {
            "holdout_start": str(dozer_cutoff.date()), "training_before": match_counts(original.loc[earlier_fit.index]),
            "training_after": match_counts(earlier_fit), "curve_trained": any(cat == "dozer" for cat, _ in early_estimator.curves),
            "eligible_peer_models": sum(entry.category == "dozer" for entry, _ in early_estimator.evidence.values()),
            "results": cohort_report(dozer, sparse=True),
        }
    dump(output / "backtest.json", summary)
    print(json.dumps({"backtest": str(output / "backtest.json")}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=Path)
    parser.add_argument("primary_manifest", type=Path)
    parser.add_argument("frozen_baseline", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    run(args.observations, args.primary_manifest, args.frozen_baseline, args.output)
