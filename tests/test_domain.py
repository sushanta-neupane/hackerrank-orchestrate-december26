"""Unit tests for the pure deterministic domain layer."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from code.contract import MarketingRequest
from code.domain.allocator import allocate_budget
from code.domain.metrics import (
    compute_case_metrics,
    evaluate_guardrail,
    parse_per_ad_values,
)


def _req(**overrides) -> MarketingRequest:
    base = dict(
        case_id="case_test",
        campaign_id="campaign_01",
        question="Test question",
        as_of="2026-06-05",
        decision_deadline="2026-06-07",
        budget_usd=100.0,
        objective="cost_per_outcome",
        success_event="qualifying_order",
        outcome_value_usd=None,
        incentive_cost_usd=None,
        secondary_metric="uninstall_rate",
        secondary_operator="<=",
        secondary_limit_pct=10.0,
    )
    base.update(overrides)
    return MarketingRequest(**base)


class TestDomainRules(unittest.TestCase):
    def test_guardrail_inclusive_boundaries(self) -> None:
        self.assertTrue(evaluate_guardrail(10.0, "<=", 10.0))
        self.assertFalse(evaluate_guardrail(10.01, "<=", 10.0))
        self.assertTrue(evaluate_guardrail(94.0, ">=", 94.0))
        self.assertFalse(evaluate_guardrail(93.99, ">=", 94.0))
        self.assertTrue(evaluate_guardrail(0.0, "<=", 4.0))
        self.assertIsNone(evaluate_guardrail(None, "<=", 4.0))

    def test_zero_vs_null_secondary_and_pending_blocked(self) -> None:
        req = _req(secondary_limit_pct=4.0)
        scopes = [{"scope_id": "s1", "eligible": 1, "max_spend_usd": 80.0}]
        dels = [
            {"delivery_id": "d1", "scope_id": "s1", "ad_id": "ad_zero", "spend_usd": 50.0, "delivery_date": "2026-05-30"},
            {"delivery_id": "d2", "scope_id": "s1", "ad_id": "ad_pend", "spend_usd": 40.0, "delivery_date": "2026-05-30"},
        ]
        outs = {
            "d1": [{"report_id": "o1", "stage": "outcome", "event": "qualifying_order", "count": 10, "reported_on": "2026-06-04", "settles_on": None}],
            "d2": [{"report_id": "o2", "stage": "outcome", "event": "qualifying_order", "count": 20, "reported_on": "2026-06-04", "settles_on": None}],
        }
        secs = {
            "d1": [{"report_id": "r1", "metric": "uninstall_rate", "numerator": 0, "denominator": 30, "reported_on": "2026-06-05", "settles_on": None}],
            "d2": [{"report_id": "r2", "metric": "uninstall_rate", "numerator": None, "denominator": 30, "reported_on": "2026-06-05", "settles_on": "2026-06-08"}],
        }
        cands = compute_case_metrics(req, scopes, dels, outs, secs, {})
        by_ad = {c.ad_id: c for c in cands}
        self.assertEqual(by_ad["ad_zero"].secondary_value, 0.0)
        self.assertTrue(by_ad["ad_zero"].meets_limit)
        self.assertIsNone(by_ad["ad_pend"].secondary_value)
        self.assertIsNone(by_ad["ad_pend"].meets_limit)

        allocs, unalloc = allocate_budget(req, cands, scopes)
        self.assertEqual(len(allocs), 1)
        self.assertEqual(allocs[0]["ad_variant_id"], "ad_zero")
        self.assertEqual(allocs[0]["allocation_usd"], 80)
        self.assertEqual(unalloc, 20.0)

    def test_stacked_scope_and_ad_limit_overflow(self) -> None:
        req = _req(budget_usd=100.0)
        scopes = [{"scope_id": "s1", "eligible": 1, "max_spend_usd": 75.0}]
        dels = [
            {"delivery_id": "d1", "scope_id": "s1", "ad_id": "ad_cheap", "spend_usd": 30.0, "delivery_date": "2026-05-30"},
            {"delivery_id": "d2", "scope_id": "s1", "ad_id": "ad_next", "spend_usd": 60.0, "delivery_date": "2026-05-30"},
            {"delivery_id": "d3", "scope_id": "s1", "ad_id": "ad_blocked", "spend_usd": 10.0, "delivery_date": "2026-05-30"},
        ]
        outs = {
            "d1": [{"report_id": "o1", "stage": "outcome", "event": "qualifying_order", "count": 10, "reported_on": "2026-06-04", "settles_on": None}],
            "d2": [{"report_id": "o2", "stage": "outcome", "event": "qualifying_order", "count": 10, "reported_on": "2026-06-04", "settles_on": None}],
            "d3": [{"report_id": "o3", "stage": "outcome", "event": "qualifying_order", "count": 10, "reported_on": "2026-06-04", "settles_on": None}],
        }
        secs = {
            "d1": [{"report_id": "r1", "metric": "uninstall_rate", "numerator": 1, "denominator": 20, "reported_on": "2026-06-05", "settles_on": None}],
            "d2": [{"report_id": "r2", "metric": "uninstall_rate", "numerator": 1, "denominator": 20, "reported_on": "2026-06-05", "settles_on": None}],
            "d3": [{"report_id": "r3", "metric": "uninstall_rate", "numerator": 1, "denominator": 20, "reported_on": "2026-06-05", "settles_on": None}],
        }
        limits = {
            ("s1", "ad_cheap"): {"limit_id": "l1", "max_spend_usd": 30.0, "reason": "Stock cap"},
            ("s1", "ad_blocked"): {"limit_id": "l2", "max_spend_usd": 0.0, "reason": "Wrong market"},
        }
        cands = compute_case_metrics(req, scopes, dels, outs, secs, limits)
        allocs, unalloc = allocate_budget(req, cands, scopes)
        self.assertEqual(
            [(a["ad_variant_id"], a["allocation_usd"]) for a in allocs],
            [("ad_cheap", 30), ("ad_next", 45)],
        )
        self.assertEqual(unalloc, 25.0)

    def test_zero_outcomes_division_by_zero_safe(self) -> None:
        req = _req(objective="cost_per_outcome")
        scopes = [{"scope_id": "s1", "eligible": 1, "max_spend_usd": 50.0}]
        dels = [{"delivery_id": "d1", "scope_id": "s1", "ad_id": "ad_1", "spend_usd": 50.0, "delivery_date": "2026-05-30"}]
        outs = {"d1": [{"report_id": "o1", "stage": "outcome", "event": "qualifying_order", "count": 0, "reported_on": "2026-06-04", "settles_on": None}]}
        secs = {"d1": [{"report_id": "r1", "metric": "uninstall_rate", "numerator": 0, "denominator": 10, "reported_on": "2026-06-05", "settles_on": None}]}
        cands = compute_case_metrics(req, scopes, dels, outs, secs, {})
        self.assertEqual(cands[0].primary_status, "unavailable")
        self.assertIsNone(cands[0].primary_value)
        allocs, unalloc = allocate_budget(req, cands, scopes)
        self.assertEqual(allocs, [])
        self.assertEqual(unalloc, 100.0)

    def test_parse_per_ad_values(self) -> None:
        q = "The signed contribution terms are $22 per qualifying unit for ad_09 and $25 for ad_11."
        vals = parse_per_ad_values(q)
        self.assertEqual(vals["ad_09"], 22.0)
        self.assertEqual(vals["ad_11"], 25.0)

    def test_uncapped_eligible_scope_with_null_max_spend(self) -> None:
        req = _req(budget_usd=145.0)
        scopes = [{"scope_id": "s_uncapped", "eligible": 1, "max_spend_usd": None}]
        dels = [{"delivery_id": "d1", "scope_id": "s_uncapped", "ad_id": "ad_1", "spend_usd": 50.0, "delivery_date": "2026-05-30"}]
        outs = {"d1": [{"report_id": "o1", "stage": "outcome", "event": "qualifying_order", "count": 10, "reported_on": "2026-06-04", "settles_on": None}]}
        secs = {"d1": [{"report_id": "r1", "metric": "uninstall_rate", "numerator": 1, "denominator": 20, "reported_on": "2026-06-05", "settles_on": None}]}
        cands = compute_case_metrics(req, scopes, dels, outs, secs, {})
        allocs, unalloc = allocate_budget(req, cands, scopes)
        self.assertEqual(allocs, [{"ad_variant_id": "ad_1", "scope": {"scope_id": "s_uncapped"}, "allocation_usd": 145}])
        self.assertEqual(unalloc, 0.0)

    def test_full_budget_reservation_net_value_from_ad_limit_reason(self) -> None:
        req = _req(
            budget_usd=135.0,
            objective="net_value",
            incentive_cost_usd=0.55,
            question="The reservations are full-budget alternatives. Use at most one and leave the budget unallocated if neither offers positive net value.",
        )
        scopes = [{"scope_id": "s1", "eligible": 1, "max_spend_usd": 135.0}]
        dels = [
            {"delivery_id": "d1", "scope_id": "s1", "ad_id": "ad_a", "spend_usd": 90.0, "delivery_date": "2026-05-30"},
            {"delivery_id": "d2", "scope_id": "s1", "ad_id": "ad_b", "spend_usd": 90.0, "delivery_date": "2026-05-30"},
        ]
        outs = {
            "d1": [{"report_id": "o1", "stage": "outcome", "event": "qualifying_order", "count": 12, "reported_on": "2026-06-04", "settles_on": None}],
            "d2": [{"report_id": "o2", "stage": "outcome", "event": "qualifying_order", "count": 12, "reported_on": "2026-06-04", "settles_on": None}],
        }
        secs = {
            "d1": [{"report_id": "r1", "metric": "uninstall_rate", "numerator": 1, "denominator": 20, "reported_on": "2026-06-05", "settles_on": None}],
            "d2": [{"report_id": "r2", "metric": "uninstall_rate", "numerator": 1, "denominator": 20, "reported_on": "2026-06-05", "settles_on": None}],
        }
        limits = {
            ("s1", "ad_a"): {"limit_id": "l1", "max_spend_usd": 135.0, "reason": "Signed account finance terms. Contribution is $9.20 per qualifying order."},
            ("s1", "ad_b"): {"limit_id": "l2", "max_spend_usd": 135.0, "reason": "Signed account finance terms. Contribution is $6.30 per qualifying order."},
        }
        cands = compute_case_metrics(req, scopes, dels, outs, secs, limits)
        by_ad = {c.ad_id: c for c in cands}
        self.assertEqual(by_ad["ad_a"].primary_status, "projected")
        self.assertEqual(by_ad["ad_a"].primary_value, 20.7)
        self.assertEqual(by_ad["ad_b"].primary_value, -31.5)
        allocs, unalloc = allocate_budget(req, cands, scopes)
        self.assertEqual(allocs, [{"ad_variant_id": "ad_a", "scope": {"scope_id": "s1"}, "allocation_usd": 135}])
        self.assertEqual(unalloc, 0.0)


if __name__ == "__main__":
    unittest.main()
