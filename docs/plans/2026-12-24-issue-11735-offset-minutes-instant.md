---
title: "Reject impossible timezone offsets on dashed and compact date spellings (#11735)"
type: engineering
domain: product
doc_status: live
subjects.team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: "#11735, validity bounds, END_UNKNOWN, date parsing"
created: 2026-12-24
---
<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/11735#issuecomment-8018193823 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->

# #11735 — impossible offset minutes/seconds must name no instant

## Decision (one paragraph)

Reuse `tortoise/calendar_date.py`'s existing offset bounds check (`_match_offset` over
`_OFFSET_RE`) instead of adding a second parser: expose one helper that locates a stated offset in
an ISO-shaped value and answers whether `_match_offset` refuses it. `_created_sort_key` (the
measure behind `validity._names_an_instant`, `end_state` and ordering) calls that helper before any
`datetime.fromisoformat` parse and returns the unparseable bucket `(1, s)` when the stated offset is
impossible (`hours > 23`, `minutes > 59`, `seconds > 59`, e.g. `+00:60`, `+00:99`, `-00:99`,
`+00:00:60`). `calendar_date._string_instant`'s compact date-time arm uses the same helper so
`calendar_datetime` refuses the same values. Valid offsets (`+23:59`, `-23:59`, `Z`, `+05`, etc.)
and every `#11646` union-parity shape keep parsing unchanged; `#11708` (compact/ISO-week date+offset
in `calendar_datetime`) and `tortoise/extractor_v2.py` are untouched.

## Confirmed problem

Measured at the branch head (`2026-12-24`): `_created_sort_key("2023-05-20T02:00:00+00:99")`
returns `(0, 1684542060.0)`, `validity._names_an_instant` returns `True` and `end_state` returns
`END_KNOWN`, while `calendar_datetime` returns `None`; `_created_sort_key("2023-05-20+00:99")`
returns `(0, 1684534860.0)`; and compact `20230520T02:00:00+00:99` is accepted (normalised to
`+01:39`) by BOTH gates. Python's `datetime.fromisoformat` normalises out-of-range offset
minutes/seconds instead of refusing them; the `/` arm and dashed/slash `calendar_datetime` path
already refuse them through `_match_offset`. Confidence: high (measured table and code match).

## Alternatives considered

1. **Validate only in `search_engine._created_sort_key` with a local regex/bounds check** —
   rejected: creates a second offset parser that can drift from `_match_offset` and leaves
   `calendar_date._string_instant`'s compact date-time arm accepting the same value.
2. **Route all dashed/compact spellings through `calendar_datetime`** — rejected: `calendar_datetime`
   deliberately refuses compact date-only + offset (`#11708`), so this would drop valid forms the
   union-parity tests pin; also changes which parser owns the `#3982` naive date-time reading.
3. **Pre-validate stated offsets through one shared helper built on `_match_offset` (chosen)** —
   minimal seam, one offset grammar, keeps every existing valid parse path and fixes both gates on
   dashed and compact spellings.

## Complexity + domains

`complexity:simple` / task-scoped product bug in date parsing and validity state; code domain; no
new MCP/SDK surface, no migration, no UI.

## Integration Surface Map

| Surface | Layer | What changes |
|---|---|---|
| `calendar_date.offset_is_impossible` + `_string_instant` | pure/unit | one shared offset-bounds check; compact date-time arm refuses impossible offset instead of normalising |
| `search_engine._created_sort_key` | pure/unit, validity measure | dashed/compact impossible offset returns `(1, s)` unparseable bucket before `fromisoformat` |
| `validity._names_an_instant` / `end_state` / `commit_schema` ordering | read/write guards | `END_UNKNOWN` and unorderable window verdicts for impossible offsets, matching `/` spellings |
| `retrieval._bounds_an_instant` / `_validity_marker` | read-side renderer | delegates to `_created_sort_key`; impossible-offset bounds now render as unorderable without code change |
| `tests/test_11646_producer_date_shape.py` | unit | replace the pinned divergence with agreement; add boundary tests for minutes/seconds and valid boundaries |

## Wiring

| Call site / consumer | Change | Why |
|---|---|---|
| `tortoise/calendar_date.py::_match_offset` | unchanged | existing authoritative offset bounds check (`hours > 23 or minutes > 59 or seconds > 59`) |
| `tortoise/calendar_date.py` new offset-locator/validator helper | add one helper reusing `_match_offset` | one offset grammar for callers that parse outside `_INSTANT_RE` |
| `tortoise/calendar_date.py::_string_instant` compact date-time arm | refuse when helper reports impossible offset | closes the compact date-time false PASS on the instant-view gate |
| `tortoise/search_engine.py::_created_sort_key` | call helper before `fromisoformat`; return `(1, s)` when impossible | closes dashed/compact ordering/END_STATE false PASS |
| `tests/test_11646_producer_date_shape.py` | update the divergence test, add boundary tests | proves fixed behaviour and guards valid boundaries/union parity |

