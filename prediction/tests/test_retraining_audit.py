import csv, json, tempfile, unittest
from pathlib import Path
from prediction.retraining_audit import filter_training_price_outliers, surface, safe_label, review_groups, prepare


class AuditTest(unittest.TestCase):
    def test_preserve_model_identity(self):
        self.assertEqual(surface(" ３０３.５C  CR "), "303.5C CR")
        self.assertNotEqual(surface("D6H"), surface("D6H LGP"))
        self.assertEqual(surface("627G/PP"), "627G/PP")

    def test_contacts_and_prose_withheld(self):
        self.assertEqual(safe_label("문의 010-1234-5678"), "")
        self.assertEqual(safe_label("https://example.com"), "")

    def test_group_duplicates_without_losing_sources(self):
        rows = [
            dict(source_listing_id=i, manufacturer="CAT", model_name="D6H")
            for i in [1, 2]
        ]
        groups, withheld = review_groups(rows)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["source_ids"], ["1", "2"])
        self.assertEqual(withheld, 0)

    def test_snapshot_preserved_and_batches_bounded(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            src = p / "raw.csv"
            with src.open("w", newline="") as f:
                w = csv.DictWriter(
                    f,
                    fieldnames=[
                        "source_listing_id",
                        "model_name",
                        "model_norm",
                        "price_krw",
                    ],
                )
                w.writeheader()
                for i in range(201):
                    w.writerow(
                        dict(
                            source_listing_id=i + 1,
                            model_name=f"D{i}",
                            model_norm="",
                            price_krw="50000000",
                        )
                    )
            before = src.read_bytes()
            report = prepare(src, p / "audit", 2026)
            self.assertEqual(src.read_bytes(), before)
            self.assertEqual(report["planned_requests"], 3)
            self.assertEqual(report["normalization_approved_rows"], 0)
            self.assertEqual(
                [
                    len(json.loads(x.read_text())["items"])
                    for x in sorted((p / "audit").glob("batch-*.json"))
                ],
                [100, 100, 1],
            )
            with self.assertRaises(FileExistsError):
                prepare(src, p / "audit", 2026)


from prediction.domestic_review import model_token, extract_hours, decide


class DomesticReviewTest(unittest.TestCase):
    def test_variant_preserved(self):
        self.assertEqual(model_token("D6H LGP", "CATERPILLAR"), "D6HLGP")
        self.assertEqual(model_token("303.5C CR", "CATERPILLAR"), "303.5CCR")
        self.assertIsNone(model_token("DX300", "VOLVO"))

    def test_model_conflict_held(self):
        e = {
            "manufacturer": "VOLVO",
            "model_fields": ["EC300E"],
            "previous_model_norm": "EC300D",
        }
        self.assertEqual(decide(e, [])["status"], "review")

    def test_hours_require_explicit_context(self):
        self.assertIsNone(extract_hours("2018년 장비 5000만원"))
        self.assertEqual(extract_hours("가동시간: 5,000시간"), 5000)
        self.assertIsNone(extract_hours("가동시간 5000시간, 사용시간 6000시간"))


from prediction.ai_normalization_review import validate, parse_response


class AIReviewTest(unittest.TestCase):
    def test_unsupported_or_dropped_suffix_blocked(self):
        g = {
            "id": "a",
            "evidence": {"manufacturer": "CATERPILLAR", "model_fields": ["D6H LGP"]},
        }
        self.assertIsNone(
            validate(
                {
                    "id": "a",
                    "status": "verified",
                    "model": "D6H",
                    "evidence": "D6H",
                    "reason": "x",
                },
                g,
            )
        )
        self.assertIsNotNone(
            validate(
                {
                    "id": "a",
                    "status": "verified",
                    "model": "D6H LGP",
                    "evidence": "D6H LGP",
                    "reason": "x",
                },
                g,
            )
        )

    def test_response_must_cover_exact_ids(self):
        with self.assertRaises(ValueError):
            parse_response('{"items":[]}', [{"id": "a"}])


class AIIdentityBoundaryTest(unittest.TestCase):
    def test_embedded_prefix_and_multiple_models_rejected(self):
        for field, model in [
            ("EC300EL", "EC300E"),
            ("EC300E / EC350E", "EC300E"),
            ("DX300LC-5", "DX300LC"),
        ]:
            make = "DEVELON/DOOSAN" if field.startswith("DX") else "VOLVO"
            g = {"id": "a", "evidence": {"manufacturer": make, "model_fields": [field]}}
            self.assertIsNone(
                validate(
                    {
                        "id": "a",
                        "status": "verified",
                        "model": model,
                        "evidence": model,
                        "reason": "x",
                    },
                    g,
                )
            )

    def test_same_digits_different_variants_remain_distinct(self):
        self.assertNotEqual(
            model_token("303.5", "CATERPILLAR"), model_token("3035", "CATERPILLAR")
        )
        self.assertNotEqual(
            model_token("EC300E", "VOLVO"), model_token("EC300EL", "VOLVO")
        )


class GatewayEnvelopeTest(unittest.TestCase):
    def test_gateway_wrapper_and_numeric_ids(self):
        group = {
            "id": "0",
            "evidence": {"manufacturer": "VOLVO", "model_fields": ["EC300E"]},
        }
        body = '<think>gateway metadata</think>```json\n{"items":[{"id":0,"status":"verified","model":"EC300E","evidence":"EC300E","reason":"exact"}]}\n```'
        self.assertEqual(parse_response(body, [group])["0"]["model"], "EC300E")


class SourceUnitTest(unittest.TestCase):
    def test_hours_units_and_ambiguous_numbers(self):
        self.assertEqual(extract_hours("사용시간 1.2만 시간"), 12000)
        self.assertEqual(extract_hours("가동시간 5,000"), 5000)
        self.assertIsNone(extract_hours("사용시간 5000KM"))
        self.assertIsNone(extract_hours("가동시간 2000, 사용시간 1만"))

    def test_glued_generations_are_held(self):
        from prediction.domestic_review import suspicious_generation

        self.assertTrue(suspicious_generation("DX3207"))
        self.assertFalse(suspicious_generation("DX320-7"))
        self.assertFalse(suspicious_generation("PC1250"))
        self.assertTrue(suspicious_generation("3450L", "CATERPILLAR"))
        self.assertFalse(suspicious_generation("345DL", "CATERPILLAR"))
        self.assertFalse(suspicious_generation("3512", "OTHER"))


class TitleEvidenceTest(unittest.TestCase):
    def test_title_cannot_drop_model_suffix(self):
        g = {
            "id": "a",
            "evidence": {
                "manufacturer": "CATERPILLAR",
                "model_fields": [],
                "title": "D6H LGP 판매",
            },
        }
        self.assertIsNone(
            validate(
                {
                    "id": "a",
                    "status": "verified",
                    "model": "D6H",
                    "evidence": "D6H",
                    "reason": "source",
                },
                g,
            )
        )


class EquipmentCategoryTest(unittest.TestCase):
    def test_wheeled_excavators_are_not_tire_parts(self):
        from prediction.domestic_review import EXCLUDE

        self.assertIsNone(EXCLUDE.search("굴삭기타이어식"))
        self.assertIsNotNone(EXCLUDE.search("굴삭기부속"))
        self.assertIsNotNone(EXCLUDE.search("타이어"))

    def test_forklift_families_and_dash_variants(self):
        self.assertEqual(model_token("D70S", "DEVELON/DOOSAN"), "D70S")
        self.assertEqual(model_token("7FB15", "TOYOTA"), "7FB15")
        self.assertEqual(model_token("CRX13", "CLARK"), "CRX13")
        self.assertEqual(model_token("160D7E", "HYUNDAI"), "160D7E")
        self.assertIsNone(model_token("430", "HYUNDAI"))
        self.assertEqual(model_token("D35SEᅳ9", "DEVELON/DOOSAN"), "D35SE-9")


class TrainingPriceFilterTest(unittest.TestCase):
    def test_uses_model_and_local_year_and_preserves_original_rows(self):
        def row(i, model, year, price):
            return dict(source_id=i, model_identity=model, manufactured_year=year, price_krw=price)

        rows = [row(i, "VOLVO::EC300E", 2020, 100_000_000 + 500_000 * i) for i in range(12)]
        rows += [
            row(20, "VOLVO::EC300E", 2021, 900_000_000),
            row(21, "VOLVO::EC300E", 2019, 8_000_000),
            row(22, "VOLVO::EC300E", 2010, 8_000_000),
            row(23, "VOLVO::EC300EL", 2020, 900_000_000),
        ]
        kept, excluded = filter_training_price_outliers(rows)
        self.assertEqual({r["source_id"]: r["direction"] for r in excluded}, {20:"high", 21:"low"})
        self.assertEqual({r["source_id"] for r in kept}, {*range(12), 22, 23})
        self.assertEqual(len(rows), 16)


if __name__ == "__main__":
    unittest.main()
