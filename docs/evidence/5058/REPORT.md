---
title: "#5058 — every billable extraction call reports cost_usd: 0.0 (measured evidence)"
type: evidence
domain: economics
doc_status: live
subjects.team: epistemic-team
aboutSubjects: tortoise-extractor, tortoise-hosted-api
aboutObjects: tortoise
created: 2026-11-29
updated: 2026-11-29
---

# #5058 — the zero floor, the entry point, and the fix

Reproduce everything here with:

```bash
uv run python docs/evidence/5058/reprice_and_rep.py     # writes out/receipt.json
uv run pytest tests/test_5058_provider_silent_cost.py -q
```

## 1. Where the zero enters (file:line)

Line numbers are the PARENT commit `1d950e84ec4df` (the code that produced the
zero); the fix moves them.

```text
tortoise/model_adapters.py:444-447    DeepSeekDirectModel.complete:
    _provider_cost = usage.get("cost")            # api.deepseek.com sends none
    self.last_cost_usd = None if _provider_cost is None else float(...)
        └─ the bundled DIRECT route publishes no charge, ever.
                                            ↓  in-thread snapshot
tortoise/extractor_v2.py:17368-17369  _call_once._body:
    _cost = getattr(model, "last_cost_usd", None)
    box["cost_usd"] = (None if _cost is None else float(_cost))
                                            ↓  per successful call
tortoise/extractor_v2.py:17122-17123 _accumulate_call_cost:
    if cost_val is None:
        acc["calls_without_cost"] = int(acc.get("calls_without_cost", 0)) + 1
        (acc["cost_usd"] stays 0.0)               # ← the ONLY trace
                                            ↓
tortoise/extractor_v2.py:17235-17237 _rollup_llm:
    llm_stats["cost_usd"], _cost_landed = _bounded_cost_sum(
        llm_stats.get("cost_usd", 0.0), cost.get("cost_usd"))   # 0.0
    llm_stats["calls_without_cost"] += cost.get("calls_without_cost")  # 47
                                            ↓
tortoise/hosted_api.py:47544          _capture_cost_props:
    "cost_usd": round(float(llm.get("cost_usd", 0.0) or 0.0), 6)   # 0.0
                                            ↓
tortoise/hosted_api.py:12554-12555    _emit_capture_ledger:
    record_capture_usage(org_id, cost_usd=float(_cost_props["cost_usd"]) …)
                                            ↓
tortoise/metering.py:2045             metering_records.capture_cost_usd += $cost
                                            ↓
                     cohort spend ceiling: `spent >= cap` — fed $0.00 per capture
```

The receipt the T1–T5 run recorded is this same shape, verbatim, per document:

```json
"llm": {"calls": 3, "prompt_tokens": 24599, "completion_tokens": 2892,
        "prompt_cache_hit_tokens": 16256, "prompt_cache_miss_tokens": 8343,
        "cost_usd": 0.0, "calls_without_cost": 3, "calls_without_usage": 0,
        "by_stage": {"s1": {"deepseek-direct": {"deepseek-v4-flash":
            {"calls": 1, "prompt_tokens": 1921, "completion_tokens": 204,
             "prompt_cache_hit_tokens": 1408, "prompt_cache_miss_tokens": 513,
             "cost_usd": 0.0, "calls_without_cost": 1,
             "usage_present": true}}}}}
```

So it is **not** a usage-capture defect (tokens are there, `usage_present: true`,
`calls_without_usage: 0`) and **not** an arithmetic defect
(`tools/extractor_cost_measure.py` priced the same tokens correctly). The tokens
were kept "so the row stays repricable at report time", and nothing repriced them
at the seam where spend is **recorded** — so every consumer that reads
`cost_usd` (the receipt, `/health`, the analytics row, the durable capture ledger
and the cohort spend ceiling that reads it) saw a hard zero on a paid run.

## 2. The fix

* `tortoise/token_rates.py` — the rate book (moved out of
  `tools/longmem_eval/costing.py`, which now imports it, so there is exactly ONE
  copy and one formula). `price_tokens(provider, model, prompt, completion,
  cache_hit)` → `(usd, entry)`, or `(None, None)` when the route/model has no row.
* `_accumulate_call_cost` prices a provider-silent call from that book over the
  reported tokens and stamps `calls_priced_from_table`. A provider-reported
  charge is still authoritative and is never replaced by a table price.
* `_rollup_llm` declares what the money IS: `cost_source`
  (`provider` / `table` / `mixed` / `unknown` / `none`), `cost_complete`,
  `calls_metered`, `calls_priced_from_table`, and `rate_table` +
  `rate_table_version`. When nothing on the row could be priced,
  `cost_usd` is **`None`** — declared unknown, never `0.0`.
* `_capture_cost_props` carries all of it onto the emitted `capture_cost` row
  (added to `_ALLOWED_ANALYTICS_PROPS`), so the ledger and the report read the
  same facts; `cost_per_session_distribution` credits a table-priced row to the
  map rather than to a provider that never invoiced it.

## 3. The recorded run, re-priced (arm A)

The T1–T5 receipt's own 47 calls over 358,380 tokens:

