# Cost per independently verified task

Use a checkout with Freefall's Python environment. No model, price lookup,
provider SDK, telemetry or folder scan is involved. The default controls
use fictional rates. They are not estimates for any vendor.

```sh
python scripts/bench_cost.py
python scripts/bench_cost.py --emit-demo > ledger.json
python scripts/bench_cost.py --ledger ledger.json
python scripts/bench_cost.py --planner-log one.jsonl --model example --prices prices.json
```

The demonstration intentionally leaves some rates and counters unknown.
A user ledger with any unknown charge produces a partial subtotal, null
totals and exit 1. A complete ledger exits 0. Malformed data exits 2. The
planner-log reader only looks at turn_done token counts in one explicit
file. Those logs do not by themselves establish task success or cover
other roles, so cost per success is unavailable in that mode.

## Estimates

Set `"estimated": true` on a call with estimated usage or a model price
record with assumed rates. Either flag moves the whole affected call into
the estimated subtotal, even if it costs zero. The flag defaults to false.
It describes the supplied data and is not a check against a bill.

If any call uses estimates, the regular total, per-success price and
per-call price stay null. With all units available, `projected_total`
combines the two subtotals. `projected_per_success` also needs complete
verdicts and at least one success. Any missing rate or count suppresses
both projections. As with partial costs, a user ledger containing an
estimated call exits 1 so it cannot silently pass an exact-cost check.

## Example ledger with synthetic units

```json
{
  "prices": {
    "currency": "demo",
    "models": {
      "example": {
        "source": "synthetic fixture",
        "date": "2026-01-01",
        "rates": {"input": "1"}
      }
    }
  },
  "tasks": [
    {"id": "a", "verified": false, "calls": [{"id":"1", "role":"planner", "model":"example", "usage":{"input":20000}}]},
    {"id": "b", "verified": true, "calls": [{"id":"1", "role":"planner", "model":"example", "usage":{"input":30000}}]}
  ]
}
```

The cost per successful task is 0.05 demo units. Both attempts count.
For `--prices`, use only the object under prices. Use a single currency
and record the dated source for each actual model and route.

- Rates for input, cached, image and output are per million tokens.
  Supply mutually exclusive counts. Subtract cached and separately billed
  image tokens from aggregate counts before importing. A legacy planner
  log is usable only with the input/output pricing assumptions it supports.
- The audio_ms rate is per minute. The requests rate is per request.
  Every unit priced for that model needs an explicit count, including a
  zero for an unused unit. A missing count is unknown. Explicit zero rates
  are supported for free API usage, without estimating hardware costs.
- Include each attempt, retry and auxiliary call exactly once. Use the
  last cumulative usage counters for a stream. Repeated call IDs in one
  task are rejected. For a shortcut that made no calls, supply an empty
  calls list and `"no_calls": true`.
- Set verified to true or false from an independent state check, or to
  null if unknown. Any unknown verdict, no successes or incomplete prices
  suppress cost per success. The script returns decimal strings to avoid
  floating-point rounding. Identifiers and sources appear in the local
  output. Keep them free of private information.
