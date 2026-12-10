<!-- research-path: the `<!-- research: v1 -->` comment on daniel-ospina/tortoise#15717 -->
<!-- plan-review: cycles=1, status=clean, version=2.3.0 -->

# 2026-12-10 — #15717: three ways `main` was RED, and the fix for each

## 1. Confirmed problem (evidence, falsifier, confidence)

`main` at `b18c80e0cd` reds three REQUIRED legs, and the attribution is bisected,
not inferred: `af0d7b58e0` (the commit immediately before #15671) → `31 passed`;
`92f2efb952` (#15671) → `3 failed, 28 passed`; `0916465ecf`, `b18c80e0cd`
(current main) → the same three.

Reproduced here at `172fc4b920013` before any edit. ⛔ **NAME THE COMMAND — the two
denominators differ, and an earlier draft of this paragraph mislabelled one as the
other** (corrected at PLAN-VERIFY, round 1). The ISSUE's command names a single
parametrised id, so it collects 2 + 29 cases = 31 items:

```text
# issue's command (three selectors, the eval one a single id)
3 failed, 28 passed
FAILED tests/test_security.py::TestValidateRelType::test_known_rel_types_superset_of_inventory
FAILED tests/test_relationships_bounded.py::test_no_query_loses_its_id_predicate
FAILED tests/test_mcp_surface_eval.py::test_the_tool_answers_what_its_contract_states[tortoise_list_knowledge]
```

The BRIEF's command (and therefore the reproduction run here) names the whole eval
FILE, which adds `test_every_live_tool_has_a_line` = 32 items:

```text
# brief's command (whole eval file) — the run made at this head
$ uv run python tools/test_lane.py run -- \
    tests/test_security.py::TestValidateRelType::test_known_rel_types_superset_of_inventory \
    tests/test_relationships_bounded.py::test_no_query_loses_its_id_predicate \
    "tests/test_mcp_surface_eval.py" -q
3 failed, 29 passed, 1 warning in 46.88s
FAILED tests/test_security.py::TestValidateRelType::test_known_rel_types_superset_of_inventory
FAILED tests/test_relationships_bounded.py::test_no_query_loses_its_id_predicate
FAILED tests/test_mcp_surface_eval.py::test_the_tool_answers_what_its_contract_states[tortoise_list_knowledge]
```

The three failures are NOT one defect in three costumes, and the fix must not
treat them as one. Ranked by consequence:

| leg | what is wrong | class | why it is not cosmetic |
|---|---|---|---|
| 2 | `_about_linked` drops its own `e` predicate | **product defect + false PASS** | the probe exists to remove silence; a dropped predicate makes it report a link *another* event has — the same silence, one door over |
| 1 | a docstring spells a literal `-[:about…` | documentation artefact that reds a real guard | teaches lanes to read past a red on `main` |
| 3 | an eval line pins ordinal `0` | stale assertion | grades the row ORDER, which no contract pins |

**Falsifier.** If any leg were the *test* being wrong rather than the product (or,
for leg 3, the pin), then fixing the product should leave the test failing. Leg 2's
falsifier is sharper: if the `WITH e` barrier were cosmetic, deleting it would keep
the rail green — it does not (measured below, §9).

**Confidence:** 95. The diagnosis came from the issue with per-leg measurements;
each was independently reproduced at this head before any edit.

## 2. Alternatives considered

**Leg 1 — the forged type `about`.**

- (a) add `about` to `KNOWN_REL_TYPES` — **rejected**: `validate_rel_type("about")`
  raises today (`Invalid relationship type: 'about'`, verified in-process), so
  declaring it would tell the replay validator that a type exists that no writer
  mints. The guard is right; the prose is wrong.
- (b) add `decision_readings.py` to the scan's docstring exclusion list
  (the `security.py`/`sdk.py` carve-out) — **rejected**: it silences the guard for
  a whole module to spare one sentence, and the module is new — every future
  docstring edit there would be unscanned.
- (c) **chosen** — rewrite the prose so it does not spell a literal type: name the
  `about*` predicate FAMILY and add a short note saying why the literal must not be
  written here. The inventory stays honest and the reason is legible at the site.

**Leg 2 — the dropped predicate.**

- (a) fold the anchor predicate into the same `MATCH` as the expansion —
  semantically fine, but it rewrites the query's shape and loses the two-clause
  readability the existing style uses.
- (b) **chosen** — the guard's own prescription: a load-bearing `WITH e` between
  the predicate and the re-binding clause. It is the minimal change, it is
  engine-independent (a `WITH` projects `e` and makes the constraint a projection
  boundary rather than a planner-dependent pattern predicate), and it is the shape
  the static rail demands.
- (c) weaken the rail — **rejected** (forbidden: "the fix is to ADD the barrier,
  never to weaken the trigger").

**Leg 3 — the pinned ordinal.**

- (a) re-pin `1` (or whatever the next close yields) — **rejected** by the issue and
  independently confirmed: `_list_sources()` runs `ORDER BY points DESC`, and the
  seeded web source and S10's `decision:` reading source BOTH carry 0 points, so
  their relative order is the engine's choice. The pin was never a contract.
- (b) narrow the CALL with `url=` — **unavailable**: `list_knowledge`'s `source`
  arm dispatches straight to `_list_sources()` and IGNORES `url=` (`sdk.py:33429-33430`).
  Narrowing at the call would silently change nothing and the line would look fixed
  while testing the same unordered list.
- (c) **chosen** — teach the eval's `_lookup` an ordinal-free `?key=value` selector
  and name the row by its IDENTITY: `{"?url=@source@.sourceKind": "web"}`. Keeps the case exercising
  the bare `kind: "source"` collection, keeps identity in the assertion, and makes
  "the row is absent" a FAILURE rather than a silent index-0 fallback.

## 3. Complexity + domains

`unspecified` on the issue → fail-closed **Standard**, `TIER = standard`.
Architecture: low (no schema, no API). Ontology: none (leg 1 *declines* to add a
type). Correctness: medium (leg 2 is a behaviour fix in a merged module).
Test-infra: medium (leg 3 touches the eval harness).

## 4. Integration Surface Map

| Surface | Boundary | Test layer |
|---|---|---|
| `decision_readings._about_linked` ↔ live graph (FalkorDB) | Cypher query semantics | static rail (`test_relationships_bounded.py`) — the behavioural lane (4.20.4) BINDS this shape, so it cannot see the defect |
| `decision_readings` docstring ↔ `tests/test_security.py` inventory scan | text → set membership | unit (`TestValidateRelType`) |
| `evals/mcp-surface/cases.py` ↔ `tests/test_mcp_surface_eval.py` | eval DSL → real MCP transport | unit for the grammar + the eval case over the seeded fixture |
| MCP `tortoise_list_knowledge` ↔ `_list_sources` | tool contract → payload | eval case (unchanged contract; the assertion moves) |

## 5. Verification Plan

Unit + static rail only; no e2e (no UI, no migration, no auth surface).
Commands in §7. Mutation proof required for leg 2 (§9) — it is the one branch the
fix exists to protect.

## 6. Wiring — every call site / consumer of each thing touched

| Touch point | Type | Covered by | Status |
|---|---|---|---|
| `_about_linked` | function (module-private) | `_unlinked_options` → `close_readings(...).unlinked`; `tests/test_15147_close_readings.py` | ✅ |
| `tortoise/decision_readings.py` docstring | text scanned by `tests/test_security.py::test_known_rel_types_superset_of_inventory` | that test | ✅ |
| `_lookup` | test helper | every `expect` path in `evals/mcp-surface/cases.py` (29 lines) | ✅ (all 29 cases re-run) |
| `cases.py` `tortoise_list_knowledge` line | eval row | `test_the_tool_answers_what_its_contract_states[tortoise_list_knowledge]` | ✅ |
| `KNOWN_REL_TYPES` | validator vocabulary | **untouched** — deliberately | ✅ n/a |
| `config/surface-manifest.yml`, `docs/product/canonical-mcp-tools.md` | baseline files | **untouched** — forbidden by the brief | ✅ n/a |

## 7. Implementation steps (each with the test that proves it)

1. **Leg 1** — `tortoise/decision_readings.py` module docstring: name the `about*`
   FAMILY (`aboutPoint`, `aboutObject`, …) instead of a literal `-[:about*` span;
   record why the literal must not appear. Prove: `tests/test_security.py::TestValidateRelType`.
2. **Leg 2** — `_about_linked`: `WITH e` between the anchor `WHERE` and the
   re-binding `MATCH`; document that the barrier is load-bearing. Prove:
   `tests/test_relationships_bounded.py::test_no_query_loses_its_id_predicate`,
   plus the mutation proof (§9).
3. **Leg 3** — `tests/test_mcp_surface_eval.py::_lookup` gains `?key=value`
   (first row whose `key` equals `value`; absent row raises `LookupError`; non-list
   raises `TypeError`), with a unit test; `evals/mcp-surface/cases.py`'s
   `tortoise_list_knowledge` line uses `{"?url=@source@.sourceKind": "web"}`.
   Prove: `tests/test_mcp_surface_eval.py` — all **29** `CASES` + `test_every_live_tool_has_a_line` + the new grammar test = **31 items**.
4. **Full files** — `tests/test_security.py`, `tests/test_relationships_bounded.py`,
   `tests/test_mcp_surface_eval.py`, plus the module's own suite
   `tests/test_15147_close_readings.py`/`test_15147_surface.py`/
   `test_expand_relationships_6976.py` (the `WITH` shape's siblings).

## 8. Rounds

**Rounds:** 1 (verifiers: 1, class: code) at PLAN-VERIFY; the code panel's round 1
(the merge gate's review) amended the selector and is recorded in §10.

## 10. Code panel, round 1 — what it changed

RISK_CLASS `low-medium` (2 reviewers, cap 3): B (correctness & security) and C
(architecture & data). Both raised, **independently, the same P2** — the selector
was fail-closed on an ABSENT key but not on an AMBIGUOUS one (`picked[0]` on a
shared key is the collection's order wearing a selector's clothes) — and C added a
second: `_fill` ran before the path was split, so a selector VALUE could not
contain dots, which forced a proxy key (`sourceKind`) whose uniqueness was the
seed's accident rather than a guarantee.

Both applied (they are on the declared `R3`/`R4` surface, so they are in scope):

- `_lookup` now splits the path FIRST and `_fill`s each segment, so the key can be
  the row's IDENTITY: the case reads `{"?url=@source@.sourceKind": "web"}`.
- a key matching MORE THAN ONE row raises `LookupError` — no `picked[0]`.
- `test_lookup_selector_names_a_row_not_a_position` gained both arms: a
  dotted marker value resolves through `?url=@source@`, and a two-matching-rows
  key raises rather than picking the first.

Nothing else was raised: no P0/P1, no finding on the `WITH e` barrier, the
docstring reword, or the CHANGELOG claim beyond the token C corrected.

### Review Scope Contract

**Class:** code

**Risk surface** — what this change can break, each with the check that catches it:

- R1 `WITH e` changes `_about_linked`'s answer on a healthy graph — it **drops** a link that is there (the over-count arm is INVISIBLE by construction: the probe returns `bool(int(count))`, so extra rows cannot red any assertion) → caught by `tests/test_15147_close_readings.py` (its `unlinked`/`provenance_unlinked` assertions). ⛔ NARROWED at PLAN-VERIFY r1: an earlier draft also named `test_mcp_surface_eval.py[tortoise_list_knowledge]`, which has NO call path to this probe (`_about_linked` is only reached via `close_readings`, and the eval's seeded fixture never calls it) — that citation was wrong and is removed.
- R2 the docstring edit removes a fact the module needs (which edges link a reading to its measured entity) → caught by TWO scanners, which is what makes the hunk mechanically graded: `tests/test_security.py::TestValidateRelType` (literal edge-type inventory) and `tests/test_relationships_bounded.py::test_no_query_loses_its_id_predicate` (its docstring states *"Prose in a docstring IS scanned (it is a string constant)"*, so this rail also walks the prose). ⛔ The FACT-LOSS arm is not test-observable at all — a test cannot tell whether a paragraph still teaches the reader — so it is graded by review, and recorded here as such rather than claimed as covered (PLAN-VERIFY r1).
- R3 the `?key=value` grammar breaks an existing `expect` path (29 cases share `_lookup`) → caught by `test_the_tool_answers_what_its_contract_states` (all 29 lines) + `test_every_live_tool_has_a_line`.
- R4 a selector that silently falls back turns a future payload change into a PASS → caught by `test_lookup_selector_names_a_row_not_a_position` (absent row must raise).
- R5 the fix is cosmetic and the rail only passes because the scanner was weakened → caught by the mutation proof (§9) and by the fact that no scanner/trigger line changed.

**Out of scope — must NOT be raised** (note, file, do not chase):

- pre-existing defects outside the diff · style/prose preference with no behaviour change
- architectures the plan did not propose · incidental test/fixture shape
- `_list_sources()`'s `ORDER BY points DESC` being a poor total order, and `list_knowledge(kind="source")` ignoring `url=` — both real, both OUTSIDE this diff (the second is why alternative (b) for leg 3 is unavailable, not a thing to fix here)

**Acceptance:** every `R<n>` has its named evidence, and no open item remains on the declared surface.

## 9. Mutation proof (PROVE — leg 2's guard is falsified, not asserted)

The rail only counts if it goes RED when the barrier is deleted. Measured at this
head, barrier removed and nothing else changed:

```text
$ python3 -c '...remove `"WITH e "` from _about_linked...'
confirmed: no WITH e in the query

$ uv run python tools/test_lane.py run -- \
    tests/test_relationships_bounded.py::test_no_query_loses_its_id_predicate -q
E   AssertionError: these queries filter a variable and then re-bind it in a following
    clause with no load-bearing `WITH <var>` in between. On the canonical 6.0.1 instance
    the predicate IS dropped and the query returns OTHER points' rows (#6976) — add the
    `WITH <var>` between the predicate and the next clause: decision_readings.py:418 (e)
E   assert not ['decision_readings.py:418 (e)']
1 failed in 13.12s
```

Restored (`WITH e` back at line 419) → `1 passed in 13.07s`. The branch is
load-bearing in the rail's own verdict, so the green is coverage and not a
weakened trigger.
