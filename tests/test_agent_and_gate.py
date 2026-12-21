"""End-to-end tests for the bounded tool-calling agent, deterministic gate, citation guard, and replay."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from code.agent.client import StubLLMClient
from code.agent.loop import run_agent_for_case
from code.contract import load_requests
from code.domain.db import DatabaseStore
from code.domain.solver import build_case_dossier
from code.guards.gate import verify_submission_against_gate
from code.main import run_pipeline


class TestAgentAndGate(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dataset_dir = REPO_ROOT / "dataset"
        cls.sample_reqs = load_requests(cls.dataset_dir / "sample_marketing_requests.csv")

    def test_gate_catches_wrong_allocation_and_retries_to_pass(self) -> None:
        req = self.sample_reqs[0]  # case_01
        client = StubLLMClient(sabotage_first_submit=True)
        with DatabaseStore(self.dataset_dir) as db:
            res = run_agent_for_case(req=req, db=db, client=client, dataset_dir=self.dataset_dir)
        self.assertTrue(res.gate_passed)
        self.assertFalse(res.fallback_used)
        self.assertEqual(len(res.trace["gate_attempts"]), 2)
        self.assertFalse(res.trace["gate_attempts"][0]["passed"])
        self.assertTrue(res.trace["gate_attempts"][1]["passed"])
        self.assertTrue(any("allocations mismatch" in d for d in res.trace["gate_attempts"][0]["diffs"]))

    def test_gate_falls_back_to_canonical_when_retries_exhausted(self) -> None:
        req = self.sample_reqs[0]
        client = StubLLMClient(always_bad_submit=True)
        with DatabaseStore(self.dataset_dir) as db:
            res = run_agent_for_case(
                req=req, db=db, client=client, dataset_dir=self.dataset_dir, max_gate_retries=2
            )
            dossier = build_case_dossier(req, db)
        self.assertFalse(res.gate_passed)
        self.assertTrue(res.fallback_used)
        self.assertEqual(res.output.allocations, dossier.canonical_allocations)
        self.assertEqual(res.output.unallocated_budget_usd, dossier.canonical_unallocated_usd)

    def test_citation_guard_rejects_unopened_source_id(self) -> None:
        req = self.sample_reqs[0]
        with DatabaseStore(self.dataset_dir) as db:
            dossier = build_case_dossier(req, db)
        payload = {
            "allocations": dossier.canonical_allocations,
            "unallocated_budget_usd": dossier.canonical_unallocated_usd,
            "creative_recommendations": [],
            "comparisons": [],
            "evidence_refs": [
                {"source_id": "invented-report_999", "detail": "Fabricated source"}
            ],
            "rationale": "Test rationale.",
        }
        gate_res = verify_submission_against_gate(
            payload=payload,
            dossier=dossier,
            opened_source_ids={req.case_id},
        )
        self.assertFalse(gate_res.passed)
        self.assertTrue(any("invented-report_999" in d for d in gate_res.diffs))

    def test_stub_end_to_end_and_offline_replay_byte_identical(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            traces_dir = td_path / "traces"
            out_live = td_path / "stub_out.csv"
            out_replay = td_path / "replay_out.csv"

            run_pipeline(
                dataset_dir=self.dataset_dir,
                requests_csv=self.dataset_dir / "sample_marketing_requests.csv",
                out_csv=out_live,
                dry_run=False,
                provider="stub",
                traces_dir=traces_dir,
                limit=5,
            )
            run_pipeline(
                dataset_dir=self.dataset_dir,
                requests_csv=self.dataset_dir / "sample_marketing_requests.csv",
                out_csv=out_replay,
                replay_dir=traces_dir,
                limit=5,
            )
            self.assertEqual(out_live.read_bytes(), out_replay.read_bytes())


if __name__ == "__main__":
    unittest.main()
