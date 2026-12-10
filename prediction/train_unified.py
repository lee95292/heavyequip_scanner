"""Train one domestic price model with model identity, year and optional hours.
Writes an isolated candidate bundle. Never changes latest.json or live services.
"""

import argparse, collections, datetime, gzip, hashlib, json
from pathlib import Path
import numpy as np
import pandas as pd
import lightgbm as lgb
from prediction.training import package_version, sha256_file
from prediction.domestic_review import suspicious_generation
from prediction.retraining_audit import PRICE_OUTLIER_POLICY, filter_training_price_outliers

FEATURES = ["model_identity", "manufactured_year", "operating_hours"]


def metrics(y, p):
    y = np.asarray(y, dtype=float)
    p = np.asarray(p, dtype=float)
    e = np.abs(y - p)
    return {
        "rows": len(y),
        "mae_krw": float(e.mean()),
        "rmse_krw": float(np.sqrt(np.mean((y - p) ** 2))),
        "wmape": float(e.sum() / y.sum()),
        "median_ape": float(np.median(e / y)),
    }


def frame(rows, categories):
    x = pd.DataFrame(rows)[FEATURES].copy()
    x["model_identity"] = pd.Categorical(x["model_identity"], categories=categories)
    x["manufactured_year"] = pd.to_numeric(x["manufactured_year"])
    x["operating_hours"] = pd.to_numeric(x["operating_hours"], errors="coerce")
    return x


