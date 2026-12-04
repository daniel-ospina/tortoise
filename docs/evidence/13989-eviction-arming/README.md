---
title: "#13989 — arming the projection eviction: what would happen, measured"
type: evidence
domain: platform
doc_status: final
created: 2026-12-03
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph
aboutObjects: "#13989, `tools/projection_eviction_shadow.py`, `tools/test_lane.py`, projection eviction, `measurement.json`"
---

# #13989 — arming the projection eviction: what would happen, measured

**Verdict: NOT ARMED.** This directory is the evidence. It was produced on a
lane-local FalkorDB (`tools/test_lane.py`) — never production, never `live-v5` —
by `tools/projection_eviction_shadow.py`, whose output is
[`measurement.json`](measurement.json) next to this file.

Reproduce:

```bash
uri="$(uv run python tools/test_lane.py uri)" || exit 1   # start a lane container
eval "$uri"            # exports TORTOISE_TEST_DOCKER_PORT = THIS lane's port
# ⛔ NAME THE PORT. `test_lane.py` publishes the lane's container on the first FREE
# port in 16390–16499, so it is almost never 16393 — a run that leaves `--port`
# unset measures whatever answers on the default. ⛔ `--execute` on a port NOTHING
# named (`$TORTOISE_TEST_DOCKER_PORT` unset and no `--port`) is a usage REFUSAL
# (exit 2) rather than a reset, because that default is a guess and it DELETEs and
# rebuilds the graph it is pointed at — a sibling lane's container can be behind
# it. The refusal is pinned by
# `tests/test_13989_eviction_arming.py::test_execute_on_a_GUESSED_port_is_refused`;
# a READ-ONLY run on the default is still allowed, and every report now carries the
# `port` and `port_source` (`flag`/`env`/`fallback`) it actually dialled.
# $TORTOISE_TEST_DOCKER_PORT is the port the line above just started for you.
# ⛔ the exact inputs that produced measurement.json — `--growth-points` is what
# makes stage B's 4 MB understatement: it is the bytes the graph gains between
# the sweep and the refusal.
uv run python tools/projection_eviction_shadow.py \
    --host 127.0.0.1 --port "$TORTOISE_TEST_DOCKER_PORT" \
    --graph sha13989a --org team-13989 --cap-mb 20 --retired-mb 45 \
    --points 8000 --hubs 200 --sources 40 \
    --execute --shed-mb 6 --growth-points 1200 --out /tmp/shadow.json
uv run python tools/test_lane.py down
```

The fixture is 8,240 nodes on a real graph (8,000 `:Point`, 200 `:Object`,
40 `:Source`), a synthetic usage fold, and a **fake record transport** behind the
**real** record read (`record_serve.read_node`) — see *Limits* below.

## A — the seam works, but only through one of the two handles

| handle passed to `make_room` | result |
|---|---|
| `proj.g` (`_GuardedGraph`) | **29 MB → 23 MB**, 2,000 nodes removed, `ok: true`; the coldest 200 ranked keys are **all gone** and **200 / 200 still return from the record** |
| `FalkorProjection` | **1,000 unresolvable per pass, 0 removed** — a permanent silent no-op. ⛔ The arm runs `execute: false` (a DRY RUN), so nothing was deleted and its `freed_mb: 0.0` is a dry run's non-measurement, not a figure; an earlier revision of this cell published that as “0 bytes freed”, which is the one thing the arm cannot produce |

`FalkorProjection.query` is `(cypher, **params)`; the eviction executor issues
`query(statement, params)` (`cache_evictor._delete_nodes`) and the policy's
resolver does the same. The test suite never saw this because its fakes accept
the two-positional call. This is the **#15087 P1-2 class again** — a fake that
accepts a signature the real object refuses — which is why
`tests/test_13989_eviction_arming.py` pins both handles against a real
`FalkorProjection`.

