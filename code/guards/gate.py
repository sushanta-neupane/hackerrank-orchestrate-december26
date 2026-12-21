"""Post-model deterministic gate, citation guard, and diff-feedback generator."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from code.contract import CaseOutput, validate_case_output
from code.domain.solver import CaseDossier, _build_evidence_refs, _build_fallback_rationale


@dataclass
class GateResult:
    passed: bool
    diffs: List[str] = field(default_factory=list)
    output: Optional[CaseOutput] = None


def _alloc_map(allocs: List[Dict[str, Any]]) -> Dict[Tuple[str, str], float]:
    out: Dict[Tuple[str, str], float] = {}
    for a in allocs:
        if not isinstance(a, dict):
            continue
        aid = str(a.get("ad_variant_id", ""))
        sc = a.get("scope") or {}
        sid = str(sc.get("scope_id", "")) if isinstance(sc, dict) else ""
        amt = a.get("allocation_usd")
        if aid and sid and isinstance(amt, (int, float)):
            out[(aid, sid)] = round(float(amt), 2)
    return out


def verify_submission_against_gate(
    payload: Dict[str, Any],
    dossier: CaseDossier,
    opened_source_ids: Set[str],
) -> GateResult:
    """Assert every contract, allocation, guardrail, schema, and citation invariant.

    Returns GateResult(passed=True, output=CaseOutput) when all checks pass, or
    GateResult(passed=False, diffs=[...]) with concise actionable diff feedback.
    """
    req = dossier.request
    diffs: List[str] = []

    allocs = payload.get("allocations")
    unalloc = payload.get("unallocated_budget_usd")
    creative_recs = payload.get("creative_recommendations", [])
    comparisons = payload.get("comparisons", [])
    evidence_refs = payload.get("evidence_refs", [])
    rationale = str(payload.get("rationale") or "").strip()

    if not isinstance(allocs, list):
        diffs.append("allocations must be a JSON array")
        allocs = []
    if not isinstance(unalloc, (int, float)):
        diffs.append("unallocated_budget_usd must be a number")
        unalloc = req.budget_usd
    if not isinstance(creative_recs, list):
        diffs.append("creative_recommendations must be a JSON array")
        creative_recs = []
    if not isinstance(comparisons, list):
        diffs.append("comparisons must be a JSON array")
        comparisons = []
    if not isinstance(evidence_refs, list):
        diffs.append("evidence_refs must be a JSON array")
        evidence_refs = []

    candidate_out = CaseOutput(
        case_id=req.case_id,
        allocations=allocs,
        unallocated_budget_usd=float(unalloc),
        # Decision metrics are always sourced directly from the deterministic oracle
        decision_metrics=[c.to_decision_metric_dict() for c in dossier.candidates],
        creative_recommendations=creative_recs,
        comparisons=comparisons,
        evidence_refs=evidence_refs,
        rationale=rationale,
    )

    # 1. Contract & cap invariant validation
    elig_caps = {
        s["scope_id"]: (
            float("inf") if s.get("max_spend_usd") is None else float(s["max_spend_usd"])
        )
        for s in dossier.scopes
        if s.get("eligible") == 1
    }
    lim_caps = {k: float(v["max_spend_usd"]) for k, v in dossier.ad_limits.items()}
    diffs.extend(validate_case_output(candidate_out, req, elig_caps, lim_caps))

    # 2. Exact match against canonical deterministic allocation oracle
    pred_map = _alloc_map(allocs)
    gold_map = _alloc_map(dossier.canonical_allocations)
    if pred_map != gold_map:
        diffs.append(
            f"allocations mismatch: got {allocs}, expected canonical {dossier.canonical_allocations}"
        )
    if abs(float(unalloc) - dossier.canonical_unallocated_usd) > 1e-2:
        diffs.append(
            f"unallocated_budget_usd mismatch: got {unalloc}, expected {dossier.canonical_unallocated_usd}"
        )

    # 3. Citation guard: every cited source_id must have been opened by a tool call
    for idx, ref in enumerate(evidence_refs):
        if not isinstance(ref, dict) or not ref.get("source_id") or not ref.get("detail"):
            diffs.append(f"evidence_refs[{idx}] must have non-empty source_id and detail")
            continue
        sid = str(ref["source_id"])
        if sid not in opened_source_ids:
            diffs.append(
                f"evidence_refs[{idx}] cites unopened/unknown source_id '{sid}'"
            )

    # 4. Creative recommendation schema & citation check
    req_cr_keys = ("ad_variant_id", "element", "reference", "proposed_change", "reason", "source_id")
    for idx, cr in enumerate(creative_recs):
        if not isinstance(cr, dict):
            diffs.append(f"creative_recommendations[{idx}] must be an object")
            continue
        missing = [k for k in req_cr_keys if not str(cr.get(k, "")).strip()]
        if missing:
            diffs.append(f"creative_recommendations[{idx}] missing required fields: {missing}")
        elif str(cr["source_id"]) not in opened_source_ids:
            diffs.append(
                f"creative_recommendations[{idx}] cites unopened source_id '{cr['source_id']}'"
            )

    # 5. Comparisons schema check
    for idx, cmp_item in enumerate(comparisons):
        if not isinstance(cmp_item, dict):
            diffs.append(f"comparisons[{idx}] must be an object")
            continue
        st = cmp_item.get("status")
        if st not in ("analyzed", "proposed"):
            diffs.append(f"comparisons[{idx}] invalid status: {st}")
        if st == "analyzed":
            cid = cmp_item.get("comparison_id")
            if not cid or str(cid) not in opened_source_ids:
                diffs.append(
                    f"comparisons[{idx}] analyzed comparison_id '{cid}' was not opened"
                )
        for arr_key in ("arms", "varied", "held_fixed"):
            if not isinstance(cmp_item.get(arr_key), list):
                diffs.append(f"comparisons[{idx}].{arr_key} must be a list")
        if not str(cmp_item.get("finding", "")).strip():
            diffs.append(f"comparisons[{idx}].finding is empty")

    if diffs:
        return GateResult(passed=False, diffs=diffs, output=None)
    return GateResult(passed=True, diffs=[], output=candidate_out)


def build_canonical_fallback(dossier: CaseDossier) -> CaseOutput:
    """Banked deterministic fallback when LLM fails or exhausts gate retries."""
    return CaseOutput(
        case_id=dossier.request.case_id,
        allocations=dossier.canonical_allocations,
        unallocated_budget_usd=dossier.canonical_unallocated_usd,
        decision_metrics=[c.to_decision_metric_dict() for c in dossier.candidates],
        creative_recommendations=[],
        comparisons=[],
        evidence_refs=_build_evidence_refs(dossier),
        rationale=_build_fallback_rationale(dossier),
    )
