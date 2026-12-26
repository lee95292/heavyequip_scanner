from dataclasses import replace
from types import SimpleNamespace
import unittest

import numpy as np
import pandas as pd

from prediction.spec_price_transfer import Depreciation, EquipmentProfile, compatible_anchor, distance, enrich
from prediction.spec_price_transfer_backtest import calibrated_predictions


class SpecificationTransferTest(unittest.TestCase):
    def test_verified_profile_applies_to_exact_model_generation_only(self):
        values = {"entity": "sample", "model_identity": "HYUNDAI::HX300", "category": "excavator",
                  "drive": "unknown", "spec_eligible": False, "manufactured_year": 2017,
                  "weight_basis": None, "specification_id": None, "price_krw": 123}
        rows = pd.DataFrame([values, {**values, "manufactured_year": 2026},
                             {**values, "model_identity": "HYUNDAI::HX300A"},
                             {**values, "drive": "wheel"}])
        matched, provenance = enrich(rows)
        self.assertEqual(matched["spec_eligible"].tolist(), [True, False, False, False])
        self.assertEqual(matched.loc[0, "weight"], 30490.)
        self.assertEqual(matched["price_krw"].tolist(), rows["price_krw"].tolist())
        self.assertEqual(len(provenance), 1)

    def test_similarity_requires_configuration_and_comparable_measurement(self):
        target = EquipmentProfile("CAT::D6HLGP", "CAT", "dozer", "crawler", 1, "approx_machine",
                                  {"weight": 19500, "power_net": 123})
        neighbor = replace(target, identity="CAT::D6RLGP", fields={"weight": 20500, "power_net": 138})
        self.assertLess(distance(target, neighbor), .15)
        for peer in (replace(neighbor, lgp=0), replace(neighbor, weight_basis="operating"),
                     replace(neighbor, fields={"weight": 20500, "power_gross": 138})):
            self.assertIsNone(distance(target, peer))

    def test_age_curve_is_monotone_and_skips_unverified_extrapolation(self):
        curve = Depreciation(np.full(5, .1), 1, 25, 140, 11)
        self.assertAlmostEqual(curve.ratio(10, 5), np.exp(-.5))
        self.assertAlmostEqual(curve.ratio(5, 10), np.exp(.5))
        self.assertEqual(curve.ratio(10, 10), 1.)
        self.assertTrue(np.isnan(curve.ratio(35, 20)))

    def test_anchor_does_not_extrapolate_out_of_sample_usage(self):
        assets = pd.DataFrame({"manufactured_year": [2018, 2018, 2019],
                               "operating_hours": [3200., 4400., 6900.]})
        listing = SimpleNamespace(manufactured_year=2020, operating_hours=8000.)
        year, hours, reliability = compatible_anchor(assets, listing)
        self.assertEqual(year, 2019)
        self.assertTrue(np.isnan(hours))
        self.assertLess(reliability, 1.)

    def test_calibration_retains_existing_supported_predictions_and_expands_coverage(self):
        rows = pd.DataFrame({"primary_refit": [80., 100., np.nan], "primary_share": [1., .5, 0.],
                             "peer_unadjusted": [100., 100., 100.], "peer_transfer": [64., 64., 64.],
                             "previous_assist": [90., 95., np.nan], "previous_hybrid": [80., 96., np.nan]})
        result = calibrated_predictions(rows, .5, retain_previous=True)
        np.testing.assert_allclose(result["peer_transfer"], [80., 80., 80.])
        np.testing.assert_allclose(result["coverage_hybrid"], [80., 96., 80.])
        self.assertAlmostEqual(result["new_hybrid"].iloc[1], np.sqrt(8000.))


if __name__ == "__main__":
    unittest.main()
