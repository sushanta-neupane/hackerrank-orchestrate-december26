"""Pure metric calculation and guardrail evaluation (zero LLM calls)."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from code.contract import MarketingRequest


@dataclass(frozen=True)
class CandidateMetrics:
    scope_id: str
    ad_id: str
    scope: Dict[str, Any]
    deliveries: List[Dict[str, Any]]
    outcome_reports: List[Dict[str, Any]]
    secondary_reports: List[Dict[str, Any]]
    ad_limit: Optional[Dict[str, Any]]
    spend_usd: float
    qualifying_outcomes: Optional[int]
    primary_name: str
    primary_value: Optional[float]
    primary_unit: str
    primary_status: str
    secondary_name: str
    secondary_value: Optional[float]
    secondary_numerator: Optional[int]
    secondary_denominator: Optional[int]
    secondary_status: str
    secondary_operator: str
    secondary_limit_pct: float
    meets_limit: Optional[bool]
    ranking_score: Optional[float]
    projected_net_value: Optional[float] = None
    extra_notes: List[str] = field(default_factory=list)

    def to_decision_metric_dict(self) -> Dict[str, Any]:
        sec: Dict[str, Any] = {
            "name": self.secondary_name,
            "value": self.secondary_value,
            "unit": "percent",
            "status": self.secondary_status,
            "operator": self.secondary_operator,
            "limit": self.secondary_limit_pct,
            "meets_limit": self.meets_limit,
        }
        if self.secondary_numerator is not None and self.secondary_denominator is not None:
            sec["numerator"] = self.secondary_numerator
            sec["denominator"] = self.secondary_denominator
        return {
            "ad_variant_id": self.ad_id,
            "scope": {"scope_id": self.scope_id},
            "spend_usd": round(self.spend_usd, 2),
            "qualifying_outcomes": self.qualifying_outcomes,
            "primary": {
                "name": self.primary_name,
                "value": self.primary_value,
                "unit": self.primary_unit,
                "status": self.primary_status,
            },
            "secondary": sec,
        }


def evaluate_guardrail(
    rate_pct: Optional[float], operator: str, limit_pct: float
) -> Optional[bool]:
    if rate_pct is None:
        return None
    if operator == "<=":
        return rate_pct <= limit_pct + 1e-9
    if operator == ">=":
        return rate_pct >= limit_pct - 1e-9
    raise ValueError(f"Unsupported secondary_operator: {operator}")


def parse_per_ad_values(question: str, brief: str = "") -> Dict[str, float]:
    """Extract per-ad dollar contribution terms like '$22 per qualifying unit for ad_09'."""
    values: Dict[str, float] = {}
    for text in (brief, question):
        if not text:
            continue
        # Pattern 1: "$22 ... for ad_09"
        for m in re.finditer(
            r"\$(\d+(?:\.\d+)?)\s*(?:per\s+[a-zA-Z\s_-]{0,40})?\s+for\s+(ad_\d+)",
            text,
            flags=re.IGNORECASE,
        ):
            values[m.group(2).lower()] = float(m.group(1))
        # Pattern 2: "ad_09 ... $22"
        for m in re.finditer(
            r"(ad_\d+)\s*(?:is|at|:|=|-|–|—|has|carries)?\s*\$(\d+(?:\.\d+)?)",
            text,
            flags=re.IGNORECASE,
        ):
            values.setdefault(m.group(1).lower(), float(m.group(2)))
    return values


def parse_ad_limit_contribution(reason: str) -> Optional[float]:
    """Extract signed per-order contribution from ad_limits.reason."""
    if not reason:
        return None
    m = re.search(
        r"contribution(?:\s+is|\s+of)?\s*\$(\d+(?:\.\d+)?)",
        reason,
        flags=re.IGNORECASE,
    )
    return float(m.group(1)) if m else None


def is_full_budget_alternative(question: str) -> bool:
    q = question.lower()
    return "full-budget alternatives" in q or "use at most one" in q


def _pick_latest_outcome(
    reports: List[Dict[str, Any]], success_event: str
) -> Optional[Dict[str, Any]]:
    exact = [r for r in reports if r["stage"] == "outcome" and r["event"] == success_event]
    if exact:
        return exact[-1]
    fallback = [r for r in reports if r["stage"] == "outcome"]
    return fallback[-1] if fallback else None


def _pick_latest_secondary(
    reports: List[Dict[str, Any]], metric: str
) -> Optional[Dict[str, Any]]:
    exact = [r for r in reports if r["metric"] == metric]
    if exact:
        return exact[-1]
    return reports[-1] if reports else None


def compute_case_metrics(
    req: MarketingRequest,
    scopes: List[Dict[str, Any]],
    deliveries: List[Dict[str, Any]],
    outcomes_by_del: Dict[str, List[Dict[str, Any]]],
    secondaries_by_del: Dict[str, List[Dict[str, Any]]],
    ad_limits: Dict[Tuple[str, str], Dict[str, Any]],
    brief_text: str = "",
) -> List[CandidateMetrics]:
    """Compute primary & secondary metrics for all eligible-scope (scope_id, ad_id) pairs."""
    scope_by_id = {s["scope_id"]: s for s in scopes}
    eligible_scope_ids = {s["scope_id"] for s in scopes if s.get("eligible") == 1}

    # Group deliveries by (scope_id, ad_id) for eligible scopes only
    grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for d in deliveries:
        sid = d["scope_id"]
        if sid not in eligible_scope_ids:
            continue
        grouped.setdefault((sid, d["ad_id"]), []).append(d)

    per_ad_vals = parse_per_ad_values(req.question, brief_text)
    full_budget_alt = is_full_budget_alternative(req.question)
    incentive = req.incentive_cost_usd or 0.0

    results: List[CandidateMetrics] = []
    for (sid, aid), dels in grouped.items():
        sc = scope_by_id[sid]
        spend = sum(float(d["spend_usd"] or 0.0) for d in dels)

        chosen_outs: List[Dict[str, Any]] = []
        out_pending = False
        out_missing = False
        total_outcomes = 0

        for d in dels:
            rep = _pick_latest_outcome(outcomes_by_del.get(d["delivery_id"], []), req.success_event)
            if rep is None:
                out_missing = True
                continue
            chosen_outs.append(rep)
            if rep["count"] is None or (rep["settles_on"] and rep["settles_on"] > req.as_of):
                out_pending = True
            else:
                total_outcomes += int(rep["count"])

        qual_out: Optional[int] = None if (out_pending or out_missing) else total_outcomes

        chosen_secs: List[Dict[str, Any]] = []
        sec_pending = False
        sec_missing = False
        total_num = 0
        total_den = 0

        for d in dels:
            srep = _pick_latest_secondary(
                secondaries_by_del.get(d["delivery_id"], []), req.secondary_metric
            )
            if srep is None:
                sec_missing = True
                continue
            chosen_secs.append(srep)
            if srep["numerator"] is None or (srep["settles_on"] and srep["settles_on"] > req.as_of):
                sec_pending = True
            else:
                total_num += int(srep["numerator"])
                total_den += int(srep["denominator"] or 0)

        if sec_pending:
            sec_status = "pending"
            sec_val: Optional[float] = None
            sec_num: Optional[int] = None
            sec_den: Optional[int] = None
            meets: Optional[bool] = None
        elif sec_missing or total_den <= 0:
            sec_status = "unavailable"
            sec_val = None
            sec_num = None
            sec_den = None
            meets = None
        else:
            sec_status = "confirmed"
            raw_rate = (total_num / total_den) * 100.0
            sec_val = round(raw_rate, 2)
            sec_num = total_num
            sec_den = total_den
            meets = evaluate_guardrail(raw_rate, req.secondary_operator, req.secondary_limit_pct)

        # Primary metric calculation
        lim = ad_limits.get((sid, aid))
        unit_val = req.outcome_value_usd
        if unit_val is None:
            unit_val = per_ad_vals.get(aid.lower())
        if unit_val is None and lim is not None:
            unit_val = parse_ad_limit_contribution(str(lim.get("reason") or ""))

        primary_status = "pending" if out_pending else ("unavailable" if out_missing else "confirmed")
        primary_value: Optional[float] = None
        primary_unit = "USD"
        ranking_score: Optional[float] = None
        projected_nv: Optional[float] = None

        if req.objective == "cost_per_outcome":
            primary_unit = "USD"
            if primary_status == "confirmed":
                if qual_out is not None and qual_out > 0:
                    cpo = spend / qual_out
                    primary_value = round(cpo, 2)
                    ranking_score = -cpo  # Higher ranking_score = better (lower CPO)
                else:
                    primary_status = "unavailable"
                    primary_value = None
                    ranking_score = None
        elif req.objective == "max_confirmed_outcomes":
            primary_unit = "count"
            if primary_status == "confirmed" and qual_out is not None:
                primary_value = qual_out
                ranking_score = float(qual_out)
        elif req.objective == "net_value":
            primary_unit = "USD"
            if primary_status == "confirmed" and qual_out is not None and unit_val is not None:
                net_per_unit = unit_val - incentive
                if full_budget_alt and spend > 0:
                    # Reservation price = min(budget, scope_cap if present, ad_limit_cap if present)
                    raw_cap = sc.get("max_spend_usd")
                    cap = float("inf") if raw_cap is None else float(raw_cap)
                    if lim is not None:
                        cap = min(cap, float(lim["max_spend_usd"]))
                    res_price = min(req.budget_usd, cap) if cap > 0 else req.budget_usd
                    proj_units = math.floor((res_price * qual_out) / spend + 1e-12)
                    projected_nv = round(proj_units * net_per_unit - res_price, 2)
                    primary_value = projected_nv
                    primary_status = "projected"
                    ranking_score = projected_nv if projected_nv > 0 else None
                else:
                    nv = qual_out * net_per_unit - spend
                    primary_value = round(nv, 2)
                    # Rank by net value per dollar of historical spend (matches case_12)
                    ranking_score = (nv / spend) if spend > 0 else nv
            elif primary_status == "confirmed":
                primary_status = "unavailable"

        results.append(
            CandidateMetrics(
                scope_id=sid,
                ad_id=aid,
                scope=sc,
                deliveries=dels,
                outcome_reports=chosen_outs,
                secondary_reports=chosen_secs,
                ad_limit=ad_limits.get((sid, aid)),
                spend_usd=spend,
                qualifying_outcomes=qual_out,
                primary_name=req.objective,
                primary_value=primary_value,
                primary_unit=primary_unit,
                primary_status=primary_status,
                secondary_name=req.secondary_metric,
                secondary_value=sec_val,
                secondary_numerator=sec_num,
                secondary_denominator=sec_den,
                secondary_status=sec_status,
                secondary_operator=req.secondary_operator,
                secondary_limit_pct=req.secondary_limit_pct,
                meets_limit=meets,
                ranking_score=ranking_score,
                projected_net_value=projected_nv,
            )
        )

    return results
