"""Estimate prices for sparse domestic equipment models using verified peers."""

from dataclasses import dataclass
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.optimize import lsq_linear

from prediction.spec_price_backtest import primary_support, train_primary
from prediction.spec_price_data import POWER_TYPES

SPEC_FIELDS = ["weight", "bucket", "depth", "blade", *(f"power_{p}" for p in POWER_TYPES)]
OPTIONS = {"bucket": (.13, .55), "depth": (.10, .25), "blade": (.16, .30)}
AGE_STARTS = np.array([0., 4., 9., 16., 25.])
AGE_CAPS = np.array([4., 5., 7., 9., 25.])
PROFILES = Path(__file__).with_name("spec_price_transfer_profiles.json")


def enrich(observations, path=PROFILES):
    """Backfill a fixed set of observations without changing identity or prices."""
    rows = observations.copy()
    applied = []
    for profile in json.loads(path.read_text()):
        identity, drive = profile["identity"], profile["drive"]
        category = profile.get("category", "excavator")
        available = rows["model_identity"].eq(identity) & rows["category"].eq(category)
        available &= rows["manufactured_year"].between(profile.get("min_year", 1900), profile.get("max_year", 2099))
        mask = available & (rows["drive"].isin({drive, "unknown"})) & ~rows["spec_eligible"]
        if not mask.any():
            continue
        spec_id = f"oem-transfer:{identity}"
        fields = {
            "spec_eligible": True, "drive": drive, "weight_basis": profile.get("weight_basis", "operating"),
            "specification_id": spec_id, "weight": float(np.mean(profile["weight_kg"])),
        }
        fields.update({f"power_{kind}": profile[f"{kind}_kw"] for kind in POWER_TYPES if f"{kind}_kw" in profile})
        if "bucket_m3" in profile:
            fields["bucket"] = float(np.mean(profile["bucket_m3"]))
        for name, key in (("depth", "dig_depth_mm"), ("blade", "blade_width_mm")):
            if key in profile:
                fields[name] = profile[key]
        rows.loc[mask, SPEC_FIELDS] = np.nan
        for field, value in fields.items():
            rows.loc[mask, field] = value
        applied.append({**profile, "observations": int(mask.sum()), "assets": int(rows.loc[mask, "entity"].nunique())})
    return rows, applied


def age_basis(ages):
    return np.clip(np.asarray(ages)[..., None] - AGE_STARTS, 0., AGE_CAPS)


@dataclass
class Depreciation:
    rates: np.ndarray
    min_age: int
    max_age: int
    rows: int
    models: int

    def ratio(self, target_age, reference_age):
        if target_age == reference_age:
            return 1.0
        if not self.min_age <= min(target_age, reference_age) <= max(target_age, reference_age) <= self.max_age:
            return math.nan
        change = (age_basis(target_age) - age_basis(reference_age)) @ self.rates
        return math.exp(-change)

    def summary(self):
        return {
            "rows": self.rows, "models": self.models, "min_age": self.min_age, "max_age": self.max_age,
            "annual_loss": {str(int(age)): float(-np.expm1(-rate)) for age, rate in zip(AGE_STARTS, self.rates)},
        }


