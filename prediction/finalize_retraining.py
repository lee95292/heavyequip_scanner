"""Merge audited decisions into a new snapshot; never update production rows."""

import argparse, collections, gzip, hashlib, json
from pathlib import Path
from prediction.prepare_retraining import load
from prediction.domestic_review import suspicious_generation, extract_hours
from prediction.ai_normalization_review import POLICY, validate


def finalize(root):
    root = Path(root)
    out = root / "normalized-v2"
    groups = {
        g["id"]: g
        for g in json.loads((root / "domestic-v1/review-queue.json").read_text())
    }
    decisions = {}
    batches = 0
    revalidation_rejections = 0
    reused_groups = 0
    for p in (root / "ai-review").glob("*.json"):
        saved = json.loads(p.read_text())
        if saved.get("policy") != POLICY or "decisions" not in saved:
            continue
        if saved.get("reused"):
            reused_groups += len(saved["decisions"])
        else:
            batches += 1
        for gid, d in saved["decisions"].items():
            if gid not in groups:
                raise ValueError("Unknown review group")
            if d.get("status") == "approved_ai_verified":
                check = validate(
                    {
                        "id": gid,
                        "status": "verified",
                        "model": d["model"],
                        "evidence": d["evidence"],
                        "reason": d["reason"],
                    },
                    groups[gid],
                )
                if check != d:
                    revalidation_rejections += 1
                    d = {
                        "status": "review",
                        "reason": "approval_failed_final_source_validation",
                        "policy": "domestic-quality-v1",
                    }
            if gid in decisions and decisions[gid] != d:
                raise ValueError("Conflicting cached decisions")
            decisions[gid] = d
    held = json.loads((root / "ai-review/held.json").read_text())
    pending = set(groups) - set(decisions) - set(held)
    if pending:
        raise ValueError(f"{len(pending)} AI groups remain unprocessed")
    out.mkdir(mode=0o700, exist_ok=False)
    counts = collections.Counter()
    eligible = collections.Counter()
    hours = collections.Counter()
    source_hours = {
        raw["id"]: extract_hours(raw.get("description") or "")
        for raw in load(root / "listings.jsonl.gz")
        if raw.get("source_site") == "그린중기"
    }
    corrected_hours = 0
    by_category = collections.defaultdict(collections.Counter)
    by_manufacturer = collections.defaultdict(collections.Counter)
    with gzip.open(out / "rows.jsonl.gz", "wt", encoding="utf-8") as f:
        for r in load(root / "domestic-v1/rows.jsonl.gz"):
            corrected_hours += r["operating_hours"] != source_hours[r["source_id"]]
            r["operating_hours"] = source_hours[r["source_id"]]
            r["hours_evidence"] = (
                "explicit_description_v2"
                if r["operating_hours"] is not None
                else "missing"
            )
            gid = r["review_id"]
            if gid in decisions:
                r["decision"] = decisions[gid]
            elif gid in held:
                r["decision"] = held[gid]
            if r["decision"]["status"].startswith("approved") and suspicious_generation(
                r["decision"].get("model", ""), r["decision"].get("manufacturer")
            ):
                r["decision_before_quality_gate"] = r["decision"]
                r["decision"] = {
                    "status": "review",
                    "reason": "possible_glued_generation",
                    "policy": "domestic-quality-v1",
                }
            status = r["decision"]["status"]
            counts[status] += 1
            by_category[r.get("category_name") or "UNKNOWN"][status] += 1
            by_manufacturer[
                r["decision"].get("manufacturer") or r.get("manufacturer") or "UNKNOWN"
            ][status] += 1
            if r["eligible_price_year"]:
                eligible[status] += 1
            if r["operating_hours"] is not None:
                hours[status] += 1
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    snapshots = json.loads((root / "prepared-v1/snapshot-manifest.json").read_text())
    for name, entry in snapshots.items():
        if (
            hashlib.sha256((root / (name + ".jsonl.gz")).read_bytes()).hexdigest()
            != entry["sha256"]
        ):
            raise ValueError("Original snapshot changed")
    report = {
        "policy": POLICY,
        "hours_extractions_corrected": corrected_hours,
        "final_revalidation_rejected_groups": revalidation_rejections,
        "normalization_code_sha256": {
            name: hashlib.sha256(
                (Path(__file__).parent / name).read_bytes()
            ).hexdigest()
            for name in [
                "finalize_retraining.py",
                "domestic_review.py",
                "ai_normalization_review.py",
                "prepare_retraining.py",
            ]
        },
        "source": "domestic_green_only",
        "rows": sum(counts.values()),
        "status_rows": dict(counts),
        "by_category": {k: dict(v) for k, v in by_category.items()},
        "by_manufacturer": {k: dict(v) for k, v in by_manufacturer.items()},
        "eligible_status_rows": dict(eligible),
        "hours_status_rows": dict(hours),
        "ai_batches": batches,
        "ai_reused_groups": reused_groups,
        "ai_processed_groups": len(decisions),
        "locally_held_groups": len(held),
        "pending_groups": len(pending),
        "original_snapshot_hashes_verified": True,
        "production_db_mutations": 0,
        "normalized_sha256": hashlib.sha256(
            (out / "rows.jsonl.gz").read_bytes()
        ).hexdigest(),
    }
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
    for p in out.iterdir():
        p.chmod(0o600)
    print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("root")
    a = p.parse_args()
    finalize(a.root)
