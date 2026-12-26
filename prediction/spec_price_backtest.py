"""Train and evaluate a domestic comparison-price model in a separate bundle."""

import argparse
from collections import Counter
import gzip
from hashlib import sha256
import json
import math
import os
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.model_selection import GroupKFold

from prediction.retraining_audit import filter_training_price_outliers
from prediction.spec_price_data import POWER_TYPES, dump
from prediction.train_unified import FEATURES as PRIMARY_FEATURES

CORE = ["weight", *(f"power_{kind}" for kind in POWER_TYPES)]
OPTIONAL = ["bucket", "depth", "blade"]
BASE = ["category", "drive", "maker", "lgp", "weight_basis", "age", "log_hours"]
SPECS = {
    "initial_core": (CORE, 15, 20, 175),
    "regularized_core": (CORE, 9, 25, 145),
    "expanded": (CORE + OPTIONAL, 15, 20, 200),
    "expanded_small_leaves": (CORE + OPTIONAL, 7, 12, 140),
}
CATEGORICAL = {"model_identity", "category", "drive", "maker", "weight_basis"}
VARIANT_NAMES = ("primary", "tonnage_median", "initial_assist", "tuned_assist", "hybrid")
RESIDUAL_MULTIPLIERS = (0.0, .25, .5, 1.0)


def read_observations(path):
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        rows = pd.DataFrame(json.loads(line) for line in handle)
    rows["date"] = pd.to_datetime(rows["date"], format="%Y-%m-%d")
    for key in ["operating_hours", *CORE, *OPTIONAL]:
        rows[key] = pd.to_numeric(rows[key], errors="coerce")
    rows["log_hours"] = np.log1p(rows["operating_hours"])
    return rows.sort_values(["date", "source_id"], kind="stable").reset_index(drop=True)


def previous_assets(rows):
    return rows.drop_duplicates("entity", keep="last")


def clean_fit(rows):
    rows = previous_assets(rows)
    _, outliers = filter_training_price_outliers(rows[
        ["model_identity", "source_id", "manufactured_year", "price_krw"]
    ].to_dict("records"))
    return rows[~rows["source_id"].isin([item["source_id"] for item in outliers])]


def after_cutoff(rows, cutoff, previous):
    # Each test asset contributes its first observed future price at this cutoff.
    return rows[(rows["date"] >= cutoff) & ~rows["entity"].isin(previous["entity"])].drop_duplicates("entity", keep="first")


class LogPriceRegressor:
    def __init__(self, rows, features, iterations, options, *, primary=False):
        self.features = list(features)
        self.categories = {k: sorted(rows[k].astype(str).unique()) for k in self.features if k in CATEGORICAL}
        self.primary = primary
        self.estimator = lgb.LGBMRegressor(
            n_estimators=iterations, learning_rate=.025 if primary else .045, objective="regression_l1",
            random_state=42, n_jobs=2, verbosity=-1, deterministic=True, force_col_wise=True, **options,
        )
        target = np.log1p(rows["price_krw"]) if primary else np.log(rows["price_krw"])
        self.estimator.fit(self.frame(rows), target)

    def frame(self, rows):
        result = rows[self.features].copy()
        for column, categories in self.categories.items():
            result[column] = pd.Categorical(result[column].astype(str), categories=categories)
        return result

    def predict(self, rows):
        if rows.empty:
            return np.array([], dtype=float)
        values = self.estimator.predict(self.frame(rows))
        return np.expm1(values) if self.primary else np.exp(values)


def train_assist(rows, variant):
    fields, leaves, minimum, iterations = SPECS[variant]
    return LogPriceRegressor(
        rows[rows["spec_eligible"]], BASE + fields, iterations,
        {"num_leaves": leaves, "min_child_samples": minimum, "reg_lambda": 5.0},
    )


def boundary(rows, fraction):
    return rows["date"].iloc[min(len(rows) - 1, int(len(rows) * fraction))]


def group_masks(rows, folds):
    split = GroupKFold(n_splits=folds)
    for _, test_index in split.split(rows, groups=rows["series"]):
        yield set(rows.iloc[test_index]["series"])


