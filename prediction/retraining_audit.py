"""Read-only CSV audit and deduplicated AI review queue. Never approves labels.
Run: python3 -m prediction.retraining_audit snapshot.csv --output NEW_DIRECTORY
No network, database writes, model promotion or training occurs here.
"""

from __future__ import annotations
import argparse
import collections
import csv
import datetime as dt
import hashlib
import json
import math
import re
import unicodedata
from pathlib import Path
from statistics import median

VERSION = "review-queue-v1"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def surface(value):
    """Formatting candidate only: preserve decimal, hyphen, slash and variants."""
    text = unicodedata.normalize("NFKC", str(value or "")).strip().upper()
    return re.sub(r"\s+", " ", text)


def safe_label(value):
    text = surface(value)
    # Do not send prose, seller contacts, URLs or listing bodies to the AI service.
    if len(text) > 64 or re.search(r"https?://|@|\d{2,4}[- ]\d{3,4}[- ]\d{4}", text):
        return ""
    if not re.fullmatch(r"[A-Z0-9가-힣 .()/+_-]*", text):
        return ""
    return text


def number(value):
    try:
        v = float(str(value).replace(",", "").strip())
        return v if v == v and abs(v) != float("inf") else None
    except (ValueError, TypeError):
        return None



PRICE_OUTLIER_POLICY = {
    "method": "same_model_near_year_log_mad",
    "year_radius": 2,
    "minimum_peers": 8,
    "minimum_price_ratio": 2.5,
    "mad_multiplier": 4.5,
    "mad_scale": 1.4826,
}


def filter_training_price_outliers(rows):
    """Flag unusually priced ads using only other training ads for the same model."""
    policy = PRICE_OUTLIER_POLICY
    groups = collections.defaultdict(list)
    for row in rows:
        groups[row["model_identity"]].append(row)

    findings = {}
    for group in groups.values():
        if len(group) <= policy["minimum_peers"]:
            continue
        by_year = collections.defaultdict(list)
        for row in group:
            by_year[row["manufactured_year"]].append(
                (row["source_id"], math.log(row["price_krw"]))
            )
        decisions = {}
        radius = policy["year_radius"]
        for row in group:
            source_id = row["source_id"]
            year = row["manufactured_year"]
            peers = [
                value
                for peer_year in range(year - radius, year + radius + 1)
                for peer_id, value in by_year[peer_year]
                if peer_id != source_id
            ]
            if len(peers) < policy["minimum_peers"]:
                continue
            center = median(peers)
            deviation = median(abs(price - center) for price in peers)
            threshold = max(
                math.log(policy["minimum_price_ratio"]),
                policy["mad_multiplier"] * policy["mad_scale"] * deviation,
            )
            difference = math.log(row["price_krw"]) - center
            if abs(difference) > threshold:
                decisions[source_id] = {
                    "source_id": source_id,
                    "model_identity": row["model_identity"],
                    "manufactured_year": year,
                    "price_krw": row["price_krw"],
                    "peer_count": len(peers),
                    "peer_center_krw": round(math.exp(center)),
                    "threshold_price_ratio": round(math.exp(threshold), 4),
                    "direction": "high" if difference > 0 else "low",
                }
        # A mixed or bimodal group can disagree with itself. Keep the group in
        # that case, as well as groups that would lose their reference support.
        if len(decisions) * 4 <= len(group) and len(group) - len(decisions) >= policy["minimum_peers"]:
            findings.update(decisions)

    return [row for row in rows if row["source_id"] not in findings], list(findings.values())


