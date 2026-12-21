# Architecture & Engineering Decisions

Every major design choice in this repository, the alternative rejected, and the concrete evidence or constraint that decided it.

## 1. Deterministic Domain Core + Bounded Tool-Calling Agent
- **Decision:** Keep all SQLite loading, `as_of` cutoff filtering, metric arithmetic, guardrail evaluation, and greedy cap-respecting allocation in pure stdlib Python (`code/domain/`), and wrap a single bounded tool-calling agent (`code/agent/`) + deterministic post-model gate (`code/guards/gate.py`) around it.
- **Alternative rejected:** Letting the LLM query raw SQL/tables and compute allocations directly, or building a multi-agent pipeline.
- **Why:** Data forensics (`docs/DATA_NOTES.md`) uncovered 181 future `reported_on > as_of` rows, 194 multi-row `ad_limits` pairs, 301 multi-row `outcome_reports` pairs, 62 `NULL` vs 40 zero-outcome rows, and 80 `NULL` uncapped eligible scopes. Deterministic code achieved **37/37 exact** on `sample_output.csv` core fields and **0 contract errors** across 500 scored cases, while the bounded agent supplies grounded rationales, creative recommendations, and A/B comparisons.

## 2. Single Bounded Loop with Forced `submit_plan` + Gate Diff-Feedback Retry
- **Decision:** Cap every case at `max_iterations=6`, `max_tool_calls=12`, `max_media_calls=3`, and `max_gate_retries=2`, forcing `submit_plan` on the final iteration and returning exact structured diffs when `verify_submission_against_gate` rejects a submission.
- **Alternative rejected:** Free-text JSON parsing without tool schemas, or silent fallback on first schema error.
- **Why:** Across the 500-case live run, **442/500 (88.4%)** passed on the first submission and **58/500 (11.6%)** self-corrected after reading the gate's diff feedback, resulting in **0 fallbacks**.

## 3. Opened-ID Citation Guard
- **Decision:** `ToolSession` tracks every `source_id` actually returned by tool calls during a case (`opened_source_ids`), and both `code/guards/gate.py` and `code/evaluation/main.py` reject any `evidence_refs`, `creative_recommendations`, or analyzed `comparisons` citing an unopened ID.
- **Alternative rejected:** Allowing any syntactically valid ID string (`ad_XX`, `delivery_XX`) without checking whether the tool retrieved it.
- **Why:** Prevents fabricated or cross-case citations; verified by `tests/test_agent_and_gate.py::test_citation_guard_rejects_unopened_source_id` and `tests/test_evaluator_adversarial.py::test_catches_fabricated_unopened_citation`.

## 4. Zero-Dependency Stdlib Python & Provider-Agnostic Client
- **Decision:** Use Python 3.9+ stdlib only (`sqlite3`, `urllib.request`, `csv`, `json`, `concurrent.futures`) with a unified `LLMClient` protocol supporting Gemini REST API, Cerebras, OpenAI/OpenRouter, and an offline `StubLLMClient`.
- **Alternative rejected:** Vendor SDKs (`google-genai`, `openai`, `langchain`).
- **Why:** Zero install friction for evaluators, full control over Gemini `thoughtSignature` echo and `thinkingConfig`, typed `RetryableProviderError` vs `FatalProviderError` classification, and trivial provider switching when free-tier daily quotas were exhausted.

## 5. Atomic Per-Case Traces, Checkpoint/Resume, and Byte-Identical Replay
- **Decision:** Write each case trace atomically (`*.json.tmp` → `replace`) in `code/traces/`, support `--resume --retry-fallbacks`, and reconstruct `output.csv` directly via `--replay code/traces`.
- **Alternative rejected:** In-memory buffering until all 500 cases finish.
- **Why:** Survived Gemini 500-RPD quota walls without losing a single completed case, enabled targeted recovery of the final 122 fallback cases across Gemini Flash models and Cerebras `qwen-3.8-27b`, and guarantees byte-identical offline reproduction (`SHA-256: 1f21d1c5...c973`).

## 6. Explicit `thinkingLevel` Control for Gemini 3+ Flash Models
- **Decision:** Add optional `thinking_level` (`MINIMAL` / `LOW`) in `GeminiClient` (`code/agent/client.py`).
- **Alternative rejected:** Leaving default extended thinking enabled on Gemini 3.5/3.6/3.8 Flash and Gemini 4 Hydrogen.
- **Why:** Default thinking caused 15–60s read timeouts on large tool payloads; setting `thinkingLevel=MINIMAL` reduced `gemini-3.6-flash` latency from >15s timeout to **0.7s** and enabled 30 additional fast recoveries before hitting 20-RPD caps.
