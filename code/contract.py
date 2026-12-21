"""Frozen output contract, schemas, and cross-field invariant checks."""

from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

CSV_COLUMNS: Tuple[str, ...] = (
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
)

VALID_OBJECTIVES = frozenset({"cost_per_outcome", "max_confirmed_outcomes", "net_value"})
VALID_OPERATORS = frozenset({"<=", ">="})
VALID_METRIC_STATUSES = frozenset(
    {"confirmed", "pending", "unavailable", "partial_window", "projected"}
)


@dataclass(frozen=True)
class MarketingRequest:
    case_id: str
    campaign_id: str
    question: str
    as_of: str
    decision_deadline: str
    budget_usd: float
    objective: str
    success_event: str
    outcome_value_usd: Optional[float]
    incentive_cost_usd: Optional[float]
    secondary_metric: str
    secondary_operator: str
    secondary_limit_pct: float

    @classmethod
    def from_csv_row(cls, row: Dict[str, str]) -> "MarketingRequest":
        def _opt_float(val: str) -> Optional[float]:
            s = (val or "").strip()
            return float(s) if s else None

        return cls(
            case_id=row["case_id"].strip(),
            campaign_id=row["campaign_id"].strip(),
            question=row["question"].strip(),
            as_of=row["as_of"].strip(),
            decision_deadline=row["decision_deadline"].strip(),
            budget_usd=float(row["budget_usd"]),
            objective=row["objective"].strip(),
            success_event=row["success_event"].strip(),
            outcome_value_usd=_opt_float(row.get("outcome_value_usd", "")),
            incentive_cost_usd=_opt_float(row.get("incentive_cost_usd", "")),
            secondary_metric=row["secondary_metric"].strip(),
            secondary_operator=row["secondary_operator"].strip(),
            secondary_limit_pct=float(row["secondary_limit_pct"]),
        )


