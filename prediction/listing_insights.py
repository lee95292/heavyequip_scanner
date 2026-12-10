"""Match new listings and summarize training prices without disclosing raw rows."""

from collections import defaultdict
import math
import re
from statistics import median, quantiles

from prediction.domestic_review import MAKERS, extract_hours, model_token, suspicious_generation
from prediction.prepare_retraining import manufacturer, norm

# These descriptions identify fitted options or sale copy, not model suffixes.
_OPTION = r"(?:코끼리집게|코집게|코집|회전링크|회링|회전라인|회라|집게|본바가지|새하부|특A급|특A|특급|특|저가동|풀셋|풀세트)"
_OPTION_SUFFIX = re.compile(rf"[\s_,/().-]*(?:{_OPTION}[\s_,/().-]*)+$")
_HOUR_FIELD = re.compile(r"\s*(\d[\d,]*(?:\.\d+)?)\s*(만)?\s*(?:시간|HOURS?|HRS?|H)?\s*")
_YEAR = re.compile(r"^(19\d{2}|20\d{2})(?:[. /년-]|$)")


def listing_model_identity(record):
    maker_text = norm(record.get("manufacturer"))
    make = MAKERS.get(maker_text, manufacturer(maker_text))
    names = [norm(record.get(k)) for k in ("modelName", "detailModelName") if record.get(k)]
    if not make or not names:
        return None
    tokens = {model_token(name, make) or model_token(_OPTION_SUFFIX.sub("", name), make) for name in names}
    if None in tokens or len(tokens) != 1:
        return None
    token = tokens.pop()
    crawler_token = model_token(record.get("crawlerModelName"), make)
    if suspicious_generation(token, make):
        return None
    # A crawler match that disagrees can signal a more specific variant in the title.
    # A weaker base-code match does not override an explicit, fuller source code.
    if crawler_token and not token.startswith(crawler_token):
        return None
    return f"{make}::{token}"


def listing_operating_hours(record):
    fields = []
    for field in record.get("hourFields") or []:
        text = norm(field)
        match = _HOUR_FIELD.fullmatch(text)
        if match:
            value = float(match[1].replace(",", "")) * (10_000 if match[2] else 1)
            if 0 < value <= 200_000:
                fields.append(f"가동시간: {value:.6f}시간")
        elif any(character.isdigit() for character in text) and not re.search(r"KM|킬로|키로", text):
            fields.append(f"가동시간: {text}")
    evidence = " | ".join([*fields, record.get("description") or "", record.get("title") or ""])
    hours = extract_hours(evidence)
    return hours if hours and hours > 0 else None


def listing_features(record):
    identity = listing_model_identity(record)
    year = _YEAR.match(norm(record.get("manufacturedYm")))
    hours = listing_operating_hours(record)
    if identity is None:
        return None, "unmatchedModel"
    if year is None or hours is None:
        return None, "missingYearOrHours"
    return {
        "model_identity": identity,
        "model_norm": identity.split("::", 1)[1],
        "manufactured_year": int(year[1]),
        "operating_hours": hours,
    }, None


def summarize_training_prices(members, models):
    ranked = sorted(models, key=lambda model: (-model["sampleCount"], model["modelName"], model["id"]))[:20]
    selected = {m["_features"]["model_identity"] for m in ranked}
    groups = defaultdict(lambda: defaultdict(list))
    for row in members:
        if row["split"] == "train" and row["model_identity"] in selected:
            price = int(row["price_krw"])
            if price <= 0:
                raise ValueError("invalid training price")
            groups[row["model_identity"]][int(row["manufactured_year"])].append(price)

    summary = []
    for model in ranked:
        years = groups[model["_features"]["model_identity"]]
        prices = [price for observations in years.values() for price in observations]
        if len(prices) != model["sampleCount"] or not prices:
            raise ValueError("training prices do not match model suggestions")
        low, high = min(prices), max(prices)
        step = next((step for step in (10_000_000, 20_000_000, 50_000_000, 100_000_000, 200_000_000, 500_000_000, 1_000_000_000)
                     if high // step - low // step < 12), max(1, math.ceil(high / 12)))
        counts = defaultdict(int)
        for price in prices:
            counts[price // step * step] += 1
        q1, _, q3 = quantiles(prices, method="inclusive") if len(prices) > 1 else (low, low, low)
        summary.append({
            "id": model["id"], "modelName": model["modelName"], "manufacturer": model["manufacturer"],
            "categoryName": model["categoryName"], "sampleCount": len(prices),
            "minKrw": low, "q1Krw": round(q1), "medianKrw": round(median(prices)), "q3Krw": round(q3), "maxKrw": high,
            "bins": [{"fromKrw": start, "toKrw": start + step, "count": counts[start]}
                     for start in range(low // step * step, high // step * step + 1, step)],
            "years": [{"year": year, "count": len(values), "minKrw": min(values),
                       "medianKrw": round(median(values)), "maxKrw": max(values)}
                      for year, values in sorted(years.items())],
        })
    return summary
