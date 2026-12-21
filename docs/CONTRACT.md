# Contract — HackerRank Orchestrate December 2026 ("Are the Campaigns Working?")

## 1. One-Sentence Decision
Given a client's fixed `budget_usd`, `as_of` evidence cutoff, `objective`, `success_event`, and `secondary_metric` guardrail across 8 relational SQLite databases, 30 campaign briefs, and 88 media assets, decide which eligible ad variants and scopes to fund (and how much), leave unsupported spend in `unallocated_budget_usd`, and produce grounded metrics, creative recommendations, A/B comparisons/test proposals, exact database evidence IDs, and a concise rationale.

## 2. Inputs (`dataset/` — read-only, NEVER include in `code.zip`)
- `dataset/marketing_requests.csv`: **500 scored requests** (13 columns: `case_id, campaign_id, question, as_of, decision_deadline, budget_usd, objective, success_event, outcome_value_usd, incentive_cost_usd, secondary_metric, secondary_operator, secondary_limit_pct`).
- `dataset/sample_marketing_requests.csv` & `dataset/sample_output.csv`: **37 worked examples** (zero `case_id` overlap with the 500 scored requests).
- `dataset/campaign_briefs/*.md`: 30 brand campaign briefs.
- `dataset/media/`: 88 creative assets (`60 .jpg`, `28 .mp4`).
- 8 SQLite databases: `case_scopes.sqlite`, `ad_limits.sqlite`, `ads.sqlite`, `delivery_report.sqlite`, `outcome_reports.sqlite`, `secondary_reports.sqlite`, `ab_tests.sqlite`, `video_segment_metrics.sqlite`.

## 3. Output CSV Contract (`output.csv` at repo root)
- **Row count**: Exactly **500 data rows** (+ 1 header row), 1-to-1 with `dataset/marketing_requests.csv` `case_id`s in input order.
- **Encoding**: UTF-8, LF line endings, compact single-line JSON in every `*_json` cell.
- **Exact columns (8)**:
  1. `case_id`
  2. `allocations_json` — JSON array of `{"ad_variant_id", "scope": {"scope_id"}, "allocation_usd"}`
  3. `unallocated_budget_usd` — numeric budget left after **rollout allocations only** (`sum(allocation_usd) + unallocated_budget_usd == budget_usd`; proposed future test budgets are NEVER subtracted here)
  4. `decision_metrics_json` — JSON array of per-`(ad_variant_id, scope)` objects with `primary` (`name, value, unit, status`) and `secondary` (`name, value, unit, status, operator, limit, meets_limit`), plus `spend_usd` and `qualifying_outcomes`
  5. `creative_recommendations_json` — JSON array of targeted edits (copy line, image detail, or video millisecond timestamp) when warranted; `[]` otherwise
  6. `comparisons_json` — JSON array of completed (`status: "analyzed"`) and/or proposed (`status: "proposed"`) A/B tests, including `decision_rule` and (when priced/dated) `estimated_cost_usd`, `available_for_test_usd`, `fits_budget`, `fits_deadline`; `[]` otherwise
  7. `evidence_refs_json` — JSON array of `{"source_id", "detail"}` citing real IDs (`case_XX`, `scope_XX`, `ad-limit_XX`, `delivery_XX`, `outcome-report_XX`, `secondary-report_XX`, `ab-test_XX`, `video-segment_XX`, `ad_XX`)
  8. `rationale` — brief, grounded plain-text explanation answering the client's specific question and tying allocations to objective, guardrail, and caps

## 4. Non-Negotiable Invariants
1. **Cutoff (`as_of`)**: Exclude any report or ad limit with `reported_on > as_of`. Any outcome or secondary report with `NULL` count/numerator or `settles_on > as_of` is `status: "pending"` (`value: null`, `meets_limit: null`) and **cannot** qualify for today's rollout.
2. **Measured `0` vs. `NULL`**: `0` is numeric `0` (confirmed zero, passes `<=` guardrails). Pending/missing is JSON `null` (never passes).
3. **Inclusive Guardrails**: `<=` and `>=` are inclusive.
4. **Qualifying Outcome Only**: Primary metrics use `outcome_reports` where `stage = 'outcome'` (matching `success_event`), never `stage = 'funnel'`.
5. **Stacked Eligibility & Caps**: Only `case_scopes.eligible == 1` and `max_spend_usd > 0` can receive rollout spend, further bounded by `ad_limits.max_spend_usd` (which may be `0`). Unused scope cap after a partial `ad_limit` flows to the next qualifying ad in that scope.
6. **Budget Reconciliation**: `sum(allocations) + unallocated_budget_usd == budget_usd` (within floating-point tolerance `1e-6`), all allocations `>= 0`.
7. **Zero Hand-Patching**: `output.csv` must be produced directly by running `python3 code/main.py`.

## 5. Submission Artifacts (All 3 at Repo Root, Excluded from Git)
1. `output.csv` — 500 scored rows.
2. `code.zip` — Contents of `code/` including runnable agent, deterministic domain & guards, evaluator, prompts, dependency manifest, `README.md`, scored agent traces, `evaluation/evaluation.md` (1 verdict per scored `case_id`), and `evaluation/usage_report.md` (exact token/cost report from final run). Must exclude `dataset/`, `.git/`, `.venv/`, `__pycache__/`, `.env`, and secrets.
3. `chat_transcript.zip` — Root contains ONLY `log.txt` and `agent-trace.zip` (no enclosing directory).
