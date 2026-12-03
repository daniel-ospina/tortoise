# #14853 / #14721 — the SEARCH door stops serving a replaced claim above its successor

**P0.** `#14721`'s objective is door-unqualified: *"retrieval must return the current answer and must
say the earlier one was superseded"*, and scope item 2 is *"a superseded claim must not outrank the
claim that superseded it"*. The shipped constraint (`ranking._superseded_below_successor`, PR #14737)
reached `recall(mode="state")` only; the door the defect was **reported on** —
`search_knowledge(mode="hybrid")` → `_tortoise_fts_query` — applied nothing. That remainder is
`#14853`, and this is its fix.

| | |
|---|---|
| Lane | `fix/14721-search-door` |
| Graph | `xv14721_search_door` on this lane's own private FalkorDB (`fdb-lane-f9c6ac1d9f`, `127.0.0.1:16392`) |
| Corpus | `docs/evidence/14592-operating-model-validation/corpus/corpus.json` — the committed corpus, unchanged |
| Writes | `TortoiseSDK.mine_knowledge_from_session` (ingest) + `TortoiseSDK.supersede_knowledge` (the replacement) |
| Reads | `TortoiseSDK.search_knowledge` — the product door (see §2 for why not an MCP tool) |

---

## 1. Before a line was written

```text
tools/who-is-on.sh 14721 --repo .   → ANSWER: nobody (only a MERGED leftover branch)
tools/who-is-on.sh 14853 --repo .   → ANSWER: nobody
gh pr list --search 14721 --state all → #14737 MERGED, #14794 MERGED; no open PR
```

Siblings consumed, not re-done: `#14198`/PR #14794 (a declared contradiction closes the older
claim's interval — it gives this fix a population that distinguishes current from history), `#14737`
(the constraint itself).

## 2. The door, and the one place this probe is not MCP

On this tree `tortoise_search` (the MCP tool) does not accept `include_retracted`, so the
complete/historical view has **no MCP binding**; its SDK door is `search_knowledge(...,
include_retracted=True)`, which is the very method the MCP tools map onto. The probe therefore uses
the SDK door directly — no Cypher, no store handle, no private search function. The current view is
read through the same method with the default.

## 3. Reproduction — before, on the committed corpus

`run_ingest.py` (5/5 documents ok; deepseek-v4-flash extraction) then `record.py`, which recorded
both rival pairs through `supersede_knowledge`:

```text
decision    pt_f0a2b965…  → pt_9a75c361…   (invalidated: true, edges_transferred: 3)
certificate pt_e917d7b2…  → pt_b44d1713…   (invalidated: true, edges_transferred: 3)
```

`probe_door.py --label before` → `out/before.json`. Complete view, `limit=8`:

```text
"Does ColdPath hold a validated cold-chain certificate?"
  1 [superseded] ColdPath Logistics supports the choice … and holds a validated
                 cold-chain certificate                          <- doc-01, REPLACED
  2 [live]       Our wholesale licence forbids subcontracting …
  3 [live]       Two of ColdPath's vehicles could not show a validated cold-chain
                 certificate …                                    <- doc-05, its successor

"Who is our delivery partner and why?"
  1 [superseded] We choose ColdPath Logistics as our delivery partner   <- REPLACED
  2 [live]       We revert to NordicFreight …                           <- its successor
```

On `order_by="graph"` the **certificate** pair violates too (stale@1, successor@3 — same as the
fused page); the **decision** pair's graph-ordered read was already correctly ordered before the fix
(`out/before.json` → `decision.reads.complete_view_graph_order`: `stale_rank 2, successor_rank 1`),
so the graph branch's pre-fix defect is evidenced by ONE corpus case, not two. It needed the fix
anyway — the branch returns from `GraphRanker` and shares no ordering with the fused page.

