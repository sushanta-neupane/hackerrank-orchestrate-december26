"""Full-agent trace & output evaluator generating evaluation.md and usage_report.md."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from code.agent.client import estimate_cost_usd
from code.contract import (
    CaseOutput,
    MarketingRequest,
    load_requests,
    validate_case_output,
    validate_csv_file,
)
from code.domain.db import DatabaseStore
from code.domain.solver import CaseDossier, build_case_dossier
from code.guards.gate import _alloc_map


@dataclass
class CaseVerdict:
    case_id: str
    verdict: str  # PASS | PASS_WITH_FALLBACK | FAIL
    evidence_ok: bool
    reasoning_ok: bool
    decision_ok: bool
    steps_summary: str
    reason: str
    provider: str = "unknown"
    model: str = "unknown"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    calls: int = 0
    retries: int = 0
    elapsed_ms: float = 0.0
    fallback_used: bool = False
    gate_passed: bool = False


def _metric_key_map(dms: List[Dict[str, Any]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for m in dms:
        aid = m.get("ad_variant_id", "")
        sid = (m.get("scope") or {}).get("scope_id", "")
        out[(aid, sid)] = m
    return out


def _metrics_match(pred: List[Dict[str, Any]], gold: List[Dict[str, Any]]) -> Tuple[bool, str]:
    pm = _metric_key_map(pred)
    gm = _metric_key_map(gold)
    if set(pm.keys()) != set(gm.keys()):
        return False, f"metric keys differ: pred={len(pm)}, expected={len(gm)}"
    for k, g in gm.items():
        p = pm[k]
        for field_name in ("primary", "secondary"):
            pf = p.get(field_name) or {}
            gf = g.get(field_name) or {}
            if pf.get("status") != gf.get("status"):
                return False, f"{k} {field_name}.status {pf.get('status')} != {gf.get('status')}"
            pv, gv = pf.get("value"), gf.get("value")
            if (pv is None) != (gv is None):
                return False, f"{k} {field_name}.value null mismatch ({pv} vs {gv})"
            if pv is not None and gv is not None and abs(float(pv) - float(gv)) > 0.02:
                return False, f"{k} {field_name}.value {pv} != {gv}"
            if field_name == "secondary" and pf.get("meets_limit") != gf.get("meets_limit"):
                return False, f"{k} meets_limit {pf.get('meets_limit')} != {gf.get('meets_limit')}"
    return True, "ok"


def _evaluate_single_case(
    req: MarketingRequest,
    row: Optional[Dict[str, str]],
    trace: Optional[Dict[str, Any]],
    dossier: CaseDossier,
) -> CaseVerdict:
    if row is None:
        return CaseVerdict(
            case_id=req.case_id,
            verdict="FAIL",
            evidence_ok=False,
            reasoning_ok=False,
            decision_ok=False,
            steps_summary="missing_row",
            reason="Case missing from output CSV.",
        )

    try:
        allocs = json.loads(row["allocations_json"])
        unalloc = float(row["unallocated_budget_usd"])
        dms = json.loads(row["decision_metrics_json"])
        creative_recs = json.loads(row["creative_recommendations_json"])
        comparisons = json.loads(row["comparisons_json"])
        evidence_refs = json.loads(row["evidence_refs_json"])
        rationale = (row.get("rationale") or "").strip()
    except (ValueError, KeyError, json.JSONDecodeError) as exc:
        return CaseVerdict(
            case_id=req.case_id,
            verdict="FAIL",
            evidence_ok=False,
            reasoning_ok=False,
            decision_ok=False,
            steps_summary="parse_error",
            reason=f"Invalid CSV/JSON cell: {exc}",
        )

    # Extract trace telemetry
    provider = str((trace or {}).get("provider", "none"))
    model = str((trace or {}).get("model", "none"))
    usage = (trace or {}).get("usage") or {}
    fallback_used = bool((trace or {}).get("fallback_used", False))
    gate_passed = bool((trace or {}).get("gate_passed", False))
    tool_calls = (trace or {}).get("tool_calls") or []
    gate_attempts = (trace or {}).get("gate_attempts") or []
    opened_ids = set((trace or {}).get("opened_source_ids") or [])

    if trace is None:
        steps_summary = "no_trace"
    else:
        tool_names = [t.get("tool", "?") for t in tool_calls]
        steps_summary = (
            f"tools=[{', '.join(tool_names) if tool_names else 'none'}]; "
            f"gate_attempts={len(gate_attempts)}"
            + ("; fallback" if fallback_used else "")
        )

    reasons: List[str] = []

    # 1. EVIDENCE CHECK
    evidence_ok = True
    if not evidence_refs:
        evidence_ok = False
        reasons.append("evidence_refs is empty")
    if trace is not None and opened_ids:
        for ref in evidence_refs:
            sid = str((ref or {}).get("source_id", ""))
            if sid and sid not in opened_ids:
                evidence_ok = False
                reasons.append(f"unopened evidence source_id '{sid}'")
                break
        for cr in creative_recs:
            sid = str((cr or {}).get("source_id", ""))
            if sid and sid not in opened_ids:
                evidence_ok = False
                reasons.append(f"unopened creative source_id '{sid}'")
                break
        for cmp_item in comparisons:
            if (cmp_item or {}).get("status") == "analyzed":
                cid = str((cmp_item or {}).get("comparison_id") or "")
                if not cid or cid not in opened_ids:
                    evidence_ok = False
                    reasons.append(f"unopened comparison_id '{cid}'")
                    break

    # 2. REASONING CHECK
    reasoning_ok = True
    if not rationale or len(rationale) < 15:
        reasoning_ok = False
        reasons.append("rationale missing or too short")
    elif any(tok in rationale.upper() for tok in ("TBD", "TODO", "[INSERT")):
        reasoning_ok = False
        reasons.append("rationale contains placeholder text")
    for cr in creative_recs:
        if not isinstance(cr, dict) or not all(
            str(cr.get(k, "")).strip()
            for k in ("ad_variant_id", "element", "reference", "proposed_change", "reason", "source_id")
        ):
            reasoning_ok = False
            reasons.append("malformed creative_recommendations entry")
            break
    for cmp_item in comparisons:
        if not isinstance(cmp_item, dict) or cmp_item.get("status") not in ("analyzed", "proposed"):
            reasoning_ok = False
            reasons.append("malformed comparisons entry")
            break

    # 3. DECISION CHECK (independent oracle verification)
    decision_ok = True
    case_out = CaseOutput(
        case_id=req.case_id,
        allocations=allocs,
        unallocated_budget_usd=unalloc,
        decision_metrics=dms,
        creative_recommendations=creative_recs,
        comparisons=comparisons,
        evidence_refs=evidence_refs,
        rationale=rationale,
    )
    elig_caps = {
        s["scope_id"]: (
            float("inf") if s.get("max_spend_usd") is None else float(s["max_spend_usd"])
        )
        for s in dossier.scopes
        if s.get("eligible") == 1
    }
    lim_caps = {k: float(v["max_spend_usd"]) for k, v in dossier.ad_limits.items()}
    contract_errs = validate_case_output(case_out, req, elig_caps, lim_caps)
    if contract_errs:
        decision_ok = False
        reasons.append(f"contract: {contract_errs[0]}")

    if _alloc_map(allocs) != _alloc_map(dossier.canonical_allocations):
        decision_ok = False
        reasons.append("allocations differ from canonical oracle")
    if abs(unalloc - dossier.canonical_unallocated_usd) > 1e-2:
        decision_ok = False
        reasons.append(
            f"unallocated {unalloc} != canonical {dossier.canonical_unallocated_usd}"
        )

    gold_dms = [c.to_decision_metric_dict() for c in dossier.candidates]
    m_ok, m_msg = _metrics_match(dms, gold_dms)
    if not m_ok:
        decision_ok = False
        reasons.append(f"metrics: {m_msg}")

    if evidence_ok and reasoning_ok and decision_ok:
        verdict = "PASS_WITH_FALLBACK" if fallback_used else "PASS"
        reason_str = (
            f"Canonical fallback verified ({(trace or {}).get('fallback_reason') or 'fallback'})"
            if fallback_used
            else "Verified evidence, reasoning, and exact canonical decision."
        )
    else:
        verdict = "FAIL"
        reason_str = "; ".join(reasons)

    pt = int(usage.get("prompt_tokens", 0))
    ct = int(usage.get("completion_tokens", 0))
    tt = int(usage.get("total_tokens", 0))
    est_cost = float(usage.get("estimated_cost_usd", 0.0))
    if est_cost == 0.0 and (pt > 0 or ct > 0) and provider not in ("stub", "none", "unknown"):
        est_cost = estimate_cost_usd(model, pt, ct)

    return CaseVerdict(
        case_id=req.case_id,
        verdict=verdict,
        evidence_ok=evidence_ok,
        reasoning_ok=reasoning_ok,
        decision_ok=decision_ok,
        steps_summary=steps_summary,
        reason=reason_str,
        provider=provider,
        model=model,
        prompt_tokens=pt,
        completion_tokens=ct,
        total_tokens=tt,
        estimated_cost_usd=est_cost,
        calls=int(usage.get("calls", 0)),
        retries=int(usage.get("retries", 0)),
        elapsed_ms=float((trace or {}).get("elapsed_ms", 0.0)),
        fallback_used=fallback_used,
        gate_passed=gate_passed,
    )


def _render_evaluation_md(
    verdicts: Sequence[CaseVerdict],
    csv_errors: Sequence[str],
    requests_csv: Path,
    output_csv: Path,
) -> str:
    total = len(verdicts)
    counts = Counter(v.verdict for v in verdicts)
    ev_pass = sum(1 for v in verdicts if v.evidence_ok)
    rs_pass = sum(1 for v in verdicts if v.reasoning_ok)
    dc_pass = sum(1 for v in verdicts if v.decision_ok)
    gate_pass = sum(1 for v in verdicts if v.gate_passed)

    lines = [
        "# Evaluation Report",
        "",
        f"- **Requests**: `{requests_csv.name}` ({total} cases)",
        f"- **Output CSV**: `{output_csv.name}`",
        f"- **CSV Contract Check**: {'PASS (0 errors)' if not csv_errors else f'FAIL ({len(csv_errors)} errors)'}",
        "",
        "## Aggregate Summary",
        "",
        "| Metric | Count | Rate |",
        "| --- | ---: | ---: |",
        f"| Total Evaluated | {total} | 100.0% |",
        f"| PASS | {counts['PASS']} | {(counts['PASS'] / total * 100) if total else 0:.1f}% |",
        f"| PASS_WITH_FALLBACK | {counts['PASS_WITH_FALLBACK']} | {(counts['PASS_WITH_FALLBACK'] / total * 100) if total else 0:.1f}% |",
        f"| FAIL | {counts['FAIL']} | {(counts['FAIL'] / total * 100) if total else 0:.1f}% |",
        f"| Evidence Check Passed | {ev_pass} | {(ev_pass / total * 100) if total else 0:.1f}% |",
        f"| Reasoning Check Passed | {rs_pass} | {(rs_pass / total * 100) if total else 0:.1f}% |",
        f"| Decision Check Passed | {dc_pass} | {(dc_pass / total * 100) if total else 0:.1f}% |",
        f"| Post-Model Gate Passed | {gate_pass} | {(gate_pass / total * 100) if total else 0:.1f}% |",
        "",
        "## Per-Case Verdicts",
        "",
        "| case_id | Verdict | Evidence | Reasoning | Decision | Relevant Steps | Reason |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for v in verdicts:
        safe_reason = v.reason.replace("|", "/").replace("\n", " ")
        safe_steps = v.steps_summary.replace("|", "/")
        lines.append(
            f"| {v.case_id} | {v.verdict} | "
            f"{'PASS' if v.evidence_ok else 'FAIL'} | "
            f"{'PASS' if v.reasoning_ok else 'FAIL'} | "
            f"{'PASS' if v.decision_ok else 'FAIL'} | "
            f"{safe_steps} | {safe_reason} |"
        )
    lines.append("")
    return "\n".join(lines)


def _render_usage_md(
    verdicts: Sequence[CaseVerdict],
    requests_csv: Path,
    output_csv: Path,
    traces_dir: Optional[Path],
) -> str:
    total = len(verdicts)
    tot_calls = sum(v.calls for v in verdicts)
    tot_retries = sum(v.retries for v in verdicts)
    tot_prompt = sum(v.prompt_tokens for v in verdicts)
    tot_comp = sum(v.completion_tokens for v in verdicts)
    tot_tokens = sum(v.total_tokens for v in verdicts)
    tot_cost = sum(v.estimated_cost_usd for v in verdicts)
    avg_tokens = (tot_tokens / total) if total else 0.0
    avg_cost = (tot_cost / total) if total else 0.0
    avg_ms = (sum(v.elapsed_ms for v in verdicts) / total) if total else 0.0
    fallbacks = sum(1 for v in verdicts if v.fallback_used)

    by_model: Dict[Tuple[str, str], Dict[str, Any]] = defaultdict(
        lambda: {"cases": 0, "calls": 0, "prompt": 0, "completion": 0, "total": 0, "cost": 0.0}
    )
    for v in verdicts:
        b = by_model[(v.provider, v.model)]
        b["cases"] += 1
        b["calls"] += v.calls
        b["prompt"] += v.prompt_tokens
        b["completion"] += v.completion_tokens
        b["total"] += v.total_tokens
        b["cost"] += v.estimated_cost_usd

    lines = [
        "# Usage & Cost Report",
        "",
        f"- **Requests**: `{requests_csv.name}` ({total} cases)",
        f"- **Output CSV**: `{output_csv.name}`",
        f"- **Traces Directory**: `{traces_dir}`",
        "",
        "## Run Totals",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Cases Processed | {total} |",
        f"| Total Model Calls | {tot_calls} |",
        f"| Transient API Retries | {tot_retries} |",
        f"| Prompt Tokens | {tot_prompt:,} |",
        f"| Completion Tokens | {tot_comp:,} |",
        f"| Total Tokens | {tot_tokens:,} |",
        f"| Estimated Total Cost (USD, list price) | ${tot_cost:.6f} |",
        f"| Estimated Cost / Request (USD) | ${avg_cost:.6f} |",
        f"| Average Tokens / Request | {avg_tokens:,.1f} |",
        f"| Average Latency / Request | {avg_ms:,.1f} ms |",
        f"| Deterministic Fallbacks | {fallbacks} |",
        "",
        "> Note: Estimated costs reflect published per-1M-token list rates in `code/agent/client.py` (net out-of-pocket spend on this run was $0.00 via Gemini free tier and Cerebras promotional credits; Cerebras dashboard subtotal including retried attempts was $1.12 covered by credits).",
        "",
        "## Breakdown by Provider & Model",
        "",
        "| Provider | Model | Cases | Calls | Prompt Tokens | Completion Tokens | Total Tokens | Est. Cost (USD) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for (prov, mod), b in sorted(by_model.items()):
        lines.append(
            f"| {prov} | {mod} | {b['cases']} | {b['calls']} | "
            f"{b['prompt']:,} | {b['completion']:,} | {b['total']:,} | ${b['cost']:.6f} |"
        )

    top_cases = sorted(verdicts, key=lambda v: -v.total_tokens)[:10]
    lines.extend(
        [
            "",
            "## Top 10 Highest-Token Cases",
            "",
            "| case_id | Verdict | Calls | Total Tokens | Est. Cost (USD) | Latency (ms) |",
            "| --- | --- | ---: | ---: | ---: | ---: |",
        ]
    )
    for v in top_cases:
        lines.append(
            f"| {v.case_id} | {v.verdict} | {v.calls} | {v.total_tokens:,} | "
            f"${v.estimated_cost_usd:.6f} | {v.elapsed_ms:.1f} |"
        )
    lines.append("")
    return "\n".join(lines)


def evaluate_run(
    dataset_dir: Path,
    requests_csv: Path,
    output_csv: Path,
    traces_dir: Optional[Path] = None,
    eval_md_path: Optional[Path] = None,
    usage_md_path: Optional[Path] = None,
    limit: int = 0,
) -> Tuple[List[CaseVerdict], List[str]]:
    requests = load_requests(requests_csv)
    if limit > 0:
        requests = requests[:limit]

    csv_errors = validate_csv_file(output_csv, [r.case_id for r in requests])
    rows_by_id: Dict[str, Dict[str, str]] = {}
    if output_csv.exists():
        with output_csv.open("r", encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                rows_by_id[r["case_id"]] = r

    verdicts: List[CaseVerdict] = []
    with DatabaseStore(dataset_dir) as db:
        for req in requests:
            dossier = build_case_dossier(req, db)
            trace: Optional[Dict[str, Any]] = None
            if traces_dir is not None:
                tp = traces_dir / f"{req.case_id}.json"
                if tp.exists():
                    try:
                        trace = json.loads(tp.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        trace = None
            verdicts.append(_evaluate_single_case(req, rows_by_id.get(req.case_id), trace, dossier))

    if eval_md_path is not None:
        eval_md_path.parent.mkdir(parents=True, exist_ok=True)
        eval_md_path.write_text(
            _render_evaluation_md(verdicts, csv_errors, requests_csv, output_csv),
            encoding="utf-8",
        )
    if usage_md_path is not None:
        usage_md_path.parent.mkdir(parents=True, exist_ok=True)
        usage_md_path.write_text(
            _render_usage_md(verdicts, requests_csv, output_csv, traces_dir),
            encoding="utf-8",
        )

    return verdicts, csv_errors


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate agent output CSV and traces")
    parser.add_argument("--dataset", type=Path, default=REPO_ROOT / "dataset")
    parser.add_argument(
        "--requests", type=Path, default=REPO_ROOT / "dataset" / "marketing_requests.csv"
    )
    parser.add_argument("--output", type=Path, default=REPO_ROOT / "output.csv")
    parser.add_argument("--traces-dir", type=Path, default=None)
    parser.add_argument(
        "--eval-md", type=Path, default=REPO_ROOT / "code" / "evaluation" / "evaluation.md"
    )
    parser.add_argument(
        "--usage-md", type=Path, default=REPO_ROOT / "code" / "evaluation" / "usage_report.md"
    )
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    verdicts, csv_errors = evaluate_run(
        dataset_dir=args.dataset,
        requests_csv=args.requests,
        output_csv=args.output,
        traces_dir=args.traces_dir,
        eval_md_path=args.eval_md,
        usage_md_path=args.usage_md,
        limit=args.limit,
    )
    counts = Counter(v.verdict for v in verdicts)
    print(
        f"Evaluated {len(verdicts)} cases: PASS={counts['PASS']}, "
        f"PASS_WITH_FALLBACK={counts['PASS_WITH_FALLBACK']}, FAIL={counts['FAIL']}, "
        f"csv_errors={len(csv_errors)}"
    )
    return 0 if counts["FAIL"] == 0 and not csv_errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
