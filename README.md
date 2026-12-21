# Are the Campaigns Working? — Campaign Budget Decision Agent

[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/)
[![Dependencies: Zero (stdlib)](https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen.svg)](code/requirements.txt)
[![Tests: 22/22 passing](https://img.shields.io/badge/tests-22%2F22%20passing-brightgreen.svg)](tests/)
[![Eval: 500/500 PASS](https://img.shields.io/badge/eval-500%2F500%20PASS-brightgreen.svg)](code/evaluation/evaluation.md)
[![Rank: Top 100](https://img.shields.io/badge/HackerRank%20Orchestrate%20Dec%202026-Top%20100-orange.svg)](https://www.hackerrank.com/contests/hackerrank-orchestrate-december26/challenges/are-the-campaigns-working)

Solution for **HackerRank Orchestrate — December 2026** (*"Are the Campaigns Working?"*), finishing in the **Top 100** out of 66,958 registered participants.

A zero-dependency Python decision system that allocates client marketing budgets across **30 campaigns and 500 requests** using **8 relational SQLite databases**, **30 campaign briefs**, and **88 media assets**.

> **Core design principle:** *Deterministic code owns every cutoff filter, metric calculation, guardrail check, and budget cap. A single bounded tool-calling LLM agent investigates creative/A/B context and writes grounded recommendations and rationales. A deterministic post-model gate verifies every submission before it can reach `output.csv`.*

---

## Highlights

| Metric | Result |
| --- | --- |
| Sample benchmark (`dataset/sample_output.csv`) | **37 / 37 exact** on `allocations_json`, `unallocated_budget_usd`, `decision_metrics_json` |
| Full scored evaluation (`code/evaluation/evaluation.md`) | **500 / 500 PASS** (`0` fallbacks, `0` failures, `0` CSV contract errors) |
| Post-model gate acceptance | **442 / 500 (88.4%)** first-try · **58 / 500 (11.6%)** self-corrected via diff feedback |
| Output richness (500 rows) | **224** creative recs · **143** comparisons (`96` analyzed, `68` proposed) · avg **4.41** evidence refs/row |
| Unit, robustness & adversarial tests (`tests/`) | **22 / 22 passing** (stdlib `unittest`) |
| Offline reproducibility | Byte-identical `output.csv` via `--replay code/traces` (zero API calls) |
| Runtime dependencies | **Zero third-party packages** (pure Python 3.9+ standard library) |

---

## Architecture

```mermaid
flowchart TD
    A["dataset/: 500 requests, 8 SQLite DBs, 30 briefs, 88 media files"] --> B["code/domain/ (pure Python, zero LLM calls)<br/>db.py · metrics.py · allocator.py · solver.py"]
    B --> C["code/guards/injection.py<br/>Pre-model English/multilingual & hidden-Unicode sanitizer"]
    C --> D["code/agent/ (bounded tool-calling loop)<br/>max_iter=6 · max_tools=12 · max_media=3 · max_gate_retries=2"]
    D -->|"Turn 1: read-only tools"| E["get_case_dossier · get_creative_context · inspect_ad_media<br/>(tracks ToolSession.opened_source_ids)"]
    E -->|"Turn 2: forced terminal tool"| F["submit_plan"]
    F --> G["code/guards/gate.py (zero LLM calls)<br/>Contract · canonical allocation · opened-ID citation guard"]
    G -->|"Mismatch (<= 2 retries)"| D
    G -->|"Retries exhausted"| H["build_canonical_fallback()"]
    G -->|"Accepted"| I["code/traces/*.json & code/output/writer.py<br/>Atomic UTF-8 LF output.csv"]
    H --> I
    I --> J["code/evaluation/main.py<br/>Evidence · Reasoning · Decision -> evaluation.md & usage_report.md"]
```

### Real Example Walkthrough (`case_91` — Fanout)

- **Request:** `\$174` budget, cutoff `2026-04-07`, objective lowest `cost_per_outcome`, guardrail `two_channel_publication_failure_rate <= 12%`, plus a question asking whether leftover budget supports a 2-arm text-only A/B test requiring `\$24/arm` (`\$48` total).
- **Deterministic core (`code/domain/`):**
  - `ad_61` in US Eastern (`scope_313`): cheapest at `\$3.30/outcome`, **but** failure rate is `9/61 = 14.75% > 12%` → **disqualified**.
  - `ad_58` in US Eastern (`scope_313`): `\$4.19/outcome`, failure rate `9.43% <= 12%` → funded to **`\$83`** cap (`ad-limit_49`).
  - `ad_61` in US Pacific (`scope_314`): `\$5.45/outcome`, failure rate `10.0% <= 12%` → funded to **`\$64`** cap (`scope_314`).
  - Remaining rollout balance: **`\$174 - \$147 = \$27`** unallocated.
- **Bounded agent (`code/agent/`):** Recommends condensing `ad_61`'s copy to match `ad_58`'s concise copy, proposes a controlled copy A/B test (`status: "proposed"`), and explicitly shows **`\$27 < \$48`** so the test cannot be funded alongside the rollout.
- **Gate (`code/guards/gate.py`):** Verifies budget reconciliation, caps, schemas, and that every cited ID (`ad-limit_49`, `scope_314`, `secondary-report_858`) was actually opened in `ToolSession.opened_source_ids`. Passed on **attempt 1**.

---

## Six Data Traps Solved

Identified via read-only forensics before writing implementation code (full counts in [docs/DATA_NOTES.md](docs/DATA_NOTES.md)):

1. **Future `reported_on > as_of` rows (181 scored rows):** `116` in `ad_limits`, `54` in `outcome_reports`, `11` in `secondary_reports` — strictly filtered before deduplication.
2. **Non-unique join keys:** Multiple snapshots across `ad_limits` (`194` pairs), `outcome_reports` (`301` pairs), `secondary_reports` (`76` pairs), and `delivery_report` (`10` pairs) — resolved deterministically.
3. **Blank `outcome_value_usd` & `incentive_cost_usd`:** `16 / 52` `net_value` cases lack `outcome_value_usd` in CSV; `10` full-budget reservation cases store signed per-order contribution inside `ad_limits.reason`.
4. **Confirmed `0` vs. pending `NULL`:** `40` confirmed-zero outcomes and `62` `NULL` pending outcomes — confirmed `0` passes `<=` guardrails; pending `null` never passes or receives spend; division-by-zero guarded.
5. **Uncapped eligible scopes (`max_spend_usd IS NULL`):** `80` eligible scored scopes have `NULL` scope caps (absent from the 37 sample cases) — treated as uncapped at scope level while still enforcing `ad_limits`.
6. **Zero-denominator guard:** Secondary rate helper always returns `None` (never `0.0`) if `denominator <= 0`.

---

## Quick Start

### 1. Setup

Requires **Python 3.9+**. No `pip install` needed.

```bash
cp .env.example .env
# Add your API key (GEMINI_API_KEY, CEREBRAS_API_KEY, OPENAI_API_KEY, or OPENROUTER_API_KEY)
```

### 2. Run Modes

```bash
# Live end-to-end run -> output.csv + code/traces/
python3 code/main.py --requests dataset/marketing_requests.csv --out output.csv --traces-dir code/traces

# Byte-identical offline replay from saved traces (zero API calls, no key needed)
python3 code/main.py --replay code/traces --requests dataset/marketing_requests.csv --out output.csv

# Deterministic dry-run (pure domain core, zero LLM calls)
python3 code/main.py --dry-run --requests dataset/marketing_requests.csv --out out/dry_run.csv

# Offline end-to-end agent + gate test with StubLLMClient
python3 code/main.py --provider stub --requests dataset/sample_marketing_requests.csv --out out/sample_stub.csv --traces-dir out/sample_traces

# Concurrent resume with RPM pacing, spend cap, and circuit breaker
python3 code/main.py \
  --provider cerebras --model qwen-3.8-27b \
  --workers 2 --rpm 12 --max-spend-usd 5.0 --circuit-breaker 5 \
  --resume --retry-fallbacks --traces-dir code/traces --out output.csv
```

### 3. Tests & Evaluation

```bash
# All 22 unit, contract, gate, robustness, and adversarial evaluator tests
python3 -m unittest discover -s tests -v

# 37-sample holdout exact-match benchmark
python3 code/evaluation/sample_eval.py --pred out/sample_pred.csv --gold dataset/sample_output.csv

# Independent 500-case full-agent evaluator -> evaluation.md + usage_report.md
python3 code/evaluation/main.py --traces-dir code/traces --output output.csv \
  --eval-md code/evaluation/evaluation.md --usage-md code/evaluation/usage_report.md
```

---

## Token Usage & Cost Summary (Submitted Run)

Full breakdown in [code/evaluation/usage_report.md](code/evaluation/usage_report.md):

| Metric | Value |
| --- | ---: |
| Cases processed | **500** (`0` deterministic fallbacks) |
| Total model calls | **1,176** (`148` transient retries) |
| Total tokens | **3,543,102** (`3,030,230` prompt / `507,366` completion) |
| Average tokens / request | **7,086.2** |
| Estimated total cost (list price) | **\$1.429326** (**\$0.002859** / request) |
| Actual net out-of-pocket spend | **\$0.00** (Gemini free tier + Cerebras promotional credits) |

The run used Gemini models (`gemini-3.1-flash-lite`, `gemini-3.5-flash-lite`, `gemini-4-hydrogen`, `gemini-3.5-flash`, `gemini-3.8-flash`, `gemini-3-flash-preview`, `gemma-4-31b-it`) for the first 410 cases and Cerebras (`qwen-3.8-27b`) for the final 90 cases after hitting Gemini's 500-RPD free-tier caps. Every model passed the exact same deterministic gate.

---

## Repository Structure

```text
.
├── code/
│   ├── main.py                  # CLI entry point (--dry-run, live, --resume, --replay)
│   ├── contract.py              # Schemas, cross-field invariants, CSV validator
│   ├── domain/                  # Pure Python SQLite loaders, cutoff, metrics, allocator, oracle
│   ├── agent/                   # Multi-provider client, RunGuard, prompts, tools, bounded loop
│   ├── guards/                  # Pre-model injection sanitizer & post-model deterministic gate
│   ├── output/writer.py         # Atomic UTF-8 LF input-order-preserving CSV writer
│   ├── evaluation/              # 37-sample benchmark, 500-case evaluator, reports
│   ├── traces/                  # 500 atomic JSON execution traces for offline replay
│   ├── README.md                # Solution-specific documentation
│   └── requirements.txt         # Zero external runtime dependencies
├── tests/                       # 22 unit, robustness, and adversarial evaluator tests
├── docs/
│   ├── CONTRACT.md              # Output schema & non-negotiable invariants
│   ├── DATA_NOTES.md            # SQLite forensics & 6 quantified data traps
│   ├── PHASE_PLAN.md            # 6-phase execution plan with binary gates
│   ├── DECISIONS.md             # Architectural decisions & rejected alternatives
│   ├── EXPERIMENTS.md           # Chronological run & bug-fix log
│   └── CLAIMS.md                # What is proven vs. explicitly not claimed
├── dataset/                     # Supplied challenge inputs (read-only)
├── problem_statement.md         # Official challenge specification
└── .env.example                 # Configuration template (no secrets)
```

---

## Honest Limitations & Next Steps

From [docs/CLAIMS.md](docs/CLAIMS.md):

1. **`canonical_allocations` exposed in `get_case_dossier`:** Kept as a deliberate 24-hour/token-budget trade-off so deterministic code owns exact math while the agent focuses on creative/A/B synthesis. *Next step:* replace with a policy-only lookup tool so the agent assembles draft allocations independently before the gate verifies them.
2. **Metadata-only media inspection:** `inspect_ad_media` reads file size, extension, and JPEG dimensions rather than sending raw image pixels or video frames to a vision model. *Next step:* add budgeted multimodal frame/image blocks under the existing `max_media_calls=3` cap.
3. **Structured `comparisons_json` feasibility fields:** Priced/dated test feasibility math (like `case_91`'s `\$27 < \$48`) is written clearly in `finding` and `rationale`. *Next step:* add optional explicit numeric keys (`estimated_cost_usd`, `available_for_test_usd`, `fits_budget`, `fits_deadline`) to `submit_plan`'s schema.
4. **Evaluator scope & nondeterminism:** `code/evaluation/main.py` verifies structured exactness and opened-ID citation grounding, not subjective hidden-set prose quality or cross-variant media reuse. Live API runs vary slightly in prose; `--replay` is byte-identical.

---

## License & Notes

Built for the **HackerRank Orchestrate — December 2026** challenge. Dataset figures are synthetic and belong to the original challenge pack.
