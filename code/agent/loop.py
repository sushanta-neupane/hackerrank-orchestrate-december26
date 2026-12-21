"""Single bounded tool-calling agent loop with gate retry, trace logging, and offline replay."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from code.agent.client import LLMClient, ProviderError, RunGuard, UsageRecord
from code.agent.prompts import SYSTEM_PROMPT, build_user_prompt
from code.agent.tools import TOOL_SCHEMAS, ToolSession
from code.contract import CaseOutput, MarketingRequest
from code.domain.db import DatabaseStore
from code.domain.solver import CaseDossier, build_case_dossier
from code.guards.gate import build_canonical_fallback, verify_submission_against_gate
from code.guards.injection import sanitize_untrusted_text, scan_case_inputs


@dataclass
class AgentRunResult:
    output: CaseOutput
    trace: Dict[str, Any]
    usage: UsageRecord = field(default_factory=UsageRecord)
    fallback_used: bool = False
    gate_passed: bool = False


def case_output_from_dict(d: Dict[str, Any]) -> CaseOutput:
    return CaseOutput(
        case_id=d["case_id"],
        allocations=list(d.get("allocations", [])),
        unallocated_budget_usd=float(d.get("unallocated_budget_usd", 0.0)),
        decision_metrics=list(d.get("decision_metrics", [])),
        creative_recommendations=list(d.get("creative_recommendations", [])),
        comparisons=list(d.get("comparisons", [])),
        evidence_refs=list(d.get("evidence_refs", [])),
        rationale=str(d.get("rationale", "")),
    )


def case_output_to_dict(out: CaseOutput) -> Dict[str, Any]:
    return {
        "case_id": out.case_id,
        "allocations": out.allocations,
        "unallocated_budget_usd": out.unallocated_budget_usd,
        "decision_metrics": out.decision_metrics,
        "creative_recommendations": out.creative_recommendations,
        "comparisons": out.comparisons,
        "evidence_refs": out.evidence_refs,
        "rationale": out.rationale,
    }


def save_trace(trace: Dict[str, Any], traces_dir: Path) -> Path:
    traces_dir.mkdir(parents=True, exist_ok=True)
    path = traces_dir / f"{trace['case_id']}.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(trace, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def load_trace(case_id: str, traces_dir: Path) -> Optional[Dict[str, Any]]:
    path = traces_dir / f"{case_id}.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("case_id") == case_id and isinstance(data.get("final_output"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        return None
    return None


def run_agent_for_case(
    req: MarketingRequest,
    db: DatabaseStore,
    client: LLMClient,
    dataset_dir: Path,
    max_iterations: int = 6,
    max_tool_calls: int = 12,
    max_gate_retries: int = 2,
    run_guard: Optional[RunGuard] = None,
) -> AgentRunResult:
    """Execute one bounded tool-calling loop for req, gated by the deterministic oracle."""
    t0 = time.monotonic()
    dossier: CaseDossier = build_case_dossier(req, db)
    session = ToolSession(dossier=dossier, dataset_dir=dataset_dir)
    injection_flags = scan_case_inputs(req, dossier)
    sanitized_user_prompt, _ = sanitize_untrusted_text(build_user_prompt(req), field_name="user_prompt")

    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": sanitized_user_prompt},
    ]

    total_usage = UsageRecord()
    tool_log: List[Dict[str, Any]] = []
    gate_attempts: List[Dict[str, Any]] = []
    total_tool_calls = 0
    gate_failures = 0
    final_output: Optional[CaseOutput] = None
    fallback_reason: Optional[str] = None

    try:
        for iteration in range(1, max_iterations + 1):
            if run_guard is not None:
                guard_trip = run_guard.check_allowed()
                if guard_trip is not None:
                    fallback_reason = guard_trip
                    break
            # Force submit_plan on the final iteration or after tool budget is nearly spent
            tool_choice = "submit_plan" if iteration == max_iterations else "auto"
            resp = client.chat(messages=messages, tools=TOOL_SCHEMAS, tool_choice=tool_choice)
            total_usage.add(resp.usage)
            if run_guard is not None:
                run_guard.record_success(resp.usage.estimated_cost_usd)

            if not resp.tool_calls:
                messages.append({"role": "assistant", "content": resp.content})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "You did not call a tool. Call `get_case_dossier` if needed, "
                            "then finish by calling `submit_plan`."
                        ),
                    }
                )
                continue

            # Append assistant message with tool_calls (preserving Gemini thought_signature if present)
            wire_tcs = []
            for tc in resp.tool_calls:
                item: Dict[str, Any] = {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                    },
                }
                if tc.thought_signature:
                    item["thought_signature"] = tc.thought_signature
                wire_tcs.append(item)
            messages.append(
                {
                    "role": "assistant",
                    "content": resp.content or None,
                    "tool_calls": wire_tcs,
                }
            )

            for tc in resp.tool_calls:
                total_tool_calls += 1
                if total_tool_calls > max_tool_calls and tc.name != "submit_plan":
                    tool_result: Dict[str, Any] = {
                        "error": f"Tool call limit ({max_tool_calls}) reached; call submit_plan now."
                    }
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": tc.name,
                            "content": json.dumps(tool_result),
                        }
                    )
                    continue

                if tc.name == "submit_plan":
                    gate_res = verify_submission_against_gate(
                        payload=tc.arguments,
                        dossier=dossier,
                        opened_source_ids=session.opened_source_ids,
                    )
                    gate_attempts.append(
                        {
                            "iteration": iteration,
                            "passed": gate_res.passed,
                            "diffs": gate_res.diffs,
                        }
                    )
                    if gate_res.passed and gate_res.output is not None:
                        final_output = gate_res.output
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": tc.name,
                                "content": json.dumps({"status": "accepted"}),
                            }
                        )
                        break

                    gate_failures += 1
                    feedback = {
                        "status": "rejected_by_gate",
                        "diffs": gate_res.diffs,
                        "instruction": "Fix every listed diff and call submit_plan again.",
                    }
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": tc.name,
                            "content": json.dumps(feedback, ensure_ascii=False),
                        }
                    )
                    if gate_failures > max_gate_retries:
                        fallback_reason = f"Gate rejected after {gate_failures} attempts: {gate_res.diffs[:3]}"
                        break
                else:
                    call_t0 = time.monotonic()
                    tool_result = session.execute(tc.name, tc.arguments)
                    tool_log.append(
                        {
                            "iteration": iteration,
                            "tool": tc.name,
                            "arguments": tc.arguments,
                            "latency_ms": round((time.monotonic() - call_t0) * 1000.0, 2),
                        }
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": tc.name,
                            "content": json.dumps(tool_result, ensure_ascii=False),
                        }
                    )

            if final_output is not None or fallback_reason is not None:
                break

        if final_output is None and fallback_reason is None:
            fallback_reason = f"Max iterations ({max_iterations}) exhausted without accepted submit_plan"
    except ProviderError as exc:
        if run_guard is not None:
            run_guard.record_failure()
        fallback_reason = f"ProviderError: {exc}"
    except Exception as exc:  # pragma: no cover - defensive production guard
        fallback_reason = f"Unexpected error: {exc}"

    fallback_used = final_output is None
    if fallback_used:
        final_output = build_canonical_fallback(dossier)

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    trace: Dict[str, Any] = {
        "case_id": req.case_id,
        "campaign_id": req.campaign_id,
        "as_of": req.as_of,
        "provider": client.provider_name,
        "model": client.model_name,
        "elapsed_ms": elapsed_ms,
        "injection_flags": injection_flags,
        "opened_source_ids": sorted(session.opened_source_ids),
        "tool_calls": tool_log,
        "gate_attempts": gate_attempts,
        "gate_passed": not fallback_used,
        "fallback_used": fallback_used,
        "fallback_reason": fallback_reason,
        "usage": total_usage.to_dict(),
        "final_output": case_output_to_dict(final_output),
    }

    return AgentRunResult(
        output=final_output,
        trace=trace,
        usage=total_usage,
        fallback_used=fallback_used,
        gate_passed=not fallback_used,
    )
