"""Domestic-only review decisions; rule approvals require matching structured evidence.
Unresolved records remain excluded until an audited decision is available.
"""

import argparse, collections, gzip, json, re
from pathlib import Path
from prediction.prepare_retraining import load, norm, manufacturer, number

PREFIXES = {
    "CATERPILLAR": r"(?:D\d|\d{3})",
    "VOLVO": r"(?:EC|EW|ECR|L\d|A\d|SD\d)",
    "HYUNDAI": r"(?:HX|HW|HL|R\d|ROBEX|HDF|\d{2,3}[DBL])",
    "DEVELON/DOOSAN": r"(?:DX|DH|DL|SOLAR|SL\d|[DBG]\d)",
    "KOMATSU": r"(?:PC|PW|WA|D\d|GD)",
    "HITACHI": r"(?:ZX|EX|ZW)",
    "KOBELCO": r"(?:SK|RK|CK)",
    "KUBOTA": r"(?:KX|U\d|RX|KH)",
    "YANMAR": r"(?:VIO|SV|B\d)",
    "BOBCAT": r"(?:S\d|T\d|E\d)",
    "TOYOTA": r"(?:\d{1,2}F[DBG]|F[DBG])",
    "CLARK": r"(?:CRX|GTS|GEX|C\d|E\d|G\d)",
    "SAMSUNG": r"(?:MX|SE)",
}
MAKERS = {
    "두산디벨론": "DEVELON/DOOSAN",
    "두산인프라코어": "DEVELON/DOOSAN",
    "대우두산": "DEVELON/DOOSAN",
    "YANMAR": "YANMAR",
    "얀마": "YANMAR",
    "밥캣": "BOBCAT",
    "BOBCAT": "BOBCAT",
    "도요다": "TOYOTA",
    "도요타": "TOYOTA",
    "토요타": "TOYOTA",
    "클라크": "CLARK",
    "삼성": "SAMSUNG",
}
EXCLUDE = re.compile(r"부속|부품|어태치|버켓|버킷|브레이커|기타장비|^타이어(?:$|\s)")


def model_token(value, make):
    s = re.sub(r"(?<=[A-Z0-9])[–—−ㅡᅳ](?=[A-Z0-9])", "-", norm(value))
    if make == "CATERPILLAR":
        s = re.sub(r"^(?:CATERPILLAR|CAT)\s*(?=\d|D\d)", "", s)
    # Preserve punctuation and variants, allowing only whitespace aliases.
    if not re.fullmatch(
        r"[A-Z0-9][A-Z0-9.\-/]*(?: (?:LGP|XL|XR|XW|LC|LN|LCR|LRR|CR|RR|L|N|ME|FS|CD|SA|SR|II|III|IV|SERIES|2|3))*",
        s,
    ):
        return None
    if len(s) < 3 or len(s) > 40 or not re.search(r"\d", s):
        return None
    if make not in PREFIXES or not re.match(PREFIXES[make], s):
        return None
    return s.replace(" ", "")


def suspicious_generation(model, manufacturer=None):
    # A glued generation such as DX3207 or PC2008 is not evidence for DX320-7/PC200-8.
    # Keep the raw name for review instead of learning it as a different model.
    return bool(
        re.fullmatch(r"(?:DX|DH|DL|SL|HX|HW|R|EC|EW|ECR|PC|ZX|SK)\d{3}[5-9]", model)
        # Four-digit 3-series CAT excavator names can hide a letter/digit typo.
        # Hold these without guessing a correction (e.g. 3450L vs 345DL).
        or (manufacturer == "CATERPILLAR" and re.fullmatch(r"3\d{3}[A-Z]*", model))
    )


def decide(evidence, candidates):
    make = MAKERS.get(evidence["manufacturer"], manufacturer(evidence["manufacturer"]))
    names = evidence["model_fields"]
    if not names:
        return {
            "status": "review",
            "reason": "missing_structured_model",
            "manufacturer": make,
        }
    parsed = [model_token(n, make) for n in names]
    if None in parsed or len(set(parsed)) != 1:
        return {
            "status": "review",
            "reason": "ambiguous_model_fields",
            "manufacturer": make,
        }
    name = parsed[0]
    old = evidence.get("previous_model_norm", "")
    if old and model_token(old, make) != name:
        return {
            "status": "review",
            "reason": "previous_model_disagrees",
            "manufacturer": make,
        }
    return {
        "status": "approved_rule",
        "reason": "structured_model_and_manufacturer_family_agree",
        "manufacturer": make,
        "model": name,
        "model_identity": make + "::" + name,
    }