## Implementation steps

1. Add a helper in `tortoise/calendar_date.py` that extracts the stated offset from ISO-shaped
   date/datetime spellings (dashed, compact, ISO-week, slash, date-only or time-bearing) and answers
   whether `_match_offset` refuses it; reuse `_match_offset`/`_OFFSET_RE` for the bounds check.
2. Call the helper at the top of `_created_sort_key`'s ISO arm so impossible offsets return `(1, s)`;
   call it in `_string_instant`'s compact date-time arm so `calendar_datetime` returns `None`.
3. Update `test_the_dashed_offset_arm_is_delegated_and_that_divergence_is_recorded` to assert
   agreement (both gates refuse dashed and compact impossible offsets; `END_UNKNOWN`), and add
   boundary tests covering `+00:60`, `+00:99`, `-00:60`, `-00:99`, `+00:00:60` refused and
   `+23:59`, `-23:59` accepted across date-only + offset, datetime + offset, and compact + offset,
   plus acceptance assertions on `_created_sort_key` and `calendar_datetime` for the offset-bearing
   union shapes (`2023-05-20T02:00+05`, `2023-05-20T02:21:00+05`, `2023-05-05T0221+05`,
   `2023-05-20T02:21:00+05:00:00.5`) and explicit `calendar_datetime(...) is None` assertions for
   `20260610-05:00`, `20230520-0500`, `20230520+05:00`, `2023-W43-2+05:00`, `20230520Z`.
4. Run targeted suites (`test_11646_producer_date_shape.py`, `test_3982_date_only_utc.py`,
   `test_validity_windows.py`, `test_validity_window_contract_5374.py`, `test_2350_validity_precision.py`),
   mutation-check the refusal branch, capture evidence with `worktree_report.py`.

### Review Scope Contract

**Class:** code

**Risk surface** — what this change can break, each with the check that would catch it:

- R1 An impossible offset minutes/seconds spelling still returns `(0, …)` / `END_KNOWN` on dashed,
  date-only, or compact values → caught by boundary tests asserting `_created_sort_key(v)[0] == 1`,
  `_names_an_instant(v) is False`, `END_UNKNOWN` for `+00:60`, `+00:99`, `-00:60`, `-00:99`,
  `+00:00:60` across date-only, datetime and compact forms.
- R2 Over-blocking a valid boundary offset or dropping a `#11646` union-parity shape → caught by
  `+23:59`/`-23:59` acceptance assertions plus `_created_sort_key`/`calendar_datetime` acceptance
  assertions for the offset-bearing union shapes (`2023-05-20T02:00+05`,
  `2023-05-20T02:21:00+05`, `2023-05-05T0221+05`, `2023-05-20T02:21:00+05:00:00.5`), which exercise
  the two functions this diff changes.
- R3 Compact date-time `calendar_datetime` still normalises an impossible offset (two gates disagree)
  → caught by asserting `calendar_datetime("20230520T02:00:00+00:99") is None` alongside the
  dashed/slash cases.
- R4 A second offset parser drifts from `_match_offset` bounds → caught by routing all offset
  refusal through one helper that calls `_match_offset`; mutation deleting the bounds check reddens
  boundary tests.
- R5 Scope creep into `#11708` or `extractor_v2.py` → caught by diff inspection plus explicit
  `calendar_datetime(...) is None` assertions for `20260610-05:00`, `20230520-0500`,
  `20230520+05:00`, `2023-W43-2+05:00`, `20230520Z` (day-view union-parity fixtures do not exercise
  `calendar_datetime`).

**Threat classes** (gate-enforcement only) — `(not adversarial)`.
**Out of scope — must NOT be raised** (note, file, do not chase):

- pre-existing defects outside the diff · style/prose preference with no behaviour change
- architectures the plan did not propose · incidental test/fixture shape
- `#11708` compact/ISO-week date+offset in `calendar_datetime`; `extractor_v2.py::_valid_iso_date`
  (owned by open PRs `#17181`/`#17205`); widening `_valid_iso_date` to coarse `YYYY-MM`/`YYYY`

**Acceptance:** every `R<n>` has its named evidence, and no open item remains on the declared
surface.

## Rounds

**Rounds:** 2 (verifiers: 1 per round, class: code) — round 1 raised two plan-side P2 contract-coverage findings (R2/R5 checks did not exercise the changed functions and #11708 refusal) plus two P3 notes; round 2 returned a clean verdict with one P3 citation typo corrected in the research comment.
