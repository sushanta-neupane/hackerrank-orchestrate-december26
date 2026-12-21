# December 2026 Campaign Budget Agent (`code/`)

A bounded tool-calling marketing decision agent paired with a pure-Python deterministic domain core and post-model verification gate for **HackerRank Orchestrate December 2026 ("Are the Campaigns Working?")**.

## Architecture

**Core principle:** *deterministic code computes and enforces every numeric, cutoff, guardrail, and cap invariant; a single bounded tool-calling LLM agent investigates creative/A/B context, assembles the structured plan, and submits it through a deterministic post-model gate.*

```text
marketing_requests.csv + 8 SQLite DBs + campaign_briefs/ + media/
       │
       ▼
code/domain/  (pure stdlib Python, zero LLM calls)
  ├── db.py         Read-only SQLite loaders + strict reported_on <= as_of cutoff
  ├── metrics.py    Primary & secondary metrics (confirmed 0 vs pending null, inclusive ops)
  ├── allocator.py  Greedy cap-respecting allocator (eligible scopes + stacked ad_limits)
  └── solver.py     Canonical CaseDossier oracle + deterministic fallback builder
       │
       ▼
code/agent/   (single bounded tool-calling loop)
  ├── tools.py      Read-only tools (get_case_dossier, get_creative_context, inspect_ad_media)
  │                 + forced terminal submit_plan tool; tracks opened_source_ids
  ├── prompts.py    Role, cutoff/guardrail rules, citation rules, gate awareness
  ├── client.py     Zero-dependency HTTP clients (Gemini, Cerebras, OpenAI/OpenRouter, Stub),
  │                 retryable vs fatal error classification, backoff, RPM pacing, RunGuard
  │                 (global spend cap + consecutive-failure circuit breaker), token/cost log
  └── loop.py       Bounded loop (max_iterations=6, max_tool_calls=12, max_gate_retries=2),
                    pre-model injection scan, atomic per-case JSON traces, checkpoint/resume, replay
       │
       ▼
code/guards/        (zero LLM calls, asserted per case)
  ├── injection.py  Pre-model English/multilingual prompt-injection & hidden-char sanitizer
  └── gate.py       Schema & contract checks, exact allocation oracle check, opened-ID
                    citation guard, diff feedback retry (up to 2x) -> canonical fallback
       │
       ▼
code/output/writer.py  (atomic UTF-8, LF-only, input-order-preserving CSV writer)
       │
       ▼
code/evaluation/main.py (independent full-agent evaluator -> evaluation.md + usage_report.md)
```

## Setup

- **Runtime:** Python 3.9+ (uses Python standard library only; zero third-party packages required — see `code/requirements.txt`).
- **Environment variables:** Copy `.env.example` to `.env` at the repository root and set an API key for your chosen provider (`GEMINI_API_KEY`, `CEREBRAS_API_KEY`, `OPENAI_API_KEY`, or `OPENROUTER_API_KEY`).

```bash
cp .env.example .env
# Edit .env with your API key (never commit .env)
```

## One-Command Reproduction

Run from the repository root (where `dataset/` sits alongside `code/`):

```bash
# 1. Live end-to-end run -> output.csv + code/traces/
python3 code/main.py --requests dataset/marketing_requests.csv --out output.csv --traces-dir code/traces
```

Additional reproducible modes supported by `code/main.py`:

```bash
# 2. Byte-identical offline replay from saved traces (zero API calls, no key needed)
python3 code/main.py --replay code/traces --requests dataset/marketing_requests.csv --out output.csv

# 3. Deterministic dry-run (pure domain core, zero LLM calls)
python3 code/main.py --dry-run --requests dataset/marketing_requests.csv --out out/dry_run.csv

# 4. Offline end-to-end agent + gate test with StubLLMClient
python3 code/main.py --provider stub --requests dataset/sample_marketing_requests.csv --out out/sample_stub.csv --traces-dir out/sample_traces

# 5. Resume / retry only fallback traces with RPM pacing
python3 code/main.py --provider cerebras --model qwen-3.8-27b --workers 2 --rpm 12 --resume --retry-fallbacks --traces-dir code/traces --out output.csv
```

Run tests and evaluation:

```bash
# Unit, contract, gate, robustness, and adversarial evaluator tests (22 tests)
python3 -m unittest discover -s tests -v

# 37-sample exact-match benchmark
python3 code/evaluation/sample_eval.py --pred out/sample_pred.csv --gold dataset/sample_output.csv

# Full 500-case agent evaluation -> evaluation.md + usage_report.md
python3 code/evaluation/main.py --traces-dir code/traces --output output.csv \
  --eval-md code/evaluation/evaluation.md --usage-md code/evaluation/usage_report.md
```

## How Comparison Results Are Used

