"""Audit a fixed domestic listing snapshot against an immutable specification catalog."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime
import gzip
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
from statistics import median

from crawl.deal_comparisons import HOUR_FIELD, NOT_FOR_SALE, PART_CATEGORY, SOURCE_SITE, confirmed_price
from prediction.ai_normalization_review import POLICY, validate
from prediction.domestic_review import MAKERS, suspicious_generation
from prediction.listing_insights import listing_model_identity, listing_operating_hours
from prediction.prepare_retraining import load, manufacturer, norm, obj, safe


CATEGORIES = {"굴착기": "excavator", "도저": "dozer"}
FACETS = {
    "operating_weight_kg": "weight",
    "bucket_capacity_m3": "bucket",
    "max_digging_depth_mm": "depth",
    "blade_width_mm": "blade",
}
POWER_TYPES = ("net", "gross", "rated", "unspecified")
OFFICIAL_WEIGHT_RANGES = {
    ("VOLVO", "EC480E"): (
        45_500, 53_300, "https://www.volvoce.com/europe/products/excavators/ec480e/",
    ),
    ("VOLVO", "EC550E"): (
        53_710, 58_000, "https://www.volvoce.com/south-korea/ko-kr/products/excavators/ec550e/",
    ),
}
UNSAFE_SPEC = re.compile(r"uncertain|ocr|suspect|incorrect|pending|source_conflict|source_unit_conflict|reference_ambiguity|source_blank", re.I)


def digest(path):
    with path.open("rb") as stream:
        return sha256(stream.read()).hexdigest()


def dump(path, contents):
    path.write_text(json.dumps(contents, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def maker_key(value):
    spelling = norm(value).replace("_", " ")
    spellings = {
        "VOLVO CE": "VOLVO", "KUBOTA": "KUBOTA", "구보다": "KUBOTA",
        "얀마": "YANMAR", "YANMAR": "YANMAR", "고벨코": "KOBELCO",
        "현대건설기계": "HYUNDAI", "HD현대": "HYUNDAI", "HD HYUNDAI": "HYUNDAI",
        "HD현대건설기계": "HYUNDAI", "HD현대인프라코어": "DEVELON/DOOSAN",
    }
    return spellings.get(spelling) or MAKERS.get(spelling) or manufacturer(spelling)


def exact_token(value, make):
    token = re.sub(r"\s+", "", norm(value).translate(str.maketrans("–—−ㅡᅳ", "-----")))
    if make == "CATERPILLAR":
        token = re.sub(r"^(?:CATERPILLAR|CAT)(?=[MD]?\d)", "", token)
    if re.fullmatch(r"[A-Z0-9][A-Z0-9./-]{1,40}", token) and re.search(r"\d", token):
        return token
    return None


def drive_type(category, model, label=""):
    label = norm(label)
    if category == "dozer":
        return "wheel" if re.search(r"WHEEL|타이어", label) else "crawler"
    if re.search(r"LONG.?REACH|DEMOLITION|FRONTLESS|SHOVEL|DRAGLINE|롱붐|철거용", label):
        return "special"
    if re.search(r"WHEEL|타이어", label) or re.match(r"(?:EW|PW|HW|M)\d|DX\d+W", model):
        return "wheel"
    if re.search(r"CRAWLER|TRACK|궤도|크롤러", label):
        return "crawler"
    return "unknown"


def series_key(make, model, category):
    # Hold neighboring generations/variants together, including CAT D6H/D6K.
    root = re.match(r"(?:[A-Z]+)?\d+(?:\.\d+)?", model)
    return f"{category}:{make}:{root.group() if root else model}"


def compact_facet(values, max_spread):
    spans = [(v["min"], v["max"]) for v in values if 0 < v["min"] <= v["max"]]
    if not spans or max(v[1] for v in spans) / min(v[0] for v in spans) > max_spread:
        return None
    return median(sorted({(lo + hi) / 2 for lo, hi in spans}))


def spec_features(record):
    fields = record["facets"]
    values = {
        alias: compact_facet(fields.get(key, []), 1.18)
        for key, alias in FACETS.items()
    }
    power = fields.get("engine_power_kw", [])
    for kind in POWER_TYPES:
        values[f"power_{kind}"] = compact_facet([v for v in power if v.get("power_type") == kind], 1.12)
    return values


def fact_range(fact, units):
    unit = str(fact.get("unit") or "").strip().lower()
    if unit not in units:
        return None
    raw = str(fact.get("value") or "").strip()
    values = re.split(r"\s*(?:–|—|(?<=\d)-(?=\d)|\bto\b)\s*", raw)
    if len(values) not in (1, 2) or not all(re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?", v) for v in values):
        return None
    values = [v.replace(",", "") for v in values]
    lower, upper = (float(values[0]) * units[unit], float(values[-1]) * units[unit])
    return {"min": lower, "max": upper, "fact_id": fact["fact_id"]}


def reviewed_facts(detail):
    for fact in detail["facts"]:
        if (fact.get("applicable_to_record_model") is not False
                and not UNSAFE_SPEC.search(str(fact.get("verification") or ""))
                and not obj(fact.get("original_fact")).get("conflict_ids")):
            yield fact


def supplemental_features(profile, detail):
    """Recover controlled labels from the existing official catalog without editing it."""
    facts = list(reviewed_facts(detail))
    proof = {}
    if profile["category"] == "excavator" and profile["drive"] == "unknown":
        tracks = next((f for f in facts if re.match(r"^Track shoes?\b", f["attribute"], re.I)), None)
        if tracks:
            profile["drive"] = "crawler"
            proof["drive"] = [tracks["fact_id"]]

    if profile["maker"] == "VOLVO":
        for kind in ("net", "gross"):
            field = f"power_{kind}"
            if profile[field] is not None:
                continue
            values = [fact_range(f, {"kw": 1}) for f in facts
                      if re.match(rf"^{kind}(?:,| power)?\s+ISO\s+(?:9249|14396)\b", f["attribute"], re.I)]
            values = [v for v in values if v]
            if (power := compact_facet(values, 1.12)) is not None:
                profile[field] = power
                proof[field] = [v["fact_id"] for v in values]
        if profile["weight"] is None:
            values = [fact_range(f, {"kg": 1, "t": 1000}) for f in facts
                      if re.fullmatch(r"Cover (?:operating[- ])?mass(?: range)?", f["attribute"], re.I)]
            values = [v for v in values if v]
            if (mass := compact_facet(values, 1.32)) is not None:
                profile["weight"] = mass
                proof["weight"] = [v["fact_id"] for v in values]

    official_range = OFFICIAL_WEIGHT_RANGES.get((profile["maker"], profile["model"]))
    if profile["weight"] is None and official_range:
        low, high, source = official_range
        profile["weight"] = (low + high) / 2
        proof["weight"] = [source]

    if profile["weight"] is None and profile["maker"] == "CATERPILLAR" and profile["category"] == "dozer":
        values = []
        for fact in facts:
            if fact["attribute"] != "Approximate machine weight" or fact.get("applicable_to_record_model") is not True:
                continue
            configuration = str(fact.get("configuration") or "").split("원문 모델·일련번호·연도: ")[-1]
            if not re.match(rf"^{re.escape(profile['model'])}(?:\s|$)", configuration, re.I):
                continue
            if re.search(r"\b(?:LGP|XL|XR|XW|SII|SIII|SERIES|II|III|IV)\b", configuration, re.I):
                continue
            value = fact_range(fact, {"kg": 1})
            if value:
                values.append(value)
        if (weight := compact_facet(values, 1.18)) is not None:
            profile["weight"] = weight
            profile["weight_basis"] = "approx_machine"
            proof["weight"] = [v["fact_id"] for v in values]
    return proof


def read_catalog(root, supplement=False):
    pointer = json.loads((root / "current.json").read_text())
    snapshot = pointer["snapshot_id"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", snapshot):
        raise ValueError("Invalid specification snapshot identifier")
    index_path = root / snapshot / "index.json"
    manifest_path = root / snapshot / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    entry = next(f for f in manifest["files"] if f["path"] == "index.json")
    if digest(manifest_path) != pointer["manifest_sha256"] or digest(index_path) != entry["sha256"]:
        raise ValueError("Specification index integrity mismatch")
    contents = json.loads(index_path.read_text())
    if contents["snapshot_id"] != snapshot or manifest["snapshot_id"] != snapshot:
        raise ValueError("Specification snapshot mismatch")
    profiles = defaultdict(list)
    entries = {entry["path"]: entry["sha256"] for entry in manifest["files"]}
    for record in contents["models"]:
        if record["record_kind"] != "individual_model" or record["is_assembly"] or record["category"] not in CATEGORIES:
            continue
        maker = maker_key(record["manufacturer"])
        token = exact_token(record["model_name"], maker)
        if not token:
            continue
        category = CATEGORIES[record["category"]]
        profile = {
            "id": record["id"], "maker": maker, "model": token, "category": category,
            "drive": drive_type(category, token, record["original_category"]),
            "lgp": "LGP" in token, "weight_basis": "operating", **spec_features(record),
        }
        if supplement and (maker in ("VOLVO", "CATERPILLAR") or profile["drive"] == "unknown"):
            detail_relative = f"models/{record['id']}.json.gz"
            detail_path = root / snapshot / detail_relative
            if digest(detail_path) != entries[detail_relative]:
                raise ValueError("Specification record integrity mismatch")
            with gzip.open(detail_path, "rt", encoding="utf-8") as handle:
                detail = json.load(handle)
            profile["supplemental_evidence"] = supplemental_features(profile, detail)
        profiles[(maker, token)].append(profile)
    return snapshot, profiles


def cached_decisions(directory):
    approvals = {}
    conflicts = set()
    for path in directory.glob("*.json"):
        payload = json.loads(path.read_text())
        if not isinstance(payload, dict) or payload.get("policy") != POLICY:
            continue
        for key, value in payload.get("decisions", {}).items():
            if value.get("status") != "approved_ai_verified":
                continue
            if key in approvals and approvals[key] != value:
                conflicts.add(key)
            approvals[key] = value
    return {key: value for key, value in approvals.items() if key not in conflicts}


def identify(record, raw, detail, approvals, profiles):
    source = obj(raw.get("source"))
    original_make = record.get("manufacturer") or detail.get("제작사") or source.get("manufacturer") or source.get("brand")
    make = maker_key(original_make)
    explicit = record.get("model_name") or source.get("model")
    detail_name = detail.get("모델명")
    identity = listing_model_identity({
        "manufacturer": make, "modelName": explicit, "detailModelName": detail_name,
        "crawlerModelName": record.get("model_norm"),
    })
    if identity:
        return identity, "rule"
    old_fields = [safe(v) for v in (record.get("model_name"), detail_name, source.get("model")) if v]
    evidence = {
        "manufacturer": manufacturer(original_make), "category": safe(record.get("category_name")),
        "model_fields": sorted(set(old_fields)), "previous_model_norm": safe(record.get("model_norm")),
    }
    if not old_fields:
        evidence["title"] = safe(record.get("listing_name") or source.get("title"))
    key = sha256(json.dumps(evidence, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    approved = approvals.get(key)
    if approved and not suspicious_generation(approved["model"], approved["manufacturer"]):
        item = {k: approved[k] for k in ("model", "evidence", "reason")}
        checked = validate({**item, "status": "verified"}, {"evidence": evidence})
        if approved == checked:
            return approved["model_identity"], "cached_verified"
    # Allow new manufacturers or older aliases only when the original structured fields exactly agree.
    names = [v for v in (record.get("model_name"), detail_name, source.get("model")) if v]
    tokens = {exact_token(v, make) for v in names}
    if make and len(tokens) == 1 and None not in tokens:
        token = next(iter(tokens))
        prior = exact_token(record.get("model_norm"), make)
        if (make, token) in profiles and not suspicious_generation(token, make) and (not prior or token == prior):
            return f"{make}::{token}", "structured_exact"
    return None, "unresolved"


def match_profile(profiles, make, model, category, drive):
    matches = profiles.get((make, model), [])
    if not matches:
        return None, "catalog_missing"
    within_category = [row for row in matches if row["category"] == category]
    if not within_category:
        return None, "category_conflict"
    if drive != "unknown":
        within_category = [row for row in within_category if row["drive"] in (drive, "unknown")]
    if not within_category:
        return None, "drive_conflict"
    if len(within_category) != 1:
        return None, "catalog_ambiguous"
    return within_category[0], "exact"


def eligible_row(record, detail, raw, observed):
    trade = " ".join(str(v or "") for v in (detail.get("구분"), raw.get("trade_type"), record.get("status")))
    # A sold listing's explicitly published historical asking price remains valid; exclude wanted and rental ads.
    if NOT_FOR_SALE.search(trade) and re.search(r"삽니다|구매|임대|렌탈", trade):
        return None, "not_sale"
    kind = norm(raw.get("price_kind") or raw.get("price_basis"))
    if re.search(r"BID|RENT|PER_DAY|PER_MONTH", kind):
        return None, "not_sale"
    amount = confirmed_price(detail.get("가격") or record.get("price"), record.get("price_krw"))
    if amount is None:
        return None, "unverified_price"
    year_match = re.match(r"^(19\d{2}|20\d{2})(?:[. /년-]|$)", norm(record.get("manufactured_ym")))
    if not year_match or not 1970 <= int(year_match[1]) <= observed.year + 1:
        return None, "invalid_year"
    return (amount, int(year_match[1])), "valid"


def private_key(value):
    return sha256(str(value).encode()).hexdigest()


def audit(snapshot_file, catalog_root, output, reviews=None, supplement=False):
    os.umask(0o077)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    version, profiles = read_catalog(catalog_root, supplement)
    approvals = cached_decisions(reviews) if reviews else {}
    counts = defaultdict(Counter)
    listing_models = defaultdict(set)
    usable_models = defaultdict(set)
    eligible_assets = defaultdict(set)
    missing = Counter()
    spot = defaultdict(dict)
    source_names = Counter()
    with gzip.open(output / "observations.jsonl.gz", "wt", encoding="utf-8") as stream:
        for row in load(snapshot_file):
            if row["source_site"] != SOURCE_SITE:
                continue
            source_names[str(row.get("category_name") or "")] += 1
            label = re.sub(r"\s+", "", str(row.get("category_name") or ""))
            category = "excavator" if re.search(r"굴[삭착]기", label) else "dozer" if re.search(r"불도[져저자]|^도[져저자](?:식|$)", label) else None
            if not category or PART_CATEGORY.search(label):
                continue
            totals = counts[category]
            totals["listings"] += 1
            raw = obj(row.get("raw_json"))
            detail = obj(raw.get("detail"))
            identity, rule = identify(row, raw, detail, approvals, profiles)
            totals[f"identity_{rule}"] += 1
            profile = None
            drive = "unknown"
            if identity:
                make, model = identity.split("::", 1)
                drive = drive_type(category, model, label)
                profile, result = match_profile(profiles, make, model, category, drive)
                totals[f"match_{result}"] += 1
                if result in ("catalog_missing", "catalog_ambiguous", "drive_conflict", "category_conflict"):
                    missing[(category, result, identity)] += 1
                if profile:
                    listing_models[category].add(identity)
                    spot[category].setdefault(identity, {
                        "identity": identity, "catalog_model": profile["model"], "specification_id": profile["id"],
                        "drive": profile["drive"], "method": rule,
                    })
            try:
                observed = datetime.fromisoformat(str(row.get("crawled_at") or ""))
            except ValueError:
                totals["missing_observation_timestamp"] += 1
                continue
            ready, reason = eligible_row(row, detail, raw, observed)
            totals[f"price_{reason}"] += 1
            if profile and ready:
                totals["exact_price_year"] += 1
            if not identity or not ready:
                continue
            totals["normalized_price_year"] += 1
            ask, year = ready
            hour_fields = [str(v) for k, v in detail.items() if HOUR_FIELD.fullmatch(re.sub(r"\s+", "", k))]
            if raw.get("operating_hours") is not None:
                hour_fields.append(str(raw["operating_hours"]))
            hours = listing_operating_hours({
                "hourFields": hour_fields, "description": row.get("description"), "title": row.get("listing_name"),
            })
            if hours is not None:
                totals["valid_operating_hours"] += 1
            seller = norm(row.get("contact") or row.get("seller"))
            asset = private_key(f"{seller}|{identity}|{year}") if seller else private_key(row.get("pid") or row.get("detail_url") or row["id"])
            features = {name: None for name in [*FACETS.values(), *(f"power_{kind}" for kind in POWER_TYPES)]}
            if profile:
                features.update({name: profile[name] for name in features})
                if drive == "unknown":
                    drive = profile["drive"]
            priced_spec = bool(profile and drive != "unknown" and features["weight"] and any(features[f"power_{kind}"] for kind in POWER_TYPES))
            if priced_spec:
                totals["modelable_spec_price_year"] += 1
                usable_models[category].add(identity)
                eligible_assets[category].add(asset)
                if profile.get("supplemental_evidence"):
                    totals["supplemental_evidence_rows"] += 1
            item = {
                "source_id": row["id"], "entity": asset, "seller_key": private_key(seller) if seller else None,
                "date": observed.date().isoformat(), "model_identity": identity,
                "maker": make, "model": model, "series": series_key(make, model, category),
                "category": category, "drive": drive, "lgp": int("LGP" in model),
                "weight_basis": profile["weight_basis"] if profile else None,
                "specification_id": profile["id"] if profile else None, "spec_eligible": priced_spec,
                "manufactured_year": year, "age": max(0, observed.year - year), "operating_hours": hours,
                "price_krw": ask, **features,
            }
            stream.write(json.dumps(item, ensure_ascii=False) + "\n")
    report = {
        "catalog_snapshot": version, "source_sha256": digest(snapshot_file),
        "supplemented": supplement,
        "category_counts": {k: dict(v) for k, v in counts.items()},
        "distinct_exact_models": {k: len(v) for k, v in listing_models.items()},
        "distinct_eligible_models": {k: len(v) for k, v in usable_models.items()},
        "distinct_eligible_assets": {k: len(v) for k, v in eligible_assets.items()},
        "supplemental_sources": [
            {"id": item["id"], "model": item["model"], "manufacturer": item["maker"], "facts": item["supplemental_evidence"]}
            for candidates in profiles.values() for item in candidates if item.get("supplemental_evidence")
        ],
        "domestic_categories": source_names.most_common(),
        "top_unmatched": [{"category": cat, "status": status, "model": model, "rows": value}
                          for (cat, status, model), value in missing.most_common(45)],
        "mapping_examples": {k: list(sorted(v.values(), key=lambda item: item["identity"])[::max(1, len(v) // 12)])[:12]
                             for k, v in spot.items()},
    }
    dump(output / "matching-audit.json", report)
    print(json.dumps({k: report[k] for k in ("catalog_snapshot", "category_counts", "distinct_exact_models", "distinct_eligible_models", "distinct_eligible_assets")}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--cached-reviews", type=Path)
    parser.add_argument("--supplement-approved-facts", action="store_true")
    args = parser.parse_args()
    audit(args.snapshot, args.catalog, args.output, args.cached_reviews, args.supplement_approved_facts)
