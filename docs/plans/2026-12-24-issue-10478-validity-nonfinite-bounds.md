---
title: "Non-finite and out-of-span numeric validity bounds (#10478)"
type: engineering
domain: product
doc_status: live
subjects.team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: "#10478, validity bounds, END_UNKNOWN, retrieval"
created: 2026-12-24
---
<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/10478#issuecomment-8015305399 -->
<!-- plan-review: cycles=3, status=clean, version=2.3.0 -->

# #10478 — non-finite and out-of-span numeric validity bounds must name no instant

## Decision (one paragraph)

Fix the root cause in the shared measure rather than in `is_stale_entry`: bound the numeric
"names an instant" predicate to the authored epoch-seconds span
`validity._EPOCH_SECONDS_SANE_MIN.._EPOCH_SECONDS_SANE_MAX` (1900-01-01..2100-01-01), implemented
as an overflow-safe comparison (no `float()` on arbitrary-precision ints). Apply that one rule in
`validity._names_an_instant`, `retrieval._bounds_an_instant`, and
`search_engine._created_sort_key`. This **does** cover the START/precision half (not only `nan`/
`inf`): `nan`, `inf`, `-inf`, and out-of-span finite numbers (e.g. `1719792000000`, `10**20`,
`10**400`) all read as naming no instant. The ordering measure returns its existing unparseable
bucket `(1, str(value))` for those values, so `end_state` becomes `END_UNKNOWN`,
`effective_precision` becomes `None`, `is_stale_entry` reads a present end as ended via its
existing `END_UNKNOWN` clause, and the renderer's pre-existing span rule is now matched by every
surface. `10**400` remains `OverflowError`-safe because chained int comparisons never convert to
`float()`. Write-door consequence declared: a non-finite/out-of-span numeric `validTo` is now
REFUSED by `read_caller_end` through a numeric-specific refusal arm (not the generic ISO/dmy
message), while an in-span numeric end is still accepted; a numeric out-of-span `validFrom`
keeps the #6140 warn-only reading via `sdk._warn_unorderable_caller_bound`, and
`commit_schema.validate_validity_window` skips inversion comparisons when either bound is
unorderable (#5360), exactly as it already does for an unparseable string bound.
`#11735` (dashed/compact offset `+00:99` normalization) is deliberately untouched.

## Confirmed problem

`tortoise/validity.py:230-231` short-circuits every `int`/`float` to "names an instant"; so do
`tortoise/retrieval.py:1800-1801` and `tortoise/search_engine.py:6746-6747` (returns `(0, nan)`
/ `(0, inf)`). A `nan`/`inf` end reports `END_KNOWN` (dated) while its key cannot order, so
`is_stale_entry` returns `False` (still current) — a fail-open; out-of-span numbers also claim
`"day"` precision and year-56468 ordering while `_display_bound` refuses to date them. Confidence:
high (measured table on the issue, current code matches).

## Alternatives considered

1. **Non-finite floats only (Option A)** — reject only `math.isnan`/`isinf` in the numeric branch,
   keep out-of-span finite numerics orderable/`END_KNOWN`/"day". Smaller diff but leaves the
   precision/marker divergence that the issue's owner comment explicitly asks this repair to
   decide (`1719792000000` renders `[valid]` beside precision `"day"`).
2. **Bound the numeric short-circuit to the authored epoch-seconds span (Option B, chosen)** —
   one rule shared by state, precision, renderer gate, and ordering measure; closes both the
   `nan`/`inf` fail-open and the out-of-span precision residual; still overflow-safe by exact
   comparison. Falsifier: any legitimate out-of-span numeric fixture in the suite — test run
   confirms none, or we fall back to Option A.
3. **Special-case inside `is_stale_entry`** — rejected: the issue states the divergence is in the
   measure and forbids a special case there; also leaves state/precision disagreeing.

## Complexity + domains

`complexity:simple` / `task`-scoped product bug in validity semantics; code domain; pure helper
change plus test reconciliation. No new public surface.

## Integration Surface Map

| Surface | Layer | What changes |
|---|---|---|
| `validity._names_an_instant` → `effective_precision`, `end_state`, `window_read_fields`, `read_caller_end`, `sdk._warn_unorderable_caller_bound` | pure/unit + read projection + write door | numeric out-of-span/non-finite now no instant; `validTo` refused with numeric-specific copy; `validFrom` still warn-only (#6140) |
| `search_engine._created_sort_key` → `commit_schema.validate_validity_window`, `time_aware.is_stale_entry`, `sdk._covers`/`get_historical_knowledge`, ranking/recency sorts | pure/unit + read/write guards | numeric out-of-span/non-finite → `(1, str)` unparseable bucket |
| `retrieval._bounds_an_instant` → `_validity_marker` | renderer (hand-built dicts + wire) | parity with the other two predicates |
| existing test pins in `tests/test_2350_validity_precision.py` | unit | reconcile the two `#9741`/`#9730` pins and the #10478 measurement block |

## Wiring

| Call site / consumer | Change | Why |
|---|---|---|
| `tortoise/validity.py::_names_an_instant` | numeric branch delegates to shared span check | root state/precision predicate |
| `tortoise/validity.py::read_caller_end` | explicit numeric refusal arm for non-finite/out-of-span numbers with numeric-correct repair copy | write door must refuse a `validTo` that names no instant, instead of a generic ISO/dmy refusal |
| `tortoise/search_engine.py::_created_sort_key` | numeric branch checks the same span; returns `(1, str(value))` otherwise | ordering measure agrees; fixes `is_stale_entry` fail-open without special case |
| `tortoise/retrieval.py::_bounds_an_instant` | numeric branch delegates to same span check | renderer gate matches precision/state |
| `tortoise/retrieval.py::_bounds_an_instant` docstring | remove now-false out-of-span residual claim | executable docs must match behaviour |
| `tests/test_2350_validity_precision.py` | update `10**400`/millis/#10478 pins; assert nan/inf/-inf/out-of-span/10**400 behaviour and `read_caller_end` numeric refusal/acceptance | pin fixed contract, keep overflow proof, prove numeric refusal arm |
| `tests/test_validity_windows.py::test_an_unorderable_valid_from_warns_at_the_write_boundary` | add out-of-span numeric `validFrom` case (stored, not refused, exactly one warning) | prove the #6140 warn-only consequence on the write door |
| `tortoise/retrieval.py` docstrings/comments (incl. `_validity_marker`, `_bounds_an_instant`) and test docstrings citing the #10478 residual | sweep claims that are no longer true after the fix | executable/annotation docs must not describe a closed divergence as live |
| `docs/plans/2026-12-24-issue-10478-validity-nonfinite-bounds.md` | this plan | reviewed artifact |

## Implementation steps

1. Add an overflow-safe numeric-in-authored-span predicate in `tortoise/validity.py` and use it in
   `_names_an_instant`; add an explicit numeric refusal arm in `read_caller_end` for non-finite/
   out-of-span numbers (copy names the authored epoch-seconds span); update docstrings
   (`10**400` still no raise).
2. Reuse that helper in `tortoise/search_engine.py::_created_sort_key` (already imports from
   `.validity` at top) so non-finite/out-of-span numerics return unparseable `(1, str(value))`.
3. Reuse it in `tortoise/retrieval.py::_bounds_an_instant`, keeping the falsey-string behavior
   and numeric epoch-0 truth; update its docstring.
4. Reconcile `tests/test_2350_validity_precision.py`:
   - `effective_precision(10**400, None) is None` (no raise), `effective_precision(10**400, "year") is None` (the declared token also cannot summon an instant; update lines 178-182), `(0/False)` still `"day"`;
   - parity test moves `10**400` to the false group and adds `nan/inf/-inf/1719792000000/10**20`,
     plus asserts `_created_sort_key` does not raise and buckets them `1`;
   - millis test asserts precision `None` and `_created_sort_key(millis)[0] == 1` (residual closed),
     and its stale `[1] != [1]` / "reads it as seconds" comment is updated;
   - ranking-surface test updated: all unstatable spellings are `END_UNKNOWN` and
     `is_stale_entry` is `True`, marker renders `end unknown`, WITH an in-span numeric positive
     (`end_state(1735689600, None) == END_KNOWN`, `is_stale_entry` on dated past end True) so the
     END_KNOWN/END_UNKNOWN contrast stays exercised;
   - write-door assertions: `read_caller_end` refuses `nan`/`inf`/`1719792000000`/`10**400`,
     asserting the generic `"no date could be recovered from it"` ISO/dmy fault text is ABSENT and
     the numeric fault phrase (non-finite / authored epoch-seconds span) is PRESENT (so deleting
     the numeric arm reddens the test), and still accepts in-span numeric ends (`0`, `1735689600`);
   - extend `test_an_unorderable_valid_from_warns_at_the_write_boundary` (in
     `tests/test_validity_windows.py`) with an out-of-span numeric `validFrom` (`1719792000000`,
     `4102444801` — both inside FalkorDB's 64-bit numeric range; `10**20` is unit-tested): stored,
     not refused, and exactly one "no instant" warning per write;
   - sweep `validity.py`/`retrieval.py`/`search_engine.py`/`sdk.py` docstrings/comments and test
     docstrings that still describe the #10478 divergence as live or numeric keys as always
     `(0, float)`.
5. Run targeted suites (`test_2350_validity_precision.py`, `test_validity_windows.py`,
   `test_time_aware_2520.py`, `test_11646_producer_date_shape.py`, `test_3982_date_only_utc.py`),
   then any affected guards; capture evidence with `worktree_report.py`.

### Review Scope Contract

**Class:** code

**Risk surface** — what this change can break, each with the check that would catch it:

- R1 non-finite (`nan`/`inf`/`-inf`) or out-of-span numeric bounds still certify an instant in
  state/precision/renderer → caught by updated `tests/test_2350_validity_precision.py` assertions
  across `end_state`, `effective_precision`, `_bounds_an_instant`, `_validity_marker`.
- R2 ordering measure still returns an unorderable/absurd numeric key so `is_stale_entry` reads a
  present un-datable end as current → caught by updated ranking-surface test asserting
  `is_stale_entry(...) is True` and `_created_sort_key(v)[0] == 1` for every unstatable value.
- R3 huge ints (`10**400`) raise `OverflowError` on read paths → caught by assertions that
  `_names_an_instant`/`_bounds_an_instant`/`effective_precision`/`_created_sort_key` return
  False/None/bucket-1 without raising.
- R4 in-span numeric instants (`0`, `False`, `1735689600`) regress → caught by existing epoch-zero
  and numeric-start tests plus parity test positives.
- R5 string-date parsing changes accidentally absorb `#11735` (+00:99 normalization) → caught by
  leaving string branches untouched and running `tests/test_11646_producer_date_shape.py`.
- R6 write-door consequence: `read_caller_end` refuses a non-finite/out-of-span numeric `validTo`
  with numeric-correct copy (generic ISO/dmy fault ABSENT, numeric fault PRESENT), still accepts
  in-span numeric ends; an out-of-span numeric `validFrom` is STORED with exactly one "names no
  instant" warning; `validate_validity_window`'s unorderable-bound skip is unchanged in kind →
  caught by new `read_caller_end` assertions in `tests/test_2350_validity_precision.py`, the
  extended `test_an_unorderable_valid_from_warns_at_the_write_boundary` in
  `tests/test_validity_windows.py`, and existing guard tests.

**Threat classes** (gate-enforcement only) — `(not adversarial)`.
**Out of scope — must NOT be raised** (note, file, do not chase):

- pre-existing defects outside the diff · style/prose preference with no behaviour change
- architectures the plan did not propose · incidental test/fixture shape
- `#11735` dashed/compact offset normalization and any `tortoise/extractor_v2.py` change

**Acceptance:** every `R<n>` has its named evidence, and no open item remains on the declared
surface.

## Rounds

**Rounds:** 3 (verifiers: 1 per round, class: code) — round 1 raised a write-door P2; round 2 raised the validFrom-warning/falsifiable-copy gap and two P3s; round 3 returned `NO ISSUES FOUND`.