1. **Retrieval (`get_creative_context`):** Loads case-scoped records from `ab_tests.sqlite`, `video_segment_metrics.sqlite`, `ads.sqlite`, and the matching `dataset/campaign_briefs/*.md`, registering every opened `comparison_id`, `arm_id`, `ad_id`, `delivery_id`, and `segment_report_id` in `ToolSession.opened_source_ids`.
2. **Completed comparisons (`status: "analyzed"`):** When `ab_tests.sqlite` contains a controlled test for the case, the agent cites its exact `comparison_id`, `arms`, `varied`, `held_fixed`, and `finding`. The gate (`code/guards/gate.py`) rejects any `"analyzed"` comparison whose `comparison_id` was not opened during the turn.
3. **Proposed follow-up tests (`status: "proposed"`):** When more evidence would change the plan (e.g., testing a creative change or pending market), the agent emits a clean single-variable proposal (`comparison_id: null`). Proposed test budgets are never subtracted from `unallocated_budget_usd`, which reflects rollout allocations only.
4. **Rollout separation:** Today's allocations are always computed strictly from confirmed `as_of` outcomes and secondary guardrails; creative edits and proposed tests advise next steps without overriding cutoff or cap rules.

## How the Evaluator Reviews Decisions

`code/evaluation/main.py` independently re-reads `dataset/`, `output.csv`, and `code/traces/*.json` and grades every case across three checks:

1. **Evidence:** Verifies `evidence_refs_json` is non-empty and every `source_id` in `evidence_refs_json`, `creative_recommendations_json`, and analyzed `comparisons_json` was actually opened by a tool call in that case's trace.
2. **Reasoning:** Verifies non-empty, non-placeholder `rationale` (length >= 15) and complete schemas on all `creative_recommendations_json` and `comparisons_json` entries.
3. **Decision:** Independently rebuilds the `CaseDossier` from SQLite and asserts exact contract validity (`validate_case_output`), exact match on `allocations_json` and `unallocated_budget_usd`, and per-`(ad_variant_id, scope_id)` match on `decision_metrics_json` (statuses, numeric values within `0.02`, null vs `0`, and `meets_limit`).

Outputs:
- `code/evaluation/evaluation.md`: Aggregate summary + 1 verdict row per scored `case_id` (`PASS`, `PASS_WITH_FALLBACK`, or `FAIL`) with tool steps and reason.
- `code/evaluation/usage_report.md`: Total calls, retries, prompt/completion/total tokens, average tokens per request, estimated total cost, estimated cost per request, per-provider/model breakdown, and top-10 token cases.

## Measured Results (Submitted Run)

| Benchmark / Check | Result |
| --- | --- |
| Unit, robustness & adversarial tests (`tests/`) | **22 / 22 PASS** |
| 37-sample holdout (`sample_output.csv`) | **37 / 37 exact** on `allocations_json`, `unallocated_budget_usd`, `decision_metrics_json` |
| 500-case evaluation (`evaluation.md`) | **500 / 500 PASS** (`0` fallbacks, `0` failures, `0` CSV contract errors) |
| Post-model gate acceptance | **442 / 500 (88.4%)** first-try pass; **58 / 500 (11.6%)** fixed via gate diff feedback; **0** fallbacks |
| Output richness across 500 rows | **224** cases with creative recs; **143** with comparisons (`96` analyzed, `68` proposed); avg **4.41** evidence refs/row |
| Offline replay verification | Byte-identical `output.csv` (`SHA-256: 1f21d1c536fca4620b5bf530d672709a7c6cf8cb966ca844c83868e19cb6c973`) |
| Total tokens & estimated cost | **3,543,102** tokens (**7,086.2**/req), **1,176** calls, **\$1.429326** list price (**\$0.002859**/req; **\$0.00** net out-of-pocket via free tier & promotional credits) |

## Model Costs, Nondeterminism & Known Limitations

- **Nondeterminism:** Live LLM runs are not byte-identical across runs because prose fields (`rationale`, `creative_recommendations_json`, `comparisons_json`) vary with provider sampling and model routing, even at low temperature. Deterministic fields (`allocations_json`, `unallocated_budget_usd`, `decision_metrics_json`) are invariant, and `--replay code/traces` reproduces the submitted `output.csv` byte-for-byte with zero API calls.
- **Multi-model execution due to free-tier RPD limits:** The 500-case run used Gemini free-tier models (`gemini-3.1-flash-lite` 231, `gemini-3.5-flash-lite` 147, `gemini-4-hydrogen` 10, `gemini-3.5-flash` 9, `gemini-3.8-flash` 8, `gemini-3-flash-preview` 3, `gemma-4-31b-it` 2) plus Cerebras (`qwen-3.8-27b` 90) after Gemini's 500-RPD free-tier caps were reached. All models passed the exact same deterministic gate.
- **Known limitations (honest scope):**
  - `inspect_ad_media` inspects local file metadata and JPEG dimensions rather than sending raw image/video pixels to a vision model; creative recommendations rely on `ads.sqlite` copy/tags, `video_segment_metrics.sqlite` millisecond retention windows, `ab_tests.sqlite`, and campaign briefs.
  - `get_case_dossier` exposes pre-computed `canonical_allocations` alongside `decision_metrics` so the agent focuses its token budget on creative/comparison synthesis and rationale while the post-model gate enforces exact numerical compliance.
  - `code/evaluation/main.py` verifies exactness of structured decisions and citation grounding, but cannot score hidden-set subjective prose quality on creative recommendations or rationales.
