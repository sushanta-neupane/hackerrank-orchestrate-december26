# Usage & Cost Report

- **Requests**: `marketing_requests.csv` (500 cases)
- **Output CSV**: `output.csv`
- **Traces Directory**: `code/traces`

## Run Totals

| Metric | Value |
| --- | ---: |
| Cases Processed | 500 |
| Total Model Calls | 1176 |
| Transient API Retries | 148 |
| Prompt Tokens | 3,030,230 |
| Completion Tokens | 507,366 |
| Total Tokens | 3,543,102 |
| Estimated Total Cost (USD, list price) | $1.429326 |
| Estimated Cost / Request (USD) | $0.002859 |
| Average Tokens / Request | 7,086.2 |
| Average Latency / Request | 22,068.8 ms |
| Deterministic Fallbacks | 0 |

> Note: Estimated costs reflect published per-1M-token list rates in `code/agent/client.py` (net out-of-pocket spend on this run was $0.00 via Gemini free tier and Cerebras promotional credits; Cerebras dashboard subtotal including retried attempts was $1.12 covered by credits).

## Breakdown by Provider & Model

| Provider | Model | Cases | Calls | Prompt Tokens | Completion Tokens | Total Tokens | Est. Cost (USD) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| cerebras | qwen-3.8-27b | 90 | 224 | 705,839 | 279,483 | 985,322 | $1.094262 |
| gemini | gemini-3-flash-preview | 3 | 6 | 12,856 | 1,230 | 14,086 | $0.002666 |
| gemini | gemini-3.1-flash-lite | 231 | 501 | 1,221,152 | 118,328 | 1,339,480 | $0.169459 |
| gemini | gemini-3.5-flash | 9 | 19 | 43,573 | 5,173 | 48,746 | $0.009639 |
| gemini | gemini-3.5-flash-lite | 147 | 386 | 954,873 | 89,419 | 1,044,292 | $0.131268 |
| gemini | gemini-3.8-flash | 8 | 16 | 36,441 | 6,303 | 42,744 | $0.009248 |
| gemini | gemini-4-hydrogen | 10 | 20 | 46,487 | 6,536 | 55,944 | $0.010897 |
| gemini | gemma-4-31b-it | 2 | 4 | 9,009 | 894 | 12,488 | $0.001887 |

## Top 10 Highest-Token Cases

| case_id | Verdict | Calls | Total Tokens | Est. Cost (USD) | Latency (ms) |
| --- | --- | ---: | ---: | ---: | ---: |
| case_536 | PASS | 5 | 39,671 | $0.045737 | 50298.1 |
| case_588 | PASS | 5 | 34,301 | $0.037432 | 25469.5 |
| case_579 | PASS | 5 | 30,202 | $0.028763 | 50229.1 |
| case_612 | PASS | 4 | 27,428 | $0.032552 | 39831.5 |
| case_598 | PASS | 4 | 25,552 | $0.030561 | 38823.5 |
| case_592 | PASS | 4 | 25,476 | $0.031511 | 39907.9 |
| case_523 | PASS | 4 | 24,279 | $0.029072 | 6019.6 |
| case_613 | PASS | 4 | 23,977 | $0.026925 | 16165.3 |
| case_531 | PASS | 4 | 23,951 | $0.027005 | 38306.2 |
| case_585 | PASS | 4 | 22,868 | $0.024227 | 40505.5 |
