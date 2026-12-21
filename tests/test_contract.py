"""Unit tests for CSV contract validation and cross-field invariants."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from code.contract import CaseOutput, MarketingRequest, validate_case_output, validate_csv_file
from code.output.writer import write_output_csv


class TestContract(unittest.TestCase):
    def _req(self) -> MarketingRequest:
        return MarketingRequest(
            case_id="case_01",
            campaign_id="campaign_01",
            question="Q",
            as_of="2026-06-05",
            decision_deadline="2026-06-07",
            budget_usd=100.0,
            objective="cost_per_outcome",
            success_event="order",
            outcome_value_usd=None,
            incentive_cost_usd=None,
            secondary_metric="uninstall_rate",
            secondary_operator="<=",
            secondary_limit_pct=10.0,
        )

    def test_valid_case_and_csv_roundtrip(self) -> None:
        req = self._req()
        out = CaseOutput(
            case_id="case_01",
            allocations=[{"ad_variant_id": "ad_1", "scope": {"scope_id": "s1"}, "allocation_usd": 60}],
            unallocated_budget_usd=40.0,
            decision_metrics=[],
            creative_recommendations=[],
            comparisons=[],
            evidence_refs=[{"source_id": "case_01", "detail": "Budget $100"}],
            rationale="Allocate $60 to ad_1 in s1 and hold $40.",
        )
        errs = validate_case_output(out, req, eligible_scope_caps={"s1": 60.0})
        self.assertEqual(errs, [])

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "out.csv"
            write_output_csv([out], p)
            self.assertEqual(validate_csv_file(p, ["case_01"]), [])

    def test_catches_budget_and_cap_violation(self) -> None:
        req = self._req()
        out = CaseOutput(
            case_id="case_01",
            allocations=[{"ad_variant_id": "ad_1", "scope": {"scope_id": "s1"}, "allocation_usd": 90}],
            unallocated_budget_usd=20.0,  # 90 + 20 != 100
            evidence_refs=[{"source_id": "case_01", "detail": "x"}],
            rationale="x",
        )
        errs = validate_case_output(out, req, eligible_scope_caps={"s1": 70.0})
        self.assertTrue(any("over cap" in e for e in errs))
        self.assertTrue(any("budget mismatch" in e for e in errs))


if __name__ == "__main__":
    unittest.main()
