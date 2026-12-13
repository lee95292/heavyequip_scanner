"""Prepare compact, price-versioned comparisons for the existing listing row."""

from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
import re
import time
import unicodedata
from urllib.error import URLError
from urllib.request import Request, urlopen

from prediction.listing_insights import listing_features

SOURCE_SITE = "그린중기"
BATCH_SIZE = 64
TARGET_CATEGORY = re.compile(r"굴[삭착]기|불도[져저자]|^도[져저자](?:식|$)")
PART_CATEGORY = re.compile(r"부속|부품|어태치|버킷|버켓|브레이커|중고타이어")
NOT_FOR_SALE = re.compile(r"삽니다|구매|임대|렌탈|판매\s*완료|거래\s*완료")
HOUR_FIELD = re.compile(r"^(?:누적)?(?:가동|사용|운행|작동)(?:시간)?$")
PRICE = re.compile(r"^(?:(\d+(?:\.\d+)?)억(?:(\d+(?:\.\d+)?)만)?원?|(\d+(?:\.\d+)?)만원|(\d+)원)$")
COMPARISON_COLUMNS = {
    "deal_first_date": "DATE NULL",
    "deal_estimate_krw": "BIGINT UNSIGNED NULL",
    "deal_discount_bp": "SMALLINT UNSIGNED NULL",
    "deal_input_hash": "BINARY(16) NULL",
    "deal_details": "JSON NULL",
}
_retry_after = 0.0


def confirmed_price(value, stored):
    text = re.sub(r"[\s,]", "", unicodedata.normalize("NFKC", str(value or "")))
    match = PRICE.fullmatch(text)
    if not match or stored is None:
        return None
    try:
        price = Decimal(match[1] or 0) * 100_000_000 + Decimal(match[2] or match[3] or 0) * 10_000 + Decimal(match[4] or 0)
        return int(price) if price == Decimal(stored) and 1_000_000 <= price <= 10_000_000_000 else None
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None


def _raw_details(record):
    raw = record.get("raw") or record.get("raw_json") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    return raw if isinstance(raw, dict) else {}


def prepare_comparison(record):
    if record.get("source_site") != SOURCE_SITE:
        return None
    group = re.sub(r"\s+", "", str(record.get("category_name") or ""))
    if not TARGET_CATEGORY.search(group) or PART_CATEGORY.search(group):
        return None
    raw = _raw_details(record)
    detail = raw.get("detail") or {}
    if not isinstance(detail, dict):
        detail = {}
    trade = " ".join(str(v or "") for v in (detail.get("구분"), raw.get("trade_type"), record.get("status")))
    if NOT_FOR_SALE.search(trade):
        return None
    price = confirmed_price(detail.get("가격") or record.get("price"), record.get("price_krw"))
    if price is None:
        return None
    hours = [str(value)[:48] for key, value in detail.items() if HOUR_FIELD.fullmatch(re.sub(r"\s+", "", key))]
    if raw.get("operating_hours") is not None:
        hours.append(str(raw["operating_hours"])[:48])
    features, _ = listing_features({
        "manufacturer": record.get("manufacturer") or detail.get("제작사"),
        "modelName": record.get("model_name"),
        "detailModelName": detail.get("모델명"),
        "crawlerModelName": record.get("model_norm"),
        "manufacturedYm": record.get("manufactured_ym"),
        "description": record.get("description"),
        "title": record.get("listing_name"),
        "hourFields": hours,
    })
    if features is None:
        return None
    identity = features["model_identity"]
    maker, model = identity.split("::", 1)
    year, hours = features["manufactured_year"], features["operating_hours"]
    fingerprint = hashlib.sha256(json.dumps([identity, year, hours, price], separators=(",", ":")).encode()).hexdigest()[:32]
    return price, fingerprint, {
        "manufacturer": maker,
        "modelName": model,
        "manufacturedYm": str(year),
        "hourFields": [f"{hours:.6f}"],
    }


def compare_on_service(payload):
    target = os.environ.get("PREDICTION_API_URL", "http://127.0.0.1:5060").rstrip("/") + "/deal-scores"
    request = Request(
        target,
        data=json.dumps(payload, separators=(",", ":")).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=4) as response:
        return json.load(response)


def score_comparisons(records, score=None, *, retrospective=False):
    """One result for each row. Failures on the live crawler leave raw saves intact."""
    global _retry_after
    results = [dict.fromkeys(("deal_estimate_krw", "deal_discount_bp", "deal_input_hash", "deal_details"))
               for _ in records]
    candidates = []
    for index, row in enumerate(records):
        prepared = prepare_comparison(row)
        if prepared:
            ask, fingerprint, evidence = prepared
            results[index]["deal_input_hash"] = fingerprint
            candidates.append((index, ask, {"id": str(index), **evidence}))

    live = score is None
    if live and time.monotonic() < _retry_after:
        return results
    score = score or compare_on_service
    for start in range(0, len(candidates), BATCH_SIZE):
        batch = candidates[start:start + BATCH_SIZE]
        try:
            report = score({"items": [evidence for _, _, evidence in batch]})
            version = report["modelVersion"]
            by_id = {x["id"]: x for x in report["items"]}
            for index, ask, _ in batch:
                result = by_id.get(str(index))
                if not result:
                    continue
                estimate = int(result["predictedPriceKrw"])
                if estimate <= 0:
                    continue
                metadata = {key: result[key] for key in ("modelName", "manufacturer", "sampleCount", "manufacturedYear", "operatingHours")}
                metadata.update(modelVersion=version, retrospective=retrospective)
                results[index].update(
                    deal_estimate_krw=estimate,
                    deal_discount_bp=(estimate - ask) * 10_000 // estimate if ask < estimate else None,
                    deal_details=json.dumps(metadata, ensure_ascii=False, separators=(",", ":")),
                )
        except (OSError, URLError, KeyError, TypeError, ValueError, RuntimeError) as error:
            if not live:
                raise
            _retry_after = time.monotonic() + 60
            print(f"[deals] price service unavailable ({type(error).__name__}); saving listings", flush=True)
            break
    return results
