<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/14853#issuecomment-7397613624 (`<!-- research: v1 -->`) -->
<!-- plan-review: cycles=4, status=capped, version=2.3.0 -->
<!-- ⛔ CAPPED EXIT, NOT CLEAN: 4 rounds, 1 verifier each, standard tier's cap = 3 (round 4 is
     `plan-review`'s own capped-exit recovery round). Round 4 returned 4 P2 bookkeeping findings
     (scope sentence, the strip's exact form, an evidence name, a count) — all applied, none a
     design defect, and NO fresh clean verdict was obtained. BUILD proceeds on the disposition
     recorded on #15076 in this same lane: PROVE executes every check the findings named, so the
     residual is prose accuracy, not untested behaviour. `NO ISSUES FOUND` was returned at no point. -->

# #14853 — the two carrier-less claim doors (`_recall_gaps(kind=)`, `_suggest_entry_points`)

**Issue:** `daniel-ospina/tortoise#14853` (the `#14721` remainder) · **Tier:** standard · **Base:** `origin/main` @ `1889697e750`

## 1. Confirmed problem (measured, not read)

`ranking._superseded_below_successor` has **six** wired call sites
(`sdk.py:48312, 48392, 49999, 50122, 51427, 51877`), all live per their own tests. Two things are
still true on `origin/main`:

- **one call site is inert on one of its arms** — `_recall_gaps`'s shared page: the `query=` arm's
  pool comes from `_tortoise_fts_query` and carries the carrier (LIVE), the `kind=` arm's pool rows
  are five-key dicts (`sdk.py:51846-51852`) and carry nothing (INERT);
- **the two `_suggest_entry_points` arms have no call at all** (`grep` the function body
  `45641-45744`: no `_superseded_below_successor` import) — they need the carrier **and** the call.

Measured on the embedded lane against the CURRENT tree (`/tmp/repro14853/probe.py`, output pasted in
the plan comment) — replaced claim at **index 0**, its successor at index 1, at every door:

| door | how the replacement is recorded | carrier on the served replaced row | verdict |
|---|---|---|---|
| `_recall_gaps(kind=…, include_superseded=True)` | `supersede_knowledge` | none — attached by this change | **violation** |
| `_suggest_entry_points` substring arm | `supersede_knowledge` | none — attached by this change | **violation** |
| `_suggest_entry_points` fallback arm | **raw `CREATE (succ)-[:CORRECTS]->(stale)` only** (see below) | present on the FTS row, **dropped** at `sdk.py:45734-45735` | **violation** |

⛔ **Not a violation, and it was nearly "fixed" — `tortoise_suggest_entry_points`' fast path**
(`mcp_server.py:5046-5072`) calls `_tortoise_fts_query`, which already applies the constraint to its
own served page (`sdk.py:50122-50123`; the graph arm at `49999-50000`). Measured on this tree with the
raw-direction fixture: that call returns `['SUCC', 'STALE']` — the fast path's list comprehension
re-labels the rows and preserves the order. Round 3 caught this plan asserting a change with no
defect behind it (and a test that could not red); the MCP tool's only reachable violation is its
**fallback** (`mcp_server.py:5075-5076` → `_suggest_entry_points`), which the SDK lane below covers.

⛔ **Two fixture facts that are load-bearing, and were both corrected in review.**

1. **Edge direction.** `supersede_knowledge` writes `CORRECTS` **successor → predecessor**
   (`sdk.py:27912-27915`: `MATCH (a:Point {id:$new_id}), (b:Point {id:$old_id}) MERGE (a)-[:CORRECTS]->(b)`),
   so the replaced row's carrier arrives as an **incoming** edge. The first probe cut wrote the
   inverse and therefore measured a row with no incoming edge at all.
2. **Door 2b cannot be recorded through the door.** `supersede_knowledge` marks the replaced row
   terminal (`sdk.py:27901-27911`: `status='superseded'`, `n.outdated`, `n.validTo`) *before* it
   writes the edge, and the fallback arm's retrieval leg excludes terminal rows — so a
   door-recorded pair yields a ONE-row page and a vacuous ordering test. The fallback's reachable
   shape is the **raw/imported** row the suite's own docstring names
   (`tests/test_14853_search_door.py:30-34`, the carrier read at `sdk.py:45840-45861`): a `CORRECTS` edge with no
   terminal status word. §7.4 therefore writes the edge directly **and says so**; the violation is
   unchanged (replaced @0, successor @1) and the carrier premise is asserted.

The substring arm is the sharpest: its Cypher (`sdk.py:45660-45661`) has **no status filter**, and
its score is match density (`sdk.py:45691`), so a *shorter* replaced claim — a tighter match — leads
on the CURRENT view as well: a refuted claim served as the resolved entity.
`explore_connections` (`sdk.py:31717-31721`) asks for `limit=1`, so the pair can never be in its page
and this change does **not** fix its seed resolution (declared out of scope, §8).

**Falsifier** (carried from the research block): if no door could serve both rows on one page the
tests below would be unfalsifiable; measured — all three do (and the MCP fast path, which already
holds the invariant, is the control that shows the difference).

**Confidence:** high (premise and violation both measured; two fixture corrections re-measured).

## 2. Alternatives considered

1. **Widen the population scan** (`_recall_gaps` kind= pool, the suggest substring Cypher) to carry
   the carrier. Rejected: the pool is up to `max(limit*3, 50)` and for the population scan is the
   whole kind, while the carrier is needed only for the **served page** (≤ limit); and `_query()`'s
   node dicts carry the raw prop, which for points is not the id-valued carrier (that comes from the
   `CORRECTS` edge).
2. **Re-resolve inside the constraint** (give `_superseded_below_successor` a graph handle).
   Rejected: it is a pure list function that `StateRanker` calls with no projection; a graph
   dependency would make every caller pay and put I/O inside a ranking pass.
3. **Serve the carrier as a new public key** on `_suggest_entry_points` / MCP rows. Rejected:
   `tortoise_suggest_entry_points`' documented response contract is `{id,name,kind,confidence}`
   (`mcp_server.py:5067-5068` "does not carry the state"), and adding a key is an owner-facing
   surface change with no need here — the defect is **order**, not disclosure.
4. **Chosen:** one batched read at the served page, via the ONE existing producer
   (`search_engine.fetch_point_epistemic_state`, already imported at `sdk.py:49751`), on exactly the
   arms that lack the carrier; the FTS-backed arms get it free from the row they already hold.
   On the **`_suggest_entry_points` lanes only**, the carrier is used **for the ordering only** and is
   removed again before the rows are returned, so that lane's four-key row contract cannot change.
   On `_recall_gaps` the carrier is **kept**: the `query=` arm already serves it today (the
   `SearchResult` shape, present-only — `search_engine.py:2201-2202`), so gaining it on the `kind=` arm
   is in-contract and stripping it there would REMOVE a served key from an arm declared unchanged.

## 3. Complexity + domains

`code` · standard (two SDK functions, additive plumbing; the MCP fast path is a measured control and
is NOT touched, no schema/migration/re-index) · domains: retrieval + tests.

## 4. Integration Surface Map

| surface | layer | test |
|---|---|---|
| `_recall_gaps(kind=)` ordering + carrier | embedded SDK door | `tests/test_14853_search_door.py` |
| `_recall_gaps(query=)` — must be **unchanged** | embedded SDK door (existing case) | same file |
| `_suggest_entry_points` substring arm | embedded SDK door | same file |
| `_suggest_entry_points` fallback arm | embedded SDK door (raw-direction `CORRECTS` fixture) | same file |
| `_suggest_entry_points` `graph_ranker` arm (order survives the rerank) | embedded SDK door + stub ranker | same file |
| per-arm producer call count (R1) | unit (wrapper around `search_engine.fetch_point_epistemic_state`) | same file |
| `tortoise_suggest_entry_points` MCP **fast path** (`mcp_server.py:5046-5072`) | **no change — inherits `_tortoise_fts_query`'s served-page constraint** (`sdk.py:50122-50123`) | guarded by the entry-point key-set pin; **not** a discriminator for this diff |
| `tortoise_suggest_entry_points` MCP **fallback** (`:5075-5076`) | inherits the SDK lane | same file (key-set pin) |
| `explore_connections` seed | **unchanged** — `limit=1` puts the pair out of page reach | not tested here (declared, §8) |

## 5. Research

`https://github.com/daniel-ospina/tortoise/issues/14853#issuecomment-7397613624` — decisions it
supports: (a) the carrier comes from its single producer, never a second denormalised copy;
(b) the constraint stays a pure list function; (c) the `:Object`/`:Subject` carrier reaching the
served row is a **NAME string** (`sdk.py:49828-49829` `or pt.get("superseded_by") or None`), which
`ranking.py:937-938` reads as "no successor" — that arm needs a name→id resolver with a uniqueness
rule, a **feature**, declared out of scope.

**Research correction (post-review):** the research comment's object-row sentence ("dies before the
row is built") is FALSE — the name string does reach the served row; the real mechanism is the
name-vs-id mismatch above. The out-of-scope decision is unchanged; its reason is corrected here.

**Second research correction (this PR).** Item (c) above is now HISTORY, and its two cites
pointed at STRANGERS FROM THE START — not "drifted", which would credit them with having been
right once. At the commit that wrote (c) (`d4cb40a92eb`), `sdk.py:49828-49829` was
`continue` / `content, pt_kind = pt["content"], pt["kind"]`, and the quoted
`or pt.get("superseded_by") or None` sat 55 lines away at `49883`; `ranking.py:937-938` was the
`succ_of` build, while the dict read (`isinstance(succ, dict)`) is at `939-940` there. The real
locations were `sdk.py:49883` (now `50035-50036`, the served-row carrier read) and
`ranking.py:939-940` (now `1005`, the dict read). The name→id resolver (c) called "a
**feature**, declared out of scope" is built — the NAME arm at `ranking.py:1004-1008` — and the
subject arm that carries a NAME to the served row is `#15217`'s (`sdk.py:49851-49852`). The scope
call was right for its moment and is superseded by the two merges it named (`#15184`, `#15217`).

## 6. Wiring

| call site | today | this change |
|---|---|---|
| `sdk.py:51877-51878` `_recall_gaps` served page | constraint runs, inert on `kind=` | gains the carrier on the `kind=` arm (kept on the row — see §2.4), so it stops being inert |
| `sdk.py:51796-51823` `_recall_gaps` `query=` arm | LIVE | **unchanged** — the attach is gated to the arm that lacks the carrier |
| `sdk.py:45692` substring row literal | four keys, no carrier, no call | page gains the carrier (internal, stripped) and **the call**, after `[:limit]` |
| `sdk.py:45734-45735` fallback row literal | drops `r["superseded_by"]`, no call | passes it through internally (stripped) and orders after the rerank |
| `sdk.py:45740-45741` `graph_ranker.rerank` | re-sorts by `final_score`, no currency constraint | the ordering runs **after** it (pinned by a stub ranker that re-leads the replaced row) |
| `sdk.py:45743-45744` `_ledger_record` + return | confidence order | ordered page, same four keys |
| `sdk.py:31367` `search_knowledge(mode="entry_points")` | returns the page | inherits the order; no signature change |
| `mcp_server.py:5046-5072` MCP **fast path** | calls `_tortoise_fts_query`, whose served page is already constrained (`sdk.py:50122-50123`) | **unchanged** — measured `['SUCC','STALE']` with the raw-direction fixture |
| `mcp_server.py:5075-5076` MCP fallback | `search_knowledge(mode="entry_points")` | inherits the SDK lane |
| `mcp_server.py:5017-5018` docstring | "in the read's own (relevance) order"; `[{id,name,kind,confidence}]` | order sentence corrected (currency-constrained); the key contract is **unchanged** |
| `sdk.py:31717-31721` `explore_connections` | seed = `hits[0]["id"]` at `limit=1` | **unchanged** — declared, not "fixed" |
| `mcp_server.py:5261-5263` `mode="gaps"` | calls `_recall_gaps` | inherits the order |
| `ranking.py:881-896` door inventory | both doors out of reach | updated: both wired; object / raw `full_text` / `tag` stay out, with reasons |
| `tests/test_14853_search_door.py` (registered `ci-surfaces.yml:3538`, durations row `14195`) | 11 functions / 14 cases (**3** parametrised: `:158`, `:173`, `:194`) | +4 ordering pins, +2 contract pins, +1 degradation pin, +1 per-arm call-count pin (= §7's 8) — **no registration edit** |
| `tests/test_ranking.py:248` | pins that `GraphRanker.rerank` annotates its copies with `graph_ranking` | **must stay green** — it is why the strip is a `pop`, not a rebuild (§7.5) |

## 7. Implementation steps

Each step's test fails without its change (PROVE re-measures every row).

1. **Test-file docstring**: add the two doors (and the MCP fast path) to its measured-defect section.
2. **Door 1** (`_recall_gaps`): on the `kind=` arm only, after the `[:limit]` cut, one
   `fetch_point_epistemic_state(proj.g, [r["id"] for r in ranked])` read of the served page and
   attach `superseded_by` where present — **kept on the returned row** (the `query=` arm already
   serves it; §2.4). The existing `_order_served_page` call does the rest.
   Comment rewritten to say which arm carries what, and why the read is on the page, not the pool.
   *Test:* `test_the_gaps_population_scan_orders_its_page` + premise (the gaps SCORE wants the
   replaced claim first: `stale.score > successor.score`) + carrier premise (`superseded_by["id"]`).
3. **Door 2a**: after `results = results[:limit]` in the substring arm, one read of the page's ids,
   attach internally. *Test:* `test_the_entry_points_substring_arm_orders` (both rows served,
   successor first) + negative control with `_order_served_page` monkeypatched to identity.
4. **Door 2b**: carry `r.get("superseded_by")` internally in the fallback row literal. *Test:*
   `test_the_entry_points_fallback_arm_orders` — the fixture writes
   `CREATE (succ)-[:CORRECTS]->(stale)` **directly** (never through `supersede_knowledge`; the door's
   terminal status would hide the row from the retrieval leg — see §1.2), asserts the substring arm
   matched nothing (arm premise), the replaced row's FTS row carries the carrier (carrier premise),
   then the order.
5. **One ordering call for both `_suggest_entry_points` arms**, placed **after** the
   `graph_ranker.rerank` call and before `_ledger_record`; the carrier is then removed from every
   served row with exactly `row.pop("superseded_by", None)` — **never a rebuild from the four key
   names**, because the `graph_ranker` arm's rows legitimately carry a fifth key today
   (`ranking.py:1644-1645`: `copy = dict(r)` then `copy["graph_ranking"]`, pinned by `tests/test_ranking.py:248`). *Test:*
   `test_the_graph_ranker_arm_cannot_undo_the_order` (stub ranker re-leads the replaced row; the
   final page still has the successor first — reds if the call moves above the rerank).
6. **Contract pins**: `test_the_entry_point_rows_keep_their_exact_key_set` — on the SDK lane and on
   the MCP tool, with the ranker **off**, every served row's keys are exactly
   `{id, name, kind, confidence}` whether or not a replaced pair was on the page (so the ordering
   cannot leak a key into a documented contract); with a `graph_ranker` passed, the expected set is
   `{id, name, kind, confidence, graph_ranking}` (pre-existing, `tests/test_ranking.py:248` stays
   green). The `_recall_gaps` asymmetry is asserted the other way (the `kind=` arm now carries
   `superseded_by`, the `query=` arm is unchanged); plus
   `test_a_successor_outside_the_page_does_not_move_the_replaced_row` (page edge: a
   THREE-row page whose successor is the third row, cut to two, so the pair cannot
   both fit) and its premise test.
7. **Per-arm call count (R1's evidence)**: `test_each_door_reads_the_carrier_once_per_arm` wraps
   `search_engine.fetch_point_epistemic_state` and asserts `_recall_gaps(kind=)` **1**,
   `_recall_gaps(query=)` **1** (unchanged), the suggest substring arm **1**, the suggest fallback arm
   **1** (its rows come from `_tortoise_fts_query`), and **0** on a ONE-row page — where
   `_superseded_below_successor` cannot act (`if n < 2: return ann`) and `explore_connections`
   calls this door at `limit=1` (measured at 33 % of that call's wall time before the gate was
   added). It also asserts every recorded read is `<= limit` ids **against the limit that call was
   given** — and its last leg is the discriminating one: the gaps pool is the whole kind population
   (no LIMIT), so a 4-row pool served at `limit=2` must read exactly **2** ids. Measured: reading the
   POOL instead of the served page reds it (and was green before that leg existed). This is the test
   that reds if a page is read twice (attaching on BOTH gaps arms takes `query=` to 2) or if the read
   moves above the pool cut.
8. **Degradation is not silent** (R4): on the arms that read the carrier, a non-empty page whose map
   comes back **empty** is the producer's failure answer (`search_engine.py:8123-8126` swallows and
   returns a partial/empty map) — the door logs a warning and leaves the order untouched, the
   `#8487` rule the sibling consumer states at `sdk.py:49959-49972`. *Test:*
   `test_an_unreadable_carrier_map_is_loud_and_changes_nothing` (producer monkeypatched to `{}`: page
   served unchanged **and** the warning fires).
9. **Prose close-out**: `ranking.py` inventory; `mcp_server.py:5017-5018` order sentence.
   The `mcp_server.py` sentence landed with the two bare claim doors (`#15159`, merge
   `594e2056f8b6`). The inventory's
   SUBJECT bullet — the one that said a Subject has "no carrier to resolve" and cited
   `sdk.py:49746-49752` (a Point provenance block, not the subject branch) — was falsified
   as soon as the subject arm was decorated, so it is rewritten in the past tense with the
   real location (`sdk.py:49827-49853`) in the PR that decorates that arm (`#15217`).

## 8. Acceptance

### Review Scope Contract

**Class:** code

**Risk surface** — what this change can break, each with the check that would catch it:

- **R1 — a new read on a hot path, or the same read twice.** → the per-arm count test (§7.7),
  baseline → target: `_recall_gaps(kind=)` 0 → **1**; `_recall_gaps(query=)` 1 → **1**; suggest
  substring arm 0 → **1**; suggest fallback arm 1 → **1**; and **0** on a ONE-row page, where the
  constraint cannot act and `explore_connections` calls this door at `limit=1`. The same pin asserts
  every recorded read is `<= limit` ids. No wall-clock leg: the counts bound the I/O, and a timing
  bound on a shared box is flaky rather than discriminating.
- **R2 — the constraint HIDES the replaced claim instead of reordering it.** → every ordering test
  asserts both ids are still **served** plus an index relation, never presence alone; the page-edge
  pin fails if a row is dragged out of the page. Door 2b's page is two rows by construction (§7.4).
- **R3 — the ordering leaks a carrier key into a documented row contract, or removes one from a door
  that already serves it.** → the exact-key-set pin (§7.6) on the SDK + MCP lanes, and the
  `_recall_gaps` asymmetry asserted the other way: the `kind=` arm gains `superseded_by` (in
  `SearchResult` contract, present-only) while the `query=` arm stays byte-identical.
- **R4 — the carrier read fails and the door claims absence.** → a non-empty page with an empty map
  is **loud** (warning) and leaves the order untouched (§7.8); a missing id is "no successor"
  (fail-open) but never a silent claim that nothing was superseded.
- **R5 — the constraint runs before the page cut, or before the `graph_ranker` rerank, so a later
  pass undoes it.** → every call site is after its `[:limit]`; the page-edge pin reds if moved above
  the cut (measured: moving the cut BELOW the constraint reds it, and the page-edge fixture is a
  three-row page cut to two so the pair cannot both fit), the stub-ranker pin if moved above the
  rerank — and the fallback arm's own confidence
  re-sort (`sdk.py:45736`) runs **inside** the fallback block, i.e. **UPSTREAM** of the ordering call,
  which is exactly why the call must sit after `graph_ranker.rerank` (`:45740-45741`).
- **R6 — the doors diverge from the six already-wired ones** (a second carrier shape, a second
  exclusion rule). → the carrier premise in §7.2/§7.4 asserts `superseded_by["id"] == successor id`,
  the AX-style shape `#15079` / `#10183` pinned on the search door
  (`tests/test_14853_search_door.py:174-191`: "AX (#10183): a stale result must SAY it was
  superseded" → `label.get("id") == n`).

**Out of scope — must NOT be raised** (note, file, do not chase):

- the `entity_type="object"` name→id resolver (the name carrier is ontology §4.2/§4.3 by design;
  needs a uniqueness rule → a feature, stays on #14853);
- `explore_connections`' stale seed at `limit=1` (population, not order);
- `mode="full_text"` / `mode="tag"` raw-property rows (no carrier by construction);
- #15076's placement cost (landed);
- the substring arm's absent *status* filter — this change reorders, it does not re-populate;
- the fallback arm inheriting `_tortoise_fts_query`'s untraced carrier read (pre-existing, not
  worsened; the producer logs its own failure);
- pre-existing defects outside the diff; prose/style preference with no behaviour change.

**Acceptance:** every `R<n>` has its named evidence, and no open item remains on the declared surface.

**Rounds:** 4 (verifiers: 1 per round, class: code) — **capped, not clean**; see the header marker.
