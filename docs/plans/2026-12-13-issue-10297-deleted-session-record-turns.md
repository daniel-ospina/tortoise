<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/10297#issuecomment-7669079821 (the `<!-- research: v1 -->` comment) -->
<!-- plan-review: cycles=0, status=deferred-no-dispatch, version=2.3.0 -->

# #10297 — a deleted session must take its RECORD turn rows with it

**Complexity:** standard · **Domains:** storage/record, hosted API, journal replay
**Status:** plan (pre-code). The pre-code verifier round could not be dispatched from this lane —
see §8.

## 1. Confirmed problem

`hosted_api._delete_session_sync` enumerates the Points it is about to remove by walking the
**graph**: `tortoise/hosted_api.py:32507`, `"MATCH (s:Session {id:$sid})-[:CONTAINS]->(p:Point) "`.
Since #10000 a record-armed capture writes **no** turn `:Point` and no `CONTAINS` edge
(`tortoise/sdk.py:4212`, `if not _record_first:` — the graph batch is the arm where the graph is
the store), so on an armed deployment that walk returns **zero** turn ids, **no**
`EntityMutated op=delete` is emitted for a turn, and the capture's turn rows in `public.point`
(`cache_tier='record_only'`, written by `record_projection._turn_row_statements`) have **no FK** to
`public.session` to cascade them. The narrative row *is* removed (`SessionDeleted` →
`record_projection._narrative_statements`), so the record is left in exactly the half-state
`record_projection.py:8199` says must not exist: `record_read.session_text` only answers `None`
when BOTH halves are empty (`tortoise/record_read.py:1148`, `if row is None and not turns:`), so
`session_text` — and `source_narrative`, §9.4's verbatim door — serve the raw transcript of a
session the user deleted.

**Falsification check:** if any lane wrote turn rows to the record WHILE also writing turn nodes to
the graph, the existing walk would enumerate them and the defect would not reproduce. The code
shows the two are the same switch (`_record_first`), so no such lane exists; the issue's own
"Measured" records the reproduction (armed capture → delete → turn rows present, narrative gone).
Confidence: **high** (code path traced end-to-end; the read symptom follows from a single pinned
predicate).

## 2. Alternatives considered

