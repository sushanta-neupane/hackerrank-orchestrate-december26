"""Entry point for the December 2026 Campaign Budget Agent.

Supports 4 reproducible execution modes:
1. --dry-run                : Pure deterministic domain core (zero LLM calls).
2. --provider stub          : Full bounded tool-calling loop + gate + traces offline.
3. --provider openai|gemini : Live LLM tool-calling loop + deterministic gate + traces.
4. --replay <traces_dir>    : Reconstruct output.csv byte-identically from saved traces.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import sys
import threading
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def load_dotenv(env_path: Path) -> None:
    """Load KEY=VALUE pairs from a local .env file without external dependencies."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if not key or not val or (val.startswith("your_") and val.endswith("_here")):
            continue
        os.environ.setdefault(key, val)


from code.agent.client import RunGuard, UsageRecord, build_client, set_global_rpm
from code.agent.loop import (
    case_output_from_dict,
    load_trace,
    run_agent_for_case,
    save_trace,
)
from code.contract import (
    CaseOutput,
    MarketingRequest,
    load_requests,
    validate_case_output,
    validate_csv_file,
)
from code.domain.db import DatabaseStore
from code.domain.solver import solve_case_deterministic
from code.output.writer import write_output_csv


def _fallback_on_error(req: MarketingRequest, exc: Exception) -> CaseOutput:
    return CaseOutput(
        case_id=req.case_id,
        allocations=[],
        unallocated_budget_usd=req.budget_usd,
        decision_metrics=[],
        creative_recommendations=[],
        comparisons=[],
        evidence_refs=[{"source_id": req.case_id, "detail": "Fallback on error."}],
        rationale=f"Fallback: held ${req.budget_usd:g} unallocated due to runtime error: {exc}",
    )


def _process_live_case(
    req: MarketingRequest,
    dataset_dir: Path,
    provider: str,
    model: Optional[str],
    base_url: Optional[str],
    traces_dir: Optional[Path],
    resume: bool,
    retry_fallbacks: bool,
    run_guard: Optional[RunGuard] = None,
) -> Tuple[CaseOutput, UsageRecord, bool, bool, bool, int]:
    """Thread-safe per-case runner (each thread uses its own read-only SQLite connection)."""
    if resume and traces_dir is not None:
        existing = load_trace(req.case_id, traces_dir)
        if existing is not None:
            if not (retry_fallbacks and existing.get("fallback_used")):
                return (
                    case_output_from_dict(existing["final_output"]),
                    UsageRecord(),
                    bool(existing.get("gate_passed")),
                    bool(existing.get("fallback_used")),
                    True,
                    0,
                )

    client = build_client(provider=provider, model=model, base_url=base_url)
    try:
        with DatabaseStore(dataset_dir) as db:
            res = run_agent_for_case(
                req=req,
                db=db,
                client=client,
                dataset_dir=dataset_dir,
                run_guard=run_guard,
            )
        if traces_dir is not None:
            save_trace(res.trace, traces_dir)
        return (
            res.output,
            res.usage,
            res.gate_passed,
            res.fallback_used,
            False,
            0,
        )
    except Exception as exc:
        print(f"[ERROR] {req.case_id}: {exc}", file=sys.stderr)
        return (_fallback_on_error(req, exc), UsageRecord(), False, True, False, 1)