**The current view violates nothing** — and the mechanism is the STATUS vocabulary, not the interval:
with `include_terminal=False` this read passes `excluded_statuses=None`, which the legs resolve to
`live._terminal_excluded` (terminal status words, the legacy `outdated` flag, the #14796 position
axis). The replaced claim is excluded because `supersede_knowledge` wrote `outdated`/`status` on it —
this read never consults `validTo` (`#14198`'s interval close is what the OTHER surfaces read). So the
defect lives wherever a replaced row is *served*: this complete view, a raw/imported row the status
vocabulary never marked terminal, and the ask lane's `include_terminal=True`.

## 4. The fix — the smallest change, and why this mechanism

The SHIPPED pairwise constraint (`ranking._superseded_below_successor`, `#14737`), applied on the
**served page** at every serving return of the search door, plus the gaps door's page:

| file / site | what gained the constraint |
|---|---|
| `tortoise/sdk.py` `_tortoise_fts_query` — `order_by="graph"` return | the `GraphRanker` page |
| `tortoise/sdk.py` `_tortoise_fts_query` — default tail (`relevance`, `confidence`) | the fused page |
| `tortoise/sdk.py` `_tortoise_fts_query` — snapshot + TF-IDF degraded returns | those two pages (`_decorate_fallback_hits` writes the carrier there) |
| `tortoise/sdk.py` `_recall_gaps` served page | live on the `query=` arm; inert on `kind=` (no carrier — §7) |

Diff size: `tortoise/sdk.py` **89 added / 9 removed**, `tortoise/ranking.py` **43 added / 12 removed**
(docstring only — no code change in the ranker). The rest of the diff is the new test file and this
bundle.

* **Not a new mechanism.** The rule is `#14737`'s, already reviewed and measured: a row whose
  `superseded_by` names another row in the result set is placed below it, nothing else moves. Using
  it means one definition of "the invariant" across every door, instead of a second rule that can
  drift.
* **Not a score nudge.** Relevance does not fall when a claim is refuted — that is the whole defect
  — so no score can express "replaced".
* **Not a global "ended sorts last" tier.** Measured and rejected on `#14721`: it pushes the replaced
  claim out of the page, which breaks the historical read (§2.0: the record is the truth).
* **Not recency.** A recency boost "fixes" this corpus and demotes every older claim that is still
  true — a heuristic about documents, not a rule about claims.
* **Applied on the served page, with no `page_limit`, for `_recall_state`'s reason:** a successor not
  in the list is not served either, so this can only reorder rows already in the page. It cannot drag
  the replaced claim out of the page behind a successor the caller never receives.

## 5. After — the same probes, same graph, same rows

```text
"Does ColdPath hold a validated cold-chain certificate?"
  1 [live]       Our wholesale licence forbids subcontracting …
  2 [live]       Two of ColdPath's vehicles could not show a validated cold-chain  <- SUCCESSOR
  3 [superseded] ColdPath Logistics supports the choice … and holds a validated    <- REPLACED
                 cold-chain certificate
                 superseded_by: {id: pt_b44d1713…,
                                 content_snippet: "Two of ColdPath's vehicles could not show…",
                                 created_at: 2026-12-03T15:19:55.461091+00:00,
                                 superseded_at: 2026-12-03T15:19:55.461091+00:00,
                                 source: "doc-05"}

"Who is our delivery partner and why?"
  1 [live]       We revert to NordicFreight …                                     <- SUCCESSOR
  2 [superseded] We choose ColdPath Logistics as our delivery partner             <- REPLACED
                 superseded_by: {id: pt_9a75c361…, content_snippet: "We revert to NordicFreight…",
                                 created_at: 2026-12-03T15:19:55.589750+00:00,
                                 superseded_at: 2026-12-03T15:19:55.589750+00:00,
                                 source: "doc-05"}
```

`order_by="graph"` produces the same order for the certificate pair; for the decision pair it was
already correct before the fix. The **current view is byte-identical before and after**
(`out/before.json` vs `out/after.json`) — no replaced row is on it, so no pair moves.

Labelling (scope item 3) needed no change: the carrier the door already emits carries **what / when /
from which source**, and it survives the reorder. AX `#10183` holds — the stale row is served,
declared, and never silently corrected.

## 6. Tests

`tests/test_14853_search_door.py` — **14 passed**, embedded FalkorDB, no docker needed.

| test | pins |
|---|---|
| `test_the_replaced_claim_never_outranks_its_successor_on_the_search_door[decision/certificate]` | the invariant, on the page the default and graph branches both return |
| `test_the_superseded_row_carries_what_replaced_it_and_when[...]` | the label (id / snippet / when) survives the reorder |
| `test_the_premise_the_fixture_reproduces_the_corpus_shape[...]` | **negative control** — with the constraint monkeypatched to identity the replaced claim LEADS |
| `test_the_current_view_is_byte_identical_with_the_constraint_on_or_off` | the plain read is untouched (same page read twice) |
| `test_the_graph_ordered_branch_orders_too` | the `GraphRanker` return is a second order-owner on the same door |
| `test_the_gaps_door_orders_its_query_scope_page` | `recall_gaps(query=…)`; its own PREMISE asserts the gaps score wanted the replaced claim first (1.0 vs 0.0), so the served order is the constraint's doing |
| `test_the_confidence_ordered_page_orders_to_currency_not_belief` | `order_by="confidence"`: a replaced claim carrying 0.9 sits below an absent-belief successor — the deliberate inversion of the #11702 belief tier, now pinned rather than discovered |
| `test_a_replaced_claim_whose_successor_is_not_served_keeps_its_rank` | the page-edge rule: a one-row page is not re-filled from outside |
| `test_the_snapshot_fallback_tier_orders_its_page_too` | the SNAPSHOT degraded tier — forced (`degradation_chain` → `{}` + `TORTOISE_BM25_LEXICAL=0`), with the tier ASSERTED from the leg trace (`reason == "tfidf_snapshot"`) before any ordering claim |
| `test_the_snapshot_fallback_tier_would_fail_without_the_constraint` | **negative control for that tier** — the same forced read with the constraint monkeypatched to identity leads with the replaced claim |
| `test_the_legacy_fallback_tier_orders_its_page_too` | the LEGACY degraded tier (`get_or_build` → None), tier asserted from the trace (`reason == "tfidf_legacy"`) |

⛔ The two tier tests exist because the whole-change mutation check did NOT cover those call sites:
with BOTH degraded-tier `_order_served_page` calls removed the suite stayed GREEN (measured in review
round 5). Each site now has its own discriminating test — mutating the snapshot call alone reddens
`test_the_snapshot_fallback_tier_orders_its_page_too` (1 failed, 13 passed), mutating the legacy call
alone reddens `test_the_legacy_fallback_tier_orders_its_page_too` (1 failed, 13 passed), and both
together redden exactly those two.

**Mutation check** (the whole `sdk.py` change reverted to `origin/main`, tests re-run): **7 red** —
both invariant params, the graph branch, the gaps arm, the confidence arm, and BOTH degraded tiers (a
whole-file revert takes those two call sites with it). The other 7 are green by design: the label
(both params), the two premise controls, the untouched current read, the page-edge control, and the
degraded tier's own negative control (it asserts the UNCONSTRAINED read, so it is supposed to hold
either way).
Per-site rows above show each call site is discriminated on its own.