def summarize(rows, current_year):
    counts = collections.Counter()
    by_model = collections.Counter()
    dates = []
    ids = collections.Counter()
    for row in rows:
        counts["rows"] += 1
        price = number(row.get("price_krw"))
        counts["valid_price_1m_to_10b"] += (
            price is not None and 1_000_000 <= price <= 10_000_000_000
        )
        raw_year = str(row.get("manufactured_year") or row.get("manufactured_ym") or "")
        match = re.fullmatch(
            r"(\d{4})(?:[-./년 ](?:0?[1-9]|1[0-2])월?)?", raw_year.strip()
        )
        valid_year = bool(match and 1970 <= int(match[1]) <= current_year + 1)
        counts["valid_year"] += valid_year
        counts["price_and_year_candidate_rows"] += bool(
            valid_year and price is not None and 1_000_000 <= price <= 10_000_000_000
        )
        counts["missing_model_norm"] += not bool(surface(row.get("model_norm")))
        counts["missing_model_name"] += not bool(surface(row.get("model_name")))
        counts["model_name_norm_disagreement"] += bool(
            surface(row.get("model_name"))
            and surface(row.get("model_norm"))
            and surface(row["model_name"]) != surface(row["model_norm"])
        )
        hours = number(row.get("operating_hours"))
        counts["valid_explicit_operating_hours"] += (
            hours is not None and 0 <= hours <= 200_000
        )
        if row.get("source_listing_id"):
            ids[row["source_listing_id"]] += 1
        by_model[
            (surface(row.get("manufacturer")), surface(row.get("model_norm")))
        ] += 1
        date = str(row.get("crawled_at") or "")
        if re.match(r"^\d{4}-\d{2}-\d{2}", date):
            dates.append(date)
    return {
        "counts": dict(counts),
        "duplicate_source_ids": sum(v - 1 for v in ids.values()),
        "crawl_date_min": min(dates, default=None),
        "crawl_date_max": max(dates, default=None),
        "model_counts": [
            {"manufacturer": k[0], "source_model_norm": k[1], "rows": v}
            for k, v in sorted(by_model.items())
        ],
        "notes": [
            "Candidate counts are not verified training rows.",
            "Operating hours counts cover the explicit CSV field only; nested raw JSON has not been extracted.",
            "Source model_norm is not assumed to be validated.",
            "No currency conversion is inferred.",
        ],
    }


def review_groups(rows):
    groups = {}
    withheld = 0
    for row in rows:
        keys = ("manufacturer", "category_name", "model_name", "model_norm")
        evidence = {key: safe_label(row.get(key)) for key in keys}
        if any(str(row.get(key) or "").strip() and not evidence[key] for key in keys):
            withheld += 1
            continue
        if not evidence["model_name"] and not evidence["model_norm"]:
            withheld += 1
            continue
        key = digest(
            json.dumps(
                {"version": VERSION, "evidence": evidence},
                ensure_ascii=False,
                sort_keys=True,
            ).encode()
        )
        item = groups.setdefault(
            key,
            {
                "id": key,
                "evidence": evidence,
                "source_ids": [],
                "status": "pending_review",
            },
        )
        item["source_ids"].append(str(row.get("source_listing_id") or ""))
    return list(groups.values()), withheld


def prepare(source, output, current_year, batch_size=100):
    if not 1 <= batch_size <= 100:
        raise ValueError("batch_size must be 1..100")
    source = Path(source).resolve()
    output = Path(output).resolve()
    before = digest(source.read_bytes())
    with source.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not {"source_listing_id", "model_name", "model_norm", "price_krw"} <= set(
            reader.fieldnames or []
        ):
            raise ValueError("Expected exported listings CSV schema")
        rows = list(reader)
    if digest(source.read_bytes()) != before:
        raise RuntimeError("Source changed during audit")
    output.mkdir(parents=True, exist_ok=False)
    output.chmod(0o700)

    def write(name, payload):
        p = output / name
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        p.chmod(0o600)

    groups, withheld = review_groups(rows)
    report = summarize(rows, current_year)
    report.update(
        source_sha256=before,
        source_file=str(source),
        policy_version=VERSION,
        distinct_review_groups=len(groups),
        withheld_for_local_review=withheld,
        batch_size=batch_size,
        planned_requests=(len(groups) + batch_size - 1) // batch_size,
        api_requests_sent=0,
        normalization_approved_rows=0,
    )
    write("diagnosis.json", report)
    write("review-source-map.json", groups)
    for start in range(0, len(groups), batch_size):
        write(
            f"batch-{start // batch_size + 1:05}.json",
            {
                "policy_version": VERSION,
                "items": [
                    {"id": g["id"], "evidence": g["evidence"]}
                    for g in groups[start : start + batch_size]
                ],
            },
        )
    write(
        "execution-policy.json",
        {
            "base_url": "https://aiapi.mglee.dev/v1",
            "batch_size": batch_size,
            "max_concurrency": 1,
            "minimum_interval_seconds": 60,
            "max_attempts_per_batch": 3,
            "cache_identity": [
                "policy_version",
                "API_model",
                "prompt_hash",
                "evidence_hash",
            ],
            "approval_policy": "AI output is a proposal; require source evidence and deterministic identity checks. Ambiguous labels stay withheld.",
            "feature_contract": [
                "canonical_model_identity",
                "manufactured_year",
                "operating_hours_optional",
            ],
            "raw_source_writes": False,
            "automatic_promotion": False,
        },
    )
    return report


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("csv", type=Path)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument(
        "--current-year",
        type=int,
        default=dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).year,
    )
    args = p.parse_args()
    print(
        json.dumps(
            prepare(args.csv, args.output, args.current_year), ensure_ascii=False
        )
    )