def extract_hours(text):
    # Require explicit operating-hour context; preserve Korean ten-thousand units.
    text = norm(text)
    numeric = r"(?<![\d.,])(\d[\d,]*(?:\.\d+)?)(?![\d.,])\s*(만)?"
    values = []
    ambiguous = False
    patterns = [
        r"(?:가동\s*시간|사용\s*시간|운행\s*시간|작동\s*시간)\s*[:：]?\s*" + numeric,
        numeric + r"\s*(?:시간\s*(?:사용|가동)|HOURS?\b|HRS?\b)",
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, text):
            if re.match(r"^\s*(?:KM|킬로|키로|년|만원|원)", text[match.end() :]):
                continue
            tail = text[match.end() :]
            if (match[2] and re.match(r"^\s*[0-9천백]", tail)) or re.match(
                r"^\s*(?:시간|HOURS?|HRS?)?\s*(?:[-~～]\s*\d|이상|이하|미만)", tail
            ):
                ambiguous = True
                continue
            value = number(match[1])
            if value is not None:
                value *= 10000 if match[2] else 1
                if 0 <= value <= 200000:
                    values.append(value)
    return values[0] if not ambiguous and len(set(values)) == 1 else None


def run(root):
    root = Path(root)
    out = root / "domestic-v1"
    out.mkdir(mode=0o700, exist_ok=False)
    prepared = {
        r["source_id"]: r
        for r in load(root / "prepared-v1/rows.jsonl.gz")
        if r["source_site"] == "그린중기"
    }
    wanted = {r["review_id"] for r in prepared.values()}
    gs = [
        g
        for g in json.loads((root / "prepared-v1/review-groups.json").read_text())
        if g["id"] in wanted
    ]
    decisions = {g["id"]: decide(g["evidence"], g["candidates"]) for g in gs}
    stats = collections.Counter()
    queue = []
    rules = []
    for g in gs:
        d = decisions[g["id"]]
        if EXCLUDE.search(g["evidence"]["category"]):
            d["status"] = "excluded"
            d["reason"] = "component_or_unsupported_category"
        payload = {
            "id": g["id"],
            "evidence": g["evidence"],
            "proposal": d,
            "rows": g["row_count"],
        }
        (rules if d["status"] == "approved_rule" else queue).append(payload)
    with gzip.open(out / "rows.jsonl.gz", "wt", encoding="utf-8") as f:
        for raw in load(root / "listings.jsonl.gz"):
            if raw["id"] not in prepared:
                continue
            r = prepared[raw["id"]]
            d = decisions[r["review_id"]]
            r["decision"] = d
            hours = extract_hours(raw.get("description") or "")
            r["operating_hours"] = hours
            r["hours_evidence"] = (
                "explicit_description" if hours is not None else "missing"
            )
            # Exclude all components before training, even if a brand/model regex matches.
            r["category_name"] = raw.get("category_name")
            r["eligible_price_year"] = r["eligible_price_year"] and not bool(
                EXCLUDE.search(norm(raw.get("category_name")))
            )
            stats[d["status"]] += 1
            stats["hours_explicit"] += hours is not None
            if r["eligible_price_year"] and d["status"] == "approved_rule":
                stats["rule_eligible_rows"] += 1
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    (out / "rule-decisions.json").write_text(
        json.dumps(rules, ensure_ascii=False, indent=2)
    )
    queue = [g for g in queue if g["proposal"]["status"] == "review"]
    (out / "review-queue.json").write_text(
        json.dumps(queue, ensure_ascii=False, indent=2)
    )
    (out / "decisions.json").write_text(
        json.dumps(decisions, ensure_ascii=False, indent=2)
    )
    report = {
        "rows": len(prepared),
        "counts": dict(stats),
        "rule_groups": len(rules),
        "review_groups": len(queue),
        "review_batches_100": (len(queue) + 99) // 100,
        "raw_mutations": 0,
    }
    (out / "diagnosis.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2)
    )
    for p in out.iterdir():
        p.chmod(0o600)
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("root")
    a = p.parse_args()
    run(a.root)
