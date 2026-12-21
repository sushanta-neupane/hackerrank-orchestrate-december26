"""Adversarial tests proving the evaluator catches planted decision, citation, rationale, and null/zero errors."""

from __future__ import annotations

import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from code.evaluation.main import evaluate_run
from code.main import run_pipeline


def _mutate_csv_row(src: Path, dst: Path, case_id: str, mutator) -> None:
    with src.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)
    for r in rows:
        if r["case_id"] == case_id:
            mutator(r)
    with dst.open("w", encoding="utf-8", newline="\n") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


class TestEvaluatorAdversarial(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dataset_dir = REPO_ROOT / "dataset"
        cls.sample_reqs = cls.dataset_dir / "sample_marketing_requests.csv"
        cls.tmp = tempfile.TemporaryDirectory()
        cls.tmp_path = Path(cls.tmp.name)
        cls.traces_dir = cls.tmp_path / "traces"
        cls.clean_csv = cls.tmp_path / "clean.csv"
        run_pipeline(
            dataset_dir=cls.dataset_dir,
            requests_csv=cls.sample_reqs,
            out_csv=cls.clean_csv,
            dry_run=False,
            provider="stub",
            traces_dir=cls.traces_dir,
            limit=5,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_clean_run_passes_all_checks_and_writes_reports(self) -> None:
        eval_md = self.tmp_path / "evaluation.md"
        usage_md = self.tmp_path / "usage_report.md"
        verdicts, csv_errs = evaluate_run(
            dataset_dir=self.dataset_dir,
            requests_csv=self.sample_reqs,
            output_csv=self.clean_csv,
            traces_dir=self.traces_dir,
            eval_md_path=eval_md,
            usage_md_path=usage_md,
            limit=5,
        )
        self.assertEqual(csv_errs, [])
        self.assertEqual(len(verdicts), 5)
        self.assertTrue(all(v.verdict == "PASS" for v in verdicts))
        self.assertIn("case_01", eval_md.read_text(encoding="utf-8"))
        self.assertIn("Total Tokens", usage_md.read_text(encoding="utf-8"))

    def test_catches_swapped_allocation(self) -> None:
        bad_csv = self.tmp_path / "swapped_alloc.csv"

        def _swap(r):
            allocs = json.loads(r["allocations_json"])
            allocs[0]["allocation_usd"] = 1
            r["allocations_json"] = json.dumps(allocs, separators=(",", ":"))

        _mutate_csv_row(self.clean_csv, bad_csv, "case_01", _swap)
        verdicts, _ = evaluate_run(
            dataset_dir=self.dataset_dir,
            requests_csv=self.sample_reqs,
            output_csv=bad_csv,
            traces_dir=self.traces_dir,
            limit=5,
        )
        v1 = next(v for v in verdicts if v.case_id == "case_01")
        self.assertEqual(v1.verdict, "FAIL")
        self.assertFalse(v1.decision_ok)

    def test_catches_fabricated_unopened_citation(self) -> None:
        bad_csv = self.tmp_path / "fake_cite.csv"

        def _fake(r):
            refs = json.loads(r["evidence_refs_json"])
            refs.append({"source_id": "fabricated-report_999", "detail": "Invented."})
            r["evidence_refs_json"] = json.dumps(refs, separators=(",", ":"))

        _mutate_csv_row(self.clean_csv, bad_csv, "case_02", _fake)
        verdicts, _ = evaluate_run(
            dataset_dir=self.dataset_dir,
            requests_csv=self.sample_reqs,
            output_csv=bad_csv,
            traces_dir=self.traces_dir,
            limit=5,
        )
        v2 = next(v for v in verdicts if v.case_id == "case_02")
        self.assertEqual(v2.verdict, "FAIL")
        self.assertFalse(v2.evidence_ok)
        self.assertIn("fabricated-report_999", v2.reason)

    def test_catches_blank_dropped_rationale(self) -> None:
        bad_csv = self.tmp_path / "blank_rationale.csv"

        def _blank(r):
            r["rationale"] = ""

        _mutate_csv_row(self.clean_csv, bad_csv, "case_03", _blank)
        verdicts, _ = evaluate_run(
            dataset_dir=self.dataset_dir,
            requests_csv=self.sample_reqs,
            output_csv=bad_csv,
            traces_dir=self.traces_dir,
            limit=5,
        )
        v3 = next(v for v in verdicts if v.case_id == "case_03")
        self.assertEqual(v3.verdict, "FAIL")
        self.assertFalse(v3.reasoning_ok)

    def test_catches_pending_mutated_to_zero(self) -> None:
        bad_csv = self.tmp_path / "pending_to_zero.csv"

        def _zero_pending(r):
            dms = json.loads(r["decision_metrics_json"])
            for dm in dms:
                if dm["secondary"]["status"] == "pending":
                    dm["secondary"]["status"] = "confirmed"
                    dm["secondary"]["value"] = 0.0
                    dm["secondary"]["meets_limit"] = True
            r["decision_metrics_json"] = json.dumps(dms, separators=(",", ":"))

        _mutate_csv_row(self.clean_csv, bad_csv, "case_01", _zero_pending)
        verdicts, _ = evaluate_run(
            dataset_dir=self.dataset_dir,
            requests_csv=self.sample_reqs,
            output_csv=bad_csv,
            traces_dir=self.traces_dir,
            limit=5,
        )
        v1 = next(v for v in verdicts if v.case_id == "case_01")
        self.assertEqual(v1.verdict, "FAIL")
        self.assertFalse(v1.decision_ok)


if __name__ == "__main__":
    unittest.main()