| | before (as merged, #14812) | after (this fix) |
|---|---|---|
| `cost_usd` | `0.000000` | **`0.028270`** |
| `calls_without_cost` | `47` | `0` |
| rate table | *(none consulted)* | `tortoise.token_rates.PRICING_MAP` v`2026-10-25` |

The report-time repricer (`costing.price_usage_envelope`) recomputes
`0.028270` for the same envelope (`matches_bucket_pricing: true`) because it is
now literally the same formula over the same table. That equality is a check on
the envelope plumbing, not evidence about the accumulator path: the accumulator
prices per CALL and rounds each to 6dp, so its session total can differ from one
rounding of the aggregate by up to N × 5e-7 (2.4e-5 on this run — under 0.1 %).
`tests/test_5058_provider_silent_cost.py::test_a_multi_call_row_stays_within_the_rounding_bound_of_the_repricer`
drives 47 real calls through the accumulator and pins that bound, so a
formula/rate divergence cannot hide inside a loose tolerance.

## 4. A fresh run on the production path (arms B and C)

`extractor_v2.extract_session_v2` with an adapter setting exactly the attributes
`DeepSeekDirectModel` sets (usage present, **no** `usage.cost`):

| arm | model | calls | `cost_usd` | `cost_source` | `cost_complete` | `calls_without_cost` |
|---|---|---|---|---|---|---|
| B | `deepseek-v4-flash` | 3 | **`0.006069`** | `table` | `true` | `0` |
| C | `some-unlisted-model` | 3 | **`null`** | `unknown` | `false` | `3` |

Arm C is the "declared unknown" half: the JSON carries `null`, not `0.0`, and
`cost_per_session_distribution` reports it as `unpriced_sessions: 1` with
`fully_priced: false`. ⚠️ It still contributes its `$0` lower bound to the
percentiles (`n: 1`, and the `source` falls back to `"provider"` on a window with
no provider figure at all) — that is the reader's pre-existing contract, and
excluding unpriced sessions is a separate behaviour change, not part of this fix.
The declaration is what stops the zero being read as a measured spend.

Also declared unknown: a stage whose calls were ATTEMPTED but never metered (a
deadline kill is billed upstream and produces no response), and the #3824 F2
capture (calls made, no roll-up survived). Both previously stamped
`cost_complete: true` / `cost_source: "none"` / `$0.00` — the same ambiguity on a
new field, found in review and fixed (the emitted F2 row now says
`cost_source: "unknown"`, `cost_complete: false`).

No live provider call was made: this box holds no `DEEPSEEK_API_KEY` /
`OPENROUTER_API_KEY` (measured), so the arms drive the real extraction path with
an adapter stub at the production adapter's documented attribute contract, and
arm A uses the real provider token counts recorded by a real run.

## 5. The rate table: named, and the disagreement flagged — NOT resolved

The product prices with the **committed versioned map** now in
`tortoise/token_rates.py` (`PRICING_MAP`, version `2026-10-25`) — the same map
`tools/capture_cost_report.py`, `cost_per_session_distribution` and the
`cost_per_session` threshold producer already reprice against, so the stored
number and the recomputed number cannot diverge.

`product/pricing.json` is NOT a token-rate table: it carries the customer tier
prices, storage overage and `write_ops` overage. It has no per-token rate, so it
could not have been the source for this figure.

⛔ **The rate set is disputed and stays open.** `#14348` measured DeepSeek's
published `deepseek-flash` table at `$0.15/$0.30` input (off-peak/peak),
`$0.60/$1.20` output, `$0.003/$0.006` cache — **2.1× under on input and 4.3×
under on output at peak** versus the map. `#14275` owns which table is
authoritative. Measured on arm A's real tokens:

| price book | the 47-call run |
|---|---|
| repo `PRICING_MAP` (what ships now) | `$0.028270` |
| vendor off-peak (`#14348`) | `$0.042021` |
| vendor peak (`#14348`) | `$0.084043` |

Nothing here picks one silently: the row is stamped with
`rate_table` + `rate_table_version`, the raw tokens stay beside the cost, and a
rate-set decision is a recomputation against a bumped `RATE_TABLE_VERSION` —
not a re-derivation from a shaped number.

## 6. Tests

`tests/test_5058_provider_silent_cost.py` (14 tests) asserts both halves on the
real functions. On the parent commit they red — measured with
`docs/evidence/5058/prefix_probe.py` against a clean worktree of `1d950e84ec4df`:

```text
PRE-FIX known route  -> cost_usd= 0.0 calls_without_cost= 1 cost_source= None
PRE-FIX unknown route-> cost_usd= 0.0 calls_without_cost= 1 cost_source= None
```

i.e. the paid call and the unpriced call were **the same value**, which is the
defect in one line, and `cost_source` did not exist.

## 7. Residual, stated

* The durable ledger column `metering_records.capture_cost_usd` is a float, so an
  UNKNOWN total still lands there as `0.0`. `_emit_capture_ledger` now logs a
  WARNING naming the session and `cost_source` when that happens, so the
  residual is observable rather than silent; closing it needs a metering column
  (a schema change), which is not this issue's shape.
* A call that reports a usage block with **zero** tokens and no charge is priced
  as unknown rather than free (there is nothing to price and the accumulator
  cannot tell an honest zero from an absent block). The conservative direction:
  unknown is disclosed, never smoothed into a number.
* This is accounting, not a second meter: no new metering surface, no new token
  counter, no change to what is billed. One measurement, one token budget.