def run(source, output):
    source = Path(source)
    out = Path(output)
    out.mkdir(mode=0o700, exist_ok=False)
    rows = []
    excluded = collections.Counter()
    with gzip.open(source, "rt", encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            d = r["decision"]
            if r["source_site"] != "그린중기":
                excluded["foreign"] += 1
                continue
            if not r["eligible_price_year"]:
                excluded["price_year_category"] += 1
                continue
            if d["status"] not in ["approved_rule", "approved_ai_verified"]:
                excluded["unverified_model"] += 1
                continue
            if suspicious_generation(d["model"], d["manufacturer"]):
                excluded["possible_glued_generation"] += 1
                continue
            r["model_identity"] = d["model_identity"]
            r["model_name"] = d["model"]
            r["manufacturer"] = d["manufacturer"]
            r["date"] = str(r.get("posted_at") or r.get("crawled_at") or "")[:19]
            try:
                datetime.datetime.fromisoformat(r["date"])
            except ValueError:
                excluded["missing_date"] += 1
                continue
            # Conservative repeated-ad identity: preserve latest observation, preventing cross-split duplicates.
            owner = r.get("owner_hash")
            fallback = r.get("url_hash") or str(r["source_id"])
            r["entity"] = hashlib.sha256(
                json.dumps(
                    [owner or fallback, r["model_identity"], r["manufactured_year"]],
                    sort_keys=True,
                ).encode()
            ).hexdigest()
            rows.append(r)
    unique = {}
    for r in sorted(rows, key=lambda r: (r["date"], r["source_id"])):
        unique[r["entity"]] = r
    ordered = sorted(unique.values(), key=lambda r: (r["date"], r["source_id"]))
    if len(ordered) < 500:
        raise ValueError("Fewer than 500 verified independent rows")
    n = len(ordered)
    cut1 = ordered[int(n * 0.7)]["date"][:10]
    cut2 = ordered[int(n * 0.85)]["date"][:10]
    train = [r for r in ordered if r["date"][:10] < cut1]
    val = [r for r in ordered if cut1 <= r["date"][:10] < cut2]
    test = [r for r in ordered if r["date"][:10] >= cut2]
    if min(len(train), len(val), len(test)) < 100:
        raise ValueError("Insufficient chronological holdout")
    train_before_filter = len(train)
    train, price_outliers = filter_training_price_outliers(train)
    cats = sorted({r["model_identity"] for r in train})
    xs = [frame(v, cats) for v in [train, val, test]]
    ys = [np.array([r["price_krw"] for r in v]) for v in [train, val, test]]
    trials = []
    winner = None
    for parameters in [
        {"min_child_samples": 20},
        {
            "min_child_samples": 10,
            "min_data_per_group": 3,
            "cat_smooth": 3.0,
            "cat_l2": 2.0,
            "max_cat_threshold": 128,
        },
        {
            "min_child_samples": 5,
            "min_data_per_group": 2,
            "cat_smooth": 1.0,
            "cat_l2": 1.0,
            "max_cat_threshold": 128,
        },
    ]:
        estimator = lgb.LGBMRegressor(
            objective="regression_l1",
            n_estimators=2500,
            learning_rate=0.025,
            num_leaves=31,
            colsample_bytree=1.0,
            reg_lambda=3.0,
            random_state=42,
            n_jobs=2,
            verbosity=-1,
            **parameters,
        )
        estimator.fit(
            xs[0],
            np.log1p(ys[0]),
            eval_set=[(xs[1], np.log1p(ys[1]))],
            callbacks=[lgb.early_stopping(100, verbose=False)],
        )
        score = metrics(ys[1], np.maximum(0, np.expm1(estimator.predict(xs[1]))))[
            "mae_krw"
        ]
        trials.append(
            {
                "parameters": parameters,
                "validation_mae_krw": score,
                "best_iteration": int(estimator.best_iteration_),
            }
        )
        if winner is None or score < winner[0]:
            winner = (score, estimator, parameters)
    model = winner[1]
    pred = [np.maximum(0, np.expm1(model.predict(x))) for x in xs]
    nohours = xs[2].copy()
    nohours["operating_hours"] = np.nan
    ph = np.maximum(0, np.expm1(model.predict(nohours)))
    calibration = float(np.quantile(np.abs(ys[1] - pred[1]), 0.90))
    by_model = []
    for name in sorted(set(r["model_identity"] for r in test)):
        mask = np.array([r["model_identity"] == name for r in test])
        by_model.append(
            {
                "model_identity": name,
                "train_rows": sum(r["model_identity"] == name for r in train),
                **metrics(ys[2][mask], pred[2][mask]),
            }
        )
    members = [
        {
            "split": label,
            **{
                k: r[k]
                for k in [
                    "source_id",
                    "entity",
                    "date",
                    "model_identity",
                    "manufactured_year",
                    "operating_hours",
                    "price_krw",
                ]
            },
        }
        for label, rs in [("train", train), ("validation", val), ("test", test)]
        for r in rs
    ]
    medians = (
        pd.DataFrame(train).groupby("model_identity")["price_krw"].median().to_dict()
    )
    globalmedian = float(np.median(ys[0]))
    baseline = [medians.get(r["model_identity"], globalmedian) for r in test]
    manifest = {
        "format_version": 2,
        "status": "candidate_not_promoted",
        "trained_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "code_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "market": "domestic_green_only",
        "features": FEATURES,
        "optional_inputs": ["operating_hours"],
        "algorithm": "lightgbm",
        "target": "log1p(price_krw)",
        "training_approval": "rule_and_completed_ai_verified_only",
        "raw_eligible_rows": len(rows),
        "deduplicated_rows": n,
        "repeated_rows_removed": len(rows) - n,
        "exclusions": dict(excluded),
        "training_price_filter": {
            **PRICE_OUTLIER_POLICY,
            "applied_to": "train_only",
            "training_rows_before_filter": train_before_filter,
            "excluded_rows": len(price_outliers),
            "excluded_by_direction": dict(collections.Counter(r["direction"] for r in price_outliers)),
            "excluded_by_model": dict(collections.Counter(r["model_identity"] for r in price_outliers)),
            "details": "training-price-outliers.json",
        },
        "split": {
            "method": "latest_per_conservative_entity_then_strict_date_holdout",
            "validation_start": cut1,
            "test_start": cut2,
            "rows": {"train": len(train), "validation": len(val), "test": len(test)},
        },
        "metrics": {
            "validation": metrics(ys[1], pred[1]),
            "test": metrics(ys[2], pred[2]),
            "test_without_hours": metrics(ys[2], ph),
            "model_median_baseline_test": metrics(ys[2], baseline),
        },
        "hours_rows": {
            k: sum(r["operating_hours"] is not None for r in rs)
            for k, rs in [("train", train), ("validation", val), ("test", test)]
        },
        "known_models": len(cats),
        "unseen_test_rows": sum(r["model_identity"] not in cats for r in test),
        "interval": {
            "method": "validation_absolute_residual_quantile",
            "nominal_coverage": 0.90,
            "radius_krw": calibration,
            "test_coverage": float(np.mean(np.abs(ys[2] - pred[2]) <= calibration)),
        },
        "selection": {
            "criterion": "validation_mae_krw",
            "trials": trials,
            "selected": winner[2],
        },
        "best_iteration": int(model.best_iteration_),
        "limitations": [
            "Listed asking price, not verified transaction price.",
            "Conservative owner+model+year dedup may merge distinct machines.",
            "AI review completeness must be checked before production promotion.",
        ],
    }
    model.booster_.save_model(str(out / "model.txt"))
    (out / "categories.json").write_text(json.dumps(cats))
    suggestions = []
    for identity in cats:
        rs = [r for r in train if r["model_identity"] == identity]
        first = rs[0]
        name = first["model_name"]
        if first["manufacturer"] == "CATERPILLAR" and name[0].isdigit():
            name = "CAT" + name
        suggestions.append(
            {
                "model_name": name,
                "model_identity": identity,
                "manufacturer": first["manufacturer"],
                "category_name": first.get("category_name"),
                "sample_count": len(rs),
                "year_min": min(r["manufactured_year"] for r in rs),
                "year_max": max(r["manufactured_year"] for r in rs),
            }
        )
    (out / "model_suggestions.json").write_text(
        json.dumps({"format_version": 1, "models": suggestions}, ensure_ascii=False)
    )
    (out / "members.json").write_text(json.dumps(members, ensure_ascii=False, indent=2))
    outlier_report = out / "training-price-outliers.json"
    outlier_report.write_text(json.dumps(price_outliers, ensure_ascii=False, indent=2))
    manifest.update(
        {
            "feature_importance": {
                "gain": dict(
                    zip(
                        FEATURES,
                        map(
                            float,
                            model.booster_.feature_importance(importance_type="gain"),
                        ),
                    )
                ),
                "split": dict(
                    zip(
                        FEATURES,
                        map(
                            int,
                            model.booster_.feature_importance(importance_type="split"),
                        ),
                    )
                ),
            },
            "normalization_report_sha256": sha256_file(source.parent / "report.json")
            if (source.parent / "report.json").exists()
            else None,
            "best_model": "lightgbm",
            "models": {"lightgbm": "model.txt"},
            "categories": "categories.json",
            "model_suggestions": "model_suggestions.json",
            "artifact_sha256": {
                name: sha256_file(out / name)
                for name in ["model.txt", "categories.json", "model_suggestions.json", "members.json", outlier_report.name]
            },
            "versions": {
                name: package_version(name)
                for name in ["python", "numpy", "pandas", "lightgbm"]
            },
        }
    )
    for name, obj in [
        ("manifest.json", manifest),
        ("per-model-metrics.json", by_model),
    ]:
        (out / name).write_text(json.dumps(obj, ensure_ascii=False, indent=2))
    for p in out.iterdir():
        p.chmod(0o600)
    print(json.dumps(manifest, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("source")
    p.add_argument("output")
    a = p.parse_args()
    run(a.source, a.output)
