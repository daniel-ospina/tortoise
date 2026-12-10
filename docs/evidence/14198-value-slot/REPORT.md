# #14198 — the value slot: a negation and a same-slot substitution are ONE claim in two values

**Branch:** `fix/14198-negation-boundary` · **Base:** `d145f61091` · **Probe:**
`docs/evidence/14198-value-slot/probe.py` (deterministic, no model, no graph).

## 1. What was measured before the change (base `d145f61091`)

`classify_consolidation` against ONE prior, `current_date 2026-12-09`:

| pair | shape | decision | why it stopped | overlap |
|---|---|---|---|---|
| "30 days" → "90 days" | numeric | **UPDATE** | — | 0.833 |
| "March 3" → "June 30" | date | **UPDATE** | — | 0.667 |
| "8 shards" → "32 shards" | bare count | **UPDATE** | — | 0.833 |
| "is 30 days" → "is **not** 30 days" | negation | ADD | `_boundary` identity `{negation, scope}` | 0.833 |
| "is required" → "is **not** required" | negation | ADD | identity `{negation, scope}` | 0.800 |
| "to staging" → "to production" | substitution | ADD | identity `{substituted_content}` | 0.750 |
| "the platform team" → "the billing team" | substitution | ADD | identity `{substituted_content}` | 0.857 |
| "is enabled" → "is disabled" | state | ADD | identity `{substituted_content}` | 0.800 |

So the issue's two shapes reproduce at the ladder exactly as its 2026-12-09
comment says, and the numeric/date rows already work.

⚠️ **The 2026-12-06 live MISS does not reproduce here, and it is a different
defect.** "The Sable cluster runs 8 shards." against "The Sable cluster runs 32
shards." is an `UPDATE` **on the base commit** (`identity = {}`, the value
dimensions differ). A live capture that left those two as `live` rivals
therefore lost the pair *before* the ladder — retrieval or extraction — and this
change neither fixes nor regresses that. It is not closed by this PR, and the
issue's launch scope (negation / substitution / value change at the classifier)
is.

## 2. What the change reads

`_value_slot(a, b) -> (slot, explains)`, consulted **only** by
`classify_consolidation`'s UPDATE rung:

* **`negation`** — exactly one side carries exactly one negator, and the two
  claims with their negators removed (`_polarity_body`, on the new `_scope_walk`
  that `_marker_scope` now reads) are **equal**. The predicate's pole is the
  value that changed.
