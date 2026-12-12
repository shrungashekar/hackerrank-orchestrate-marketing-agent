import csv
import sys
import unittest
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
ROOT = CODE.parent
sys.path.insert(0, str(CODE))
import main as planner


def request(case_id):
    with (ROOT / "dataset" / "marketing_requests.csv").open(encoding="utf-8-sig", newline="") as stream:
        return next(row for row in csv.DictReader(stream) if row["case_id"] == case_id)


class SignedEconomicsTests(unittest.TestCase):
    def test_extracts_only_labeled_signed_terms_that_match_the_cap(self):
        req = request("case_59")
        limit = {"max_spend_usd": 135.0}
        reason = ("Signed account finance terms for this full $135 booking. Contribution is $9.20 "
                  "per qualifying order, after costs and before the per-order incentive.")
        self.assertEqual(
            planner.extract_signed_booking_terms(reason, limit, req, 135.0),
            {"unit_value": 9.2, "booking_amount": 135.0, "incentive": 0.55},
        )
        self.assertIsNone(planner.extract_signed_booking_terms(
            "Signed account terms. Historical spend was $135 and outcomes were 9.20.", limit, req, 135.0))
        self.assertIsNone(planner.extract_signed_booking_terms(
            reason, {"max_spend_usd": 130.0}, req, 130.0))
        self.assertIsNone(planner.extract_signed_booking_terms(
            reason + " Contribution is $8.10 per qualifying order.", limit, req, 135.0))

    def test_all_ten_signed_reservation_cases_reconstruct(self):
        expected = {
            "case_59": ("ad_101", 21, 193.20, 11.55, 135.00, 46.65),
            "case_145": ("ad_92", 18, 504.00, 36.00, 125.00, 343.00),
            "case_245": ("ad_33", 20, 210.00, 15.00, 150.00, 45.00),
            "case_282": ("ad_34", 25, 235.00, 16.25, 150.00, 68.75),
            "case_291": ("ad_128", 36, 271.80, 23.40, 160.00, 88.40),
            "case_343": ("ad_82", 29, 272.60, 23.20, 160.00, 89.40),
            "case_346": ("ad_93", 21, 584.85, 63.00, 125.00, 396.85),
            "case_470": (None, 0, 0.00, 0.00, 0.00, 0.00),
            "case_518": ("ad_127", 31, 252.65, 21.70, 160.00, 70.95),
            "case_626": ("ad_81", 26, 301.60, 32.50, 160.00, 109.10),
        }
        store = planner.EvidenceStore()
        try:
            for case_id, values in expected.items():
                with self.subTest(case_id=case_id):
                    req = request(case_id)
                    row, _ = planner.build_plan(store.request_evidence(req))
                    import json
                    allocations = json.loads(row["allocations_json"])
                    if values[0] is None:
                        self.assertEqual(allocations, [])
                        continue
                    self.assertEqual(len(allocations), 1)
                    self.assertEqual(allocations[0]["ad_variant_id"], values[0])
                    metrics = json.loads(row["decision_metrics_json"])
                    selected = next(m for m in metrics if m["ad_variant_id"] == values[0])
                    self.assertEqual(selected["projected_outcomes_at_cap"], values[1])
                    self.assertAlmostEqual(selected["projected_gross_value_usd_at_cap"], values[2], places=2)
                    self.assertAlmostEqual(selected["projected_incentives_usd_at_cap"], values[3], places=2)
                    self.assertAlmostEqual(selected["projected_media_cost_usd_at_cap"], values[4], places=2)
                    self.assertAlmostEqual(selected["projected_net_value_usd_at_cap"], values[5], places=2)
        finally:
            store.close()

    def test_pending_outcome_cannot_produce_a_net_value_forecast(self):
        store = planner.EvidenceStore()
        try:
            req = request("case_59")
            evidence = store.request_evidence(req)
            delivery_id = "delivery_832"
            evidence["outcomes"][delivery_id]["count"] = None
            candidates = planner.build_candidates(evidence)
            candidate = next(c for c in candidates if c["ad_id"] == "ad_101")
            self.assertEqual(candidate["primary_status"], "pending")
            self.assertIsNone(candidate["forecast_net_value"])
            self.assertFalse(candidate["evidence_ok"])
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
