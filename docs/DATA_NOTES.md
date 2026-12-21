# Data Forensics Notes — December 2026 Dataset

Measured directly against `dataset/` via read-only SQLite/CSV inspection on 2026-12-12.

## 1. Request Distributions

| File | Rows | Objectives | Guardrail Operators | `budget == 0` | `outcome_value_usd` | `incentive_cost_usd` |
| --- | ---: | --- | --- | ---: | ---: | ---: |
| `marketing_requests.csv` (scored) | 500 | `cost_per_outcome`: 418, `net_value`: 52, `max_confirmed_outcomes`: 30 | `<=`: 490, `>=`: 10 | 0 | 36 non-empty | 10 non-empty |
| `sample_marketing_requests.csv` | 37 | `cost_per_outcome`: 34, `net_value`: 2, `max_confirmed_outcomes`: 1 | `<=`: 33, `>=`: 4 | 1 (`case_34`) | 2 non-empty | 0 non-empty |

- **Overlap between scored and sample `case_id`s**: `0` (clean holdout).
- **Campaigns**: 30 unique `campaign_id`s across 30 markdown briefs in `dataset/campaign_briefs/`.
- **Date range (`as_of`)**: `2026-01-13` to `2026-12-20`.
- **Media assets**: 88 total (`60 .jpg`, `28 .mp4`), referenced by 213 of 221 rows in `ads.sqlite`.

## 2. SQLite Table Inventory & Row Counts

| Database / Table | Rows | Key Columns & Notable Distributions |
| --- | ---: | --- |
| `case_scopes.sqlite` (`case_scopes`) | 1,239 | `eligible`: `{1: 726, 0: 468, NULL: 45 (peer)}`. `max_spend_usd == 0`: 29 rows. 500/500 scored cases and 37/37 sample cases have >= 1 scope. |
| `ad_limits.sqlite` (`ad_limits`) | 792 | `max_spend_usd == 0`: 21 rows; `> 0`: 771 rows. |
| `ads.sqlite` (`ads`) | 221 | `ad_source`: `{'campaign': 207, 'peer': 14}`. 213 have non-empty `media_path`. |
| `delivery_report.sqlite` (`delivery_report`) | 2,155 | Links `scope_id` and `ad_id` to `spend_usd`, `impressions`, `clicks`, `interactions`, `video_starts`. |
| `outcome_reports.sqlite` (`outcome_reports`) | 4,571 | `stage`: `{'funnel': 2289, 'outcome': 2282}`. `count IS NULL`: 62 rows; `count == 0`: 40 rows. |
| `secondary_reports.sqlite` (`secondary_reports`) | 2,193 | `numerator IS NULL`: 77 rows; `numerator == 0`: 95 rows; `denominator == 0/NULL`: 0 rows. |
| `ab_tests.sqlite` (`ab_tests`) | 210 | Links `comparison_id`, `arm_id`, `delivery_id`, `changed_element`, `held_fixed`. |
| `video_segment_metrics.sqlite` (`video_segment_metrics`) | 594 | Millisecond ranges (`segment_start_ms`, `segment_end_ms`), `playbacks_at_start`, `playbacks_at_end`, `cta_clicks`. |

## 3. Six Critical Data Traps Discovered (Must Handle in `code/domain/`)

1. **Future `reported_on > as_of` rows exist in 3 tables (181 scored rows total!)**:
   - `ad_limits`: **116 rows** have `reported_on > as_of`.
   - `outcome_reports` (`stage='outcome'`): **54 rows** have `reported_on > as_of`.
   - `secondary_reports`: **11 rows** have `reported_on > as_of`.
   - **Policy**: Strictly filter `reported_on <= as_of` (and `effective_on <= as_of` where applicable) BEFORE selecting the latest record per key.
2. **Non-unique join keys (multiple rows per entity)**:
   - `(scope_id, ad_id)` with `> 1` `ad_limit`: **194 pairs**.
   - `(delivery_id, stage)` with `> 1` `outcome_report`: **301 pairs**.
   - `(delivery_id, metric)` with `> 1` `secondary_report`: **76 pairs**.
   - `(scope_id, ad_id)` with `> 1` `delivery_report`: **10 pairs**.
   - **Policy**: Inspect and codify exact deduplication/latest-report/aggregation rules in Phase 2 against all 37 sample cases + edge cases in the 500 scored cases.
3. **`net_value` missing `outcome_value_usd` (16 of 52 scored cases) & `incentive_cost_usd` (10 scored cases)**:
   - E.g. `case_36` (Target), `case_44` (Barnes & Noble), `case_59` (CHAGEE, `incentive_cost_usd = 0.55`).
   - **Policy**: Parse per-campaign or per-ad contribution terms from `campaign_briefs/*.md` / `question` when `outcome_value_usd` is blank, and subtract `incentive_cost_usd` per unit where specified.
4. **Zero qualifying outcomes (`count == 0` in 40 rows) & Pending primary outcomes (`count IS NULL` in 62 rows)**:
   - **Policy**: Guard against division by zero in `cost_per_outcome` (`spend_usd / 0` → `value: null`, `status: "unavailable"` or non-qualifying) and handle `count IS NULL` as `status: "pending"`.
5. **Question Complexity Signals in the 500 Scored Cases**:
   - `creative` (249), `test` (195), `return` (139), `cap` (77), `budget` (65), `arm` (52), `copy` (37), `image` (35), `timestamp` (30), `still` (28), `peer` (19), `opening` (14), `video` (12).
   - **Policy**: Deterministic code computes exact metrics, caps, and allocations; the bounded tool-calling agent handles creative edits, A/B test isolation/proposals, video timestamps, and client-specific calculations.
6. **Zero-denominator guard**: Currently `0` rows in `secondary_reports` have `denominator == 0`, but code still returns `None` (never `0.0`) if `denominator <= 0`.
