import json
import unittest
from unittest.mock import patch

from crawl import deal_comparisons as deals


class SavedDealTest(unittest.TestCase):
    row = {
        "source_site": "그린중기", "category_name": "굴삭기타이어식",
        "manufacturer": "볼보", "model_name": "EW140", "manufactured_ym": "2020.06",
        "description": "가동시간: 5,000시간", "price": "9,950만원", "price_krw": 99_500_000,
    }

    def test_saves_low_discount_and_sends_only_scoring_inputs(self):
        def score(payload):
            self.assertEqual(payload, {"items": [{"id": "0", "manufacturer": "VOLVO", "modelName": "EW140",
                "manufacturedYm": "2020", "hourFields": ["5000.000000"]}]})
            return {"modelVersion": "v3", "items": [{"id": "0", "modelName": "EW140", "manufacturer": "VOLVO",
                "manufacturedYear": 2020, "operatingHours": 5000, "sampleCount": 133, "predictedPriceKrw": 100_000_000}]}
        results = deals.score_comparisons([
            {**self.row, "contact": "private"},
            {**self.row, "category_name": "굴삭기부속"},
            {**self.row, "raw": {"trade_type": "삽니다"}}
        ], score, retrospective=True)
        self.assertEqual(results[0]["deal_discount_bp"], 50)
        self.assertTrue(json.loads(results[0]["deal_details"])["retrospective"])
        self.assertEqual(len(results[0]["deal_input_hash"]), 32)
        self.assertTrue(all(row["deal_details"] is None for row in results[1:]))

    def test_timeout_keeps_comparison_key_and_allows_listing_save(self):
        with patch.object(deals, "compare_on_service", side_effect=TimeoutError), patch.object(deals, "_retry_after", 0):
            result = deals.score_comparisons([self.row])[0]
        self.assertIsNone(result["deal_estimate_krw"])
        self.assertIsNotNone(result["deal_input_hash"])