* **`substitution`** — `_frame_and_content` is identical (same frame tokens at
  the same offsets, same content arity at the same offsets), the differing
  tokens sit in one slot of ≤ 3 tokens, the **subject** token is unchanged,
  every differing token is **exclusive to its side** (a token both sides carry
  is an EXCHANGE, #5131), and it is not a proper noun, a pronoun, a **modal**
  (`_MODAL_OPERATORS`) or the same word in two spellings (`_canon_token`).

The rung subtracts **only** the dimensions the read explains
(`identity - explains`) and forces `value_differs` for a polarity flip (whose
whole difference hides in a stop word). Everything else the boundary found still
blocks.

## 3. What was measured after

| pair | decision | slot | identity (unchanged) | fold |
|---|---|---|---|---|
| numeric / date / bare count | UPDATE | — | `{}` | refused |
| negation ("reserve is 30 days" → "… is not 30 days") | **UPDATE** | `negation` | `{negation, scope}` | refused |
| negation ("is required" → "is not required") | **UPDATE** | `negation` | `{negation, scope}` | refused |
| negation ("timeout is on macOS" → "is not on macOS") | **UPDATE** | `negation` | `{negation, scope}` | refused |
| substitution ("to staging" → "to production") | **UPDATE** | `substitution` | `{substituted_content}` | refused |
| substitution ("the platform team" → "the billing team") | **UPDATE** | `substitution` | `{substituted_content}` | refused |
| state ("is enabled" → "is disabled") | **UPDATE** | `substitution` | `{substituted_content}` | refused |
| verb polarity ("the deploy succeeded" → "failed") | **UPDATE** | `substitution` | `{substituted_content}` | refused |

And the shapes the read must **not** reach — all `ADD`, all still `fold=refused`:

| shape | pair | why it stays two claims |
|---|---|---|
| subject | "Alice approved the plan" / "Bob approved the plan" | a changed subject is a different claim |
| subject | doc-01 "ColdPath Logistics is our delivery partner" / doc-05 "NordicFreight …" | the issue's residual 1 — no shared frame |
| exchange | "3 crates to 2 stores" / "3 stores to 2 crates" | a token both sides carry is an exchange (#5131) |
| spelling | "re-sign" / "resign", "co-op" / "coop" | one word, two spellings — the hyphen is the meaning |
| modal | "we may ship friday" / "we can ship friday" | a modal is an operator, not a value |
| one-sided | "The deploy failed for Alice" / "The deploy failed" | a broadening (#5080) |
| scope | "the cache is not the problem, the lock is" / its mirror | the negator moved |
| condition | "we ship if …" / "we ship unless …" | a condition is not a value |
| language | "the deploy failed" / "der deploy ist fehlgeschlagen" | a language difference |
| unrelated | "the gym is open at 6" / "the yoga studio opens at 7" | no shared frame |

## 4. End to end: the decision reaches the closure

`tests/test_14198_value_slot.py::test_a_negation_with_no_declaration_closes_the_older_claim`
runs two captures through `tools/longmem_eval/ingest_v2.ingest_haystack_v2` on a
throwaway embedded graph with a model that declares **no operator at all** (no
`NAND`, no `supersedes` ref). doc-01 asserts "the reserve retention window is 30
days", doc-05 asserts "… is **not** 30 days".

```text
supersessions_written == 1
older:  status=outdated  valid_from=2026-02-03  valid_to=2026-03-05  expired_at stamped
newer:  retrievable, valid_to open
"what is true now"  -> only the newer claim
"what did we believe before" -> the older claim, through  CORRECTS (chain [newer, older])
```

Before this change that run wrote `supersessions_written == 0` and left both
claims live — the exact state the issue measures.

## 5. Mutation attribution (acceptance 5)

Each row was applied to `tortoise/extractor_v2.py`, run, and reverted
(`tests/test_14198_value_slot.py`, `-x --tb=no`):

| mutation | reddened row | observed |
|---|---|---|
| delete the subject-slot guard | `…[Alice approved the plan-Bob approved the plan]` | that pair becomes UPDATE |
| delete the exchange exclusivity check | `…[we shipped 3 crates to 2 stores-…3 stores to 2 crates]` | becomes UPDATE |
| delete the `_MODAL_OPERATORS` check | `…[we may ship friday-we can ship friday]` | becomes UPDATE |
| delete the `_canon_token` spelling guard | `…[we re-sign the contract-we resign the contract]` | becomes UPDATE |
| delete the polarity arm | `…[negation-the reserve is 30 days-…is not 30 days]` | back to ADD |
| drop the `identity - explains` subtraction | same negation row | back to ADD |
| drop the forced `value_differs` | same negation row | back to ADD |

## 6. What this PR does NOT prove, stated rather than implied

1. **No live re-ingest.** Acceptance 3 of the issue asks for the real-entity
   detection rate (5/5) to be re-measured against the deployed build. That needs
   a hosted tenant and a $0.5-2.5-minute-per-pair extraction run; this lane ran
   offline, so **no number is claimed** rather than a stale one reused.
2. **The bare-count MISS is not fixed here** (see §1) — it is not the ladder.
3. **The doc-01/doc-05 decision pair stays two rivals**, by design: a changed
   subject is not a value (asserted in the negatives). That pair needs the
   emitter/prompt side, as the issue's residual 1 says. ⛔ **The guard is narrower
   than "a changed subject": it compares the FIRST content token**, so a
   multi-word subject whose HEAD changes — "the regional **manager** approved the
   pricing plan" against "the regional **director** approved the pricing plan" —
   is still read as a value slot, because the first content token (`regional`) is
   shared. Measured at this head, and filed as tortoise#15720: closing it needs a
   subject/predicate boundary the lexical read does not have (no POS data here),
   and the wrong direction to guess in is a false block. Same limit produces the
   time-bound pair "Alice ate breakfast" / "Alice ate dinner", which is two true
   facts and reads as one slot; both are residuals of a LEXICAL same-slot read.
   ⛔ **And the contiguity rule is a PROXY for "one slot", so it narrows the class
   without closing it**: two ADJACENT but distinct slots differ in a run of ≤
   `_VALUE_SLOT_MAX_TOKENS` tokens, so "the pipeline runs staging nightly" /
   "the pipeline runs production weekly" still reads as one substitution and
   closes a claim that is still true (differing indices are adjacent, `[2, 3]`).
   Every shape this PR's own positives and the probe exercise differs in exactly
   ONE content token, so bounding the run to one would close it — at the cost of
   refusing a genuine multi-token value change, which is a false block. That
   trade-off is a decision, not a fix: filed under tortoise#15720 with the
   reproduction rather than guessed at here.
4. **A lower-cased name in a non-subject slot** is not caught: `_proper_nouns`
   reads capitalisation, so "owned by alice" / "owned by bob" would read as a
   value swap. A capitalised spelling is refused, and both that refusal and the
   pronoun refusal are now WITNESSED in `NOT_A_VALUE_SLOT` (#15678 review: each
   guard could be deleted with the whole suite green before).
