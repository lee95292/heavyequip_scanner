import unittest

from prediction.listing_insights import listing_features, summarize_training_prices


class ListingInsightsTest(unittest.TestCase):
    def test_same_model_variant_and_conflicting_hours(self):
        row = {
            "manufacturer": "볼보",
            "modelName": "EW140E회링코집",
            "detailModelName": "EW140E",
            "crawlerModelName": "EW140",
            "manufacturedYm": "2021.06",
            "hourFields": ["1.2만 시간"],
            "description": "총 사용시간: 12,000시간",
        }
        features, issue = listing_features(row)
        self.assertIsNone(issue)
        self.assertEqual(features["model_identity"], "VOLVO::EW140E")
        self.assertEqual(features["operating_hours"], 12000)
        self.assertEqual(listing_features({**row, "description": "가동시간 6000 ~ 8000시간"})[1], "missingYearOrHours")
        self.assertEqual(listing_features({**row, "description": "가동시간 10,000시간"})[1], "missingYearOrHours")
        self.assertEqual(listing_features({**row, "detailModelName": "EW140E PRO"})[1], "unmatchedModel")
        self.assertEqual(listing_features({**row, "crawlerModelName": "EW140EP"})[1], "unmatchedModel")

    def test_distributions_exclude_holdout_and_keep_empty_bins(self):
        models = [
            {"id": "x", "modelName": "D6H", "manufacturer": "CATERPILLAR", "categoryName": "불도저",
             "sampleCount": 2, "_features": {"model_identity": "CATERPILLAR::D6H"}}
        ]
        rows = [
            {"split": split, "model_identity": "CATERPILLAR::D6H", "manufactured_year": y, "price_krw": p}
            for split, y, p in [("train", 1995, 20_000_000), ("train", 1996, 40_000_000), ("test", 1998, 120_000_000)]
        ]
        result = summarize_training_prices(rows, models)[0]
        self.assertEqual(result["medianKrw"], 30_000_000)
        self.assertEqual([b["count"] for b in result["bins"]], [1, 0, 1])
        self.assertEqual([y["year"] for y in result["years"]], [1995, 1996])
