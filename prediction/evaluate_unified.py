"""Validate a candidate runtime and compare old/new on the same held-out ads."""

import argparse, collections, json
from pathlib import Path
from prediction.service import (
    PredictionRuntime,
    normalized_search_text,
)
from prediction.train_unified import metrics
from prediction.training import sha256_file
from prediction.prepare_retraining import manufacturer
from prediction.domestic_review import MAKERS


def evaluate(bundle, old_root, output):
    bundle = Path(bundle).resolve()
    output = Path(output)
    output.mkdir(mode=0o700, exist_ok=False)
    pointer = output / "price"
    pointer.mkdir()
    (pointer / "latest.json").write_text(
        json.dumps(
            {
                "artifact_dir": str(bundle),
                "manifest_sha256": sha256_file(bundle / "manifest.json"),
            }
        )
    )
    runtime = PredictionRuntime(output)
    runtime.ensure_loaded()
    old = PredictionRuntime(Path(old_root))
    old.ensure_loaded()
    members = json.loads((bundle / "members.json").read_text())
    test = [r for r in members if r["split"] == "test"]
    partitions = {
        s: {r["entity"] for r in members if r["split"] == s}
        for s in ["train", "validation", "test"]
    }
    assert not (
        partitions["train"] & partitions["validation"]
        or partitions["train"] & partitions["test"]
        or partitions["test"] & partitions["validation"]
    )
    lookup = {i["_features"]["model_identity"]: i for i in runtime.models}
    old_by_name = collections.defaultdict(list)
    for item in old.models:
        old_by_name[normalized_search_text(item["modelName"])].append(item)
    truth = []
    newpred = []
    oldpred = []
    common_without_hours = []
    new_all = []
    truth_all = []
    for r in test:
        selected = lookup.get(r["model_identity"])
        if selected is None:
            continue
        request = {
            "suggestionId": selected["id"],
            "modelVersion": runtime.model_version,
            "manufacturedYear": r["manufactured_year"],
            "operatingHours": r["operating_hours"],
        }
        result = runtime.predict(request)
        assert result["input"]["operatingHours"] == r["operating_hours"]
        assert (
            result["expectedLowKrw"]
            <= result["predictedPriceKrw"]
            <= result["expectedHighKrw"]
        )
        new_all.append(result["predictedPriceKrw"])
        truth_all.append(r["price_krw"])
        make, model = r["model_identity"].split("::", 1)
        candidates = [
            item
            for item in old_by_name.get(normalized_search_text(model), [])
            if MAKERS.get(
                item.get("manufacturer"), manufacturer(item.get("manufacturer"))
            )
            == make
        ]
        if len(candidates) != 1:
            continue
        previous = old.predict(
            {
                "suggestionId": candidates[0]["id"],
                "modelVersion": old.model_version,
                "manufacturedYear": r["manufactured_year"],
            }
        )
        truth.append(r["price_krw"])
        newpred.append(result["predictedPriceKrw"])
        oldpred.append(previous["predictedPriceKrw"])
        common_without_hours.append(
            runtime.predict({**request, "operatingHours": None})["predictedPriceKrw"]
        )
    first = runtime.models[0]
    nohours = runtime.predict(
        {"suggestionId": first["id"], "manufacturedYear": first["yearMax"]}
    )
    assert nohours["input"]["operatingHours"] is None
    from prediction.service import RequestValidationError, StaleModelError

    for payload, expected in [
        ({"suggestionId": "unknown", "manufacturedYear": 2020}, RequestValidationError),
        (
            {
                "suggestionId": first["id"],
                "manufacturedYear": 2020,
                "operatingHours": -1,
            },
            RequestValidationError,
        ),
        (
            {
                "suggestionId": first["id"],
                "manufacturedYear": 2020,
                "modelVersion": "stale",
            },
            StaleModelError,
        ),
    ]:
        try:
            runtime.predict(payload)
        except expected:
            pass
        else:
            raise AssertionError("Invalid request accepted")
    report = {
        "candidate": str(bundle),
        "candidate_manifest_sha256": sha256_file(bundle / "manifest.json"),
        "candidate_model_sha256": sha256_file(bundle / "model.txt"),
        "old_version": old.model_version,
        "all_test_rows": len(test),
        "servable_test_rows": len(truth_all),
        "servable_test": metrics(truth_all, new_all),
        "common_test_rows": len(truth),
        "candidate_common_test": metrics(truth, newpred) if truth else None,
        "old_common_test": metrics(truth, oldpred) if truth else None,
        "candidate_common_without_hours": metrics(truth, common_without_hours)
        if truth
        else None,
        "runtime_contract_checks": "passed",
        "same_holdout": True,
        "limitation": "Old model coverage differs. Common-model comparison cannot establish quality for unsupported models.",
    }
    (output / "evaluation.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2)
    )
    print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("bundle")
    p.add_argument("old_root")
    p.add_argument("output")
    a = p.parse_args()
    evaluate(a.bundle, a.old_root, a.output)