def price_metrics(actual, predicted, identities):
    using = np.isfinite(predicted)
    result = {"rows": len(actual), "predicted": int(using.sum()),
              "coverage": float(using.mean()) if len(using) else None}
    if not using.any():
        return result
    difference = predicted[using] - actual[using]
    errors = np.abs(difference)
    group_mae = pd.DataFrame({"model": identities[using], "error": errors}).groupby("model")["error"].mean()
    result.update(
        mae_krw=float(errors.mean()), macro_mae_krw=float(group_mae.mean()),
        median_ape=float(np.median(errors / actual[using])), wmape=float(errors.sum() / actual[using].sum()),
        signed_error_krw=float(difference.mean()), models=len(group_mae),
    )
    return result


def forward_residuals(train, variant):
    """An asking price enters the comparator only with a prior-only baseline."""
    edges = sorted({boundary(train, q) for q in (.30, .50, .70, .85)})
    chunks = []
    for start, end in zip(edges, [*edges[1:], pd.Timestamp.max], strict=True):
        history = train[train["date"] < start]
        current = train[(train["date"] >= start) & (train["date"] < end) & train["spec_eligible"]].copy()
        if int(history["spec_eligible"].sum()) < 35 or current.empty:
            continue
        fitted = train_assist(history, variant)
        current["residual"] = np.log(current["price_krw"] / fitted.predict(current))
        chunks.append(current)
    return pd.concat(chunks, ignore_index=True) if chunks else train.iloc[0:0].assign(residual=0.0)


def weighted_median(values, weights):
    order = np.argsort(values, kind="stable")
    index = np.searchsorted(np.cumsum(weights[order]), weights.sum() / 2)
    return float(values[order[index]])


class Comparables:
    """Fixed prior observations, grouped by equipment family."""

    def __init__(self, references):
        self.groups = {}
        for group, rows in references.groupby(["category", "drive", "lgp", "weight_basis"], sort=False):
            self.groups[group] = {
                "dates": rows["date"].to_numpy(dtype="datetime64[D]"),
                "features": rows[CORE + OPTIONAL].to_numpy(dtype=float),
                "price": rows["price_krw"].to_numpy(dtype=float),
                "age": rows["age"].to_numpy(dtype=float),
                "hours": rows["operating_hours"].to_numpy(dtype=float),
                "model": rows["model_identity"].to_numpy(),
                "entity": rows["entity"].to_numpy(),
                "seller": rows["seller_key"].fillna("").to_numpy(),
                "residual": rows["residual"].to_numpy(dtype=float) if "residual" in rows else None,
            }

    def score(self, row):
        data = self.groups.get((row.category, row.drive, row.lgp, row.weight_basis))
        if data is None or not row.spec_eligible:
            return math.nan, 0.0, math.nan
        q = np.asarray([getattr(row, key) for key in CORE + OPTIONAL], dtype=float)
        features = data["features"]
        with np.errstate(divide="ignore", invalid="ignore"):
            ratios = features / q
            differences = np.abs(np.log(ratios))
        power_dif = np.full(len(features), np.nan)
        for col in range(1, 1 + len(POWER_TYPES)):
            mask = np.isnan(power_dif) & np.isfinite(differences[:, col])
            power_dif[mask] = differences[mask, col]
        optional = differences[:, len(CORE):]
        distance = np.nansum(np.column_stack((3 * differences[:, 0], 2 * power_dif, optional)), axis=1)
        total_weight = 3 + 2 * np.isfinite(power_dif) + np.isfinite(optional).sum(axis=1)
        distance /= total_weight
        day_gap = (np.datetime64(row.date.date(), "D") - data["dates"]).astype(int)
        common = np.isfinite(power_dif) | np.isfinite(optional).any(axis=1)
        valid = (ratios[:, 0] >= .75) & (ratios[:, 0] <= 1.33) & (day_gap > 0) & (day_gap <= 365)
        valid &= common & (distance <= math.log(1.35)) & (data["entity"] != row.entity)
        if not valid.any():
            return math.nan, 0.0, math.nan
        weights = total_weight / 8 * np.exp(-distance / .20) * np.exp2(-np.abs(data["age"] - row.age) / 3)
        weights *= np.exp2(-day_gap / 180)
        if math.isfinite(row.operating_hours):
            weights *= np.where(np.isfinite(data["hours"]), np.exp2(-np.abs(data["hours"] - row.operating_hours) / 3000), .60)
        weights *= np.where(data["model"] == row.model_identity, 1.5, 1)
        order = np.flatnonzero(valid)
        order = order[np.argsort(-weights[order], kind="stable")]
        selected = []
        seller_count = Counter()
        for i in order:
            seller = data["seller"][i]
            if seller_count[seller] >= 3:
                continue
            seller_count[seller] += 1
            selected.append(i)
            if len(selected) >= 40:
                break
        w = weights[selected]
        effective = float(w.sum() ** 2 / np.square(w).sum())
        median = weighted_median(data["price"][selected], w)
        sellers = len({data["seller"][i] for i in selected if data["seller"][i]})
        if data["residual"] is None or effective < 4 or sellers < 2:
            return math.nan, effective, median
        residual = weighted_median(data["residual"][selected], w)
        return residual, effective, median


