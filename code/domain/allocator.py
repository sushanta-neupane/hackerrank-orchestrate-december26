"""Pure greedy cap-respecting budget allocator (zero LLM calls)."""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from code.contract import MarketingRequest
from code.domain.metrics import CandidateMetrics, is_full_budget_alternative


def _clean_amount(val: float) -> Any:
    if abs(val - round(val)) < 1e-6:
        return int(round(val))
    return round(val, 2)


def allocate_budget(
    req: MarketingRequest,
    candidates: List[CandidateMetrics],
    scopes: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], float]:
    """Allocate req.budget_usd greedily across qualifying candidates respecting all caps.

    Rules enforced:
    1. Only candidates with meets_limit is True and valid primary ranking_score qualify.
    2. Only scopes with eligible == 1 and max_spend_usd > 0 can receive spend.
    3. Stacked caps: each (scope_id, ad_id) is bounded by min(remaining_budget,
       remaining_scope_cap, ad_limit.max_spend_usd if present).
    4. Full-budget alternative mode ("use at most one") picks at most the single best
       candidate with positive projected_net_value.
    5. Leftover budget that no qualifying candidate can absorb stays in unallocated_budget_usd.
    """
    remaining_budget = float(req.budget_usd)
    if remaining_budget <= 1e-9:
        return [], 0.0

    scope_remaining: Dict[str, float] = {}
    for s in scopes:
        if s.get("eligible") != 1:
            continue
        raw_cap = s.get("max_spend_usd")
        if raw_cap is None:
            scope_remaining[s["scope_id"]] = float("inf")
        elif float(raw_cap) > 0.0:
            scope_remaining[s["scope_id"]] = float(raw_cap)

    qualifying: List[CandidateMetrics] = []
    for c in candidates:
        if c.meets_limit is not True:
            continue
        if c.ranking_score is None:
            continue
        if c.scope_id not in scope_remaining:
            continue
        if c.ad_limit is not None and float(c.ad_limit["max_spend_usd"]) <= 0.0:
            continue
        if req.objective == "net_value" and c.primary_value is not None and c.primary_value <= 0:
            continue
        qualifying.append(c)

    # Sort descending by ranking_score (higher = better), tie-break deterministically
    qualifying.sort(
        key=lambda c: (
            -(c.ranking_score if c.ranking_score is not None else -1e18),
            c.scope_id,
            c.ad_id,
        )
    )

    allocations: List[Dict[str, Any]] = []
    full_budget_alt = is_full_budget_alternative(req.question)

    for c in qualifying:
        if remaining_budget <= 1e-9:
            break
        s_rem = scope_remaining.get(c.scope_id, 0.0)
        if s_rem <= 1e-9:
            continue
        ad_cap = (
            float(c.ad_limit["max_spend_usd"])
            if c.ad_limit is not None
            else s_rem
        )
        amt = min(remaining_budget, s_rem, ad_cap)
        if amt <= 1e-9:
            continue

        allocations.append(
            {
                "ad_variant_id": c.ad_id,
                "scope": {"scope_id": c.scope_id},
                "allocation_usd": _clean_amount(amt),
            }
        )
        remaining_budget = round(remaining_budget - amt, 6)
        if s_rem != float("inf"):
            scope_remaining[c.scope_id] = round(s_rem - amt, 6)

        if full_budget_alt:
            break

    unallocated = max(0.0, round(remaining_budget, 2))
    return allocations, unallocated