def run_pipeline(
    dataset_dir: Path,
    requests_csv: Path,
    out_csv: Path,
    dry_run: bool = False,
    provider: str = "auto",
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    traces_dir: Optional[Path] = None,
    resume: bool = False,
    retry_fallbacks: bool = False,
    replay_dir: Optional[Path] = None,
    workers: int = 1,
    rpm: float = 0.0,
    max_spend_usd: float = 0.0,
    circuit_breaker_threshold: int = 5,
    limit: int = 0,
) -> List[CaseOutput]:
    set_global_rpm(rpm)
    run_guard = RunGuard(
        max_spend_usd=max_spend_usd,
        circuit_breaker_threshold=circuit_breaker_threshold,
    )
    requests = load_requests(requests_csv)
    if limit > 0:
        requests = requests[:limit]

    outputs: List[CaseOutput] = []
    validation_errors = 0
    gate_passed_count = 0
    fallback_count = 0
    resumed_count = 0
    total_usage = UsageRecord()

    # Mode 4: Offline replay directly from saved traces (zero DB/LLM calls)
    if replay_dir is not None:
        for req in requests:
            tr = load_trace(req.case_id, replay_dir)
            if tr is None:
                raise FileNotFoundError(f"Missing trace for {req.case_id} in {replay_dir}")
            out = case_output_from_dict(tr["final_output"])
            errs = validate_case_output(out, req)
            if errs:
                validation_errors += len(errs)
                print(f"[REPLAY WARN] {req.case_id}: {errs}", file=sys.stderr)
            outputs.append(out)
        write_output_csv(outputs, out_csv)
        csv_errs = validate_csv_file(out_csv, [r.case_id for r in requests])
        if csv_errs:
            print(f"[CSV VALIDATION ERRORS] {csv_errs}", file=sys.stderr)
        else:
            print(
                f"Replayed {len(outputs)} rows to {out_csv} from {replay_dir} "
                f"(contract_errors={validation_errors})"
            )
        return outputs

    # Mode 1: Deterministic dry-run (zero LLM calls)
    if dry_run:
        with DatabaseStore(dataset_dir) as db:
            for req in requests:
                try:
                    out, dossier = solve_case_deterministic(req, db)
                    elig_caps = {
                        s["scope_id"]: (
                            float("inf")
                            if s.get("max_spend_usd") is None
                            else float(s["max_spend_usd"])
                        )
                        for s in dossier.scopes
                        if s.get("eligible") == 1
                    }
                    lim_caps = {
                        k: float(v["max_spend_usd"]) for k, v in dossier.ad_limits.items()
                    }
                    errs = validate_case_output(out, req, elig_caps, lim_caps)
                    if errs:
                        validation_errors += len(errs)
                        print(f"[WARN] {req.case_id}: {errs}", file=sys.stderr)
                    outputs.append(out)
                except Exception as exc:
                    validation_errors += 1
                    print(f"[ERROR] {req.case_id}: {exc}", file=sys.stderr)
                    outputs.append(_fallback_on_error(req, exc))

        write_output_csv(outputs, out_csv)
        csv_errs = validate_csv_file(out_csv, [r.case_id for r in requests])
        if csv_errs:
            print(f"[CSV VALIDATION ERRORS] {csv_errs}", file=sys.stderr)
        else:
            print(
                f"Wrote {len(outputs)} rows to {out_csv} "
                f"(dry_run=True, contract_errors={validation_errors})"
            )
        return outputs

    # Mode 2 & 3: Bounded tool-calling agent (sequential or concurrent)
    probe_client = build_client(provider=provider, model=model, base_url=base_url)
    results_by_id: Dict[str, CaseOutput] = {}
    lock = threading.Lock()
    completed = 0
    live_done = 0
    total = len(requests)
    n_workers = max(1, int(workers))

    def _maybe_log_progress(was_resumed: bool) -> None:
        nonlocal live_done
        if not was_resumed:
            live_done += 1
        should_print = (
            completed == total
            or (not was_resumed and (live_done == 1 or live_done % 5 == 0))
            or (was_resumed and total >= 25 and completed % 100 == 0)
        )
        if should_print:
            print(
                f"[PROGRESS] {completed}/{total} "
                f"(gate_passed={gate_passed_count}, fallbacks={fallback_count}, "
                f"resumed={resumed_count}, live={live_done}, tokens={total_usage.total_tokens}, "
                f"est_cost=${total_usage.estimated_cost_usd:.4f})",
                flush=True,
            )

    if n_workers == 1:
        for req in requests:
            out, usage, gp, fb, res_flag, errs = _process_live_case(
                req=req,
                dataset_dir=dataset_dir,
                provider=provider,
                model=model,
                base_url=base_url,
                traces_dir=traces_dir,
                resume=resume,
                retry_fallbacks=retry_fallbacks,
                run_guard=run_guard,
            )
            results_by_id[req.case_id] = out
            total_usage.add(usage)
            gate_passed_count += int(gp)
            fallback_count += int(fb)
            resumed_count += int(res_flag)
            validation_errors += errs
            completed += 1
            _maybe_log_progress(res_flag)
    else:
        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            futs = {
                pool.submit(
                    _process_live_case,
                    req,
                    dataset_dir,
                    provider,
                    model,
                    base_url,
                    traces_dir,
                    resume,
                    retry_fallbacks,
                    run_guard,
                ): req.case_id
                for req in requests
            }
            for fut in as_completed(futs):
                cid = futs[fut]
                out, usage, gp, fb, res_flag, errs = fut.result()
                with lock:
                    results_by_id[cid] = out
                    total_usage.add(usage)
                    gate_passed_count += int(gp)
                    fallback_count += int(fb)
                    resumed_count += int(res_flag)
                    validation_errors += errs
                    completed += 1
                    _maybe_log_progress(res_flag)

    # Preserve exact input request ordering
    outputs = [results_by_id[r.case_id] for r in requests]
    write_output_csv(outputs, out_csv)
    csv_errs = validate_csv_file(out_csv, [r.case_id for r in requests])
    if csv_errs:
        print(f"[CSV VALIDATION ERRORS] {csv_errs}", file=sys.stderr)
    else:
        print(
            f"Wrote {len(outputs)} rows to {out_csv} "
            f"(provider={probe_client.provider_name}, model={probe_client.model_name}, "
            f"gate_passed={gate_passed_count}/{len(outputs)}, fallbacks={fallback_count}, "
            f"resumed={resumed_count}, tokens={total_usage.total_tokens}, "
            f"est_cost=${total_usage.estimated_cost_usd:.4f}, contract_errors={validation_errors})"
        )
    return outputs