def validation_folds(development, folds):
    cut = boundary(development, .63)
    history = development[development["date"] < cut]
    later = after_cutoff(development, cut, history)
    for held in group_masks(development, folds):
        train = clean_fit(history[~history["series"].isin(held)])
        test = later[later["series"].isin(held) & later["spec_eligible"]]
        if test.empty or int(train["spec_eligible"].sum()) < 35:
            continue
        assert not set(train["series"]) & set(test["series"])
        assert train["date"].max() < test["date"].min()
        yield train, test


def evaluate_grid(development, folds):
    buckets = {name: [] for name in SPECS}
    note = []
    partitions = list(validation_folds(development, folds))
    for train, test in partitions:
        note.append({"fit_rows": len(train), "validation_rows": len(test), "series": int(test["series"].nunique())})
        for name in SPECS:
            model = train_assist(train, name)
            values = model.predict(test)
            buckets[name].append(pd.DataFrame({
                "actual": test["price_krw"].to_numpy(), "prediction": values,
                "model": test["model_identity"].to_numpy(),
            }))
    if not all(buckets.values()):
        raise ValueError("Not enough observed and catalog-matched examples for grouped tuning")
    results = {}
    for name, frames in buckets.items():
        result = pd.concat(frames)
        results[name] = price_metrics(result["actual"].to_numpy(), result["prediction"].to_numpy(), result["model"].to_numpy())
    selected = min(SPECS, key=lambda name: results[name]["macro_mae_krw"])
    strengths = {factor: [] for factor in RESIDUAL_MULTIPLIERS}
    for train, test in partitions:
        model = train_assist(train, selected)
        refs = Comparables(forward_residuals(train, selected))
        for row, base in zip(test.itertuples(index=False), model.predict(test), strict=True):
            residual, count, _ = refs.score(row)
            if not math.isfinite(residual):
                continue
            for multiplier in strengths:
                value = adjust_price(base, residual, count, multiplier)
                strengths[multiplier].append((row.model_identity, row.price_krw, value))
    if not strengths[0.0]:
        raise ValueError("Grouped validation has no usable comparable-market evidence")
    adjustment_cv = {}
    residual_errors = {}
    for factor, predictions in strengths.items():
        frame = pd.DataFrame(predictions, columns=["model", "actual", "prediction"])
        adjustment_cv[factor] = price_metrics(frame["actual"].to_numpy(), frame["prediction"].to_numpy(), frame["model"].to_numpy())
        residual_errors[factor] = np.abs(np.log(frame["actual"] / frame["prediction"]))
    multiplier = min(RESIDUAL_MULTIPLIERS, key=lambda k: adjustment_cv[k]["macro_mae_krw"])
    radius = float(np.quantile(residual_errors[multiplier], .90, method="higher"))
    return selected, results, note, multiplier, adjustment_cv, radius