**Non-vacuity is also measured, not asserted — but ⛔ NOT by the JSON in this
directory, and the difference matters.** The recorded run's arm reported
`0 node(s) removed` with the node still resident, which is the answer "held back"
— except that the arm passed the **`FalkorProjection`** handle, not `proj.g`, so
the policy's resolver raised `TypeError` against `query(cypher, **params)` and the
executor's own cause was **`unresolvable (no id could be read)`**, not "the record
cannot serve it". `0 removed` from the handle is not evidence about the record
probe, and the artifact recorded only `report.reason` ("still over target after
the pass bound") which names neither cause. The arm now runs on the same handle
the real pass uses and publishes `cause` / `errors` — plus `presented` /
`considered`, the candidate set the policy was given and its own count of it — and
the handle alone was not the last defect: the arm also handed the executor the
**full** fold, so `select(batch=1)` picked `rank(folded)[0]`, which the same
`--execute` run had just deleted (this arm is armed only once the sweep has run).
The resolver returned `None` again, so a real run reported `still_resident: true`
with `cause: unresolvable` — the answer the arm exists to RULE OUT, arrived at
by the SELECTION rather than by the handle. The arm now hands the executor a
fold carrying **only** the key whose record row it dropped, which is the policy's
only positive-selection input (`select` is a cold-first slice of `rank(folded)`),
and `tests/test_13989_eviction_arming.py` pins **both** answers — `record-held` on
the real post-sweep flow
(`test_the_non_vacuity_arm_AFTER_a_REAL_sweep_blames_the_RECORD_gate`) and
`unresolvable` on `proj` — so the field cannot be a constant. The non-vacuity
conclusion therefore rests on those tests, not on this run.

⚠️ **The handle-level guard does NOT refuse today** (`#9124` part 2), so the delete
through `proj.g` is COUNTED AND LOGGED, not refused. The arming switch is
`tortoise/projection/__init__.py:4665` `_HANDLE_GUARD_ENFORCES: bool = False`, read
by BOTH statement doors (`:21113` at `proj.db.select_graph(...)`, `:6502` at
`proj.g`): while it is `False` an undeclared write is recorded and allowed, and it
`raise`s `DirectCacheWriteRefused` (`:4602`) once armed. ⛔ **Do not grep for that
name to find its state — read it, or read the census.** Round 12 concluded it was
"DEFINED NOWHERE" from `grep -rn '_HANDLE_GUARD_ENFORCES *='`, which matches
nothing **in `tortoise/`** because the declaration carries a `: bool` annotation
between the name and the `=` (`_HANDLE_GUARD_ENFORCES: bool = False`) — the
PATTERN was wrong, not the constant. ⚠️ The match COUNT is deliberately not typed
here (review round 19, and CORRECTED in the review of its rebase): the command
also matches test monkeypatches and a `True` assignment in a test helper, so any
count rots on the next edit. ⛔ This README's own paragraph is **not** one of the
matches, and an earlier cut of this sentence claimed it was: the quotation carries
the `*` LITERALLY, so the regex cannot match the line that quotes it (the quoted
name is followed by a space and then a `*`, never by a run of spaces ending in
`=`). What matters is whether any match ASSIGNS `True` outside a test, and there is
none. The census is
`tortoise/projection/__init__.py:4741` `undeclared_handle_writes()` — the map that
today records each violation instead of refusing it. An undeclared `DETACH DELETE`
at `proj.g` is that violation: the eviction executor writes the cache directly with
no declared lane. So an arm-shaped fix must hold a handle the guard can SEE (not a
raw second client, which it is blind to) **and declare a lane**. The LANE is what
authorises the write, and ⛔ routing through `proj.db.select_graph(...)` is not the
fix: that is the same door (`:5316`), `:5319` raises on it, and the guard's own
refusal text names `select_graph` as a FORBIDDEN spelling. ⛔ **And not by copying
`tools/cache_evict.py`, which this paragraph cited until round 11: that file never
opens a projection — it resolves a URI (`_endpoint`) and builds a RAW client
(`_connection()` in `tools/cache_eviction_census.py:228-232`, returning
`db.select_graph(...)`), so it has no `proj` and no `.db`.** The `proj.db` handle
is the one the tool above carries; a second raw client is not the same route and
would sidestep the projection's own bounded client.

## B — the re-read is blind, and the cheap refresh is fail-open

A **truthful 6 MB eviction** happened and the gate's arithmetic was asked again:

| arm | figure the gate was handed | outcome |
|---|---|---|
| today's reader (ledger gauge) | **70 MB** (the gauge recorded before the pass) | **refused** — 6 MB freed, write still denied |
| subtract-the-delta refresh | 64 MB, against a true org figure of **68 MB** | understates by **4 MB** — exactly the bytes the graph gained between the sweep and the refusal |

⛔ **WHAT THAT TABLE MEASURES, exactly — read the column head, not the prose that
used to sit here.** Both arms **REPLACE**
`tortoise.metering.get_graph_storage_reading` with a fixed gauge
(`unittest.mock.patch`, `stage_b_reread`) and re-run `enforce_allowances`. So
"the gate's own meter still reads 70 MB" was never a reading of a live meter: a
real gauge is written only by a backup sweep, and no lane-local run can produce
one. What is measured is the gate's **arithmetic on a given figure**: at THIS
input **both arms are refused** — 70 MB and 64 MB against a 30 MB stop — so the
arm shows no admission contrast at all, and the 64-vs-68 gap is the fail-open
error a delta refresh would introduce *if* it were the figure handed to a gate
that would otherwise admit. ⛔ **An earlier revision of this paragraph claimed the
gate "would accept a delta-refreshed one", which its own `delta_refresh.admitted:
false` contradicts** (review round 3); the tool now COMPOSES the sentence from the
arms' own outcomes into `B_reread.mechanism`, so the JSON cannot carry that claim
while the data refuses it — and a test pins the two against each other in both
directions (an all-refuse input and one where the delta arm genuinely admits).

The gauge (`_graph_storage_mb` → `metering.get_graph_storage_reading`) is written
only by the backup sweep, so a truthful eviction is invisible to it. The obvious
cheap fix — record `gauge − freed` — measures the delta on the **live** graph
while the gauge was measured at **sweep** time, so bytes the graph gained in
between are subtracted from a figure that never included them. Understating a
cap input is the fail-open direction, and it is the error
`combine_graph_storage_readings` refuses to make ("recording the survivors' sum
would silently understate the very cap input this exists to supply").

## C — the units disagree, and the production shape is the bad case

`#13989` measured the owner's org at **393 MB** with a retired graph holding
**142 MB** of it. The fixture mirrors that shape at lane scale:

| | MB |
|---|---|
| live graph | 23 |
| retired graph (counted in the org's figure) | 45 |
| **org sum** | **68** |
| cap / hard stop | 20 / 30 |
| org excess over the cap | **48** |
| org excess over the stop | **38** |

Both excesses are **larger than the whole live graph** (48 vs 23, and 38 vs 23),
so `shed_target_mb` returns `None` **against either target**. That distinction is
reported on purpose: the gate admits only while `used < refuse_at`, so a pass
that reached the cap would also clear the stop, while a pass that could clear
only the stop admits the write the owner cares about without leaving headroom.
Here *neither* is reachable — the pass deletes everything the executor allows and
still refuses. That is the policy's entire cost with none of its benefit, on a
write door.

The arithmetic is now a function rather than a hope:
`projection_eviction.shed_target_mb(graph_mb, org_used_mb, org_target_mb)` — the
graph's target is *its own size minus the org's excess*, with the refusal case
above as an explicit `None`.

## D — a default deployment has no usage signal at all

| deployment | ranked keys | what a pass would do |
|---|---|---|
| defaults — measured, not assumed: `read_ledger.enabled()` **False**, `usage_signal.enabled()` **False**, `read_ledger.fold()` **0 rows** | **0** | "no evictable candidates left" — frees nothing |
| instrumented (fixture fold) | 8,240 | 7,997 never-read ranked first; **200 would be deleted in one pass, 0 unresolvable** |

**Arming the seam on a deployment that never wrote a ledger cannot free a single
byte.** The writer of `read_ledger` runs only behind its flag — but ⛔ **the flag
gates the WRITER, not the READER** (review round 14, P2-2): `read_ledger.fold()`
never consults `enabled()`, it reads whatever `ledger_path()` resolves and returns
empty only when that FILE does not exist. So the claim this table supports is
narrower than "a default deployment is inert", and the difference is a risk this
evidence must state rather than absorb:

* on a deployment where **nothing ever wrote** the ledger — the flag off AND no
  file — there is no candidate pool, so arming frees nothing. That is what this
  run measured: `read_ledger.fold()` **0 rows**, with no ledger file on the box.
* and on a deployment that HOLDS a ledger file — a self-hosted instance, or a box
  that ran with the flag on before it was turned off — arming is **NOT** inert: the
  pool is that file, and the policy would evict against an input
  (`SEARCH-ARCHITECTURE.md` §7) that is not sanctioned. Measured as a
    counter-example: with the flag unset and one stock line in the file,
    `fold()` returns the row and `rank()` returns a candidate.

The gate proof is the predicates themselves, not a hand-built empty fold: the tool
reads `read_ledger.enabled()`, `usage_signal.enabled()` and the real
`read_ledger.fold()` at the moment of measurement, and records all three beside
the count. (The first cut of this table asserted `rank(LedgerFold()) == []`, which
is a tautology that passes with both flags ON — the review's P1 — and a later cut
attributed the empty pool to the FLAG, which is the misreading this note corrects;
`tests/test_13989_eviction_arming.py::
test_a_default_deployment_ranks_NOTHING_so_arming_frees_nothing` now drives both
halves.)

## E — and the sanctioned signal is not a drop-in

`docs/architecture/SEARCH-ARCHITECTURE.md` §7 and `STORAGE-ARCHITECTURE.md`
§17.4.6 are explicit: `read_ledger` is **not a product input** — *"it would be a
violation if any product decision read it"* — and §7 names
`tortoise/usage_signal.py` as the artifact that replaces it. The shipped policy
ranks from `read_ledger.fold`.

Substituting the sanctioned signal is not a one-line change, and this is the
measurement of why:

| | count |
|---|---|
| pool | 8,240 |
| coordinates `usage_signal.coldest_first()` will order | **243** |
| coordinates it has **no opinion** about (`unserved_keys`) | **7,997** |

`coldest_first` returns **served** coordinates only, and refuses to fold the
never-served mass in — correctly, because "unserved" is *no opinion*, not *cold*,
and treating it as cold is creation recency by the back door. But the current
policy ranks exactly that mass first (7,997 of 8,240). So the signal substitution
changes the *population* the policy can consider, not just its ordering: it needs
its own policy decision (and `TORTOISE_USAGE_SIGNAL` on, collecting real serves)
before an arm can be justified.

## Limits — stated rather than hidden

* **No production measurement.** The hosted credential on this box is rejected
  (`tortoise mcp-status` → `auth-rejected`) and there is no control-plane
  credential (`fly`, `supabase`, service-role key all absent) — the same blocker
  PR #15087 reported. Nothing was read from, or deleted in, production.
* **No Postgres on this box.** "Still readable from the record" is proven through
  the **real record read path** (`record_serve.read_node` — the same
  `SELECT * FROM public.<table>` the hosted door issues) over a dict-backed
  transport, not against a live database.
* **The usage distribution is a fixture.** `#13103` owns measuring the real one;
  this run measures what the policy does with a given distribution, which is the
  question arming needs answered.
* **`measurement.json` is an EARLIER run's output and is not re-cut here.** No
  TOTAL count is typed here — the list is the number, which is this file's own rule
  and the reason the counts below kept rotting. The differences come in two kinds,
  and the first kind is the four that touch a figure THIS FILE QUOTES; every one is
  a name or a shape, never a measured figure: `C_units.per_graph_target_at_stop_mb`
  was renamed to
  `per_graph_target_at_stop_boundary_mb` (the figure it always was — one that lands
  the org exactly ON the stop **whenever the org is over it**, which the gate
  refuses there; ⛔ it is NOT always a refusing figure — an org strictly UNDER the
  stop has no excess to shed, so the boundary is the graph's whole size and
  `admits_at_stop_boundary` is `true` (⚠️ **and an org exactly ON the stop is NOT
  that case: `used < refuse_at` is strict, so it is refused with or without a
  pass — measured at `stage_c_units(20.0, cap_mb=20.0, retired_mb=10.0)`, boundary
  20.0 and `admits_at_stop_boundary` `false`**), which
  `tests/test_13989_eviction_arming.py::
  test_the_stop_arm_publishes_a_BOUNDARY_and_the_boundary_does_not_admit` pins);
  `B_reread` now carries
  `mechanism`; `evidence.checked` was renamed `checked_record_rows` and a
  `searched_ranked_candidates` denominator was added (the old pair were the same
  number by construction, so "checked 200 / evicted 200" implied a population that
  was never searched); and a stage that could not read the meter now publishes
  `null` plus `unmeasured`/`could_not_measure` instead of a `0 MB` figure. The
  second kind are fields the tool emits that the artifact never quoted at all — they
  are the list below, and a reader diffing the file will see them as absent rather
  than changed. All are `null`/absent in this run, so nothing measured is missing;
  regenerating the file needs a fresh lane container and would rewrite every figure
  in it, which is not this fix's call to make.
  **⛔ THE EMITTED FIELDS THE ARTIFACT PREDATES ARE LISTED BELOW — and NO TOTAL
  COUNT IS TYPED HERE**, because the total was wrong twice: it said "five" over a
  list of six (round 6), then "twelve" over fourteen (round 7), and it went stale
  again the moment round 9 added `execute` and split `evicted` in two. This is the
  file's own rule applied to itself — a typed total rots, the list is the number —
  so a reader who runs the command above and diffs against `measurement.json`
  reads the list. (A bullet's own per-arm count — "seven fields" — is a count of
  NAMES IT NAMES on the next line, which is checkable against itself; the total is
  not, which is why only the total is banned.)
  Every entry is a field the recorded run PREDATES, not a figure this run lost, and
  each bullet names the fields it contributes:
  * **`non_vacuity` on the graph-handle arm — seven fields:** `cause` and `errors`
    (the arm now names WHY it removed nothing, instead of a bare
    `0 node(s) removed`. ⛔ THE VALUES ARE NOT ENUMERATED AS A COUNT HERE (this
    file's own rule), but THE PRODUCERS ARE, because this vocabulary is not one
    function's: `_held_cause` supplies `removed` / `record-held` /
    `unresolvable` / `pinned` / `leased` / `unknown`, read out of the executor's
    own verdict line; `_non_vacuity_cause` supplies `record-unreadable` when the
    probe RAISED — the one value `record_probe_errors` below exists to make
    distinguishable from `record-held`, so a list that omits it would name the two
    causes a reader is here to tell apart; `_coldest_still_resident` supplies
    `no-cold-resident-candidate` / `no-resident-candidate` when no SELECTABLE
    resident key exists at all, which is a different fact from a record gate that
    withheld one; and `stage_a_seam`'s shared else-branch supplies
    `no-evicted-candidate` (an `--execute` run whose main pass deleted nothing) or
    `not-run-read-only`. An earlier cut said the whole vocabulary was
    `_held_cause`'s plus `record-unreadable`, which omitted the last five values —
    and the sentence's own next clause already named one of the omissions. ⛔
    `not-run-read-only` IS NOT THIS ARM'S ALONE: ANY
    `stage_a_seam` call made without `execute` publishes it from the shared
    else-branch, so it is ALWAYS the projection-handle arm's (that arm is invoked
    with `execute=False` unconditionally) and it is the GRAPH-handle arm's too on a
    read-only run, where the arm was reached and had nothing to do. Read it as "the
    non-vacuity arm did not run", never as "this is the projection handle" — an
    earlier cut of this sentence said it "cannot come from this one", which the
    file's own tests refute), `held` (now the
    EXECUTOR's own withheld count read out of its verdict line, not
    `still_resident` as an integer) and `removed`, `presented` / `considered`
    (the candidate set the policy was handed and its own count of it, so a reader
    can see the arm selected the key whose record row it dropped), and
    `record_probe_errors` (the probe's OWN raised errors, or `null` — so a broken
    record transport cannot publish as `record-held`, which is the answer the
    non-vacuity arm exists to rule out);
  * **`non_vacuity` on the projection-handle arm — one field:** `cause`, which is
    `not-run-read-only` there;
  * **`C_units` — two fields:** `org_after_at_stop_boundary_mb` and
    `admits_at_stop_boundary` (the org figure the boundary target lands on, and
    whether it is admitted — the boundary is not a target, because
    `used >= refuse_at` refuses);
  * **top level — six fields:** `host` (which box produced the artifact — without
    it an artifact from ANOTHER BOX was indistinguishable from ours, round 15),
    `execute` (the discriminator the `graph_reset`
    bullet below tells you to read `graph_reset` beside — it did not exist at the
    top level until round 9), `nodes_planned` (0 without `--execute`) and
    `graph_reset` (whether the run STARTED from an empty graph — `true` on a fresh
    run even when the named graph did not exist, since there was nothing to
    delete), which separate what the fixture was ASKED to create from what the
    graph holds; plus `port` and `port_source` (`flag` / `env` / `fallback`), the
    port this run actually dialled and HOW it was known — `fallback` is the tool's
    built-in guess, and it can only appear on a read-only run because `--execute`
    on it is REFUSED (exit 2). ⛔ `graph_reset` does NOT distinguish a read-only run from a
    failed reset: it is `false` whenever `--execute` was absent **as well as**
    when a delete was refused on a graph that exists — read it beside the
    report's top-level `execute`, never on its own;
  * **`evidence` — ONE RENAME, and the fields that replace it** (rounds 9, 13, 17
    and 19): `evicted` is gone (see its own bullet above — `absent_from_graph` and
    `evicted_by_this_run` replace it), so the recorded `evicted` field has no
    successor by that name; and `evicted_by_this_run` carries the EXECUTOR's own
    deletions rather than the bounded probe's count — the sum of
    `evicted_main_pass` (the main pass's `removed`) and `non_vacuity.removed`,
    because the non-vacuity arm runs a SECOND `make_room(dry_run=False)` and its
    deletions belong to the run too — with `evicted_probe_limit` published beside
    them, because a 200-key sample and a 2,000-node sweep are not one figure.
    ⛔ THE RECORDED `evicted` VALUES ARE STATED HERE ONLY BECAUSE THEY ARE IN THE
    ARTIFACT — **200** on the graph-handle arm and **0** on the dry-run arm
    (`A_seam_projection_handle`) — so a reader diffing must not read their absence
    under the new name as their loss. The successor fields' own figures are not
    typed here. An earlier cut of this bullet quoted a `0.0` that appears in
    neither: it was `freed_mb`'s value beside `evicted`'s name, a conflated pair a
    reader following this list's own instruction would catch and distrust. Read the
    field, do not take a number from this sentence;
  * **both seam arms — one field each:** `unmeasured` (always emitted, `null` or
    the map naming WHICH reading failed — `before` / `after` — so `freed_mb:
    null` is a diagnosis rather than a hole);
  * **`E_usage_signal` — one field:** `unresolved_skips` (rows the sanctioned
    signal could not key);
  * **the record-instrument fields (rounds 14-15) — six field paths, and they are
    the ones that separate a BROKEN TRANSPORT from a record that answered no:**
    `A_seam_projection_handle.record_probe_errors`,
    `A_seam_graph_handle.record_probe_errors`,
    `D_shadow.instrumented.record_probe_errors` and
    `D_shadow.default_deployment.record_probe_errors` (which probes never answered),
    plus `evidence.record_read_failures` and `evidence.record_read_errors` (a
    `read_node` that raised, counted and named, and NOT added to
    `missing_from_record`). ⚠️ Before them, a raising reader and a record holding
    nothing produced the same report;
  * **`E_usage_signal` — two more (round 16):** `out_of_contract_rows` and
    `out_of_contract_examples` — served rows whose label the identity contract
    gives no key. They are SKIPPED before the signal sees them, so they can never
    appear in `unresolved_skips`, and dropping them silently shortens
    `served_coordinates` while lengthening `unserved_of_pool` — the gap stage E
    exists to measure.
* **The stop is a BOUNDARY, never a target** (review round 10). `shed_target_mb`
  returns the figure that lands the org exactly ON its target, and the gate admits
  only while `used < refuse_at` — so a caller who passes `refuse_at` as the target
  sheds the graph's coldest nodes and is REFUSED on arrival. The function's own
  docstring said the opposite ("the bare minimum that stops the refusal"), which is
  the sentence a `#13103` implementer reads first; it now says a figure strictly
  below the stop and names the stop as a boundary. This is the same claim rounds 8
  and 9 corrected in this document and in `stage_c_units`, in the one place it was
  still wrong.
* **The read-only promise covers the FIRST QUERY too, not only the OPENER**
  (review round 8). The flag pair below makes `FalkorProjection.__init__`
  write-free, and that was measured at the OPEN — which is not where the next
  `GRAPH.QUERY` happens. `count_nodes` issues one (`MATCH (n) RETURN count(n)`),
  and FalkorDB **creates** a graph on any `GRAPH.QUERY`: measured on an embedded
  store, `GRAPH.LIST` was `[]`, the count returned `[[0]]`, and the list then
  held the name. So a read-only run pointed at a name the store did not hold
  still MINTED it — the same write the pair was introduced to stop, one
  statement later — and a typo, a wrong box or a wrong name left a stray graph
  behind that a later `--execute` run's `reset_graph` reads as "exists". A run
  without `--execute` now asks `GRAPH.LIST` (which does not mint) and **refuses
  with exit 3** when the graph is absent, or when the list cannot be read at all:
  "I could not tell whether it exists" is not a licence to create it. Pinned on a
  real store by `tests/test_13989_eviction_arming.py::
  test_a_read_only_run_does_not_MINT_an_absent_graph`.
* **The read-only promise covers the OPENER too** (review round 5).
  `FalkorProjection.__init__` issues a health-probe `GRAPH.QUERY` — and on a graph
  the store does not hold, the first one CREATES it — plus schema DDL, unless it
  is handed the flag PAIR (`skip_health_check=True, ensure_indexes=False`). Both
  of the tool's constructions omitted `ensure_indexes`, and the first omitted
  `skip_health_check` too, so a run without `--execute` still wrote. Both now
  construct with the pair (`ensure_indexes=args.execute`, so the fixture still
  gets indexed after the reset), pinned on the REAL class by
  `tests/test_13989_eviction_arming.py::
  test_a_read_only_run_opens_the_projection_with_the_flag_PAIR`.
* **A failed meter reading is EXIT 3, not a 0 MB graph.** `GRAPH.MEMORY USAGE`
  failing yields `total_mb=0.0, ok=False` (`graph_storage._failed_reading`), and a
  0.0 divided into a target would hand a mutating pass a target of zero. Every
  reading the report consumes is now `ok`-checked: a failed growth or post-pass
  reading stops the run with exit 3 and no stage runs, and `stage_a_seam`
  publishes `null` `freed_mb` with the failed reading named in `unmeasured`.
  Pinned by three tests that redden on an `ok=False` reading.
* **`GRAPH.MEMORY USAGE` reports whole MB**, so the fixture is sized so the
  figures are not one node's rounding (9 MB is the smallest readable graph here);
  the arithmetic is scale-free but the granularity is not.
