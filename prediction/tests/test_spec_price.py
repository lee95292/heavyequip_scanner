from types import SimpleNamespace
import unittest

import numpy as np
import pandas as pd

from prediction.spec_price_backtest import Comparables, after_cutoff, assist_price, primary_support
from prediction.spec_price_data import compact_facet, exact_token, identify, match_profile, supplemental_features


class SpecificationPriceTest(unittest.TestCase):
    def test_variants_and_drive_conflicts_are_preserved(self):
        token = exact_token("CAT D6H LGP", "CATERPILLAR")
        self.assertEqual(token, "D6HLGP")
        self.assertNotEqual(token, exact_token("D6H", "CATERPILLAR"))
        profile = {"category": "excavator", "drive": "crawler"}
        self.assertEqual(
            match_profile({("VOLVO", "EC300E"): [profile]}, "VOLVO", "EC300E", "excavator", "wheel"),
            (None, "drive_conflict"),
        )
        self.assertEqual(
            identify({"manufacturer": "VOLVO", "model_name": "DX300K"}, {}, {}, {}, {}),
            (None, "unresolved"),
        )

    def test_power_type_is_explicit_and_unverified_volvo_facts_do_not_enter(self):
        profile = {"maker": "VOLVO", "model": "EC300E", "weight": None,
                   "category": "excavator", "drive": "crawler", "power_net": None, "power_gross": None}

        def fact(key, label, value, unit, **kw):
            return {"fact_id": key, "attribute": label, "value": value, "unit": unit, **kw}

        info = supplemental_features(profile, {"facts": [
            fact("net", "Net, ISO 9249/SAE J1349", "188", "kW"),
            fact("gross", "Gross, ISO 14396/SAE J1995", "189", "kW"),
            fact("cover", "Cover operating mass", "31.3–36.8", "t"),
            fact("conflict", "Net, ISO 9249", "50", "kW", verification="source_conflict"),
        ]})
        self.assertEqual(info, {"power_net": ["net"], "power_gross": ["gross"], "weight": ["cover"]})
        self.assertEqual(profile["power_net"], 188)
        self.assertEqual(profile["weight"], 34_050)
        self.assertIsNone(compact_facet([{"min": 10, "max": 30}], 1.18))

    def test_temporal_holdout_drops_relisted_assets_and_keeps_first_future_observation(self):
        rows = pd.DataFrame({"date": pd.to_datetime(["2025-01-01", "2025-02-01", "2025-02-02", "2025-02-03"]),
                             "entity": ["a", "a", "b", "b"], "source_id": [1, 2, 3, 4]})
        out = after_cutoff(rows, pd.Timestamp("2025-02-01"), rows.iloc[:1])
        self.assertEqual(out["source_id"].tolist(), [3])

    def test_local_support_treats_unknown_operating_hours_as_missing(self):
        stats = {"X": (np.array([2019, 2020, 2024]), np.array([np.nan, 5600, 8000]))}
        row = SimpleNamespace(model_identity="X", manufactured_year=2020, operating_hours=5500)
        self.assertEqual(primary_support(row, stats), (3, 1, True))
        self.assertEqual(primary_support(SimpleNamespace(**{**vars(row), "operating_hours": np.nan}), stats), (3, 2, True))
        self.assertEqual(primary_support(SimpleNamespace(**{**vars(row), "model_identity": "N"}), stats), (0, 0, False))

    def test_comparables_preserve_weight_basis(self):
        references = Comparables(pd.DataFrame(columns=["category", "drive", "lgp", "weight_basis"]))
        fake = SimpleNamespace(category="dozer", drive="crawler", lgp=0, weight_basis="approx_machine",
                               spec_eligible=True)
        value, count = assist_price(fake, 100_000_000, references)
        self.assertTrue(np.isnan(value))
        self.assertEqual(count, 0)
