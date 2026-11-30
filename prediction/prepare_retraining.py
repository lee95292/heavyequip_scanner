"""Build a non-destructive, row-linked review dataset from a server JSONL snapshot."""

import argparse, collections, gzip, hashlib, json, re, unicodedata
from pathlib import Path


def norm(v):
    return re.sub(
        r"\s+", " ", unicodedata.normalize("NFKC", str(v or "")).upper()
    ).strip()


def number(v):
    try:
        n = float(str(v).replace(",", "").strip())
        return n if n == n and abs(n) != float("inf") else None
    except (TypeError, ValueError):
        return None


def obj(v):
    try:
        return json.loads(v) if isinstance(v, str) else v or {}
    except (ValueError, TypeError):
        return {}


def load(p):
    with gzip.open(p, "rt", encoding="utf-8") as f:
        for line in f:
            yield json.loads(line)


def manufacturer(v):
    s = norm(v)
    for brand, names in {
        "CATERPILLAR": [
            "CAT",
            "CATERPILLAR",
            "캐터필러",
            "캐타필라",
            "캐터필라",
            "카타필라",
            "카타필러",
        ],
        "VOLVO": ["VOLVO", "볼보"],
        "DEVELON/DOOSAN": ["DOOSAN", "DEVELON", "두산", "대우", "DAEWOO", "디벨론"],
        "HYUNDAI": ["HYUNDAI", "현대", "현대중공업"],
        "KOMATSU": ["KOMATSU", "코마츠", "고마츠"],
        "HITACHI": ["HITACHI", "히타치"],
        "KOBELCO": ["KOBELCO", "코벨코"],
        "KUBOTA": ["KUBOTA", "구보다", "쿠보타"],
    }.items():
        if s in names:
            return brand
    return s


def safe(v):
    s = norm(v)
    s = re.sub(
        r"https?://\S+|[\w.+-]+@[\w.-]+|\b\d{2,4}[- ]\d{3,4}[- ]\d{4}\b",
        "[REDACTED]",
        s,
        flags=re.I,
    )
    return s[:180]