def main() -> int:
    load_dotenv(REPO_ROOT / ".env")
    parser = argparse.ArgumentParser(description="Run December 2026 Campaign Budget Agent")
    parser.add_argument(
        "--dataset",
        type=Path,
        default=REPO_ROOT / "dataset",
        help="Path to dataset directory",
    )
    parser.add_argument(
        "--requests",
        type=Path,
        default=REPO_ROOT / "dataset" / "marketing_requests.csv",
        help="Path to marketing requests CSV",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=REPO_ROOT / "output.csv",
        help="Path to output CSV",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run deterministic domain engine only (zero LLM calls)",
    )
    parser.add_argument(
        "--provider",
        type=str,
        default=os.environ.get("LLM_PROVIDER", "auto"),
        help="LLM provider: auto, stub, openai, openrouter, cerebras, gemini",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=os.environ.get("LLM_MODEL"),
        help="Override model name",
    )
    parser.add_argument(
        "--base-url",
        type=str,
        default=os.environ.get("LLM_BASE_URL"),
        help="Override OpenAI-compatible base URL",
    )
    parser.add_argument(
        "--traces-dir",
        type=Path,
        default=REPO_ROOT / "code" / "traces",
        help="Directory to write per-case JSON execution traces",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Skip cases that already have a valid saved trace in --traces-dir",
    )
    parser.add_argument(
        "--retry-fallbacks",
        action="store_true",
        help="When used with --resume, re-run any cached trace where fallback_used=true",
    )
    parser.add_argument(
        "--replay",
        type=Path,
        default=None,
        help="Offline replay: reconstruct --out directly from saved traces in this directory",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Number of concurrent worker threads for live agent runs",
    )
    parser.add_argument(
        "--rpm",
        type=float,
        default=float(os.environ.get("LLM_RPM", "0") or 0),
        help="Optional global requests-per-minute cap (e.g. --rpm 12 for 15-RPM free tier)",
    )
    parser.add_argument(
        "--max-spend-usd",
        type=float,
        default=float(os.environ.get("LLM_MAX_SPEND_USD", "0") or 0),
        help="Optional global USD spend cap before degrading cleanly to canonical fallback (0 = unlimited)",
    )
    parser.add_argument(
        "--circuit-breaker",
        type=int,
        default=int(os.environ.get("LLM_CIRCUIT_BREAKER", "5") or 5),
        help="Consecutive provider failures before opening circuit breaker (0 = disabled)",
    )
    parser.add_argument("--limit", type=int, default=0, help="Optional max cases to run")
    args = parser.parse_args()

    run_pipeline(
        dataset_dir=args.dataset,
        requests_csv=args.requests,
        out_csv=args.out,
        dry_run=args.dry_run,
        provider=args.provider,
        model=args.model,
        base_url=args.base_url,
        traces_dir=args.traces_dir,
        resume=args.resume,
        retry_fallbacks=args.retry_fallbacks,
        replay_dir=args.replay,
        workers=args.workers,
        rpm=args.rpm,
        max_spend_usd=args.max_spend_usd,
        circuit_breaker_threshold=args.circuit_breaker,
        limit=args.limit,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
