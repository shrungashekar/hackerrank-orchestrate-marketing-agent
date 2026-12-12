import csv
import json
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
                    evidence = store.request_evidence(req)
                    actual_row, trace = planner.build_plan(evidence)
                    allocations = json.loads(actual_row["allocations_json"])
                    if values[0] is None:
                        self.assertEqual(allocations, [])
                        case_candidates = [c for c in trace["candidates"] if c["unit_economics"]]
                        self.assertTrue(case_candidates)
                        self.assertTrue(all(c["projected_net_value"] <= 0 for c in case_candidates))
                        continue
                    self.assertEqual(len(allocations), 1)
                    self.assertEqual(allocations[0]["ad_variant_id"], values[0])
                    metrics = json.loads(actual_row["decision_metrics_json"])
                    selected = next(m for m in metrics if m["ad_variant_id"] == values[0])
                    self.assertEqual(selected["projected_outcomes_at_cap"], values[1])
                    self.assertAlmostEqual(selected["projected_gross_value_usd_at_cap"], values[2], places=2)
                    self.assertAlmostEqual(selected["projected_incentives_usd_at_cap"], values[3], places=2)
                    self.assertAlmostEqual(selected["projected_media_cost_usd_at_cap"], values[4], places=2)
                    self.assertAlmostEqual(selected["projected_net_value_usd_at_cap"], values[5], places=2)
        finally:
            store.close()

    def test_per_ad_signed_contribution_pairs_and_allocations(self):
        expected = {
            "case_36": ({"ad_09": 22.0, "ad_11": 25.0}, "ad_09"),
            "case_44": ({"ad_50": 22.0, "ad_51": 25.0}, "ad_50"),
            "case_158": ({"ad_123": 22.0, "ad_124": 25.0}, "ad_123"),
            "case_296": ({"ad_123": 18.0, "ad_124": 25.0}, "ad_124"),
            "case_532": ({"ad_09": 18.0, "ad_11": 25.0}, "ad_11"),
            "case_569": ({"ad_50": 18.0, "ad_51": 25.0}, "ad_51"),
        }
        store = planner.EvidenceStore()
        try:
            for case_id, (values, winner) in expected.items():
                with self.subTest(case_id=case_id):
                    req = request(case_id)
                    evidence = store.request_evidence(req)
                    candidates = planner.build_candidates(evidence)
                    parsed = {c["ad_id"]: c["unit_value"] for c in candidates if c["scope"]["eligible"] == 1}
                    self.assertEqual(parsed, values)
                    self.assertTrue(all(c["unit_economics"]["incentive_basis"] == "after"
                                        for c in candidates if c["scope"]["eligible"] == 1))
                    actual_row, _ = planner.build_plan(evidence)
                    actual_allocations = json.loads(actual_row["allocations_json"])
                    self.assertEqual(actual_allocations[0]["ad_variant_id"], winner)
                    self.assertTrue(all(c["outcome_status"] == "confirmed" for c in candidates if c["scope"]["eligible"] == 1))
        finally:
            store.close()

    def test_signed_terms_do_not_leak_to_an_unpaired_ad(self):
        question = ("Signed contribution terms are $22 per qualifying unit for ad_09. "
                    "No signed value is provided for ad_11.")
        self.assertEqual(planner.signed_unit_value(question, "ad_09"), 22.0)
        self.assertIsNone(planner.signed_unit_value(question, "ad_11"))
        shared = "Signed contribution is $22 per qualifying unit for both ad_09 and ad_11."
        self.assertEqual(planner.signed_unit_value(shared, "ad_09"), 22.0)
        self.assertEqual(planner.signed_unit_value(shared, "ad_11"), 22.0)

    def test_incentive_basis_prevents_double_counting(self):
        before = {"question": "Signed contribution is $12 per qualifying order for ad_1 before incentives.",
                  "outcome_value_usd": "", "incentive_cost_usd": "2.00"}
        after = {"question": "Signed contribution is $12 per qualifying order for ad_1, already reflecting offer credits.",
                 "outcome_value_usd": "", "incentive_cost_usd": "2.00"}
        ambiguous = {"question": "Signed contribution is $12 per qualifying order for ad_1.",
                     "outcome_value_usd": "", "incentive_cost_usd": "2.00"}
        self.assertEqual(planner.request_unit_economics(before, "ad_1")["incentive"], 2.0)
        self.assertEqual(planner.request_unit_economics(after, "ad_1")["incentive"], 0.0)
        self.assertIsNone(planner.request_unit_economics(ambiguous, "ad_1"))

    def test_settlement_status_requires_publication_and_metric_value(self):
        cutoff = "2026-07-24"
        self.assertEqual(planner.metric_status(
            [{"count": 10, "reported_on": "2026-07-16", "settles_on": None}],
            "count", True, True, cutoff), "confirmed")
        self.assertEqual(planner.metric_status(
            [{"count": 10, "reported_on": "2026-07-16", "settles_on": "2026-07-25"}],
            "count", True, True, cutoff), "pending")
        self.assertEqual(planner.metric_status(
            [{"count": None, "reported_on": "2026-07-16", "settles_on": "2026-07-25"}],
            "count", True, True, cutoff), "pending")
        self.assertEqual(planner.metric_status(
            [{"count": None, "reported_on": "2026-07-16", "settles_on": None}],
            "count", True, True, cutoff), "unavailable")
        self.assertEqual(planner.metric_status(
            [{"count": 10, "reported_on": "2026-07-16", "settles_on": "2026-07-24"}],
            "count", True, True, cutoff), "confirmed")
        self.assertEqual(planner.metric_status(
            [{"count": 10, "reported_on": "2026-07-16", "settles_on": "2026-07-20"}],
            "count", True, True, cutoff), "confirmed")
        self.assertEqual(planner.metric_status(
            [{"count": 10, "reported_on": "2026-07-25", "settles_on": None}],
            "count", True, True, cutoff), "unavailable")
        self.assertEqual(planner.metric_status(
            [{"count": 10, "settles_on": None}], "count", True, True, cutoff), "unavailable")
        self.assertEqual(planner.metric_status([], "count", False, True, cutoff), "unavailable")

    def test_report_retrieval_excludes_publications_after_cutoff(self):
        store = planner.EvidenceStore()
        try:
            before_publication = store._latest_reports(
                "secondary", "secondary_reports", ["delivery_04"], "metric",
                "seven_day_uninstall_rate", "2026-06-04", "reported_on")
            on_publication = store._latest_reports(
                "secondary", "secondary_reports", ["delivery_04"], "metric",
                "seven_day_uninstall_rate", "2026-06-05", "reported_on")
            self.assertEqual(before_publication, {})
            self.assertEqual(on_publication["delivery_04"]["report_id"], "secondary-report_04")
        finally:
            store.close()

    def test_null_settlement_with_values_can_support_net_value(self):
        store = planner.EvidenceStore()
        try:
            req = request("case_59")
            evidence = store.request_evidence(req)
            row, trace = planner.build_plan(evidence)
            allocations = json.loads(row["allocations_json"])
            self.assertEqual(allocations[0]["ad_variant_id"], "ad_101")
            metrics = json.loads(row["decision_metrics_json"])
            candidate = next(m for m in metrics if m["ad_variant_id"] == "ad_101")
            self.assertEqual(candidate["qualifying_outcomes"], 160)
            self.assertEqual(candidate["primary"]["status"], "confirmed")
            self.assertEqual(candidate["secondary"]["status"], "confirmed")
            trace_candidate = next(c for c in trace["candidates"] if c["ad_id"] == "ad_101")
            self.assertEqual(trace_candidate["primary_status"], "confirmed")
            self.assertTrue(all(report["publication_status"] == "published"
                                and report["settlement_status"] == "confirmed"
                                for report in trace_candidate["outcome_reports"]))
        finally:
            store.close()

    def test_known_pending_outcome_cannot_produce_a_net_value_forecast(self):
        store = planner.EvidenceStore()
        try:
            req = request("case_59")
            evidence = store.request_evidence(req)
            evidence["outcomes"]["delivery_832"]["settles_on"] = "2026-07-25"
            candidates = planner.build_candidates(evidence)
            candidate = next(c for c in candidates if c["ad_id"] == "ad_101")
            self.assertEqual(candidate["primary_status"], "pending")
            self.assertIsNone(candidate["forecast_net_value"])
            self.assertFalse(candidate["evidence_ok"])
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
