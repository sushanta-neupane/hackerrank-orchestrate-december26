"""Deterministic canonical case solver (also serves as banked fallback & gate oracle)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Tuple

from code.contract import CaseOutput, MarketingRequest
from code.domain.allocator import allocate_budget
from code.domain.db import DatabaseStore
from code.domain.metrics import CandidateMetrics, compute_case_metrics


@dataclass(frozen=True)
class CaseDossier:
    request: MarketingRequest
    scopes: List[Dict[str, Any]]
    deliveries: List[Dict[str, Any]]
    outcomes_by_del: Dict[str, List[Dict[str, Any]]]
    secondaries_by_del: Dict[str, List[Dict[str, Any]]]
    ad_limits: Dict[Tuple[str, str], Dict[str, Any]]
    ads: Dict[str, Dict[str, Any]]
    ab_tests: List[Dict[str, Any]]
    video_segments: List[Dict[str, Any]]
    brief_text: str
    candidates: List[CandidateMetrics]
    canonical_allocations: List[Dict[str, Any]]
    canonical_unallocated_usd: float


def build_case_dossier(req: MarketingRequest, db: DatabaseStore) -> CaseDossier:
    scopes = db.get_case_scopes(req.case_id)
    scope_ids = [s["scope_id"] for s in scopes]
    deliveries = db.get_deliveries_for_scopes(scope_ids, as_of=req.as_of)
    del_ids = [d["delivery_id"] for d in deliveries]
    ad_ids = sorted({d["ad_id"] for d in deliveries})

    outcomes_by_del = db.get_outcome_reports(del_ids, as_of=req.as_of)
    secondaries_by_del = db.get_secondary_reports(del_ids, as_of=req.as_of)
    ad_limits = db.get_ad_limits_for_scopes(scope_ids, as_of=req.as_of)
    ads = db.get_ads(ad_ids)
    ab_tests = db.get_ab_tests(del_ids, as_of=req.as_of)
    video_segments = db.get_video_segments(del_ids, as_of=req.as_of)
    brief_text = db.get_campaign_brief(req.campaign_id)

    candidates = compute_case_metrics(
        req=req,
        scopes=scopes,
        deliveries=deliveries,
        outcomes_by_del=outcomes_by_del,
        secondaries_by_del=secondaries_by_del,
        ad_limits=ad_limits,
        brief_text=brief_text,
    )
    allocations, unallocated = allocate_budget(req, candidates, scopes)

    return CaseDossier(
        request=req,
        scopes=scopes,
        deliveries=deliveries,
        outcomes_by_del=outcomes_by_del,
        secondaries_by_del=secondaries_by_del,
        ad_limits=ad_limits,
        ads=ads,
        ab_tests=ab_tests,
        video_segments=video_segments,
        brief_text=brief_text,
        candidates=candidates,
        canonical_allocations=allocations,
        canonical_unallocated_usd=unallocated,
    )


def _build_evidence_refs(dossier: CaseDossier) -> List[Dict[str, str]]:
    req = dossier.request
    refs: List[Dict[str, str]] = [
        {
            "source_id": req.case_id,
            "detail": (
                f"Objective {req.objective} on {req.success_event}; "
                f"budget ${req.budget_usd:g}, cutoff {req.as_of}, "
                f"guardrail {req.secondary_metric} {req.secondary_operator} {req.secondary_limit_pct:g}%."
            ),
        }
    ]
    seen = {req.case_id}

    def _add(source_id: str, detail: str) -> None:
        if source_id and source_id not in seen:
            seen.add(source_id)
            refs.append({"source_id": source_id, "detail": detail})

    for s in dossier.scopes:
        if s.get("eligible") == 1:
            loc = s.get("region") or s.get("country") or s["scope_id"]
            cap_txt = (
                "No scope spend cap."
                if s.get("max_spend_usd") is None
                else f"Spend cap ${float(s['max_spend_usd']):g}."
            )
            _add(s["scope_id"], f"Eligible placement in {loc}. {cap_txt}")

    for c in dossier.candidates:
        for o in c.outcome_reports:
            _add(
                o["report_id"],
                f"Qualifying outcome report for {c.ad_id} in {c.scope_id}: count={o['count']}.",
            )
        for sr in c.secondary_reports:
            if sr["numerator"] is None:
                _add(
                    sr["report_id"],
                    f"{req.secondary_metric} pending (settles {sr['settles_on']}).",
                )
            else:
                _add(
                    sr["report_id"],
                    f"{req.secondary_metric} was {sr['numerator']} of {sr['denominator']} over {sr['window_days']} days.",
                )
        if c.ad_limit is not None:
            _add(
                c.ad_limit["limit_id"],
                f"Ad limit ${c.ad_limit['max_spend_usd']:g} for {c.ad_id} in {c.scope_id}: {c.ad_limit['reason']}",
            )
        for d in c.deliveries:
            _add(
                d["delivery_id"],
                f"{c.ad_id} ran in {c.scope_id} on {d['delivery_date']} and spent ${d['spend_usd']:g}.",
            )

    for ab in dossier.ab_tests:
        _add(
            ab["comparison_id"],
            f"A/B comparison ({ab['assignment_method']}): varied={ab['changed_element']}; fixed={ab['held_fixed']}.",
        )

    return refs


def _build_fallback_rationale(dossier: CaseDossier) -> str:
    req = dossier.request
    if not dossier.canonical_allocations:
        return (
            f"Hold all ${req.budget_usd:g} unallocated at cutoff {req.as_of}: "
            f"no eligible placement cleared {req.secondary_metric} "
            f"{req.secondary_operator} {req.secondary_limit_pct:g}% with positive cap."
        )
    parts = [
        f"{a['ad_variant_id']} in {a['scope']['scope_id']} (${a['allocation_usd']})"
        for a in dossier.canonical_allocations
    ]
    return (
        f"Fund {', '.join(parts)} under {req.objective} and "
        f"{req.secondary_metric} {req.secondary_operator} {req.secondary_limit_pct:g}% at cutoff {req.as_of}; "
        f"leave ${dossier.canonical_unallocated_usd:g} unallocated."
    )


def solve_case_deterministic(
    req: MarketingRequest, db: DatabaseStore
) -> Tuple[CaseOutput, CaseDossier]:
    dossier = build_case_dossier(req, db)
    out = CaseOutput(
        case_id=req.case_id,
        allocations=dossier.canonical_allocations,
        unallocated_budget_usd=dossier.canonical_unallocated_usd,
        decision_metrics=[c.to_decision_metric_dict() for c in dossier.candidates],
        creative_recommendations=[],
        comparisons=[],
        evidence_refs=_build_evidence_refs(dossier),
        rationale=_build_fallback_rationale(dossier),
    )
    return out, dossier