def train_primary(train, manifest):
    tuning = manifest.get("selection", {}).get("selected", {}) or {}
    params = {
        "num_leaves": 31, "colsample_bytree": 1.0, "reg_lambda": 3.0,
        **(tuning.get("parameters") or {"min_child_samples": 20}),
    }
    iteration = int(manifest.get("best_iteration") or tuning.get("best_iteration") or 250)
    return LogPriceRegressor(train, PRIMARY_FEATURES, min(2500, max(1, iteration)), params, primary=True)


def primary_support(row, by_model):
    samples = by_model.get(row.model_identity)
    if samples is None:
        return 0, 0, False
    years, hours = samples
    mask = np.abs(years - row.manufactured_year) <= 3
    if math.isfinite(row.operating_hours):
        mask &= (np.abs(hours - row.operating_hours) <= max(1000.0, row.operating_hours * .3))
    return len(years), int(mask.sum()), bool(years.min() <= row.manufactured_year <= years.max())


def fit_pair(train, name):
    seed = train_assist(train, "initial_core")
    tuned = seed if name == "initial_core" else train_assist(train, name)
    seed_ref = Comparables(forward_residuals(train, "initial_core"))
    tuned_ref = seed_ref if name == "initial_core" else Comparables(forward_residuals(train, name))
    floor = Comparables(train[train["spec_eligible"]])
    return seed, tuned, seed_ref, tuned_ref, floor


def adjust_price(base, residual, effective, multiplier):
    strength = multiplier * effective / (effective + 8)
    return base * math.exp(strength * min(math.log(2), max(-math.log(2), residual)))


def assist_price(row, base, reference, multiplier=1.0):
    # Base-only estimates require a minimum amount of comparable market evidence.
    residual, effective, _ = reference.score(row)
    if effective < 4 or not math.isfinite(residual):
        return math.nan, effective
    return adjust_price(base, residual, effective, multiplier), effective


def predict_partition(train, test, variant, manifest, *, cold=False, multiplier=1.0):
    if test.empty:
        return test
    assert set(train["entity"]).isdisjoint(test["entity"])
    assert train["date"].max() < test["date"].min()
    if cold:
        assert set(train["series"]).isdisjoint(test["series"])
    seed, tuned, seed_ref, tuned_ref, floor = fit_pair(train, variant)
    baselines = train_primary(train, manifest).predict(test) if not cold else np.full(len(test), np.nan)
    seed_prices = seed.predict(test)
    tuned_prices = seed_prices if seed is tuned else tuned.predict(test)
    by_model = {identity: (group["manufactured_year"].to_numpy(), group["operating_hours"].to_numpy(dtype=float))
                for identity, group in train.groupby("model_identity")}
    outcomes = []
    for row, primary, seed_base, tuned_base in zip(test.itertuples(index=False), baselines, seed_prices, tuned_prices, strict=True):
        count, nearby, inside = primary_support(row, by_model)
        primary = float(primary) if count else math.nan
        _, _, median = floor.score(row)
        initial, initial_evidence = assist_price(row, seed_base, seed_ref)
        if seed is tuned and multiplier == 1.0:
            assist, evidence = initial, initial_evidence
        else:
            assist, evidence = assist_price(row, tuned_base, tuned_ref, multiplier)
        share = min(count / 20, nearby / 8, 1.0) if inside else 0.0
        if not math.isfinite(assist) or share == 1:
            hybrid = primary
        elif not math.isfinite(primary) or share == 0:
            hybrid = assist
        else:
            hybrid = math.exp(share * math.log(primary) + (1 - share) * math.log(assist))
        outcomes.append({
            "source_id": row.source_id, "category": row.category, "model_identity": row.model_identity,
            "date": row.date.strftime("%Y-%m-%d"), "manufactured_year": row.manufactured_year,
            "spec_eligible": row.spec_eligible, "hours_known": math.isfinite(row.operating_hours),
            "actual": row.price_krw, "prior_count": count, "nearby_count": nearby,
            "evidence_effective": evidence, "primary": primary, "tonnage_median": median,
            "initial_assist": initial, "tuned_assist": assist, "hybrid": hybrid,
            "spec_regression": tuned_base if row.spec_eligible else math.nan,
            "primary_supported": bool(count and inside),
        })
    return pd.DataFrame(outcomes)