### The file was collected GREEN while executing nothing — caught by CI, fixed here

`test-slow (a)` red'd (`test_markers.py::test_module_level_embedded_only_modules_are_carve_out`,
1 failed / 667 passed): this file carries a module-level `pytestmark = pytest.mark.embedded_only`,
so on any URI-set leg pytest **skips every test in it**, and it was registered on `core` only —
absent from `config/ci-surfaces.yml` `carve_out:` and from
`tests/_embedded.py::TEST_NO_REDIRECT_STEMS`. A full selection therefore **collected the file and
reported it green without running one case**: the 14 passes above were produced by the embedded
carve-out command, never by the shard that claimed to cover it. That is a fail-open, not a
formality — the same class #4047 fixed for the two #3845 fork guards.

Registered in all three homes (the third is `tests/test_markers.py::test_no_redirect_stems_registry_exact`,
the pin that red'd). The exemption is load-bearing for BOTH reasons: every case builds a
`TortoiseSDK(<tmpdir>/test.db)` path store, so a URI-set lane would skip the module **and** rewrite
the path, and the served order would come from a graph this file never seeded (an explicit
`db_path` alone does not win — the #9209 finding).

⛔ The `carve_out:` addition re-packs the fast pool, so the `fast_shards` header block's quoted
`--emit-push-matrix` was re-derived rather than carried: **six shards at 791.7 s (a, d, f, i, j, l)
and six at 791.8 s (b, c, e, g, h, k)**, watchdog 27 m at headroom 2.05 (1620 / 791.8).
`test_ci_selection.py` **511 passed** (it grades that block against the live emission).

The `certificate` fixture does NOT use doc-05's full refutation, and the module docstring says so:
that sentence repeats *"validated cold-chain certificate"* twice and, in a graph holding ONLY the
pair, wins the lexical leg on its own (measured: successor 3.4498 vs stale 2.6177 — the premise
reds). The corpus's version of that pair needs doc-02's licence rows competing with the stale claim,
which `out/before.json` measures. The fixture reproduces the SHAPE (measured raw order: stale 4.1015
vs successor 0.4388), not the wording.

⛔ The gaps arm has NO corpus measurement here: on the #14592 graph neither member of either pair
reaches the gaps page at all (read at `limit=50` and `200`, `min_load=0`, `include_superseded=True`:
26 rows, neither id present — the gaps score is `load/(1+support)`, which is not relevance). Its
evidence is the unit test and its own premise assertion, and that is stated rather than dressed up.

Neighbouring suites, all green: `test_14721_superseded_never_outranks` + `test_recall_state` +
`test_ranking` + `test_search_engine` + this file (113 passed, 14 skipped); `test_mcp_server`
(71 passed, 30 skipped on the pre-final tree); `tools/surface_manifest.py check` OK; `ruff check`
clean.

## 7. What this does NOT cover — declared, not claimed

The inventory now lives in `_superseded_below_successor`'s own docstring, because that is the file a
lane reads before wiring a new door. What it says, and why:

1. **`recall_gaps`'s `kind=` (population-scan) arm.** Its pool rows are five-key raw node dicts
   (`{id, content, point_kind, status, entity_type}`) with no `superseded_by`. The call site is
   already there (the page is shared with the `query=` arm, which IS live); what is missing is the
   carrier — a per-page epistemic read on that path, i.e. a cost decision.
2. **`_suggest_entry_points`.** It builds `{id, name, kind, confidence}` rows, dropping the carrier
   at construction.
3. **`entity_type="object"` rows.** Their carrier is the successor's NAME string — the supersede
   door takes an ID as its argument but **stores the successor's name** (`_supersede_entity`,
   `sdk.py:26034-26036`) — and the constraint requires a dict `id`, so it is inert there until a
   name→row resolution exists.
4. **`search_knowledge(mode="full_text")` and `mode="tag"`.** Raw `properties(p)` rows — no
   carrier dict at all, so those pages serve a `status: superseded` row with no superseded label
   (the labelling half of `#14721`'s scope item 3 is unanswered there).
5. **The `ended_scope` and `_commitment_scope` served pages inside `_tortoise_fts_query`**
   (`sdk.py:47618`, `sdk.py:47677` — the `#13557` routing arms). Inert on today's data for the same
   reason as (1): the ended page's carrier is `successorId`/`allSuccessorIds`/`successorName`
   (`ended.py:267-269`), not a `superseded_by` dict, and `commitments.py` carries none. But the
   ended page orders `ORDER BY <ended_at coalesce> DESC` (`ended.py:205`), and under DESC the
   largest-key row is served FIRST — so an importer-written chain whose replaced record ended AFTER
   its successor serves the replaced row above the successor. (Replaced ended BEFORE its successor
   is already served correctly.) Live only for that chain; it needs the carrier, not a call.

`GraphRanker.rerank` as reached **through this door** is covered — the graph branch (and the
`order_by="confidence"` tail) apply the constraint to the page they return. Its other caller is (2).

All five remain tracked on `#14853`; this PR closes the door `#14721` was measured on and states its
inventory, so "every replaced claim sits below its successor" cannot be read as a door-independent
guarantee — which is what the previous wording invited.

## 8. Known cost, and what was NOT verified

The pass is the shipped one (`#14737`), applied to a page instead of a pool. Its placement loop
re-indexes the list per moved row, so it is **O(n²)** on a page of `n` rows. Measured on this tree
(`_superseded_below_successor` directly, synthetic pages): **n=1 000 / 250 pairs → 0.04 s**;
**n=10 000 / 2 500 pairs → 3.93 s**; **n=10 000 / 50 pairs → 0.08 s**; **n=10 000 with a 9 999-link
chain → 17.14 s**. `limit` is caller-supplied up to 10 000 on this door, so the last two shapes are
reachable — a supersession-heavy complete-view page can approach or exceed the 10 s wait bound
`#3834` pins. This is a PRE-EXISTING property of the shipped function (`_recall_state` passes a pool
of up to `3×limit` to it), newly reachable from a second door. It is NOT fixed here — filed as `#15076` with the same table
rather than widened into this P0.

Not verified:

* **A hosted/HTTP read.** Every measurement here is the SDK door on a private FalkorDB. The MCP
  transport does not expose the complete view for `tortoise_search` on this tree, so the HTTP arm was
  not exercised.
* **A production graph.** The corpus is 5 documents; no larger graph was measured for the cost of the
  added pass. It is O(n²) pure Python on the SERVED page (≤ `limit` rows, default 10) with no graph
  round trip — but that is an argument, not a measurement.
* **`#14198`'s extractor channel.** The replacement had to be recorded by hand
  (`record.py` → `supersede_knowledge`) because the extractor's supersede channel still does not fire
  on this corpus. That gap is `#14198`'s and is unchanged by this PR.