@dataclass
class CaseOutput:
    case_id: str
    allocations: List[Dict[str, Any]] = field(default_factory=list)
    unallocated_budget_usd: float = 0.0
    decision_metrics: List[Dict[str, Any]] = field(default_factory=list)
    creative_recommendations: List[Dict[str, Any]] = field(default_factory=list)
    comparisons: List[Dict[str, Any]] = field(default_factory=list)
    evidence_refs: List[Dict[str, Any]] = field(default_factory=list)
    rationale: str = ""

    def to_csv_row(self) -> Dict[str, str]:
        unalloc = _format_number(self.unallocated_budget_usd)
        return {
            "case_id": self.case_id,
            "allocations_json": _compact_json(self.allocations),
            "unallocated_budget_usd": unalloc,
            "decision_metrics_json": _compact_json(self.decision_metrics),
            "creative_recommendations_json": _compact_json(self.creative_recommendations),
            "comparisons_json": _compact_json(self.comparisons),
            "evidence_refs_json": _compact_json(self.evidence_refs),
            "rationale": " ".join(self.rationale.split()),
        }


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _format_number(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{round(val, 2):.2f}".rstrip("0").rstrip(".")


def load_requests(csv_path: Path) -> List[MarketingRequest]:
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        return [MarketingRequest.from_csv_row(r) for r in csv.DictReader(f)]


def validate_case_output(
    out: CaseOutput,
    req: MarketingRequest,
    eligible_scope_caps: Optional[Dict[str, float]] = None,
    ad_limit_caps: Optional[Dict[Tuple[str, str], float]] = None,
) -> List[str]:
    errors: List[str] = []
    if out.case_id != req.case_id:
        errors.append(f"case_id mismatch: {out.case_id} != {req.case_id}")

    if not isinstance(out.allocations, list):
        errors.append("allocations must be a list")
    if out.unallocated_budget_usd < -1e-6:
        errors.append(f"negative unallocated_budget_usd: {out.unallocated_budget_usd}")

    total_alloc = 0.0
    scope_used: Dict[str, float] = {}
    for idx, a in enumerate(out.allocations):
        if not isinstance(a, dict):
            errors.append(f"allocation[{idx}] is not an object")
            continue
        aid = a.get("ad_variant_id")
        scope_obj = a.get("scope")
        amt = a.get("allocation_usd")
        if not aid or not isinstance(scope_obj, dict) or not scope_obj.get("scope_id"):
            errors.append(f"allocation[{idx}] missing ad_variant_id or scope.scope_id")
            continue
        if amt is None or not isinstance(amt, (int, float)) or math.isnan(amt) or amt < 0:
            errors.append(f"allocation[{idx}] invalid allocation_usd: {amt}")
            continue
        sid = scope_obj["scope_id"]
        total_alloc += float(amt)
        scope_used[sid] = scope_used.get(sid, 0.0) + float(amt)

        if eligible_scope_caps is not None:
            if sid not in eligible_scope_caps:
                errors.append(f"allocation[{idx}] targets ineligible/unknown scope {sid}")
            elif scope_used[sid] > eligible_scope_caps[sid] + 1e-6:
                errors.append(
                    f"scope {sid} over cap: {scope_used[sid]} > {eligible_scope_caps[sid]}"
                )
        if ad_limit_caps is not None and (sid, aid) in ad_limit_caps:
            if float(amt) > ad_limit_caps[(sid, aid)] + 1e-6:
                errors.append(
                    f"ad_limit ({sid}, {aid}) over cap: {amt} > {ad_limit_caps[(sid, aid)]}"
                )

    if abs((total_alloc + out.unallocated_budget_usd) - req.budget_usd) > 1e-2:
        errors.append(
            f"budget mismatch: alloc({total_alloc}) + unalloc({out.unallocated_budget_usd}) != budget({req.budget_usd})"
        )

    for idx, dm in enumerate(out.decision_metrics):
        sec = dm.get("secondary", {})
        st = sec.get("status")
        if st not in VALID_METRIC_STATUSES:
            errors.append(f"decision_metrics[{idx}] invalid secondary status: {st}")
        if st == "pending" and sec.get("meets_limit") is not None:
            errors.append(f"decision_metrics[{idx}] pending metric must have meets_limit=null")

    if not out.evidence_refs:
        errors.append("evidence_refs is empty")
    if not out.rationale.strip():
        errors.append("rationale is empty")

    return errors


def validate_csv_file(csv_path: Path, expected_case_ids: Sequence[str]) -> List[str]:
    errors: List[str] = []
    if not csv_path.exists():
        return [f"Missing output file: {csv_path}"]

    raw = csv_path.read_bytes()
    if b"\r\n" in raw:
        errors.append("CSV contains CRLF line endings; LF required")

    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        if tuple(reader.fieldnames or ()) != CSV_COLUMNS:
            errors.append(f"Header mismatch: {reader.fieldnames} != {list(CSV_COLUMNS)}")
            return errors
        rows = list(reader)

    if len(rows) != len(expected_case_ids):
        errors.append(f"Row count mismatch: {len(rows)} != {len(expected_case_ids)}")

    seen_ids = [r["case_id"] for r in rows]
    if seen_ids != list(expected_case_ids):
        missing = set(expected_case_ids) - set(seen_ids)
        extra = set(seen_ids) - set(expected_case_ids)
        errors.append(f"case_id order/set mismatch (missing={len(missing)}, extra={len(extra)})")

    json_cols = [c for c in CSV_COLUMNS if c.endswith("_json")]
    for i, r in enumerate(rows):
        for col in json_cols:
            cell = r[col]
            if "\n" in cell or "\r" in cell:
                errors.append(f"Row {i} ({r['case_id']}) {col} contains newline")
            try:
                parsed = json.loads(cell)
                if not isinstance(parsed, list):
                    errors.append(f"Row {i} ({r['case_id']}) {col} is not a JSON array")
            except json.JSONDecodeError as exc:
                errors.append(f"Row {i} ({r['case_id']}) {col} invalid JSON: {exc}")
    return errors