def sliced_metrics(rows, radius):
    actual = rows["actual"].to_numpy()
    identities = rows["model_identity"].to_numpy()
    metrics = {v: price_metrics(actual, rows[v].to_numpy(), identities) for v in (*VARIANT_NAMES, "spec_regression")}
    for left, right in (("primary", "hybrid"), ("tonnage_median", "tuned_assist"), ("initial_assist", "tuned_assist"),
                        ("spec_regression", "tuned_assist")):
        shared = rows[left].notna() & rows[right].notna()
        match = rows[shared]
        metrics[f"paired_{left}_{right}"] = {
            name: price_metrics(match["actual"].to_numpy(), match[name].to_numpy(), match["model_identity"].to_numpy())
            for name in (left, right)
        }
    predicted = rows["tuned_assist"].dropna()
    if len(predicted) and radius is not None:
        residual = np.abs(np.log(rows.loc[predicted.index, "actual"] / predicted))
        metrics["interval_90_target"] = {"actual_coverage": float((residual <= radius).mean()),
                                         "radius_log": radius, "predicted": len(predicted),
                                         "typical_width_krw": float(np.median(predicted) * (math.exp(radius) - math.exp(-radius)))}
    else:
        metrics["interval_90_target"] = {"predicted": len(predicted)}
    metrics["spec_eligible_rows"] = int(rows["spec_eligible"].sum())
    metrics["hours_known_rows"] = int(rows["hours_known"].sum())
    return metrics


def make_summary(natural, cold, radius):
    results = {}
    for kind, group in (("natural", natural), ("held_series", cold)):
        slices = {"all": group, **{key: rows for key, rows in group.groupby("category")}}
        if kind == "natural":
            count = group["prior_count"]
            slices.update(unseen=group[count == 0], sparse_1_4=group[count.between(1, 4)],
                          sparse_5_9=group[count.between(5, 9)], sparse_1_9=group[count.between(1, 9)],
                          well_supported=group[count.ge(20) & group["nearby_count"].ge(8) & group["primary_supported"]])
            for category, rows in group.groupby("category"):
                slices[f"{category}_sparse_1_9"] = rows[rows["prior_count"].between(1, 9)]
                slices[f"{category}_unseen"] = rows[rows["prior_count"] == 0]
        results[kind] = {name: sliced_metrics(rows, radius) for name, rows in slices.items()}
    return results