def fit_depreciation(rows, prior=None):
    # Center within exact models to remove the average differences in price level.
    groups = rows.groupby("model_identity")["age"].agg(["size", "nunique"])
    groups = groups[(groups["size"] >= 5) & (groups["nunique"] >= 3)]
    rows = rows[rows["model_identity"].isin(groups.index)].reset_index(drop=True)
    if len(groups) < 4 or len(rows) < 35 or rows["age"].nunique() < 6:
        return None
    quarters = pd.get_dummies(rows["date"].dt.to_period("Q"), drop_first=True, dtype=float)
    hours = rows["log_hours"]
    x = np.column_stack((-age_basis(rows["age"]), -hours.fillna(0.), hours.isna(), quarters))
    y = np.log(rows["price_krw"].to_numpy())
    size = len(AGE_STARTS)
    lower = np.r_[np.zeros(size + 1), np.repeat(-np.inf, x.shape[1] - size - 1)]
    upper = np.r_[np.repeat(.30, size), .65, np.repeat(np.inf, x.shape[1] - size - 1)]
    expected = np.zeros(x.shape[1])
    expected[:size] = prior.rates if prior else .07
    ridge = np.diag(np.r_[np.repeat(8. if prior else 2., size), np.repeat(.15, x.shape[1] - size)])
    base_weight = 1. / np.sqrt(rows["model_identity"].map(groups["size"]).to_numpy())
    indices = pd.factorize(rows["model_identity"])[0]
    weight = base_weight
    for _ in range(4):
        totals = np.bincount(indices, weight)
        x_mean = np.column_stack([np.bincount(indices, weight * column) / totals for column in x.T])
        y_mean = np.bincount(indices, weight * y) / totals
        centered = x - x_mean[indices]
        target = y - y_mean[indices]
        root = np.sqrt(weight)
        fitted = lsq_linear(np.vstack((centered * root[:, None], ridge)),
                            np.r_[target * root, ridge @ expected], bounds=(lower, upper))
        residual = target - centered @ fitted.x
        scale = max(.10, 1.4826 * np.median(np.abs(residual - np.median(residual))))
        weight = base_weight * np.minimum(1., 1.5 * scale / np.maximum(np.abs(residual), 1e-9))
    lo, hi = rows["age"].quantile([.02, .98])
    return Depreciation(fitted.x[:size], math.ceil(lo), math.floor(hi), len(rows), len(groups))


def fit_curves(train):
    curves = {}
    for category, rows in train.groupby("category"):
        pooled = fit_depreciation(rows)
        if pooled:
            curves[(category, "*")] = pooled
        for drive, group in rows[rows["drive"].isin({"crawler", "wheel"})].groupby("drive"):
            curve = fit_depreciation(group, pooled)
            if curve:
                curves[(category, drive)] = curve
    return curves


@dataclass
class EquipmentProfile:
    identity: str
    maker: str
    category: str
    drive: str
    lgp: int
    weight_basis: str
    fields: dict


def profile(row):
    if not row.spec_eligible or row.drive not in {"crawler", "wheel"} or not isinstance(row.weight_basis, str):
        return None
    fields = {k: float(getattr(row, k)) for k in SPEC_FIELDS if pd.notna(getattr(row, k)) and getattr(row, k) > 0}
    if "weight" not in fields:
        return None
    return EquipmentProfile(row.model_identity, row.maker, row.category, row.drive, row.lgp, row.weight_basis, fields)


def distance(target, peer):
    if (target.category, target.drive, target.lgp, target.weight_basis) != (peer.category, peer.drive, peer.lgp, peer.weight_basis):
        return None
    common = target.fields.keys() & peer.fields.keys()
    weight_gap = abs(math.log(target.fields["weight"] / peer.fields["weight"]))
    if weight_gap > math.log(1.3):
        return None
    terms = [(weight_gap, .57)]
    for kind in POWER_TYPES:
        key = f"power_{kind}"
        if key in common:
            terms.append((abs(math.log(target.fields[key] / peer.fields[key])), .25))
            break
    for key, (importance, maximum) in OPTIONS.items():
        if key in common:
            gap = abs(math.log(target.fields[key] / peer.fields[key]))
            if gap <= maximum:
                terms.append((gap, importance))
    if len(terms) < 2 or any(gap > math.log(1.45) for gap, importance in terms if importance == .25):
        return None
    result = math.sqrt(sum(importance * gap ** 2 for gap, importance in terms) / sum(importance for _, importance in terms))
    return result + (.045 if target.maker != peer.maker else 0.)


def compatible_anchor(rows, target):
    eligible = rows[rows["manufactured_year"].sub(target.manufactured_year).abs().le(10)]
    for year in sorted(eligible["manufactured_year"].unique(), key=lambda year: (abs(year-target.manufactured_year), -year)):
        nearby = rows[rows["manufactured_year"].sub(year).abs().le(1)]
        if len(nearby) < 2:
            continue
        hours = nearby["operating_hours"].dropna()
        requested = target.operating_hours
        if pd.isna(requested):
            return int(year), np.nan, 1.
        if len(hours) < 3 or not (hours.min() <= requested <= hours.max()):
            return int(year), np.nan, .8
        return int(year), float(requested), 1.
    return None


