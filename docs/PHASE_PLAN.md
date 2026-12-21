# Execution Plan — HackerRank Orchestrate December 2026

Following the top-ranked Orchestrate architecture ("the model describes; deterministic code decides" inside a single bounded tool-calling loop with a post-model deterministic gate) and all December submission rules (`SUBMISSION.md`, `AGENTS.md`, `agent_trace_instructions.md`).

## Target Repository Layout (`code/`)

```text
code/
├── main.py                    # Single reproducible entry point -> ../output.csv
├── contract.py                # 8 CSV columns, JSON schemas, cross-field invariants
├── domain/                    # Pure Python, ZERO LLM calls, 100% unit-tested
│   ├── db.py                  # Read-only SQLite loaders + strict as_of cutoff
│   ├── briefs.py              # Campaign brief parser (incl. net_value/incentive terms)
│   ├── metrics.py             # Primary & secondary metrics (0 vs NULL, inclusive ops)
│   ├── allocator.py           # Greedy cap-respecting allocator (scope + ad_limits)
│   └── solver.py              # Private canonical decision engine (banked fallback)
├── agent/                     # Single bounded tool-calling agent
│   ├── client.py              # Provider interface, error classification, retries, token/cost log
│   ├── tools.py               # Narrow read-only tools + forced submit_plan tool
│   ├── prompts.py             # Role, constraints, gate awareness, refusal/grounding rules
│   └── loop.py                # Bounded loop (iter/tool/media caps), checkpoint/resume, replay
├── guards/
│   ├── gate.py                # Post-model deterministic gate (asserted per row, diff retry)
│   └── validate.py            # Output CSV & citation guard (only opened IDs count)
├── output/
│   └── writer.py              # Atomic, order-preserving CSV writer + trace writer
├── evaluation/
│   ├── sample_eval.py         # Per-field & exact-match benchmark on 37 sample cases
│   ├── main.py                # Full-agent evaluator -> evaluation.md + usage_report.md
│   ├── evaluation.md          # Generated: 1 verdict per scored case_id (500 rows)
│   └── usage_report.md        # Generated: full-run token & cost report
├── README.md                  # Setup, 1-command reproduction, comparisons, evaluator, limits
└── requirements.txt           # Minimal pinned dependencies
tests/                         # Unit tests: cutoff, 0 vs NULL, caps, gate, blank-drop, swap
docs/                          # CONTRACT.md, DATA_NOTES.md, PHASE_PLAN.md, DECISIONS.md, EXPERIMENTS.md, CLAIMS.md
```

## Six Phases & Binary Review Gates

- **Phase 1 — Contract, Forensics & Hygiene (CURRENT)**
  - Deliverables: `.gitignore`, `log.txt` (Session Start + Turn 1), `docs/CONTRACT.md`, `docs/DATA_NOTES.md`, `docs/PHASE_PLAN.md`.
  - **Gate**: All 6 data traps quantified; contract invariants agreed; user approves before code begins.
- **Phase 2 — Deterministic Core (`code/contract.py`, `code/domain/`) & 37-Sample Benchmark**
  - Deliverables: Read-only SQLite loaders with `reported_on <= as_of`, multi-row resolution, `metrics.py`, `allocator.py`, `code/evaluation/sample_eval.py`, unit tests in `tests/`.
  - **Gate**: `python3 code/main.py --dry-run` produces a valid CSV with **37/37 exact allocations, `unallocated_budget_usd`, and `decision_metrics_json`** on `sample_output.csv`, and all unit tests pass.
- **Phase 3 — Bounded Tool-Calling Agent (`code/agent/`) & Deterministic Gate (`code/guards/`)**
  - Deliverables: Read-only tool suite, forced `submit_plan`, post-model gate with diff-feedback retry, citation guard, checkpoint/resume, offline replay, stub-provider end-to-end test.
  - **Gate**: Stub provider passes end-to-end; live LLM run on 37 samples achieves high rubric quality on `creative_recommendations_json`, `comparisons_json`, and `rationale` with **0 allocation regressions**.
- **Phase 4 — Full-Agent Evaluator & Telemetry (`code/evaluation/`)**
  - Deliverables: `code/evaluation/main.py` checking Evidence, Reasoning, and Decision per trace → `evaluation.md` + `usage_report.md`; adversarial/blank-drop/swap tests.
  - **Gate**: Evaluator runs cleanly on sample traces and catches planted errors.
- **Phase 5 — Full 500-Case Run, Consistency Audit & Narrative Docs**
  - Deliverables: `output.csv` (500 rows), `code/evaluation/evaluation.md` (500 verdicts), `code/evaluation/usage_report.md`, `code/README.md`, `docs/DECISIONS.md`, `docs/EXPERIMENTS.md`, `docs/CLAIMS.md`.
  - **Gate**: 500/500 valid rows, 0 contract violations, offline replay byte-identical.
- **Phase 6 — Packaging & Submission Prep**
  - Deliverables: Clean `code.zip` (excluding `dataset/`), verified `output.csv`, `chat_transcript.zip` (`log.txt` + `agent-trace.zip` scrubbed of secrets), and 1-page AI interview prep sheet.
  - **Gate**: All 3 archives pass `zipfile -t` and clean-directory unzip reproduction test.