def run(source, primary_manifest, output, folds):
    os.umask(0o077)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    observations = read_observations(source)
    manifest = json.loads(primary_manifest.read_text())
    cutoff = boundary(observations, .80)
    development = observations[observations["date"] < cutoff]
    test = after_cutoff(observations, cutoff, development)
    final_train = clean_fit(development)
    if len(test) < 30 or int(final_train["spec_eligible"].sum()) < 100:
        raise ValueError("Insufficient chronological test or specification-matched training listings")

    selected, cv, cv_folds, multiplier, adjustment_cv, radius = evaluate_grid(development, folds)
    print(json.dumps({"cutoff": str(cutoff.date()), "selected": selected, "residual_multiplier": multiplier,
                      "cv_folds": len(cv_folds), "test": len(test)}), flush=True)
    natural = predict_partition(final_train, test, selected, manifest, multiplier=multiplier)
    held = []
    for held_series in group_masks(test, folds):
        fit = clean_fit(development[~development["series"].isin(held_series)])
        subset = test[test["series"].isin(held_series)]
        held.append(predict_partition(fit, subset, selected, manifest, cold=True, multiplier=multiplier))
    cold = pd.concat(held, ignore_index=True)
    assert len(cold) == len(test) and cold["source_id"].is_unique
    assert cold["prior_count"].eq(0).all()
    decisive = natural["prior_count"].ge(20) & natural["nearby_count"].ge(8) & natural["primary_supported"]
    assert np.allclose(natural.loc[decisive, "primary"], natural.loc[decisive, "hybrid"])
    dozer_rows = observations[observations["category"] == "dozer"]
    dozer_diagnostic = None
    if dozer_rows["date"].nunique() >= 2 and test["category"].ne("dozer").all():
        dozer_cut = dozer_rows["date"].max()
        early = observations[observations["date"] < dozer_cut]
        future_dozer = after_cutoff(dozer_rows, dozer_cut, early)
        early_fit = clean_fit(early)
        if not future_dozer.empty and int(early_fit["spec_eligible"].sum()) >= 35:
            evaluated = predict_partition(early_fit, future_dozer, "initial_core", manifest)
            evaluated.to_csv(output / "dozer-diagnostic-rows.csv.gz", index=False)
            dozer_diagnostic = {
                "holdout_start": str(dozer_cut.date()), "same_model_unseen_rows": int(evaluated["prior_count"].eq(0).sum()),
                "evaluation": sliced_metrics(evaluated, None),
                "policy": "initial_core and fixed residual strength chosen independently of the later-date tuning",
            }

    natural.to_csv(output / "natural-rows.csv.gz", index=False)
    cold.to_csv(output / "held-series-rows.csv.gz", index=False)
    serving_train = clean_fit(observations)
    candidate = train_assist(serving_train, selected)
    candidate.estimator.booster_.save_model(str(output / "spec-model.txt"))
    forward_residuals(serving_train, selected).to_csv(output / "references.csv.gz", index=False)
    representative = (
        serving_train[serving_train["spec_eligible"]].groupby(["category", "maker", "model"], sort=False)
        .agg(count=("entity", "size"), years=("manufactured_year", lambda col: sorted(set(col))))
        .reset_index()
    )
    scenario_models = []
    for cat, cat_rows in representative.groupby("category"):
        sample = cat_rows[cat_rows["count"] <= 10].sort_values("count", ascending=False).head(4)
        frequent = cat_rows[cat_rows["count"] > 10].sort_values("count", ascending=False).head(2)
        scenario_models.extend(pd.concat([sample, frequent]).to_dict("records"))
    dump(output / "scenario-models.json", scenario_models)
    report = {
        "status": "offline_candidate", "row_scope": "verified_domestic_excavator_and_dozer_asking_prices",
        "source_sha256": sha256(source.read_bytes()).hexdigest(),
        "primary_manifest_sha256": sha256(primary_manifest.read_bytes()).hexdigest(),
        "primary_baseline": "chronological refit with deployed algorithm and hyperparameters on the same equipment dataset",
        "observations": {
            "rows": len(observations), "unique_assets": int(observations["entity"].nunique()),
            "fit_unique_assets_before_price_filter": int(development["entity"].nunique()), "fit_after_price_filter": len(final_train),
            "fit_spec_eligible": int(final_train["spec_eligible"].sum()), "fit_spec_models": int(final_train[final_train["spec_eligible"]]["model_identity"].nunique()),
            "fit_by_category": {k: {"rows": len(v), "matched": int(v["spec_eligible"].sum())} for k,v in final_train.groupby("category")},
            "holdout_start": str(cutoff.date()), "holdout_end": str(test["date"].max().date()), "holdout": len(test),
            "serving_candidate_fit": len(serving_train), "without_hours": int(observations["operating_hours"].isna().sum()),
        },
        "cv": {"strategy": "GroupKFold on model series with prior-only date cutoff", "requested_folds": folds,
               "folds": cv_folds, "candidates": cv, "selected": selected, "metric": "macro_mae_krw",
               "comparison_adjustment": adjustment_cv, "residual_multiplier": multiplier},
        "spec_model": {"features": candidate.features, "categories": candidate.categories, "config": selected,
                       "residual_multiplier": multiplier},
        "evaluation": make_summary(natural, cold, radius),
        "dozer_diagnostic": dozer_diagnostic,
        "synthetic_rows_in_training_or_metrics": 0,
    }
    dump(output / "backtest.json", report)
    print(json.dumps({"backtest": str(output / "backtest.json"), "fit": len(final_train), "test": len(test), "selected": selected}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=Path)
    parser.add_argument("primary_manifest", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--folds", type=int, default=5)
    args = parser.parse_args()
    run(args.observations, args.primary_manifest, args.output, args.folds)