class TransferEstimator:
    def __init__(self, train, manifest):
        self.model = train_primary(train, manifest)
        self.curves = fit_curves(train)
        self.evidence = {}
        self.support = {}
        for identity, rows in train.groupby("model_identity"):
            self.support[identity] = (rows["manufactured_year"].to_numpy(), rows["operating_hours"].to_numpy(dtype=float))
            matched = rows[rows["spec_eligible"]]
            if len(matched) < 5 or matched["manufactured_year"].nunique() < 2:
                continue
            versions = matched.groupby(["specification_id", "drive", "weight_basis", "lgp"], dropna=False)
            if versions.ngroups != 1:
                continue
            verified = profile(next(matched.itertuples(index=False)))
            if verified:
                self.evidence[identity] = (verified, matched)
        self.peers = {}

    def anchors(self, row):
        target = profile(row)
        if not target:
            return []
        # IDs identify the exact technical version, including the generation for a reused name.
        key = (row.specification_id, row.drive, row.weight_basis, row.lgp)
        if key not in self.peers:
            peers = []
            for identity, (reference, rows) in self.evidence.items():
                if identity == target.identity:
                    continue
                gap = distance(target, reference)
                if gap is not None and gap <= .19:
                    peers.append((gap, identity, rows))
            self.peers[key] = sorted(peers, key=lambda item: item[:2])
        curve = self.curves.get((row.category, row.drive)) or self.curves.get((row.category, "*"))
        anchors = []
        for gap, identity, rows in self.peers[key]:
            reference = compatible_anchor(rows, row)
            if not reference:
                continue
            year, hours, reliability = reference
            target_age = int(row.age)
            reference_age = max(0, row.date.year - year)
            factor = curve.ratio(target_age, reference_age) if curve else float(target_age == reference_age)
            if not math.isfinite(factor) or factor <= 0.:
                continue
            weight = math.exp(-.5 * (gap / .09) ** 2 - abs(target_age - reference_age) / 7.)
            weight *= min(1., len(rows) / 15.) ** .5 * reliability
            anchors.append({
                "model_identity": identity, "manufactured_year": year, "operating_hours": hours,
                "factor": factor, "distance": gap, "weight": weight, "samples": len(rows),
            })
        anchors.sort(key=lambda item: (-item["weight"], item["model_identity"]))
        if len(anchors) < 2 and not (anchors and anchors[0]["distance"] <= .08 and anchors[0]["samples"] >= 10):
            return []
        return anchors[:5]

    def predict(self, test):
        test_rows = list(test.itertuples(index=False))
        anchors_by_row = [self.anchors(row) for row in test_rows]
        anchors = pd.DataFrame(anchor for group in anchors_by_row for anchor in group)
        anchor_prices = iter(self.model.predict(anchors))
        primary_prices = self.model.predict(test)
        outcomes = []
        for row, primary, group in zip(test_rows, primary_prices, anchors_by_row, strict=True):
            count, nearby, inside = primary_support(row, self.support)
            primary = float(primary) if count else math.nan
            share = min(count / 20, nearby / 8, 1.) if inside else 0.
            weights = np.asarray([item["weight"] for item in group])
            prices = np.asarray([float(next(anchor_prices)) for _ in group])
            transfer, unadjusted = math.nan, math.nan
            evidence = []
            if len(group):
                factors = np.asarray([item["factor"] for item in group])
                unadjusted = math.exp(np.average(np.log(prices), weights=weights))
                transfer = math.exp(np.average(np.log(prices * factors), weights=weights))
                for item, price in zip(group, prices, strict=True):
                    evidence.append({
                        **item, "primary_reference_krw": price,
                        "operating_hours": None if pd.isna(item["operating_hours"]) else item["operating_hours"],
                    })
            hybrid = primary
            if math.isfinite(transfer) and share < 1.:
                hybrid = transfer if share == 0. else math.exp(share * math.log(primary) + (1. - share) * math.log(transfer))
            outcomes.append({
                "source_id": row.source_id, "model_identity": row.model_identity, "category": row.category,
                "actual": row.price_krw, "spec_eligible": bool(row.spec_eligible), "prior_count": count,
                "primary_share": share, "primary_refit": primary, "peer_transfer": transfer,
                "peer_unadjusted": unadjusted, "new_hybrid": hybrid, "peers": evidence,
            })
        return pd.DataFrame(outcomes)