| # | Shape | Verdict |
|---|---|---|
| A | **Enumerate the turn keys from the RECORD** and emit one `EntityMutated op=delete` per turn (the established #3299 hard-delete record), on the delete path, gated by the existing `_record_tenant_for_read` capability answer. | **Chosen.** Same instrument the capture-side surplus sweep already uses for exactly these rows (`sdk.py` `_write_capture_turns`' stale-turn loop); replay reproduces it because it IS a journal record; no schema change; no new read door. |
| B | Give the turn rows a real parent FK with `ON DELETE CASCADE` (issue's direction 2). | **Rejected.** The record **deliberately** has no FK from a session-owned table into `public.session` — `supabase/migrations/20261023000001_record_session_narrative.sql:141`, ``-- ⛔ It must NOT be a foreign key into `public.session`: a narrative's`` (a session id may be named before/without a session row; the FK would abort the whole record batch on the live door). Reversing that is a `reopen`, not an implementation choice. It would also need a new column + backfill on the largest table and still miss a session that has turn rows but no `public.session` row. |
| C | Attach a raw `DELETE FROM public.point …` statement to `SessionDeleted`. | **Rejected.** `record_projection.py:4785` states the FK parent (`node_identity`) must be removed first or the record keeps an identity row + incident edges; a bare child-row delete is the documented defect `_identity_delete_statement` exists to prevent. |
| D | Read-side guard only: `session_text` refuses when no narrative row and no owning live session. | **Rejected as the fix**, kept as a residual note. It treats the symptom: the rows stay in the **system of record** (that is the data-erasure gap that makes this a P0-blocker for #10000's purge step). The predicate "no `public.session` row" cannot distinguish a deleted session from a session captured on a lane whose Session record never landed — the #10000 P0-3 class, where a record read blanked a live transcript. |

## 3. Complexity + domains

`complexity:standard`. Domains: `area:storage-record` (primary), hosted write path, journal/replay
invariant (`derived = replay(journal)`). No UX, no API-surface change (no MCP tool, no SDK method
added or removed).

## 4. Integration Surface Map

| Surface | Layer | What it must show |
|---|---|---|
| `hosted_api.delete_session` → `_delete_session_sync` | integration (real route, journal-backed SDK, embedded graph) | the journal carries one `EntityMutated op=delete` per record-held turn id, and the graph-side statements still run unchanged |
| `record_projection.mutations_for` fold of those records | unit (DB-free, deterministic) | the fold emits `DELETE FROM public.node_identity …` + the `public.point` row removal for that key — i.e. the row really leaves the record |
| `record_read.session_text` / `source_narrative` | serve whatever turn rows exist | unchanged; the delete test asserts the JOURNAL record and the fold statements it feeds — not a populated row, because the record write seam is stubbed in this suite (the armed leg needs `test-record-postgres`'s Postgres and is tracked in #16144) — rather than re-pinning the reader |
| replay (`rebuild` / `rebuild_all`) | integration | the delete is a record, so replay does not resurrect the turns (the #7951 pins already drive this door; my delete records ride the same fold) |

## 5. Research

Pointer: the `<!-- research: v1 -->` comment (link above). It supplies the load-bearing claims used
here: the graph walk's empty set (`hosted_api.py:32507`, `sdk.py:4212`), the narrative half removal
(`record_projection.py:8199`), the read predicate (`record_read.py:1148`), the existing key reader
(`record_read.py:862`), the capability+tenant declaration (`hosted_api.py:30767`), the FK-parent rule
(`record_projection.py:4785`), and the recorded refusal of a narrative/session FK
(`20261023000001_record_session_narrative.sql:141`).

## 6. Wiring

| Call site / consumer | What it does today | What it must do after |
|---|---|---|
| `hosted_api._delete_session_sync` step 3 | journals per-Point deletes from the graph walk's own result | keeps that, and additionally journals one delete per **record-held** turn id not already named by the walk |
| `hosted_api._record_tenant_for_read` | answers "does the record hold this session's turns, which tenant" for the capture writer + detail read | asked, unchanged, by the delete path (one declaration, three callers) |
| `record_read.turn_keys_at_or_above` | residue reader for the #1920 sweep (floor-based) | also called with `first_index=0` = "the whole session" (indexes are `[0-9]+`, so 0 is the floor) |
| `sdk._journal_entity_mutation("Point", id, "delete")` | the ONE `EntityMutated` builder; already used by the capture sweep for record-only turn ids | unchanged; the delete path calls it once per record-held turn id |
| `record_projection.mutations_for` (`EntityMutated` delete fold) | removes `node_identity` then the row | unchanged; the pin asserts it addresses the turn key |
| `record_projection._narrative_statements` (the `SessionDeleted` comment) | claims the delete path emits one delete record "per removed turn Point" — false since #10000 | corrected to describe the record-sourced enumeration |
| `record_read.session_text` / `source_narrative` | serve whatever turn rows exist | unchanged; **the delete test proves the journal record and its fold, not that the rows are gone** — the write seam is stubbed here, so the row-level end state is #16144's armed leg (no reader edit — see alternative D) |

## 7. Implementation steps

1. **`tortoise/hosted_api.py`** — new module-level reader `_record_session_turn_ids(session_id,
   tenant)`: opens the record through the module's own `_open_record()` door, calls
   `record_read.turn_keys_at_or_above(conn, …, first_index=0)`, returns `list[str]` or `None` on a
   failed read (loud WARNING, never an exception into the delete). Placed next to `_open_record`.
2. **`hosted_api._delete_session_sync` step 3b** — ask `_record_tenant_for_read(org)` (inside the
   worker thread, so the resolution's reads stay off the loop); when it answers a tenant, enumerate
   the record's turn ids and journal `EntityMutated op=delete` for each id the graph walk did not
   already name (dedup on the walk's own result — no duplicate records for a legacy turn node).
   The declaration call is itself inside the fail-soft arm, for the same reason as the read: it
   consults `record_holds_turns` (journal key + tenant) and runs after the graph half is already
   destroyed, so a raise from it must warn and continue rather than 500 the delete.
   Failure posture: warn + continue (the graph destruction has already happened; a record outage
   must not 500 the user's delete) — same posture as `_reconcile_capture_receipts` in the same lane.
3. **`tortoise/record_projection.py`** — correct the `SessionDeleted` comment so it describes the
   record-sourced enumeration instead of claiming a graph walk that no longer sees turns.
4. **Test** (`tests/test_10297_deleted_session_record_turns.py`, registered in
   `config/ci-surfaces.yml`): drive the REAL `DELETE /v1/sessions/{id}` on a journal-backed hosted
   SDK with the record seam stubbed to hold the session's turn rows; assert (a) the journal carries
   an `EntityMutated` delete for every record-held turn id, (b) the fold of each such record removes
   the row **through the identity parent** for that exact key, and (c) the graph-side statements and
   the legacy graph turn are handled exactly once each — the record holds the legacy turn too, so
   the dedup is exercised rather than merely present. ⛔ Sibling-session fidelity is NOT asserted in
   this file (it constructs no sibling session) and is not claimed here: it is covered by
   `tests/test_7951_delete_resurrection.py`, cited under R1 below. RED before the fix at (a).

## 8. PLAN-VERIFY — not dispatched, stated rather than faked

This lane has **no `task` tool** and is instructed not to dispatch reviewers: the fresh-context
review is the harness's, at the merged head (`merge-one.sh` → `record-review.sh`). So the pre-code
verifier round did not run. The record is `cycles=0` on purpose — a fabricated `cycles=1` would claim
a review nobody paid for. The plan's load-bearing claims are the `research: v1` locators above, each
quoted at write time so the harness reviewer can re-open them.

### Review Scope Contract

**Class:** `code`

**Risk surface** — what this change can break, each with the check that would catch it:

- R1 the delete path journal a record for an id the graph never held, and a replay then deletes a
  live entity → dedup against the graph walk's own result, plus the existing replay pins
  (`tests/test_7951_delete_resurrection.py`) which assert a sibling session survives.
- R2 a record read on the delete path fails and the delete 500s after the graph destruction →
  the read is wrapped; a connection failure warns and the endpoint still answers 200 (test asserts
  the refusal arm by making the stub raise).
- R3 an unarmed / graph-store lane starts paying a record read it does not need, or its turns stop
  being deleted → the path is gated on `_record_tenant_for_read` (the same capability answer the
  capture writer uses), and the legacy graph-walk delete is untouched.
- R4 replay resurrects the turns after a delete (the `derived = replay(journal)` invariant) → the
  removal is a journal record, and the fold pin asserts the row removal; `test_7951`'s two replay
  engines cover the door.
- R5 the enumeration becomes an allocation sized by a stored integer (#10021 P2's class) → the
  reader enumerates ROWS (`turn_keys_at_or_above`, which exists to avoid exactly that) and no bound
  is derived from `turn_count`.

**Out of scope — must NOT be raised** (note, file, do not chase):

- pre-existing defects outside the diff (e.g. `source.story_arc` accepting a non-prose value)
- a read-side `session_text` guard (alternative D) — argued against above, and it carries a
  live-transcript-blanking risk
- **legacy orphan turn rows already in the record from deletes that happened before this lands:**
  a re-delete short-circuits at the graph existence check (`found: False`), so nothing sweeps them.
  That repair is the record-side half of #10000's purge step, which the issue says follows this one.
- **the record's turn ids are READ after the graph `DETACH DELETE`, not off the DELETE's own
  result** — the shape #7951's P2-c note insists on for graph Points, and it cannot be used here:
  the rows this fixes exist only in the record, so the graph statement cannot name them. The
  exposure is narrow and declared rather than closed: under READ COMMITTED (Postgres' default) a
  capture that COMMITS a turn row between this read and the fold leaves a row that outlives its
  session ("two successive SELECT commands can see different data … if other transactions commit
  changes after the first SELECT starts", PostgreSQL 18 docs §13.2.1). Journal order then treats
  that later capture as a new incarnation, which is the documented `_narrative_statements`
  semantics for a re-created session. A record-side `DELETE … RETURNING` would close it; it is not
  reachable from this diff's surface and belongs with the armed composition leg (#16144).
- style/prose preference with no behaviour change; incidental test/fixture shape

**Acceptance:** every `R<n>` has its named evidence, and no open item remains on the declared
surface.