def prepare(root, index):
    root = Path(root)
    run = root / "prepared-v1"
    run.mkdir(mode=0o700, exist_ok=False)
    manifest = {}
    for name in ["listings", "equipment_models", "listing_model_matches"]:
        p = root / (name + ".jsonl.gz")
        manifest[name] = {
            "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
            "rows": sum(1 for _ in load(p)),
        }
    (run / "snapshot-manifest.json").write_text(json.dumps(manifest, indent=2))
    registry = collections.defaultdict(set)
    for m in json.loads(Path(index).read_text())["models"]:
        registry[norm(m["model_name"]).replace(" ", "")].add(
            (manufacturer(m["manufacturer"]), norm(m["model_name"]))
        )
    for m in load(root / "equipment_models.jsonl.gz"):
        if m.get("source_type") == "official" and m.get("manufacturer"):
            registry[norm(m["canonical_model"]).replace(" ", "")].add(
                (manufacturer(m["manufacturer"]), norm(m["canonical_model"]))
            )
    groups = {}
    stats = collections.defaultdict(collections.Counter)
    prices = collections.defaultdict(collections.Counter)
    with gzip.open(run / "rows.jsonl.gz", "wt", encoding="utf-8") as out:
        for r in load(root / "listings.jsonl.gz"):
            site = r.get("source_site") or "UNKNOWN"
            s = stats[site]
            s["rows"] += 1
            raw = obj(r.get("raw_json"))
            detail = raw.get("detail") or {}
            source = raw.get("source") or {}
            make = manufacturer(
                r.get("manufacturer")
                or detail.get("제작사")
                or source.get("manufacturer")
                or source.get("brand")
            )
            # Structured source names outrank previously inferred model_norm. Preserve all evidence.
            evidence = [
                safe(v)
                for v in [
                    r.get("model_name"),
                    detail.get("모델명"),
                    source.get("model"),
                ]
                if v
            ]
            prior = safe(r.get("model_norm"))
            title = safe(r.get("listing_name") or source.get("title"))
            s["missing_model_norm"] += not bool(prior)
            y = norm(r.get("manufactured_ym") or source.get("year"))
            match = re.match(r"^(19\d{2}|20\d{2})(?:[. /년-]|$)", y)
            year = int(match[1]) if match and 1970 <= int(match[1]) <= 2027 else None
            hours = number(raw.get("operating_hours"))
            # Structured crawler field has already applied site-specific unit conversion.
            if hours is not None and not 0 <= hours <= 200000:
                hours = None
            price = number(r.get("price_krw"))
            s["valid_year"] += year is not None
            s["hours_present"] += hours is not None
            valid_price = price is not None and 1000000 <= price <= 10000000000
            prices[site][str(price)] += 1
            kind = norm(raw.get("price_kind") or raw.get("price_basis") or "")
            if any(x in kind for x in ["BID", "RENT", "PER_DAY", "PER_MONTH"]):
                valid_price = False
            # Placeholder prices are only reported here, not silently interpreted as sale values.
            s["valid_price_range"] += valid_price
            s["price_year_eligible"] += bool(valid_price and year)
            ev = {
                "manufacturer": make,
                "category": safe(r.get("category_name")),
                "model_fields": sorted(set(evidence)),
                "previous_model_norm": prior,
            }
            # Send title only if structured model evidence is missing; full description/contact never leaves server.
            if not evidence:
                ev["title"] = title
            key = hashlib.sha256(
                json.dumps(ev, ensure_ascii=False, sort_keys=True).encode()
            ).hexdigest()
            group = groups.setdefault(
                key,
                {
                    "id": key,
                    "evidence": ev,
                    "row_count": 0,
                    "candidate_rows": 0,
                    "candidates": [],
                    "decision": "pending",
                },
            )
            group["row_count"] += 1
            group["candidate_rows"] += bool(valid_price and year)
            candidates = set()
            for name in evidence:
                keyname = name.replace(" ", "")
                if make == "CATERPILLAR":
                    keyname = re.sub(r"^(CATERPILLAR|CAT)", "", keyname)
                candidates.update(
                    (a, b) for a, b in registry.get(keyname, ()) if a == make
                )
            group["candidates"] = [
                {"manufacturer": a, "model": b} for a, b in sorted(candidates)
            ]
            out.write(
                json.dumps(
                    {
                        "source_id": r["id"],
                        "review_id": key,
                        "source_site": site,
                        "model_original": r.get("model_name"),
                        "model_norm_original": r.get("model_norm"),
                        "manufacturer": make,
                        "manufactured_year": year,
                        "operating_hours": hours,
                        "price_krw": price,
                        "eligible_price_year": bool(valid_price and year),
                        "price_kind": kind,
                        "posted_at": str(r.get("posted_at") or ""),
                        "crawled_at": str(r.get("crawled_at") or ""),
                        "pid": r.get("pid"),
                        "url_hash": hashlib.sha256(
                            str(r.get("detail_url") or "").encode()
                        ).hexdigest(),
                        "owner_hash": hashlib.sha256(
                            norm(r.get("contact") or r.get("seller")).encode()
                        ).hexdigest()
                        if r.get("contact") or r.get("seller")
                        else None,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    group_list = sorted(groups.values(), key=lambda x: (-x["candidate_rows"], x["id"]))
    (run / "review-groups.json").write_text(
        json.dumps(group_list, ensure_ascii=False, indent=2)
    )
    report = {
        "snapshot": manifest,
        "sources": {k: dict(v) for k, v in stats.items()},
        "unique_groups": len(groups),
        "groups_with_price_year": sum(g["candidate_rows"] > 0 for g in group_list),
        "groups_with_unique_catalog_candidate": sum(
            len(g["candidates"]) == 1 for g in group_list
        ),
        "top_prices": {k: v.most_common(12) for k, v in prices.items()},
        "approved_rows": 0,
        "raw_mutations": 0,
    }
    (run / "diagnosis.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2)
    )
    for p in run.iterdir():
        p.chmod(0o600)
    print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("root")
    p.add_argument("index")
    a = p.parse_args()
    prepare(a.root, a.index)
