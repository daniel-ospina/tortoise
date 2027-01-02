"""The record is WRITTEN BY PRODUCTION — the call site, not a probe (#9188 / #9078).

THE DEFECT THIS PINS. At `221673135` (and at the #9078 head it was measured on),
`tortoise/record_projection.py` was complete, proven, and **called by nothing in
production**: its only importer was `supabase/tests/pglite/validate.mjs`. So the
epic's acceptance sentence — *"a user's Points, operators, edges, Objects,
Subjects and the event stream exist in Postgres"* — was a claim about a test
fixture. No unit test could see that, because every unit test drove the fold
itself; the missing thing was a **caller**.

So the proof here is deliberately not "the fold can write". It is:

1. **There is a production caller**, and it is inside the shipped package
   (`tortoise/sdk.py`), which is what `tools/record_wiring_check.py` asserts —
   a `tests/**` or `docs/evidence/**` caller cannot satisfy it, because
   production is *the package that is installed*, not a path allowlist a probe
   can join. (Indicator 3 of #9188: "no `docs/evidence/**` or `tests/**` caller
   is what satisfies the gate".)
2. **The SDK's own public capture path writes rows into all four ontology
   layers** — `event` · `object`/`subject` · `point`/`relation` · procedural —
   with no probe module and no monkeypatched writer. This leg needs a Postgres
   carrying the record migrations (`TEST_RECORD_DB_URI`, the same pattern
   `tests/test_audit_events.py` uses for `TEST_AUDIT_DB_URI`); the schema is
   applied from `supabase/migrations/` on first use, so no manual setup.
3. **An armed write is never a guess**: no tenant ⇒ refused and counted, no
   DSN ⇒ no connection at all (byte-identical capture for an unarmed
   deployment), and the live path writes layer 1 (`journal_event`) from the
   ordinal the journal's own append reported — never a number it derives
   (#9190).
4. **A loss is OBSERVABLE.** One record shape still cannot be projected because
   the SCHEMA's column type disagrees with what the producer emits (measured
   below). It is pinned by EQUALITY, so this file goes red the moment it is
   fixed and the named-away entry must be re-measured — a permanent
   exclusion could otherwise go stale in silence, which is the class of defect
   this epic exists to remove.

WHAT IS NOT HERE, NAMED SO THE ABSENCE IS VISIBLE.

* The reconciler's production trigger (#9189), and (before it landed) the
  `journal_event.seq` ordinal
  (#9190) and the reconciler's own dirty-run behaviour are other lanes.
* ⚠️ **Until #9551 the two Postgres legs never ran in CI** (`_record_db()` skips
  twice over: no `TEST_RECORD_DB_URI`, and no `[postgres]` extra), so the DB-FREE
  wiring gate (`tools/record_wiring_check.py`) was the only guard on this seam on
  the PR path. #9551 arms them in the dedicated `test-record-postgres` job
  (`.github/actions/postgres-provision`, a throwaway Postgres carrying the record
  migrations, asserted to run with ZERO skips) — `test_ci_arms_the_record_against_a_real_postgres`
  below pins that wiring so it cannot silently go unarmed again.
  What a green there still does NOT prove: the migrations are applied **as files**
  against a bare `postgres:16`, not as applied to the hosted Supabase project, and
  the DSN is a DIRECT connection — so the transaction-mode-pooler failure mode is
  unexercised (epic #7879 doc 08 §G1/§G6).
* The fold defect that keeps captured Points out of the record today is pinned
  CONDITIONALLY (see `_fold_refuses_captured_points`), so this file neither
  hides it nor reddens the day it is fixed.
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import fnmatch
import importlib.util
import json
import logging
import os
import re
import select
import shutil
import subprocess
import sys
import time
import tomllib
import uuid
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from tortoise import (  # noqa: E402
    cache_projection,
    monitoring,
    postgres_bytes,
    record_projection,
    record_vector,
    record_writer,
)
from tortoise.record_writer import use_record_tenant  # noqa: E402
from tortoise.sdk import TortoiseSDK  # noqa: E402

#: The env var a lane points at a throwaway Postgres with the record migrations
#: (the `TEST_AUDIT_DB_URI` convention). Unset ⇒ the DB legs SKIP, never pass.
RECORD_DB_ENV = "TEST_RECORD_DB_URI"

#: A **run-unique** tenant (#9307 review F4). `public.journal_event` is
#: APPEND-ONLY by trigger, so `_seed_tenant` cannot clear it — which makes a
#: fixed pair unusable for attribution: on a reused database (a shape
#: `_ensure_record_schema` explicitly supports) a second run re-numbers a fresh
#: journal from 1, `_journal_row`'s `ON CONFLICT (org_id, graph_id, seq) DO
#: NOTHING` absorbs every row, and the count is the PREVIOUS run's maximum. A
#: revert of the live door would then pass on rows it never wrote. With a pair
#: this process has never used, the rows can only be this run's: the door wrote
#: them, or the leg has nothing to count.
#:
#: Per TEST as well as per run (#9307 review F2): two capture legs under ONE
#: pair each number their own fresh journal from 1, so the second one's position
#: rows are absorbed by the same `DO NOTHING` and its delta reads 0 — a false red
#: the moment those legs run in the other order. `_new_tenant` is therefore
#: called per test through the `tenant` fixture, and the constants below serve
#: only the DB-FREE legs, which need *a* pair in scope and count nothing.
def _new_tenant() -> tuple[str, str]:
    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    return (f"org-9188-production-path-{token}",
            f"graph-9188-production-path-{token}")


ORG, GRAPH = _new_tenant()


@pytest.fixture()
def tenant() -> tuple[str, str]:
    """A tenant pair no other test in this PROCESS has used.

    `journal_event` is append-only and every capture numbers its own fresh
    journal from 1, so a shared pair makes the second capture's rows collide
    with the first's and its delta read 0 — the false red this fixture removes
    by construction (#9307 review F2).
    """
    return _new_tenant()


#: Journal keys whose emitted VALUE the record's declared column type could not
#: hold — a schema/producer DISAGREEMENT, not a folding bug — and the vocabulary
#: is now EMPTY (#10620 closed its last entry).
#:
#: It held ``search_keys`` (the graph's flattened STRING against
#: `public.point.search_keys` declared `jsonb`) and, before it,
#: ``capture_redactions`` (an integer count against a `jsonb` column, **fixed
#: #9264** by `20261022000001_record_session_capture_redactions_integer.sql`).
#: The ruling is the same one that closed both: the PRODUCER is authoritative
#: about the form, so the COLUMN narrows to it. `search_keys` narrowed to `text`
#: in `20261102000002_record_point_search_keys_text.sql` — nothing reads the
#: record's copy as a JSON structure, and the graph's own form is the flat
#: string (`projection/entities.py::flatten_search_keys_prop`).
#:
#: Keeping an EMPTY dict with a live detector would be the "pin that outlives its
#: defect" this file's own assertion message warns about, so the mechanism is
#: gone rather than parked (and so is the dict: an assertion over an empty
#: vocabulary is a constant `True`). Every refusal below must now be the
#: PRE-EXISTING fold refusal (#9200), and anything else raises.


#: The record migrations, read from the fold's own registry (never restated).
RECORD_MIGRATION_FILES = [REPO_ROOT / "supabase" / "migrations" / name
                          for name in record_projection.RECORD_MIGRATIONS]

#: The metering migrations the per-org byte meter lives in, in apply order.
#: ⛔ THEY ARE NOT RECORD MIGRATIONS. `RECORD_MIGRATIONS` is name-gated on
#: `_record_`, so `_ensure_record_schema` never applies these and a
#: fixture-armed database carries no `journal_event_bytes_for_rows` at all —
#: which is exactly the fault arm's trigger below, and the reason the POSITIVE
#: arm needs its own fixture (#12784 review: without this the suite pins the
#: fault shape and the call ORDER, but never once asserts that a real meter
#: reply parses into a positive figure through `parse_written_rows`).
METERING_MIGRATION_FILES = (
    REPO_ROOT / "supabase" / "migrations" / "0014_metering_records.sql",
    REPO_ROOT / "supabase" / "migrations"
    / "20261114000001_per_org_postgres_bytes.sql",
)

#: `0014` FKs `metering_records.team_id` at `public.teams`, and the record
#: schema carries no `teams` table (`0006_teams.sql` is not a record migration).
#: The FK reads the PRIMARY KEY alone, so one column is the whole substrate this
#: fixture needs — the same deliberate minimum `_PREAMBLE` states for
#: `organizations` and `graphs`, and for the same reason.
_METERING_PREAMBLE = """
CREATE TABLE IF NOT EXISTS public.teams (id text PRIMARY KEY);
"""

#: The record migrations re-applied on the "`journal_event` present ⇒ already
#: migrated" shortcut's OTHER branch, in apply order, as `(path, creates)`:
#: `creates` is the ONE relation the file itself creates, or `None` for a file
#: that only re-shapes or arms relations that are already there.
#:
#: WHY A LIST AT ALL. The shortcut cannot stand in for these files: a container
#: first migrated by an older tree carries `journal_event` while missing what
#: this TREE added — `session.capture_redactions` as `jsonb` (#9264), no
#: `tortoise_record_app`, no grants, no `*_app_tenant` policy (#9554) — and
#: "migrated" is not "migrated by THIS tree". So these are applied
#: UNCONDITIONALLY, never by asking the DB which shape it is in
#: (`_ensure_record_schema`'s job is to reach the shape this TREE expects, and a
#: reader that trusts the container to report it can be told "already fine" by
#: exactly the container that is stale). Each entry is re-apply SAFE, by three
#: mechanisms: the arm/reshape files carry their own `DO` guard,
#: `DROP … IF EXISTS` or `ADD … IF NOT EXISTS` on every statement; the
#: CREATE-TABLE file is `creates`-conditional (see the ⚠️ below); and one entry
#: is a one-shot-migration-shaped file that was written idempotent on purpose.
#:
#: ⛔ THE LIST MUST BE CLOSED AND ORDERED — that is the whole of #9800's P2.
#: A file here may only name a relation that an EARLIER entry creates, or one
#: the shortcut's base shape guarantees (`journal_event` present ⇒ the 20261012
#: CREATE-TABLE files, which ship as one release). The tenancy migration's §4b
#: names `public.session_narrative` UNCONDITIONALLY (`DROP POLICY IF EXISTS … /
#: CREATE POLICY …`, justified in that file by "the table is guaranteed to exist
#: by this migration's own position in the sequence" — true for a fresh ordered
#: apply, false for this hand-picked replay). With that table absent, the whole
#: file aborts `UndefinedTable` and — one implicit transaction per `execute` —
#: rolls back the role, the grants and the nine other policies, leaving the
#: armed leg exactly as unarmed as before and failing as `42P01` instead of the
#: `InsufficientPrivilege` the re-apply exists to remove. Measured on
#: postgres:16.15 (#9800 review P2), so `20261023000001_record_session_narrative.sql`
#: precedes the tenancy file in the list below (named, not numbered: an index
#: goes stale the next time an entry is prepended, as this commit did).
#:
#: ⚠️ `creates` IS NOT THE "NEVER ASK THE DB" RULE BEING BROKEN. That rule is
#: about SHAPE (a stale container answering "already fine" about a column
#: type). This asks EXISTENCE of a table with exactly one creator, and it is
#: the only re-apply shape that file supports: it creates the table with
#: `IF NOT EXISTS` but its two `CREATE POLICY` statements are UNGUARDED and
#: migrations are append-only (#1095), so re-applying it where the table already
#: exists raises `42710` (measured) — "present" therefore means "created by this
#: file", which means the shape it wanted is there. A future migration that
#: ALTERs the table needs its own entry here; existence-conditional is safe for
#: a CREATE, never for a reshape.
RECORD_REAPPLY_STEPS: list[tuple[Path, str | None]] = [
    # #8263's `subject` refusal. It ships AFTER the 20261012 base shape, so a
    # container migrated by a 2026-10-12 … 2026-10-13 tree does not carry
    # `chk_subject_props_no_derived` — while `refused_props_names()` parses the
    # FILES and therefore DROPS `status` from every `subject` props tail. The
    # projection's own drop is right; the DB-side backstop for a raw SQL caller
    # is what is missing. `DROP CONSTRAINT IF EXISTS` + `ADD CONSTRAINT` in ONE
    # statement, and the backfill is `props - 'status'` on the rows that still
    # have it, so re-applying is a no-op on a container that already ran it.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261014000001_record_subject_props_no_derived.sql", None),
    # #2782's money value: five COLUMNS on `public.point`, added with
    # `IF NOT EXISTS` (and `COMMENT ON`, also idempotent). This is the entry
    # that removes a ROW-LOSS failure rather than a backstop gap: `table_columns()`
    # reads the files, so `_split_properties` emits `amount_minor`/`currency`/…
    # for a money-bearing Point and the INSERT aborts `42703 UndefinedColumn` on
    # a container whose `point` predates the ALTER — no row, while the capture
    # receipt still reports ok, and the residue pass blames *"a NEW defect"* on
    # the current tree. Same class as the 20261022 narrowing below (#9602 P2-2),
    # one migration earlier.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261018000001_record_point_money_value_2782.sql", None),
    # The column narrowing: `session.capture_redactions` came in as `jsonb` and
    # no re-apply of the `CREATE TABLE` files changes it. Guarded `DO` block, so
    # re-applying on a narrowed column is a no-op.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261022000001_record_session_capture_redactions_integer.sql", None),
    # The tenth record table (§9.1 / R7). `creates`-conditional — see the ⚠️
    # above. Without this entry the entry below cannot apply at all.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261023000001_record_session_narrative.sql", "public.session_narrative"),
    # #9600/R6 (#9554), and NOT a narrowing: a container migrated by a pre-#9554
    # tree has `journal_event` and no `tortoise_record_app`, no grants and no
    # `*_app_tenant` policies — the armed leg then connects as a role that does
    # not exist, or one that can touch nothing. LAST on purpose: it is the file
    # that arms every relation the entries above reach.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261025000001_record_tenancy_role_and_guc.sql", None),
    # #9881's key move — a RE-SHAPE of a landed table, which is why it needs an
    # entry rather than the CREATE-exists shortcut: a container migrated before
    # it keeps `node_key = name` and a `key_property` of `name` on Object/
    # Subject, while `key_properties()` reads the FILES and binds `id`. The
    # armed write would then emit a rename/collision against the old pin and be
    # refused by a CHECK the file says no longer exists. Re-apply safe by
    # construction: every step is conditional (`ON CONFLICT DO NOTHING`, the
    # re-key UPDATEs scoped to `node_key <> id`, `DROP … IF EXISTS` + `ADD` on
    # the constraints, `DROP COLUMN IF EXISTS` on the generated column).
    (REPO_ROOT / "supabase" / "migrations"
     / "20261027000001_record_semantic_id_key.sql", None),
    # #10017 R2's `public.point.cache_tier`. A COLUMN on a landed table, which is
    # why it needs an entry rather than the CREATE-exists shortcut — and why the
    # entry matters beyond tidiness: `table_columns()` reads the FILES, so the
    # projection emits `cache_tier` in a turn row's INSERT while a container
    # migrated by a pre-#10017 tree has no such column, and the row is lost to
    # `42703 UndefinedColumn` with the capture receipt still reporting ok (the
    # #2782 class, one migration later). Re-apply safe by construction:
    # `ADD COLUMN IF NOT EXISTS`, `DROP CONSTRAINT IF EXISTS` + `ADD CONSTRAINT`
    # (the CHECK and the props refusal both), the `COMMENT ON`, and
    # `CREATE INDEX IF NOT EXISTS`.
    # ⚠️ AND it is the one entry here that can silently SHRINK the props
    # refusal: the SQL re-declaration REPLACES while the parser UNIONS, so
    # apply-then-`refused_props_names()` can report names the database stopped
    # refusing. Pinned by `tests/test_10017_cache_tier.py`.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261029000001_record_point_cache_tier.sql", None),
    # #10620 — R4's remaining half: `public.point.search_keys` NARROWED from
    # `jsonb` to `text`. Same class as the 20261022 entry above (a TYPE change no
    # re-apply of the CREATE TABLE files can make), and it is the entry that
    # removes the row-loss failure rather than a backstop gap: on a container
    # whose `point.search_keys` is still `jsonb`, EVERY point carrying search
    # keys is refused `22P02` and the residue pass below would blame *"a NEW
    # defect"* on the current tree — which is exactly what a pre-#10620 container
    # would earn. Guarded `DO` block keyed on `information_schema`, so
    # re-applying on a narrowed column is a no-op, and its `USING` helper
    # function is created and dropped inside the file.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261102000002_record_point_search_keys_text.sql", None),
    # #11642 — the vector move. RE-APPLY SAFE and re-applied here because the
    # readers PARSE THE FILES: `record_projection.column_types()` now reports
    # `embedding_vec` on `point`/`source`/`event`, so a container that predates
    # the file would be told it has three columns it does not have. Every
    # statement is idempotent by construction — `CREATE EXTENSION IF NOT EXISTS`,
    # `CREATE OR REPLACE FUNCTION`, `ADD COLUMN IF NOT EXISTS` (a generated
    # column is NOT rewritten when it already exists: measured, `NOTICE: column
    # "embedding_vec" of relation "point" already exists, skipping`) and
    # `CREATE INDEX IF NOT EXISTS`. The index creation is the one statement a
    # re-apply does not skip for free, so it is a no-op only because the index
    # already exists — which is exactly the case on an already-migrated
    # container.
    # ⛔ The other half of the failure, and the reason this is a re-apply rather
    # than an exclusion: the READER the whole dense leg depends on
    # (`tortoise/record_vector.py`) issues `WHERE t.embedding_vec IS NOT NULL`,
    # so on a container without the column every read is `42703
    # UndefinedColumn` -> `RecordVectorError` -> the named graph fallback. That
    # revert is SAFE — which is exactly why nothing would notice it: the store
    # would serve a graph-owned dense leg forever, with the move's cost already
    # paid.
    # ⚠️ What re-apply does NOT do: change a GENERATED expression that already
    # exists (`ADD COLUMN IF NOT EXISTS` keeps the old one). That is the
    # documented drop-and-recreate operation, never a silent rewrite.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261109000001_record_embedding_vector.sql", None),
    # #11827's retire of `public.point.as_of` (#12024). ⛔ NOT skippable as "a
    # DROP needs no re-apply", which is what this list first said — and the
    # branch was red on the required `test-record-postgres` leg because of it.
    #
    # The DROP is not here for the container's SAKE, it is here because the
    # MONEY ENTRY ABOVE RESURRECTS THE COLUMN. `20261018000001` adds all five
    # money columns with `ADD COLUMN IF NOT EXISTS`, so on a container that
    # took the already-migrated branch the drop from the fresh apply has
    # already happened and `IF NOT EXISTS` is TRUE — the entry above re-ADDS
    # `as_of`. Measured on a throwaway pgvector container: after one
    # `_ensure_record_schema()` (fresh apply) `point.as_of` is absent; after a
    # second one (already-migrated branch) it is BACK. The readers parse the
    # FILES and answer "no such column", the placement table classifies it
    # nowhere, and the first record row read out of that container raises
    # `cache_projection.UnknownRecordColumn: point.as_of` — which is how the
    # capstone's restore legs (D4/D5/D6/D8) went ERROR and D10 wedged, on a
    # required, zero-skip job. So the DROP must run AFTER every entry that can
    # resurrect a column it retires: last in this list, not absent from it.
    #
    # ⚠️ The cost the exclusion was protecting against is real but it is the
    # migration's own: on a pre-#11827 container this DELETES the rows' retired
    # `as_of` values, which the append-only tree and production deploy do the
    # same way, and which `PointAdded.point.asOf` keeps recoverable. `DROP
    # COLUMN IF EXISTS` makes it idempotent, so re-applying on a container that
    # never had it is a no-op.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261110000001_record_point_retire_as_of_11827.sql", None),
    # #12894 stage C — `public.record_cursor`, the ordinal ALLOCATOR. It must be
    # re-applied for the same reason the tenancy file is: a container migrated by
    # an older tree carries `journal_event` and takes the shortcut, so the armed
    # leg would write into a database with no counter table (`42P01`) while this
    # suite read green. LAST, because it GRANTs to `tortoise_record_app` and
    # `RAISE EXCEPTION`s when that role is absent — the order is the dependency.
    #
    # ⛔ AND IT IS `creates`-GUARDED, not `None`. With `None` this file re-applied
    # on EVERY `_ensure_record_schema` call — i.e. once per record-suite module
    # fixture — and its `DROP POLICY` / `CREATE POLICY` / `GRANT` take an ACCESS
    # EXCLUSIVE lock on `public.record_cursor`. MEASURED: running this suite and
    # `tests/test_12894_record_cursor_live.py` in ONE pytest invocation (which is
    # what the `test-record-postgres` job does) ended in
    # `ERROR test_9318_journal_collision::test_a_genuine_replay_… - DeadlockDetected`
    # raised HERE, at the re-apply loop — the DDL waiting on a live allocator
    # transaction that held the counter row. The table's own presence is the
    # right probe (unlike the tenancy file's roles, which no relation can show):
    # present ⇒ this tree's schema is already there ⇒ nothing to apply, no lock
    # taken. Re-apply safety itself is proven by the PGlite drill and by the
    # reviewer's double-apply, which do not depend on this list.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261116000001_record_cursor_allocator.sql", "public.record_cursor"),
    # #12894 stage C — the byte meter's EXECUTE grant, split OUT of the allocator
    # file above so that a RE-APPLY can reach it. `creates=None` is correct and
    # is the whole reason for the split: this file creates no relation, so the
    # existence probe has nothing to ask (a `creates` here would be a lie about a
    # table), and the `None` arm RE-APPLIES IT ON EVERY `_ensure_record_schema`
    # call — which is required, because the grant is exactly what the entry above
    # can no longer deliver: the allocator file is `creates`-guarded (skipped
    # forever once `record_cursor` exists) and normally applies BEFORE the
    # metering migration exists. ⛔ `GRANT EXECUTE ON FUNCTION` takes NO lock on
    # `public.record_cursor` — the lock that made the entry above conditional
    # (#12399) — so the re-apply is safe in a live allocator transaction; and it
    # is idempotent (granting an already-granted privilege is a no-op). Measured
    # before the split: `has_function_privilege('tortoise_record_app', …, '
    # 'EXECUTE')` stayed false, the meter returned `None` (TOTAL by contract) and
    # the org was charged 0 bytes on the required `test-record-postgres` leg.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261116000002_record_cursor_meter_grant.sql", None),
    # #13220 — `object`/`subject` get `embedding` + a GENERATED `embedding_vec`
    # + an HNSW index each. RE-APPLY SAFE for the same reason the #11642 entry
    # above is, and re-applied for the same reason too: the readers PARSE THE
    # FILES (`record_projection.table_columns()`/`column_types()` now report both
    # columns, and `record_writer.derived_embedding_columns` binds
    # `object.embedding`), so a container that predates this file would be told
    # it has two columns it does not have — the `INSERT`/`UPDATE` would then fail
    # with `42703 UndefinedColumn`, i.e. the record would refuse the very writes
    # that carry a fingerprint, and `/health` would count them as
    # `record_write_failures` while every other leg stayed green.
    # Every statement is idempotent by construction: `ADD COLUMN IF NOT
    # EXISTS` (a generated column is not rewritten when it already exists) and
    # `CREATE INDEX IF NOT EXISTS` — the index creation being the one statement a
    # re-apply does not skip for free, which is a no-op only because the index
    # already exists, i.e. exactly the already-migrated container.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261117000001_record_object_subject_embedding.sql", None),
    # #13094 steps 1–2 — the change feed's RECORD HOME (`public.graph_event`).
    # NOT `creates`-conditional, and that is the point: every statement in it is
    # idempotent by construction (`CREATE TABLE/INDEX IF NOT EXISTS`, `DROP POLICY
    # IF EXISTS` before each `CREATE POLICY`, an unconditional `ENABLE ROW LEVEL
    # SECURITY`, `COMMENT ON`, plus role-guarded `DO` blocks for the grants and the
    # app-role policy), so re-applying is a no-op on a container that already took
    # it. Two reasons it must be re-applied rather than skipped:
    #
    #   · the READERS PARSE THE FILES — `record_projection.table_columns()` now
    #     reports the eight `graph_event` columns, and `event_record.INSERT_SQL`
    #     binds seven of them by NAME, so a container without the table answers
    #     every mirror with `42P01 UndefinedRelation` -> a REFUSED row -> a
    #     coverage hole that a cutover must not cross;
    #   · the app-role POLICY is what makes the write possible at all. Measured on
    #     a real Postgres while building this: a grant WITHOUT a policy is
    #     `InsufficientPrivilege: new row violates row-level security policy`, and
    #     a `creates`-conditional entry would never re-reach it on a container
    #     whose first pass ran the older file.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261201000001_record_graph_event.sql", None),
    # #15597 — the two fulltext GIN indexes the text MOVE needed (`:Event`,
    # `:Source`), ships after the base shape. Re-apply safe by construction:
    # `CREATE INDEX IF NOT EXISTS` on an IMMUTABLE expression, plus `ANALYZE`
    # (idempotent statistics, and the one statement the index needs to avoid the
    # planner preferring the tenant key — measured in `#13103`: 146.8 ms without
    # statistics against 0.7 ms with). It adds no column, no policy and no grant,
    # so a container that already ran it takes it as a no-op.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261209000001_record_text_search_all_labels.sql", None),
    # #15597 review P1 — the `:Point` GIN index REBUILT on the expression that
    # includes `quote` (`sparse.POINT_INDEX_TEXT_FIELDS`' third field, which
    # `#11682` added on purpose). Re-apply safe by construction: `DROP INDEX IF
    # EXISTS` on the superseded name, `CREATE INDEX IF NOT EXISTS` on an
    # IMMUTABLE expression, then `ANALYZE` — a container that already ran it
    # takes the whole file as a no-op. It adds no column, no policy and no
    # grant, so nothing a reader parses out of the FILES diverges from the
    # container; it is listed rather than excluded for the reason the entry
    # above gives.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261209000002_record_point_text_includes_quote.sql", None),
    # #15734 — `Event` keys on `id`, not `event_id`. Same class as #9881's entry
    # above: a RE-SHAPE of a landed table, so a container migrated before it
    # keeps `node_key = event_id` and a `key_property` of `eventId` on Event,
    # while `key_properties()` reads the FILES and binds `id` — the armed write
    # would then emit an Event row against a CHECK the file says no longer
    # exists. Re-apply safe by construction, and MEASURED rather than argued:
    # the PGlite rollback drill (`cd supabase/tests/pglite && npm run validate`)
    # applies, rolls back and RE-APPLIES the whole tree, and this file's own
    # steps are conditional (`UPDATE … WHERE` scoped to rows that still
    # disagree, `DROP CONSTRAINT IF EXISTS` + `ADD` in one statement,
    # `DROP COLUMN IF EXISTS` on the generated column).
    (REPO_ROOT / "supabase" / "migrations"
     / "20261210000005_record_event_id_key.sql", None),
    # #15708 — the three text GIN indexes REBUILT on the expression that carries
    # `props->>'_aliasText'`, the alias mirror a user-forced merge's preserved
    # wording lives in. Re-apply safe by construction and the same shape as the
    # two entries above: `DROP INDEX IF EXISTS` on each superseded name,
    # `CREATE INDEX IF NOT EXISTS` on an IMMUTABLE expression, then `ANALYZE` — a
    # container that already ran it takes the whole file as a no-op. It adds no
    # column, no policy and no grant, so nothing a reader parses out of the FILES
    # diverges from the container; it is LISTED rather than excluded because
    # `record_lexical.LABEL_SERVED` — which `#15597` made the answering text
    # surface — reads `_aliasText`, so a container that skipped it would answer
    # without the alias the row still holds.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261211000001_record_text_aliases.sql", None),
    # #15735 — `Source` keys on `id`, not `url`. Same class as #15734's entry
    # above, one label over: a container migrated before it keeps
    # `chk_source_node_key_is_contract_key` as `node_key = url` and a
    # `key_property` of `url` on Source, while `key_properties()` reads the FILES
    # and binds `id` — so the armed write would emit a Source row whose `id` and
    # `node_key` differ from its `url`, against a CHECK the file says no longer
    # exists. Re-apply safe by construction: the backfill is scoped to
    # `id IS NULL OR id = ''` (a second apply finds none), the pre-flight `DO`
    # block raises only on shapes a previous apply already repaired or refused,
    # and the constraint and the generated column are re-declared with
    # `DROP … IF EXISTS` + `ADD` in one statement.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261212000001_record_source_id_key.sql", None),
    # #15781 (parent #15705 Phase 1) — `public.concept_scheme`, `public.concept`,
    # `prevent_broader_cycle()`, and `node_identity` extension (`'Concept' -> 'id'`).
    # Re-apply safe by construction: `CREATE TABLE/INDEX IF NOT EXISTS`, a `DO $$`
    # constraint swap + `DROP COLUMN IF EXISTS` / `ADD COLUMN` on `key_property`,
    # `CREATE OR REPLACE FUNCTION`, `DROP TRIGGER/POLICY IF EXISTS` + `CREATE`,
    # and idempotent role-guarded `GRANT`s. `creates=None` is REQUIRED here
    # (not `creates="public.concept"`): `20261212000001_record_source_id_key.sql`
    # immediately above re-declares `node_identity.key_property` across the 6
    # pre-SKOS labels without `'Concept'`, so this file must re-run after it to
    # preserve `'Concept' -> 'id'` as well as rebuild `concept_scheme` and
    # `concept` if dropped or absent.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261212000010_record_skos_concept_foundation.sql", None),
    # #16191: replay every phase of the SKOS type upgrade in file order.
    *((path, None) for path in RECORD_MIGRATION_FILES
      if "_record_skos_" in path.name
      and "20261212000010_record_skos_concept_foundation.sql" < path.name < "20261216020000_record_source_edit_binding.sql"),
    # #16378 — `public.source_edit_binding` (Source anonymous retry
    # binding). Re-apply safe by construction: `CREATE TABLE/INDEX IF NOT
    # EXISTS`, idempotent `ENABLE/FORCE ROW LEVEL SECURITY`, `REVOKE`/`GRANT`,
    # and `DROP POLICY IF EXISTS` + `CREATE POLICY`. `creates`-conditional
    # like `session_narrative`: a single transaction creates the table and its
    # policy, so "present" means "this file ran".
    (REPO_ROOT / "supabase" / "migrations"
     / "20261216020000_record_source_edit_binding.sql", "public.source_edit_binding"),
    # #16497 (parent #15705) — idempotent backfill of pre-SKOS `public.point.tags`
    # into `core:topics` Topic Concepts and `TAGGED` relations (`ON CONFLICT DO NOTHING`).
    (REPO_ROOT / "supabase" / "migrations"
     / "20261216235959_record_skos_topics_backfill.sql", None),
    # #16378 Slice 2 — `public.session_delivery_binding` (Session anonymous
    # retry durability). Re-apply safe like the source binding table.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261217000000_record_session_delivery_binding.sql", "public.session_delivery_binding"),
    # #16614 — hardened SECURITY DEFINER lexical search RPCs for all five FTS
    # GIN-indexed record tables. Re-apply safe (`CREATE OR REPLACE FUNCTION` +
    # `REVOKE`/`GRANT`), creates no table (`creates=None`).
    (REPO_ROOT / "supabase" / "migrations"
     / "20261217010000_record_lexical_rls_search_rpc.sql", None),
    # #16656 — partial `targetObjectId` index + hardened SECURITY DEFINER
    # `record_lifecycle_events_for_batch` RPC. Re-apply safe (`CREATE INDEX IF
    # NOT EXISTS` + `CREATE OR REPLACE FUNCTION` + `REVOKE`/`GRANT`), creates
    # no table (`creates=None`).
    (REPO_ROOT / "supabase" / "migrations"
     / "20261217030000_record_lifecycle_events_rls_rpc.sql", None),
    # #9710 — `public.source.stub_completion` (the record-only stub-completion
    # discriminator). Re-apply safe by construction: `ADD COLUMN IF NOT EXISTS`
    # plus an idempotent `COMMENT ON COLUMN`. Re-applied because the readers
    # PARSE THE FILES: `record_projection.table_columns()` now reports the
    # column and `cache_projection` reads it, so a container that predates this
    # file would answer `42703 UndefinedColumn` on a Source record row.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261218000000_record_source_stub_completion.sql", None),
    # #14712 — `public.capture_intake` (the durable capture intake queue row).
    # Re-apply safe by construction: `CREATE TABLE/INDEX IF NOT EXISTS`,
    # idempotent `ENABLE/FORCE ROW LEVEL SECURITY`, `REVOKE`/`GRANT`, and
    # `DROP POLICY IF EXISTS` + `CREATE POLICY`. `creates`-conditional like the
    # binding tables: a single transaction creates the table and its policy.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261218000100_record_capture_intake.sql", "public.capture_intake"),
    # #16871 — forward redefinition of `_skos_resolve_legacy()` (core:risk promo
    # + finance/gtm kinds). Re-apply safe by construction: `CREATE OR REPLACE
    # FUNCTION` + `REVOKE`, creates no table (`creates=None`). The readers parse
    # the migration FILES, so an already-migrated container that predates this
    # file would otherwise keep the retired dev:risk legacy kind map.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261219010000_record_skos_legacy_kind_map_16871.sql", None),
    # Partial btree indexes for `record_vector._record_vector_count()` coverage
    # checks (`CREATE INDEX IF NOT EXISTS`, re-apply safe, creates=None).
    (REPO_ROOT / "supabase" / "migrations"
     / "20261223010000_record_vector_coverage_indexes.sql", None),
    # Two-phase pairwise-AND + single-LATERAL `record_lexical_search_point` and
    # `record_lexical_search_object` RPCs (`CREATE OR REPLACE FUNCTION` +
    # `REVOKE`/`GRANT`, re-apply safe, creates=None).
    (REPO_ROOT / "supabase" / "migrations"
     / "20261223020000_record_lexical_twophase_point_rpc.sql", None),
    # Metadata-only `public.point.search_tsv` column + trigger + autovacuum
    # tuning + `coalesce(t.search_tsv, ...)` in `record_lexical_search_point`
    # (`ADD COLUMN IF NOT EXISTS`, `DROP/CREATE TRIGGER`, `CREATE OR REPLACE`,
    # re-apply safe, creates=None).
    (REPO_ROOT / "supabase" / "migrations"
     / "20261223030000_record_point_search_tsv_and_autovacuum.sql", None),
    # Three-phase bounded `record_lexical_search_point` (#17222): Phase 1A
    # exact-AND -> Phase 1B bounded pairwise-AND (LIMIT 1500) -> Phase 2 bounded
    # single-term OR (LIMIT 1500). Function-only, re-apply safe, creates=None.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261224000000_record_lexical_point_bounded_phase1.sql", None),
    # #13632 — `public.record_vector_coverage` (persisted dense-leg coverage
    # verdicts so cold workers re-hydrate the write-stop contract, #16052).
    # Re-apply safe and `creates`-conditional like `record_cursor`.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261224010000_record_vector_coverage.sql",
     "public.record_vector_coverage"),
    # #17300 — bounded md5 entity-name lookup indexes on `public.object` /
    # `public.subject` + hardened SECURITY DEFINER `record_object_ids_by_name`
    # and `record_subject_ids_by_name` RPCs. Re-apply safe
    # (`CREATE INDEX IF NOT EXISTS` + `CREATE OR REPLACE FUNCTION` +
    # `REVOKE`/`GRANT`), creates no table (`creates=None`).
    (REPO_ROOT / "supabase" / "migrations"
     / "20261225030000_record_entity_name_lookup_indexes.sql", None),
    # #17371 — bounded md5 point-dedup lookup indexes on `public.point` +
    # hardened SECURITY DEFINER `record_point_dedup_hit` RPC. Re-apply safe
    # (`CREATE INDEX IF NOT EXISTS` + `CREATE OR REPLACE FUNCTION` +
    # `REVOKE`/`GRANT`), creates no table (`creates=None`).
    (REPO_ROOT / "supabase" / "migrations"
     / "20261225040000_record_point_dedup_indexes.sql", None),
    # #17224 — the two compact memory-injection feedback tables + 180-day TTL
    # purge helper. Re-apply safe by construction (`CREATE TABLE/INDEX IF NOT
    # EXISTS`, `DROP POLICY IF EXISTS` before each `CREATE POLICY`, idempotent
    # grants, `CREATE OR REPLACE FUNCTION`), so `creates=None` (re-applied on
    # the already-migrated path because the schema readers parse the FILES).
    (REPO_ROOT / "supabase" / "migrations"
     / "20261225070000_record_memory_feedback.sql", None),
    # #17224 — bounded md5 parent-session correlation indexes + hardened
    # SECURITY DEFINER `record_child_sessions_by_parent` RPC. Re-apply safe
    # (`CREATE INDEX IF NOT EXISTS`, `CREATE OR REPLACE FUNCTION`,
    # `REVOKE`/`GRANT`), creates no table (`creates=None`).
    (REPO_ROOT / "supabase" / "migrations"
     / "20261225080000_record_session_parent_correlation.sql", None),
    # #17402 — bounded 3-phase lexical search RPCs across `point`, `object`,
    # and `event`. Function-only (`CREATE OR REPLACE FUNCTION` +
    # `REVOKE`/`GRANT`), re-apply safe, creates no table (`creates=None`).
    (REPO_ROOT / "supabase" / "migrations"
     / "20261225090000_record_lexical_bounded_all.sql", None),
    # #17475 — additive halfvec HNSW indexes alongside the float32 indexes.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261226010000_record_embedding_halfvec_hnsw.sql", None),
    # #17475 contract — drop the five legacy float32 HNSW indexes after
    # verifying all five replacement halfvec HNSW indexes are valid.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261227015000_record_drop_legacy_float32_hnsw.sql", None),
    # #17582 — upgrade the lexical RPCs after older steps reinstall legacy overloads.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261228020000_record_lexical_space_prefilter.sql", None),
    (REPO_ROOT / "supabase" / "migrations"
     / "20261229070000_record_extraction_checkpoints.sql", "public.extraction_checkpoints"),
    # #17224 — add nullable `surfaced_scores jsonb` column to `memory_injection_events`
    # for Phase-3 score-band calibration. Re-apply safe (`ADD COLUMN IF NOT EXISTS`
    # + guarded constraint), creates no table (`creates=None`).
    (REPO_ROOT / "supabase" / "migrations"
     / "20261230183000_record_memory_feedback_scores.sql", None),
    # #17571 Stage 1 — dedicated append-only `public.outcome_sink_receipts`
    # table + unified `public.record_table_is_append_only()` trigger function.
    # Re-apply safe (`IF NOT EXISTS` / `CREATE OR REPLACE` / `DROP POLICY IF
    # EXISTS` / `REVOKE ALL` before `GRANT`), so `creates=None`.
    (REPO_ROOT / "supabase" / "migrations"
     / "20261231010000_record_outcome_sink_receipts.sql", None),
    (REPO_ROOT / "supabase" / "migrations"
     / "20261231165437_record_entity_trgm.sql", None),
    # #18082 — forward redefinition of `_skos_resolve_legacy()` adding the
    # Notion source kinds (notion_page, notion_database_entry). Re-apply safe
    # by construction: `CREATE OR REPLACE FUNCTION` + `REVOKE`, creates=None.
    (REPO_ROOT / "supabase" / "migrations"
     / "20270102010000_record_skos_legacy_kind_map_notion_18082.sql", None),
    # #18052 — forward redefinition of `_skos_resolve_legacy()` adding the
    # Trello source kind (trello_card), preserving the Notion kinds. Re-apply
    # safe by construction: `CREATE OR REPLACE FUNCTION` + `REVOKE`, creates=None.
    (REPO_ROOT / "supabase" / "migrations"
     / "20270102010001_record_skos_legacy_kind_map_trello_18052.sql", None),
    (REPO_ROOT / "supabase" / "migrations"
     / "20270102043000_record_talking_points_index.sql", None),
]

#: Record migrations that ship AFTER the base shape yet are deliberately NOT in
#: :data:`RECORD_REAPPLY_STEPS`, as `name -> why`. Empty is the healthy state and
#: a real reason is the only thing that may enter it — the point is that the
#: decision can never be SILENT. The closure test below keeps this honest: every
#: record migration sorting after the one that CREATES `public.journal_event`
#: must either be re-applied or be named here with its reason, which is exactly
#: the axis the two omissions behind #9800's reopened P2 sat on: both migrations
#: say "idempotent on re-apply" in their own headers and both sort BEFORE the
#: set's first entry, so a pre-#9638 container never reached them and nothing in
#: the helper said so.
#:
#: ⚠️ THE BASE SHAPE'S OWN FILES ARE THE FOUR `20261012…0002-0005` ENTRIES. The
#: shortcut only takes the already-migrated branch when `public.journal_event`
#: EXISTS, and that relation is created by `20261012000001`; the four files here
#: carve up the SAME release (event stream, semantic, epistemic, procedural) and
#: ship with it, so a container holding the journal holds them. Naming them is
#: not ceremony: the closure test classifies "forward amendment" by FILE ORDER
#: from the journal's creator, so leaving them out would make a future
#: `20261012000006_…` look like part of the base batch and it would be silently
#: omitted — the reviewer's own measured escape (#9800 review of 0356d5d25, P3).
#: A record migration numbered on the base day but sorting after these therefore
#: has to be re-applied or excluded HERE, with a reason.
RECORD_REAPPLY_EXCLUDED: dict[str, str] = {
    "20261012000002_record_semantic.sql":
        "base shape — created by the release that creates `journal_event`",
    "20261012000003_record_epistemic.sql":
        "base shape — created by the release that creates `journal_event`",
    "20261012000004_record_procedural.sql":
        "base shape — created by the release that creates `journal_event`",
    "20261012000005_record_org_purge_rpc.sql":
        "base shape — created by the release that creates `journal_event`",
    # #9555/R7: `COMMENT ON` only. It contributes NO column, no refusal and no
    # policy, and every schema reader in this tree parses the migration FILES
    # (`table_columns()`, `refused_props_names()`, `RECORD_MUTATIONS`), so a
    # container that never applies it reads IDENTICALLY. Re-applying it would add
    # a step to the reapply list for a migration that cannot change what the tests
    # measure — an exclusion with a stated reason is the honest classification,
    # and this dict is where the decision is recorded rather than left silent.
    "20261024000001_record_session_narrative_carrier.sql":
        "COMMENT ON only — no column, refusal or policy, and the readers parse files",
    # #9967's `idx_source_canonical_scope`. Classified by the same axis as the
    # entry above, one migration later: it contributes NO column, NO refusal and
    # NO policy, and every reader in this tree (`table_columns()`,
    # `refused_props_names()`, `key_properties()`, `RECORD_MUTATIONS`) parses the
    # migration FILES — so a container that never applies it reads IDENTICALLY
    # and writes the same rows. What it changes is the PLAN, not the shape: the
    # resolver's `canonical_url` arm degrades to a per-statement sequential scan
    # without it. That is a performance residue on an old container, named here
    # rather than papered over, and it is NOT the failure class this list exists
    # for (a column/refusal/policy the readers emit and the container lacks).
    # `CREATE INDEX IF NOT EXISTS` would also be re-apply safe — the exclusion is
    # the honest classification, not a statement that re-applying would break.
    "20261025000002_record_source_canonical_index.sql":
        "index only — no column, refusal or policy; the readers parse files, and a "
        "container without it is slower, not wrong",
    # #13103's `*_text_fts_13103` GIN indexes, classified on the SAME axis as the
    # entry above and for the same reason: it contributes NO column, NO refusal and
    # NO policy, and every reader in this tree parses the migration FILES — so a
    # container that never applies it reads IDENTICALLY and writes the same rows.
    # What it changes is the PLAN of `tortoise/record_lexical.py`'s set read: the
    # migration's own measurement is 139.7 ms without the index against 0.7 ms with
    # it (on 30,003 rows, one tenant), so a container without it gets a slow tail
    # that the leg's budget can decline on — slower, not wrong, which is the
    # failure class this dict is NOT for (a column/refusal/policy the readers emit
    # and the container lacks).
    # ⛔ AND THE MIDDLE STATE IS UNREACHABLE THROUGH THIS PATH, which is why the
    # exclusion does not leave a trap: the `ANALYZE` is load-bearing (the migration
    # measures the index WITHOUT statistics at 146.8 ms — slower than no index at
    # all), but a container that predates this file has NEITHER the indexes NOR
    # their statistics, and a container that has taken it got both in one
    # transaction. No path here produces indexed-but-unanalysed.
    # ⚠️ `CREATE INDEX IF NOT EXISTS` + `ANALYZE` would also be re-apply safe — the
    # exclusion is the honest classification, not a statement that re-applying
    # would break. It is excluded rather than re-applied because `ANALYZE` on every
    # `_ensure_record_schema()` call is a cost with nothing to buy: the search plan
    # is the only thing it changes.
    "20261206000001_record_text_search_index.sql":
        "index only (+ ANALYZE) — no column, refusal or policy; the readers parse "
        "files, and a container without it is slower (139.7 ms vs 0.7 ms measured), "
        "not wrong",
    # #16472 / #16480 partial `journal_event` indexes for batch lifecycle reads.
    "20261216030000_record_journal_lifecycle_id_index.sql":
        "index only — no column, refusal or policy; a container without it is slower, not wrong",
    "20261216030001_record_journal_recorded_indexes.sql":
        "index only — no column, refusal or policy; a container without it is slower, not wrong",
    # #16861 partial Session lifecycle indexes on `public.journal_event` for
    # `_session_allow_new_sql` / `_session_replay_ok_sql`.
    "20261219000000_record_journal_session_lifecycle_index.sql":
        "index only — no column, refusal or policy; a container without it is slower, not wrong",
}

#: The minimum Supabase-shaped substrate the record migrations need: the three
#: roles they GRANT to, and the two control-plane tables their tenancy FKs
#: point at (`public.organizations`, `public.graphs`). Deliberately minimal —
#: the record is the subject here, not the control plane.
_PREAMBLE = """
DO $$ BEGIN
  CREATE ROLE anon NOLOGIN;
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
  CREATE ROLE authenticated NOLOGIN;
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
  CREATE ROLE service_role NOLOGIN BYPASSRLS;
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
CREATE TABLE IF NOT EXISTS public.organizations (
    id text PRIMARY KEY,
    name text NOT NULL,
    graph_name text
);
CREATE TABLE IF NOT EXISTS public.graphs (
    id text PRIMARY KEY,
    org_id text NOT NULL REFERENCES public.organizations(id),
    name text NOT NULL,
    namespace text,
    UNIQUE (org_id, id)
);
"""


@pytest.fixture(scope="session")
def wiring():
    """The wiring gate, loaded by path (it is a tool, not an installed module).

    Session-scoped: `check()` imports the SDK (the fold's registry lives behind
    `tortoise/__init__.py`) and Python caches that import, so it is paid once.
    The `ast.parse` calls made by this one `check()` are recorded for the
    repeated-analysis regression leg (#17750).
    """
    path = REPO_ROOT / "tools" / "record_wiring_check.py"
    spec = importlib.util.spec_from_file_location("record_wiring_check", path)
    assert spec and spec.loader, f"cannot load {path}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls: list[str] = []
    real_parse = module.ast.parse

    def counting_parse(source, filename="<unknown>", *args, **kwargs):
        calls.append(str(filename))
        return real_parse(source, filename, *args, **kwargs)

    module.ast.parse = counting_parse
    try:
        code, report = module.check()
    finally:
        module.ast.parse = real_parse
    module._parse_calls = calls
    return module, code, report


@pytest.fixture(autouse=True)
def _no_ambient_record_env(monkeypatch):
    """Hermetic against the record's OWN arming surfaces (#9231 review P2).

    A developer lane configured exactly the way this PR's single-tenant
    instructions say — ``TORTOISE_RECORD_DSN`` + the ``_ORG_ID``/``_GRAPH_ID``
    pair — would otherwise arm and attribute every capture here, so the
    ``no_tenant`` refusal test would connect, count ``write_failed`` and fail
    with a message ("the tenant was guessed") that misdiagnoses an
    env-configured machine as a code defect. The sibling
    ``tests/test_record_writer_seam.py`` clears the DSN for the same reason;
    this clears all FOUR arming keys (the pair, the DSN, and — since #9192 — the
    ``TORTOISE_RECORD_SINGLE_TENANT`` declaration that is what makes the pair
    reachable), because this PR is what introduced the pair.
    """
    for name in (record_writer.RECORD_DSN_ENV, record_writer.RECORD_ORG_ENV,
                 record_writer.RECORD_GRAPH_ENV,
                 record_writer.RECORD_SINGLE_TENANT_ENV):
        monkeypatch.delenv(name, raising=False)
    yield


@pytest.fixture()
def capture_sdk(tmp_path, monkeypatch):
    """A real SDK with its own graph and journal. No record DSN is set here.

    ⛔ HERMETIC EXTRACTION, pinned for EVERY capture leg in this file (#3695/
    #5477 class). A capture's ``receipt["ok"]`` is computed from the
    EXTRACTION's outcome, not from the record write — ``tortoise/sdk.py:11297``:
    ``ok = not extraction_errors and meta.get("mode") != "empty"`` — so on a
    box that exports a provider key each capture makes a LIVE LLM call whose
    result decides the precondition these legs assert.

    MEASURED, and reproducible in three steps (this PR's own
    ``test-record-postgres`` leg, run 40172546555, head 4309dda9):

    1. ``test_an_armed_capture_without_a_tenant_is_refused_and_counted`` and
       ``test_an_armed_capture_without_a_journal_is_counted_not_silent`` were 2
       of the job's 115 tests, and its ONLY reds — ``assert False is True`` on
       ``receipt["ok"]``, with no socket or connection error anywhere in that
       job's log, so the graph is not what failed.
    2. Keyless, the same capture returns ``mode="no-provider"`` and ``ok=True``
       (the #3892 skip-extraction path), so ``ok=False`` there REQUIRED a
       provider to be reachable: ``.github/workflows/python-ci.yml`` sets no
       provider key, and these are self-hosted runner boxes that export one.
    3. Verbatim: with a provider key exported and NO pin, both legs redden;
       with the pin they do not.

    ``TORTOISE_SESSION_LLM_MOCK=1`` is the repo's documented deterministic,
    ZERO-NETWORK extractor — the same seam ``_capture()`` below pins on these
    exact grounds — so a leg whose subject is the RECORD WRITE refuses the same
    way on every box, keyed or keyless. Pinned on the FIXTURE, not per test, so
    an arm-gate leg that never goes through ``_capture()`` cannot reopen the
    hole.
    """
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")

    def _make(*, journal: bool = True):
        path = str(tmp_path / "journal.jsonl")
        sdk = TortoiseSDK(
            str(tmp_path / "graph.db"),
            event_log_path=path if journal else None,
        )
        return sdk, Path(path)
    return _make


@pytest.fixture()
def no_record_dsn(monkeypatch):
    monkeypatch.delenv(record_writer.RECORD_DSN_ENV, raising=False)
    return record_writer.RECORD_DSN_ENV


# ════════════════════════════════════════════════════════════════════════════
# 1. The call site — static, DB-free, and the one that would have caught #9078
# ════════════════════════════════════════════════════════════════════════════


def test_the_write_half_has_a_production_caller(wiring):
    """`tools/record_wiring_check.py` exits 0 only on the real tree.

    Before this change it exits 1 with "no module inside tortoise/ imports AND
    calls the record's write half" — the defect #9078 measured.
    """
    _, code, report = wiring
    assert code == 0, report
    assert report["verdict"] == "WIRED"
    modules = [caller["module"] for caller in report["production_callers"]]
    assert "tortoise/sdk.py" in modules, modules


def test_only_the_shipped_package_can_satisfy_the_wiring_gate(wiring):
    """The gate's caller set is EXACTLY the shipped seam callers — no probe can join.

    Production is the installed package, not a path a probe could join, so the
    claim is that the caller list is the expected set and nothing else.
    Asserting `module.startswith("tortoise/")` alone is true by construction:
    `find_production_callers` builds every path from `PACKAGE = REPO_ROOT/
    "tortoise"`, so it could never fail and proved nothing (#9231 review P2).

    ⛔ #13331 MOVED THE DOOR SET, DELIBERATELY, and this expectation moves with
    it. The seam had THREE direct callers — one per live door — which is the
    shape S2 of the epic's test design names as the defect ("a bypass ⇒ a
    derived cache that is also written to directly is not derived"): three
    spellings of one ordering contract. The doors now go through ONE chokepoint
    (`tortoise/live_write.py`), so the direct callers are the chokepoint and the
    SDK's own record half (`_write_record_projection`, which keeps the SDK's
    import guard and durability read). `api.py` and `mining.py` are asserted
    BELOW to reach the seam only through the chokepoint — the property the old
    expectation actually cared about.
    """
    _, _, report = wiring
    modules = {caller["module"] for caller in report["production_callers"]}
    assert modules == {"tortoise/live_write.py", "tortoise/sdk.py"}, (
        "the seam's caller set moved — a door was added or removed without this "
        "gate learning the new place: " + repr(sorted(modules))
    )
    # The doors that no longer call the seam directly must go through the ONE
    # chokepoint, or a write could skip the ordering contract entirely.
    for rel in ("tortoise/api.py", "tortoise/mining.py"):
        source = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "live_write.write(" in source, (
            f"{rel} no longer routes its live write through the chokepoint — the "
            f"journal→record→cache order would be local knowledge again (#13331)")
        assert "write_live_record(" not in source, (
            f"{rel} calls the record seam DIRECTLY — that is the second spelling "
            f"of the ordering contract #13331 removed")


def test_every_layer_has_a_writer_in_the_one_registry(wiring):
    """The four layers are derived from RECORD_MUTATIONS, never a second list."""
    check, _, report = wiring
    writers = report["layer_writers"]
    for layer, tables in check.LAYERS.items():
        assert any(writers.get(table) for table in tables), (
            f"{layer} has no writer among {tables}: {sorted(writers)}"
        )


# ════════════════════════════════════════════════════════════════════════════
# 1b. The gate's own guards: the position rule must FIRE, and its one exemption
#     must be pinned (a green gate that cannot fail is the defect it guards)
# ════════════════════════════════════════════════════════════════════════════

#: Every ordinary way to write a FOURTH door — each omitting `position`, whose
#: signature default is `True`, which is the invented `journal_event.seq`
#: (#9190). The earlier rule matched only `record_writer.write_records(…)`, so
#: four of these six were invisible to it (#9231 review P2).
_DOOR_SPELLINGS = {
    "attribute": (
        'from . import record_writer\n'
        'def f(rec):\n'
        '    record_writer.write_records([rec], org_id="o", graph_id="g")\n'),
    "from-import": (
        'from .record_writer import write_records\n'
        'def f(rec):\n'
        '    write_records([rec], org_id="o", graph_id="g")\n'),
    "module-alias": (
        'from . import record_writer as rw\n'
        'def f(rec):\n'
        '    rw.write_records([rec], org_id="o", graph_id="g")\n'),
    "dotted": (
        'import tortoise.record_writer\n'
        'def f(rec):\n'
        '    tortoise.record_writer.write_records([rec], org_id="o", graph_id="g")\n'),
    "writer-object": (
        'from . import record_writer\n'
        'def f(rec):\n'
        '    record_writer.RecordWriter().write([rec], org_id="o", graph_id="g")\n'),
    "replay": (
        'from . import record_projection\n'
        'def f(rec, conn):\n'
        '    record_projection.replay([rec], conn, org_id="o", graph_id="g")\n'),
    "replay-plan": (
        'from . import record_projection\n'
        'def f(rec):\n'
        '    record_projection.replay_plan([rec], org_id="o", graph_id="g")\n'),
}


@pytest.mark.parametrize("spelling", sorted(_DOOR_SPELLINGS))
def test_the_position_rule_fires_on_every_spelling_of_a_new_door(wiring, spelling):
    """The rule must FIRE on a door that does not exist yet (#9231 review P2).

    `position_problems == []` on the real tree only proves the three existing
    doors COMPLY — a rule mutated to `return []` stayed green, because nothing
    ever fed it a violating call. Each spelling below is a real way to write a
    fourth door, and each omits `position`: the invented `journal_event.seq`
    that collides with a later replay's numbering on `(org_id, graph_id, seq)`
    in silence. `replay` is the function the parameter actually lives on, so a
    door spelled that way used to escape BOTH claims of the gate.
    """
    check, _, _ = wiring
    rel = "tortoise/a_new_door.py"
    tree = ast.parse(_DOOR_SPELLINGS[spelling], filename=rel)
    problems = check.position_problems_for_module(tree, rel)
    assert problems, f"{spelling}: the position rule did not fire"
    assert "position=False" in problems[0], problems[0]

    compliant = _DOOR_SPELLINGS[spelling].replace(
        'graph_id="g"', 'graph_id="g", position=False')
    assert check.position_problems_for_module(
        ast.parse(compliant, filename=rel), rel) == [], (
        f"{spelling}: a compliant call must not be reported")

    if spelling != "replay-plan":
        # Claim 1 must SEE the same call: a spelling invisible to both checks is
        # how a fourth door writes rows while the gate reports WIRED.
        assert check._record_calls(tree), (
            f"{spelling}: claim 1 is blind to this spelling too")


def test_the_declared_gap_is_pinned_and_a_stale_one_fails_the_gate(wiring,
                                                                   monkeypatch):
    """`DECLARED_GAPS` is the ONE lever that can turn this gate from exit 1 to 0.

    Exempting a genuinely missing writer (simulated: `point`) removed the only
    failure the epistemic layer produced, and the tool then printed `WIRED`
    with every test green (#9231 review P2). So the exempted set is pinned
    exactly, each entry must name its tracker, and a STALE exemption — a table
    that has since gained a writer — is a gate FAILURE rather than a permanent
    licence.
    """
    check, _, report = wiring
    assert set(check.DECLARED_GAPS) == {"journal_event"}, sorted(check.DECLARED_GAPS)
    assert "#9190" in check.DECLARED_GAPS["journal_event"]
    assert [gap["table"] for gap in report["declared_gaps"]] == ["journal_event"]

    stale = dict(check.DECLARED_GAPS)
    stale["point"] = "a hurried exemption that would hide the epistemic layer"
    monkeypatch.setattr(check, "DECLARED_GAPS", stale)
    code, stale_report = check.check()
    assert code == 1, f"a stale exemption was accepted as {stale_report['verdict']}"
    assert any("STALE" in gap for gap in stale_report["gaps"]), stale_report["gaps"]


def test_the_wiring_gate_parses_each_package_module_once_per_check(wiring):
    """One `check()` runs four module rules over 414 files (#17750).

    At base each rule re-read and re-parsed every package module, so one
    `check()` parsed the tree four times and four checks in the required
    `test-record-postgres` invocation consumed ~190 s of its 12-minute budget.
    The shared scan must parse each module once; only the dedicated record-door
    rules (which read `record_writer.py` directly) and the chokepoint rule (which
    reads `live_write.py` directly) may add direct reads.
    """
    module, code, report = wiring
    assert (code, report["verdict"]) == (0, "WIRED"), report
    counts = Counter(module._parse_calls)
    allowed = {"tortoise/record_writer.py": 3, "tortoise/live_write.py": 2}
    for path in module._iter_package_modules():
        rel = path.relative_to(REPO_ROOT).as_posix()
        assert counts.get(rel, 0) <= allowed.get(rel, 1), (
            f"{rel}: parsed {counts.get(rel, 0)} times in one check() — repeated "
            "AST analysis (#17750)")
    for rel in ("tortoise/sdk.py", "tortoise/hosted_api.py"):
        assert counts.get(rel) == 1, (
            f"{rel}: expected one parse per check(), got {counts.get(rel)}")


def test_check_reports_each_scan_rule_from_one_package_pass(
        wiring, tmp_path, monkeypatch):
    """Every per-module rule's findings must flow through `check()` (#17750).

    Deleting any slice-extend branch of the shared scan must turn this red, not
    leave the real tree's `WIRED` leg green.
    """
    module, _, _ = wiring
    pkg = tmp_path / "tortoise"
    pkg.mkdir()
    (pkg / "bad_position.py").write_text(
        'from . import record_writer\n'
        'def f(rec):\n'
        '    record_writer.write_records([rec], org_id="o", graph_id="g")\n',
        encoding="utf-8")
    (pkg / "bad_ordinal.py").write_text(
        'from . import record_writer\n'
        'def f(rec):\n'
        '    record_writer.write_live_record(rec)\n',
        encoding="utf-8")
    (pkg / "bad_skip.py").write_text(
        'from . import record_writer\n'
        'def f(rec, seq):\n'
        '    record_writer.write_live_record(rec, seq=seq)\n',
        encoding="utf-8")
    (pkg / "bad_replay.py").write_text(
        'from . import record_projection\n'
        'def f(rec):\n'
        '    record_projection.replay([rec], conn=None, org_id="o", graph_id="g")\n',
        encoding="utf-8")
    monkeypatch.setattr(module, "PACKAGE", pkg)
    monkeypatch.setattr(module, "REPO_ROOT", tmp_path)
    code, report = module.check()
    assert (code, report["verdict"]) == (1, "NOT WIRED"), report
    problems = "\n".join(report["position_problems"])
    assert "tortoise/bad_position.py:" in problems, problems
    assert "write_records(…)" in problems, problems
    assert "tortoise/bad_ordinal.py:" in problems, problems
    assert "without `seq=`" in problems, problems
    assert "tortoise/bad_skip.py:" in problems, problems
    assert "without `journal_skipped=`" in problems, problems
    assert "tortoise/bad_replay.py:" in problems, problems
    assert "calls replay(…)" in problems, problems
    callers = {caller["module"] for caller in report["production_callers"]}
    assert {
        "tortoise/bad_position.py",
        "tortoise/bad_ordinal.py",
        "tortoise/bad_skip.py",
        "tortoise/bad_replay.py",
    } <= callers, callers


def test_check_rereads_the_tree_and_resets_the_scan_scope(
        wiring, tmp_path, monkeypatch):
    """No cross-call scan cache and no leaked temp scope into direct calls.

    A valid temp package is WIRED; mutating its door in place flips the next
    `check()` to NOT WIRED, and mutating the copied chokepoint's cutover decision
    flips it through the chokepoint prepend. After the temp-package check and
    monkeypatch undo, a direct rule call must read the real tree, not the temp
    scope (#17750).
    """
    module, _, _ = wiring
    pkg = tmp_path / "tortoise"
    pkg.mkdir()
    for name in ("record_writer.py", "live_write.py"):
        (pkg / name).write_text(
            (REPO_ROOT / "tortoise" / name).read_text(encoding="utf-8"),
            encoding="utf-8")
    door = pkg / "temp_door.py"
    (pkg / "stub.py").write_text("def stub():\n    return 1\n",
                                   encoding="utf-8")
    good = (
        "from . import record_writer\n\n"
        "def door(record, seq, journal_skipped):\n"
        "    return record_writer.write_live_record(\n"
        "        record, seq=seq, journal_skipped=journal_skipped)\n")
    door.write_text(good, encoding="utf-8")
    parse_calls: list[str] = []
    real_parse = module.ast.parse

    def counted_check():
        parse_calls.clear()

        def counting_parse(source, filename="<unknown>", *args, **kwargs):
            parse_calls.append(str(filename))
            return real_parse(source, filename, *args, **kwargs)

        module.ast.parse = counting_parse
        try:
            return module.check()
        finally:
            module.ast.parse = real_parse

    with monkeypatch.context() as scope:
        scope.setattr(module, "PACKAGE", pkg)
        scope.setattr(module, "REPO_ROOT", tmp_path)
        code, report = counted_check()
        assert (code, report["verdict"]) == (0, "WIRED"), report
        # A second check on the UNCHANGED package must re-read it: a cross-call
        # cache (even one keyed by mtime/size/content) would parse the unchanged
        # files zero times and must fail here.
        code, report = counted_check()
        assert (code, report["verdict"]) == (0, "WIRED"), report
        assert {"tortoise/stub.py", "tortoise/temp_door.py"} <= set(parse_calls), (
            parse_calls)
        door.write_text(
            good.replace(", journal_skipped=journal_skipped", ""),
            encoding="utf-8")
        code, report = counted_check()
        assert (code, report["verdict"]) == (1, "NOT WIRED"), report
        assert any("journal_skipped" in p for p in report["position_problems"]), (
            report["position_problems"])
        door.write_text(good, encoding="utf-8")
        live = pkg / "live_write.py"
        source = live.read_text(encoding="utf-8")
        old = "    journal_skipped = _record_owns_position(durable=durable, tenant=tenant)"
        assert old in source
        live.write_text(source.replace(old, "    journal_skipped = False", 1),
                        encoding="utf-8")
        code, report = counted_check()
        assert (code, report["verdict"]) == (1, "NOT WIRED"), report
        assert any("record_owns_position" in p
                   for p in report["position_problems"]), report["position_problems"]
    callers, parse_problems = module.find_production_callers()
    assert parse_problems == [], parse_problems
    modules = {caller["module"] for caller in callers}
    assert "tortoise/sdk.py" in modules, modules
    assert "tortoise/temp_door.py" not in modules, modules


def test_check_reports_an_unparseable_package_module_as_cannot_answer(
        wiring, tmp_path, monkeypatch):
    """The shared scan must not swallow a parse failure (#17750)."""
    module, _, _ = wiring
    pkg = tmp_path / "tortoise"
    pkg.mkdir()
    (pkg / "broken.py").write_text("def broken(:\n", encoding="utf-8")
    monkeypatch.setattr(module, "PACKAGE", pkg)
    monkeypatch.setattr(module, "REPO_ROOT", tmp_path)
    code, report = module.check()
    assert (code, report["verdict"]) == (2, "CANNOT ANSWER"), report
    assert any("tortoise/broken.py" in p and "could not be parsed" in p
               for p in report["parse_problems"]), report["parse_problems"]


# ════════════════════════════════════════════════════════════════════════════
# 1c. The schema the writer PARSES must exist where the writer is INSTALLED
# ════════════════════════════════════════════════════════════════════════════


def test_the_record_schema_ships_with_the_wheel():
    """A wheel has no `supabase/` tree, so the migrations must ship IN the package.

    `record_projection.table_columns()` READS the schema rather than restating
    the columns (a second declaration is the one that goes stale), and a wheel
    ships no `supabase/`. Measured consequence before this: in a wheel install
    `table_columns()` raised before the first statement, so EVERY armed live
    write failed `write_failed` — the record stayed empty while this PR's own
    static gate certified it green (#9231 review P2).

    Verified against the real build too: `uv build --wheel` then
    `zipfile.namelist()` contains the seven
    `tortoise/record_migrations/*_record_*.sql` files.

    The MANIFEST line is the SAME trap one level down, and it was measured
    missing here (#9231 review P2): the discovery stub is owned by no package
    (`package-dir` remaps the package's sources to `supabase/migrations`), so an
    sdist built without `include tortoise/record_migrations/__init__.py` carries
    the 7 SQL files and NOT the stub — and a wheel rebuilt from that sdist finds
    no `tortoise.record_migrations` package and ships ZERO schema. That is the
    `tortoise/packs` G1 silent-empty class, on the path whose only consumer is
    the writer itself. Mutation check: deleting the MANIFEST line fails here.
    """
    with open(REPO_ROOT / "pyproject.toml", "rb") as fh:
        conf = tomllib.load(fh)["tool"]["setuptools"]
    assert conf["package-dir"]["tortoise.record_migrations"] == "supabase/migrations"
    patterns = conf["package-data"]["tortoise.record_migrations"]
    for name in record_projection.RECORD_MIGRATIONS:
        assert any(fnmatch.fnmatch(name, pattern) for pattern in patterns), (
            f"{name} is not matched by {patterns} — a wheel install would not "
            "ship the schema its own writer parses")
    assert (REPO_ROOT / "tortoise" / "record_migrations" / "__init__.py").exists(), (
        "the discovery stub is what makes `packages.find` see the mapped package")
    manifest = (REPO_ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    assert "include tortoise/record_migrations/__init__.py" in manifest, (
        "without the MANIFEST include the sdist drops the discovery stub, and a "
        "wheel rebuilt from that sdist ships NO record schema at all")


def test_the_schema_resolves_without_the_repo_checkout(monkeypatch, tmp_path):
    """`table_columns()` must work where `supabase/` does not exist (`site-packages`).

    Before this, `_migrations_dir()` was `REPO_ROOT/supabase/migrations` and
    nothing else, so the wheel's copy was never read even when present.
    """
    repo_dir = REPO_ROOT / "supabase" / "migrations"
    site = tmp_path / "site-packages"
    packaged = site / "tortoise" / "record_migrations"
    packaged.mkdir(parents=True)
    for name in record_projection.RECORD_MIGRATIONS:
        shutil.copy(repo_dir / name, packaged / name)
    # ⛔ THE TWO COPIES MUST DIFFER, or this pin cannot tell which one was read
    # (#4625 review, F2). With byte-identical trees a read that silently answered
    # from the repo checkout — or from a resident entry resolved before the
    # monkeypatch — returns the same columns and the assertion passes for the wrong
    # reason. A column that exists ONLY in the wheel's copy makes the resolution
    # observable.
    wheel_only = packaged / record_projection.RECORD_MIGRATIONS[-1]
    wheel_only.write_text(
        wheel_only.read_text(encoding="utf-8")
        + "ALTER TABLE public.point ADD COLUMN wheel_probe_column text;\n",
        encoding="utf-8")

    monkeypatch.setattr(record_projection, "REPO_ROOT", site)
    monkeypatch.setattr(record_projection, "PACKAGED_MIGRATIONS", packaged)
    assert record_projection._migrations_dir() == packaged
    # ⛔ THE RESIDENT ENTRY MUST BE DROPPED FIRST (#4625). `table_columns()` on a
    # process whose schema was already resolved answers from `_RESIDENT_SCHEMA`,
    # which is never revalidated by design — so without this release the monkeypatch
    # above is INERT (the pin passes off the repo tree and stops proving that a
    # wheel can read its own copy at all), and if this WERE the first consult the
    # resolution would bind the resident entry to `tmp_path` and hand every later
    # schema read in the process a directory that no longer exists. The release is
    # what makes the read below a real resolution of the patched tree.
    record_projection._release_schema_cache()
    try:
        columns = record_projection.table_columns()
        assert "point" in columns and "props" in columns["point"], sorted(columns)
        assert "wheel_probe_column" in columns["point"], (
            "`table_columns()` answered without the column that exists ONLY in the "
            "installed copy, so the parse came from somewhere else — the repo "
            "checkout, or a resident entry resolved before this test patched the "
            "resolver. Either way a wheel install would ship a writer that cannot "
            "read its own schema.")
    finally:
        # …and the `tmp_path` resolution does not outlive this test either: the
        # cache is process-global, and a leaked entry is a silent state leak into
        # every later schema read in this shard.
        record_projection._release_schema_cache()

    # The CHECKOUT still WINS at RESOLUTION time — it is what gets read ONCE and
    # then served for the life of the process. ⛔ It is no longer a per-call
    # freshness guarantee: since #4625 the resident schema is not re-read, so an
    # edit to these files is seen only after `_release_schema_cache()`. The
    # assertion below checks the RESOLUTION ORDER, which is all it ever checked.
    monkeypatch.setattr(record_projection, "REPO_ROOT", REPO_ROOT)
    assert record_projection._migrations_dir() == repo_dir


# ════════════════════════════════════════════════════════════════════════════
# 2. Unarmed is byte-identical — the deployment that has not armed the record
# ════════════════════════════════════════════════════════════════════════════


def test_an_unarmed_capture_opens_no_record_connection(capture_sdk, no_record_dsn,
                                                       monkeypatch):
    """No DSN ⇒ no connection, no plan, no exception: §2.0's sequence."""
    def _must_not_connect(dsn):                      # pragma: no cover - asserted
        raise AssertionError(f"the record is unarmed but connected to {dsn!r}")

    monkeypatch.setattr(record_writer, "_default_connect", _must_not_connect)
    sdk, _journal = capture_sdk()
    before = dict(monitoring.record_write_failure_counts())
    receipt = sdk._capture_session([
        {"role": "user", "content": "We chose FalkorDB for the hot cache."},
        {"role": "assistant", "content": "Noted."},
    ])
    assert receipt["ok"] is True
    # A DELTA, not process-global equality (#9231 review P2): the counter is a
    # module-level Prometheus Counter, so `== {}` would only hold while no other
    # file in the suite arms the record — an accident, not the claim.
    after = dict(monitoring.record_write_failure_counts())
    assert after == before, (before, after)


# ════════════════════════════════════════════════════════════════════════════
# 3. Armed but unattributed — refused, counted, never guessed (#9192)
# ════════════════════════════════════════════════════════════════════════════


def test_an_armed_capture_without_a_tenant_is_refused_and_counted(
        capture_sdk, monkeypatch):
    """Armed with no tenant ⇒ REFUSED (counted `no_tenant`), never filed blind.

    The DSN is syntactically valid and deliberately unreachable: a refusal that
    had gone looking for a tenant's rows would first TRY to connect, so "no
    connection attempted" is what proves the refusal happened before the guess.
    """
    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record:record@127.0.0.1:1/record")

    def _must_not_connect(dsn):                      # pragma: no cover - asserted
        raise AssertionError(
            "an armed write with no tenant in scope connected to the record — "
            "the tenant was guessed"
        )

    monkeypatch.setattr(record_writer, "_default_connect", _must_not_connect)
    sdk, _journal = capture_sdk()
    # A DELTA, not a process-global `>=` (#9231 review P2): the counter is a
    # module-level Prometheus Counter, so `>= 1` would pass on some OTHER
    # test's refusal — an accident, not this claim.
    before = dict(monitoring.record_write_failure_counts())
    receipt = sdk._capture_session([
        {"role": "user", "content": "We chose FalkorDB for the hot cache."},
        {"role": "assistant", "content": "Noted."},
    ])
    assert receipt["ok"] is True
    after = dict(monitoring.record_write_failure_counts())
    assert after.get("no_tenant", 0) > before.get("no_tenant", 0), (before, after)
    assert after.get("write_failed", 0) == before.get("write_failed", 0), after


def test_the_single_tenant_environment_pair_resolves_a_tenant(capture_sdk,
                                                              monkeypatch):
    """The single-tenant arming surface (#9078 scope decision 3, #9192).

    Without it, arming the record needs a code change at every call site — which
    is how a capability ends up with no production caller again. A request scope
    always wins over the pair: env is process-global, so it is the same single
    value for every tenant the process serves (#9192).

    ⛔ AND the pair only counts on a deployment that DECLARED it serves one
    graph: undeclared (the default) the pair is ignored, so a multi-tenant
    process cannot arm the record by setting two environment variables. The
    undeclared leg is pinned first, and by its own test too
    (``tests/test_9192_tenant_armed_by_request.py``) — a default that silently
    flipped would make this one pass while the hazard came back.
    """
    monkeypatch.delenv(record_writer.RECORD_ORG_ENV, raising=False)
    monkeypatch.delenv(record_writer.RECORD_GRAPH_ENV, raising=False)
    monkeypatch.delenv(record_writer.RECORD_SINGLE_TENANT_ENV, raising=False)
    assert record_writer.record_tenant() is None
    monkeypatch.setenv(record_writer.RECORD_ORG_ENV, "org-from-env")
    assert record_writer.record_tenant() is None, "a HALF pair must not be a tenant"
    monkeypatch.setenv(record_writer.RECORD_GRAPH_ENV, "graph-from-env")
    assert record_writer.record_tenant() is None, (
        "a process that has not declared itself single-tenant must not be "
        "armable by a process-global env pair")
    monkeypatch.setenv(record_writer.RECORD_SINGLE_TENANT_ENV, "1")
    assert record_writer.record_tenant() == ("org-from-env", "graph-from-env")
    with use_record_tenant("org-scoped", "graph-scoped"):
        assert record_writer.record_tenant() == ("org-scoped", "graph-scoped")
    assert record_writer.record_tenant() == ("org-from-env", "graph-from-env")
    # ⛔ `current_record_tenant()` is the SCOPE only — its `None` is NOT the
    # refusal an armed write reads (#9231 review P2). It returned None while
    # `record_tenant()` resolved the env pair, so the docstring that called its
    # None "a REFUSAL for an armed write" was false: a caller asking it "would
    # my armed write be refused?" got the wrong answer while the write
    # proceeded under the env tenant. `record_tenant()` is the one whose None
    # means refusal.
    assert record_writer.current_record_tenant() is None
    assert record_writer.record_tenant() is not None


def test_env_example_declares_the_record_tenant_pair():
    """``.env.example`` IS this repo's env contract (``AGENTS.md``).

    #9231 review P2: the record block documents the DSN across 28 lines and
    named NOTHING about the tenant pair — the surface that decides whether an
    armed write is filed or refused. `git grep` for the pair over `.env.example`,
    `.github/`, `docs/` and `config/` returned nothing, so the only prose
    describing it was the `no_tenant` warning an operator reads AFTER the
    refusal. The PR's own argument for the pair is discoverability ("without it,
    arming the record would require a code change at every call site"), which
    the DSN-only block defeated. Same pin shape as
    ``test_bm25_lexical_8488.py::test_env_example_declares_the_bm25_arm_switch``.

    #9192: the block must also carry the DECLARATION that makes the pair a
    valid answer. Documenting only the pair is actively wrong here now — an
    operator who copies it onto a multi-tenant process would expect rows and
    get refusals, with the explanation living only in a warning they have not
    read yet.
    """
    env = (REPO_ROOT / ".env.example").read_text()
    for name in (record_writer.RECORD_ORG_ENV, record_writer.RECORD_GRAPH_ENV,
                 record_writer.RECORD_SINGLE_TENANT_ENV,
                 # #12894: the allocate switch decides whether EVERY write on a
                 # graph is refused, so it belongs in the same contract as the
                 # tenant pair. Added here in the same commit as the declaration
                 # — the tuple is hand-maintained, so a declaration alone would
                 # drift silently.
                 record_writer.RECORD_ALLOCATE_ENV,
                 # #13345 review P2: `RECORD_JOURNAL_ENV` is the ONLY record
                 # switch that decides whether the dense leg can be served from
                 # the record at all, and it shipped with no declaration — the
                 # operator's only prose about it was the runtime warning they
                 # read AFTER the fall-back. Same tuple, same reason.
                 record_vector.RECORD_JOURNAL_ENV):
        assert name in env, (
            f"{name} (the #9078 single-tenant arming surface) decides whether an "
            "armed record write is filed or refused, and is not declared in "
            ".env.example")
        declared = [line for line in env.splitlines()
                    if line.strip() in (f"# {name}=", f"{name}=")
                    or line.strip().startswith((f"# {name}=", f"{name}="))]
        assert declared, (
            f"{name} must be shown as a commented assignment (the example form "
            "an operator copies), not just named in prose")
        # #9192 review D4: showing a VALUE that resolves to the OPPOSITE of the
        # instruction two lines above it is worse than showing none — `=0`/`=no`
        # pass a startswith check and mean "multi-tenant" to `env_flag`. So the
        # shipped example's value is resolved by the SAME reader the code uses.
        for line in declared:
            value = line.strip().split("=", 1)[1].strip()
            if name == record_writer.RECORD_SINGLE_TENANT_ENV:
                from tortoise.env_truthy import env_flag_from_value
                assert env_flag_from_value(value, False) is True, (
                    f".env.example ships {name}={value!r}, which the code reads "
                    "as NOT single-tenant — the example would declare the "
                    "opposite of the instruction beside it")
            else:
                assert value == "", (
                    f"{name} must be shown empty in .env.example: an example "
                    f"tenant id is a value an operator can ship by accident "
                    f"(read {value!r})")
    # The seam's connect bound is named where the DSN is documented; the block
    # must not go back to claiming the DSN is handed over untouched.
    assert "CONNECT_TIMEOUT_SECONDS" in env, (
        ".env.example must name the seam's own connect bound — the DSN block "
        "otherwise reads as if libpq's wait-forever default still applied")
    assert "sets no\n# timeout of its own" not in env, (
        ".env.example claims the seam sets no timeout of its own; it sets "
        "record_writer.CONNECT_TIMEOUT_SECONDS")


def test_an_armed_capture_without_a_journal_is_counted_not_silent(
        capture_sdk, monkeypatch):
    """A journal-less deployment with an armed record is a NAMED misconfiguration.

    `tortoise/config.py` supports the journal-less lane by design, so an
    operator can arm the record and forget the journal — and then nothing is
    written and NOTHING could heal it later, because the record's sustainable
    source is the journal. Silent would be the #9078 hole wearing a green
    health check.
    """
    monkeypatch.setattr(record_writer, "_default_connect",
                        lambda dsn: pytest.fail("connected with no journal"))
    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record:record@127.0.0.1:1/record")
    sdk, _journal = capture_sdk(journal=False)
    before = dict(monitoring.record_write_failure_counts())
    receipt = sdk._capture_session([
        {"role": "user", "content": "We chose FalkorDB for the hot cache."},
        {"role": "assistant", "content": "Noted."},
    ])
    assert receipt["ok"] is True
    after = dict(monitoring.record_write_failure_counts())
    assert after.get("no_journal", 0) > before.get("no_journal", 0), after


# ════════════════════════════════════════════════════════════════════════════
# 4. The live path writes layer 1 from the JOURNAL'S OWN position (#9190)
# ════════════════════════════════════════════════════════════════════════════


def test_the_live_path_writes_the_journals_own_position(wiring, tmp_path):
    """Layer 1 is written by production traffic, keyed on the append's ordinal.

    #9190 landed the ordinal (`EventLog.append` returns the record's position;
    `EventLog.position()` exposes the count), which closes the premise this PR
    was branched on: that the live chokepoint had no number to record. So the
    live door must CARRY it (`write_live_record(seq=…)`) and bind
    `position=seq is not None` — a literal `False` (the old deferral) leaves
    `public.journal_event` and the `public.record_event_stream` view over it
    empty on every live write, and a literal `True` invents a number for a log
    that reported none and collides with a later replay's numbering in silence.

    Three surfaces, because each alone is weak: the append really returns a
    position, the seam really threads it into the plan, and the gate refuses a
    door that drops either half.
    """
    from tortoise.log import EventLog

    _, code, report = wiring
    assert report["position_problems"] == [], report["position_problems"]
    assert code == 0, (code, report)
    assert record_writer.POSITION_ORDINAL_SOURCE == "#9190"

    # (a) the journal really reports an ordinal, and it is the replay's seq.
    #     `EventLog.scratch(tmp_path/…)`, never a fixed path: this file asserts
    #     ABSOLUTE positions, so a journal at a world-shared location (the
    #     previous `/tmp/w9078-position.jsonl`) let two concurrent lanes append
    #     into one file and read each other's numbering — and the unlink a peer
    #     lane performed mid-test deleted the file under this one. `scratch()`
    #     is also this file's own convention for a throwaway log, and it is what
    #     the detector at `SCRATCH_JOURNAL_ROOTS` would demand of `tortoise/`.
    log = EventLog.scratch(tmp_path / "position.jsonl")
    first = log.append({"type": "SourceCreated", "id": "s1"})
    second = log.append({"type": "SourceCreated", "id": "s2"})
    assert (first, second) == (1, 2), (first, second)
    assert log.position() == 2, log.position()

    # (b) the seam's `seq` is the row's key: the SAME record gets the number the
    # append gave it, and omitting the ordinal writes no row at all
    record = {"type": "PointAdded", "ts": "2026-10-19T00:00:00Z", "id": "p1",
              "point": {"id": "p1", "content": "a claim", "pointKind": "claim"}}
    plan = record_projection.replay_plan([record], org_id="o", graph_id="g",
                                        start_seq=7)
    position_rows = [s for s in plan if "journal_event" in s.sql]
    assert len(position_rows) == 1, position_rows
    assert 7 in position_rows[0].params, position_rows[0].params
    without = record_projection.replay_plan(
        [record], org_id="o", graph_id="g", position=False)
    assert not [s for s in without if "journal_event" in s.sql]
    # The layer rows are unaffected — the position row is bookkeeping ABOUT them.
    assert [s for s in without if "journal_event" not in s.sql] == [
        s for s in plan if "journal_event" not in s.sql
    ]


def test_the_live_door_rule_fires_when_the_ordinal_is_dropped(wiring):
    """The gate reds a live door that defers, invents, or drops the ordinal.

    Driven through the REAL rule on a SUPPLIED source, because that is the only
    shape that proves it fires: the rule's body reduced to `return []` (or
    either `problems.append` block deleted) leaves every assertion about the
    COMPLYING tree green, so a leg that merely asserts `[]` there — or that
    re-derives the condition from `_is_position_from_ordinal` /
    `_references_ordinal` — certifies nothing about the gate (#9307 review F1).
    The sibling `test_the_position_rule_fires_on_every_spelling_of_a_new_door`
    drives `position_problems_for_module` for the same reason.
    """
    module, _, _ = wiring
    source = (
        "from tortoise import record_writer\n"
        "def write_live_record(record, *, durable=False, seq=None, "
        "allocate=False):\n"
        "    return record_writer.write_records([record], org_id='o', "
        "graph_id='g', %s)\n"
    )
    good = "position=seq is not None, first_seq=seq if seq is not None else 1"
    # the real tree complies, through the same code path
    assert module.live_door_writes_the_journals_position() == []
    assert module.live_door_writes_the_journals_position(
        _live_door_source()) == [], (
        "the injected seam and the real-tree default disagree — the rule must "
        "read the same door both ways")
    problems = module.live_door_writes_the_journals_position(source % good)
    assert problems == [], (good, problems)

    # RE-DERIVED for #12894: there is a SECOND honest source of a position — the
    # record's own allocator — and the gate must accept it exactly when the same
    # call binds `allocate=`. Accepting the expression ALONE would let a body
    # that never receives `allocate` write `position=True` and invent a number.
    #

    # ⛔ AND THE WATERMARK IS PART OF THAT ARM (#12894 review cycle 1, P1).
    # `replay_plan` REFUSES `allocate=True` with a caller watermark, and every
    # production site has a `seq` from `log.append`, so a body that forwards it
    # beside `allocate=allocate` refuses EVERY write on a cut-over door. The
    # gate blessed that body before this arm existed — a FALSE PASS on the one
    # check whose job is to stop an invented ordinal.
    allocator = ("position=True if allocate else seq is not None, "
                 "first_seq=1 if allocate else seq if seq is not None else 1, "
                 "allocate=allocate")
    assert module.live_door_writes_the_journals_position(
        source % allocator) == [], (
        "the gate rejects the allocator arm — the honest #12894 spelling")

    forwarding = ("position=True if allocate else seq is not None, "
                  "first_seq=seq if seq is not None else 1, allocate=allocate")
    forwarded = module.live_door_writes_the_journals_position(
        source % forwarding)
    assert forwarded and "first_seq" in forwarded[0], (
        "the gate accepts `first_seq=<the journal's ordinal>` beside "
        f"`allocate=`, which `replay_plan` refuses at every cut-over door: "
        f"{forwarded}")
    # ⛔ AND THE ARM IS "AN `allocate=` KEYWORD IS PRESENT", NOT "ITS VALUE IS
    # NAMED `allocate`" (review cycle 3, P1). Recognising the NAME let four
    # ordinary spellings fall through to the derived arm and be blessed as WIRED
    # while `replay_plan` refuses the same call — measured, `[]` for each:
    # `allocate=True`, `allocate=use_cursor`, `allocate=self._a`,
    # `allocate=bool(allocate)`. A rule that has to recognise the spelling of a
    # VALUE is defeated by any edit to that expression, and the refusal it misses
    # is "every write at cut-over fails". All four must RED, on the ORDINAL pair.
    for spelling in ("allocate=True", "allocate=use_cursor",
                     "allocate=self._a", "allocate=bool(allocate)"):
        fired = module.live_door_writes_the_journals_position(
            source % ("position=seq is not None, "
                      "first_seq=seq if seq is not None else 1, " + spelling))
        assert fired, (
            f"the gate blessed the ORDINAL pair beside `{spelling}` — "
            "`replay_plan` refuses an allocating call with a caller watermark, "
            "so this body writes nothing at cut-over")
    unbound = ("position=True if allocate else seq is not None, "
               "first_seq=seq if seq is not None else 1")
    fired = module.live_door_writes_the_journals_position(source % unbound)
    assert fired and "position=" in fired[0], (
        "the gate accepts an allocator-shaped `position=` from a call that "
        f"never binds `allocate=` — an invented number: {fired}")

    for spelling, why, names in (
        ("position=False, first_seq=seq", "the pre-#9190 deferral", "position="),
        ("position=True, first_seq=seq", "an invented number", "position="),
        ("position=seq is not None, first_seq=1", "a dropped ordinal",
         "first_seq="),
        ("position=seq is not None", "a missing ordinal", "first_seq="),
        # mentions the ordinal without USING it: `any(Name(id='seq'))` accepted
        # this, and it keys EVERY position row at seq 1 — one row for a whole
        # journal under `ON CONFLICT DO NOTHING`
        ("position=seq is not None, first_seq=1 if seq is not None else 1",
         "an expression that only mentions the ordinal", "first_seq="),
    ):
        fired = module.live_door_writes_the_journals_position(source % spelling)
        assert fired, f"{why}: the rule accepted {spelling!r}"
        assert names in fired[0], (
            f"{why}: the rule fired but blamed the wrong half — expected "
            f"{names!r} in {fired[0]!r}")


def _live_door_source() -> str:
    """The real live-door module's text, for the injected-seam equivalence leg."""
    return (REPO_ROOT / "tortoise" / "record_writer.py").read_text(encoding="utf-8")


#: Ways a `write_live_record(…)` call can carry — or fail to carry — the
#: ordinal. Every entry but `honest` must be reported (#9307 review F2).
_CALL_SITE_SPELLINGS = {
    "dropped": (
        'from . import record_writer\n'
        'def _emit_event(self, record, log):\n'
        '    seq = log.append(record)\n'
        '    record_writer.write_live_record(record, durable=True)\n'),
    "none": (
        'from . import record_writer\n'
        'def _emit_event(self, record, log):\n'
        '    seq = log.append(record)\n'
        '    record_writer.write_live_record(record, durable=True, seq=None)\n'),
    "literal": (
        'from . import record_writer\n'
        'def _emit_event(self, record, log):\n'
        '    seq = 1\n'
        '    record_writer.write_live_record(record, durable=True, seq=seq)\n'),
    "optional-parameter": (
        'from . import record_writer\n'
        'def _write_record_projection(self, record, seq=None):\n'
        '    record_writer.write_live_record(record, durable=True, seq=seq)\n'),
    "unreadable": (
        'from . import record_writer\n'
        'def _emit_event(self, record, seq):\n'
        '    def inner():\n'
        '        record_writer.write_live_record(record, seq=seq)\n'
        '    return inner\n'),
    "honest": (
        'from . import record_writer\n'
        'def _emit_event(self, record, log):\n'
        '    seq = log.append(record)\n'
        '    record_writer.write_live_record(record, durable=True, seq=seq)\n'),
    "honest-forward": (
        'from . import record_writer\n'
        'def _write_record_projection(self, record, seq):\n'
        '    record_writer.write_live_record(record, durable=True, seq=seq)\n'),
    # The append's RECEIVER has to be the journal (#9307 review I1). A list's
    # `append` also matches the name, and returns `None` at runtime — which this
    # door turns into `position=False`, i.e. layer 1 silently empty, with no
    # error and no counter. Accepted by the rule before the receiver is checked.
    "list-append": (
        'from . import record_writer\n'
        'def _emit_event(self, record):\n'
        '    seq = self._pending.append(record)\n'
        '    record_writer.write_live_record(record, durable=True, seq=seq)\n'),
    # ... and the ASSIGNMENT scan has to stay in the door's own scope. A nested
    # helper that happens to append must not make an outer COMPUTED `seq` look
    # like the journal's ordinal (#9307 review I1).
    "computed-nested-append": (
        'from . import record_writer\n'
        'def _emit_event(self, record):\n'
        '    seq = self._counter + 1\n'
        '    def inner():\n'
        '        seq = log.append(record)\n'
        '        return seq\n'
        '    record_writer.write_live_record(record, durable=True, seq=seq)\n'),
    # The three receiver spellings the SHIPPED doors actually use
    # (`log` in sdk.py, `self.log` in api.py, `api.log` in mining.py), so the
    # receiver allow-list cannot tighten into a false red on the real tree.
    "honest-self-log": (
        'from . import record_writer\n'
        'def _emit_event(self, record):\n'
        '    seq = self.log.append(record)\n'
        '    record_writer.write_live_record(record, durable=True, seq=seq)\n'),
    "honest-api-log": (
        'from . import record_writer\n'
        'def _emit_event(self, api, record):\n'
        '    seq = api.log.append(record)\n'
        '    record_writer.write_live_record(record, durable=True, seq=seq)\n'),
}


@pytest.mark.parametrize("spelling", sorted(_CALL_SITE_SPELLINGS))
def test_the_ordinal_argument_rule_fires_on_every_way_a_door_drops_it(
        wiring, spelling):
    """`seq` defaults to None, so a call site that omits it is SILENT (#9190).

    `write_live_record(record)` is valid Python: it takes `position=False`, writes
    no position row, and leaves layer 1 empty on a live write — the defect this
    change closes, with `record_wiring_check` still printing WIRED, because the
    body-only rule above only certifies that the door USES what it is given
    (#9307 review F2). Every spelling here is a way to lose it; the `honest`
    ones prove the rule is not simply refusing all call sites — including the
    three receiver spellings the shipped doors use.

    Two of them are fail-OPENS the rule admitted until it checked the append's
    receiver and the assignment's scope (#9307 review I1): a list `append`
    (returns `None`) and an outer computed `seq` shadowed by a nested helper's
    append. Both certified WIRED over an empty layer 1.
    """
    module, _, _ = wiring
    rel = "tortoise/a_new_door.py"
    tree = ast.parse(_CALL_SITE_SPELLINGS[spelling], filename=rel)
    problems = module.ordinal_argument_problems(tree, rel)
    if spelling.startswith("honest"):
        assert problems == [], (spelling, problems)
        return
    assert problems, f"{spelling}: the ordinal-argument rule did not fire"
    assert "write_live_record" in problems[0], problems[0]


def test_every_real_door_still_passes_the_ordinal(wiring):
    """The shipped seam callers, measured — the revert the rule exists to catch.

    Each module's real source is mutated to drop `seq=`, and the rule must fire
    for that exact file. This is the non-vacuity half of the leg above: it proves
    the rule sees the call sites that actually ship, not only a synthetic module.

    ⛔ #13331: the set is the seam's DIRECT callers (the chokepoint and the SDK's
    record half), not the three doors — the doors hand the ordinal to the
    chokepoint instead (see `test_only_the_shipped_package_can_satisfy_the_wiring
    _gate`). The property is unchanged: a shipped call to the seam that drops the
    ordinal is still caught.
    """
    module, _, report = wiring
    assert report["position_problems"] == [], report["position_problems"]
    for rel in ("tortoise/sdk.py", "tortoise/live_write.py"):
        source = (REPO_ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel)
        assert module.ordinal_argument_problems(tree, rel) == [], (
            f"{rel}: the shipped door is reported — the rule is wrong, not the door")
        # Locate the SEAM call itself (a module may pass `seq=seq` onward before
        # it reaches the seam, e.g. the SDK's `_write_record_projection` hop),
        # then drop the keyword from that call's OWN arguments. The call spans
        # lines once the door passes more than `durable`/`seq` (#9188's tenant
        # carrier is the first third argument), so the mutation works on the
        # call's source SEGMENT, not on its last line: a single-line mutation
        # would silently stop mutating anything the day a keyword was wrapped.
        call = next(node for node in ast.walk(tree)
                    if isinstance(node, ast.Call)
                    and module._call_name(node) == "write_live_record")
        lines = source.splitlines(keepends=True)
        first, last = call.lineno - 1, call.end_lineno - 1
        segment = "".join(lines[first:last + 1])
        assert "seq=seq" in segment, (
            f"{rel} no longer spells the ordinal the way this leg mutates it — "
            f"update the mutation, do not delete the leg: {segment!r}")
        # `seq=seq` may be the LAST argument (`seq=seq)`) or followed by another
        # keyword across the wrap (`seq=seq,\n    tenant=...)`), so drop the
        # keyword together with the separator it leaves behind — either side.
        if re.search(r"seq=seq,\s*", segment):
            mutated = re.sub(r"seq=seq,\s*", "", segment, count=1)
        else:
            mutated = re.sub(r",\s*seq=seq", "", segment, count=1)
        dropped = "".join(lines[:first]) + mutated + "".join(lines[last + 1:])
        assert dropped != source, rel
        fired = module.ordinal_argument_problems(
            ast.parse(dropped, filename=rel), rel)
        assert fired and any(f"{rel}:" in problem for problem in fired), (rel, fired)


def test_the_sdk_forwarding_hop_requires_the_ordinal(wiring):
    """The SDK's inner hop must not default `seq` to None (#9307 review F2).

    `_emit_event` hands the ordinal to `_write_record_projection`, which hands it
    to the seam — three links, one of them able to swallow it. With a default, a
    caller that forgets it takes `position=False` on a live write with no error
    and no count; required, the omission is a `TypeError` at the call site. Both
    halves are pinned: the signature, and the gate rule that made it required.
    """
    import inspect

    module, _, _ = wiring
    parameter = inspect.signature(
        TortoiseSDK._write_record_projection).parameters["seq"]
    assert parameter.default is inspect.Parameter.empty, (
        "`_write_record_projection(seq=...)` regained a default — a caller that "
        "omits it then writes no position row, silently (#9190)")
    source = (REPO_ROOT / "tortoise" / "sdk.py").read_text(encoding="utf-8")
    # The mutation targets the PARAMETER spelling and STOPS before the return
    # annotation: the pin is about `seq` having no default, and a return type
    # that changes (it is `-> Any` since #10000, so the write's outcome can travel
    # back to the capture writer and decide a store) must not make the leg miss
    # its own subject. The count assertion is what keeps the pin about the ONE
    # forwarding hop that owns the ordinal — a second spelling in sdk.py reddens
    # here instead of being mutated silently at some other site (#10024's
    # re-point, absorbed per #10021's reconciliation comment).
    #
    # ⚠️ RE-POINTED for #14002, and the reason is on the re-point: the hop gained
    # a keyword-only `journal_skipped` AFTER the ordinal, so the old target
    # (`"seq: int | None) ->"`) no longer exists. The subject is unchanged — `seq`
    # must not default — so the target stops at the comma that now separates the
    # ordinal from that flag, and the mutation inserts the default at the same
    # place. Deleting this leg instead would be the #9307 F2 defect restored.
    target = "seq: int | None, *,"
    assert source.count(target) == 1, (
        "`_write_record_projection`'s `seq` spelling moved or was copied — "
        "re-point this leg, it must mutate the ONE forwarding hop that owns the "
        f"ordinal (found {source.count(target)})")
    with_default = source.replace(target, "seq: int | None = None, *,", 1)
    fired = module.ordinal_argument_problems(
        ast.parse(with_default, filename="tortoise/sdk.py"), "tortoise/sdk.py")
    assert fired and "WITH A DEFAULT" in fired[0], fired


# ════════════════════════════════════════════════════════════════════════════
# 5. Only a JOURNAL feeds the record — a scratch buffer must never file a row
# ════════════════════════════════════════════════════════════════════════════


def test_the_seam_writes_nothing_from_a_scratch_buffer(monkeypatch):
    """`durable=False` ⇒ no connection, no row, one named DECLINE (#9231 P1/P2).

    The record is `replay(journal)`: a row whose record the journal never
    carried can be neither reproduced nor healed, so the seam must refuse it
    BEFORE opening a connection — that is what `_default_connect` raising
    proves. The count is the signal that a lane filed nothing — on the SKIP
    counter, not on `record_write_failures`, because a lane with no journal by
    design lost nothing a replay could restore (#9231 review P2).
    """
    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record:record@127.0.0.1:1/record")
    monkeypatch.setattr(record_writer, "_default_connect", lambda dsn: pytest.fail(
        "a non-durable record opened a record connection"))
    before = dict(monitoring.record_non_journal_skip_counts())
    failures_before = dict(monitoring.record_write_failure_counts())
    with use_record_tenant(ORG, GRAPH):
        _declined = record_writer.write_live_record(
            {"type": "PointAdded", "id": "p1"}, durable=False)
    # #8447: the refusal is REPORTED, not only counted — and it is not the
    # `None` an unarmed deployment returns, so the caller can tell them apart.
    assert _declined is not None and _declined.applied is False, _declined
    assert _declined.refusal == "no_durable_journal", _declined
    after = dict(monitoring.record_non_journal_skip_counts())
    failures_after = dict(monitoring.record_write_failure_counts())
    assert after.get("no_durable_journal", 0) > before.get(
        "no_durable_journal", 0), after
    assert failures_after == failures_before, (
        "a DECLINE on a no-journal-by-design lane was counted as a FAILURE — "
        f"`record_write_failures` must stay zero-meaningful: {failures_after}")


def test_the_sdk_door_reads_durability_off_its_log(capture_sdk, monkeypatch):
    """A door READS `durable`; it must not assume every `EventLog` is a journal.

    `EventLog` now declares `durable = True` explicitly rather than relying on
    the doors' `getattr(log, "durable", True)` fallback, so a log constructed
    onto a SCRATCH path can say so — which is exactly what the MCP mining
    lane's temp-file journal does (`mcp_server`, `tempfile.mkdtemp`). Before
    this, `sdk.py` and `mining.py` passed no `durable` at all, so such a buffer
    filed rows whose journal was a directory nothing references, and no replay
    could ever heal them (#9231 review P1).
    """
    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record:record@127.0.0.1:1/record")
    monkeypatch.setattr(record_writer, "_default_connect", lambda dsn: pytest.fail(
        "the SDK door filed a record from a log that declared itself a "
        "scratch buffer"))
    sdk, _journal = capture_sdk()
    log = sdk._get_event_log()
    assert log is not None, "the fixture configures a journal"
    assert log.durable is True, "a real journal is durable by default"
    log.durable = False
    before = dict(monitoring.record_non_journal_skip_counts())
    sdk._capture_session([{"role": "user", "content": "We chose FalkorDB."}])
    after = dict(monitoring.record_non_journal_skip_counts())
    assert after.get("no_durable_journal", 0) > before.get(
        "no_durable_journal", 0), after


def test_the_m2_capture_lane_never_files_a_row_its_journal_never_carried(        capture_sdk, monkeypatch):
    """The M2 extraction lane appends to a SCRATCH buffer, so it never writes.

    `TortoiseSDK._extract_session_llm` builds `EventAPI(_InMemoryEventLog())`
    ("No file I/O, no temp files", by design) and the extractor emits through
    `EventAPI._emit`. Those records are journaled NOWHERE, so with the record
    armed they used to land as rows no replay could ever correct — and the
    in-capture dedup even DELETEs a repeated Point from the graph, leaving the
    row asserting a Point the graph does not hold. Pre-fix this test fails on
    the connect assertion AND on the missing `no_durable_journal` count.

    `TORTOISE_SESSION_LLM_MOCK=1` is the existing, keyless test seam for this
    lane, so the REAL `_extract_session_llm` runs (no stub of its own body).
    """
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record:record@127.0.0.1:1/record")
    monkeypatch.setattr(record_writer, "_default_connect", lambda dsn: pytest.fail(
        "the M2 capture lane opened a record connection for a record its "
        "journal never carried"))
    sdk, _journal = capture_sdk()
    failures_before = dict(monitoring.record_write_failure_counts())
    skips_before = dict(monitoring.record_non_journal_skip_counts())
    with use_record_tenant(ORG, GRAPH):
        extracted, meta = sdk._extract_session_llm(
            [{"role": "user", "content": "We chose FalkorDB for the hot cache."},
             {"role": "assistant",
              "content": "Noted: FalkorDB holds the hot cache."}],
            "sess-m2-scratch", "2026-10-19T00:00:00+00:00")
    assert extracted, "the M2 lane must really have emitted"
    assert meta.get("mode") != "empty", meta
    skips_after = dict(monitoring.record_non_journal_skip_counts())
    failures_after = dict(monitoring.record_write_failure_counts())
    assert skips_after.get("no_durable_journal", 0) > skips_before.get(
        "no_durable_journal", 0), skips_after
    # THE (#9231 review P2) PIN: a healthy armed capture — the SDK's headline
    # API, emitted THROUGH this by-design non-journal lane — must not move the
    # FAILURE counter. Pre-fix it moved once per extracted record, so
    # `record_write_failures` could never be zero on a working armed deployment
    # and the one channel the seam adds taught operators to ignore it.
    assert failures_after == failures_before, (
        "a by-design non-journal lane counted a LOSS: the failure counter no "
        f"longer reads zero on the healthy capture path — {failures_after}")


def test_a_real_journal_is_still_durable_for_the_door(monkeypatch):
    """The gate is the log's own answer: an `EventLog` keeps writing.

    Stated so the non-durable fix cannot be read as "the API door stopped
    writing": a log with no `durable` marker (every duck-typed double, and the
    SDK's `EventLog`) is treated as a journal.
    """
    from tortoise.api import EventAPI
    from tortoise.sdk import _InMemoryEventLog

    class _Log:
        """A duck-typed log with no `durable` marker (the real `EventLog`
        shape as the door sees it: the attribute is absent, not True)."""

        def __init__(self):
            self.events = []

        def append(self, event):
            self.events.append(event)

    assert _InMemoryEventLog.durable is False
    assert getattr(_Log(), "durable", True) is True
    seen = []
    monkeypatch.setattr(record_writer, "write_live_record",
                        lambda record, **kw: seen.append(kw.get("durable")))
    api = EventAPI(_Log(), initiated_by="extractor")
    api._emit("SourceCreated", id="s1")
    assert seen == [True], seen
    assert len(api.log.events) == 1, "the append still happened"


def test_the_demo_cli_lane_files_nothing_from_a_journal_it_deletes(monkeypatch):
    """`tortoise demo` writes a temp journal and then UNLINKS it — scratch.

    `_cmd_demo` is a shipped CLI lane, and its `EventLog` points at a
    `NamedTemporaryFile` the command deletes on the next line, so a record row
    filed from it is a row no replay can ever reproduce or heal (`record !=
    replay(journal)`). It was the second scratch-journal construction site
    (the MCP mining lane's `mkdtemp()` journal is the other), and it was the
    one still answering `durable=True` because the marker lives on the LOG, not
    on the class of log the door happens to see (#9231 review P2). The writes
    happen through `EventAPI._emit`, so pre-fix this test fires the connect
    tripwire instead of counting.
    """
    from tortoise import __main__ as cli

    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record:record@127.0.0.1:1/record")
    monkeypatch.setattr(record_writer, "_default_connect", lambda dsn: pytest.fail(
        "the demo lane filed a record from the journal file it deletes"))
    before = dict(monitoring.record_non_journal_skip_counts())
    with use_record_tenant(ORG, GRAPH):
        cli._cmd_demo(None)
    after = dict(monitoring.record_non_journal_skip_counts())
    assert after.get("no_durable_journal", 0) > before.get(
        "no_durable_journal", 0), after


def test_a_scratch_event_log_is_born_non_durable(tmp_path):
    """`EventLog.scratch()` is the ONE home of the marker (#9231 review P2).

    The MCP mining lane was correct and had NO detector: deleting its
    ``log.durable = False`` line reddened nothing, so `EventLog.durable = True`
    silently took the lane back to filing rows from a directory nothing
    references — the P1 that marker exists to prevent. A construction-time
    method gives the decision one tested home instead of an inline assignment a
    refactor can drop.
    """
    from tortoise.log import EventLog

    assert EventLog(tmp_path / "journal.jsonl").durable is True
    scratch = EventLog.scratch(tmp_path / "scratch.jsonl")
    assert scratch.durable is False
    assert scratch.path == tmp_path / "scratch.jsonl"


#: The roots the scratch-journal pin WALKS. Declared here, and pinned by
#: `test_the_scratch_journal_pin_walks_every_declared_root` below, because a
#: detector whose corpus is NARROWER than its claim is how the
#: `graph-scripts/smoke_test.py` site survived: the pin said "every temp-file
#: journal" while walking `tortoise/**` only (#9231 review P2).
SCRATCH_JOURNAL_ROOTS = ("tortoise", "graph-scripts")

#: Spellings that produce a path (or a directory) nothing holds after the run.
_SCRATCH_FACTORY_NAMES = (
    "tempfile", "mkdtemp", "temporarydirectory", "temporaryfile",
)


def _scope_nodes(scope: ast.AST):
    """Every node of ONE scope, without descending into a nested scope.

    The taint below is deliberately per-scope: a name is scratch because THIS
    function bound it from `tempfile`, and a same-named local in another
    function must not inherit that (a false positive would delete a durable
    journal's marker, the opposite error).
    """
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                             ast.Lambda)):
            continue
        stack.extend(ast.iter_child_nodes(node))


def _target_names(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, (ast.Tuple, ast.List)):
        out: set[str] = set()
        for element in node.elts:
            out |= _target_names(element)
        return out
    return set()


def _scratch_mentions(node: ast.AST | None) -> bool:
    """Does this expression name a temp-path factory? (`tempfile.mkdtemp(…)`)"""
    if node is None:
        return False
    text = ast.unparse(node).lower()
    return any(factory in text for factory in _SCRATCH_FACTORY_NAMES)


def _references(node: ast.AST | None, names: set[str]) -> bool:
    if node is None or not names:
        return False
    return any(isinstance(sub, ast.Name) and sub.id in names
               for sub in ast.walk(node))


def _scratch_names_in_scope(scope: ast.AST) -> set[str]:
    """Names bound to a temp path in ONE scope, transitively.

    `os.path.join(tmpdir, …)` is the spelling that walked past the old textual
    rule (`"tempfile" in ast.unparse(call)`) even though the directory it joins
    came from `TemporaryDirectory()`: the call names `tmpdir`, not `tempfile`.
    So bindings are propagated to a fixpoint instead of pattern-matched — the
    alias, the `os.path.join`, and the `Path(tmpdir)` wrapper are all the same
    journal.
    """
    tainted: set[str] = set()
    bindings: list[tuple[list[ast.AST], ast.AST | None]] = []
    for node in _scope_nodes(scope):
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None and _scratch_mentions(
                        item.context_expr):
                    tainted |= _target_names(item.optional_vars)
        elif isinstance(node, ast.Assign):
            bindings.append((list(node.targets), node.value))
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            bindings.append(([node.target], node.value))
    changed = True
    while changed:
        changed = False
        for targets, value in bindings:
            if _scratch_mentions(value) or _references(value, tainted):
                for target in targets:
                    fresh = _target_names(target) - tainted
                    if fresh:
                        tainted |= fresh
                        changed = True
    return tainted


def _scratch_journal_offenders(rel: str, source: str) -> list[str]:
    """Every `EventLog(<temp path>)` construction in ONE module.

    `EventLog.scratch(…)` is an attribute call, so it is never an offender —
    that method IS the remedy.
    """
    offenders: list[str] = []
    tree = ast.parse(source, filename=rel)
    scopes = [tree] + [node for node in ast.walk(tree) if isinstance(
        node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    seen: set[int] = set()
    for scope in scopes:
        tainted = _scratch_names_in_scope(scope)
        for node in _scope_nodes(scope):
            if not isinstance(node, ast.Call) or id(node) in seen:
                continue
            func = node.func
            if getattr(func, "id", None) != "EventLog":
                continue
            if _scratch_mentions(node) or any(
                    _references(arg, tainted) for arg in node.args):
                seen.add(id(node))
                offenders.append(f"{rel}:{node.lineno} {ast.unparse(node)}")
    return offenders


def _scratch_journal_corpus() -> list[Path]:
    """The globbed roots ∩ `git ls-files` — the tracked, reviewable scope.

    Intersecting with the index is what makes the claim checkable: an untracked
    draft under `graph-scripts/` cannot silently widen the corpus, and a
    directory that stops existing reds the reach pin below instead of quietly
    shrinking the pin's reach.
    """
    proc = subprocess.run(
        ["git", "ls-files", "--", *SCRATCH_JOURNAL_ROOTS],
        cwd=REPO_ROOT, capture_output=True, text=True)
    assert proc.returncode == 0, f"git ls-files failed:\n{proc.stderr}"
    tracked = {rel for rel in proc.stdout.splitlines() if rel.endswith(".py")}
    corpus: list[Path] = []
    for root in SCRATCH_JOURNAL_ROOTS:
        corpus.extend(sorted((REPO_ROOT / root).rglob("*.py")))
    return [p for p in corpus
            if p.relative_to(REPO_ROOT).as_posix() in tracked]


def test_the_scratch_journal_pin_walks_every_declared_root():
    """The pin's CORPUS, not just its rule, is asserted (#9231 review P2).

    The rule was right and the corpus was `tortoise/**` only, so a live
    counterexample (`graph-scripts/smoke_test.py`, a `TemporaryDirectory()`
    journal feeding `EventAPI`, whose rows nothing can replay) sat outside the
    claim the test's own message made. Reach is part of the assertion now: each
    declared root must contribute files, and the unsorted package root cannot
    be the only one.
    """
    corpus = _scratch_journal_corpus()
    per_root = {
        root: [p for p in corpus
               if p.relative_to(REPO_ROOT).as_posix().startswith(f"{root}/")]
        for root in SCRATCH_JOURNAL_ROOTS
    }
    empty = [root for root, files in per_root.items() if not files]
    assert empty == [], (
        f"declared scratch-journal root(s) {empty} contributed NO tracked "
        f"files — a corpus that silently shrank reads as CLEAN; "
        f"corpus={sorted(str(p) for p in corpus)[:5]}…")


def test_the_scratch_journal_detector_catches_the_alias_spelling():
    """The rule itself is pinned, positively AND negatively.

    `os.path.join(tmpdir, "events.jsonl")` names `tmpdir`, not `tempfile`, so a
    textual rule reads it as durable. These are the two live spellings (the
    MCP lane's `mkdtemp`, `graph-scripts/smoke_test.py`'s `TemporaryDirectory`)
    plus the negatives that keep the rule from swallowing a durable journal.
    """
    offenders = _scratch_journal_offenders("synthetic.py", '''
import os
import tempfile
from tortoise.log import EventLog


def smoke(tmpdir):
    with tempfile.TemporaryDirectory(prefix="tortoise_smoke_") as tmpdir:
        log = EventLog(os.path.join(tmpdir, "events.jsonl"))
        return log
''')
    assert len(offenders) == 1, offenders
    assert "events.jsonl" in offenders[0], offenders

    assert _scratch_journal_offenders("synthetic.py", '''
import tempfile
from tortoise.log import EventLog

log = EventLog(tempfile.mkdtemp() + "/events.jsonl")
'''), "a direct `mkdtemp()` argument must be red"

    # Negatives: the remedy, a durable path, and a same-named local in another
    # scope (the taint is per-scope, so this must NOT be flagged).
    assert _scratch_journal_offenders("synthetic.py", '''
import tempfile
from pathlib import Path
from tortoise.log import EventLog


def scratch_ok():
    with tempfile.TemporaryDirectory() as tmpdir:
        return EventLog.scratch(Path(tmpdir) / "events.jsonl")


def durable_ok(tmpdir):
    return EventLog("/var/lib/tortoise/events.jsonl")
''') == [], "`scratch()` and a durable path must both stay green"


def test_every_tempfile_backed_event_log_is_built_with_scratch():
    """AST pin: a `tempfile` journal site cannot file rows from a scratch file.

    The behavioural legs above drive the demo lane and the in-memory lane; this
    one catches the NEXT temp-file site, in every root the shipped code and the
    repo's runnable scripts live in (`SCRATCH_JOURNAL_ROOTS`) — the spelling the
    MCP lane had before `scratch()` existed
    (`EventLog(os.path.join(tempfile.mkdtemp(…), …))`) AND the aliased one
    `graph-scripts/smoke_test.py` had (`EventLog(os.path.join(tmpdir, …))`
    inside a `TemporaryDirectory` block, which names no `tempfile` at the call
    and walked past the old textual rule).

    LIMIT, stated so it is not read as more than it is: this is a per-scope
    NAME-TAINT rule, not interprocedural. A temp path handed through a helper
    call (`EventLog(_journal_path(tmpdir))`) is not caught; closing that needs a
    resolver, not a bigger word list.
    """
    offenders: list[str] = []
    for path in _scratch_journal_corpus():
        source = path.read_text(encoding="utf-8")
        if "EventLog(" not in source:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        offenders.extend(_scratch_journal_offenders(rel, source))
    assert offenders == [], (
        "a temp-file journal is a SCRATCH buffer: build it with "
        f"`EventLog.scratch(…)`, not `EventLog(…)` — {offenders}")


def test_an_armed_live_write_commits_and_closes_exactly_once(monkeypatch):
    """The SHIPPED composition had no CI coverage at all (#9231 review P2).

    Both Postgres legs SKIP without `TEST_RECORD_DB_URI`, and every DB-free leg
    asserts a REFUSAL (`no_tenant`, `no_durable_journal`, `malformed_dsn`) — so
    `write_live_record → write_records(position=False) → commit() → close()` was
    only ever exercised by an operator with a database (until #9551 armed the
    leg in CI). Deleting the `commit()`
    left CI green and every layer row uncommitted on an armed deployment. This
    drives the real door against a fake seam and counts the promises it makes:
    the record reaches the seam unchanged, the position is deferred, and the
    connection this write opened is committed once and closed once.
    """

    class _Conn:
        commits = 0
        closes = 0

        def commit(self):
            self.commits += 1

        def close(self):
            self.closes += 1

    conn = _Conn()
    seen: dict[str, object] = {}

    def _fake_write_records(records, **kwargs):
        seen["records"] = list(records)
        seen["kwargs"] = kwargs
        return record_writer.RecordWrite(
            outcome=record_writer.RecordWriteOutcome.APPLIED,
            events=len(records), statements=1, first_seq=1, last_seq=1,
            connection=conn)

    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record:record@127.0.0.1:1/record")
    monkeypatch.setattr(record_writer, "write_records", _fake_write_records)
    record = {"type": "PointAdded", "id": "p1"}
    with use_record_tenant(ORG, GRAPH):
        write = record_writer.write_live_record(record)

    assert write is not None and write.applied
    assert seen["records"] == [record], seen["records"]
    kwargs = seen["kwargs"]
    assert kwargs["position"] is False, "the live door invented a position"
    assert (kwargs["org_id"], kwargs["graph_id"]) == (ORG, GRAPH), kwargs
    assert (conn.commits, conn.closes) == (1, 1), (
        "the live write must commit AND close the connection it opened, once")


def test_the_live_door_threads_the_ordinal_into_the_seam(monkeypatch):
    """The ORDINAL half of the seam, DB-free — the half CI could not see.

    Both Postgres legs SKIP without `TEST_RECORD_DB_URI` (and no CI job armed it
    before #9551), so a door could satisfy every AST rule in this file and still
    hand the seam `position=False` / `first_seq=1` — the empty-layer-1 defect, on the one path
    the static rules cannot execute (#9307 review advisory). This drives the
    real door against the same fake seam as the leg above: the ordinal the
    journal reported arrives AS the row's number, one call, one number.
    """
    seen: list[dict] = []

    def _fake_write_records(records, **kwargs):
        seen.append(kwargs)
        return record_writer.RecordWrite(
            outcome=record_writer.RecordWriteOutcome.APPLIED,
            events=len(records), statements=1,
            first_seq=kwargs["first_seq"], last_seq=kwargs["first_seq"],
            connection=None)

    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record:record@127.0.0.1:1/record")
    monkeypatch.setattr(record_writer, "write_records", _fake_write_records)
    record = {"type": "PointAdded", "id": "p1"}
    with use_record_tenant(ORG, GRAPH):
        for seq in (1, 7):
            assert record_writer.write_live_record(
                record, seq=seq) is not None, (seq, seen)

    assert [k["position"] for k in seen] == [True, True], (
        "the door received the journal's ordinal and still told the seam to "
        f"defer the position — layer 1 stays empty on a live write: {seen}")
    assert [k["first_seq"] for k in seen] == [1, 7], (
        "the row's number is not the append's ordinal — a live write and a "
        f"full replay would disagree about the same record's seq: {seen}")


def test_an_unproven_position_is_counted_warned_and_never_claimed(
        monkeypatch, caplog):
    """The `seq is None` branch is a NAMED skip, not the in-memory lane (#9307 F1).

    `EventLog.append` returns ``None`` when it appended the record but could not
    PROVE its position (an unsizable tail, an unusable cross-process lock, an
    uncountable journal, a peer writing inside the window, an inode swap). Two of
    those are documented REPEATABLE windows (#9252), and before this leg existed
    the door took `position=False` with no counter, no log line and a `WIRED`
    gate verdict — so "layer 1 was written for this record" and "layer 1 skipped
    because the append proved nothing" were indistinguishable on every
    observable surface. That is #9078's invisible-gap class re-entering.

    The SAME paragraph also said this branch was the in-memory capture lane. It
    is not: that lane is declined earlier on `durable=False` and counted
    `no_durable_journal`, which this leg pins separately, because a docstring
    that names the wrong population is what sends the next maintainer looking in
    the wrong place for the missing rows.
    """
    def _fake_write_records(records, **kwargs):
        return record_writer.RecordWrite(
            outcome=record_writer.RecordWriteOutcome.APPLIED,
            events=len(records), statements=1,
            first_seq=kwargs["first_seq"], last_seq=kwargs["first_seq"],
            connection=None)

    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record:record@127.0.0.1:1/record")
    monkeypatch.setattr(record_writer, "write_records", _fake_write_records)
    record = {"type": "PointAdded", "id": "p1"}

    # --- the population: a DURABLE journal, and the layer rows still written ---
    before = monitoring.record_position_unproven_count()
    with use_record_tenant(ORG, GRAPH):
        write = record_writer.write_live_record(record, seq=None)
    assert write is not None and write.applied, write
    assert write.events == 1 and write.statements == 1, write
    after = monitoring.record_position_unproven_count()
    assert after == before + 1, (
        "an unproven journal position wrote no position row and reported "
        f"nothing: record_position_unproven {before} -> {after}")
    # The watermark must not claim a position this call did not consume. The
    # seam was handed the default `first_seq=1`; reporting `last_seq=1` says
    # "position 1 was written", which is the row that is missing.
    assert write.last_seq == write.first_seq - 1, (
        "the door reported a consumed journal position it never wrote: "
        f"first_seq={write.first_seq} last_seq={write.last_seq}")

    # --- it is also SAID OUT LOUD, once per window (not once per record) ------
    monkeypatch.setattr(record_writer, "_unproven_position_warned_at",
                        float("-inf"))
    monkeypatch.setattr(record_writer, "POSITION_UNPROVEN_WARN_SECONDS", 3600.0)
    with caplog.at_level(logging.WARNING, logger=record_writer.__name__):
        caplog.clear()
        with use_record_tenant(ORG, GRAPH):
            for _ in range(3):
                record_writer.write_live_record(record, seq=None)
        told = [r for r in caplog.records if "position_unproven" in r.message]
    assert len(told) == 1, (
        "the unproven-position warning did not fire exactly once inside the "
        f"window: {[r.message for r in caplog.records]}")

    # --- and the NON-journal lane is NOT this branch ---------------------------
    # `durable=False` returns before the position decision; if this counter moved
    # here, the docstring's population would be right after all and the two
    # signals an operator reads ("no journal by design" vs "layer 1 is behind")
    # would be indistinguishable.
    skipped_before = dict(monitoring.record_non_journal_skip_counts())
    unproven_before = monitoring.record_position_unproven_count()
    with use_record_tenant(ORG, GRAPH):
        _declined = record_writer.write_live_record(record, durable=False)
    assert _declined is not None and _declined.applied is False, _declined
    assert monitoring.record_position_unproven_count() == unproven_before, (
        "the non-durable lane was counted as an unproven POSITION — it has no "
        "journal at all and belongs on no_durable_journal")
    skipped_after = dict(monitoring.record_non_journal_skip_counts())
    assert skipped_after.get("no_durable_journal", 0) == \
        skipped_before.get("no_durable_journal", 0) + 1, skipped_after


def test_the_unproven_position_skip_is_on_the_health_surface(monkeypatch):
    """A counter nothing reads is #3677's "signal with no channel" (#9307 F1).

    The hosted app exposes no `/metrics` route, so `monitoring.metrics()` — the
    payload `tortoise_health` and `serve_health` serve — is where an operator can
    see that layer 1 is behind the journal. Pinned by presence, because the
    counter is only worth having if it is reachable from that surface.
    """
    assert "record_position_unproven" in monitoring.metrics(), (
        "the unproven-position counter rides no served surface, so the skip is "
        "still invisible to an operator")


def test_a_dead_record_costs_a_capture_one_connect_not_one_per_record(monkeypatch):
    """A connect timeout bounds ONE connect, not a CAPTURE (#9231 review P1).

    The live door is called once per journal record, on the caller's thread: on
    a blackholed host each call paid `CONNECT_TIMEOUT_SECONDS` again, so a
    25-record capture spent ~4 minutes inside one `capture_session` — a wedged
    capture, while the seam went on reporting success. A failed connect now
    trips the breaker, so the REST of that capture is refused locally and
    counted `circuit_open`; a success closes it again.
    """
    attempts: list[str] = []

    def _dead(dsn):
        attempts.append(dsn)
        raise OSError("no route to host")

    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record:record@127.0.0.1:1/record")
    monkeypatch.setattr(record_writer, "_default_connect", _dead)
    before = dict(monitoring.record_write_failure_counts())
    with use_record_tenant(ORG, GRAPH):
        for _ in range(5):
            _refused = record_writer.write_live_record({"type": "PointAdded"})
            # #8447: refused writes REPORT it (never the unarmed `None`).
            assert _refused is not None and _refused.applied is False, _refused
    after = dict(monitoring.record_write_failure_counts())

    assert len(attempts) == 1, (
        f"5 records paid the connect timeout {len(attempts)} times — the bound "
        "is per capture, not per record")
    assert after.get("write_failed", 0) - before.get("write_failed", 0) == 1, after
    assert after.get("circuit_open", 0) - before.get("circuit_open", 0) == 4, after

    # A REFUSAL is not an unreachable record: a totality/statement failure means
    # the connection was fine, so it must not silence the record for a minute.
    record_writer._close_live_breaker()

    def _refuse(records, **kwargs):
        raise record_writer.RecordWriteError("totality refused this record")

    monkeypatch.setattr(record_writer, "write_records", _refuse)
    with use_record_tenant(ORG, GRAPH):
        _refused = record_writer.write_live_record({"type": "PointAdded"})
    assert _refused is not None and _refused.refusal == "write_failed", _refused
    assert record_writer._breaker_is_open() is False, (
        "a refused record tripped the breaker — the connection was fine")

    # The breaker also HEALS: it is a monotonic DEADLINE
    # (`LIVE_WRITE_BREAKER_SECONDS`), so the window expiring re-opens the door —
    # and while it is open the door refuses BEFORE attempting a write, so a
    # success cannot be what opens it inside one test. `_close_live_breaker()`
    # stands in for that expiry (it is also what a real success calls).
    monkeypatch.setattr(record_writer, "write_records",
                        lambda records, **kwargs: record_writer.RecordWrite(
                            outcome=record_writer.RecordWriteOutcome.APPLIED,
                            events=len(records)))
    record_writer._trip_live_breaker()
    with use_record_tenant(ORG, GRAPH):
        _open_refused = record_writer.write_live_record({"type": "PointAdded"})
    assert _open_refused is not None and _open_refused.applied is False, \
        _open_refused
    assert _open_refused.refusal == "circuit_open", _open_refused
    record_writer._close_live_breaker()
    with use_record_tenant(ORG, GRAPH):
        _healed = record_writer.write_live_record({"type": "PointAdded"})
    # ⛔ `is not None` is NO LONGER this leg's claim (#8447, review cycle 2):
    # every refusal arm returns a REFUSED `RecordWrite`, so a non-None value no
    # longer distinguishes a write that HAPPENED from one that was REFUSED —
    # such an assertion passes on a mutant that leaves the breaker open and
    # refuses every write. `applied` is the one check that means "the row
    # exists", and it is what "a recovered record writes again" claims.
    assert _healed is not None and _healed.applied is True, _healed
    assert record_writer._breaker_is_open() is False


# ════════════════════════════════════════════════════════════════════════════
# 6. Resilience — the seam's "never raises" is ENFORCED, and bounded
# ════════════════════════════════════════════════════════════════════════════


def test_a_metrics_failure_cannot_escape_the_live_seam(monkeypatch):
    """A counting failure must not raise out of a committed write (#5148).

    `TortoiseSDK._record_write_failure` already suppressed this; the function it
    delegates to for every other reason did not, so a broken metrics registry
    turned a REPORTED loss into an exception thrown at `EventAPI._emit` / the
    miner AFTER the journal append committed. Pre-fix this test raises.
    """
    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record:record@127.0.0.1:1/record")

    def _boom(reason):
        raise RuntimeError("the metrics registry is broken")

    monkeypatch.setattr(monitoring, "record_record_write_failure", _boom)
    # No tenant in scope ⇒ the seam takes its counting path, which must swallow.
    _refused = record_writer.write_live_record({"type": "PointAdded"})
    assert _refused is not None and _refused.refusal == "no_tenant", _refused


def test_the_record_connection_is_bounded(monkeypatch):
    """The live door's connect is capped — libpq's default is "wait forever".

    One connection is opened per journal record, on the caller's thread, AFTER
    the append committed; an armed-but-unreachable record would otherwise stall
    every capture for as long as the kernel takes. A DSN that already names a
    `connect_timeout` keeps ITS number.
    """
    import types

    calls = []

    def _connect(dsn, **kwargs):
        calls.append((dsn, kwargs))
        return object()

    monkeypatch.setitem(sys.modules, "psycopg2",
                        types.SimpleNamespace(connect=_connect))
    record_writer._default_connect("postgresql://u:p@127.0.0.1:1/db")
    # Not `== record_writer.CONNECT_TIMEOUT_SECONDS`: that compares the
    # implementation's constant to itself and cannot fail (#9231 review P2).
    # The bound is the independent claim; the DSN-override below is the other.
    assert "connect_timeout" in calls[0][1], calls[0][1]
    assert isinstance(calls[0][1]["connect_timeout"], int), calls[0][1]
    assert 0 < calls[0][1]["connect_timeout"] <= 30, calls[0][1]
    record_writer._default_connect(
        "postgresql://u:p@127.0.0.1:1/db?connect_timeout=3")
    assert "connect_timeout" not in calls[1][1], (
        "an explicit connect_timeout on the DSN must win over the default")
    # A QUERY KEY, not a substring: the DSN is the whole URI, so a password
    # that merely CONTAINS the characters must not read as the operator's
    # bound — that branch would restore libpq's wait-forever default on the
    # per-record connect this constant exists to cap (#9231 review P2).
    record_writer._default_connect(
        "postgresql://svc:connect_timeout@127.0.0.1:1/db")
    assert "connect_timeout" in calls[2][1], (
        "a password containing `connect_timeout` is not the operator's bound: "
        f"the seam must still cap the connect, got {calls[2][1]!r}")
    assert 0 < calls[2][1]["connect_timeout"] <= 30, calls[2][1]
    record_writer._default_connect(
        "postgresql://u:p@127.0.0.1:1/db?connect_timeout_extra=3")
    assert "connect_timeout" in calls[3][1], (
        "a similarly-spelled query key is not `connect_timeout`")


def test_a_malformed_dsn_on_the_journal_less_lane_is_counted(
        capture_sdk, monkeypatch):
    """A typo'd DSN with no journal produced ZERO signal before this fix.

    On the journal-less lane the seam is never called (there is no append to
    hook), so `write_live_record`'s own `malformed_dsn` count could never fire:
    the bare `except Exception: return` swallowed the misconfiguration. The
    armed-but-malformed shape is the one an operator hits first when arming.
    """
    monkeypatch.setenv(record_writer.RECORD_DSN_ENV, "mysql://not-postgres/nope")
    sdk, _journal = capture_sdk(journal=False)
    before = dict(monitoring.record_write_failure_counts())
    receipt = sdk._capture_session([
        {"role": "user", "content": "We chose FalkorDB for the hot cache."},
        {"role": "assistant", "content": "Noted."},
    ])
    assert receipt["ok"] is True
    after = dict(monitoring.record_write_failure_counts())
    assert after.get("malformed_dsn", 0) > before.get("malformed_dsn", 0), after


# ════════════════════════════════════════════════════════════════════════════
# 7. The four-layer proof — a real Postgres, the PUBLIC capture path
# ════════════════════════════════════════════════════════════════════════════


#: The record's APPLICATION role (R6, #9554). The record's write path may only
#: connect as this role: `record_projection.scope_connection()` REFUSES a
#: connection whose `current_user` is a superuser, is `BYPASSRLS`, is a member of
#: either, or owns a record table — and `TEST_RECORD_DB_URI` is provisioned as the
#: database's own SUPERUSER (`postgres-provision/provision.sh`), which is all four
#: at once. The leg therefore connects the WORLD that writes as the app role,
#: exactly as production does, while this module's own `_record_db()` stays the
#: provisioning superuser for seeding and assertions (it must see every tenant).
#: Without this the armed leg is not "unarmed" — it is RED on every PR, because
#: the gate refuses every write (#9600 review cycle 7).
RECORD_APP_ROLE = "tortoise_record_app"


def _app_role_dsn(dsn: str) -> str:
    """`dsn`, but connecting as :data:`RECORD_APP_ROLE`.

    `options=-c role=<name>` is libpq's connect-time spelling of `SET ROLE`, so
    the session opens with `current_user` set to the application role — which is
    the role the gate checks. A QUERY PARAMETER rather than a rewritten user,
    because the provisioned credentials belong to the superuser and must keep
    working for the seeding and assertion connection.
    """
    parts = urlsplit(dsn)
    query = parse_qs(parts.query)
    query["options"] = [f"-c role={RECORD_APP_ROLE}"]
    # `quote_via=quote` so a space is `%20`, never `+`: libpq's URI parser does
    # NOT decode `+` as a space, so `urlencode`'s default would hand the backend
    # the literal `-c+role=...` and the CONNECT itself would fail (measured: the
    # write path tripped its circuit breaker, #9600 review cycle 7).
    return urlunsplit(parts._replace(query=urlencode(query, doseq=True, quote_via=quote)))


def _record_replay_db():
    """The connection the RESIDUE replays on: the app role, inside a transaction.

    Two properties the residue loop needs and `_record_db()` does not have:

    * the APPLICATION role — `replay()` refuses a connection whose `current_user`
      can bypass RLS, and the provisioning superuser is all four bypasses at
      once (R6, #9554);
    * NOT autocommit — the tenant GUC is set transaction-locally and read back
      before the plan, and on an autocommit connection each statement is its own
      transaction, so the local set is gone by the read-back and the replay is
      refused. `replay()` states that the CALLER owns the transaction, so a
      non-autocommit connection is its supported shape.
    """
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} not set — no Postgres for the four-layer proof")
    psycopg2 = pytest.importorskip("psycopg2",
                                   reason="psycopg2-binary is the record's driver")
    return psycopg2.connect(_app_role_dsn(dsn))


def _record_db():
    """A connection to a Postgres carrying the record migrations, or skip."""
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} not set — no Postgres for the four-layer proof")
    psycopg2 = pytest.importorskip("psycopg2",
                                   reason="psycopg2-binary is the record's driver")
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    return conn


#: Postgres' DEADLOCK_DETECTED. Read off the exception's own `pgcode` rather
#: than a driver class, so this module keeps working where psycopg2 is absent
#: (every import of it here is a lazy `importorskip`).
_DEADLOCK_SQLSTATE = "40P01"

#: Postgres' LOCK_NOT_AVAILABLE (55P03), raised when `lock_timeout` expires
#: waiting for an ACCESS EXCLUSIVE lock another session holds. Retried beside
#: the deadlock so contention fails fast and de-contends instead of waiting for
#: the server's deadlock detector (#12822).
_LOCK_NOT_AVAILABLE_SQLSTATE = "55P03"

#: The SQLSTATEs `_execute_ddl` retries. Both leave the transaction aborted and
#: both are transient contention on a shared container; any other SQLSTATE is a
#: real migration fault and propagates immediately.
_RETRYABLE_DDL_SQLSTATES = frozenset({
    _DEADLOCK_SQLSTATE, _LOCK_NOT_AVAILABLE_SQLSTATE,
})

#: Attempts per migration FILE, not per call. Five: enough bounded retries for
#: a contended `lock_timeout` (2s) and a deadlocked cycle to de-contend, while
#: a permanent fault still reaches the caller instead of spinning.
_DDL_ATTEMPTS = 5

#: Tiny bounded backoff between DDL retries — a de-contention nudge, not a
#: policy. Multiplied by the attempt number.
_DDL_RETRY_BACKOFF_SECONDS = 0.05

#: Bound every DDL statement's lock wait so a held ACCESS EXCLUSIVE lock surfaces
#: as a fast 55P03 retry instead of an indefinite stall (or a deadlock).
_DDL_LOCK_TIMEOUT = "2s"

#: Session-level PostgreSQL advisory lock key: serializes concurrent
#: `_ensure_record_schema` appliers (several suites share one server, and the
#: tenancy file takes ACCESS EXCLUSIVE on every record table). A fixed bigint
#: within the signed 64-bit range; only this harness uses it.
_RECORD_SCHEMA_LOCK_KEY = 0x5245434F52445343


def _execute_ddl(conn, cur, sql: str) -> None:
    """Execute one migration file, re-trying DEADLOCK (40P01) and LOCK_TIMEOUT (55P03).

    ⛔ WHY THIS IS NOT A WORKAROUND (#13466). `_ensure_record_schema` re-applies
    `RECORD_REAPPLY_STEPS` on a LIVE container: several record suites share one
    server, and `autovacuum` runs on it, while the tenancy migration takes
    `ACCESS EXCLUSIVE` on every record table one `CREATE POLICY` at a time. A
    deadlock needs two counterparties and this re-apply has met two:

      * a handle another suite PARKED in the record's pool with its transaction
        still open — `record_writer._default_connect`'s `close()` returns the
        handle to the idle set, and `_reset_parked_transaction` only rolls it
        back at the NEXT borrow — holding `ACCESS SHARE` on the tables it read;
      * `autovacuum: ANALYZE public.point`, woken by the rows the record suites
        themselves insert.

    MEASURED at `0f153899e8fc` on `pgvector/pgvector:pg16`, running the CI job's
    own file list in the CI job's own order: the whole of
    `tests/test_12894_record_cursor_live.py` ERRORed at its module `schema`
    fixture — **43 nodeids, every one `DeadlockDetected`** — where the same list
    on `origin/main`'s tree ran **372 passed, 0 errors**. The server log names
    the cycle exactly (`Process 601 waits for AccessExclusiveLock on relation
    20457` = `public.point`, `blocked by process 606`, `autovacuum: ANALYZE
    public.point`).

    What this does NOT do: it does not make the DDL cheaper and it does not
    claim the lock order is ideal. It applies the server's own answer — retry
    the aborted transaction — and every file in this set is re-appliable by
    construction, which is the very reason it is in the set.

    A NON-autocommit connection is rolled back first: a deadlock leaves it in an
    ABORTED transaction, and re-executing there would raise
    `InFailedSqlTransaction` instead of re-trying anything. Every caller here
    hands in an autocommit connection (`_record_db`); this arm keeps a caller
    who does not from being handed a confusing second error.
    """
    for attempt in range(1, _DDL_ATTEMPTS + 1):
        try:
            cur.execute(sql)
            return
        except Exception as e:  # the SQLSTATE is the test, not the exception type
            if getattr(e, "pgcode", None) not in _RETRYABLE_DDL_SQLSTATES:
                raise
            if attempt == _DDL_ATTEMPTS:
                raise
            if not getattr(conn, "autocommit", True):
                with contextlib.suppress(Exception):
                    conn.rollback()
            if _DDL_RETRY_BACKOFF_SECONDS > 0:
                time.sleep(_DDL_RETRY_BACKOFF_SECONDS * attempt)


def _ensure_record_schema(conn) -> None:
    """Apply the record migrations if the database does not carry them yet.

    Idempotent by inspection (`journal_event` present ⇒ done), so it works both
    on a throwaway container and on one a previous run already migrated — with
    ONE exception, the entries in `RECORD_REAPPLY_STEPS` (#9602 review P2-2):
    "migrated" is not the same question as "migrated by THIS tree". A container
    first migrated by a pre-#9264 tree has `journal_event` AND
    `session.capture_redactions jsonb`, so the shortcut returns without
    narrowing it; the production INSERT then fails with `DatatypeMismatch`, and
    with the tolerance deleted the residue pass reports *"That is a NEW
    defect"* — blaming the current tree for a schema it predates, with
    re-adding the tolerance (the defect this tree correctly deleted) as the
    cheapest route back to green. Those entries are therefore re-applied on the
    already-migrated path too — R6's tenancy migration for the same reason
    (without it the app role this file's armed leg must connect as does not
    exist on an older container), and `session_narrative`'s CREATE-TABLE
    migration because the tenancy migration names that table unconditionally
    (#9800 review P2: without it the tenancy file aborted `UndefinedTable` and
    rolled back the role, the grants and the nine other policies with it).
    The set is CLOSED over every record migration newer than the base shape —
    #2782's money columns and #8263's `subject` refusal are in it for the same
    reason (the readers parse the files, so they emit columns and refusals an
    older container does not carry) — and
    `test_the_reapply_set_covers_every_record_migration_after_the_base_shape`
    is what keeps that true: a new migration must be re-applied or excluded
    with a stated reason, never silently omitted.

    A `creates`-bearing entry is applied only where its relation is ABSENT —
    that file's `CREATE POLICY`s are unguarded and it is append-only, so a
    re-apply over an existing table raises `42710`; see the list's own comment.

    ⛔ THE PASS RELEASES THE PROCESS'S PARKED RECORD HANDLES FIRST, and that is a
    correctness requirement rather than tidiness. The record pool parks the READ
    door's handle IN TRANSACTION **on purpose** (its reset is at REUSE, not at
    release — `record_writer._park_connection`), so a handle parked by any record
    READ earlier in this process holds an `AccessShareLock` on every record table
    that read touched. This pass issues `CREATE POLICY`/`ALTER TABLE`, which take
    `AccessExclusiveLock` on the same tables — so the pass waits on a transaction
    belonging to its OWN process. Measured at `0f153899` (#13466):
    `test_12894_record_cursor_live.py`'s module fixture runs this pass straight
    after `tests/test_11642_vector_move_live.py` has served `object`/`subject`
    dense reads, and the `test-record-postgres` leg reds with
    `psycopg2.errors.DeadlockDetected` at this function for ALL 43 of that
    module's tests (CI run 44306051806, reproduced twice locally on a fresh
    `pgvector/pgvector:pg16`; a clean `origin/main` tree on the same image passes
    3/3 because those labels answered `None` before any statement ran).
    `_release_pooled_connections` is the seam the pool already names as the TEST
    suite's, and closing an IDLE handle costs this pass nothing: a BORROWED one is
    untouched, and a fresh process simply has nothing to release.
    """
    from tortoise.record_writer import _release_pooled_connections

    _RETIRED_KEY_PROPERTY_REAPPLIES = frozenset({
        "20261027000001_record_semantic_id_key.sql",
        "20261210000005_record_event_id_key.sql",
        "20261212000001_record_source_id_key.sql",
    })

    _release_pooled_connections()
    with conn.cursor() as cur:
        # Serialize appliers across the shared server with a SESSION-level
        # advisory lock, and bound every DDL lock wait so a held ACCESS
        # EXCLUSIVE lock fails fast as 55P03 (retried by `_execute_ddl`) rather
        # than stalling or deadlocking (#12822, #13466). No `fetchone()` here:
        # the advisory-lock statement returns a row but the stubbed cursor only
        # answers `to_regclass` probes.
        cur.execute(f"SELECT pg_advisory_lock({_RECORD_SCHEMA_LOCK_KEY})")
        try:
            cur.execute(f"SET lock_timeout = '{_DDL_LOCK_TIMEOUT}'")
            cur.execute("SELECT to_regclass('public.journal_event')")
            if cur.fetchone()[0] is not None:
                cur.execute(
                    "SELECT pg_get_expr(d.adbin, d.adrelid) "
                    "FROM pg_attrdef d "
                    "JOIN pg_attribute a "
                    "  ON a.attrelid = d.adrelid AND a.attnum = d.adnum "
                    "WHERE d.adrelid = to_regclass('public.node_identity') "
                    "  AND a.attname = 'key_property'"
                )
                key_prop_row = cur.fetchone()
                has_concept_key_prop = bool(
                    key_prop_row
                    and isinstance(key_prop_row[0], str)
                    and "'Concept'" in key_prop_row[0]
                )
                for path, creates in RECORD_REAPPLY_STEPS:
                    if (has_concept_key_prop
                            and path.name in _RETIRED_KEY_PROPERTY_REAPPLIES):
                        continue
                    if creates is not None:
                        # The relation name is inlined, never passed as a parameter,
                        # so the stubbed cursor can see WHICH probe was answered
                        # (`_StubCursor.fetchone`) — a stub that cannot tell the two
                        # probes apart cannot model the container this branch is
                        # for, which is how the missing entry above stayed green.
                        cur.execute(f"SELECT to_regclass('{creates}')")
                        if cur.fetchone()[0] is not None:
                            continue
                    # `_execute_ddl`, not `cur.execute`: this is the arm the record
                    # suites' module fixtures hit on a SHARED, autovacuuming server,
                    # where a deadlock aborts the file and must be retired — see
                    # `_execute_ddl` for the measured cycle (#13466).
                    _execute_ddl(conn, cur, path.read_text(encoding="utf-8"))
                return
            # ONE statement: the preamble's role guards are `DO $$ … $$` blocks, and
            # splitting on ';' would shred them into unterminated dollar quotes.
            _execute_ddl(conn, cur, _PREAMBLE)
            for path in RECORD_MIGRATION_FILES:
                _execute_ddl(conn, cur, path.read_text(encoding="utf-8"))
        finally:
            # A failed statement on a non-autocommit connection leaves the
            # transaction ABORTED, so clean up through a fresh cursor after a
            # rollback; callers normally hand in an autocommit connection.
            if not getattr(conn, "autocommit", True):
                with contextlib.suppress(Exception):
                    conn.rollback()
            try:
                with conn.cursor() as cleanup_cur:
                    with contextlib.suppress(Exception):
                        cleanup_cur.execute("RESET lock_timeout")
                    with contextlib.suppress(Exception):
                        cleanup_cur.execute(
                            f"SELECT pg_advisory_unlock({_RECORD_SCHEMA_LOCK_KEY})")
            except Exception:
                pass


def _ensure_metering_schema(conn) -> None:
    """Apply the ledger + the meter on EVERY run; SKIP only when it is absent.

    ⛔ THE SKIP IS GATED ON THE FUNCTION ITSELF, NOT ON THE APPLY SUCCEEDING
    (#12784 review, measured). Skipping whenever an apply raised was wrong TWICE
    over on a REUSED container — the shape `_record_db` explicitly supports:

      - the meter may ALREADY be there (`journal_event_bytes_for_rows` present,
        while `0014` re-raises `DuplicateObject` on its own UNGUARDED
        `CREATE POLICY`, migration line 24), and
      - the LEDGER may be there while the meter is NOT: `0014` then dies on that
        same policy BEFORE the meter file runs, so a whole-block ``try`` leaves
        the function absent and this leg skips on the one database that could
        answer it. Measured: applying `20261114000001` alone to that shape
        creates the function, and this leg then passes.

    ⛔ AND PRESENT IS NOT "PRESENT AS THIS TREE SHIPS IT" (#12784 review P2,
    measured). The first version returned the moment the probe found the
    function, so on a container that already carried it a CHANGE to the metering
    migration was invisible and this leg PASSED while certifying a meter the
    tree does not ship — measured: moving the attribution filter to `AND false`
    (the `t.xmin::text = pg_current_xact_id()::text` predicate in
    `20261114000001_per_org_postgres_bytes.sql`, the one the header calls "the
    exact discriminator") PASSES
    on a container that already has the function, and REDS once the function is
    dropped first. CI is fresh per run and was never affected; a local re-run
    against `_record_db`'s reused container was. So the files are re-applied on
    every run, the way `_ensure_record_schema`'s `RECORD_REAPPLY_STEPS`
    re-applies the record files it can: presence is not a verdict on CONTENT.

    So each file is applied in its OWN transaction — a colliding earlier file
    must not deny a later one, and a file that DID apply must not be rolled back
    by a later failure — and the probe is the only verdict on whether the meter
    exists. That is `_ensure_record_schema`'s own convention one function up:
    presence is decided by inspection, never inferred from an apply succeeding.
    """
    probe = ("SELECT to_regprocedure('public."
             f"{postgres_bytes.ROWS_RPC}(text,text,bigint[])')")
    meter_path = METERING_MIGRATION_FILES[-1]
    failure = None
    #: ⛔ A FAILED APPLY IS NOT EXCUSED BY A FUNCTION BEING THERE. On a reused
    #: container the meter may be present from an EARLIER run, so "the probe found
    #: it" cannot distinguish "this tree's migration applied" from "this tree's
    #: migration RAISED and an older function survived" — and the leg would then
    #: grade a stranger and PASS (#12784 review P2, measured: a syntax error added
    #: to the meter file still gave `1 passed` on a container that already carried
    #: the function). CI provisions fresh, so this is the local/reused path — the
    #: exact path the re-apply loop above was written for, which is why the failure
    #: of THIS file is fatal rather than tolerated.
    meter_failure = None
    statements = [((_METERING_PREAMBLE,), None)]
    statements += [((path.read_text(encoding="utf-8"),), path)
                   for path in METERING_MIGRATION_FILES]
    for (statement,), path in statements:
        try:
            with conn.cursor() as cur:
                cur.execute(statement)
            conn.commit()          # durable: a later file's failure cannot undo it
        except Exception as exc:   # a fixture: the probe below decides, not this
            conn.rollback()
            # ⛔ THE **LAST** FAILURE WINS, NOT THE FIRST. `0014`'s
            # `DuplicateObject` on its unguarded `CREATE POLICY` is the benign
            # collision this function exists to survive — naming it would send an
            # operator to the one error that provably does NOT deny the meter,
            # while the meter file's own failure (the one that decides) went
            # unsurfaced. The meter file is applied last, so keeping the last
            # failure names the file the probe is asking about. That string is the
            # ONLY annotation a skip produces, and a skip reds the required
            # `test-record-postgres` check via `record-postgres-leg-gate.py`.
            failure = exc
            if path == meter_path:
                meter_failure = exc
    with conn.cursor() as check:
        check.execute(probe)
        present = check.fetchone()[0] is not None
    if present and meter_failure is not None:
        # ⛔ NAME THE FILE AND STATE THE FACT, NOT AN INFERENCE. "the function
        # present here is NOT the one this tree ships" is not something this
        # function can know: the meter file can apply cleanly on an earlier run
        # and then fail on a statement appended AFTER the function, so the
        # installed body IS this tree's and the sentence is false. What the run
        # actually establishes is that THIS file does not apply here — which is
        # enough to refuse the figure, and is also the datum an operator needs
        # (`0014_metering_records.sql` is the other member of the same list, and
        # its failure is the benign one this function exists to survive).
        pytest.fail(
            f"{meter_path.name} does not apply on this database "
            f"({type(meter_failure).__name__}: {meter_failure}); an earlier or "
            "foreign `journal_event_bytes_for_rows` may still be present, so "
            "the positive leg cannot certify a figure from it")
    if not present:
        detail = (f"{type(failure).__name__}: {failure}" if failure
                  else "the migrations applied but the function is absent")
        pytest.skip(
            f"this database cannot carry the byte meter ({detail}) — "
            "there is no positive figure to assert without it, and none is "
            "claimed")


def _seed_tenant(conn, tenant: tuple[str, str]) -> None:
    org, graph = tenant
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO public.organizations (id, name) VALUES (%s, %s) "
            "ON CONFLICT (id) DO NOTHING", (org, org))
        cur.execute(
            "INSERT INTO public.graphs (id, org_id, name) VALUES (%s, %s, %s) "
            "ON CONFLICT (id) DO NOTHING", (graph, org, graph))
        # `journal_event` is APPEND-ONLY by trigger (a tenant erasure sets
        # `app.record_journal_purge=on`), so this seed CANNOT clear it — and it
        # no longer tries. Deleting here was itself the #9078 assumption (layer 1
        # never written) baked into the fixture. What makes layer 1 assertable
        # instead is a tenant only THIS test has used (`tenant`, #9307 review
        # F2/F4): on a pair no previous run and no sibling test has touched, the
        # only rows the table can hold are the ones this leg wrote, so its DELTA
        # is attributable to this capture and a reverted door reds it.
        for table in ("event", "object", "subject", "point", "relation",
                      "session", "source"):
            cur.execute(
                f"DELETE FROM public.{table} WHERE org_id=%s AND graph_id=%s",
                (org, graph))


def _count(conn, table: str, tenant: tuple[str, str]) -> int:
    org, graph = tenant
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM public.{table} WHERE org_id=%s "
                    f"AND graph_id=%s", (org, graph))
        return int(cur.fetchone()[0])


def test_skos_legacy_aliases_store_matching_ids_and_edges_before_and_after_seed(tenant):
    """Legacy writers supply only the raw type. Both the seed and later writes must link it."""
    from tortoise.skos_kind_resolver import TABLE_KIND_MAPS
    from tortoise.skos_type_seeder import (
        backfill_kind_concept_relations,
        seed_type_schemes_to_store,
    )

    with contextlib.closing(_record_db()) as admin:
        from psycopg2.extras import execute_values

        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)

    org, graph = tenant
    with contextlib.closing(_record_replay_db()) as app, record_projection.scope_connection(app, org) as cur:
        expected_edges = []
        for phase in ("before", "after"):
            for axis, required in (("point", "content"), ("subject", "name"), ("object", "name"),
                                   ("event", "event_id"), ("source", "url"), ("document", "url")):
                genre = axis == "document"
                table = "source" if genre else axis
                label = table.title()
                field = f"{axis}_kind"
                concept = "genre_concept_id" if genre else "kind_concept_id"
                edge = "HAS_GENRE" if genre else "HAS_KIND"
                # Keep each supplied spelling intact. Only the lookup should normalize it.
                cases = []
                for alias, cid in TABLE_KIND_MAPS[axis].items():
                    raw = alias if phase == "before" else f" \t{alias.swapcase()}\n"
                    cases.append((f"{phase}-{axis}-{alias}", raw, cid))
                cases.extend([(f"{phase}-{axis}-blank", " \t", None),
                              (f"{phase}-{axis}-custom", "unmapped:custom", None)])
                execute_values(cur, "INSERT INTO public.node_identity "
                               "(org_id,graph_id,node_label,node_key) VALUES %s",
                               [(*tenant, label, key) for key, _, _ in cases])
                # A document has both a Source kind and an independent genre.
                columns = f"{required},{field}" + (",source_kind" if genre else "")
                execute_values(cur, f"INSERT INTO public.{table} "
                               f"(org_id,graph_id,node_key,id,{columns}) VALUES %s",
                               [(*tenant, key, key, key, raw) + (("document",) if genre else ())
                                for key, raw, _ in cases])
                cur.execute(f"SELECT node_key,{field},{concept} FROM public.{table} "
                            "WHERE org_id=%s AND graph_id=%s AND node_key=ANY(%s)",
                            (*tenant, [key for key, _, _ in cases]))
                assert sorted(cur.fetchall()) == sorted(cases), axis
                for key, _, cid in cases:
                    if cid is not None:
                        expected_edges.append((label, key, edge, "Concept", cid))
                    if genre:
                        expected_edges.append((label, key, "HAS_KIND", "Concept",
                                               TABLE_KIND_MAPS["source"]["document"]))

            if phase == "before":
                result = seed_type_schemes_to_store(record_conn=app, org_id=org, graph_id=graph)
                assert result["applied"] > 0
                assert result["backfilled_relations"] == len(expected_edges)
            cur.execute("SELECT src_label,src_key,rel_type,tgt_label,tgt_key FROM public.relation "
                        "WHERE org_id=%s AND graph_id=%s AND rel_type IN ('HAS_KIND','HAS_GENRE')", tenant)
            assert sorted(cur.fetchall()) == sorted(expected_edges), phase
        # A repair for another graph must leave this graph's missing edges alone.
        cur.execute("DELETE FROM public.relation WHERE org_id=%s AND graph_id=%s "
                    "AND rel_type IN ('HAS_KIND','HAS_GENRE')", tenant)
        assert backfill_kind_concept_relations(app, org_id=org, graph_id=graph + "-other") == 0
        assert backfill_kind_concept_relations(app, org_id=org, graph_id=graph) == len(expected_edges)
        assert backfill_kind_concept_relations(app, org_id=org, graph_id=graph) == 0


def test_skos_sdk_journal_keeps_inferred_types_revisable_by_legacy_writers(
        capture_sdk, no_record_dsn, tenant):
    """A resolved ID in the journal can be automatic or an identical explicit override."""
    from tortoise.projection import FalkorProjection, fold
    from tortoise.skos_kind_resolver import resolve_kind_concept_id as resolve
    from tortoise.skos_type_seeder import seed_type_schemes_to_store

    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)

    sdk, path = capture_sdk()
    goal = resolve("goal", table="point")
    document = resolve("document", table="source")
    spec = resolve("spec", table="document")
    decision = resolve("decisionDoc", table="document")
    issue = resolve("github_issue", table="source")
    brief = resolve("brief", table="document")

    def graph_types(proj):
        return sorted(proj.g.query(
            "MATCH (n)-[r:HAS_KIND|HAS_GENRE]->(c:Concept) "
            "RETURN n.id, type(r), CASE type(r) WHEN 'HAS_KIND' THEN n.kindConceptId "
            "ELSE n.genreConceptId END, c.id, CASE type(r) WHEN 'HAS_GENRE' "
            "THEN n.documentKind ELSE coalesce(n.pointKind, n.sourceKind) END"
        ).result_set)

    with contextlib.closing(sdk):
        point = sdk._create_point("statement", "A revisable claim.")["id"]
        sdk._update_point(point, pointKind="goal", kind_concept_id=" ")
        pinned = sdk._create_point("goal", "An explicitly classified claim.")["id"]
        sdk._update_entity(pinned, pointKind="goal", kindConceptId=f" {goal} ", _skos_inferred=["kind"])
        sdk._update_point(pinned, pointKind="observation", kindConceptId=None)
        created = sdk._create_point("goal", "A claim with no subsequent SDK revision.")["id"]
        unassigned = sdk._create_point("statement", "A claim with no explicit ID.")["id"]
        sdk._update_entity(unassigned, pointKind="goal", kindConceptId=None)
        source = sdk.register_source("https://example.test/skos", "document", documentKind="report")["id"]
        # On the same write, pin the existing kind but infer the new genre.
        sdk._update_entity(source, sourceKind="document", kindConceptId=document, documentKind="brief")

        sdk._update_entity(source, sourceKind="github_issue", documentKind="decisionDoc",
                           kindConceptId=None, genreConceptId=" ")
        other = sdk.register_source("https://example.test/genre", "document", documentKind="brief")["id"]
        sdk._update_entity(other, genreConceptId=f"\t{brief} ")
        sdk._update_entity(other, sourceKind="github_issue", documentKind="planDoc")
        url = "https://example.test/repeat"
        repeat = sdk.register_source(url, "document", documentKind="brief")["id"]
        for _ in range(2):
            sdk.register_source(url, "document", documentKind="brief",
                                kindConceptId=f" {document} ", genre_concept_id=f" {brief} ")
        sdk._update_entity(repeat, sourceKind="github_issue", documentKind="decisionDoc")
        live = graph_types(sdk._get_proj())

    with contextlib.closing(FalkorProjection(str(path.parent / "rebuilt.db"))) as rebuilt:
        rebuilt.rebuild_all(str(path.parent), confirm_destructive=True)
        replayed = graph_types(rebuilt)

    expected = sorted([
        *([key, "HAS_KIND", goal, goal, "goal"] for key in (point, created, unassigned)),
        [pinned, "HAS_KIND", goal, goal, "observation"],
        [source, "HAS_KIND", document, document, "github_issue"],
        [source, "HAS_GENRE", decision, decision, "decisionDoc"],
        [other, "HAS_KIND", issue, issue, "github_issue"],
        [other, "HAS_GENRE", brief, brief, "planDoc"],
        [repeat, "HAS_KIND", document, document, "github_issue"],
        [repeat, "HAS_GENRE", brief, brief, "decisionDoc"],
    ])
    assert (live, replayed) == (expected, expected)

    events = _journal_records(path)
    assert len([e for e in events if e["type"] == "SourceCreated" and e["id"] == repeat]) == 2
    # An explicit same-value assignment through EntityKindSet also survives
    # the next inferred revision in the in-memory journal view.
    revised = [*events, {"type": "EntityKindSet", "entity_label": "Point",
                         "entity_id": point, "kindConceptId": goal},
               {"type": "PointRevised", "id": point, "pointKind": "observation",
                "kindConceptId": resolve("observation", table="point"), "_skos_inferred": ["kind"]}]
    assert fold(revised)[point]["kindConceptId"] == goal
    org, graph = tenant
    with contextlib.closing(_record_replay_db()) as app, app:
        seed_type_schemes_to_store(record_conn=app, org_id=org, graph_id=graph)
        for _ in range(2):
            record_projection.replay(events, app, org_id=org, graph_id=graph)
            with record_projection.scope_connection(app, org) as cur:
                cur.execute("SELECT node_key, kind_concept_id FROM public.point "
                            "WHERE org_id=%s AND graph_id=%s", tenant)
                assert dict(cur.fetchall()) == dict.fromkeys((point, pinned, created, unassigned), goal)
                # The old writer updates raw kinds alone. It cannot repair a pinned ID.
                cur.execute("UPDATE public.point SET point_kind='observation' "
                            "WHERE org_id=%s AND graph_id=%s", tenant)
                cur.execute("UPDATE public.source SET source_kind='github_issue', document_kind='spec' "
                            "WHERE org_id=%s AND graph_id=%s", tenant)
                cur.execute("SELECT node_key, kind_concept_id FROM public.point "
                            "WHERE org_id=%s AND graph_id=%s", tenant)
                observation = resolve("observation", table="point")
                assert dict(cur.fetchall()) == {
                    point: observation, pinned: goal, created: observation, unassigned: observation,
                }
                cur.execute("SELECT kind_concept_id, genre_concept_id FROM public.source "
                            "WHERE org_id=%s AND graph_id=%s AND node_key=%s", (*tenant, source))
                assert cur.fetchone() == (document, spec)
                cur.execute("SELECT src_key, rel_type, tgt_key FROM public.relation "
                            "WHERE org_id=%s AND graph_id=%s AND rel_type IN ('HAS_KIND','HAS_GENRE')", tenant)
                assert sorted(cur.fetchall()) == sorted([
                    (point, "HAS_KIND", observation), (pinned, "HAS_KIND", goal),
                    (created, "HAS_KIND", observation), (unassigned, "HAS_KIND", observation),
                    (source, "HAS_KIND", document), (source, "HAS_GENRE", spec),
                    (other, "HAS_KIND", issue), (other, "HAS_GENRE", brief),
                    (repeat, "HAS_KIND", document), (repeat, "HAS_GENRE", brief),
                ])
                # Replay from the durable record's own payload, not the original SDK dictionaries.
                cur.execute("SELECT event_type, payload, recorded_at FROM public.journal_event "
                            "WHERE org_id=%s AND graph_id=%s ORDER BY seq", tenant)
                events = [dict(payload, type=kind, ts=ts.isoformat()) for kind, payload, ts in cur.fetchall()]

        # A full native export must preserve the distinction on the next edit,
        # even when the old writer changed the raw kind after the SDK write.
        from tortoise.export import export_snapshot_from_record, serialize_export
        from tortoise.hosted_backup import restore_graph

        dump, _ = serialize_export(export_snapshot_from_record(app, org, graph), redact=False)
    # Embedded databases recover adjacent journals on open. Restore into
    # a separate directory so the dump is the only source of these rows.
    restore_dir = path.parent / "restore"
    restore_dir.mkdir()
    with contextlib.closing(FalkorProjection(str(restore_dir / "restored.db"))) as restored:
        restore_graph(restored.g, json.loads(dump))
        for key in (point, pinned):
            restored.apply({"type": "PointRevised", "id": key, "pointKind": "decision"})
        restored.apply({"type": "EntityMutated", "op": "revise", "label": "Source", "id": repeat,
                        "state": {"sourceKind": "github_issue", "documentKind": "decisionDoc"}})
        assert [r[:4] for r in graph_types(restored) if r[0] in (point, pinned, repeat)] == sorted([
            [point, "HAS_KIND", resolve("decision", table="point"), resolve("decision", table="point")],
            [pinned, "HAS_KIND", goal, goal],
            [repeat, "HAS_KIND", document, document],
            [repeat, "HAS_GENRE", brief, brief],
        ])


def test_source_types_follow_document_and_registration_writes_after_eviction(capture_sdk, no_record_dsn, tenant):
    from tests.test_15783_skos_type_schemes import _evict_sources
    from tortoise.cache_projection import read_record_view
    from tortoise.skos_kind_resolver import resolve_kind_concept_id as resolve
    from tortoise.skos_type_seeder import seed_type_schemes_to_store

    org, graph = tenant
    issue = resolve("github_issue", table="source")
    brief = resolve("brief", table="document")
    spec = resolve("spec", table="document")
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    sdk, path = capture_sdk()
    with contextlib.closing(sdk), contextlib.closing(_record_replay_db()) as app, app:
        proj = sdk._get_proj()
        seed_type_schemes_to_store(record_conn=app, org_id=org, graph_id=graph)

        def types():
            return proj.g.ro_query(
                "MATCH (s:Source) OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
                "OPTIONAL MATCH (s)-[:HAS_GENRE]->(g:Concept) "
                "RETURN s.url,s.id,s.sourceKind,s.documentKind,s.kindConceptId,k.id,s.genreConceptId,g.id "
                "ORDER BY s.url"
            ).result_set

        expected = []
        for mode in ("cold", "pinned", "reference", "warm"):
            url = "https://example.test/" + mode
            pin = {"genreConceptId": spec} if mode == "pinned" else {}
            owner = sdk.register_source(url, "github_issue", documentKind="spec", contentHash="v1", **pin)["id"]
            if mode != "warm":
                _evict_sources(proj, [url])
            if mode == "reference":
                sdk._apply_and_journal(proj, dict(type="PointAdded", point=dict(
                    id="p", content="Excerpt", pointKind="statement", extractedFrom=url)))
                assert proj.g.ro_query(
                    "MATCH (s:Source {id:$id}) RETURN s.title,s.contentHash,s.ingestedAt IS NOT NULL",
                    params={"id": owner},
                ).result_set == [[url, "", True]]
                sdk.update_knowledge(owner, title="Edited")
                assert [r for r in types() if r[0] == url] == [
                    [url, owner, "github_issue", "spec", issue, issue, spec, spec]]
            assert sdk.register_source(url, "document", documentKind="brief", contentHash="v2")["id"] == owner
            genre = spec if pin else brief
            expected.append([url, owner, "github_issue", "brief", issue, issue, genre, genre])
        # Filling an absent kind is a change even without a version change.
        blank = "https://example.test/hashless"
        owner = sdk.register_source(blank, "")["id"]
        assert sdk.register_source(blank, "github_issue")["id"] == owner
        expected.append([blank, owner, "github_issue", None, issue, issue, None, None])
        # #5013 Q2. On a fresh document, SDK inference from a caller's
        # provenance kind cannot override the document's own type.
        sdk.create_entity(type="document", name="Fresh", documentKind="brief", sourceKind="github_issue")
        events = _journal_records(path)
        fresh, = [event["id"] for event in events if event["type"] == "DocumentCreated"]
        doc = resolve("document", table="source")
        expected.append([fresh, fresh, "document", "brief", doc, doc, brief, brief])
        expected.sort()
        assert types() == expected
        record_projection.replay(events, app, org_id=org, graph_id=graph, position=False)
        proj.rebuild_from_record(read_record_view(app, org_id=org, graph_id=graph), confirm_destructive=True)
        assert types() == expected


@pytest.mark.parametrize("variant_identity", [{}, {"id": "src_variant"}], ids=["implicit", "explicit"])
def test_source_and_document_variants_adopt_the_registered_record_identity(tenant, variant_identity):
    """Canonical spelling variants retain the first URL, ID and both kinds of metadata."""
    from tortoise.skos_kind_resolver import resolve_kind_concept_id as resolve
    from tortoise.skos_type_seeder import seed_type_schemes_to_store

    org, graph = tenant
    original = resolve("document", table="source")
    issue = resolve("github_issue", table="source")
    assert original and issue and original != issue
    canonical = "https://example.test/a/b"
    first = canonical + "?utm_source=original"
    variant = "https://Example.TEST/a/b/?utm_source=x#frag"
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    events = json.dumps([
        {"type": "SourceCreated", "id": "src_existing", "url": first, "title": "Initial",
         "sourceKind": "document", "kindConceptId": original},
        {"type": "DocumentCreated", "id": variant, "document_kind": "brief"},
        {"type": "SourceCreated", **variant_identity, "url": variant, "title": "Adopted",
         "sourceKind": "document", "kindConceptId": issue},
    ])
    for attempt in range(5):
        if attempt in (2, 3):
            # Simulate an upgrade. Keep the journal and adopted Source,
            # with no historical ownership decisions in the new table.
            with contextlib.closing(_record_db()) as admin, admin, admin.cursor() as cur:
                cur.execute("DELETE FROM public.source_edit_binding WHERE org_id=%s AND graph_id=%s", tenant)
                assert cur.rowcount > 0
        with contextlib.closing(_record_replay_db()) as app, app:
            seed_type_schemes_to_store(record_conn=app, org_id=org, graph_id=graph)
            if attempt in (2, 4):
                # Exercise direct unpositioned read-back on upgrade, then
                # again after a numbered replay on a fresh upgrade.
                # The old journal assigned a timestamp to the first creation.
                # Even this spelling must not roll the later assignment back.
                with record_projection.scope_connection(app, org) as cur:
                    cur.execute("SELECT event_type,recorded_at,payload FROM public.journal_event "
                                "WHERE org_id=%s AND graph_id=%s AND seq=1", tenant)
                    kind, ts, payload = cur.fetchone()
                event = dict(payload, type=kind, ts=ts.isoformat())
                record_projection.replay([event], app, org_id=org, graph_id=graph, position=False)
            else:
                record_projection.replay(json.loads(events), app, org_id=org, graph_id=graph)
            with record_projection.scope_connection(app, org) as cur:
                cur.execute("SELECT s.id,s.url,s.canonical_url,s.title,s.document_kind,s.kind_concept_id,r.tgt_key "
                            "FROM public.source s LEFT JOIN public.relation r ON r.org_id=s.org_id "
                            "AND r.graph_id=s.graph_id AND r.src_label='Source' AND r.src_key=s.id "
                            "AND r.rel_type='HAS_KIND' WHERE s.org_id=%s AND s.graph_id=%s", tenant)
                assert cur.fetchall() == [("src_existing", first, canonical, "Adopted", "brief", issue, issue)]
                cur.execute("SELECT seq FROM public.journal_event WHERE org_id=%s AND graph_id=%s ORDER BY seq",
                            tenant)
                assert cur.fetchall() == [(1,), (2,), (3,)]


@pytest.mark.parametrize("position", [True, False])
def test_source_retries_preserve_the_original_owner(tenant, tmp_path, position):
    """Replaying a committed edit cannot transfer it to the next owner of a URL."""
    from tortoise.projection import FalkorProjection
    from tortoise.skos_kind_resolver import resolve_kind_concept_id as resolve
    from tortoise.skos_type_seeder import seed_type_schemes_to_store
    from tortoise.source_identity import deterministic_source_id

    org, graph = tenant
    issue = resolve("github_issue", table="source")
    document = resolve("document", table="source")
    assert issue and document and issue != document

    def create(key, url):
        return {"type": "SourceCreated", "id": key, "url": url, "title": key, "sourceKind": "document"}

    def revise(key, **state):
        return {"type": "EntityMutated", "label": "Source", "op": "revise", "id": key, "state": state}

    old = "https://example.test/old"
    legacy = "https://example.test/legacy"
    foreign = old + "/foreign"
    implicit_id = deterministic_source_id(foreign)
    history = [
        create("src_a", old),
        revise(old, url=old + "/new", title="Moved", kindConceptId=issue),
        create("src_b", old + "/temp"),
        revise("src_b", url=old),
        {**create(legacy, legacy), "kindConceptId": issue},
        revise(legacy, url=legacy + "/new"),
        create("src_c", legacy + "/temp"),
        revise("src_c", url=legacy),
        {"type": "SourceCreated", "url": foreign, "title": "Foreign", "sourceKind": "document",
         "kindConceptId": issue},
        revise(implicit_id, url=foreign + "/new"),
        create("src_d", foreign),
    ]
    pair = [
        revise(legacy, title="Deleted", kindConceptId=issue),
        {"type": "EntityMutated", "label": "Source", "op": "delete", "id": legacy},
    ]
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    with contextlib.closing(FalkorProjection(str(tmp_path / "owners.db"))) as proj:
        def apply(events, start):
            # A retry gets a new connection and independent copies in each store.
            batch = json.dumps(events)
            with contextlib.closing(_record_replay_db()) as app, app:
                seed_type_schemes_to_store(record_conn=app, org_id=org, graph_id=graph)
                record_projection.replay(json.loads(batch), app, org_id=org, graph_id=graph,
                                         position=position, start_seq=start)
            for event in json.loads(batch):
                proj.apply(event)

        def check(expected, extra=0):
            with contextlib.closing(_record_replay_db()) as app, app, record_projection.scope_connection(app, org) as cur:
                cur.execute("SELECT s.id,s.url,s.title,s.kind_concept_id,r.tgt_key,s.canonical_url FROM public.source s "
                            "LEFT JOIN public.relation r ON r.org_id=s.org_id AND r.graph_id=s.graph_id "
                            "AND r.src_label='Source' AND r.src_key=s.id AND r.rel_type='HAS_KIND' "
                            "WHERE s.org_id=%s AND s.graph_id=%s ORDER BY s.id", tenant)
                record = [list(row) for row in cur.fetchall()]
                cur.execute("SELECT count(*) FROM public.journal_event WHERE org_id=%s AND graph_id=%s", tenant)
                assert cur.fetchone() == (len(history + pair) + extra if position else 0,)
            live = proj.g.ro_query(
                "MATCH (s:Source) OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
                "RETURN s.id,s.url,s.title,s.kindConceptId,k.id,s.canonicalUrl ORDER BY s.id"
            ).result_set
            assert (record, live) == (expected, expected)

        expected = sorted([
            [implicit_id, foreign + "/new", "Foreign", issue, issue, foreign + "/new"],
            ["src_d", foreign, "src_d", document, document, foreign],
            ["src_a", old + "/new", "Moved", issue, issue, old + "/new"],
            ["src_b", old, "src_b", document, document, old],
            ["src_c", legacy, "src_c", document, document, legacy],
        ])
        apply(history, 1)
        apply(pair, len(history) + 1)
        check(expected)
        apply(pair, len(history) + 1)
        check(expected)
        apply(history + pair, 1)
        check(expected)
        # A new legacy edit by the newly unique address remains valid.
        apply([revise(old, title="New owner")], len(history + pair) + 1)
        next(row for row in expected if row[0] == "src_b")[2] = "New owner"
        check(expected, extra=1)
        # A later URL-only registration still names the current raw
        # owner even when it has a separate canonical address.
        pr = resolve("github_pr", table="source")
        assert pr and pr not in (issue, document)
        replacement = next(row for row in expected if row[0] == "src_d")
        apply([revise("src_d", canonicalUrl=foreign + "/canonical")], len(history + pair) + 2)
        replacement[-1] = foreign + "/canonical"
        check(expected, extra=2)
        new_registration = [
            {"type": "SourceCreated", "url": foreign, "title": "src_d", "sourceKind": "document",
             "kindConceptId": pr, "ts": "2026-12-13T12:00:00Z"},
        ]
        replacement[3:5] = [pr, pr]
        for _ in range(2):
            apply(new_registration, len(history + pair) + 3)
            check(expected, extra=3)


def _seed_source_replay_types(app, tenant):
    """Repeated restores only need the shipped types used in these histories."""
    from tortoise.live_write import replay_seed_events
    from tortoise.skos_kind_resolver import resolve_kind_concept_id as resolve
    from tortoise.skos_type_seeder import build_type_scheme_seed_events

    ids = {resolve("document", table="source"), resolve("github_issue", table="source"),
           resolve("brief", table="document"), resolve("transcript", table="document"),
           resolve("statement", table="point")}
    assert None not in ids
    events = [event for event in build_type_scheme_seed_events()
              if event["type"] == "ConceptSchemeUpserted" or event.get("id") in ids]
    replay_seed_events(events, app, org_id=tenant[0], graph_id=tenant[1])


@pytest.mark.parametrize("delivery", ["numbered", "unpositioned", "allocated", "mixed"])
def test_dated_source_deliveries_follow_event_identity_after_url_reuse(tenant, tmp_path, delivery):
    """An identified edit has its own owner even when its journal alias is ambiguous."""
    from tests.test_12894_record_cursor_live import _seed_and_arm
    from tortoise.cache_projection import read_record_view
    from tortoise.projection import FalkorProjection
    from tortoise.skos_kind_resolver import resolve_kind_concept_id as resolve

    org, graph = tenant
    issue = resolve("github_issue", table="source")
    doc = resolve("document", table="source")
    assert issue and doc and issue != doc
    # PostgreSQL rounds the seventh digit. Truncation would identify another delivery.
    instant = "2026-12-14T00:00:01.1234559"
    equivalent = "2026-12-13T19:00:01.123456-05:00"

    def revise(key, **state):
        return dict(type="EntityMutated", label="Source", op="revise", id=key, state=state)

    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    with (contextlib.closing(_record_replay_db()) as app, app,
          contextlib.closing(FalkorProjection(str(tmp_path / "dated.db"))) as proj):
        _seed_source_replay_types(app, tenant)
        if delivery == "allocated":
            _seed_and_arm(app, org, graph, 0)
        with app.cursor() as cur:
            cur.execute("SET TIME ZONE 'America/New_York'")
        start = 1

        def apply(*events, retry=False):
            nonlocal start
            batch = json.dumps(events)
            record_projection.replay(json.loads(batch), app, org_id=org, graph_id=graph,
                                     position=not retry and delivery != "unpositioned",
                                     start_seq=start if delivery in ("numbered", "mixed") and not retry else 1,
                                     allocate=not retry and delivery == "allocated")
            app.commit()
            if not retry:
                start += len(events)
            for i, event in enumerate(json.loads(batch)):
                ordinal = start - len(events) - 1 + i if delivery == "numbered" and not retry else None
                proj.apply(event, journal_seq=ordinal)

        def check(expected, projection=proj):
            with record_projection.scope_connection(app, org) as cur:
                cur.execute("SELECT s.id,s.url,s.title,s.kind_concept_id,r.tgt_key FROM public.source s "
                            "LEFT JOIN public.relation r ON r.org_id=s.org_id AND r.graph_id=s.graph_id "
                            "AND r.src_label='Source' AND r.src_key=s.id AND r.rel_type='HAS_KIND' "
                            "WHERE s.org_id=%s AND s.graph_id=%s AND s.id IN (%s,%s) ORDER BY s.id",
                            (*tenant, a, b))
                stored = [list(row) for row in cur.fetchall()]
            live = projection.g.ro_query(
                "MATCH (s:Source) WHERE s.id IN $ids OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
                "RETURN s.id,s.url,s.title,s.kindConceptId,k.id ORDER BY s.id", params={"ids": [a, b]}
            ).result_set
            assert (stored, live) == (expected, expected)

        for op in ("edit", "registration", "assignment"):
            a, b = "A_" + op, "B_" + op
            url = "https://example.test/" + op
            create = dict(type="SourceCreated", url=url, sourceKind="document")
            body = {
                "edit": dict(revise(url, title="Edited", kindConceptId=issue), entityLabel="Point"),
                "registration": dict(create, kindConceptId=issue),
                "assignment": dict(type="EntityKindSet", entity_label=False if delivery == "allocated" else "",
                                   entityLabel="Source",
                                   entityId=url, kindConceptId=issue),
            }[op]
            first = dict(body, ts=instant, event_id=op + "-first")
            seq = start + 1
            apply(dict(create, id=a, title="A"), first, revise(a, url=url + "/new"), dict(create, id=b, title="B"))
            old = [a, url + "/new", "Edited" if op == "edit" else "A", issue, issue]
            current = [b, url, "B", doc, doc]
            check([old, current])
            if delivery == "unpositioned":
                anonymous = dict(body, ts=equivalent)
            else:
                with record_projection.scope_connection(app, org) as cur:
                    cur.execute("SELECT event_type, recorded_at, payload FROM public.journal_event "
                                "WHERE org_id=%s AND graph_id=%s AND seq=%s", (*tenant, seq))
                    kind, ts, payload = cur.fetchone()
                    # Offset-free captures use UTC regardless of the session zone.
                    from datetime import datetime

                    assert ts == datetime.fromisoformat(equivalent)
                    anonymous = dict(payload, type=kind, ts=ts.isoformat())
            if delivery == "numbered":
                # A warm fold already saw this position with the event ID.
                # A dropped replay would leave the newer value on A.
                changed = "Latest" if op == "edit" else "A"
                apply(revise(a, title=changed, kindConceptId=doc))
                check([[a, url + "/new", changed, doc, doc], current])
                record_projection.replay([dict(anonymous)], app, org_id=org, graph_id=graph, start_seq=seq)
                app.commit()
                proj.apply(dict(anonymous, seq=999), journal_seq=seq - 1)
                check([old, current])
            apply(dict(first, ts=equivalent, seq=999), dict(anonymous, seq=998), retry=True)
            check([old, current])
            apply(revise(a, title="Latest", kindConceptId=doc))
            old = [a, url + "/new", "Latest", doc, doc]
            # Only the event ID changes. A new operation must target B.
            apply(dict(first, event_id=op + "-second"), retry=delivery == "mixed")
            check([old, [b, url, "Edited" if op == "edit" else "B", issue, issue]])
            apply(revise(b, title="Current", kindConceptId=doc))
            current = [b, url, "Current", doc, doc]
            # Neither a forged ordinal nor a rebuild can disambiguate this alias.
            apply(dict(anonymous, seq=seq), retry=True)
            check([old, current])
            proj.rebuild_from_record(read_record_view(app, org_id=org, graph_id=graph), confirm_destructive=True)
            apply(anonymous, retry=True)
            check([old, current])
            # A known ID still names A after restore. Neither dropping the
            # retry nor treating it as an anonymous delivery is correct.
            apply(dict(first, ts=equivalent), retry=True)
            check([[a, url + "/new", "Edited" if op == "edit" else "Latest", issue, issue], current])
            apply(revise(a, title="Latest", kindConceptId=doc))
            # Same journal operation, different capture instant.
            apply(dict(anonymous, ts="2026-12-14T00:00:02.123456Z"), retry=True)
            check([old, [b, url, "Edited" if op == "edit" else "Current", issue, issue]])

            if delivery in ("mixed", "allocated"):
                # A pre-binding journal keeps the payload and instant but loses
                # the event ID. The original JSONL must not retarget B on upgrade.
                apply(revise(b, title="Current", kindConceptId=doc))
                with contextlib.closing(_record_db()) as admin, admin, admin.cursor() as cur:
                    cur.execute("DELETE FROM public.source_edit_binding WHERE org_id=%s AND graph_id=%s", tenant)
                    assert cur.rowcount > 0
                if delivery == "allocated":
                    # A new issued operation cannot account for an unknown earlier one.
                    apply(dict(first, event_id=op + "-third"))
                    check([old, [b, url, "Edited" if op == "edit" else "Current", issue, issue]])
                    apply(revise(b, title="Current", kindConceptId=doc))
                # A historical gap at T cannot block a different instant.
                proj.rebuild_from_record(read_record_view(app, org_id=org, graph_id=graph), confirm_destructive=True)
                fresh = dict(first, ts="2026-12-14T00:00:03.123456Z")
                record_projection.replay([dict(fresh)], app, org_id=org, graph_id=graph, position=False)
                proj.apply(fresh)
                check([old, [b, url, "Edited" if op == "edit" else "Current", issue, issue]])
                app.rollback()
                # Start each retry from the same snapshot. A refusal can
                # itself add a NULL alias that would mask a second retry.
                if delivery == "mixed" and op == "assignment":
                    from tortoise.export import export_snapshot_from_record, serialize_export
                    from tortoise.hosted_backup import restore_graph

                    dump, _ = serialize_export(export_snapshot_from_record(app, org, graph), redact=False)
                    with contextlib.closing(FalkorProjection(str(tmp_path / "history.db"))) as native:
                        restore_graph(native.g, json.loads(dump))
                        native.apply(dict(first, ts=equivalent))
                        check([old, current], native)
                for retry_event in (anonymous, dict(first, ts=equivalent)):
                    proj.rebuild_from_record(read_record_view(app, org_id=org, graph_id=graph),
                                             confirm_destructive=True)
                    record_projection.replay([dict(retry_event)], app, org_id=org, graph_id=graph, position=False)
                    proj.apply(dict(retry_event))
                    check([old, current])
                    if delivery == "allocated" and retry_event.get("event_id"):
                        # A committed refusal belongs to X even when a
                        # later write of X obtains a new position.
                        app.commit()
                        issued = record_projection.replay([dict(retry_event)], app, org_id=org, graph_id=graph,
                                                          allocate=True)
                        app.commit()
                        assert issued.first_seq == start
                        proj.apply(dict(retry_event), journal_seq=issued.first_seq - 1)
                        start += 1
                        check([old, current])
                    else:
                        app.rollback()

        if delivery == "allocated":
            # One batch, three decisions at the same instant. The first
            # anonymous edit succeeds, the last must stay refused even
            # after rebuilding from the allocated journal positions.
            a, b = "A_batch", "B_batch"
            url = "https://example.test/batch"
            edit = dict(revise(url, title="Edited"), ts=instant)
            first_ordinal = start
            apply(dict(type="SourceCreated", id=a, url=url, sourceKind="document"),
                  edit, revise(a, url=url + "/new", title="Latest"),
                  dict(type="SourceCreated", id=b, url=url, sourceKind="document"),
                  dict(edit, event_id="other"), revise(b, title="Current"), edit)
            expected = [[a, url + "/new", "Latest", doc, doc], [b, url, "Current", doc, doc]]
            check(expected)
            proj.rebuild_from_record(read_record_view(app, org_id=org, graph_id=graph), confirm_destructive=True)
            proj.apply(dict(edit), journal_seq=start - 2)
            check(expected)
            proj.apply(dict(edit), journal_seq=first_ordinal)
            assert proj.g.ro_query(
                "MATCH (s:Source) WHERE s.id IN $ids RETURN s.id,s.title ORDER BY s.id", params={"ids": [a, b]}
            ).result_set == [[a, "Edited"], [b, "Current"]]

            # The first edit had no owner. Its refusal belongs to that ID only.
            a, b = "A_missing", "B_missing"
            missing = "https://example.test/missing"
            rejected = dict(revise(missing, title="Real edit"), ts=instant, event_id="rejected")
            apply(rejected, dict(type="SourceCreated", id=b, url=missing, sourceKind="document", title="B"))
            apply(rejected, retry=True)
            check([[b, missing, "B", doc, doc]])
            apply(dict(rejected, event_id="accepted"), retry=True)
            check([[b, missing, "Real edit", doc, doc]])


def test_legacy_source_adoption_and_point_provenance_survive_reconstruction(tenant, tmp_path):
    from tests.test_15783_skos_type_schemes import _evict_sources
    from tortoise.cache_projection import read_record_view
    from tortoise.projection import FalkorProjection
    from tortoise.skos_kind_resolver import resolve_kind_concept_id as resolve

    org, graph = tenant
    raw = "https://example.test/a/b"
    canonical = raw + "/canonical"
    variant = "https://Example.TEST/a/b/?utm_source=x#frag"
    issue = resolve("github_issue", table="source")
    assert issue and issue != resolve("document", table="source")
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    with (contextlib.closing(_record_replay_db()) as app, app,
          contextlib.closing(FalkorProjection(str(tmp_path / "provenance.db"))) as proj):
        _seed_source_replay_types(app, tenant)

        def apply(*events):
            batch = json.dumps(events)
            record_projection.replay(json.loads(batch), app, org_id=org, graph_id=graph, position=False)
            app.commit()
            for event in json.loads(batch):
                proj.apply(event)

        def rebuild(*, confirm_destructive: bool):
            view = read_record_view(app, org_id=org, graph_id=graph)
            proj.rebuild_from_record(view, confirm_destructive=confirm_destructive)

        def point(key, ref):
            return dict(type="PointAdded", point=dict(id=key, content="Excerpt", pointKind="statement",
                                                      extractedFrom=ref))

        def revise(key, **state):
            return dict(type="EntityMutated", label="Source", op="revise", id=key, state=state)

        def links():
            return proj.g.ro_query(
                "MATCH (p:Point)-[:extractedFrom]->(s:Source) RETURN p.id,s.id ORDER BY p.id"
            ).result_set

        apply(dict(type="SourceCreated", id="src_a", url=raw, sourceKind="document"))
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("UPDATE public.source SET canonical_url=NULL WHERE org_id=%s AND graph_id=%s", tenant)
        rebuild(confirm_destructive=True)
        apply(point("legacy", variant))
        assert links() == [["legacy", "src_a"]]
        # Exercise cold registration independently of first-touch adoption.
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("UPDATE public.source SET canonical_url=NULL WHERE org_id=%s AND graph_id=%s", tenant)
        rebuild(confirm_destructive=True)
        assert links() == [["legacy", "src_a"]]
        _evict_sources(proj, [raw])
        apply(dict(type="SourceCreated", url=variant, title="Adopted", contentHash="v1",
                   sourceKind="document", kindConceptId=issue))

        def owners():
            return proj.g.ro_query(
                "MATCH (s:Source) OPTIONAL MATCH (s)-[:HAS_KIND]->(c:Concept) "
                "RETURN s.id,s.url,s.canonicalUrl,s.title,s.kindConceptId,c.id,s.sourceKind"
            ).result_set

        assert owners() == [["src_a", raw, raw, "Adopted", issue, issue, "document"]]
        rebuild(confirm_destructive=True)
        assert owners() == [["src_a", raw, raw, "Adopted", issue, issue, "document"]]
        apply(point("variant", variant), revise("src_a", canonicalUrl=canonical),
              point("raw", raw), point("canonical", canonical),
              point("stable", "src_a"))
        # Structural repoints must select the same endpoint as the original Point.
        with record_projection.scope_connection(app, org) as cur:
            for ref in (raw, canonical, "src_a"):
                target, params = record_projection._structural_target_resolution(
                    org, graph, "Source", "extractedFrom", ref, "")
                cur.execute(f"SELECT {target}", params)
                assert cur.fetchone() == ("src_a",)
        # The same raw address now has two owners and subsequently a canonical winner.
        apply(dict(type="SourceCreated", id="src_b", url=raw + "/other", sourceKind="document", title="Other"),
              revise("src_b", url=raw, canonicalUrl=raw + "/other"), point("ambiguous", raw))
        before = sorted(owners())
        apply(dict(type="DocumentCreated", id=raw, document_kind="brief", suppress_embedding=True))
        for restored in (False, True):
            if restored:
                rebuild(confirm_destructive=True)
            assert sorted(owners()) == before
            assert not proj.g.ro_query(
                "MATCH (s:Source) OPTIONAL MATCH (s)-[:HAS_GENRE]->(g:Concept) "
                "WITH s,g WHERE s.genreConceptId IS NOT NULL OR g IS NOT NULL RETURN s.id"
            ).result_set
        apply(revise("src_b", canonicalUrl=raw), point("registered", raw))

        apply(revise("src_b", url="src_a", canonicalUrl=raw + "/other"), point("warm", "src_a"))

        expected = [["canonical", "src_a"], ["legacy", "src_a"], ["raw", "src_a"], ["registered", "src_b"],
                    ["stable", "src_a"], ["variant", "src_a"], ["warm", "src_a"]]
        assert links() == expected
        rebuild(confirm_destructive=True)
        assert links() == expected
        _evict_sources(proj, [raw])
        apply(point("cold", "src_a"))
        assert links() == [["cold", "src_a"], ["registered", "src_b"]]
        rebuild(confirm_destructive=True)
        assert links() == sorted([*expected, ["cold", "src_a"]])

        # Folded references carry independent read versions through the same resolver.
        folded = point("folded", canonical)
        folded["point"]["extractedFromAll"] = [canonical, "src_b"]
        folded["point"]["sourceVersionTransit"] = [[canonical, "h1"], ["src_b", "h2"]]
        apply(folded)
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("SELECT tgt_key,source_version FROM public.relation WHERE org_id=%s AND graph_id=%s "
                        "AND src_key='folded' AND rel_type='extractedFrom' ORDER BY tgt_key", tenant)
            assert cur.fetchall() == [("src_a", "h1"), ("src_b", "h2")]
        rebuild(confirm_destructive=True)
        assert proj.g.ro_query(
            "MATCH (:Point {id:'folded'})-[r:extractedFrom]->(s:Source) RETURN s.id,r.sourceVersion ORDER BY s.id"
        ).result_set == [["src_a", "h1"], ["src_b", "h2"]]

        # The opposite spelling order needs the first Point's adoption to
        # persist before a normalized reference or registration arrives.
        original = "https://Example.TEST/other/?utm_source=x#frag"
        normalized = "https://example.test/other"
        apply(dict(type="SourceCreated", id="src_c", url=original, sourceKind="github_issue"))
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("UPDATE public.source SET canonical_url=NULL WHERE org_id=%s AND graph_id=%s AND id='src_c'",
                        tenant)
        rebuild(confirm_destructive=True)
        apply(point("first", original), point("second", normalized))

        def check_adoption(concept, title=None):
            assert [row for row in links() if row[0] in ("first", "second")] == [
                ["first", "src_c"], ["second", "src_c"]]
            extra = [row for row in owners() if row[0] not in ("src_a", "src_b")]
            assert [row[:3] + row[4:] for row in extra] == [
                ["src_c", original, normalized, concept, concept, "github_issue"]]
            if title:
                assert extra[0][3] == title

        check_adoption(issue)
        rebuild(confirm_destructive=True)
        check_adoption(issue)
        # Raw registrations can disagree even though the SDK retains the first kind.
        apply(dict(type="SourceCreated", url=normalized, sourceKind="document", title="Updated", contentHash="v1"))
        check_adoption(issue, "Updated")
        rebuild(confirm_destructive=True)
        check_adoption(issue, "Updated")
        document = resolve("document", table="source")
        apply(dict(type="SourceCreated", url=normalized, sourceKind="document", kindConceptId=document))
        check_adoption(document)
        rebuild(confirm_destructive=True)
        check_adoption(document)

        # An ID reference must heal from the stored spelling and survive eviction.
        original = "https://Example.TEST/by-id/?utm_source=x#frag"
        apply(dict(type="SourceCreated", id="src_d", url=original, sourceKind="document"))
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("UPDATE public.source SET canonical_url=NULL WHERE org_id=%s AND graph_id=%s AND id='src_d'",
                        tenant)
        rebuild(confirm_destructive=True)
        apply(point("by-id", "src_d"))
        assert [row for row in links() if row[0] == "by-id"] == [["by-id", "src_d"]]
        _evict_sources(proj, [original])
        apply(point("by-url", "https://example.test/by-id"))
        assert [row for row in links() if row[0] == "by-url"] == [["by-url", "src_d"]]
        rebuild(confirm_destructive=True)
        assert [row for row in links() if row[0].startswith("by-")] == [["by-id", "src_d"], ["by-url", "src_d"]]

        # DocumentCreated must adopt the same owner as a Point, including
        # a pre-canonical row and a registered owner absent from the cache.
        brief = resolve("brief", table="document")
        for mode in ("legacy", "evicted"):
            url = "https://example.test/doc/" + mode
            owner = "doc-" + mode
            apply(dict(type="SourceCreated", id=owner, url=url, sourceKind="document", kindConceptId=issue))
            if mode == "legacy":
                with record_projection.scope_connection(app, org) as cur:
                    cur.execute("UPDATE public.source SET canonical_url=NULL "
                                "WHERE org_id=%s AND graph_id=%s AND id=%s", (*tenant, owner))
                rebuild(confirm_destructive=True)
            else:
                _evict_sources(proj, [url])
            apply(dict(type="DocumentCreated", id=url + "/?utm_source=x", document_kind="brief",
                       suppress_embedding=True), revise(owner, title="Edited"))
            for restored in (False, True):
                if restored:
                    rebuild(confirm_destructive=True)
                assert proj.g.ro_query(
                    "MATCH (s:Source) WHERE s.url STARTS WITH $url "
                    "OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) OPTIONAL MATCH (s)-[:HAS_GENRE]->(g:Concept) "
                    "RETURN s.id,s.title,s.kindConceptId,k.id,s.genreConceptId,g.id", params={"url": url}
                ).result_set == [[owner, "Edited", issue, issue, brief, brief]]

        # A document that first names a legacy ID must adopt the stored URL.
        legacy_url = "https://Example.TEST/document-by-id/?utm_source=x#frag"
        apply(dict(type="SourceCreated", id="src_doc", url=legacy_url, sourceKind="github_issue"))
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("UPDATE public.source SET canonical_url=NULL "
                        "WHERE org_id=%s AND graph_id=%s AND id='src_doc'", tenant)
        rebuild(confirm_destructive=True)
        # The SDK's Document alias can carry an unrelated url beside its own ID.
        apply(dict(type="DocumentCreated", id="doc_free", url=legacy_url,
                   canonicalUrl="https://example.test/document-by-id", document_kind="brief", suppress_embedding=True))
        for restored in (False, True):
            if restored:
                rebuild(confirm_destructive=True)
            assert proj.g.ro_query(
                "MATCH (s:Source) WHERE s.id IN ['doc_free','src_doc'] "
                "OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) OPTIONAL MATCH (s)-[:HAS_GENRE]->(g:Concept) "
                "RETURN s.id,s.url,s.canonicalUrl,k.id,g.id ORDER BY s.id"
            ).result_set == [["doc_free", "doc_free", "doc_free", document, brief],
                             ["src_doc", legacy_url, None, issue, None]]
        # A supplied url owned by no other Source is the document's address in
        # BOTH stores: the graph fold and the record plan share the guard.
        free_url = "https://example.test/free-doc-url"
        apply(dict(type="DocumentCreated", id="doc_free_url", url=free_url,
                   document_kind="brief", suppress_embedding=True))
        for restored in (False, True):
            if restored:
                rebuild(confirm_destructive=True)
            assert proj.g.ro_query(
                "MATCH (s:Source {id:'doc_free_url'}) RETURN s.url,s.canonicalUrl"
            ).result_set == [[free_url, free_url]]
            with record_projection.scope_connection(app, org) as cur:
                cur.execute("SELECT url, canonical_url FROM public.source "
                            "WHERE org_id=%s AND graph_id=%s AND id='doc_free_url'", tenant)
                assert cur.fetchone() == (free_url, free_url)
        apply(dict(type="DocumentCreated", id="src_doc", document_kind="brief", suppress_embedding=True),
              point("document-by-url", "https://example.test/document-by-id"))
        for restored in (False, True):
            if restored:
                rebuild(confirm_destructive=True)
            assert [row for row in links() if row[0] == "document-by-url"] == [["document-by-url", "src_doc"]]

        # A reference cannot invent a document assignment for an unknown raw kind.
        unknown = "session:unknown"
        apply(dict(type="SourceCreated", id="src_unknown", url=unknown, sourceKind="custom-unmapped"))
        _evict_sources(proj, [unknown])
        apply(point("unknown", unknown))
        assert proj.g.ro_query(
            "MATCH (s:Source {id:'src_unknown'}) OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
            "RETURN s.sourceKind,s.kindConceptId,k.id,s.is_episodic"
        ).result_set == [["custom-unmapped", None, None, True]]
        rebuild(confirm_destructive=True)
        assert next(row[4:] for row in owners() if row[0] == "src_unknown") == [None, None, "custom-unmapped"]

        apply(dict(type="DocumentCreated", id="src_unknown", document_kind="brief", suppress_embedding=True,
                   sourceKind="document", kindConceptId=document, _skos_inferred=["kind"]))
        for restored in (False, True):
            if restored:
                rebuild(confirm_destructive=True)
            assert proj.g.ro_query(
                "MATCH (s:Source {id:'src_unknown'}) OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
                "OPTIONAL MATCH (s)-[:HAS_GENRE]->(g:Concept) "
                "RETURN s.sourceKind,s.kindConceptId,k.id,s.genreConceptId,g.id"
            ).result_set == [["custom-unmapped", None, None, brief, brief]]

        # A historical genre demotion cannot move a metered document to transcript.
        apply(dict(type="DocumentCreated", id="empty", document_kind="", suppress_embedding=True),
              dict(type="DocumentCreated", id="omitted", suppress_embedding=True))
        rebuild(confirm_destructive=True)
        metered = [unknown, "empty", "omitted"]
        _evict_sources(proj, metered)
        proj.apply(dict(type="EventRecorded", event=dict(
            id="empty-reference", eventKind="sessionCaptured", objectType="Document", object="empty")))
        assert proj.g.ro_query(
            "MATCH (:Event {eventId:'empty-reference'})-[:produces]->(s:Source) "
            "RETURN s.id,s.documentKind,s.genreConceptId"
        ).result_set == [["empty", "", None]]
        apply(dict(type="DocumentCreated", id=unknown, documentKind="transcript", suppress_embedding=True),
              *(dict(type="DocumentCreated", id=key, document_kind="transcript", suppress_embedding=True)
                for key in ("empty", "omitted")))
        blanks = ["https://example.test/blank/" + mode for mode in ("warm", "cold")]
        apply(*(dict(type="SourceCreated", url=url, sourceKind="") for url in blanks))
        _evict_sources(proj, [blanks[1]])
        apply(*(point("blank-" + url.rsplit("/", 1)[1], url) for url in blanks))
        assert proj.g.ro_query(
            "MATCH (:Point)-[:extractedFrom]->(s:Source) WHERE s.url IN $urls "
            "RETURN s.url,s.kindConceptId ORDER BY s.url", params={"urls": blanks},
        ).result_set == [[url, None] for url in sorted(blanks)]
        # A partial registration cannot fill the blank with a creation default.
        _evict_sources(proj, [blanks[1]])
        apply(*(dict(type="SourceCreated", url=url, contentHash="v2") for url in blanks))
        assert proj.g.ro_query(
            "MATCH (s:Source) WHERE s.url IN $urls OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
            "RETURN s.url,s.contentHash,s.sourceKind,s.kindConceptId,k.id ORDER BY s.url", params={"urls": blanks},
        ).result_set == [[url, "v2", "", None, None] for url in sorted(blanks)]
        _evict_sources(proj, [blanks[1]])
        apply(*(dict(type="SourceCreated", url=url, sourceKind="github_issue") for url in blanks))
        for restored in (False, True):
            if restored:
                rebuild(confirm_destructive=True)
            assert proj.g.ro_query(
                "MATCH (s:Source) WHERE s.url IN $urls OPTIONAL MATCH (s)-[:HAS_GENRE]->(g:Concept) "
                "RETURN s.id,s.documentKind,s.genreConceptId,g.id ORDER BY s.id", params={"urls": metered},
            ).result_set == [["empty", "", None, None], ["omitted", "", None, None],
                             ["src_unknown", "brief", brief, brief]]
            assert proj.g.ro_query(
                "MATCH (s:Source) WHERE s.url IN $urls OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
                "RETURN s.url,s.sourceKind,s.kindConceptId,k.id ORDER BY s.url", params={"urls": blanks},
            ).result_set == [[url, "github_issue", issue, issue] for url in sorted(blanks)]

        # A genuine miss keeps the literal document ID on both replay paths.
        ids = ["session:abc-123", "corpus://x/strategy.md", "doc_report.md"]
        apply(*(dict(type="DocumentCreated", id=key, document_kind="brief", suppress_embedding=True)
                for key in ids))
        for restored in (False, True):
            if restored:
                rebuild(confirm_destructive=True)
            assert proj.g.ro_query(
                "MATCH (s:Source) WHERE s.id IN $ids RETURN s.id,s.url,s.canonicalUrl ORDER BY s.id",
                params={"ids": ids},
            ).result_set == [[key, key, key] for key in sorted(ids)]

        # A vacated URL and the immutable ID derived from it are distinct references.
        from tortoise.source_identity import deterministic_source_id

        retired = "https://example.test/retired"
        previous = deterministic_source_id(retired)
        old_edit = dict(revise(retired, title="Old"), event_id="old-edit")
        apply(dict(type="SourceCreated", url=retired, sourceKind="document"), old_edit,
              dict(type="EntityMutated", label="Source", op="delete", id=previous),
              point("retired", retired),
              dict(type="SourceCreated", url=retired, title="New", sourceKind="document", event_id="new"),
              old_edit, point("replacement", retired))
        for restored in (False, True):
            if restored:
                rebuild(confirm_destructive=True)
            assert [row[0:4] for row in owners() if row[1] == retired] == [
                [previous + "-2", retired, retired, "New"]]
            assert [row for row in links() if row[0] in ("retired", "replacement")] == [
                ["replacement", previous + "-2"]]

        for mode in ("warm", "cold"):
            vacant = "https://example.test/vacated/" + mode
            owner = deterministic_source_id(vacant)
            apply(dict(type="SourceCreated", id=owner, url=vacant, sourceKind="document"),
                  revise(owner, url=vacant + "/new"))
            if mode == "cold":
                _evict_sources(proj, [vacant + "/new"])
            apply(point("vacant-" + mode, vacant))
            assert proj.g.ro_query(
                "MATCH (p:Point {id:$id}) OPTIONAL MATCH (p)-[:extractedFrom]->(s:Source) RETURN p.id,s.id",
                params={"id": "vacant-" + mode},
            ).result_set == [["vacant-" + mode, None]]
            apply(point("vacant-id-" + mode, owner),
                  dict(type="SourceCreated", id=mode, url=vacant, sourceKind="document"),
                  point("vacant-new-" + mode, vacant))
            for restored in (False, True):
                if restored:
                    rebuild(confirm_destructive=True)
                assert [row for row in links() if row[0].startswith("vacant-") and row[0].endswith(mode)] == [
                    ["vacant-id-" + mode, owner], ["vacant-new-" + mode, mode]]


@pytest.mark.parametrize("delivery", ["append", "dual", "anonymous", "identified", "dated", "legacy", "conflict"])
def test_live_source_delivery_preserves_the_recorded_owner(tenant, tmp_path, monkeypatch, delivery):
    """A bare journal retry edits A. A new allocation after restore edits B."""
    from tests.test_12894_record_cursor_live import _seed_and_arm
    from tortoise import live_write
    from tortoise.cache_projection import read_record_view
    from tortoise.projection import FalkorProjection
    from tortoise.record_writer import RecordWrite, RecordWriteOutcome

    org, graph = tenant
    allocate = delivery not in ("append", "conflict")
    url = "https://example.test/shared"
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    with (contextlib.closing(_record_replay_db()) as app, app,
          contextlib.closing(FalkorProjection(str(tmp_path / "live.db"))) as proj):
        if allocate:
            _seed_and_arm(app, org, graph, 0)
        # A matching append and allocation can both succeed when the
        # decision to skip the append was unavailable at the live door.
        monkeypatch.setattr(live_write, "_record_owns_position", lambda **kwargs: allocate and delivery != "dual")

        def project(event, seq, **kwargs):
            receipt = record_projection.replay([dict(event)], app, org_id=org, graph_id=graph,
                                               start_seq=1 if allocate else seq, allocate=allocate)
            app.commit()
            return RecordWrite(outcome=RecordWriteOutcome.APPLIED, events=1,
                               first_seq=receipt.first_seq, last_seq=receipt.last_seq)

        create = dict(type="SourceCreated", url=url, sourceKind="document")
        revise = dict(type="EntityMutated", label="Source", op="revise")
        events = [dict(create, id="A", title="A"),
                  dict(revise, id=url, state={"title": "Edited"}, seq=999),
                  dict(revise, id="A", state={"title": "Latest", "url": url + "/new"}),
                  dict(create, id="B", title="B")]
        if delivery == "identified":
            events[1]["event_id"] = "edit"
        if delivery in ("dated", "legacy"):
            events[1]["ts"] = "2026-12-14T14:00:01Z"
        for n, event in enumerate(events, 1):
            result = live_write.write(event, append=lambda n=n: n, project=project, projection=proj,
                                      durable=True, tenant=tenant)
            assert result.folded and result.record.applied
            if delivery == "conflict" and n == 2:
                # Establish an unpositioned decision for A before another
                # independent journal position binds the same edit to B.
                record_projection.replay([dict(event)], app, org_id=org, graph_id=graph, position=False)
                app.commit()
                proj.apply(dict(event))

        def check(titles):
            with record_projection.scope_connection(app, org) as cur:
                cur.execute("SELECT id,title FROM public.source WHERE org_id=%s AND graph_id=%s ORDER BY id", tenant)
                stored = [list(row) for row in cur.fetchall()]
            rows = proj.g.ro_query("MATCH (s:Source) RETURN s.id,s.title ORDER BY s.id").result_set
            assert stored == rows == titles

        check([["A", "Latest"], ["B", "B"]])
        if delivery == "conflict":
            for n, row in enumerate([events[1], dict(revise, id="B", state={"title": "Current"})], 5):
                result = live_write.write(row, append=lambda n=n: n, project=project, projection=proj,
                                          durable=True, tenant=tenant)
                assert result.folded and result.record.applied
                if n == 5:
                    check([["A", "Latest"], ["B", "Edited"]])
            _seed_and_arm(app, org, graph, 6)
            allocate = True
            result = live_write.write(events[1], append=lambda: 7, project=project, projection=proj,
                                      durable=True, tenant=tenant)
            assert result.folded and result.record.applied
            check([["A", "Latest"], ["B", "Current"]])
        if delivery in ("dated", "legacy"):
            if delivery == "legacy":
                with contextlib.closing(_record_db()) as admin, admin, admin.cursor() as cur:
                    cur.execute("DELETE FROM public.source_edit_binding WHERE org_id=%s AND graph_id=%s", tenant)
                    assert cur.rowcount > 0
            proj.rebuild_from_record(read_record_view(app, org_id=org, graph_id=graph), confirm_destructive=True)
            fresh = dict(events[1])
            if delivery == "dated":
                fresh.pop("ts")
            result = live_write.write(fresh, append=lambda: 5, project=project, projection=proj,
                                      durable=True, tenant=tenant)
            assert result.folded and result.record.applied
            check([["A", "Latest"], ["B", "Edited"]])
        else:
            with record_projection.scope_connection(app, org) as cur:
                cur.execute("SELECT event_type,recorded_at,payload FROM public.journal_event "
                            "WHERE org_id=%s AND graph_id=%s AND seq=%s",
                            (*tenant, 7 if delivery == "conflict" else 2))
                kind, ts, payload = cur.fetchone()
            retry = dict(payload, type=kind, ts=ts.isoformat())
            record_projection.replay([dict(retry)], app, org_id=org, graph_id=graph, position=False)
            # No positioned read before the bare retry. It must work on
            # the very first read of PostgreSQL's generated timestamp.
            proj.apply(retry, journal_seq=1 if delivery == "append" else None)
            check([["A", "Latest"], ["B", "Current"]] if delivery == "conflict"
                  else [["A", "Edited"], ["B", "B"]])


def test_worker_journal_capture_preserves_source_ownership(tenant, tmp_path, monkeypatch):
    """Exercise the real queued writer and retry without a trusted ordinal."""
    from tortoise import live_write, projection_worker
    from tortoise.log import EventLog
    from tortoise.projection import FalkorProjection
    from tortoise.skos_kind_resolver import resolve_kind_concept_id as resolve
    from tortoise.skos_type_seeder import seed_type_schemes_to_store

    org, graph = tenant
    issue = resolve("github_issue", table="source")
    doc = resolve("document", table="source")
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    with (contextlib.closing(_record_replay_db()) as app, app,
          contextlib.closing(FalkorProjection(str(tmp_path / "queued.db"))) as proj,
          contextlib.ExitStack() as cleanup):
        cleanup.callback(projection_worker.shutdown, drain=True, timeout=5)
        seed_type_schemes_to_store(record_conn=app, org_id=org, graph_id=graph)
        app.commit()
        monkeypatch.setenv("TORTOISE_RECORD_DSN", _app_role_dsn(os.environ["TEST_RECORD_DB_URI"]))
        monkeypatch.setenv(projection_worker.ENV_WORKER, "1")
        log = EventLog(tmp_path / "queued.jsonl")
        url = "https://example.test/queue"
        create = dict(type="SourceCreated", url=url, sourceKind="document")
        edit = dict(type="EntityMutated", op="revise", label="Source")
        for event in (dict(create, id="A", title="A"),
                      dict(edit, id=url, entityLabel="Point", event_id="first",
                           state=dict(title="Edited", kindConceptId=issue)),
                      dict(edit, id="A", state=dict(url=url + "/new", title="Latest", kindConceptId=doc)),
                      dict(create, id="B", title="B")):
            result = live_write.write(event, log=log, projection=proj, durable=True, tenant=tenant)
            assert result.folded and result.deferred
            assert projection_worker.wait_for_drain(timeout=20)
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("SELECT event_type,recorded_at,payload FROM public.journal_event "
                        "WHERE org_id=%s AND graph_id=%s AND seq=2", tenant)
            kind, ts, payload = cur.fetchone()
        retry = dict(payload, type=kind, ts=ts.isoformat())
        record_projection.replay([dict(retry)], app, org_id=org, graph_id=graph, position=False)
        proj.apply(retry)
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("SELECT id,title,kind_concept_id FROM public.source "
                        "WHERE org_id=%s AND graph_id=%s ORDER BY id", tenant)
            assert cur.fetchall() == [("A", "Edited", issue), ("B", "B", doc)]
        assert proj.g.ro_query(
            "MATCH (s:Source) OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
            "RETURN s.id,s.title,s.kindConceptId,k.id ORDER BY s.id"
        ).result_set == [["A", "Edited", issue, issue], ["B", "B", doc, doc]]


def test_undated_source_edit_keeps_its_owner_after_journal_readback(tenant, tmp_path):
    from tests.test_12894_record_cursor_live import _seed_and_arm
    from tortoise.cache_projection import read_record_view
    from tortoise.projection import FalkorProjection

    org, graph = tenant
    old = "https://example.test/undated"
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    with contextlib.closing(_record_replay_db()) as app, app:
        _seed_and_arm(app, org, graph, 0)
        move = json.dumps({
            "type": "EntityMutated", "label": "Source", "op": "revise", "event_id": "move",
            "id": old, "state": {"url": old + "/new", "title": "Moved"},
        })
        initial = [
            {"type": "SourceCreated", "id": "src_a", "url": old, "title": "First", "sourceKind": "document"},
            json.loads(move),
            {"type": "SourceCreated", "id": "src_b", "url": old, "title": "Second", "sourceKind": "document"},
        ]
        record_projection.replay(initial, app, org_id=org, graph_id=graph, allocate=True)
    with contextlib.closing(_record_replay_db()) as app, app:
        record_projection.replay([json.loads(move)], app, org_id=org, graph_id=graph, allocate=True)
    with contextlib.closing(_record_replay_db()) as app, app:
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("SELECT event_type, recorded_at, payload FROM public.journal_event "
                        "WHERE org_id=%s AND graph_id=%s AND event_type='EntityMutated' ORDER BY seq", tenant)
            edits = [dict(payload, type=kind, ts=ts.isoformat()) for kind, ts, payload in cur.fetchall()]
            assert len(edits) == 2 and edits[0]["ts"] != edits[1]["ts"]
        record_projection.replay(edits, app, org_id=org, graph_id=graph, position=False)
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("SELECT id,url,title FROM public.source WHERE org_id=%s AND graph_id=%s ORDER BY id", tenant)
            assert cur.fetchall() == [("src_a", old + "/new", "Moved"), ("src_b", old, "Second")]
        record_projection.replay([
            dict(type="EntityMutated", label="Source", op="revise", id="src_a", state={"title": "Latest"}),
        ], app, org_id=org, graph_id=graph, allocate=True)
        app.commit()
        original = json.loads(move)
        original.pop("event_id")
        with contextlib.closing(FalkorProjection(str(tmp_path / "undated.db"))) as proj:
            def titles():
                return proj.g.ro_query("MATCH (s:Source) RETURN s.id,s.url,s.title ORDER BY s.id").result_set

            # The journal supplies its own timestamp and drops the event ID.
            # Once the ordinal identifies a delivery, a subsequent bare retry
            # of that spelling must still update A, even if it recovers an ID.
            for ordinal, row in enumerate(initial):
                proj.apply(dict(row), journal_seq=ordinal)
            for retry in (edits[0], dict(json.loads(move), event_id="recovered")):
                proj.apply(dict(retry), journal_seq=1)
                proj.apply(dict(type="EntityMutated", label="Source", op="revise",
                                id="src_a", state={"title": "Latest"}))
                assert titles() == [["src_a", old + "/new", "Latest"], ["src_b", old, "Second"]]
                proj.apply(dict(retry))
                assert titles() == [["src_a", old + "/new", "Moved"], ["src_b", old, "Second"]]

            for known in (True, False):
                if not known:
                    with contextlib.closing(_record_db()) as admin, admin, admin.cursor() as cur:
                        cur.execute("DELETE FROM public.source_edit_binding WHERE org_id=%s AND graph_id=%s", tenant)
                        assert cur.rowcount > 0
                for event in (original, json.loads(move)):
                    # Replay each spelling independently from the same record.
                    view = read_record_view(app, org_id=org, graph_id=graph)
                    proj.rebuild_from_record(view, confirm_destructive=True)
                    assert titles() == [["src_a", old + "/new", "Latest"], ["src_b", old, "Second"]]
                    proj.apply(dict(event), journal_seq=1)
                    expected = "Moved" if known else "Latest"
                    assert titles() == [["src_a", old + "/new", expected], ["src_b", old, "Second"]]
                    if not known:
                        # Losing the ordinal must not turn a historical gap
                        # into permission to edit the replacement owner.
                        for positioned in (False, True):
                            proj.rebuild_from_record(view, confirm_destructive=True)
                            if positioned:
                                proj.apply(dict(event), journal_seq=1)
                            proj.apply(dict(event))
                            record_projection.replay([dict(event)], app, org_id=org, graph_id=graph, position=False)
                            with record_projection.scope_connection(app, org) as cur:
                                cur.execute("SELECT id,url,title FROM public.source "
                                            "WHERE org_id=%s AND graph_id=%s ORDER BY id", tenant)
                                assert [list(row) for row in cur.fetchall()] == titles() == [
                                    ["src_a", old + "/new", "Latest"], ["src_b", old, "Second"]]
                            app.rollback()


def test_source_assignments_and_references_select_one_owner(tenant, tmp_path):
    """A retained ID beats a URL shadow. A canonical reference links just one owner."""
    from tests.test_15783_skos_type_schemes import _evict_sources
    from tortoise.projection import FalkorProjection, _replay_write_scope
    from tortoise.skos_kind_resolver import resolve_kind_concept_id as resolve
    from tortoise.skos_type_seeder import seed_type_schemes_to_store

    org, graph = tenant
    issue = resolve("github_issue", table="source")
    document = resolve("document", table="source")
    brief = resolve("brief", table="document")
    plan = resolve("planDoc", table="document")
    spec = resolve("spec", table="document")
    assert issue and document and brief and plan and spec and len({brief, plan, spec}) == 3
    old = "https://example.test/legacy"
    a, b, shared = ("https://example.test/" + suffix for suffix in ("a", "b", "shared"))

    def assign(key, **props):
        return {"type": "EntityKindSet", "entityLabel": "Source", "entityId": key, **props}

    def revise(key, **state):
        return {"type": "EntityMutated", "label": "Source", "op": "revise", "id": key, "state": state}

    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    with (contextlib.closing(_record_replay_db()) as app, app,
          contextlib.closing(FalkorProjection(str(tmp_path / "assign.db"))) as proj):
        seed_type_schemes_to_store(record_conn=app, org_id=org, graph_id=graph)

        def apply(*events):
            record_projection.replay(list(events), app, org_id=org, graph_id=graph, position=False)
            for event in events:
                proj.apply(event)

        def check(first_url, second_url):
            with record_projection.scope_connection(app, org) as cur:
                cur.execute("SELECT s.id,s.url,s.canonical_url,s.kind_concept_id,k.tgt_key,s.genre_concept_id,g.tgt_key "
                            "FROM public.source s LEFT JOIN public.relation k ON k.org_id=s.org_id "
                            "AND k.graph_id=s.graph_id AND k.src_key=s.id AND k.src_label='Source' "
                            "AND k.rel_type='HAS_KIND' LEFT JOIN public.relation g ON g.org_id=s.org_id "
                            "AND g.graph_id=s.graph_id AND g.src_key=s.id AND g.src_label='Source' "
                            "AND g.rel_type='HAS_GENRE' WHERE s.org_id=%s AND s.graph_id=%s ORDER BY s.id", tenant)
                rows = [list(row) for row in cur.fetchall()]
            live = proj.g.ro_query(
                "MATCH (s:Source) OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
                "OPTIONAL MATCH (s)-[:HAS_GENRE]->(g:Concept) "
                "RETURN s.id,s.url,s.canonicalUrl,s.kindConceptId,k.id,s.genreConceptId,g.id ORDER BY s.id"
            ).result_set
            expected = [[old, first_url, a, issue, issue, brief, brief],
                        ["src_b", second_url, b if second_url == shared else old, document, document, plan, plan]]
            assert (rows, live) == (expected, expected)

        apply({"type": "SourceCreated", "id": old, "url": old, "sourceKind": "document", "documentKind": "brief"},
              revise(old, url=a),
              {"type": "SourceCreated", "id": "src_b", "url": b, "sourceKind": "document", "documentKind": "planDoc"},
              revise("src_b", url=old))
        _evict_sources(proj, [a])
        apply(assign(old, kindConceptId=issue))
        proj.apply({"type": "EventRecorded", "id": "recover", "eventKind": "decision", "sourceUrl": a})
        check(a, old)
        # A first assignment by a unique legacy URL pins the inferred genre,
        # so the following ordinary revision must leave both axes intact.
        apply(assign(a, genreConceptId=brief), revise(old, sourceKind="document", documentKind="planDoc"))
        check(a, old)
        apply(revise(old, url=shared, canonicalUrl=a), revise("src_b", url=shared, canonicalUrl=b))
        check(shared, shared)
        apply(assign(shared, genreConceptId=spec))
        check(shared, shared)
        # The rejected assignment cannot become valid retroactively.
        apply(revise(old, url=a))
        check(a, shared)
        apply(assign(shared, genreConceptId=spec))
        check(a, shared)
        apply(revise(old, url=shared, canonicalUrl=a))
        check(shared, shared)

        def evict_if_cold(mode, owner):
            if mode == "cold":
                with _replay_write_scope():
                    removed = proj.g.query(
                        "MATCH (s:Source {id:$id}) DETACH DELETE s RETURN count(s)", params={"id": owner}
                    )
                assert removed.result_set == [[1]]

        for mode, ref, owner in (("warm", a, old), ("cold", b, "src_b")):
            evict_if_cold(mode, owner)
            proj.apply({"type": "PointAdded", "point": {"id": mode, "content": "Excerpt",
                                                       "pointKind": "statement", "extractedFrom": ref}})
            assert proj.g.ro_query(
                "MATCH (:Point {id:$id})-[:extractedFrom]->(s:Source) RETURN s.id", params={"id": mode}
            ).result_set == [[owner]]
            evict_if_cold(mode, owner)
            proj.apply({"type": "DocumentCreated", "id": "doc_" + mode, "title": mode, "source_url": ref})
            assert proj.g.ro_query(
                "MATCH (s:Source)-[:references]->(:Source {id:$id}) RETURN s.id", params={"id": "doc_" + mode}
            ).result_set == [[owner]]


def test_source_rename_survives_record_and_native_restore(tenant, tmp_path):
    """A legacy key names one Source in this graph, even after its URL is reused."""
    from tests.test_15783_skos_type_schemes import _evict_sources
    from tortoise.cache_projection import read_record_view
    from tortoise.export import export_snapshot_from_record, serialize_export
    from tortoise.hosted_backup import restore_graph
    from tortoise.projection import FalkorProjection
    from tortoise.skos_kind_resolver import resolve_kind_concept_id as resolve
    from tortoise.skos_type_seeder import seed_type_schemes_to_store

    org, graph = tenant
    sibling = (org, graph + "-sibling")
    old = "https://example.test/old"
    moved = "https://example.test/current?utm_source=first"
    canonical = "https://example.test/canonical"
    issue = resolve("github_issue", table="source")
    brief = resolve("brief", table="document")
    document = resolve("document", table="source")
    plan = resolve("planDoc", table="document")
    pull_request = resolve("github_pr", table="source")
    spec = resolve("spec", table="document")
    assert issue and brief and document and plan and pull_request and spec
    original = {"type": "SourceCreated", "id": "src_original", "url": old,
                "sourceKind": "document", "title": "Initial"}

    def revise(key, **state):
        return {"type": "EntityMutated", "label": "Source", "op": "revise", "id": key, "state": state}

    events = [
        original,
        revise(old, title="By URL"),
        revise(old, url=moved, canonicalUrl=canonical, kindConceptId=issue),
        {**original, "id": "src_reused", "url": old + "-temporary",
         "sourceKind": "github_pr", "documentKind": "spec"},
        # An ambiguous address must not select either row. An exact ID
        # wins even while that same string is another Source's raw URL.
        revise("src_reused", url=moved),
        revise(moved, title="Ambiguous"),
        revise("src_reused", url="src_original"),
        revise("src_original", genreConceptId=brief),
        revise("src_reused", url=old + "?utm_source=second"),
        # A raw URL on another Source cannot displace a canonical match.
        {**original, "id": "src_shadow", "url": old + "-other"},
        revise("src_shadow", url=canonical, canonicalUrl=old + "-other"),
        # Canonical ties follow the live resolver's stored URL order even
        # when the first owner has been evicted and the second is still live.
        {**original, "id": "src_tie", "url": old + "-tie"},
        revise("src_tie", canonicalUrl=canonical),
    ]
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        for pair in (tenant, sibling):
            _seed_tenant(admin, pair)
    with contextlib.closing(_record_replay_db()) as app, app:
        seed_type_schemes_to_store(record_conn=app, org_id=org, graph_id=graph)
        record_projection.replay([original], app, org_id=org, graph_id=sibling[1], position=False)
        record_projection.replay(events, app, org_id=org, graph_id=graph, position=False)
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("SELECT graph_id,id,url,canonical_url,title FROM public.source "
                        "WHERE org_id=%s ORDER BY graph_id,id", (org,))
            assert cur.fetchall() == [
                (graph, "src_original", moved, canonical, "By URL"),
                (graph, "src_reused", old + "?utm_source=second", old, "Initial"),
                (graph, "src_shadow", canonical, old + "-other", "Initial"),
                (graph, "src_tie", old + "-tie", canonical, "Initial"),
                (sibling[1], "src_original", old, old, "Initial"),
            ]
        view = read_record_view(app, org_id=org, graph_id=graph)
        snapshot = export_snapshot_from_record(app, org, graph)
        dump, _ = serialize_export(snapshot, redact=False)
        for options in ({"live_only": True}, {"exclude_episodic": True}, {"fmt": "jsonld"}, {"fmt": "turtle"}):
            scoped, _ = serialize_export(snapshot, redact=False, **options)
            assert b"skos:Source:" not in scoped and b"skos:SourceEdit:" not in scoped

    for mode in ("native", "record"):
        with contextlib.closing(FalkorProjection(str(tmp_path / f"{mode}.db"))) as proj:
            if mode == "native":
                restore_graph(proj.g, json.loads(dump))
            else:
                proj.rebuild_from_record(view, confirm_destructive=True)
            # This raw address now names only the original. Dropping the
            # earlier rejected decision would make its retry succeed.
            proj.apply(revise(moved, title="Ambiguous"))
            assert proj.g.ro_query(
                "MATCH (s:Source {url:$url}) RETURN s.id,s.title", params={"url": moved}
            ).result_set == [["src_original", "By URL"]], mode
            evicted = [moved, old + "?utm_source=second", canonical]
            if mode == "native":
                evicted.append(old + "-tie")
            _evict_sources(proj, evicted)
            for ref in (canonical, old):
                proj.apply({"type": "EventRecorded", "eventKind": "decision", "id": ref, "sourceUrl": ref})
            assert proj.g.ro_query(
                "MATCH (s:Source)-[:references]->(e:Event) "
                "OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) OPTIONAL MATCH (s)-[:HAS_GENRE]->(g:Concept) "
                "RETURN e.eventId,s.id,s.url,s.canonicalUrl,s.kindConceptId,k.id,s.genreConceptId,g.id "
                "ORDER BY e.eventId"
            ).result_set == [
                [canonical, "src_original", moved, canonical, issue, issue, brief, brief],
                [old, "src_reused", old + "?utm_source=second", old, pull_request, pull_request, spec, spec],
            ], mode
            proj.apply(revise("src_reused", sourceKind="document", documentKind="planDoc"))
            assert proj.g.ro_query(
                "MATCH (s:Source) WHERE s.id IN ['src_original','src_reused'] "
                "OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) OPTIONAL MATCH (s)-[:HAS_GENRE]->(g:Concept) "
                "RETURN s.id,s.kindConceptId,k.id,s.genreConceptId,g.id ORDER BY s.id"
            ).result_set == [
                ["src_original", issue, issue, brief, brief],
                ["src_reused", document, document, plan, plan],
            ], mode


def test_session_retries_never_revive_or_mutate_replacement(tenant, tmp_path):
    """A retried Session delivery cannot revive a delete or mutate its replacement.

    Covers numbered, unpositioned, upgrade (binding rows absent), cache
    eviction + record-sourced rebuild, and native export restore.
    """
    from tortoise.cache_projection import read_record_view
    from tortoise.export import export_snapshot_from_record, serialize_export
    from tortoise.hosted_backup import restore_graph
    from tortoise.projection import FalkorProjection
    org, graph = tenant
    sid = "sess-16378-retry"
    rec1 = {"type": "SessionRecorded", "id": sid, "turn_count": 1,
            "created_at": "2026-12-14T00:00:00Z", "ts": "2026-12-14T00:00:00Z"}
    rec2 = {"type": "SessionRecorded", "id": sid, "turn_count": 2,
            "capture_ok": True, "ts": "2026-12-14T00:00:01Z"}
    delete = {"type": "SessionDeleted", "id": sid, "ts": "2026-12-14T00:00:02Z"}
    recapture = {"type": "SessionRecorded", "id": sid, "turn_count": 5,
                 "created_at": "2026-12-14T00:00:03Z", "ts": "2026-12-14T00:00:03Z"}
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    with contextlib.closing(_record_replay_db()) as app, app, \
            contextlib.closing(FalkorProjection(str(tmp_path / "session-retry.db"))) as proj:
        def apply(events, *, start=1, position=True, allocate=False):
            receipt = record_projection.replay(
                [dict(e) for e in events], app, org_id=org, graph_id=graph,
                position=position, start_seq=start if position and not allocate else 1,
                allocate=allocate)
            app.commit()
            first = receipt.first_seq if allocate else (start if position else None)
            for i, event in enumerate(events):
                proj.apply(dict(event),
                           journal_seq=(first - 1 + i) if first is not None else None)
            return receipt

        def record_sessions():
            with record_projection.scope_connection(app, org) as cur:
                cur.execute(
                    "SELECT id, turn_count FROM public.session "
                    "WHERE org_id=%s AND graph_id=%s ORDER BY id", tenant)
                return [list(r) for r in cur.fetchall()]

        def graph_sessions(projection=proj):
            return projection.g.ro_query(
                "MATCH (s:Session) RETURN s.id, s.turn_count ORDER BY s.id"
            ).result_set

        apply([rec1, rec2, delete], start=1)
        assert record_sessions() == graph_sessions() == []
        # Old pre-delete records cannot revive a deleted session.
        apply([rec1], start=1)
        apply([rec1], position=False)
        assert record_sessions() == graph_sessions() == []
        # An unpositioned write that the record refuses must not be reported
        # as applied to the warm graph through its delivery receipt.
        from tortoise.source_identity import (
            _session_delivery,
            _SessionDelivery,
            session_edit_identity,
        )
        unpositioned = _SessionDelivery(
            tenant, session_edit_identity(rec1).digest,
            session_id=sid, kind="recorded")
        token = _session_delivery.set(unpositioned)
        try:
            record_projection.replay([dict(rec1)], app, org_id=org, graph_id=graph,
                                     position=False)
            app.commit()
            assert unpositioned.applied is False
            unpositioned.projection = proj
            proj.apply(dict(rec1))
        finally:
            _session_delivery.reset(token)
        assert record_sessions() == graph_sessions() == []
        # A fresh re-capture is a new incarnation and survives old retries.
        apply([recapture], start=4)
        assert record_sessions() == graph_sessions() == [[sid, 5]]
        apply([delete], start=3)
        apply([delete], position=False)
        apply([rec1], start=1)
        apply([rec1], position=False)
        assert record_sessions() == graph_sessions() == [[sid, 5]]
        # A retry appended at a NEW numbered position is the same anonymous
        # delivery: it cannot revive the delete or remove/mutate the replacement.
        apply([rec1], start=5)
        apply([delete], start=6)
        assert record_sessions() == graph_sessions() == [[sid, 5]]

        # Eviction + record-sourced rebuild restores the retry evidence too.
        proj._delete_typed_entity("Session", "id", sid, delete_missing=True)
        assert graph_sessions() == []
        view = read_record_view(app, org_id=org, graph_id=graph)
        # The refused retries at seq 5/6 must not advance the restored state
        # watermark past the applied recapture at seq 4 (0-based 3).
        assert next(pin["seq"] for pin in view.session_state_pins
                    if pin["key"] == "skos:SessionState:" + sid) == 3
        proj.rebuild_from_record(view, confirm_destructive=True)
        assert graph_sessions() == [[sid, 5]]
        # Replaying the applied recapture at its OWN position is idempotent,
        # not skipped as an older delivery.
        proj.apply(dict(recapture), journal_seq=3)
        assert graph_sessions() == [[sid, 5]]
        for event, seq in ((rec1, 0), (delete, 2)):
            proj.apply(dict(event), journal_seq=seq)
        proj.apply(dict(rec1))
        proj.apply(dict(delete))
        assert record_sessions() == graph_sessions() == [[sid, 5]]

        # Native export/restore keeps the same disconnected retry evidence.
        snapshot = export_snapshot_from_record(app, org, graph)
        dump, _ = serialize_export(snapshot, redact=False)
        with contextlib.closing(FalkorProjection(str(tmp_path / "session-native.db"))) as native:
            restore_graph(native.g, json.loads(dump))
            assert graph_sessions(native) == [[sid, 5]]
            for event, seq in ((rec1, 0), (delete, 2)):
                native.apply(dict(event), journal_seq=seq)
            native.apply(dict(rec1))
            native.apply(dict(delete))
            assert graph_sessions(native) == [[sid, 5]]

        # Upgrade: binding rows absent, only journal_event + record state remain.
        with contextlib.closing(_record_db()) as admin, admin, admin.cursor() as cur:
            cur.execute(
                "DELETE FROM public.session_delivery_binding "
                "WHERE org_id=%s AND graph_id=%s", tenant)
            assert cur.rowcount > 0
        record_projection.replay([dict(rec1)], app, org_id=org, graph_id=graph,
                                 position=False)
        app.commit()
        assert record_sessions() == [[sid, 5]]
        # Upgrade numbered replay of an old record must see the later
        # SessionRecorded incarnation, not only a later delete.
        record_projection.replay([dict(rec1)], app, org_id=org, graph_id=graph,
                                 position=True, start_seq=1)
        app.commit()
        assert record_sessions() == [[sid, 5]]
        # Upgrade retry at a NEW numbered position (no binding row exists) is
        # still the same journal delivery and stays refused.
        record_projection.replay([dict(rec1)], app, org_id=org, graph_id=graph,
                                 position=True, start_seq=7)
        app.commit()
        assert record_sessions() == [[sid, 5]]
        proj.rebuild_from_record(read_record_view(app, org_id=org, graph_id=graph),
                                 confirm_destructive=True)
        proj.apply(dict(rec1))
        proj.apply(dict(delete))
        assert record_sessions() == graph_sessions() == [[sid, 5]]


def test_session_refusal_markers_preserve_prior_state_and_clear_upgrade_binding(
        tenant, tmp_path):
    """Refusal markers must not corrupt an applied delivery or stale upgrade evidence.

    - A refused numbered retry of an older payload must not stamp its seq onto
      an already-applied unpositioned marker; the own-position replay of that
      refused delivery must stay refused in both record and warm graph.
    - After an upgrade restore (bindings absent), replaying a now-bound journal
      row at its own position clears its journal_only marker so a later fresh
      delivery is not refused by stale unbound-upgrade evidence.
    """
    from tortoise.cache_projection import read_record_view
    from tortoise.projection import FalkorProjection

    org, graph = tenant
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    with contextlib.closing(_record_replay_db()) as app, app, \
            contextlib.closing(FalkorProjection(str(tmp_path / "refuse.db"))) as proj:
        def apply(events, *, start=None, position=True):
            record_projection.replay(
                [dict(e) for e in events], app, org_id=org, graph_id=graph,
                position=position, start_seq=start if start is not None else 1)
            app.commit()
            first = start if position and start is not None else None
            for i, event in enumerate(events):
                proj.apply(dict(event),
                           journal_seq=(first - 1 + i) if first is not None else None)

        def state(sid):
            with record_projection.scope_connection(app, org) as cur:
                cur.execute(
                    "SELECT id, turn_count FROM public.session "
                    "WHERE org_id=%s AND graph_id=%s AND id=%s",
                    (*tenant, sid))
                record = [list(r) for r in cur.fetchall()]
            graph_rows = proj.g.ro_query(
                "MATCH (s:Session {id:$id}) RETURN s.id, s.turn_count",
                params={"id": sid}).result_set
            return record, [list(r) for r in graph_rows]

        sid_a = "sess-refuse-seq"
        a1 = {"type": "SessionRecorded", "id": sid_a, "turn_count": 1}
        a2 = {"type": "SessionRecorded", "id": sid_a, "turn_count": 2,
              "ts": "2026-12-14T14:00:01Z"}
        apply([a1], position=False)
        apply([a2], start=2)
        assert state(sid_a) == ([[sid_a, 2]], [[sid_a, 2]])
        apply([a1], start=3)
        apply([a1], start=3)
        assert state(sid_a) == ([[sid_a, 2]], [[sid_a, 2]])

        sid_b = "sess-refuse-upgrade"
        b1 = {"type": "SessionRecorded", "id": sid_b, "turn_count": 1}
        bd_old = {"type": "SessionDeleted", "id": sid_b}
        b2 = {"type": "SessionRecorded", "id": sid_b, "turn_count": 5,
              "ts": "2026-12-14T14:00:05Z"}
        apply([b1, bd_old, b2], start=10)
        assert state(sid_b) == ([[sid_b, 5]], [[sid_b, 5]])
        with contextlib.closing(_record_db()) as admin, admin, admin.cursor() as cur:
            cur.execute(
                "DELETE FROM public.session_delivery_binding "
                "WHERE org_id=%s AND graph_id=%s", tenant)
        proj.rebuild_from_record(
            read_record_view(app, org_id=org, graph_id=graph),
            confirm_destructive=True)
        assert state(sid_b) == ([[sid_b, 5]], [[sid_b, 5]])
        apply([bd_old], start=11)
        # The old row is now bound in the record, so a fresh identified delete
        # is accepted by both stores; a stale journal_only graph marker must
        # not refuse it.
        bd_new = {"type": "SessionDeleted", "id": sid_b, "event_id": "evt-new"}
        apply([bd_new], start=13)
        assert state(sid_b) == ([], [])

        # The sibling (dated) journal spelling captured at restore must also
        # stop being unbound upgrade evidence after the refusal binds its seq.
        sid_c = "sess-refuse-upgrade-dated"
        c1 = {"type": "SessionRecorded", "id": sid_c, "turn_count": 1}
        cd_old = {"type": "SessionDeleted", "id": sid_c}
        c2 = {"type": "SessionRecorded", "id": sid_c, "turn_count": 5,
              "ts": "2026-12-14T14:00:09Z"}
        apply([c1, cd_old, c2], start=20)
        assert state(sid_c) == ([[sid_c, 5]], [[sid_c, 5]])
        with contextlib.closing(_record_db()) as admin, admin, admin.cursor() as cur:
            cur.execute(
                "DELETE FROM public.session_delivery_binding "
                "WHERE org_id=%s AND graph_id=%s", tenant)
            cur.execute(
                "SELECT recorded_at FROM public.journal_event "
                "WHERE org_id=%s AND graph_id=%s AND seq=%s",
                (*tenant, 21))
            cd_recorded_at = cur.fetchone()[0]
        proj.rebuild_from_record(
            read_record_view(app, org_id=org, graph_id=graph),
            confirm_destructive=True)
        apply([cd_old], start=21)
        cd_new = {"type": "SessionDeleted", "id": sid_c,
                  "ts": cd_recorded_at.isoformat(), "event_id": "evt-new-c"}
        apply([cd_new], start=23)
        assert state(sid_c) == ([], [])


def test_session_unpositioned_and_identified_edge_cases(tenant, tmp_path):
    """Unpositioned deliveries order after numbered; fresh identified
    incarnations apply; restored pins keep the anonymous undated alias."""
    from tortoise.cache_projection import read_record_view
    from tortoise.projection import FalkorProjection
    from tortoise.source_identity import session_edit_identity

    org, graph = tenant
    sid_a, sid_b, sid_c, sid_d = "sess-u-a", "sess-u-b", "sess-id-c", "sess-und-d"
    x1 = {"type": "SessionRecorded", "id": sid_a, "turn_count": 1,
          "ts": "2026-12-14T08:00:00Z"}
    xd = {"type": "SessionDeleted", "id": sid_a, "ts": "2026-12-14T08:00:01Z"}
    y1 = {"type": "SessionRecorded", "id": sid_b, "turn_count": 2,
          "ts": "2026-12-14T09:00:00Z"}
    yd = {"type": "SessionDeleted", "id": sid_b, "ts": "2026-12-14T09:00:01Z"}
    y2 = {"type": "SessionRecorded", "id": sid_b, "turn_count": 5,
          "ts": "2026-12-14T09:00:02Z"}
    same_ts = "2026-12-14T10:00:00Z"
    i1 = {"type": "SessionRecorded", "id": sid_c, "turn_count": 1,
          "ts": same_ts, "event_id": "evt-1"}
    idel = {"type": "SessionDeleted", "id": sid_c, "ts": same_ts,
            "event_id": "evt-del"}
    i2 = {"type": "SessionRecorded", "id": sid_c, "turn_count": 1,
          "ts": same_ts, "event_id": "evt-2"}
    u1 = {"type": "SessionRecorded", "id": sid_d, "turn_count": 3,
          "event_id": "evt-u1"}
    ud = {"type": "SessionDeleted", "id": sid_d, "event_id": "evt-ud"}

    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    with contextlib.closing(_record_replay_db()) as app, app, \
            contextlib.closing(FalkorProjection(str(tmp_path / "edge.db"))) as proj:
        def apply(events, *, start=None, position=True):
            record_projection.replay(
                [dict(e) for e in events], app, org_id=org, graph_id=graph,
                position=position, start_seq=start if start is not None else 1)
            app.commit()
            first = start if position and start is not None else None
            for i, event in enumerate(events):
                proj.apply(dict(event),
                           journal_seq=(first - 1 + i) if first is not None else None)

        def rows(sid):
            with record_projection.scope_connection(app, org) as cur:
                cur.execute("SELECT id, turn_count FROM public.session "
                            "WHERE org_id=%s AND graph_id=%s AND id=%s",
                            (*tenant, sid))
                record = [list(r) for r in cur.fetchall()]
            graph_rows = proj.g.ro_query(
                "MATCH (s:Session {id:$id}) RETURN s.id, s.turn_count",
                params={"id": sid}).result_set
            return record, graph_rows

        # An unpositioned delete is newer than every numbered position.
        apply([x1], start=1)
        apply([xd], position=False)
        assert rows(sid_a) == ([], [])
        apply([x1], start=1)
        assert rows(sid_a) == ([], [])
        # The record-sourced restore carries positioned=false too.
        proj.rebuild_from_record(read_record_view(app, org_id=org, graph_id=graph),
                                 confirm_destructive=True)
        apply([x1], start=1)
        assert rows(sid_a) == ([], [])

        # An unpositioned replacement survives an old numbered delete replay.
        apply([y1, yd], start=2)
        apply([y2], position=False)
        assert rows(sid_b) == ([[sid_b, 5]], [[sid_b, 5]])
        apply([yd], start=3)
        assert rows(sid_b) == ([[sid_b, 5]], [[sid_b, 5]])

        # A fresh event_id is a new incarnation even with identical payload+ts.
        apply([i1, idel, i2], start=4)
        assert rows(sid_c) == ([[sid_c, 1]], [[sid_c, 1]])

        # Restored pins still refuse an anonymous undated retry.
        apply([u1, ud], start=7)
        assert rows(sid_d) == ([], [])
        proj._delete_typed_entity("Session", "id", sid_d, delete_missing=True)
        view = read_record_view(app, org_id=org, graph_id=graph)
        proj.rebuild_from_record(view, confirm_destructive=True)
        apply([{"type": "SessionRecorded", "id": sid_d, "turn_count": 3}],
              position=False)
        assert rows(sid_d) == ([], [])

        # Upgrade (binding rows absent): an identified retry is still refused.
        sid_e = "sess-idup"
        e1 = {"type": "SessionRecorded", "id": sid_e, "turn_count": 1,
              "ts": "2026-12-14T11:00:00Z", "event_id": "evt-e1"}
        ed = {"type": "SessionDeleted", "id": sid_e,
              "ts": "2026-12-14T11:00:01Z", "event_id": "evt-ed"}
        apply([e1, ed], start=9)
        assert rows(sid_e) == ([], [])
        with contextlib.closing(_record_db()) as admin, admin, admin.cursor() as cur:
            cur.execute("DELETE FROM public.session_delivery_binding "
                        "WHERE org_id=%s AND graph_id=%s", tenant)
        apply([e1], position=False)
        assert rows(sid_e) == ([], [])

        # Upgrade + restore: identified retries must not delete/mutate the
        # replacement in the record OR the rebuilt warm graph.
        sid_f = "sess-idrestore"
        f1 = {"type": "SessionRecorded", "id": sid_f, "turn_count": 1,
              "ts": "2026-12-14T12:00:00Z", "event_id": "evt-f1"}
        fd = {"type": "SessionDeleted", "id": sid_f,
              "ts": "2026-12-14T12:00:01Z", "event_id": "evt-fd"}
        f2 = {"type": "SessionRecorded", "id": sid_f, "turn_count": 5,
              "ts": "2026-12-14T12:00:02Z", "event_id": "evt-f2"}
        apply([f1, fd, f2], start=11)
        assert rows(sid_f) == ([[sid_f, 5]], [[sid_f, 5]])
        with contextlib.closing(_record_db()) as admin, admin, admin.cursor() as cur:
            cur.execute("DELETE FROM public.session_delivery_binding "
                        "WHERE org_id=%s AND graph_id=%s", tenant)
        proj._delete_typed_entity("Session", "id", sid_f, delete_missing=True)
        proj.rebuild_from_record(read_record_view(app, org_id=org, graph_id=graph),
                                 confirm_destructive=True)
        assert rows(sid_f) == ([[sid_f, 5]], [[sid_f, 5]])
        apply([fd], start=14)
        assert rows(sid_f) == ([[sid_f, 5]], [[sid_f, 5]])
        apply([f1], start=15)
        assert rows(sid_f) == ([[sid_f, 5]], [[sid_f, 5]])
        apply([fd], position=False)
        assert rows(sid_f) == ([[sid_f, 5]], [[sid_f, 5]])

        # Undated deliveries: restored state pin digest must be the original
        # delivery digest, so an idempotent repeat still runs its cleanup.
        sid_g = "sess-und-pin"
        g1 = {"type": "SessionRecorded", "id": sid_g, "turn_count": 1}
        gd = {"type": "SessionDeleted", "id": sid_g}
        apply([g1, gd], start=16)
        assert rows(sid_g) == ([], [])
        view = read_record_view(app, org_id=org, graph_id=graph)
        pin = next(p for p in view.session_state_pins
                   if p["key"] == "skos:SessionState:" + sid_g)
        assert pin["digest"] == session_edit_identity(gd).digest, pin
        proj.rebuild_from_record(view, confirm_destructive=True)
        proj.apply({"type": "SourceCreated", "url": "session:" + sid_g})
        proj.apply(dict(gd))
        assert proj.g.ro_query(
            "MATCH (s:Source {url:$u}) RETURN count(s)",
            params={"u": "session:" + sid_g}).result_set == [[0]]

        # Unpositioned-only lifecycle still produces a state tombstone pin, so
        # a numbered retry of the old record cannot revive it after restore.
        sid_h = "sess-unpos-only"
        h1 = {"type": "SessionRecorded", "id": sid_h, "turn_count": 2}
        hd = {"type": "SessionDeleted", "id": sid_h}
        apply([h1], position=False)
        apply([hd], position=False)
        assert rows(sid_h) == ([], [])
        view = read_record_view(app, org_id=org, graph_id=graph)
        pin = next(p for p in view.session_state_pins
                   if p["key"] == "skos:SessionState:" + sid_h)
        assert pin["state"] == "deleted" and pin["positioned"] is False, pin
        proj.rebuild_from_record(view, confirm_destructive=True)
        apply([h1], start=18)
        assert rows(sid_h) == ([], [])

        # Upgrade (bindings absent) with an undated bare re-capture: replaying
        # the old delete at its own position must not remove the later one.
        sid_i = "sess-bare-upgrade"
        ri = {"type": "SessionRecorded", "id": sid_i, "turn_count": 4}
        di = {"type": "SessionDeleted", "id": sid_i}
        apply([ri, di], start=19)
        apply([dict(ri)], start=21)
        assert rows(sid_i) == ([[sid_i, 4]], [[sid_i, 4]])
        with contextlib.closing(_record_db()) as admin, admin, admin.cursor() as cur:
            cur.execute("DELETE FROM public.session_delivery_binding "
                        "WHERE org_id=%s AND graph_id=%s", tenant)
        record_projection.replay([dict(di)], app, org_id=org, graph_id=graph,
                                 position=True, start_seq=20)
        app.commit()
        proj.apply(dict(di), journal_seq=19)
        assert rows(sid_i) == ([[sid_i, 4]], [[sid_i, 4]])

        # Pre-binding upgrade: an old numbered record replayed at its own
        # journal position must not override a newer unpositioned delete.
        sid_j = "sess-upgrade-unpos"
        x1 = {"type": "SessionRecorded", "id": sid_j, "turn_count": 1,
              "ts": "2026-12-14T13:00:00Z"}
        xd = {"type": "SessionDeleted", "id": sid_j,
              "ts": "2026-12-14T13:00:01Z"}
        apply([x1], start=22)
        assert rows(sid_j) == ([[sid_j, 1]], [[sid_j, 1]])
        with contextlib.closing(_record_db()) as admin, admin, admin.cursor() as cur:
            cur.execute("DELETE FROM public.session_delivery_binding "
                        "WHERE org_id=%s AND graph_id=%s AND session_id=%s",
                        (*tenant, sid_j))
        apply([xd], position=False)
        assert rows(sid_j) == ([], [])
        view = read_record_view(app, org_id=org, graph_id=graph)
        pin = next(p for p in view.session_state_pins
                   if p["key"] == "skos:SessionState:" + sid_j)
        assert pin["seq"] == 21 and pin["positioned"] is False, pin
        proj.rebuild_from_record(view, confirm_destructive=True)
        apply([x1], start=22)
        assert rows(sid_j) == ([], [])

        # Renumbered anonymous-undated retry after an unpositioned delete.
        sid_k = "sess-und-renumber"
        k1 = {"type": "SessionRecorded", "id": sid_k, "turn_count": 4}
        kd = {"type": "SessionDeleted", "id": sid_k}
        apply([k1], start=23)
        assert rows(sid_k) == ([[sid_k, 4]], [[sid_k, 4]])
        apply([kd], position=False)
        assert rows(sid_k) == ([], [])
        proj.rebuild_from_record(
            read_record_view(app, org_id=org, graph_id=graph),
            confirm_destructive=True)
        apply([dict(k1)], start=24)
        assert rows(sid_k) == ([], [])

        # Same in the pre-binding upgrade window (binding rows absent).
        sid_l = "sess-und-upgrade"
        l1 = {"type": "SessionRecorded", "id": sid_l, "turn_count": 6}
        ld = {"type": "SessionDeleted", "id": sid_l}
        apply([l1], start=25)
        assert rows(sid_l) == ([[sid_l, 6]], [[sid_l, 6]])
        with contextlib.closing(_record_db()) as admin, admin, admin.cursor() as cur:
            cur.execute("DELETE FROM public.session_delivery_binding "
                        "WHERE org_id=%s AND graph_id=%s AND session_id=%s",
                        (*tenant, sid_l))
        apply([ld], position=False)
        assert rows(sid_l) == ([], [])
        apply([dict(l1)], start=26)
        assert rows(sid_l) == ([], [])

        # Unpositioned-applied evidence persists across later numbered folds.
        sid_m = "sess-unpos-persist"
        um = {"type": "SessionRecorded", "id": sid_m, "turn_count": 1}
        dm = {"type": "SessionDeleted", "id": sid_m}
        rm = {"type": "SessionRecorded", "id": sid_m, "turn_count": 5}
        mm = {"type": "SessionRecorded", "id": sid_m, "turn_count": 9}
        apply([um], position=False)
        apply([dm], start=27)
        apply([rm], start=28)
        apply([mm], start=29)
        assert rows(sid_m) == ([[sid_m, 9]], [[sid_m, 9]])
        apply([dict(dm)], start=30)
        assert rows(sid_m) == ([[sid_m, 9]], [[sid_m, 9]])
        apply([dict(rm)], start=31)
        assert rows(sid_m) == ([[sid_m, 9]], [[sid_m, 9]])

        # An anonymous undated retry of an unpositioned identified delivery is
        # refused in both stores (its undated alias binding/marker is seen).
        sid_q = "sess-und-alias"
        q1 = {"type": "SessionRecorded", "id": sid_q, "turn_count": 1,
              "event_id": "evt-q1"}
        qd = {"type": "SessionDeleted", "id": sid_q, "event_id": "evt-qd"}
        q2 = {"type": "SessionRecorded", "id": sid_q, "turn_count": 1}
        apply([q1], position=False)
        apply([qd], start=32)
        apply([q2], start=33)
        assert rows(sid_q) == ([], [])

        # A dated identified record + unpositioned delete, then an anonymous
        # undated record of the same payload: the earlier journal row is bound
        # to its own delivery, so neither store refuses the new record.
        sid_r = "sess-dated-unpos-und"
        r1 = {"type": "SessionRecorded", "id": sid_r, "turn_count": 1,
              "ts": "2026-12-15T11:00:00Z", "event_id": "evt-r1"}
        rd = {"type": "SessionDeleted", "id": sid_r,
              "ts": "2026-12-15T11:00:02Z"}
        r2 = {"type": "SessionRecorded", "id": sid_r, "turn_count": 1}
        apply([r1], start=34)
        apply([rd], position=False)
        apply([r2], start=35)
        # r1's journal row is BOUND to its own delivery, so it does not refuse
        # the new anonymous undated record; both stores recreate the session.
        assert rows(sid_r) == ([[sid_r, 1]], [[sid_r, 1]])

        from tortoise.source_identity import _session_delivery, _SessionDelivery

        # Upgrade with live markers (bindings deleted, warm graph not rebuilt):
        # an undated identified retry of an old anonymous delivery is refused
        # via the record's real receipt decision in both stores.
        sid_y = "sess-upgrade-live-markers"
        y1 = {"type": "SessionRecorded", "id": sid_y, "turn_count": 2}
        ydel = {"type": "SessionDeleted", "id": sid_y}
        y2 = {"type": "SessionRecorded", "id": sid_y, "turn_count": 2,
              "event_id": "evt-y2"}
        apply([y1, ydel], start=36)
        assert rows(sid_y) == ([], [])
        with contextlib.closing(_record_db()) as admin, admin, admin.cursor() as cur:
            cur.execute("DELETE FROM public.session_delivery_binding "
                        "WHERE org_id=%s AND graph_id=%s AND session_id=%s",
                        (*tenant, sid_y))
        receipt_y = _SessionDelivery(
            tenant, session_edit_identity(y2).digest, session_id=sid_y,
            kind="recorded")
        token_y = _session_delivery.set(receipt_y)
        try:
            record_projection.replay([dict(y2)], app, org_id=org,
                                     graph_id=graph, position=False)
            app.commit()
            assert receipt_y.persisted is True and receipt_y.applied is False
            receipt_y.projection = proj
            proj.apply(dict(y2))
        finally:
            _session_delivery.reset(token_y)
        assert rows(sid_y) == ([], [])

        # Dated identified retry in the same binding-loss window: the bound
        # journal row is the record's refusal evidence, and its receipt carries
        # that refusal to the graph instead of a bound alias marker.
        sid_y_dated = "sess-upgrade-live-dated"
        d1 = {"type": "SessionRecorded", "id": sid_y_dated, "turn_count": 2,
              "ts": "2026-12-15T12:00:00Z"}
        dd = {"type": "SessionDeleted", "id": sid_y_dated,
              "ts": "2026-12-15T12:00:01Z"}
        d2 = {"type": "SessionRecorded", "id": sid_y_dated,
              "turn_count": 2, "ts": "2026-12-15T12:00:00Z",
              "event_id": "evt-yd2"}
        apply([d1, dd], start=38)
        assert rows(sid_y_dated) == ([], [])
        with contextlib.closing(_record_db()) as admin, admin, admin.cursor() as cur:
            cur.execute("DELETE FROM public.session_delivery_binding "
                        "WHERE org_id=%s AND graph_id=%s AND session_id=%s",
                        (*tenant, sid_y_dated))
        receipt_d = _SessionDelivery(
            tenant, session_edit_identity(d2).digest, session_id=sid_y_dated,
            kind="recorded")
        token_d = _session_delivery.set(receipt_d)
        try:
            record_projection.replay([dict(d2)], app, org_id=org,
                                     graph_id=graph, position=False)
            app.commit()
            assert receipt_d.persisted is True and receipt_d.applied is False
            receipt_d.projection = proj
            proj.apply(dict(d2))
        finally:
            _session_delivery.reset(token_d)
        assert rows(sid_y_dated) == ([], [])

        # Restored from the record with bindings absent, the graph markers are
        # unbound (journal_only=true) upgrade evidence: standalone unpositioned
        # retries of both the dated and undated deliveries are refused in both
        # stores.
        proj._delete_typed_entity("Session", "id", sid_y_dated,
                                  delete_missing=True)
        proj.rebuild_from_record(
            read_record_view(app, org_id=org, graph_id=graph),
            confirm_destructive=True)
        d_retry = {"type": "SessionRecorded", "id": sid_y_dated,
                   "turn_count": 2, "ts": "2026-12-15T12:00:00Z",
                   "event_id": "evt-yd-retry"}
        apply([d_retry], position=False)
        assert rows(sid_y_dated) == ([], [])
        d_und = {"type": "SessionRecorded", "id": sid_y_dated,
                 "turn_count": 2, "event_id": "evt-yd-und"}
        apply([d_und], position=False)
        assert rows(sid_y_dated) == ([], [])

        # Fresh identified incarnation of an undated session: a bound undated
        # delete followed by a record must not refuse a new identified delete
        # via the bound alias marker. Both stores delete the session.
        sid_und_fresh = "sess-und-fresh"
        fdel1 = {"type": "SessionDeleted", "id": sid_und_fresh}
        frec = {"type": "SessionRecorded", "id": sid_und_fresh,
                "turn_count": 3}
        fdel2 = {"type": "SessionDeleted", "id": sid_und_fresh,
                 "event_id": "evt-und-fresh-del"}
        apply([fdel1, frec], start=40)
        assert rows(sid_und_fresh) == (
            [[sid_und_fresh, 3]], [[sid_und_fresh, 3]])
        apply([fdel2], position=False)
        assert rows(sid_und_fresh) == ([], [])

        # Fresh identified incarnation of a dated session with the same
        # payload+ts as the deleted bound one: the record's bound journal row
        # does not refuse it and the bound dated alias marker does not refuse
        # it either. Both stores recreate the session.
        sid_dated_fresh = "sess-dated-fresh"
        grec = {"type": "SessionRecorded", "id": sid_dated_fresh,
                "turn_count": 2, "ts": "2026-12-15T13:00:00Z"}
        gdel = {"type": "SessionDeleted", "id": sid_dated_fresh,
                "ts": "2026-12-15T13:00:01Z"}
        grec2 = {"type": "SessionRecorded", "id": sid_dated_fresh,
                 "turn_count": 2, "ts": "2026-12-15T13:00:00Z",
                 "event_id": "evt-dated-fresh"}
        apply([grec, gdel], start=42)
        assert rows(sid_dated_fresh) == ([], [])
        apply([grec2], position=False)
        assert rows(sid_dated_fresh) == (
            [[sid_dated_fresh, 2]], [[sid_dated_fresh, 2]])

        # An applied receipt is authoritative over stale unpositioned markers.
        sid_z = "sess-receipt-authority"
        zu2 = {"type": "SessionDeleted", "id": sid_z}
        zu3 = {"type": "SessionRecorded", "id": sid_z, "turn_count": 1}
        apply([zu2], position=False)
        apply([zu3], position=False)
        assert rows(sid_z) == ([[sid_z, 1]], [[sid_z, 1]])
        with contextlib.closing(_record_db()) as admin, admin, admin.cursor() as cur:
            cur.execute("DELETE FROM public.session_delivery_binding "
                        "WHERE org_id=%s AND graph_id=%s AND session_id=%s",
                        (*tenant, sid_z))
        zdel = {"type": "SessionDeleted", "id": sid_z}
        record_projection.replay([dict(zdel)], app, org_id=org, graph_id=graph,
                                 position=True, start_seq=44)
        app.commit()
        receipt = _SessionDelivery(
            tenant, session_edit_identity(zdel).digest, session_id=sid_z,
            kind="deleted", position=43, applied=True, persisted=True,
            projection=proj)
        token = _session_delivery.set(receipt)
        try:
            proj.apply(dict(zdel), journal_seq=43)
        finally:
            _session_delivery.reset(token)
        assert rows(sid_z) == ([], [])
        # Restore keeps the latest numbered delivery's digest, so an old
        # unpositioned retry still cannot mutate the newer incarnation.
        view = read_record_view(app, org_id=org, graph_id=graph)
        pin = next(p for p in view.session_state_pins
                   if p["key"] == "skos:SessionState:" + sid_m)
        assert pin["digest"] == session_edit_identity(mm).digest, pin
        proj.rebuild_from_record(view, confirm_destructive=True)
        apply([um], position=False)
        assert rows(sid_m) == ([[sid_m, 9]], [[sid_m, 9]])


def test_session_restore_pin_orders_mixed_and_unpositioned_deliveries(tenant, tmp_path):
    """Restored Session state pins follow application order, not edit_key."""
    from tortoise.cache_projection import read_record_view
    from tortoise.projection import FalkorProjection
    from tortoise.source_identity import session_edit_identity

    org, graph = tenant
    sid = "sess-ord-mix"
    u1 = {"type": "SessionRecorded", "id": sid, "turn_count": 1,
          "ts": "2026-12-15T08:00:00Z"}
    u2 = {"type": "SessionRecorded", "id": sid, "turn_count": 9,
          "ts": "2026-12-15T08:00:01Z"}
    n3 = {"type": "SessionRecorded", "id": sid, "turn_count": 7,
          "ts": "2026-12-15T08:00:02Z"}
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    with contextlib.closing(_record_replay_db()) as app, app, \
            contextlib.closing(FalkorProjection(str(tmp_path / "order.db"))) as proj:
        def apply_events(events, *, start=None, position=True):
            record_projection.replay(
                [dict(e) for e in events], app, org_id=org, graph_id=graph,
                position=position, start_seq=start if start is not None else 1)
            app.commit()
            first = start if position and start is not None else None
            for i, event in enumerate(events):
                proj.apply(dict(event),
                           journal_seq=(first - 1 + i) if first is not None else None)

        def state(target):
            with record_projection.scope_connection(app, org) as cur:
                cur.execute("SELECT id, turn_count FROM public.session "
                            "WHERE org_id=%s AND graph_id=%s AND id=%s",
                            (*tenant, target))
                record = [list(r) for r in cur.fetchall()]
            graph_rows = proj.g.ro_query(
                "MATCH (s:Session {id:$id}) RETURN s.id, s.turn_count",
                params={"id": target}).result_set
            return record, graph_rows

        # Two unpositioned deliveries of one kind: the second is the state.
        apply_events([u1], position=False)
        apply_events([u2], position=False)
        assert state(sid) == ([[sid, 9]], [[sid, 9]])
        view = read_record_view(app, org_id=org, graph_id=graph)
        pin = next(p for p in view.session_state_pins
                   if p["key"] == "skos:SessionState:" + sid)
        assert pin["digest"] == session_edit_identity(u2).digest, pin
        assert pin["positioned"] is False, pin
        proj.rebuild_from_record(view, confirm_destructive=True)
        apply_events([u1], position=False)
        assert state(sid) == ([[sid, 9]], [[sid, 9]])

        # A genuinely new numbered delivery applies after an unpositioned one
        # and becomes the restored state; neither old retry may win.
        apply_events([n3], start=1)
        assert state(sid) == ([[sid, 7]], [[sid, 7]])
        view = read_record_view(app, org_id=org, graph_id=graph)
        pin = next(p for p in view.session_state_pins
                   if p["key"] == "skos:SessionState:" + sid)
        assert pin["digest"] == session_edit_identity(n3).digest, pin
        assert pin["positioned"] is True and pin["seq"] == 0, pin
        proj.rebuild_from_record(view, confirm_destructive=True)
        apply_events([u1], position=False)
        apply_events([u2], position=False)
        assert state(sid) == ([[sid, 7]], [[sid, 7]])
        # An own-position replay of the newer numbered delivery is idempotent
        # and re-materialises a lost node (it must not be refused because an
        # earlier unpositioned delivery was seen).
        proj._delete_typed_entity("Session", "id", sid, delete_missing=True)
        apply_events([n3], start=1)
        assert state(sid) == ([[sid, 7]], [[sid, 7]])

        # Scoped/portable exports omit the internal Session retry pins.
        from tortoise.export import export_snapshot_from_record, serialize_export

        snapshot = export_snapshot_from_record(app, org, graph)
        for options in ({"live_only": True}, {"exclude_episodic": True},
                        {"fmt": "jsonld"}, {"fmt": "turtle"}):
            scoped, _ = serialize_export(snapshot, redact=False, **options)
            assert b"skos:SessionState:" not in scoped
            assert b"skos:SessionDelivery:" not in scoped

        # Restored markers use the latest application order: two identified
        # deliveries sharing payload+ts share the journal alias token.
        sid_n = "sess-alias-latest"
        same_ts = "2026-12-15T09:00:00Z"
        n1 = {"type": "SessionRecorded", "id": sid_n, "turn_count": 1,
              "ts": same_ts, "event_id": "evt-n1"}
        n2 = {"type": "SessionRecorded", "id": sid_n, "turn_count": 1,
              "ts": same_ts, "event_id": "evt-n2"}
        apply_events([n1], start=2)
        apply_events([n2], start=3)
        assert state(sid_n) == ([[sid_n, 1]], [[sid_n, 1]])
        view = read_record_view(app, org_id=org, graph_id=graph)
        alias_digest = session_edit_identity(
            {"type": "SessionRecorded", "id": sid_n, "turn_count": 1,
             "ts": same_ts}).digest
        marker = next(p for p in view.session_delivery_pins
                      if p["key"] == "skos:SessionDelivery:" + alias_digest)
        assert marker["seq"] == 2, marker
        proj.rebuild_from_record(view, confirm_destructive=True)
        proj._delete_typed_entity("Session", "id", sid_n, delete_missing=True)
        apply_events([dict(n2)], start=3)
        assert state(sid_n) == ([[sid_n, 1]], [[sid_n, 1]])

        # A new unpositioned identified delivery sharing the journal alias
        # with an earlier positioned one must still be marked as itself.
        n3u = {"type": "SessionRecorded", "id": sid_n, "turn_count": 1,
               "ts": same_ts, "event_id": "evt-n3"}
        apply_events([n3u], position=False)
        assert state(sid_n) == ([[sid_n, 1]], [[sid_n, 1]])
        state_pin = proj.g.ro_query(
            "MATCH (s:Meta {key:$k}) RETURN s.digest, s.positioned",
            params={"k": "skos:SessionState:" + sid_n},
        ).result_set
        assert state_pin == [[session_edit_identity(n3u).digest, False]], state_pin
        assert proj.g.ro_query(
            "MATCH (d:Meta {key:$k}) RETURN count(d)",
            params={"k": "skos:SessionDelivery:"
                    + session_edit_identity(n3u).digest},
        ).result_set == [[1]]

        # A numbered retry of an old unpositioned delivery is refused once a
        # newer numbered fold exists (its None-seq marker counts as seen).
        sid_p = "sess-unpos-retry-numbered"
        p1 = {"type": "SessionRecorded", "id": sid_p, "turn_count": 1,
              "ts": "2026-12-15T10:00:00Z"}
        p2 = {"type": "SessionRecorded", "id": sid_p, "turn_count": 9,
              "ts": "2026-12-15T10:00:01Z"}
        apply_events([p1], position=False)
        assert state(sid_p) == ([[sid_p, 1]], [[sid_p, 1]])
        apply_events([p2], start=4)
        assert state(sid_p) == ([[sid_p, 9]], [[sid_p, 9]])
        apply_events([p1], start=5)
        assert state(sid_p) == ([[sid_p, 9]], [[sid_p, 9]])

        # A refused old delivery stays refused on a retry at a new position
        # and on its own-position replay after restore.
        sid_q = "sess-refused-retry"
        qnew = {"type": "SessionRecorded", "id": sid_q, "turn_count": 5,
                "ts": "2026-12-15T11:00:00Z"}
        qold = {"type": "SessionRecorded", "id": sid_q, "turn_count": 1,
                "ts": "2026-12-15T10:00:00Z"}
        apply_events([qnew], start=8)
        apply_events([qold], start=7)
        assert state(sid_q) == ([[sid_q, 5]], [[sid_q, 5]])
        apply_events([qold], start=10)
        assert state(sid_q) == ([[sid_q, 5]], [[sid_q, 5]])
        view = read_record_view(app, org_id=org, graph_id=graph)
        proj.rebuild_from_record(view, confirm_destructive=True)
        proj.apply(dict(qold), journal_seq=9)
        assert state(sid_q) == ([[sid_q, 5]], [[sid_q, 5]])

        # A persisted record refusal writes a refusal marker even with an
        # applied=False receipt; a transient unpersisted refusal does not.
        from tortoise.source_identity import (
            _session_delivery,
            _SessionDelivery,
        )

        sid_r = "sess-persist-refusal"
        r_event = {"type": "SessionRecorded", "id": sid_r, "turn_count": 2,
                   "ts": "2026-12-15T12:00:00Z"}
        receipt = _SessionDelivery(
            tenant, session_edit_identity(r_event).digest, session_id=sid_r,
            kind="recorded", position=0, applied=False, persisted=True,
            projection=proj)
        token = _session_delivery.set(receipt)
        try:
            proj.apply(dict(r_event), journal_seq=0)
        finally:
            _session_delivery.reset(token)
        marker_rows = proj.g.ro_query(
            "MATCH (d:Meta {key:$k}) RETURN d.applied, d.seq",
            params={"k": "skos:SessionDelivery:"
                    + session_edit_identity(r_event).digest},
        ).result_set
        assert marker_rows == [[False, 0]], marker_rows

        sid_s = "sess-transient-refusal"
        s_event = {"type": "SessionRecorded", "id": sid_s, "turn_count": 2,
                   "ts": "2026-12-15T12:00:01Z"}
        receipt = _SessionDelivery(
            tenant, session_edit_identity(s_event).digest, session_id=sid_s,
            kind="recorded", position=0, applied=False, persisted=False,
            projection=proj)
        token = _session_delivery.set(receipt)
        try:
            proj.apply(dict(s_event), journal_seq=0)
        finally:
            _session_delivery.reset(token)
        assert proj.g.ro_query(
            "MATCH (d:Meta {key:$k}) RETURN count(d)",
            params={"k": "skos:SessionDelivery:"
                    + session_edit_identity(s_event).digest},
        ).result_set == [[0]]

        # An unpositioned retry of an already-positioned delivery must not
        # downgrade its marker/state, so own-position replay still works.
        sid_u = "sess-unpos-idempotent"
        u_rec = {"type": "SessionRecorded", "id": sid_u, "turn_count": 6,
                 "ts": "2026-12-15T14:00:00Z"}
        apply_events([u_rec], start=13)
        apply_events([dict(u_rec)], position=False)
        marker_rows = proj.g.ro_query(
            "MATCH (d:Meta {key:$k}) RETURN d.seq, d.applied",
            params={"k": "skos:SessionDelivery:"
                    + session_edit_identity(u_rec).digest},
        ).result_set
        assert marker_rows == [[12, True]], marker_rows
        proj._delete_typed_entity("Session", "id", sid_u, delete_missing=True)
        apply_events([dict(u_rec)], start=13)
        assert state(sid_u) == ([[sid_u, 6]], [[sid_u, 6]])

        # The receipt reports THIS replay's effective decision, not the
        # historical binding row's applied value.
        sid_t = "sess-replay-effective"
        t_told = {"type": "SessionRecorded", "id": sid_t, "turn_count": 1,
                  "ts": "2026-12-15T15:00:00Z"}
        t_new = {"type": "SessionRecorded", "id": sid_t, "turn_count": 5,
                 "ts": "2026-12-15T15:00:01Z"}
        apply_events([t_told], start=11)
        apply_events([t_new], start=12)
        receipt = _SessionDelivery(
            tenant, session_edit_identity(t_told).digest, session_id=sid_t,
            kind="recorded")
        token = _session_delivery.set(receipt)
        try:
            record_projection.replay([dict(t_told)], app, org_id=org,
                                     graph_id=graph, position=True, start_seq=11)
            app.commit()
        finally:
            _session_delivery.reset(token)
        assert receipt.applied is False and receipt.persisted is True

        # A new anonymous undated delete is not refused by earlier bound
        # journal rows of other deliveries (unpositioned and numbered).
        sid_v = "sess-bound-exclude"
        v1 = {"type": "SessionRecorded", "id": sid_v, "turn_count": 1,
              "ts": "2026-12-15T09:00:00Z"}
        v2 = {"type": "SessionDeleted", "id": sid_v,
              "ts": "2026-12-15T09:00:01Z"}
        v3 = {"type": "SessionRecorded", "id": sid_v, "turn_count": 2,
              "ts": "2026-12-15T09:00:02Z"}
        vd = {"type": "SessionDeleted", "id": sid_v}
        apply_events([v1], start=20)
        apply_events([v2], start=21)
        apply_events([v3], start=22)
        apply_events([vd], position=False)
        assert state(sid_v) == ([], [])

        sid_w = "sess-bound-exclude-numbered"
        w1 = {"type": "SessionRecorded", "id": sid_w, "turn_count": 1,
              "ts": "2026-12-15T09:00:01Z", "event_id": "e1"}
        w2 = {"type": "SessionDeleted", "id": sid_w,
              "ts": "2026-12-15T09:00:02Z", "event_id": "e2"}
        w3 = {"type": "SessionRecorded", "id": sid_w, "turn_count": 5,
              "ts": "2026-12-15T09:00:00Z"}
        wd = {"type": "SessionDeleted", "id": sid_w}
        apply_events([w1], start=23)
        apply_events([w2], start=24)
        apply_events([w3], position=False)
        apply_events([wd], start=25)
        assert state(sid_w) == ([], [])

        # An undated identified binding's alias refuses a later anonymous
        # undated delete in BOTH stores (graph and record agree).
        sid_x = "sess-undated-alias-delete"
        x1 = {"type": "SessionDeleted", "id": sid_x, "event_id": "e3"}
        x2 = {"type": "SessionRecorded", "id": sid_x, "turn_count": 2,
              "event_id": "e2"}
        x3 = {"type": "SessionRecorded", "id": sid_x, "turn_count": 5,
              "ts": "2026-12-15T09:00:02Z", "event_id": "e2"}
        xd = {"type": "SessionDeleted", "id": sid_x}
        apply_events([x1], position=False)
        apply_events([x2], start=26)
        apply_events([x3], position=False)
        apply_events([xd], start=27)
        assert state(sid_x) == ([[sid_x, 5]], [[sid_x, 5]])


def test_session_delivery_folds_on_non_durable_journal_lane(tenant, tmp_path,
                                                            monkeypatch):
    """A healthy no_durable_journal decline leaves the cache as the store."""
    from tortoise import live_write, record_writer
    from tortoise.projection import FalkorProjection

    class _ScratchLog:
        durable = False

        def append(self, event):
            return None

    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record:record@127.0.0.1:1/record")
    monkeypatch.setattr(
        record_writer, "_default_connect",
        lambda dsn: pytest.fail("a declined non-journal write opened a record connection"))
    with contextlib.closing(FalkorProjection(str(tmp_path / "scratch.db"))) as proj:
        result = live_write.write(
            {"type": "SessionRecorded", "id": "sess-scratch", "turn_count": 3},
            log=_ScratchLog(), projection=proj, durable=False, tenant=tenant)
        assert result.refusal == "no_durable_journal"
        assert result.appended is True
        assert proj.g.ro_query(
            "MATCH (s:Session {id:$id}) RETURN s.turn_count",
            params={"id": "sess-scratch"}).result_set == [[3]]


@pytest.mark.parametrize("allocated", [False, True])
def test_over_cap_decision_from_hosted_mcp(tenant, capture_sdk, monkeypatch, allocated):
    """#16385: a cold decision without explicit lifecycle status is immediately usable."""
    from tests.test_13829_cache_cap_at_fold import OVER_CAP, _limits
    from tortoise import mcp_server as mcp
    from tortoise.allowance_gate import enforce_allowances
    from tortoise.mcp_auth import _current_org_id, _transport_mode

    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", _app_role_dsn(os.environ[RECORD_DB_ENV]))
    if allocated:
        from tests.test_12894_record_cursor_live import _seed_and_arm
        with contextlib.closing(_record_replay_db()) as app:
            _seed_and_arm(app, *tenant, 5)
        monkeypatch.setenv("TORTOISE_RECORD_ALLOCATE", "1")
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record" if allocated else "prefer")
    monkeypatch.setattr(mcp, "_maybe_onboarding_auto_complete", lambda **kw: None)

    def over_cap(resource="points", *, truth_carried=False):
        enforce_allowances(_limits(max_graph_storage_mb=77), resource=resource,
                           meters=OVER_CAP, truth_carried=truth_carried)

    monkeypatch.setattr(mcp, "_enforce_quota", over_cap)
    sdk, _ = capture_sdk()
    with contextlib.ExitStack() as stack, use_record_tenant(*tenant), contextlib.closing(sdk):
        stack.callback(_transport_mode.reset, _transport_mode.set("http"))
        stack.callback(_current_org_id.reset, _current_org_id.set(tenant[0]))
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: sdk)
        props = {"eventKind": "decision", "startedAt": "2026-12-29T05:00:00Z"}
        with monkeypatch.context() as refused:
            refused.setenv("TORTOISE_RECORD_SERVE", "off")
            refused.setattr(sdk, "_emit_event", lambda *a, **kw: pytest.fail("unexpected append"))
            assert mcp.tortoise_create_entity("event", "Off", props=props)["code"] == -32006
        result = mcp.tortoise_create_entity(type="event", name="Choose", props=props)
        assert result.get("residency") == "record-only", result
        eid = result["node"]["id"]
        assert result["node"]["eventId"] == eid
        assert not sdk.get_entity(eid, cache_only=True)
        got = mcp.tortoise_get_entity(id=eid, type="event")
        assert got.get("id") == eid and got.get("servedFrom") == "record", got
        assert got["eventKind"] == "decision" and got["startedAt"] == props["startedAt"]
        option_ids = []
        for name in ("East", "West"):
            option = mcp.tortoise_create_entity(
                type="object", name=name, props={"objectKind": "core:Object", "status": "draft"})
            oid = option["node"]["id"]
            option_ids.append(oid)
            link = mcp.tortoise_link_entities("consideredIn", oid, eid)
            assert link.get("created"), link
        menu = sdk._choice_set_read(read="decision", decision=eid)
        assert "alternatives: 2" in menu.get("receipt", ""), menu
        ranked = sdk._rank_options(eid)
        assert {o["option_id"] for o in ranked["options"]} == set(option_ids), ranked
        selected = mcp.tortoise_link_entities("selectedIn", option_ids[0], eid)
        assert selected.get("created"), selected
        assert mcp.tortoise_get_entity(id=eid).get("endedAt")
        assert sdk._rank_options(eid)["selected"] == [option_ids[0]]
        profile = sdk.explore_connections(eid, hops=1)
        assert {o["id"] for o in profile["connected"]["objects"]} == set(option_ids), profile
        linked = mcp.tortoise_create_entity(
            "event", "Next decision", props={**props, "aboutObject": option_ids[1]})
        assert linked.get("residency") == "record-only", linked
        linked_id = linked["node"]["id"]
        with contextlib.closing(_record_db()) as check, check.cursor() as cur:
            cur.execute(
                "SELECT src_key, rel_type, tgt_key FROM public.relation "
                "WHERE org_id = %s AND graph_id = %s AND tgt_key = %s",
                (*tenant, eid))
            assert set(cur.fetchall()) >= {
                (option_ids[0], "consideredIn", eid),
                (option_ids[1], "consideredIn", eid),
                (option_ids[0], "selectedIn", eid),
            }
            cur.execute(
                "SELECT payload->'aboutLinks' FROM public.journal_event "
                "WHERE org_id = %s AND graph_id = %s AND event_type = 'EventRecorded' "
                "AND payload->>'id' = %s", (*tenant, linked_id))
            assert cur.fetchone()[0] == [
                {"how": "id", "rel": "aboutObject", "targets": [option_ids[1]]}]
        assert mcp.tortoise_get_entity(id=linked_id)["id"] == linked_id
        assert not sdk.get_entity(eid, cache_only=True)


        if not allocated:
            from tortoise.record_writer import RecordWrite, RecordWriteOutcome
            real_projection = sdk._write_record_projection
            # A successful journal append alone cannot establish a readable decision.
            monkeypatch.setattr(sdk, "_write_record_projection", lambda *a, **kw: RecordWrite(
                RecordWriteOutcome.REFUSED, refusal="write_failed"))
            failed = mcp.tortoise_create_entity("event", "Refused", props=props)
            assert failed.get("code") == -32006 and "node" not in failed, failed
            failed = mcp.tortoise_link_entities("consideredIn", option_ids[0], linked_id)
            assert not failed.get("created") and "error" in failed, failed
            # A refused conclusion revision cannot acknowledge selectedIn as applied.
            def refuse_revise(record, seq, **kw):
                if record.get("type") == "EntityMutated":
                    return RecordWrite(RecordWriteOutcome.REFUSED, refusal="write_failed")
                return real_projection(record, seq, **kw)
            monkeypatch.setattr(sdk, "_write_record_projection", refuse_revise)
            failed = mcp.tortoise_link_entities("selectedIn", option_ids[0], linked_id)
            assert failed.get("code") == -32006 and "node" not in failed, failed
            assert not mcp.tortoise_get_entity(id=linked_id).get("endedAt")


@pytest.mark.parametrize(
    ("relation", "refused_type"),
    [
        ("consideredIn", "DirectEdgeCreated"),
        ("selectedIn", "DirectEdgeCreated"),
        ("selectedIn", "EntityMutated"),
    ],
)
def test_cold_decision_refusal(tenant, capture_sdk, monkeypatch, relation, refused_type):
    """A journal append cannot confirm a cold decision write below the cache cap."""
    from tests.test_17480_partial_resident_overlay_and_edges import _evict_from_falkor
    from tortoise.allowance_gate import clear_cache_fold_denial
    from tortoise.exceptions import WriteNotLandedError
    from tortoise.record_writer import RecordWrite, RecordWriteOutcome

    clear_cache_fold_denial()
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", _app_role_dsn(os.environ[RECORD_DB_ENV]))
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "prefer")
    monkeypatch.delenv("TORTOISE_RECORD_ALLOCATE", raising=False)
    sdk, journal = capture_sdk()
    with use_record_tenant(*tenant), contextlib.closing(sdk):
        eid = sdk._create_event("Cold decision", "decision")["id"]
        oid = sdk.create_entity("object", "Option", objectKind="core:Object")["node"]["id"]
        _evict_from_falkor(sdk, [eid, oid])
        assert sdk.get_entity(eid)["servedFrom"] == "record"
        project = sdk._write_record_projection

        def refuse(record, *args, **kwargs):
            if record["type"] == refused_type:
                return RecordWrite(RecordWriteOutcome.REFUSED, refusal="write_failed")
            return project(record, *args, **kwargs)

        monkeypatch.setattr(sdk, "_write_record_projection", refuse)
        with pytest.raises(WriteNotLandedError) as exc:
            sdk.link_entities(relation, oid, eid)
        assert exc.value.record_committed and exc.value.record == refused_type
        assert json.loads(journal.read_text().splitlines()[-1])["type"] == refused_type
        assert not sdk.get_entity(eid).get("endedAt")
        assert sdk._has_edge_in_record(oid, eid, relation) is (refused_type == "EntityMutated")


def test_session_retry_across_cutover_and_cursor_read_fault(tenant, tmp_path, monkeypatch):
    """Cutover allocated retries and a transient read_cursor OSError fallback."""
    from tortoise import live_write
    from tortoise import record_allocator as ra
    from tortoise.log import EventLog
    from tortoise.projection import FalkorProjection

    org, graph = tenant
    log = EventLog(tmp_path / "session-cutover.jsonl")
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    with contextlib.closing(_record_replay_db()) as app, app, \
            contextlib.closing(FalkorProjection(str(tmp_path / "session-cutover.db"))) as proj:
        from tests.test_12894_record_cursor_live import _seed_and_arm

        _seed_and_arm(app, org, graph, 5)
        monkeypatch.setenv("TORTOISE_RECORD_ALLOCATE", "1")
        monkeypatch.setenv("TORTOISE_RECORD_DSN",
                           _app_role_dsn(os.environ[RECORD_DB_ENV]))
        rec = {"type": "SessionRecorded", "id": "sess-cutover", "turn_count": 2,
               "ts": "2026-12-14T00:00:00Z"}
        delete = {"type": "SessionDeleted", "id": "sess-cutover",
                  "ts": "2026-12-14T00:00:01Z"}

        original = ra.read_cursor
        monkeypatch.setattr(ra, "read_cursor",
                            lambda *a, **k: (_ for _ in ()).throw(OSError("transient")))
        failed = live_write.write(rec, log=log, projection=proj, durable=True,
                                  tenant=tenant)
        monkeypatch.setattr(ra, "read_cursor", original)
        assert (failed.appended, failed.unprojected, failed.refusal) == (
            True, 1, "write_failed")
        assert not getattr(failed.record, "applied", False)
        assert proj.g.ro_query("MATCH (s:Session) RETURN count(s)").result_set == [[0]]
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("SELECT count(*) FROM public.session WHERE org_id=%s", (org,))
            assert cur.fetchone() == (0,)

        healthy = live_write.write(rec, log=log, projection=proj, durable=True,
                                   tenant=tenant)
        assert not healthy.appended and getattr(healthy.record, "applied", False)
        assert proj.g.ro_query(
            "MATCH (s:Session {id:$id}) RETURN s.turn_count",
            params={"id": "sess-cutover"}).result_set == [[2]]
        # Repeated delivery at a new allocated ordinal is the same anonymous retry.
        live_write.write(rec, log=log, projection=proj, durable=True,
                         tenant=tenant)
        assert proj.g.ro_query(
            "MATCH (s:Session {id:$id}) RETURN s.turn_count",
            params={"id": "sess-cutover"}).result_set == [[2]]
        deleted = live_write.write(delete, log=log, projection=proj, durable=True,
                                   tenant=tenant)
        assert deleted.record is not None and deleted.record.applied
        assert proj.g.ro_query("MATCH (s:Session) RETURN count(s)").result_set == [[0]]
        live_write.write(rec, log=log, projection=proj, durable=True,
                         tenant=tenant)
        assert proj.g.ro_query("MATCH (s:Session) RETURN count(s)").result_set == [[0]]
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("SELECT count(*) FROM public.session WHERE org_id=%s", (org,))
            assert cur.fetchone() == (0,)

        # Allocated deliveries are positioned: the restored pin keeps that,
        # and an own-position replay of the applied delivery is idempotent.
        from tortoise.cache_projection import read_record_view
        restored_rec = {"type": "SessionRecorded", "id": "sess-cutover-restore",
                        "turn_count": 7, "ts": "2026-12-14T00:00:03Z"}
        wrote = live_write.write(restored_rec, log=log, projection=proj,
                                 durable=True, tenant=tenant)
        assert wrote.record is not None and wrote.record.applied
        own_seq = wrote.record.last_seq
        assert proj.g.ro_query(
            "MATCH (s:Meta {key:$key}) RETURN s.positioned",
            params={"key": "skos:SessionState:sess-cutover-restore"}).result_set == [[True]]
        view = read_record_view(app, org_id=org, graph_id=graph)
        pin = next(p for p in view.session_state_pins
                   if p["key"] == "skos:SessionState:sess-cutover-restore")
        assert pin["seq"] == own_seq - 1 and pin["positioned"] is True, pin
        proj._delete_typed_entity(
            "Session", "id", "sess-cutover-restore", delete_missing=True)
        proj.apply(dict(restored_rec), journal_seq=own_seq - 1)
        assert proj.g.ro_query(
            "MATCH (s:Session {id:$id}) RETURN s.turn_count",
            params={"id": "sess-cutover-restore"}).result_set == [[7]]

        # An undated allocated delivery's journal-alias binding row carries
        # the issued position too, so a restored journal-spelling replay is
        # idempotent and not refused on a NULL-seq marker mismatch.
        undated = {"type": "SessionRecorded", "id": "sess-cutover-undated",
                   "turn_count": 4}
        wrote_undated = live_write.write(undated, log=log, projection=proj,
                                         durable=True, tenant=tenant)
        assert wrote_undated.record is not None and wrote_undated.record.applied
        undated_seq = wrote_undated.record.last_seq
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("SELECT payload, recorded_at FROM public.journal_event "
                        "WHERE org_id=%s AND graph_id=%s AND seq=%s "
                        "AND event_type='SessionRecorded'",
                        (org, graph, undated_seq))
            payload, recorded_at = cur.fetchone()
        journal_rec = dict(payload, type="SessionRecorded",
                           ts=recorded_at.isoformat())
        from tortoise.source_identity import session_edit_identity
        journal_digest = session_edit_identity(journal_rec).digest
        view_undated = read_record_view(app, org_id=org, graph_id=graph)
        alias_pin = next(p for p in view_undated.session_delivery_pins
                         if p["key"] == "skos:SessionDelivery:" + journal_digest)
        assert alias_pin["seq"] == undated_seq - 1, alias_pin
        proj._delete_typed_entity("Session", "id", "sess-cutover-undated",
                                  delete_missing=True)
        proj.rebuild_from_record(view_undated, confirm_destructive=True)
        proj._delete_typed_entity("Session", "id", "sess-cutover-undated",
                                  delete_missing=True)
        # A renumbered journal-spelling retry is refused in both stores: the
        # live graph carries the journal-alias marker too.
        retry_report = record_projection.replay(
            [dict(journal_rec)], app, org_id=org, graph_id=graph,
            allocate=True)
        app.commit()
        retry_seq = retry_report.first_seq
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("SELECT applied FROM public.session_delivery_binding "
                        "WHERE org_id=%s AND graph_id=%s AND edit_key=%s",
                        (org, graph, f"seq:{retry_seq}"))
            assert cur.fetchone() == (False,)
        proj.apply(dict(journal_rec), journal_seq=retry_seq - 1)
        assert proj.g.ro_query(
            "MATCH (s:Session {id:$id}) RETURN count(s)",
            params={"id": "sess-cutover-undated"}).result_set == [[0]]
        proj.apply(journal_rec, journal_seq=undated_seq - 1)
        assert proj.g.ro_query(
            "MATCH (s:Session {id:$id}) RETURN s.id, s.turn_count",
            params={"id": "sess-cutover-undated"}).result_set == [
                ["sess-cutover-undated", 4]]


def test_skos_upgrade_keeps_record_access_and_retries_without_reclassifying_live_rows(tenant):
    """#16191 — probe real file transaction boundaries on an isolated pre-SKOS record."""
    from concurrent.futures import ThreadPoolExecutor

    from tortoise.skos_kind_resolver import CORE_OTHER_CONCEPT_ID, resolve_kind_concept_id
    from tortoise.skos_type_seeder import seed_type_schemes_to_store

    with contextlib.closing(_record_db()) as admin, admin.cursor() as provision:
        import psycopg2

        # The suite shares a server. Only the database created here is replayed/dropped.
        name = "skos_" + uuid.uuid4().hex
        provision.execute(f"CREATE DATABASE {name}")
        try:
            with contextlib.ExitStack() as stack:
                def connect():
                    conn = psycopg2.connect(os.environ[RECORD_DB_ENV], dbname=name)
                    return stack.enter_context(contextlib.closing(conn))

                migration, client = connect(), connect()
                client.autocommit = True
                db, other = migration.cursor(), client.cursor()
                other.execute("SET lock_timeout = '1s'")
                foundation = "20261212000010_record_skos_concept_foundation.sql"
                split = next(i + 1 for i, p in enumerate(RECORD_MIGRATION_FILES)
                             if p.name == foundation)
                other.execute(_PREAMBLE)
                for path in RECORD_MIGRATION_FILES[:split]:
                    other.execute(path.read_text())

                org, graph = tenant
                sibling = org, graph + "-other"
                statement = resolve_kind_concept_id("statement", table="point")
                padded = "\u00a0StAtEmEnT\u3000"
                blank = "\u3000\u00a0"
                for scope in (tenant, sibling):
                    _seed_tenant(client, scope)
                    for key, kind in (("history", padded), ("blank", blank),
                                      ("unknown", "custom"), ("explicit", "goal"), ("untyped", None)):
                        other.execute("INSERT INTO node_identity (org_id,graph_id,node_label,node_key) "
                                      "VALUES (%s,%s,'Point',%s)", (*scope, key))
                        other.execute("INSERT INTO point (org_id,graph_id,node_key,id,point_kind) "
                                      "VALUES (%s,%s,%s,%s,%s)", (*scope, key, key, kind))
                other.execute("INSERT INTO node_identity (org_id,graph_id,node_label,node_key) "
                              "VALUES (%s,%s,'Source','doc')", tenant)
                other.execute("INSERT INTO source (org_id,graph_id,node_key,id,url,source_kind,document_kind) "
                              "VALUES (%s,%s,'doc','doc','test://doc','\u00a0T1\u3000','\u3000Spec\u00a0')", tenant)
                genre = resolve_kind_concept_id("spec", table="document")
                other.execute("INSERT INTO concept_scheme (org_id,graph_id,id,slug,role,title) "
                              "VALUES (%s,%s,'s','s','kind','Types')", tenant)
                for cid in (statement, CORE_OTHER_CONCEPT_ID, genre):
                    other.execute("INSERT INTO node_identity (org_id,graph_id,node_label,node_key) "
                                  "VALUES (%s,%s,'Concept',%s)", (*tenant, cid))
                    other.execute("INSERT INTO concept (org_id,graph_id,node_key,id,scheme_id,slug,pref_label) "
                                  "VALUES (%s,%s,%s,%s,'s',%s,%s)", (*tenant, cid, cid, cid, cid))

                upgrade = [p for p in RECORD_MIGRATION_FILES[split:] if "_record_skos_" in p.name]
                # 516d641778 PointAdded / PointRevised SQL. The app stays live
                # until deployment succeeds, including after the final version.
                # Freeze the wire format here so the new dual writer cannot
                # silently repair the very omissions this upgrade must handle.
                legacy = stack.enter_context(contextlib.closing(
                    psycopg2.connect(_app_role_dsn(os.environ[RECORD_DB_ENV]), dbname=name)))
                old_scope = org, graph + "-old"
                _seed_tenant(client, old_scope)

                def write(key, kind, *, revise=False):
                    with legacy, record_projection.scope_connection(legacy, org) as cur:
                        if revise:
                            cur.execute("UPDATE public.point SET id=%s, point_kind=%s, content=%s "
                                        "WHERE org_id=%s AND graph_id=%s AND node_key=%s",
                                        (key, kind, "revised", *old_scope, key))
                        else:
                            cur.execute("INSERT INTO public.node_identity "
                                        "(org_id,graph_id,node_label,node_key) "
                                        "VALUES (%s,%s,'Point',%s) ON CONFLICT DO NOTHING",
                                        (*old_scope, key))
                            cur.execute("INSERT INTO public.point "
                                        "(org_id,graph_id,node_label,node_key,id,content,point_kind,props) "
                                        "VALUES (%s,%s,'Point',%s,%s,'legacy',%s,'{}') "
                                        "ON CONFLICT (org_id,graph_id,node_key) DO UPDATE SET "
                                        "id=EXCLUDED.id, content=EXCLUDED.content, "
                                        "point_kind=EXCLUDED.point_kind, props=point.props || EXCLUDED.props",
                                        (*old_scope, key, key, kind))

                for key in ("before", "after", "history"):
                    write(key, "statement")

                def current(*events):
                    with legacy:
                        record_projection.replay(events, legacy, org_id=org,
                                                 graph_id=old_scope[1], position=False)

                def added(key, kind="statement"):
                    return {"type": "PointAdded", "id": key,
                            "point": {"id": key, "content": "current", "pointKind": kind}}

                probed = False
                for i, path in enumerate(upgrade):
                    sql = path.read_text()
                    if path.name.endswith("_points_finish.sql"):
                        db.execute(sql)
                        migration.rollback()
                        current(added("mixed-insert"))
                        write("interrupted", "observation")
                    db.execute(sql)
                    db.execute("SELECT kind_concept_id FROM point WHERE graph_id=%s AND node_key='unknown'",
                               (graph,))
                    if not probed and db.fetchone()[0] is not None:
                        # Keep the lock footprint of the actual data transaction open.
                        # The original file blocks even this plain read until rollback.
                        for attempt in range(2):
                            if attempt:
                                db.execute(sql)
                            other.execute("SELECT kind_concept_id FROM point "
                                          "WHERE graph_id=%s AND node_key='unknown'", (graph,))
                            assert other.fetchone() == (None,)
                            other.execute("UPDATE point SET content='independent' "
                                          "WHERE graph_id=%s AND node_key='blank' RETURNING content", (graph,))
                            assert other.fetchone() == ("independent",)
                            if not attempt:
                                migration.rollback()
                        probed = True
                        migration.commit()
                        write("after", "observation", revise=True)
                    else:
                        migration.commit()
                    if i == 0:
                        write("insert", padded)
                        write("before", "observation", revise=True)
                        # Reasserting the inferred ID makes it explicit, even when
                        # the same UPDATE changes the raw kind. Later revisions must respect it.
                        write("override", "statement")
                        with legacy, record_projection.scope_connection(legacy, org) as cur:
                            cur.execute("UPDATE public.point SET kind_concept_id=kind_concept_id, "
                                        "point_kind='goal' WHERE org_id=%s AND graph_id=%s "
                                        "AND node_key='override' RETURNING kind_concept_id", old_scope)
                            assert cur.fetchone() == (statement,)
                        other.execute("INSERT INTO node_identity (org_id,graph_id,node_label,node_key) "
                                      "VALUES (%s,%s,'Point','live')", tenant)
                        other.execute("INSERT INTO point (org_id,graph_id,node_key,id,point_kind) "
                                      "VALUES (%s,%s,'live','live','custom')", tenant)
                        other.execute("UPDATE point SET point_kind='custom' "
                                      "WHERE graph_id=%s AND node_key IN ('history','untyped')", (graph,))
                        other.execute("UPDATE point SET kind_concept_id='keep' "
                                      "WHERE graph_id=%s AND node_key='explicit'", (graph,))
                assert probed

                write("late", "statement")
                # An explicit target can arrive after its point. The seed
                # joins it even though it is outside the shipped taxonomy.
                write("custom", "custom")
                other.execute("UPDATE point SET kind_concept_id='mine' "
                              "WHERE graph_id=%s AND node_key='custom'", (old_scope[1],))
                other.execute("INSERT INTO concept_scheme (org_id,graph_id,id,slug,role,title) "
                              "VALUES (%s,%s,'s','s','kind','Types')", old_scope)
                other.execute("INSERT INTO node_identity (org_id,graph_id,node_label,node_key) "
                              "VALUES (%s,%s,'Concept','mine')", old_scope)
                other.execute("INSERT INTO concept (org_id,graph_id,node_key,id,scheme_id,slug,pref_label) "
                              "VALUES (%s,%s,'mine','mine','s','mine','Mine')", old_scope)
                delete_target = "DELETE FROM concept WHERE org_id=%s AND graph_id=%s AND node_key='mine'"
                # Keep the seed uncommitted through the concurrent insert.
                # Wait for the write to finish or block on the seed, so it
                # cannot pass by starting only after the seed has committed.
                seed = stack.enter_context(contextlib.closing(
                    psycopg2.connect(_app_role_dsn(os.environ[RECORD_DB_ENV]), dbname=name)))
                # Hold the seed at its first scheme write. A legacy DELETE
                # must not take the FK parent while waiting for this seed.
                write("retired", "statement")
                remover = stack.enter_context(contextlib.closing(
                    psycopg2.connect(_app_role_dsn(os.environ[RECORD_DB_ENV]), dbname=name)))

                def retire():
                    with remover, record_projection.scope_connection(remover, org) as cur:
                        cur.execute("DELETE FROM public.node_identity "
                                    "WHERE org_id=%s AND graph_id=%s AND node_label='Point' "
                                    "AND node_key IN (SELECT node_key FROM public.point "
                                    "WHERE org_id=%s AND graph_id=%s AND node_key='retired')",
                                    (*old_scope, *old_scope))
                        assert cur.rowcount == 1

                def wait_or_finish(task, waiting, blocker):
                    deadline = time.monotonic() + 5
                    while not task.done():
                        other.execute("SELECT pg_blocking_pids(%s)", (waiting.get_backend_pid(),))
                        if blocker.get_backend_pid() in other.fetchone()[0]:
                            return
                        if time.monotonic() > deadline:
                            pytest.fail("concurrent operation never reached the expected transaction")
                        time.sleep(0.01)
                    task.result()

                with ThreadPoolExecutor(max_workers=2) as pool:
                    with seed:
                        with migration:
                            db.execute("LOCK TABLE public.concept_scheme IN SHARE MODE")
                            seeding = pool.submit(seed_type_schemes_to_store, record_conn=seed,
                                                  org_id=org, graph_id=old_scope[1])
                            wait_or_finish(seeding, seed, migration)
                            deleting = pool.submit(retire)
                            wait_or_finish(deleting, remover, seed)
                        seeding.result(timeout=10)
                        # If the delete commits now, it cannot see the
                        # uncommitted edge. Retry any blocked delete below.
                        with contextlib.suppress(psycopg2.errors.LockNotAvailable):
                            other.execute(delete_target, old_scope)
                        pending = pool.submit(write, "overlap", "statement")
                        wait_or_finish(pending, legacy, seed)
                    deleting.result(timeout=5)
                    pending.result(timeout=5)
                other.execute(delete_target, old_scope)
                write("history", "observation")  # UPSERT must replace its already seeded edge
                write("override", "observation", revise=True)
                write("seeded", " ObSeRvAtIoN ")
                write("interrupted", "custom", revise=True)
                # Rollback to the old app must still revise inferred IDs. A
                # same-value assignment pins an ID even through a new upsert.
                write("mixed-upsert", "goal")
                write("mixed-patch", "goal")
                # Imported journals may contain both spellings. A trailing
                # blank must not turn an explicit ID into a revisable one.
                imported = added("mixed-alias", "goal")
                imported["point"] = {**imported["point"], "kind_concept_id": statement, "kindConceptId": " "}
                current(added("mixed-upsert"),
                        {"type": "PointRevised", "id": "mixed-patch", "pointKind": "statement"},
                        imported,
                        added("mixed-explicit"),
                        {"type": "PointRevised", "id": "mixed-explicit",
                         "kindConceptId": statement, "kind_concept_id": " "},
                        added("mixed-explicit", "goal"))
                for key in ("mixed-insert", "mixed-upsert", "mixed-patch", "mixed-alias"):
                    write(key, "observation", revise=True)
                write("gone", "statement")
                with legacy, record_projection.scope_connection(legacy, org) as cur:
                    cur.execute("DELETE FROM public.point WHERE graph_id=%s AND node_key='gone'",
                                (old_scope[1],))
                observation = resolve_kind_concept_id("observation", table="point")
                for replay in (False, True):
                    if replay:
                        for path in upgrade:
                            other.execute(path.read_text())
                    # Include dangling, duplicate and stale targets in the result.
                    other.execute("""
                        SELECT COALESCE(p.node_key, r.src_key), p.point_kind, p.kind_concept_id, r.tgt_key
                        FROM (SELECT * FROM point WHERE org_id=%s AND graph_id=%s) p
                        FULL JOIN (SELECT * FROM relation WHERE org_id=%s AND graph_id=%s
                                   AND rel_type='HAS_KIND' AND src_label='Point' AND tgt_label='Concept') r
                          ON p.node_key = r.src_key ORDER BY 1
                    """, (*old_scope, *old_scope))
                    assert other.fetchall() == [
                        ("after", "observation", observation, observation),
                        ("before", "observation", observation, observation),
                        ("custom", "custom", "mine", None),
                        ("history", "observation", observation, observation),
                        ("insert", padded, statement, statement),
                        ("interrupted", "custom", observation, observation),
                        ("late", "statement", statement, statement),
                        ("mixed-alias", "observation", statement, statement),
                        ("mixed-explicit", "goal", statement, statement),
                        ("mixed-insert", "observation", observation, observation),
                        ("mixed-patch", "observation", observation, observation),
                        ("mixed-upsert", "observation", observation, observation),
                        ("overlap", "statement", statement, statement),
                        ("override", "observation", statement, statement),
                        ("seeded", " ObSeRvAtIoN ", observation, observation),
                    ]
                    other.execute("SELECT node_key,point_kind,kind_concept_id FROM point WHERE graph_id=%s",
                                  (graph,))
                    assert {key: (kind, cid) for key, kind, cid in other.fetchall()} == {
                        "history": ("custom", statement), "unknown": ("custom", CORE_OTHER_CONCEPT_ID),
                        "blank": (blank, None), "explicit": ("goal", "keep"), "live": ("custom", None),
                        "untyped": ("custom", None),
                    }
                    other.execute("SELECT node_key,kind_concept_id FROM point WHERE graph_id=%s", (sibling[1],))
                    assert dict(other.fetchall()) == {
                        "history": statement, "unknown": CORE_OTHER_CONCEPT_ID,
                        "blank": None, "explicit": resolve_kind_concept_id("goal", table="point"),
                        "untyped": None,
                    }
                    other.execute("SELECT source_kind,kind_concept_id,genre_concept_id FROM source")
                    assert other.fetchall() == [("\u00a0T1\u3000", resolve_kind_concept_id("T1", table="source"), genre)]
                    other.execute("SELECT graph_id,rel_type,src_label,src_key,tgt_key FROM relation "
                                  "WHERE graph_id IN (%s,%s) ORDER BY src_key", (graph, sibling[1]))
                    assert other.fetchall() == [
                        (graph, "HAS_GENRE", "Source", "doc", genre),
                        (graph, "HAS_KIND", "Point", "history", statement),
                        (graph, "HAS_KIND", "Point", "unknown", CORE_OTHER_CONCEPT_ID),
                    ]
                    other.execute("SELECT count(*) FROM pg_index WHERE indisvalid AND "
                                  "indexrelid::regclass::text = ANY(%s)",
                                  ([f"idx_{t}_kind_concept" for t in
                                    ("object", "subject", "event", "point", "source")]
                                   + ["idx_source_genre_concept"],))
                    assert other.fetchone() == (6,)
                    other.execute("UPDATE concept SET status='deprecated'")
                    other.execute("SELECT convalidated FROM pg_constraint WHERE conrelid='concept'::regclass "
                                  "AND conname='concept_status_check'")
                    assert other.fetchone() == (True,)
        finally:
            provision.execute(f"DROP DATABASE {name}")


def test_16497_record_skos_topics_backfill_and_rebuild_from_record(tenant, tmp_path):
    """#16497: live Postgres backfill of pre-SKOS point.tags + rebuild_from_record parity."""
    from tortoise.cache_projection import read_record_view
    from tortoise.ids import deterministic_tag_id
    from tortoise.projection import FalkorProjection

    backfill_name = "20261216235959_record_skos_topics_backfill.sql"
    split = next(
        i for i, p in enumerate(RECORD_MIGRATION_FILES) if p.name == backfill_name
    )
    backfill_sql = RECORD_MIGRATION_FILES[split].read_text(encoding="utf-8")

    with contextlib.closing(_record_db()) as admin, admin.cursor() as provision:
        import psycopg2

        name = "skos_topics_" + uuid.uuid4().hex
        provision.execute(f"CREATE DATABASE {name}")
        try:
            with contextlib.ExitStack() as stack:
                conn = stack.enter_context(contextlib.closing(
                    psycopg2.connect(os.environ[RECORD_DB_ENV], dbname=name)))
                conn.autocommit = True
                cur = conn.cursor()
                cur.execute(_PREAMBLE)
                for path in RECORD_MIGRATION_FILES[:split]:
                    cur.execute(path.read_text(encoding="utf-8"))

                org, graph = tenant
                _seed_tenant(conn, tenant)
                cur.execute(
                    "INSERT INTO public.concept_scheme "
                    "(org_id, graph_id, id, slug, role, governance_mode, title) "
                    "VALUES (%s, %s, 'cs_core:topics', 'core:topics', 'topic', 'open', 'Topics')",
                    tenant,
                )
                existing_ulid = "cpt_18f0a1b2c3-ulidruntime1"
                sup_live = "cpt_sup_live"
                sup_old = "cpt_sup_old"
                nlp_pack = "cpt_nlp_pack"
                greek_runtime = "cpt_greek_runtime"
                for cid in (existing_ulid, sup_live, sup_old, nlp_pack, greek_runtime):
                    cur.execute(
                        "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                        "VALUES (%s, %s, 'Concept', %s)",
                        (*tenant, cid),
                    )
                cur.execute(
                    "INSERT INTO public.concept "
                    "(org_id, graph_id, node_key, id, scheme_id, slug, pref_label, alt_labels, status, origin, superseded_by) "
                    "VALUES (%s, %s, %s, %s, 'cs_core:topics', 'existing-topic', 'Existing Topic', '[]'::jsonb, 'live', 'runtime', NULL), "
                    "       (%s, %s, %s, %s, 'cs_core:topics', 'machine learning', 'Machine Learning', '[\"ML\"]'::jsonb, 'live', 'runtime', NULL), "
                    "       (%s, %s, %s, %s, 'cs_core:topics', 'legacy-ml', 'Legacy ML', '[]'::jsonb, 'superseded', 'runtime', %s), "
                    "       (%s, %s, %s, %s, 'cs_core:topics', 'nlp', 'Natural Language Processing', '[]'::jsonb, 'live', 'pack', NULL), "
                    "       (%s, %s, %s, %s, 'cs_core:topics', 'greek-topic', 'ΟΣ', '[]'::jsonb, 'live', 'runtime', NULL)",
                    (*tenant, existing_ulid, existing_ulid, *tenant, sup_live, sup_live,
                     *tenant, sup_old, sup_old, sup_live, *tenant, nlp_pack, nlp_pack,
                     *tenant, greek_runtime, greek_runtime),
                )
                for pkey, tags_json in (
                    ("pt-ws", json.dumps(["  AI\u00a0Safety\t", "\u3000ai   safety\n", "\u2003Data\u202fOps\u205f"])),
                    ("pt-dirty", json.dumps(["", " \t\u3000\u00a0", 42, True, None, {"x": 1}, "Clean Tag"])),
                    ("pt-nonarray", json.dumps({"not": "an-array"})),
                    ("pt-reuse", json.dumps(["Existing-Topic", "LEGACY-ML"])),
                    ("pt-alias", json.dumps(["ML", "Natural Language Processing"])),
                    ("pt-post-skos", json.dumps(["ML", "Natural Language Processing", "Arbiter Alias"])),
                    ("pt-unicode", json.dumps(["ΟΣ", "İstanbul", "ΟΔΟΣ", "İΣ", "中Σ", "Ⓐ", "A\u0301\u0302\u03A3"])),
                ):
                    cur.execute(
                        "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                        "VALUES (%s, %s, 'Point', %s)",
                        (*tenant, pkey),
                    )
                    cur.execute(
                        "INSERT INTO public.point "
                        "(org_id, graph_id, node_key, id, content, point_kind, status, is_operator, cache_tier, tags) "
                        "VALUES (%s, %s, %s, %s, %s, 'statement', 'live', false, 'graph', %s::jsonb)",
                        (*tenant, pkey, pkey, f"content {pkey}", tags_json),
                    )
                for tgt_cid in (sup_live, nlp_pack):
                    cur.execute(
                        "INSERT INTO public.relation "
                        "(org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props) "
                        "VALUES (%s, %s, 'TAGGED', 'Point', 'pt-post-skos', 'Concept', %s, 0, '{}'::jsonb)",
                        (*tenant, tgt_cid),
                    )

                def _snapshot():
                    cur.execute(
                        "SELECT node_key FROM public.node_identity "
                        "WHERE org_id=%s AND graph_id=%s AND node_label='Concept' ORDER BY 1",
                        tenant,
                    )
                    identities = [r[0] for r in cur.fetchall()]
                    cur.execute(
                        "SELECT id, slug, status, origin FROM public.concept "
                        "WHERE org_id=%s AND graph_id=%s ORDER BY 1",
                        tenant,
                    )
                    concepts = cur.fetchall()
                    cur.execute(
                        "SELECT src_key, tgt_key FROM public.relation "
                        "WHERE org_id=%s AND graph_id=%s AND rel_type='TAGGED' ORDER BY 1, 2",
                        tenant,
                    )
                    rels = cur.fetchall()
                    return identities, concepts, rels

                cur.execute(backfill_sql)
                first = _snapshot()
                cur.execute(backfill_sql)
                second = _snapshot()
                assert first == second, "re-running topics backfill must be idempotent"

                expected_ai = deterministic_tag_id("  AI\u00a0Safety\t")
                expected_ops = deterministic_tag_id("\u2003Data\u202fOps\u205f")
                expected_clean = deterministic_tag_id("Clean Tag")
                expected_istanbul = deterministic_tag_id("İstanbul")
                expected_odos = deterministic_tag_id("ΟΔΟΣ")
                expected_istanbul_sigma = deterministic_tag_id("İΣ")
                expected_cjk_sigma = deterministic_tag_id("中Σ")
                expected_circled_a = deterministic_tag_id("Ⓐ")
                expected_multi_ignorable = deterministic_tag_id("A\u0301\u0302\u03A3")
                assert deterministic_tag_id("Existing-Topic") not in first[0]
                assert deterministic_tag_id("ΟΣ") not in first[0]
                assert set(first[0]) == {c[0] for c in first[1]}
                concept_slugs = {c[1] for c in first[1]}
                assert not ({"ml", "natural language processing", "arbiter alias", "ος", "οσ"} & concept_slugs)
                slug_by_id = {c[0]: c[1] for c in first[1]}
                assert slug_by_id[expected_istanbul] == "i\u0307stanbul"
                assert slug_by_id[expected_odos] == "οδος"
                assert slug_by_id[expected_istanbul_sigma] == "i\u0307ς"
                assert slug_by_id[expected_cjk_sigma] == "中σ"
                assert slug_by_id[expected_circled_a] == "ⓐ"
                assert slug_by_id[expected_multi_ignorable] == "a\u0301\u0302ς"
                assert first[2] == sorted([
                    ("pt-alias", nlp_pack),
                    ("pt-alias", sup_live),
                    ("pt-dirty", expected_clean),
                    ("pt-post-skos", nlp_pack),
                    ("pt-post-skos", sup_live),
                    ("pt-reuse", existing_ulid),
                    ("pt-reuse", sup_live),
                    ("pt-unicode", greek_runtime),
                    ("pt-unicode", expected_istanbul),
                    ("pt-unicode", expected_odos),
                    ("pt-unicode", expected_istanbul_sigma),
                    ("pt-unicode", expected_cjk_sigma),
                    ("pt-unicode", expected_circled_a),
                    ("pt-unicode", expected_multi_ignorable),
                    ("pt-ws", expected_ai),
                    ("pt-ws", expected_ops),
                ])

                app_conn = stack.enter_context(contextlib.closing(
                    psycopg2.connect(_app_role_dsn(os.environ[RECORD_DB_ENV]), dbname=name)))
                with app_conn:
                    view = read_record_view(app_conn, org_id=org, graph_id=graph)
                proj = FalkorProjection(str(tmp_path / "rebuild_16497_pg.db"), graph_name="test")
                try:
                    proj.rebuild_from_record(view, confirm_destructive=True)
                    projected = proj.g.ro_query(
                        "MATCH (p:Point)-[:TAGGED]->(c:Concept) "
                        "RETURN p.id, c.id, c.slug ORDER BY p.id, c.id"
                    ).result_set
                    assert projected == sorted([
                        ["pt-alias", nlp_pack, "nlp"],
                        ["pt-alias", sup_live, "machine learning"],
                        ["pt-dirty", expected_clean, "clean tag"],
                        ["pt-post-skos", nlp_pack, "nlp"],
                        ["pt-post-skos", sup_live, "machine learning"],
                        ["pt-reuse", existing_ulid, "existing-topic"],
                        ["pt-reuse", sup_live, "machine learning"],
                        ["pt-unicode", greek_runtime, "greek-topic"],
                        ["pt-unicode", expected_istanbul, "i\u0307stanbul"],
                        ["pt-unicode", expected_odos, "οδος"],
                        ["pt-unicode", expected_istanbul_sigma, "i\u0307ς"],
                        ["pt-unicode", expected_cjk_sigma, "中σ"],
                        ["pt-unicode", expected_circled_a, "ⓐ"],
                        ["pt-unicode", expected_multi_ignorable, "a\u0301\u0302ς"],
                        ["pt-ws", expected_ai, "ai safety"],
                        ["pt-ws", expected_ops, "data ops"],
                    ])
                finally:
                    proj.close()
        finally:
            provision.execute(f"DROP DATABASE {name}")


def test_the_cache_tier_is_read_from_a_migrated_postgres_not_a_stub(tenant):
    """#10017 R2 — the TIER predicate and the EDGE exclusion, on the SCHEMA.

    Review P2-4: `tests/test_10017_cache_tier.py` pins both predicates by
    monkeypatching `cache_projection._rows`, which proves the READER spells them
    and proves nothing about whether a migrated DATABASE accepts them. A column
    the migration never adds (`42703`), a relation subquery the schema cannot
    execute, or a predicate the planner silently ignores all pass a stub.

    So this leg seeds a real Postgres carrying `RECORD_MIGRATIONS` and asserts
    the ROWS through the production reader, as the app role:

    * the `record_only` turn row is NOT projected (the R2 property — without it
      `rebuild_from_record` re-creates the turn node the journal rebuild skips);
    * its CONTAINS edge is NOT projected either (review P2-1: a relation to an
      unprojected endpoint lands in `relations_not_written` for ever, which is
      the operator's "declared partial" signal, and makes it worthless);
    * the CONTROL is projected — a graph-tier point and its edge — so the filter
      cannot be satisfied by dropping every row or every edge.
    """
    conn = _record_db()
    _ensure_record_schema(conn)
    _seed_tenant(conn, tenant)
    org, graph = tenant
    rows = [("p-graph", "graph", "a real claim"), ("sess-1_t0", "record_only",
                                                 "a captured turn")]
    with conn.cursor() as cur:
        for key, _tier, _content in rows:
            cur.execute(
                "INSERT INTO public.node_identity "
                "(org_id, graph_id, node_label, node_key) "
                "VALUES (%s, %s, 'Point', %s) ON CONFLICT DO NOTHING",
                (org, graph, key))
        cur.execute(
            "INSERT INTO public.node_identity "
            "(org_id, graph_id, node_label, node_key) "
            "VALUES (%s, %s, 'Session', 'sess-1') ON CONFLICT DO NOTHING",
            (org, graph))
        for key, tier, content in rows:
            cur.execute(
                "INSERT INTO public.point (org_id, graph_id, node_key, id, "
                "content, point_kind, is_episodic, cache_tier) "
                "VALUES (%s, %s, %s, %s, %s, 'statement', %s, %s)",
                (org, graph, key, key, content, tier == "record_only", tier))
        for idx, tgt in enumerate(("p-graph", "sess-1_t0")):
            cur.execute(
                "INSERT INTO public.relation (org_id, graph_id, rel_type, "
                "src_label, src_key, tgt_label, tgt_key, idx) "
                "VALUES (%s, %s, 'CONTAINS', 'Session', 'sess-1', 'Point', "
                "%s, %s)", (org, graph, tgt, idx))

    read = _record_replay_db()
    try:
        view = cache_projection.read_record_view(
            read, org_id=org, graph_id=graph, labels=("Point",))
    finally:
        read.rollback()
        read.close()

    assert [n.key for n in view.nodes] == ["p-graph"], (
        "the record_only turn row was projected into the graph — on a "
        f"migrated Postgres, from a real row set: {[n.key for n in view.nodes]}")
    assert [(r.src_key, r.tgt_key) for r in view.relations] == [
        ("sess-1", "p-graph")], (
        "the CONTAINS edge to the record_only turn was projected (or the "
        "graph-tier control edge was lost) — one of the two makes the "
        f"`relations_not_written` signal lie: {view.relations}")


#: Fold refusals that are PRE-EXISTING defects of the projection — not of this
#: wiring. PR #9200 fixes them; until it lands, a live record can be REFUSED by
#: the fold before a single statement runs. They are tolerated ONLY while the
#: fold still refuses the live Point shape (see `_fold_refuses_captured_points`),
#: so the tolerance DELETE-ITSELF when #9200 lands: no stale pin, no red on main
#: the day it merges, and a NEW refusal (no fragment here) fails loudly.
#:
#:   * "no usable 'id' key for Point" — `_key_value` reads the envelope while the
#:     producer puts the id in `payload["point"]` (#9200 row 1);
#:   * "carries no `point` snapshot" — `EntityBindingRefused` is FLAT
#:     (`subject_binding._journal_refusal`) while `RECORD_MUTATIONS` declares a
#:     `point` snapshot for it; #9200 row 4 turns it into `NoRecordEffect`.
_ENGINE_REFUSAL_FRAGMENTS = {
    "no usable 'id' key for Point": "#9200 row 1 — the id rides the snapshot",
    "carries no `point` snapshot": "#9200 row 4 — EntityBindingRefused is flat",
}

#: The engine dependency the epistemic-layer claim cannot satisfy on its own.
_ENGINE_DEPENDENCY = (
    "the fold cannot project a captured Point yet — its id rides the snapshot "
    "and `record_projection._key_value` reads the envelope (PR #9200 fixes it; "
    "it also turns the flat EntityBindingRefused into NoRecordEffect). Measured "
    "at #9200's head + this diff: with those fixes applied the epistemic leg "
    "passes for real, so this marker self-disables (the condition is the "
    "MEASURED defect) and reddens nothing on the day #9200 merges."
)


def _fold_refuses_captured_points() -> bool:
    """Does the fold still refuse a Point whose id rides the snapshot?

    The exact shape `TortoiseSDK._emit_event` produces for `PointAdded` /
    `PointPromoted` (`event["point"] = clean`, no envelope `id`). Measured, not
    asserted from a date: DB-free and cheap.
    """
    live_shape = {"type": "PointAdded", "ts": "2026-10-19T00:00:00Z",
                  "point": {"id": "p1", "content": "a claim",
                            "pointKind": "claim"}}
    try:
        record_projection.mutations_for(
            live_shape, org_id="probe", graph_id="probe",
            columns=record_projection.table_columns(),
            refused=record_projection.refused_props_names())
    except record_projection.RecordProjectionError:
        return True
    return False


def _engine_refusal(message: str) -> str | None:
    """Is this refusal one of the PRE-EXISTING fold defects (#9200's class)?

    Empty unless the fold still refuses the live Point shape, so the tolerance
    disappears on its own when #9200 lands.
    """
    if not _fold_refuses_captured_points():
        return None
    return next((fragment for fragment in _ENGINE_REFUSAL_FRAGMENTS
                 if fragment in message), None)


def _journal_records(journal_path: Path) -> list[dict]:
    return [json.loads(line) for line in
            journal_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _capture(capture_sdk, monkeypatch,
             tenant: tuple[str, str]) -> tuple[object, Path, int]:
    """Seed, arm, capture through the PUBLIC API, return (sdk, journal, losses)."""
    # The WRITER connects as the app role (the gate refuses the provisioning
    # superuser); `_record_db()` keeps the superuser for seeding/assertions.
    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       _app_role_dsn(os.environ[RECORD_DB_ENV]))
    # ⛔ The extraction leg must be HERMETIC (#3695/#5477 class). The semantic-
    # layer claim below is asserted against the objects a capture EMITS, and on a
    # box with no provider key the capture SKIPS extraction by design (#3892) —
    # so the same armed leg passed on a keyed laptop and RED in CI, for an
    # environment cause. Measured 2026-10-23 on PR #9772's own leg: armed and
    # keyless, the journal held ['EventRecorded', 'PointAdded', 'SessionRecorded',
    # 'SourceCreated'] and the run failed on `assert objects`. The mock seam is
    # the repo's documented deterministic, ZERO-NETWORK extractor (the same one
    # `test_capture_session.py` uses), so the leg exercises the real capture →
    # record path identically on every box.
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    sdk, journal_path = capture_sdk()
    before = dict(monitoring.record_write_failure_counts())
    with use_record_tenant(*tenant):
        # ⛔ The turns must NAME what the seam's canned payload claims. The
        # deterministic `_V2SessionMock` (`tortoise/sdk.py`) always emits the
        # entity `the strategy` and the point `the new strategy is durable`;
        # #15710's raw-source grounding arm demotes an entity that traces to
        # no mention in the transcript, so a transcript that talks only about
        # FalkorDB drops the `ObjectRegistered` record this leg's semantic-layer
        # claim is counted against — silently, since a demotion writes nothing
        # to the journal (#15758).
        receipt = sdk._capture_session([
            {"role": "user",
             "content": "We chose FalkorDB for the hot cache; the strategy is "
                        "to keep reads local."},
            {"role": "assistant",
             "content": "Noted: FalkorDB holds the hot cache, and the new "
                        "strategy is durable."},
        ])
    lost = (monitoring.record_write_failure_counts().get("write_failed", 0)
            - before.get("write_failed", 0))
    assert receipt["ok"] is True, receipt
    return sdk, journal_path, lost


def test_the_public_capture_path_writes_the_record(capture_sdk, monkeypatch,
                                                  tenant):
    """The record, written by the PUBLIC capture path — and the residue NAMED.

    Layer by layer, from the schema's own shape:

    * **event stream** — `event` / `source` / `session` (migration 1's episodic
      tables) AND `journal_event`, the position row layer 1 IS (exposed as
      `public.record_event_stream`). The row is keyed on the ordinal
      `EventLog.append` reported (#9190), so the live write and a later replay
      give one record one number;
    * **semantic** — `object` only, asserted against the objects the capture
      actually emitted (counted from the journal, so the claim is non-vacuous
      either way: a capture that emits no Object record must produce no Object
      row). The layer's **Subject** half is a SEPARATE leg below: this sentence
      used to claim `subject` here, which was never true of this leg, and this
      file's capture lane is its deterministic `TORTOISE_SESSION_LLM_MOCK`
      payload, whose one entity classifies as an Object (`core:strategy`) — so
      a `subject` assertion against THIS capture would be vacuous (#9893). A
      capture CAN emit `SubjectAdded` (the v2 lane routes any payload entity of
      a declared Subject kind to `create_entity("subject", …)`); it is this
      lane's payload, not the product, that produces none.
    * **procedural** — a VIEW, never a table ("the procedural layer owns no
      table", migration 4): `object_current_status` folds the `object` rows.

    Then the RESIDUE, per RECORD and unconditionally: every journal record is
    replayed on its own, and a refusal must name a known cause — either a
    schema/producer disagreement (the emitted value does not fit the declared
    column) or one of the pre-existing fold refusals PR #9200 fixes. Anything
    else is a NEW defect and fails here. Every allowance is derived from what
    the record itself carries or from a MEASURED fold behaviour, so nothing can
    go stale in silence.
    """
    conn = _record_db()
    try:
        _ensure_record_schema(conn)
        _seed_tenant(conn, tenant)
        # The layer-1 count is a property of THIS run (#9307 review F4).
        # `journal_event` is append-only by trigger, so nothing clears it; taken
        # as a DELTA against a tenant only this test has used, it stays correct
        # on a database a previous run migrated, and the count can only move in
        # the direction the door writes it.
        before = _count(conn, "journal_event", tenant)
        _sdk, journal_path, lost = _capture(capture_sdk, monkeypatch, tenant)
        after = _count(conn, "journal_event", tenant)
        written = after - before

        # 1. the event stream, from the production path
        for table in ("event", "source", "session"):
            assert _count(conn, table, tenant) >= 1, (
                f"{table} received no row from the public capture path")
        # 2. layer 1 is written from the journal's OWN ordinal (#9190).
        #    `journal_event` is `public.record_event_stream`'s source, and it is
        #    the acceptance sentence of the epic: before the ordinal was
        #    threaded it stayed EMPTY on every live write (the deferral this PR
        #    shipped), and the row count must therefore be at least one per
        #    record the journal carried — never zero, and never more than the
        #    journal holds (an invented number would invent rows).
        records = _journal_records(journal_path)
        assert written >= 1, (
            "the live door wrote no position row — layer 1 "
            "(`public.journal_event`, exposed as `public.record_event_stream`) "
            "is empty, so the epic's event-stream claim is unmet by the very "
            "path that is supposed to meet it (#9190's ordinal)")
        # One row per record, at most: a row numbered beyond the journal's own
        # length would be an invented seq (the collision #9190 removes). The
        # journal file is the ground truth for that length.
        assert written <= len(records), (
            f"the record gained {written} position row(s) for "
            f"{len(records)} journal record(s) — a row numbered past the "
            "journal is an invented seq")

        # 3. the semantic + procedural layers, counted against the journal.
        #    `assert objects` FIRST and unconditionally: without it the count
        #    comparison below is satisfiable by `0 >= 0`, i.e. by a capture that
        #    emitted no ObjectRegistered record at all — which is the pre-fix
        #    world (nothing written) reading as a pass. Measured: the public
        #    capture emits ObjectRegistered, so this is a real assertion.
        objects = [r for r in records if r.get("type") == "ObjectRegistered"]
        assert objects, (
            "the capture emitted no ObjectRegistered record, so the semantic- "
            f"layer claim would be vacuous — journal types: "
            f"{sorted({r.get('type') for r in records})}")
        assert _count(conn, "object", tenant) >= len(objects), (
            f"the record holds {_count(conn, 'object', tenant)} Object row(s) for "
            f"the {len(objects)} ObjectRegistered record(s) the journal carried")
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM public.object_current_status "
                        "WHERE org_id=%s", (tenant[0],))
            assert int(cur.fetchone()[0]) >= len(objects), (
                "the procedural layer's view returns fewer rows than the "
                "objects the record holds")

        # 4. the residue, per record — on the APP-ROLE connection, inside a
        #    transaction. `replay()` gates the connecting role and verifies the
        #    tenant GUC before the plan, so the superuser/autocommit handle this
        #    loop used to borrow is refused before a single statement (#9600
        #    review cycle 7).
        refused = 0
        replay_conn = _record_replay_db()
        for record in records:
            try:
                record_projection.replay([record], replay_conn, org_id=tenant[0],
                                         graph_id=tenant[1], position=False)
                replay_conn.commit()
            except Exception as exc:
                replay_conn.rollback()
                message = str(exc)
                if _engine_refusal(message) is not None:
                    # A pre-existing fold refusal: the record never reached
                    # Postgres, so it cannot be judged on its values yet.
                    refused += 1
                    continue
                # ⛔ A HARD failure, never an absorbed loss (#10620 review P1).
                # The disagreement vocabulary is EMPTY, so an assertion over it
                # would be a constant `True`: a NEW schema/producer
                # disagreement (the #9264/#10620 class) would be counted into
                # `refused` and the `lost == refused` check below would stay
                # green — the defect this branch is supposed to catch, tolerated.
                raise AssertionError(
                    f"{record.get('type')} cannot be projected and the refusal "
                    f"is not the pre-existing fold refusal: {message}. "
                    "_SCHEMA_DISAGREEMENTS is EMPTY (#9264 closed "
                    "`capture_redactions`, #10620 closed `search_keys`), so a "
                    "refusal here is a NEW schema/producer disagreement — fix "
                    "the side the producer does not own, and keep this branch "
                    "failing rather than tolerating it."
                ) from exc
        replay_conn.close()
        # 5. the capture lost exactly those records and nothing else
        assert lost == refused, (
            f"the capture counted {lost} lost record(s); replaying the journal "
            f"shows {refused} refused record(s)")
    finally:
        conn.close()


@pytest.mark.xfail(condition=_fold_refuses_captured_points(), strict=True,
                   reason=_ENGINE_DEPENDENCY)
def test_the_public_capture_path_writes_the_epistemic_layer(capture_sdk,
                                                            monkeypatch, tenant):
    """`point` / `relation` receive rows from the production path.

    THE claim the epic makes about a user's data ("a user's Points … exist in
    Postgres"). It is the ONLY assertion gated on the engine, because it is the
    only one the pre-existing fold defect makes unreachable: on a tree without
    #9200 every captured Point is refused, so `point` would be empty.
    """
    conn = _record_db()
    try:
        _ensure_record_schema(conn)
        _seed_tenant(conn, tenant)
        _capture(capture_sdk, monkeypatch, tenant)
        assert _count(conn, "point", tenant) >= 1, (
            "the epistemic layer received no row from the capture")
    finally:
        conn.close()


def test_mechanism_population_preserves_all_record_labels(tenant, monkeypatch):
    """#16804: the label predicates must retain every legal endpoint."""
    from tortoise import record_serve

    org, graph = tenant
    with contextlib.closing(_record_db()) as admin, admin.cursor() as cur:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
        _seed_tenant(admin, (org, graph + "-other"))
        cur.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid='public.node_identity'::regclass "
                    "AND conname='node_identity_node_label_check'")
        labels = re.findall(r"'([^']+)'", cur.fetchone()[0])
        assert {"Session", "Concept", "Point"} <= set(labels)

        def identity(label, key, scope=graph):
            cur.execute("INSERT INTO public.node_identity "
                        "(org_id, graph_id, node_label, node_key) VALUES (%s,%s,%s,%s)",
                        (org, scope, label, key))

        def edge(label, src, target_label, tgt, idx=0, scope=graph):
            cur.execute("INSERT INTO public.relation "
                        "(org_id, graph_id, src_label, src_key, rel_type, tgt_label, tgt_key, idx) "
                        "VALUES (%s,%s,%s,%s,'IMPL',%s,%s,%s)",
                        (org, scope, label, src, target_label, tgt, idx))

        def operator(op, label, ended, scope=graph):
            identity("Point", op, scope)
            cur.execute("INSERT INTO public.point "
                        "(org_id, graph_id, node_key, id, is_operator, op_type, outdated) "
                        "VALUES (%s,%s,%s,%s,true,'IMPL',%s)", (org, scope, op, op, ended))
            edge("Point", op, label, "shared", scope=scope)
            edge("Point", op, "Point", "outside", 1, scope)

        identity("Point", "outside")
        for label in labels:
            # Every label shares the same key. Distinct operator IDs and
            # bare targets make a missing label visible despite DISTINCT.
            identity(label, "shared")
            identity("Point", label)
            edge(label, "shared", "Point", label)
            for ended in (False, True):
                operator(f"op-{label}-{ended}", label, ended)

        other = graph + "-other"
        identity("Point", "shared", other)
        identity("Point", "outside", other)
        operator("other-graph-op", "Point", False, other)
        edge("Point", "shared", "Point", "shared", scope=other)

    sdk = object.__new__(TortoiseSDK)
    monkeypatch.setattr(record_serve, "open_record", _record_replay_db)
    expected = {f"op-{label}-False": ("IMPL", {frozenset(("shared", "outside"))})
                for label in labels}
    assert sdk._mechanism_population_pg(tenant, ["shared"]) == (expected, [])
    operators, bare = sdk._mechanism_population_pg(tenant, sorted(["shared", *labels]))
    assert operators == expected
    assert sorted(bare) == sorted(("shared", label, "IMPL") for label in labels)


def test_batched_turn_carrier_replays_mixed_shapes_against_postgres(tenant):
    """#13722: the batched turns-carrier SQL executes on a real Postgres.

    `tests/test_13722_turn_record_batching.py` replays into a recording fake, so
    it never parses the multi-row `VALUES` upsert or the `unnest` relation join.
    This leg runs both shapes (multi-turn, then a mixed-column-shape update)
    through the server and asserts the resulting point/CONTAINS rows.
    """
    org, graph = tenant
    sid = "sess-13722-real-pg"
    turns = [
        {"id": f"{sid}_t{i}", "content": f"turn {i}",
         "pointKind": "event", "speaker": "user", "is_episodic": True,
         "status": "draft", "createdAt": "2026-12-23T00:00:00Z",
         "embedding": None}
        for i in range(3)
    ]
    mixed = [
        dict(turns[0]),
        {k: v for k, v in turns[1].items()
         if k not in ("status", "createdAt")},
        dict(turns[2]),
    ]
    mixed[1]["content"] = "turn 1 updated"
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    with contextlib.closing(_record_replay_db()) as app, app:
        record_projection.replay(
            [{"type": "SessionRecorded", "id": sid, "turn_count": 3,
              "ts": "2026-12-23T00:00:00Z"},
             {"type": record_projection.TURNS_RECORD_TYPE,
              "id": "carrier-13722-real-pg", "sessionId": sid,
              "contains_session": sid, "turns": turns,
              "ts": "2026-12-23T00:00:01Z"}],
            app, org_id=org, graph_id=graph, position=False)
        app.commit()
        # A later mixed-shape carrier omits status/createdAt on one turn: the
        # batched DO UPDATE SET must not NULL-clobber the stored values.
        record_projection.replay(
            [{"type": record_projection.TURNS_RECORD_TYPE,
              "id": "carrier-13722-real-pg-2", "sessionId": sid,
              "contains_session": sid, "turns": mixed,
              "ts": "2026-12-23T00:00:02Z"}],
            app, org_id=org, graph_id=graph, position=False)
        app.commit()
        # Same-shape duplicate ids exercise the per-turn fallback on the real
        # server (one multi-row upsert would fail with SQLSTATE 21000).
        dup_id = f"{sid}_t0"
        duplicate = [
            {**turns[0], "id": dup_id, "content": "duplicate first"},
            {**turns[1], "id": dup_id, "content": "duplicate last"},
        ]
        record_projection.replay(
            [{"type": record_projection.TURNS_RECORD_TYPE,
              "id": "carrier-13722-real-pg-3", "sessionId": sid,
              "contains_session": sid, "turns": duplicate,
              "ts": "2026-12-23T00:00:03Z"}],
            app, org_id=org, graph_id=graph, position=False)
        app.commit()
        with record_projection.scope_connection(app, org) as cur:
            cur.execute(
                "SELECT node_key, content, status, created_at, cache_tier "
                "FROM public.point WHERE org_id=%s AND graph_id=%s "
                "ORDER BY node_key", tenant)
            rows = cur.fetchall()
            cur.execute(
                "SELECT src_key, tgt_key, rel_type FROM public.relation "
                "WHERE org_id=%s AND graph_id=%s AND rel_type='CONTAINS' "
                "ORDER BY tgt_key", tenant)
            relations = cur.fetchall()
    assert [r[0] for r in rows] == [f"{sid}_t{i}" for i in range(3)], rows
    assert rows[0][1] == "duplicate last", rows
    assert rows[1][1] == "turn 1 updated", rows
    assert rows[1][2] == "draft" and rows[1][3] is not None, rows
    assert all(r[4] == record_projection.RECORD_ONLY_TIER for r in rows), rows
    assert relations == [
        (sid, f"{sid}_t{i}", "CONTAINS") for i in range(3)
    ], relations


def test_unchanged_turn_replay_preserves_row_versions_and_applies_edits(tenant):
    """#17162: measure physical rewrites across committed recaptures."""
    org, graph = tenant
    sid = "repeat-turn"
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)

    with contextlib.closing(_record_replay_db()) as app, app:
        def write(turns):
            record_projection.replay(
                [{"type": "TurnsRecorded", "id": "batch", "sessionId": sid,
                  "contains_session": sid, "turns": turns}],
                app, org_id=org, graph_id=graph, position=False,
                adaptive_turn_batches=True)
            app.commit()
            with record_projection.scope_connection(app, org) as cur:
                cur.execute(
                    "SELECT xmin::text, content, embedding, props, cache_tier "
                    "FROM public.point WHERE org_id=%s AND graph_id=%s ORDER BY node_key",
                    tenant)
                return cur.fetchall()

        record_projection.replay(
            [{"type": "SessionRecorded", "id": sid, "turn_count": 5}],
            app, org_id=org, graph_id=graph, position=False)
        turns = [{"id": f"{sid}_t{i}", "content": "original", "pointKind": "event",
                  "speaker": "user", "is_episodic": True, "status": "draft",
                  "embedding": [0.2, 0.1], "embeddingText": "enriched",
                  "priorNote": "keep"} for i in range(5)]
        turns[4]["extractedFrom"] = ["x"]
        before = write(turns)
        for turn in turns:
            del turn["priorNote"]  # compare merged props, not the incoming tail
        assert write(turns) == before
        turns[1]["content"] = "original!"  # unchanged search vector
        turns[2]["embedding"] = None
        turns[3]["embeddingText"] = None
        # Same stored TEXT as the list. Only its type marker changes.
        turns[4]["extractedFrom"] = '["x"]'
        edited = write(turns)
        assert edited[0] == before[0]
        assert edited[1][1] == "original!"
        assert edited[2][2] is None and before[2][2] is not None
        assert edited[3][3]["embeddingText"] is None
        marker = "_recordJsonList_extractedFrom"
        assert before[4][3][marker] is True and marker not in edited[4][3]
        assert all(row[3]["priorNote"] == "keep" for row in edited)
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("UPDATE public.point SET cache_tier='graph' "
                        "WHERE org_id=%s AND graph_id=%s AND node_key=%s",
                        (*tenant, turns[0]["id"]))
            assert cur.rowcount == 1
        app.commit()
        assert write(turns)[0][4] == "record_only"


def test_unchanged_turn_replay_repairs_derived_state(tenant):
    """An equal snapshot can still need the kind and text search triggers."""
    from tortoise.skos_kind_resolver import resolve_kind_concept_id

    org, graph = tenant
    current = resolve_kind_concept_id("statement", table="point")
    stale = resolve_kind_concept_id("document", table="source")
    assert current and stale and current != stale
    with contextlib.closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    with contextlib.closing(_record_replay_db()) as app, app:
        _seed_source_replay_types(app, tenant)
        turns = [{"id": tid, "content": "repair", "pointKind": "statement"}
                 for tid in ("missing", "extra", "remap", "search", "partial")]
        carrier = {"type": "TurnsRecorded", "id": "repair-batch",
                   "sessionId": "repair", "contains_session": "repair", "turns": turns}
        record_projection.replay(
            [{"type": "SessionRecorded", "id": "repair", "turn_count": len(turns)}, carrier],
            app, org_id=org, graph_id=graph, position=False)
        app.commit()
        with contextlib.closing(_record_db()) as admin, admin.cursor() as cur:
            cur.execute("DELETE FROM public.relation WHERE org_id=%s AND graph_id=%s "
                        "AND rel_type='HAS_KIND' AND src_key='missing'", tenant)
            assert cur.rowcount == 1
            cur.execute("INSERT INTO public.relation "
                        "(org_id, graph_id, src_label, src_key, rel_type, tgt_label, tgt_key, idx, props) "
                        "VALUES (%s,%s,'Point','extra','HAS_KIND','Concept',%s,0,'{}')",
                        (*tenant, stale))
            cur.execute("UPDATE public.point SET search_tsv=NULL "
                        "WHERE org_id=%s AND graph_id=%s AND node_key='search'", tenant)
            # Simulate stale FTS equal to the incoming INSERT projection.
            # An UPDATE retains the omitted quote and must index it.
            cur.execute("UPDATE public.point SET quote='retained' "
                        "WHERE org_id=%s AND graph_id=%s AND node_key='partial'", tenant)
            cur.execute("UPDATE public.point SET search_tsv=to_tsvector('simple','repair') "
                        "WHERE org_id=%s AND graph_id=%s AND node_key='partial'", tenant)
            # The writer's inferred-ID protocol sets both fields together.
            # Updating the flag alone would immediately re-resolve the ID.
            cur.execute("UPDATE public.point SET kind_concept_id=%s, _skos_kind_auto=false "
                        "WHERE org_id=%s AND graph_id=%s AND node_key='remap' "
                        "RETURNING kind_concept_id, _skos_kind_auto", (stale, *tenant))
            assert cur.fetchone() == (stale, True)
        record_projection.replay([carrier], app, org_id=org, graph_id=graph, position=False)
        with record_projection.scope_connection(app, org) as cur:
            cur.execute("SELECT p.node_key, p.kind_concept_id, r.tgt_key, "
                        "p.search_tsv = to_tsvector('simple', CASE WHEN p.node_key='partial' "
                        "THEN 'repair retained' ELSE 'repair' END) FROM public.point p "
                        "LEFT JOIN public.relation r ON r.org_id=p.org_id AND r.graph_id=p.graph_id "
                        "AND r.src_key=p.node_key AND r.src_label='Point' AND r.rel_type='HAS_KIND' "
                        "WHERE p.org_id=%s AND p.graph_id=%s ORDER BY p.node_key", tenant)
            assert cur.fetchall() == sorted((t["id"], current, current, True) for t in turns)


def test_a_failing_byte_meter_cannot_roll_back_a_record_write(monkeypatch, tenant):
    """A METERING fault must never destroy the write it measures (#12762/#12764).

    `main` at `9e934efad5` was RED with TEN failures across four files and ONE
    root: every armed record leg found an EMPTY record. `#12762`'s meter runs
    inside the write's OWN transaction (deliberately — it attributes rows by
    `xmin`), and its exception is swallowed as "non-fatal" — but a failed
    statement leaves a PostgreSQL transaction ABORTED, so the door's succeeding
    `commit()` becomes a ROLLBACK and the whole record write disappears while
    `write_live_record` returns `APPLIED`. MEASURED on PG16 with the meter
    refused (`InsufficientPrivilege`): 0 rows committed without the savepoint, 1
    row with it.

    ⛔ THE SIGNATURE OF A RECURRENCE, stated exactly because "no counter moved"
    is the WRONG tell (measured): `record_write_failures` stays EMPTY, but
    `record_write_applied` **INCREMENTS**, because the client's `commit()`
    RETURNS OK on a transaction Postgres turns into a ROLLBACK — so
    `_count_write_applied`'s own "called AFTER the commit, so a discarded write
    cannot be counted" reasoning does not hold for this failure either. An
    applied counter that climbs while the record stays empty is this class;
    look for rows, not for a failure counter. (Pinned by this leg, not by an
    assertion on the counter: after the fix the write genuinely commits, so the
    increment there is correct.)

    The CI trigger is reproduced here, and it is mundane: the metering migration
    is not part of the record schema (`RECORD_MIGRATIONS` is name-gated on
    `_record_`), so a fixture-armed database has no such function at all
    (`UndefinedFunction`). A NAME is pointed at a missing function rather than a
    privilege revoked, so this leg needs no DDL and cannot leak into a sibling.

    Falsifier: remove the savepoint guard in
    `postgres_bytes.measure_written_rows` → the row below never commits and the
    count assertion reds. The write must ALSO stay a success (the record landed)
    and must NOT be counted as a `write_failed` — a meter fault is not a write
    fault, and charging it to that counter is what would send an operator to the
    wrong subsystem.
    """
    conn = _record_db()
    try:
        _ensure_record_schema(conn)
        _seed_tenant(conn, tenant)
        monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                           _app_role_dsn(os.environ[RECORD_DB_ENV]))
        monkeypatch.setattr(
            postgres_bytes, "ROWS_RPC",
            f"{postgres_bytes.ROWS_RPC}_absent_on_this_schema")
        before = _count(conn, "session", tenant)
        failures_before = dict(monitoring.record_write_failure_counts())
        session_id = f"sess-meter-{uuid.uuid4().hex[:8]}"
        record = {"type": "SessionRecorded", "ts": "2026-11-06T00:00:00Z",
                  "id": session_id, "turn_count": 2, "is_episodic": True,
                  "capture_redactions": 0}
        with use_record_tenant(*tenant):
            write = record_writer.write_live_record(record, seq=1)

        assert write is not None and write.applied, (
            "the write was not reported as applied on a metering fault: "
            f"{write!r}")
        assert (write.written_bytes, write.written_rows) == (0, 0), (
            "an unmeasurable write must report NO bytes rather than a "
            f"fabricated figure: {write.written_bytes}B/{write.written_rows}r")
        after = _count(conn, "session", tenant)
        assert after == before + 1, (
            "the meter's failure rolled the record write back — the row this "
            f"write reported APPLIED is not in Postgres ({before} -> {after}). "
            "A metering fault must never destroy a record: the meter is "
            "best-effort, the record is the truth")
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM public.session "
                "WHERE org_id=%s AND graph_id=%s AND id=%s", (*tenant, session_id))
            assert int(cur.fetchone()[0]) == 1, (
                "the committed session row is not the one this write carried")
        assert dict(monitoring.record_write_failure_counts()) == failures_before, (
            "a metering fault was charged to `record_write_failures` — that "
            "counter names a WRITE that did not land, and this write did")
    finally:
        conn.close()


#: The `application_name` this leg's arm carries. TWO jobs, both needed: it
#: gives the leg its OWN pool bucket (the pool is keyed on the DSN), so it can
#: neither inherit nor disturb a sibling's parked handle, and it makes the
#: leg's backends addressable for the kill below by something narrower than
#: `usename='record'` — which is every connection in this file, including the
#: assertion connection itself.
PARKED_HANDLE_APP_NAME = "record-parked-handle-probe-"


def _leg_app_dsn(leg: str) -> str:
    """The app-role DSN for `leg`, with its own `application_name`."""
    base = _app_role_dsn(os.environ[RECORD_DB_ENV])
    return f"{base}&application_name={leg}"


def test_a_parked_handle_whose_backend_died_costs_a_reconnect_not_a_record(
        monkeypatch, tenant):
    """The IDLE park's hole, on a REAL backend — one lost record per death.

    `record_write_failures.write_failed` is the counter that flips
    `record.degraded`, and a capstone lane measured it climbing on the hosted
    deployment (8 lost / 1292 attempts, ~0.6 %, no recovery) without an
    exception text. Reproduced in a lane and pinned here: the pool parks the
    write door's handle **IDLE**, and every field
    `record_writer._connection_is_reusable` used to read is a CLIENT-side cache
    that psycopg2 only refreshes when a statement touches the socket. So a
    handle whose peer went away while parked still read `closed=0`
    `transaction_status=IDLE`, was lent to the door, and its FIRST statement —
    `_apply_tenant_scope`'s `TENANT_GUC_SQL` — raised

        psycopg2.OperationalError: server closed the connection unexpectedly

    which `write_live_record` swallows into `REFUSED/'write_failed'` (the row is
    lost, replay is owed, and on a CUT-OVER graph an enumerated replay is
    refused — see that warning). Measured on PG16 with the parked backends
    terminated from the outside: 18 lost records / 400 writes, 4.5 %.

    WHY THIS LEG EXISTS IN ADDITION TO THE HERMETIC PIN: a fake can be made to
    agree with the probe's reasoning, and this is the only place the WHOLE chain
    runs — real psycopg2 handle, real parked socket, real `pg_terminate_backend`,
    real projection, real counter. It runs in the `test-record-postgres` job.

    FALSIFIER, and the mutant that was OBSERVED to red it: delete the
    `_socket_has_pending_input`/`_verify_pending_input` pair from
    `record_writer._take_idle_connection` and the
    second write comes back `REFUSED/'write_failed'` with one row instead of
    two, and `record_write_failures` moves by one. The leg asserts its own
    premise first (the corpse is still invisible to `closed` /
    `transaction_status`) so that revert cannot be masked by the kill happening
    to land where the old predicate can see it.
    """
    conn = _record_db()
    try:
        _ensure_record_schema(conn)
        _seed_tenant(conn, tenant)
        leg = f"{PARKED_HANDLE_APP_NAME}{uuid.uuid4().hex[:8]}"
        dsn = _leg_app_dsn(leg)
        monkeypatch.setenv(record_writer.RECORD_DSN_ENV, dsn)
        before = _count(conn, "session", tenant)
        failures_before = dict(monitoring.record_write_failure_counts())

        def session_record(tag: str) -> dict:
            return {"type": "SessionRecorded", "ts": "2026-11-17T00:00:00Z",
                    "id": f"sess-parked-{leg}-{tag}", "turn_count": 1,
                    "is_episodic": True, "capture_redactions": 0}

        first = record_writer.write_live_record(
            session_record("a"), seq=1, tenant=tenant)
        assert first is not None and first.applied, (
            f"the first write was not applied: {first!r}")
        first.connection.close()      # RELEASE: parks the handle IDLE
        with record_writer._IDLE_CONNECTIONS_LOCK:
            parked = record_writer._IDLE_CONNECTIONS[
                record_writer._pool_key(dsn)][-1]

        # The peer hangs up while the handle sits parked — a pooler's idle
        # timeout, a failover, an operator restart. Server-side and real.
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(pg_terminate_backend(pid)) "
                "FROM pg_stat_activity WHERE application_name = %s "
                "AND state = 'idle' AND pid <> pg_backend_pid()", (leg,))
            killed = int(cur.fetchone()[0])
        assert killed >= 1, (
            "no idle backend of this leg was terminated, so nothing was parked "
            "and this leg measured nothing (DoD rule 1: an empty population is "
            "not a green measurement)")
        # ⚠️ THE KILL IS SERVER-SIDE AND THE EOF IS NOT: `pg_terminate_backend`
        # returns before the FIN reaches this client, and a probe run 1 ms later
        # would correctly see a socket that has not been told yet (measured:
        # the assertions below red without this wait). In the production case
        # worth fixing the peer went away seconds-to-minutes earlier, so the
        # wait is a TEST settling a race, not a property of the fix.
        #
        # ⛔ THIS WAIT MUST NOT CALL THE CODE UNDER TEST (fresh-context review,
        # P1). The first version waited on the module's own probe
        # — which DRAINS the socket with `poll()`, and psycopg2's `poll()` can
        # leave the handle reporting `closed=2 / transaction_status=4`. The
        # pre-fix arms of `_connection_is_reusable` then discard the corpse on
        # their own, so the leg PASSED with the fix removed (measured by the
        # reviewer: 1 passed on four consecutive runs) while claiming to be the
        # falsifier for that exact revert. `select` on the fd is the same
        # readiness fact with no side effect, so the mutant is measured against
        # the real predicate. It is `select.poll` rather than `select.select`
        # because the latter REFUSES an fd at or above `FD_SETSIZE` (1024): a
        # long-lived process would raise here, and the production probe would
        # have read "nothing pending" for every such handle (cycle-3 finding).
        poller = select.poll()
        poller.register(parked.fileno(), select.POLLIN)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if poller.poll(0):
                break
            time.sleep(0.02)
        else:
            pytest.fail(
                "this leg's socket never reported the peer as gone, so the kill "
                "did not reach the client and nothing was measured")
        # ⛔ AND THE LEG ASSERTS ITS OWN PREMISE: the death must be INVISIBLE to
        # the two fields the pre-fix predicate trusted, or a pre-fix tree would
        # discard the corpse for a reason that has nothing to do with this fix
        # and this leg would pass on it. An empty population is not a green
        # measurement (DoD rule 1) — a premise that is not true is not a test.
        assert parked.closed == 0 and parked.info.transaction_status == 0, (
            "this corpse is already visible to `closed`/`transaction_status` "
            f"({parked.closed}, {parked.info.transaction_status}), so a tree "
            "WITHOUT the socket probe would discard it anyway — this leg cannot "
            "discriminate on this database")

        second = record_writer.write_live_record(
            session_record("b"), seq=2, tenant=tenant)
        assert second is not None and second.applied, (
            "a parked handle whose backend died was handed to the door: the "
            f"record was REFUSED as {getattr(second, 'refusal', None)!r} instead "
            "of being written on a fresh connect")
        assert _count(conn, "session", tenant) == before + 2, (
            "the write after the kill did not land — a dead parked handle still "
            f"costs a record ({before} -> {_count(conn, 'session', tenant)})")
        assert dict(monitoring.record_write_failure_counts()) == failures_before, (
            "a dead parked handle was charged to `record_write_failures` — that "
            "counter names a record that did NOT land, and this one did")
    finally:
        conn.close()


def test_the_meter_reports_a_POSITIVE_figure_from_a_real_meter_rpc(tenant):
    """The parse chain, on a REAL function — the half §7b declines to answer.

    ⛔ WHAT WAS MISSING, stated so the gap is not re-opened (#12784 review P2).
    The savepoint's *attribution* claim is "the function still reported
    `rows: 1`", and it was pinned by two artifacts that both decline to call
    this module: §7b of
    `supabase/tests/20261114000001_per_org_postgres_bytes.sql` asserts on the
    RPC's own JSON (`m ->> 'rows'`) and never imports `postgres_bytes`, and
    `test_the_meter_call_lands_AFTER_the_insert_it_measures` indexes the
    source text. The only pin that asserted a positive byte figure,
    `test_the_seam_MEASURES_and_does_not_write_the_ledger`, feeds a CANNED
    `STORED_VECTOR` dict through a fake cursor — so it proves the seam plumbs a
    number, never that a real reply parses or that the real transaction
    attributes. MEASURED consequence of that hole: metering on a second/
    committed-state connection (the rejected alternative) yields
    `written_rows=0, written_bytes=0` with the row present in Postgres, and a
    `chunk_detail` type change in a later append-only migration would produce
    the same silent zero — with §7b and the order pin BOTH green.

    So this leg drives the real `journal_event_bytes_for_rows` through
    `measure_written_rows`, inside a caller-owned transaction (the shipped
    shape, so the savepoint arm is the one under test), and asserts the figure
    is POSITIVE — never merely present.

    Falsifier — the one that DISCRIMINATES, measured: break the attribution in
    the migration (add `AND false` to the `t.xmin::text = pg_current_xact_id()`
    predicate — the `journal_event` SELECT's last `WHERE` clause — of
    `20261114000001_per_org_postgres_bytes.sql`) and this reds at
    `measured.rows == 1` with `it attributed 0 row(s)` — the silent-zero shape
    the savepoint ordering exists to avoid. Returning the row from a row set
    instead of the jsonb value is the second arm: `parse_written_rows` refuses
    it.

    ⛔ THE OBVIOUS MUTANT IS NOT ONE, and it is named here because it reads like
    a falsifier and is not (#12784 review P2, measured). Pointing `ROWS_RPC` at
    a function that does not exist does NOT red this leg — it SKIPS it.
    `_ensure_metering_schema` builds its probe from that same constant
    (`to_regprocedure('public.{ROWS_RPC}(…)')`), so the renamed name is missing
    from the probe too, the apply then creates the REAL name, the closing probe
    still misses, and the leg skips on "this database cannot carry the byte
    meter" before `measured` is ever read. In CI that skip is a RED
    (`.github/scripts/record-postgres-leg-gate.py` fails the job on any skip), so
    the leg is not silently absent where it counts — but the mutant does not
    test what it looks like it tests, and a local run reads as green.
    """
    conn = _record_db()
    try:
        _ensure_record_schema(conn)
        _ensure_metering_schema(conn)
        _seed_tenant(conn, tenant)
        # The savepoint arm is `conn.autocommit == False` — the shape
        # `record_writer._default_connect` always hands the meter.
        conn.autocommit = False
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO public.journal_event "
                    "(org_id, graph_id, seq, event_type, payload) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (*tenant, 1, "SessionRecorded",
                     json.dumps({"id": "sess-meter-positive", "turn_count": 2})))
            measured = postgres_bytes.measure_written_rows(
                conn, org_id=tenant[0], graph_id=tenant[1], seqs=[1])
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        assert measured is not None, (
            "the meter returned None against a database that HAS the function "
            "and a row this transaction inserted — a metering fault must not "
            "be the answer here, or the positive half is unpinned again")
        assert measured.rows == 1, (
            "exactly one row was inserted by this transaction, so the meter "
            f"must attribute exactly one — it attributed {measured.rows} "
            f"row(s) / {measured.row_bytes}B. 0 is the silent-zero shape the "
            "savepoint ordering exists to avoid; >1 is the DOUBLE COUNT the "
            "migration header names as the trap that is LIVE, and "
            "`parse_written_rows` will not refuse it")
        assert measured.row_bytes > 0, (
            f"the meter reported a zero figure ({measured.row_bytes}B) for a "
            "row it did count — `parse_written_rows` read a real reply into 0, "
            "which the canned-dict pins cannot see")
    finally:
        conn.close()


def test_the_public_subject_door_writes_the_semantic_layers_subject_half(
        capture_sdk, monkeypatch, tenant):
    """#9893 — `subject` receives a row from the PUBLIC door, not a probe.

    The epic's acceptance names **Subjects** alongside Objects, and the semantic
    layer's Subject half had no end-to-end leg at all: the only end-to-end
    record test asserted `object`, and this file's capture lane emits no
    Subject-classified entity, so the half could not be covered from the
    capture leg (#9893 measured `subject | 0` after the whole file ran against
    a real `postgres:16`).

    This is the exact mirror of the `object` assertion above, and the mirror is
    the point: `assert subjects` FIRST and unconditionally, because without it
    `0 >= 0` is satisfiable by a door that journaled nothing — the pre-fix world
    reading as a pass. Then the row count must cover the records the journal
    actually carried.

    The FALSIFIER was observed red, and the SHAPE matters — three edits, three
    different reds. Only the FIRST is measured; the other two are derived from
    the code and are stated as such rather than claimed as runs:

    * MEASURED — replacing `RECORD_MUTATIONS["SubjectAdded"]` with a
      `NoRecordEffect` reds at the COUNT ("the record holds 0 Subject row(s)
      for the 1 SubjectAdded record(s)") — this is the form the PR recorded;
    * DERIVED — deleting the key alone reaches no assertion at all:
      `record_projection` asserts `set(RECORD_MUTATIONS) ==
      set(JOURNAL_EVENT_TYPES)` at import, so the whole module fails at
      COLLECTION. Only a two-edit deletion (both the dict and the type set)
      surfaces as `UnknownJournalRecordType` — counted as `plan_refused` since
      #11783 split the plan-build half out of `write_failed`, so it reds at the
      row-count assertions BELOW (`subjects`/`points`), NOT at the `write_failed`
      delta — reading that delta as the witness would be a check that cannot
      fire;
    * BY CONSTRUCTION — a producer that journals nothing leaves NO journal file
      (the SDK creates `event_log_path` lazily), so the `journal_path.exists()`
      guard reads that as an empty record list and `assert subjects` fires with
      `journal types: []`.

    None of the three skips. Recorded in the PR body.
    """
    conn = _record_db()
    try:
        _ensure_record_schema(conn)
        _seed_tenant(conn, tenant)
        # The WRITER connects as the app role, exactly as `_capture` does; the
        # superuser handle stays with the seeding/assertion connection.
        monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                           _app_role_dsn(os.environ[RECORD_DB_ENV]))
        sdk, journal_path = capture_sdk()
        before = dict(monitoring.record_write_failure_counts())
        with use_record_tenant(*tenant):
            created = sdk._create_subject("Acme Corp",
                                         subjectKind="organization")
        lost = (monitoring.record_write_failure_counts().get("write_failed", 0)
                - before.get("write_failed", 0))

        # The door returns a FLAT node (`_flat_entity_result`), so assert the
        # key the message names — a bare truthiness check would pass on a node
        # carrying no identity at all.
        assert created.get("id"), (
            f"the public subject door returned no id: {created!r}")
        assert lost == 0, (
            "the subject door's record write failed — `SubjectAdded` is a "
            "declared `NodeSnapshot` on `subject`, so the row must land")

        # The SDK creates the journal LAZILY, so a producer that journals
        # nothing leaves no file at all; read that as an empty record list so
        # the non-vacuity guard below is the thing that fires with a readable
        # diagnostic, instead of `_journal_records` raising FileNotFoundError.
        records = (_journal_records(journal_path)
                   if journal_path.exists() else [])
        subjects = [r for r in records if r.get("type") == "SubjectAdded"]
        assert subjects, (
            "the public subject door emitted no SubjectAdded record, so the "
            f"semantic-layer Subject claim would be vacuous — journal types: "
            f"{sorted({r.get('type') for r in records})}")
        rows = _count(conn, "subject", tenant)
        assert rows >= len(subjects), (
            f"the record holds {rows} Subject row(s) for the "
            f"{len(subjects)} SubjectAdded record(s) the journal carried")
    finally:
        conn.close()


def test_a_merge_through_its_producer_leaves_the_losers_out_of_the_record(
        monkeypatch, tenant, tmp_path):
    """#9892 — `PointsMerged` projects, and the record stops resurrecting a merge.

    The merge had exactly ONE producer (`tortoise/api.py::merge_points`), which
    emits no `op`, while the registry declared the type as an `OpDispatch`
    refusal keyed on `op: "merge"`. So on the live door the refusal never
    fired for the real payload: the write failed generically, counted
    `write_failed`, and left BOTH Points in `public.point` — a record-sourced
    rebuild then resurrected the merged-away Point AND its edges (measured:
    the record view held 3 points / 4 relations against the journal replay's
    2 / 2).

    Three claims, and the last one is the one that made the defect durable:
    the merge's own `journal_event` POSITION row lands too, so a later replay
    can see the record was consumed.
    """
    from tortoise.api import EventAPI, provenance
    from tortoise.log import EventLog

    conn = _record_db()
    try:
        _ensure_record_schema(conn)
        _seed_tenant(conn, tenant)
        monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                           _app_role_dsn(os.environ[RECORD_DB_ENV]))
        log_path = tmp_path / "merge-journal.jsonl"
        api = EventAPI(EventLog(str(log_path)), initiated_by="extractor",
                       agent_id="merge-leg")
        prov = provenance("doc.txt", [0, 10], "quote", extracted_by="leg@0")

        before = dict(monitoring.record_write_failure_counts())
        with use_record_tenant(*tenant):
            keep = api.add_point("the first claim", prov)
            loser = api.add_point("the second claim", prov)
            api.add_operator("IMPL", [loser, keep], prov)
            api.merge_points(keep_id=keep, merge_ids=[loser])
        lost = (monitoring.record_write_failure_counts().get("write_failed", 0)
                - before.get("write_failed", 0))

        assert lost == 0, (
            "the merge's record write failed — `PointsMerged` is declared to "
            "project (one delete per `merge_ids` entry), so a failure here is "
            "the refusal coming back")
        with conn.cursor() as cur:
            cur.execute(
                "SELECT node_key FROM public.point WHERE org_id=%s "
                "AND graph_id=%s", tenant)
            keys = {row[0] for row in cur.fetchall()}
            cur.execute(
                "SELECT count(*) FROM public.relation WHERE org_id=%s "
                "AND graph_id=%s AND (src_key=%s OR tgt_key=%s)",
                (*tenant, loser, loser))
            loser_edges = int(cur.fetchone()[0])
            cur.execute(
                "SELECT count(*) FROM public.journal_event WHERE org_id=%s "
                "AND graph_id=%s AND event_type='PointsMerged'", tenant)
            merge_positions = int(cur.fetchone()[0])
        assert keep in keys, "the survivor's row must stay"
        assert loser not in keys, (
            "the merged-away Point is still in the record — a record-sourced "
            "rebuild would resurrect it")
        assert loser_edges == 0, (
            f"{loser_edges} relation row(s) still name the merged-away Point; "
            "the graph's `DETACH DELETE` drops them, so the record's cascade "
            "must too")
        assert merge_positions == 1, (
            "the merge consumed no `journal_event` position row — a replay "
            "could not even see that the record was consumed")
    finally:
        conn.close()


# ════════════════════════════════════════════════════════════════════════════
# 9. The TENANT on the REST/hosted lane — carried by value, resolved once
# ════════════════════════════════════════════════════════════════════════════
#
# #9188's remaining half. The MCP lane installs the record's tenant as an
# ambient `use_record_tenant` scope around `call_next` (#9192), which works
# because its auth is middleware. The hosted REST lane's auth is a plain FastAPI
# dependency TODAY (a `yield`-dependency could hold a scope; none does), so no
# `with` exists to enter, and the tenant is resolved inside `_data_sdk` — which
# the capture path submits to `_graph_offload`, so a scope entered there dies
# with the context copy — and setting it loop-side would mean setting it WITH NO
# EXIT (one unreleased value inherited by every detached task and every other
# write door in that context). So that lane carries the tenant BY VALUE on the
# SDK that performs the write. Confinement is the reason, NOT propagation: a
# contextvar set on the loop IS copied into `asyncio.to_thread` and
# `_graph_offload` (measured).
#
# Until this half landed, EVERY armed write on that lane was refused
# `no_tenant` — including a graph-bound key whose `graph_id` is a valid
# `public.graphs` id, i.e. the request had told us the tenant and the record
# refused to hear it.


def test_the_record_tenant_is_resolved_from_the_credential_once():
    """One declaration of "which `(org, graph)` is a record tenant".

    Both lanes call `record_writer.record_tenant_for`; this pins its answers,
    including the two shapes it must REFUSE rather than guess. A third
    resolution written into either lane is how one request's rows end up filed
    under a different graph than the one its data went to.
    """
    bound = {"org_id": "org-a", "graph_id": "g_control_plane_row", "tier": "team"}
    assert record_writer.record_tenant_for(bound, control_plane_ids=True) == (
        "org-a", "g_control_plane_row")

    # The SELF-HOST registry lane: `graph_id` is a Falkor `:Graph` node id, and
    # registry graphs have no `public.graphs` row, so the record's FK cannot
    # take it. Naming it would turn a recording deployment into `write_failed`
    # on every write with a cause nobody could attribute (#9192).
    assert record_writer.record_tenant_for(bound, control_plane_ids=False) is None

    # An org-wide key / session auth names no graph. The DEFAULT graph need not
    # have a `public.graphs` row (it is derived from `organizations.graph_name`),
    # so "the default" is a control-plane decision — never a constant invented
    # here. Refused, counted `no_tenant`, replay-healable: the fail-closed side.
    for no_graph in ({"org_id": "org-a"}, {"org_id": "org-a", "graph_id": None},
                     {"org_id": "org-a", "graph_id": ""}):
        assert record_writer.record_tenant_for(
            no_graph, control_plane_ids=True) is None, no_graph

    # A half-configured credential is not a tenant, and a non-dict (an
    # anonymous request's `{"org_id": None}` shape, or `None` itself) is not
    # either — no exceptions, no completion by guesswork.
    for bad in ({"graph_id": "g_x"}, {"org_id": "", "graph_id": "g_x"},
                {"org_id": "org-a", "graph_id": 7}, None, "org-a"):
        assert record_writer.record_tenant_for(
            bad, control_plane_ids=True) is None, bad


def test_both_tenant_lanes_agree_because_there_is_one_declaration():
    """The MCP scope and the REST carrier must not answer differently.

    `mcp_auth._record_tenant_scope` wraps `record_tenant_for`; a lane that
    re-derived the pair (or re-implemented the control-plane id-space rule)
    would sail through its own tests and silently file the same request's rows
    under a different tenant on the other transport.
    """
    from tortoise import mcp_auth

    for org, control_plane in (
            ({"org_id": "org-a", "graph_id": "g_row"}, True),
            ({"org_id": "org-a", "graph_id": "g_hex"}, False),
            ({"org_id": "org-a"}, True),
            ({}, True)):
        expected = record_writer.record_tenant_for(
            org, control_plane_ids=control_plane)
        with mcp_auth._record_tenant_scope(org, control_plane_ids=control_plane):
            assert record_writer.current_record_tenant() == expected, (
                org, control_plane)


def test_the_rest_data_lane_binds_the_resolved_tenant_onto_its_sdk(monkeypatch):
    """`_data_sdk` is the data-plane tenancy resolver every REST data route uses.

    So it is the one place the REST lane can hand the record a tenant, and it
    must do it from the SAME credential dict that chose the graph — otherwise
    the record and the graph disagree. Measured through the public seam it
    calls: the returned SDK carries the pair for a graph-bound key AND for an
    org-wide one whose control plane named its default row, and carries NOTHING
    for the shapes that must stay refused.

    ⚠️ NOT covered here, and deliberately: the onboarding/starter seed runners
    open the org's DEFAULT graph by construction (`_make_sdk(namespace=org_id)`,
    not this resolver). Binding them to a graph-bound key's id would file their
    rows under a graph they never wrote; they name the default-graph tenant at
    their OWN construction site since #10047, through this same
    `record_tenant_for` answer (`hosted_api._bind_default_graph_record_tenant`),
    and `tests/test_10047_record_every_lane.py` proves it per lane.
    """
    from tortoise import hosted_api, supabase_control

    bound: list[tuple[str, str]] = []

    class _FakeSDK:
        def _bind_record_tenant(self, org_id, graph_id):
            bound.append((org_id, graph_id))

    monkeypatch.setattr(hosted_api, "_make_sdk", lambda **kw: _FakeSDK())
    monkeypatch.setattr(hosted_api, "_assert_graph_owned",
                        lambda org, gid, ns: None)

    graph_bound = {"org_id": "org-a", "graph_id": "g_row",
                   "graph_namespace": "org_org-a_g_row"}
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    hosted_api._data_sdk(dict(graph_bound))
    assert bound == [("org-a", "g_row")], bound

    # Org-wide API KEY (`tt_`/`tk_`): `resolve_api_key` puts the org's ACTIVE
    # `kind='default'` row id on the credential as `default_graph_id`, so this
    # resolver DOES name the tenant. Pinned rather than described: a regression
    # that dropped the field would otherwise leave the write refused and look
    # exactly like the documented deferral below.
    hosted_api._data_sdk({"org_id": "org-a", "graph_id": None,
                          "default_graph_id": "g_default"})
    assert bound == [("org-a", "g_row"), ("org-a", "g_default")], bound

    # A credential that carries NO such field stays refused. Since #10046 the
    # RESOLVERS stamp it for every class (session/JWT and OAuth too), so a
    # dict without it is a credential whose org had no nameable default row —
    # the fail-closed direction, not a class left unwired.
    hosted_api._data_sdk({"org_id": "org-a"})
    assert bound == [("org-a", "g_row"), ("org-a", "g_default")], (
        f"a field-less request bound a tenant nobody named: {bound}")

    # The self-host registry lane's ids are not `public.graphs` ids.
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: False)
    hosted_api._data_sdk({"org_id": "org-a", "graph_id": "g_hex",
                          "graph_namespace": "org_org-a_g_hex"})
    assert bound == [("org-a", "g_row"), ("org-a", "g_default")], (
        f"a registry `g_<hex>` id was bound as a record tenant: {bound}")


def test_the_live_door_files_the_sdks_carried_tenant(capture_sdk, monkeypatch):
    """The load-bearing leg: the carried tenant reaches `write_records`.

    DB-free and executed, because the Postgres legs SKIP without
    `TEST_RECORD_DSN` and no CI job arms it. It drives the REAL chokepoint
    (`_write_record_projection`) with a faked `write_records`, so dropping the
    `tenant=` hop — or the SDK dropping it before the seam — fails here with
    `no_tenant` and no call at all, which is exactly the defect (an armed REST
    write refused while the credential had named its graph).
    """
    seen: list[dict] = []

    def _fake_write_records(records, **kwargs):
        seen.append(kwargs)
        return record_writer.RecordWrite(
            outcome=record_writer.RecordWriteOutcome.APPLIED,
            events=len(records), statements=1,
            first_seq=kwargs["first_seq"], last_seq=kwargs["first_seq"],
            connection=None)

    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record:record@127.0.0.1:1/record")
    monkeypatch.setattr(record_writer, "write_records", _fake_write_records)
    monkeypatch.setattr(record_writer, "_default_connect", lambda dsn: pytest.fail(
        "write_records was faked; the seam must not open a real connection"))

    sdk, _journal = capture_sdk()
    # The chokepoint reads `durable` off the SDK's log; without a REAL journal
    # the seam declines the record earlier (`no_durable_journal`) and this leg
    # would be measuring the wrong refusal.
    assert sdk._get_event_log() is not None, "the fixture configures a journal"
    record = {"type": "PointAdded", "id": "p1", "payload": {}}

    # No carried tenant, no scope, no env pair ⇒ refused `no_tenant`, and the
    # seam never reaches the fold. This is the PRE-FIX behaviour of the REST
    # lane on EVERY request, so the leg below cannot pass vacuously.
    failures_before = dict(monitoring.record_write_failure_counts())
    sdk._write_record_projection(record, seq=1)
    assert seen == [], (
        "an armed write with NO tenant reached the fold — a row was filed "
        "under a tenant nobody named")
    assert dict(monitoring.record_write_failure_counts()).get(
        "no_tenant", 0) > failures_before.get("no_tenant", 0)

    # Now the carrier: the same SDK, bound the way `_data_sdk` binds it.
    sdk._bind_record_tenant("org-rest", "g_rest_row")
    sdk._write_record_projection(record, seq=1)
    assert len(seen) == 1, f"the carried tenant did not reach the seam: {seen}"
    assert (seen[0]["org_id"], seen[0]["graph_id"]) == ("org-rest", "g_rest_row")

    # And a CARRIED tenant outranks ambient state, so a lane that off-loads its
    # writes cannot have some other request's scope applied to its record.
    with use_record_tenant("org-other", "g_other_row"):
        sdk._write_record_projection(record, seq=2)
    assert (seen[1]["org_id"], seen[1]["graph_id"]) == ("org-rest", "g_rest_row"), (
        f"ambient state overrode the tenant carried by this SDK: {seen}")


def test_binding_a_record_tenant_refuses_an_unnamed_half():
    """A half pair must fail at the bind, not be discovered a drained record later."""
    sdk = TortoiseSDK.__new__(TortoiseSDK)  # no graph: the bind is pure state
    for bad in (("org-a", ""), ("", "g_row"), (None, "g_row"), ("org-a", None)):
        with pytest.raises(ValueError):
            sdk._bind_record_tenant(*bad)


def test_the_seam_refuses_a_malformed_carried_tenant(monkeypatch):
    """The carrier is the seam's ONLY injection point — it must not be its weakest.

    `use_record_tenant` and `SDK._bind_record_tenant` both refuse a half pair,
    so a `tenant=` that unpacked `("", "")` (or a bare string, or a 1-tuple)
    straight into `write_records` would be the one door through which a row
    lands under a tenant nobody named, with no error at any layer (#9188
    review F4). Refused with the same `no_tenant` count as no tenant at all.
    """
    calls: list[dict] = []

    def _must_not_write(records, **kwargs):
        calls.append(kwargs)
        raise AssertionError(f"a malformed carried tenant reached the fold: {kwargs}")

    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record:record@127.0.0.1:1/record")
    monkeypatch.setattr(record_writer, "write_records", _must_not_write)

    before = dict(monitoring.record_write_failure_counts()).get("no_tenant", 0)
    malformed = (("", ""), ("org-a", ""), ("", "g_row"), ("org-a",),
                 ("org-a", "g_row", "extra"), ("org-a", None), "org-a", 7)
    for bad in malformed:
        _refused = record_writer.write_live_record(
            {"type": "PointAdded", "id": "p1"}, seq=1, tenant=bad)
        assert _refused is not None and _refused.applied is False, (_refused, bad)
        # The token names WHICH tenant silence it was (#10000 review): a CARRIED
        # pair that was malformed is `no_tenant_carried`, told apart from
        # `no_tenant` (a tenant nobody named) so the WARNING can say which. Both
        # are counted on the SAME `no_tenant` counter — the metric gained no
        # term, which the `after - before` assertion below still pins.
        assert _refused.refusal == "no_tenant_carried", (_refused, bad)
    assert calls == [], calls
    after = dict(monitoring.record_write_failure_counts()).get("no_tenant", 0)
    assert after - before == len(malformed), (
        f"a malformed carried tenant was not counted as a refusal: {before} → {after}")


def test_a_refused_live_write_is_visible_to_its_caller(monkeypatch):
    """#8447: a REFUSAL must not return the value an UNARMED deployment returns.

    The measured instance (issue #8447, 2026-10-26): an org-wide credential
    carries `graph_id = NULL`, `record_tenant()` resolves to `None`, the door
    counted `no_tenant` and returned `None` — which is ALSO this door's spelling
    for "not armed, nothing attempted, off by policy". Zero rows written, zero
    connections opened, and the producer holding the `None` could not tell that
    from a healthy unarmed deployment: the failure lived only in
    `monitoring.metrics()["record_write_failures"]`, which the producer does not
    read.

    This is the counterfactual's guard, not its repair: what is written is
    unchanged (`write_records` is never called), and only the REPORT changes.

    Mutation: `return None` for the `no_tenant` arm — every assertion below
    reddens, and the door goes back to answering a refusal with the unarmed
    value.
    """
    for env in (record_writer.RECORD_ORG_ENV, record_writer.RECORD_GRAPH_ENV,
                record_writer.RECORD_SINGLE_TENANT_ENV):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv(record_writer.RECORD_DSN_ENV,
                       "postgresql://record:record@127.0.0.1:1/record")
    monkeypatch.setattr(record_writer, "write_records", lambda *a, **k: pytest.fail(
        "a refused tenant reached the seam"))
    monkeypatch.setattr(record_writer, "_default_connect", lambda dsn: pytest.fail(
        "a refused tenant opened a socket"))

    before = dict(monitoring.record_write_failure_counts()).get("no_tenant", 0)
    write = record_writer.write_live_record({"type": "PointAdded", "id": "p1"})
    after = dict(monitoring.record_write_failure_counts()).get("no_tenant", 0)

    assert write is not None, (
        "the refusal returned None — the SAME value an unarmed deployment "
        "returns, so the caller cannot tell 'refused, nothing stored' from "
        "'off by policy' (#8447)")
    assert write.applied is False, f"a refused write reported itself applied: {write}"
    assert write.outcome is record_writer.RecordWriteOutcome.REFUSED, write
    # ...and WHY, in the counter's own vocabulary — one word list, not two.
    assert write.refusal == "no_tenant", write
    assert after == before + 1, (
        f"the refusal left the metric behind: no_tenant {before} -> {after}")

    # The other half of the contract: an UNARMED deployment still answers `None`
    # (nothing was attempted — byte-identical to the pre-record deployment), so
    # the value keeps exactly one meaning on this door rather than gaining a
    # second one by accident.
    monkeypatch.delenv(record_writer.RECORD_DSN_ENV, raising=False)
    assert record_writer.write_live_record({"type": "PointAdded"}) is None


def test_a_malformed_dsn_is_reported_by_the_live_door(monkeypatch):
    """#8447: the `malformed_dsn` arm REPORTS the refusal too, and carries the
    caller's own position instead of rewinding the watermark.

    The gap this closes is a REAL one, not a symmetry argument: the armed-
    but-malformed shape is the first thing an operator hits when arming, and
    before this the live door answered it with the SAME `None` an unarmed
    deployment returns. The sibling test at
    `test_a_malformed_dsn_on_the_journal_less_lane_is_counted` cannot pin this
    arm: it goes through `sdk.capture_session` on the journal-less lane, whose
    seam call never reaches `write_live_record`.

    Mutation: `return None` on this arm — the first assertion reddens. Drop the
    `seq` carry in `_refused` — the watermark assertion reddens with (1, 0), a
    rewind from position 7.
    """
    monkeypatch.setenv(record_writer.RECORD_DSN_ENV, "mysql://not-postgres/nope")
    monkeypatch.setattr(record_writer, "write_records", lambda *a, **k: pytest.fail(
        "a malformed DSN reached the seam"))
    monkeypatch.setattr(record_writer, "_default_connect", lambda dsn: pytest.fail(
        "a malformed DSN opened a socket"))

    before = dict(monitoring.record_write_failure_counts()).get("malformed_dsn", 0)
    write = record_writer.write_live_record(
        {"type": "PointAdded", "id": "p1"}, seq=7)
    after = dict(monitoring.record_write_failure_counts()).get("malformed_dsn", 0)

    assert write is not None, (
        "the malformed-DSN refusal returned None — the SAME value an unarmed "
        "deployment returns (#8447)")
    assert write.outcome is record_writer.RecordWriteOutcome.REFUSED, write
    assert write.refusal == "malformed_dsn", write
    # ARMED and not reached: the degraded term, never the healthy one.
    assert write.status == "degraded", write.status
    assert (write.first_seq, write.last_seq) == (7, 6), (
        "a refusal must report the caller's own position (last_seq == seq - 1, "
        f"this class's 'nothing consumed' spelling) — got {write.first_seq}/"
        f"{write.last_seq}, so a consumer applying last_seq + 1 rewinds to 1")
    assert after == before + 1, (
        f"the refusal left the metric behind: malformed_dsn {before} -> {after}")


def test_the_dream_drain_carries_the_enqueueing_requests_tenant(monkeypatch):
    """The REST lane's SECOND writer: the dream drain, which opens its own SDK.

    `_enqueue_dream` is called by the point-write handler with the request's
    resolved graph, and the drain (`_open_sdk`) opens that graph by NAME — a
    namespace is not a tenant, so without the carry every record the pass emits
    (`ConfidenceChanged`) is refused `no_tenant` on the very graph whose
    credential named it, while the request's own writes are filed correctly.
    Measured as review finding N1; this pins both halves: the enqueue records
    the answer against its key, and the drain's SDK receives it.
    """
    from tortoise import hosted_api

    class _FakeSDK:
        def __init__(self):
            self.bound: list[tuple[str, str]] = []

        def _bind_record_tenant(self, org_id, graph_id):
            self.bound.append((org_id, graph_id))

    graph_ns = "org_org-a_g_dream"
    key = hosted_api._dream_key("org-a", graph_ns)
    default_key = hosted_api._dream_key("org-a", None)

    async def _drive() -> None:
        try:
            hosted_api._enqueue_dream("org-a", ["root-1"],
                                     graph_namespace=graph_ns,
                                     record_tenant=("org-a", "g_dream"))
            assert hosted_api._DREAM_RECORD_TENANTS.get(key) == (
                "org-a", "g_dream")

            sdk = _FakeSDK()
            hosted_api._bind_dream_record_tenant(sdk, key)
            assert sdk.bound == [("org-a", "g_dream")], sdk.bound

            # …AND that the drain actually calls it. The helper passing on its
            # own is worth nothing if `_open_sdk` never asks: this is the wire
            # between the enqueue's answer and the SDK that emits the records.
            import inspect
            assert "_bind_dream_record_tenant(sdk, key)" in inspect.getsource(
                hosted_api._dream_worker), (
                "the dream drain opens an SDK that never receives the tenant "
                "the enqueueing request named — every pass-emitted record is "
                "refused `no_tenant` on an armed lane (review finding N1)")

            # An org-wide/session enqueue names NO graph, so nothing is carried
            # and the drain's writes stay refused `no_tenant` (the default-graph
            # decision — never a guess).
            hosted_api._enqueue_dream("org-a", ["root-2"], record_tenant=None)
            assert default_key not in hosted_api._DREAM_RECORD_TENANTS
            default_sdk = _FakeSDK()
            hosted_api._bind_dream_record_tenant(default_sdk, default_key)
            assert default_sdk.bound == [], default_sdk.bound
        finally:
            for k in (key, default_key):
                hosted_api._DREAM_QUEUES.pop(k, None)
                hosted_api._DREAM_RECORD_TENANTS.pop(k, None)
                hosted_api._DREAM_DRAIN_GRAPHS.pop(k, None)
                task = hosted_api._DREAM_TASKS.pop(k, None)
                if task is not None:
                    task.cancel()

    asyncio.run(_drive())


def test_the_dream_drain_opens_the_graph_the_enqueue_resolved(monkeypatch):
    """#10452 review P2: the drain's GRAPH and its TENANT come from one instant.

    The tenant was captured at ENQUEUE time (the request's credential) while the
    graph was resolved at DRAIN time — `_open_sdk` called `_org_sdk(org_id)`,
    i.e. read `organizations.graph_name` again. A `promote_default_graph`
    committing in that window made the pass write its nodes into the PROMOTED
    graph while `_bind_dream_record_tenant` filed every record it emitted under
    the DEMOTED one: the `derived != measured` split #10025 exists to remove,
    and a direct contradiction of the promise `promote_graph` publishes — "an
    in-flight capture … including the dream drain it enqueues … finishes against
    the graph it started on".

    FAIL-ON: with the graph resolved at drain time (the pre-fix shape) `opened`
    records the RE-READ (`_org_sdk`) instead of the enqueue's own answer, i.e.
    the pass runs against whatever the control plane says NOW.
    """
    from tortoise import hosted_api

    opened: list[tuple[str, str | None]] = []
    bound: list[tuple[str, str]] = []

    class _FakeSDK:
        def _mark_dirty(self, roots):
            self.roots = roots

        def _dream(self, **kw):
            self.dreamed = kw

        def _bind_record_tenant(self, org_id, graph_id):
            bound.append((org_id, graph_id))

        def close(self):
            pass

    def _from_name(org_id, moved):
        opened.append(("carried", moved))
        return _FakeSDK()

    def _org_sdk(org_id, **kw):
        opened.append(("drain_time_read", None))
        return _FakeSDK()

    monkeypatch.setattr(hosted_api, "_org_sdk_from_name", _from_name)
    monkeypatch.setattr(hosted_api, "_org_sdk", _org_sdk)
    monkeypatch.setattr(hosted_api, "_make_sdk", lambda **kw: _FakeSDK())

    async def _pool(fn, factory):
        return fn(factory())

    monkeypatch.setattr(hosted_api, "_run_dream_on_pool", _pool)

    dispatched: list[tuple] = []

    async def _webhooks(org_id, gns=None, **kw):
        dispatched.append((org_id, gns, kw.get("record_tenant")))
        return None

    monkeypatch.setattr(hosted_api, "_dispatch_webhooks", _webhooks)

    # The graph the enqueueing request's own credential resolved, i.e. what
    # `_data_sdk` opened for the write that enqueued these roots.
    promoted = "org_org-a_g_promoted"
    default_key = hosted_api._dream_key("org-a", promoted)
    bare_key = hosted_api._dream_key("org-a", None)

    async def _drive() -> None:
        try:
            hosted_api._enqueue_dream("org-a", ["root-1"],
                                     record_tenant=("org-a", "g_promoted"),
                                     default_graph_name=promoted)
            # Take the queue away from the task `_enqueue_dream` just spawned
            # and drive the worker directly, so the assertions see ONE pass.
            task = hosted_api._DREAM_TASKS.pop(default_key, None)
            if task is not None:
                task.cancel()
            assert hosted_api._DREAM_DRAIN_GRAPHS[default_key] == promoted

            await hosted_api._dream_worker("org-a", default_key)
            assert opened == [("carried", promoted)], (
                "the drain re-resolved the org's default instead of opening the "
                "graph the enqueueing request resolved — a promotion in that "
                "window splits the pass's nodes from its records: "
                f"{opened!r}")
            assert bound == [("org-a", "g_promoted")], bound
            # ⛔ THE DISPATCH LEG KEEPS THE PAIR TOGETHER TOO (#13094 review P2).
            # It used to pass `gns` alone, which is None for an org-wide key, so
            # the dispatcher re-resolved the org's default graph LIVE while the
            # tenant came from enqueue time: a promotion in that window would read
            # the PROMOTED graph's subscriptions and the DEMOTED graph's record
            # rows, and advance the wrong cursors with the wrong `seq`s.
            assert dispatched == [("org-a", promoted, ("org-a", "g_promoted"))], (
                "the dispatch re-resolved the graph instead of using the one the "
                f"drain opened: {dispatched!r}")

            # Even without a record tenant the historical graph must
            # stay pinned, while record writes still fail closed.
            opened.clear()
            bound.clear()
            dispatched.clear()
            assert bare_key != default_key
            hosted_api._enqueue_dream("org-a", ["root-2"], record_tenant=None)
            task = hosted_api._DREAM_TASKS.pop(bare_key, None)
            if task is not None:
                task.cancel()
            assert hosted_api._DREAM_DRAIN_GRAPHS[bare_key] == "org_org-a"
            await hosted_api._dream_worker("org-a", bare_key)
            assert opened == [("carried", "org_org-a")], opened
            assert bound == [], bound
        finally:
            for k in (default_key, bare_key):
                hosted_api._DREAM_QUEUES.pop(k, None)
                hosted_api._DREAM_RECORD_TENANTS.pop(k, None)
                hosted_api._DREAM_DRAIN_GRAPHS.pop(k, None)
                item = hosted_api._DREAM_TASKS.pop(k, None)
                if item is not None:
                    item.cancel()

    asyncio.run(_drive())

# ── #9602 review P2-2: a container migrated by an OLDER tree gets narrowed ────
#
# `_ensure_record_schema` decides "already migrated" from `public.journal_event`
# alone. That is the right question for the CREATE TABLE files and the WRONG one
# for a column narrowing: a container first migrated by a pre-#9264 tree has
# `journal_event` AND `session.capture_redactions jsonb`, so the shortcut would
# return without narrowing it. These cases pin both halves of the branch — and
# their closure (#9800 review P2) — without a Postgres; the DB leg further down
# is the one that actually EXECUTES the re-apply, against a container whose
# `session_narrative` is gone.


def _strip_sql_comments(text: str) -> str:
    r"""The STATEMENTS of a migration file, with its prose removed.

    These files are ~70% prose *about* their own SQL (the tenancy migration
    explains at length why it does NOT grant `DELETE` on `journal_event`), so a
    substring assertion over the raw text can be satisfied — or reddened — by a
    comment. The guards below are about what will be EXECUTED.

    A scanner, not a line filter, because every comment FORM is a way in: `--`
    alone leaves `/* … */` and a trailing `-- …` after a statement intact, and
    the derivation below feeds a DROP list — so a comment naming a table would
    become a phantom relation and red the required zero-skip Postgres job on an
    honest diff (#9800 review of d05243806, P3). What it tells apart:

    * `-- …` to end of line, and `/* … */` with DEPTH (Postgres nests block
      comments, so closing at the first `*/` would let
      `/* a /* b */ CREATE TABLE public.phantom (…); */` leak a phantom —
      measured, #9800 review of 0356d5d25, P3);
    * `'…'` literals with ``''`` escapes, and `E'…'` escape strings where `\`
      quotes the next character (mis-ending one of those lets the `--` that
      follows eat real SQL, which SHORTENS what the assertions read);
    * `"…"` quoted identifiers — a `--` inside one is part of the name;
    * `$tag$ … $tag$` bodies, which are RECURSED into rather than kept opaque: a
      `DO $$ … $$` body is PL/pgSQL, where `--` and `/* */` are comments too.
      The recursion still preserves a quoted `EXECUTE 'CREATE TABLE public.x'`
      — a table that really exists, so matching it is correct over-derivation,
      not a phantom.
    """
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        if text.startswith("--", i):
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif text.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            i = j
        elif text[i] == '"':
            j = i + 1
            while j < n:
                if text[j] == '"':
                    if j + 1 < n and text[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(text[i:j])
            i = j
        elif text[i] == "'" or (text[i] in "eE" and i + 1 < n
                                 and text[i + 1] == "'"):
            escape = text[i] in "eE"
            if escape:
                out.append(text[i])
                i += 1
            j = i + 1
            while j < n:
                if escape and text[j] == "\\":
                    j += 2
                    continue
                if text[j] == "'":
                    if j + 1 < n and text[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(text[i:j])
            i = j
        elif text[i] == "$" and (m := re.match(r"\$[A-Za-z_]*\$", text[i:])):
            tag = m.group(0)
            end = text.find(tag, i + len(tag))
            if end < 0:                     # unterminated: keep the rest as-is
                out.append(text[i:])
                i = n
            else:
                out.append(tag + _strip_sql_comments(text[i + len(tag):end]) + tag)
                i = end + len(tag)
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _journal_event_privileges(sql: str) -> set[str]:
    """The privileges GRANTed on `journal_event` to `tortoise_record_app`.

    A SET rather than a substring, because the substring form under-reads what
    it claims: `GRANT ALL ON public.journal_event` grants UPDATE and DELETE
    while `"DELETE ON public.journal_event" not in sql` passes it, and
    `GRANT UPDATE ON public.journal_event` passes it too.

    The grammar the spellings vary over is handled explicitly — the optional
    `TABLE` keyword (`GRANT … ON TABLE public.x`), the optional schema, a quoted
    `"journal_event"`, and a multi-word privilege (`ALL PRIVILEGES`) — and the
    GRANTEE is matched, not just the target: without that, re-pointing the grant
    at `authenticated` would keep the set at SELECT+INSERT while the role this
    guard exists for lost its grant (#9800 review of 0356d5d25, P3).

    The authoritative check is `has_table_privilege('tortoise_record_app',
    'public.journal_event', …)` in the Postgres leg below; this is the DB-free
    half, and it deliberately reads only this one relation.
    """
    granted: set[str] = set()
    for privileges, grantees in re.findall(
            r"GRANT\s+([A-Za-z][A-Za-z,\s]*?)\s+ON\s+(?:TABLE\s+)?"
            r"(?:public\s*\.\s*)?\"?journal_event\"?\s+TO\s+([^;]+);",
            sql, re.IGNORECASE):
        if "tortoise_record_app" not in grantees:
            continue
        granted |= {word.strip().upper()
                    for word in privileges.split(",") if word.strip()}
    return granted


def test_the_sql_stripper_reads_sql_not_prose():
    """The strip is a scanner, so pin each form it has to tell apart.

    It guards a DROP list and three substring assertions, so both directions are
    a defect: an unstripped comment can invent a table (false red on the
    required Postgres job) and an over-eager strip can weaken a guard to nothing.
    Each form below is one a reviewer MEASURED against the previous version
    (#9800 review of 0356d5d25, P3) — nested block comments leaked a phantom;
    a quoted identifier and an `E'…'` string over-stripped real SQL.
    """
    kept = _strip_sql_comments(
        "CREATE TABLE public.real_one (\n"      # plain SQL
        "    -- CREATE TABLE public.line_comment\n"   # full-line `--`
        ");  -- CREATE TABLE public.trailing\n"    # trailing `--`
        "/* CREATE TABLE public.block */\n"        # `/* */`
        # Postgres NESTS block comments: this whole span is one comment.
        "/* outer /* inner */ CREATE TABLE public.nested (id int); */\n"
        "SELECT 'a -- not a comment', 'it''s /* fine */';\n"  # literals
        # A `--` inside a QUOTED IDENTIFIER is part of the name, not a comment.
        'ALTER TABLE public.real_one RENAME COLUMN a TO "weird--name";\n'
        # An `E'…'` string: the backslash-escaped quote does not end it, so the
        # `--` after the statement is a comment and `after_estring` is prose.
        "SELECT E'it\\'s', 1;  -- CREATE TABLE public.after_estring\n"
        "DO $$ BEGIN -- CREATE TABLE public.in_body\n END $$;\n")
    assert "CREATE TABLE public.real_one" in kept, "real SQL must survive"
    for phantom in ("line_comment", "trailing", "block", "nested",
                    "after_estring", "in_body"):
        assert phantom not in kept, (
            f"`{phantom}` is comment prose; a name it carries would enter the "
            "DB leg's DROP list as a relation nothing creates")
    assert "ALTER TABLE public.real_one RENAME COLUMN a TO \"weird--name\"" in kept, (
        "a `--` inside a quoted identifier is part of the NAME; truncating it "
        "leaves a half statement whose assertion reads nothing")
    assert "'a -- not a comment'" in kept, (
        "`--` inside a single-quoted literal is DATA, and stripping it would "
        "truncate a statement whose assertion depends on it")
    assert "'it''s /* fine */'" in kept, "a `/*` inside a literal is data too"
    assert "E'it\\'s', 1;" in kept, (
        "an `E'…'` string ends at its UNESCAPED quote; ending it early lets the "
        "following `--` eat real SQL")


def test_the_journal_event_privilege_pin_is_a_set():
    """The privilege pin must catch what the old substring assertion missed.

    `assert "DELETE ON public.journal_event" not in executed` was reported
    (#9800 reviews 3 and 5, P3) as checking less than its message: `GRANT ALL`
    and `GRANT UPDATE` both hand the boundary role the rewrite/erase path and
    both contain no such substring. This pins the discrimination itself, so
    narrowing the guard back to a substring is a red rather than a rewrite of
    the same blind spot.
    """
    append_only = ("GRANT SELECT, INSERT ON public.journal_event  "
                   "TO tortoise_record_app;")
    assert _journal_event_privileges(append_only) == {"SELECT", "INSERT"}

    for escape in ("GRANT ALL ON public.journal_event TO tortoise_record_app;",
                   "GRANT UPDATE ON public.journal_event TO tortoise_record_app;",
                   # The spellings the previous regex could not see at all
                   # (#9800 review of 0356d5d25, P3, each measured green there).
                   "GRANT ALL ON TABLE public.journal_event TO tortoise_record_app;",
                   "GRANT ALL PRIVILEGES ON public.journal_event TO tortoise_record_app;",
                   "GRANT ALL ON public.\"journal_event\" TO tortoise_record_app;",
                   "GRANT ALL ON journal_event TO tortoise_record_app;"):
        assert "DELETE ON public.journal_event" not in escape, (
            "premise: this grant is invisible to the substring assertion")
        assert _journal_event_privileges(append_only + "\n" + escape) != {
            "SELECT", "INSERT"}, (
            f"`{escape}` grants the erase/rewrite surface and the privilege "
            "set must see it")
    # The spelling the substring form DID catch is still caught — the set is not
    # a relaxation of the old guard, it is the old guard plus the two escapes.
    explicit = ("GRANT SELECT, INSERT, UPDATE, DELETE ON public.journal_event "
                "TO tortoise_record_app;")
    assert "DELETE ON public.journal_event" in explicit
    assert _journal_event_privileges(explicit) != {"SELECT", "INSERT"}

    # The GRANTEE is part of the claim: re-pointing the same grant at another
    # role must read as "the app role has NO grant", not as the same set — the
    # exact-text assertion this replaced would have caught that and a
    # grantee-blind parser does not.
    assert _journal_event_privileges(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON public.journal_event "
        "TO authenticated;") == set()

    # Adding the append-only grant to a file that had none is a CHANGE, not a
    # no-op: the empty set is what the pre-#9554 re-apply set produced, and it
    # must not read as "nothing forbidden here".
    assert _journal_event_privileges("CREATE TABLE public.unrelated (id int);") == set()


class _StubCursor:
    """Records every statement `_ensure_record_schema` executes.

    `present` is the set of relations this simulated container CARRIES, so the
    stub can model the shape the re-apply branch exists for: the record is there
    (`public.journal_event`) while a table a later migration added is not.
    `fetchone` therefore answers whichever `to_regclass('…')` probe was just
    logged — the harness inlines the name for exactly that reason.

    `deadlock_on` makes the stub DEADLOCK on the first `execute` whose SQL
    satisfies the predicate (and only the first), which is how the retry in
    `_execute_ddl` is pinned without a server: the SQLSTATE, not the driver
    class, is what that helper reads.
    """

    def __init__(self, log, present, deadlock_on=None, deadlocks=None,
                 always_deadlock=False, lock_unavailable_on=None,
                 lock_unavailables=None, always_lock_unavailable=False,
                 fail_on=None, fail_exc=None):
        self._log = log
        self._present = present
        self._deadlock_on = deadlock_on
        #: Shared with the connection so a test can read the count back.
        self._deadlocks = deadlocks if deadlocks is not None else []
        #: `False` models the measured shape (ONE transient cycle, retried
        #: successfully); `True` models a PERMANENT cycle, which must reach the
        #: caller after `_DDL_ATTEMPTS` rather than spin.
        self._always_deadlock = always_deadlock
        self._lock_unavailable_on = lock_unavailable_on
        self._lock_unavailables = (lock_unavailables
                                   if lock_unavailables is not None else [])
        self._always_lock_unavailable = always_lock_unavailable
        self._fail_on = fail_on
        self._fail_exc = fail_exc

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, *args):
        self._log.append(sql)
        if self._fail_on is not None and self._fail_on(sql):
            raise self._fail_exc
        if self._deadlock_on is not None and self._deadlock_on(sql):
            self._deadlocks.append(sql)
            if self._always_deadlock or len(self._deadlocks) == 1:
                raise _DeadlockDetected(
                    "deadlock detected (a simulated 40P01 — see _execute_ddl)")
        if (self._lock_unavailable_on is not None
                and self._lock_unavailable_on(sql)):
            self._lock_unavailables.append(sql)
            if (self._always_lock_unavailable
                    or len(self._lock_unavailables) == 1):
                raise _LockNotAvailable(
                    "lock timeout (a simulated 55P03 — see _execute_ddl)")

    def fetchone(self):
        probed = re.findall(r"to_regclass\('([^']+)'\)", self._log[-1])
        assert probed, f"an unexpected fetchone() on {self._log[-1]!r}"
        return (probed[0],) if probed[0] in self._present else (None,)


class _StubConn:
    def __init__(self, *present, deadlock_on=None, always_deadlock=False,
                 lock_unavailable_on=None, always_lock_unavailable=False,
                 fail_on=None, fail_exc=None):
        self.log = []
        self.deadlocks = []
        self.lock_unavailables = []
        self._present = set(present)
        self._deadlock_on = deadlock_on
        self._always_deadlock = always_deadlock
        self._lock_unavailable_on = lock_unavailable_on
        self._always_lock_unavailable = always_lock_unavailable
        self._fail_on = fail_on
        self._fail_exc = fail_exc

    def cursor(self):
        return _StubCursor(self.log, self._present,
                           deadlock_on=self._deadlock_on,
                           deadlocks=self.deadlocks,
                           always_deadlock=self._always_deadlock,
                           lock_unavailable_on=self._lock_unavailable_on,
                           lock_unavailables=self.lock_unavailables,
                           always_lock_unavailable=self._always_lock_unavailable,
                           fail_on=self._fail_on, fail_exc=self._fail_exc)


def test_ensure_record_schema_narrows_a_container_migrated_by_an_older_tree():
    conn = _StubConn("public.journal_event")
    _ensure_record_schema(conn)

    executed = _strip_sql_comments("\n".join(conn.log))
    assert "capture_redactions TYPE integer" in executed, (
        "an already-migrated container was left with its pre-#9264 column "
        "shape: every SessionRecorded row is then refused DatatypeMismatch and "
        "the capture receipt still reports ok: True (review finding P2-2)")
    assert "CREATE ROLE anon" not in executed, (
        "the role preamble must not be re-run on a container that already "
        "carries the record schema")
    assert "tortoise_record_app" in executed, (
        "an already-migrated container was left without #9554's application "
        "role, grants and tenant policies: the armed leg below then connects as "
        "a role that does not exist (or one that can touch nothing) and every "
        "record write fails PrivilegeError on a container that is merely OLDER "
        "than this tree — the same \"migrated is not migrated-by-THIS-tree\" "
        "class as the narrowing above (#9600 review 8, P2)")


class _DeadlockDetected(Exception):
    """A DEADLOCK_DETECTED carrying the SQLSTATE `_execute_ddl` reads.

    Deliberately NOT `psycopg2.errors.DeadlockDetected`: the helper keys on
    `pgcode` so this module needs no driver import, and a stub that needed the
    real class would only prove the stub can import psycopg2.
    """

    pgcode = _DEADLOCK_SQLSTATE


class _LockNotAvailable(Exception):
    """A LOCK_NOT_AVAILABLE (55P03) from a bounded `lock_timeout`."""

    pgcode = _LOCK_NOT_AVAILABLE_SQLSTATE


def test_ensure_record_schema_retries_the_tenancy_migration_after_a_deadlock():
    """⛔ ONE DEADLOCK MUST NOT KILL THE RE-APPLY — measured, it did (#13466).

    The cycle the server reported at `0f153899e8fc` is `CREATE POLICY … ON
    public.point` (ACCESS EXCLUSIVE) against `autovacuum: ANALYZE public.point`,
    on a container several suites share. It aborted the tenancy migration and
    took ALL 43 nodeids of `tests/test_12894_record_cursor_live.py` with it, at
    that module's `schema` fixture, so the CI job's introduced-failure predicate
    saw one nodeid absent from main's baseline and blocked the merge.

    Pinned at the seam that carries the remedy: the file is ATTEMPTED TWICE and
    the retry is what reaches the policies. Pre-fix this test ERRORS with the
    simulated deadlock, which is the non-vacuity of the assertion below.
    """
    conn = _StubConn("public.journal_event",
                     deadlock_on=lambda sql: "point_app_tenant" in sql)
    _ensure_record_schema(conn)

    tenancy = [sql for sql in conn.log if "point_app_tenant" in sql]
    assert len(tenancy) == 2, (
        "the tenancy migration must be attempted a SECOND time after the "
        f"deadlock aborted it; it was attempted {len(tenancy)} time(s)")
    # The retry must carry the WHOLE file, not a fragment: a partially re-sent
    # migration would leave the policies on the later tables uncreated while
    # reporting success.
    retried = _strip_sql_comments(tenancy[-1])
    assert "CREATE POLICY point_app_tenant ON public.point" in retried
    assert "CREATE POLICY session_narrative_app_tenant" in retried, (
        "the retry stopped short of the file's last policy set — every table "
        "the tenancy migration names must be re-applied, not just the one that "
        "happened to deadlock")


def test_ensure_record_schema_gives_up_after_the_bounded_deadlock_attempts():
    """The retry is BOUNDED, so a permanent cycle is still the caller's error.

    A helper that retried for ever would turn a reproducible deadlock into a
    hung CI leg, which is the failure class `test-record-postgres`'s 12m
    watchdog exists to catch one layer up. The bound is asserted as attempts,
    not as elapsed time.
    """
    conn = _StubConn("public.journal_event",
                     deadlock_on=lambda sql: "point_app_tenant" in sql,
                     always_deadlock=True)
    with pytest.raises(_DeadlockDetected):
        _ensure_record_schema(conn)

    attempts = [sql for sql in conn.log if "point_app_tenant" in sql]
    assert len(attempts) == _DDL_ATTEMPTS, (
        "the deadlock retry is UNBOUNDED — a permanent cycle must reach the "
        f"caller after {_DDL_ATTEMPTS} attempts, not {len(attempts)}")


def test_ensure_record_schema_retries_after_a_lock_timeout(monkeypatch):
    """A bounded `lock_timeout` (55P03) is retried like a deadlock (#12822).

    `_ensure_record_schema` bounds its DDL lock wait so contention surfaces as
    a fast `55P03` instead of an indefinite stall; `_execute_ddl` must retire
    that transient refusal and re-send the WHOLE file, just as it does a
    deadlock.
    """
    monkeypatch.setattr(
        sys.modules[__name__], "_DDL_RETRY_BACKOFF_SECONDS", 0.0)
    conn = _StubConn("public.journal_event",
                     lock_unavailable_on=lambda sql: "point_app_tenant" in sql)
    _ensure_record_schema(conn)

    tenancy = [sql for sql in conn.log if "point_app_tenant" in sql]
    assert len(tenancy) == 2, (
        "the tenancy migration was not retried after a simulated 55P03: "
        f"attempted {len(tenancy)} time(s)")
    assert "CREATE POLICY session_narrative_app_tenant" in tenancy[-1], (
        "the retry stopped short of the whole migration file")


def test_ensure_record_schema_gives_up_after_bounded_lock_timeouts(monkeypatch):
    """A permanent 55P03 reaches the caller after `_DDL_ATTEMPTS`, not a spin."""
    monkeypatch.setattr(
        sys.modules[__name__], "_DDL_RETRY_BACKOFF_SECONDS", 0.0)
    conn = _StubConn("public.journal_event",
                     lock_unavailable_on=lambda sql: "point_app_tenant" in sql,
                     always_lock_unavailable=True)
    with pytest.raises(_LockNotAvailable):
        _ensure_record_schema(conn)

    attempts = [sql for sql in conn.log if "point_app_tenant" in sql]
    assert len(attempts) == _DDL_ATTEMPTS, (
        "the lock-timeout retry is UNBOUNDED — a permanent contention must "
        f"reach the caller after {_DDL_ATTEMPTS} attempts, not {len(attempts)}")


def test_ensure_record_schema_releases_lock_and_timeout_on_failure():
    """`finally` always resets `lock_timeout` and releases the advisory lock."""
    conn = _StubConn("public.journal_event",
                     fail_on=lambda sql: "point_app_tenant" in sql,
                     fail_exc=RuntimeError("unretryable migration fault"))
    with pytest.raises(RuntimeError, match="unretryable"):
        _ensure_record_schema(conn)

    lock_at = next(i for i, sql in enumerate(conn.log)
                   if "pg_advisory_lock(" in sql)
    unlock_at = next(i for i, sql in enumerate(conn.log)
                     if "pg_advisory_unlock(" in sql)
    ddl_at = next(i for i, sql in enumerate(conn.log)
                  if "point_app_tenant" in sql)
    assert lock_at < ddl_at < unlock_at, (
        "the advisory lock must span the DDL and be released in finally")
    assert any("SET lock_timeout" in sql for sql in conn.log)
    assert any("RESET lock_timeout" in sql for sql in conn.log), (
        "`lock_timeout` was not reset in finally after an unretryable error")


def test_ensure_record_schema_leaves_the_app_role_able_to_write():
    """The re-applied tenancy migration must actually ARM the role it creates.

    A role with no privileges would satisfy the check above and still fail every
    write, so pin the grants and the policy rather than the role's existence.
    """
    conn = _StubConn("public.journal_event")
    _ensure_record_schema(conn)

    # The STATEMENTS, not the raw text: this file is mostly prose about the
    # grants (it spends a paragraph on why `DELETE` is withheld from
    # `journal_event`), and a comment phrased "…we do not grant DELETE ON
    # public.journal_event" would otherwise decide the privilege assertion below
    # while the SQL was unchanged (#9800 review note).
    executed = _strip_sql_comments("\n".join(conn.log))
    # The PRIVILEGE SET, not a substring (#9800 re-review, residual P3):
    # `GRANT ALL ON public.journal_event` and `GRANT UPDATE …` grant the
    # erase/rewrite surface while containing no substring a negative assertion
    # can catch. `_journal_event_privileges` parses the granted words, and
    # `test_the_journal_event_privilege_pin_is_a_set` pins that it reads the
    # forms a substring misses.
    journal_grants = _journal_event_privileges(executed)
    assert journal_grants, (
        "the journal grant is the append-only asymmetry and must be re-applied")
    assert journal_grants == {"SELECT", "INSERT"}, (
        f"the app role is granted {sorted(journal_grants)} on `journal_event`, "
        "not SELECT+INSERT. UPDATE/DELETE would hand the boundary role the "
        "rewrite/erasure path the append-only trigger reserves to "
        "app.record_journal_purge, and `GRANT ALL` confers both implicitly")
    assert "GRANT SELECT, INSERT, UPDATE, DELETE ON public.point " in executed, (
        "the plan's own tables need UPDATE for a re-projection to land")
    assert "CREATE POLICY point_app_tenant ON public.point" in executed, (
        "without the tenant policy the app role would be refused by RLS, not "
        "merely unscoped")


def test_ensure_record_schema_reapplies_the_table_the_tenancy_file_names():
    """The re-apply set must be CLOSED — #9800 review P2, both directions.

    The tenancy migration names `public.session_narrative` in §4b
    unconditionally, so on a container older than that table the whole file
    aborted `UndefinedTable` and rolled back the role, the grants and the nine
    other policies with it — the armed leg left exactly as unarmed as before.
    Its CREATE-TABLE migration therefore has to be re-applied too, and BEFORE
    the file that names the table.

    The other direction is why that entry is `creates`-conditional rather than
    unconditional: the file's two `CREATE POLICY`s are unguarded and it is
    append-only, so re-applying it over an existing table raises `42710`
    (measured on postgres:16.15) — an unconditional entry would break the
    container that IS up to date, which is every CI run.
    """
    narrative = (REPO_ROOT / "supabase" / "migrations"
                 / "20261023000001_record_session_narrative.sql")
    tenancy = (REPO_ROOT / "supabase" / "migrations"
               / "20261025000001_record_tenancy_role_and_guc.sql")

    stale = _StubConn("public.journal_event")
    _ensure_record_schema(stale)
    applied = [sql for sql in stale.log if sql == narrative.read_text(encoding="utf-8")]
    assert applied, (
        "a container that predates `public.session_narrative` was not given it, "
        "so the tenancy migration's unconditional §4b aborts 42P01 and the "
        "role is never armed (#9800 review P2)")
    order = [next(i for i, sql in enumerate(stale.log) if sql == p.read_text(encoding="utf-8"))
             for p in (narrative, tenancy)]
    assert order[0] < order[1], (
        "the table must be created before the file that policies it")

    current = _StubConn("public.journal_event", "public.session_narrative")
    _ensure_record_schema(current)
    assert not [sql for sql in current.log if sql == narrative.read_text(encoding="utf-8")], (
        "re-applying a CREATE-TABLE file over a table that already exists "
        "raises 42710 on its unguarded CREATE POLICY and rolls the tenancy "
        "posture back with it — that entry is `creates`-conditional")
    assert [sql for sql in current.log if sql == tenancy.read_text(encoding="utf-8")], (
        "the arming half is unconditional: a container that has the table but "
        "predates #9554 still needs the role, the grants and the policies")


def test_ensure_record_schema_applies_everything_on_a_fresh_container():
    conn = _StubConn()
    _ensure_record_schema(conn)

    executed = "\n".join(conn.log)
    assert "CREATE ROLE anon" in executed
    for path in RECORD_MIGRATION_FILES:
        assert path.read_text(encoding="utf-8") in executed, path.name


def _base_record_migration() -> str:
    """The migration that CREATES `journal_event` — the shortcut's hinge.

    `_ensure_record_schema` decides "already migrated" from
    `to_regclass('public.journal_event')`, so that relation's creator is the
    earliest record file a stale container is guaranteed to have run. Anything
    sorting AFTER it in `RECORD_MIGRATIONS` is a forward amendment it may not
    carry.

    FILE ORDER, deliberately, not a date prefix: a migration numbered on the
    base release's own day but shipping later (`…12000006_…`) is still a forward
    amendment, and a date comparison would file it under "base" and omit it
    silently (#9800 review of 0356d5d25, P3 — measured with such a file). The
    base release's own siblings are therefore named in
    `RECORD_REAPPLY_EXCLUDED` rather than skipped by a heuristic.
    """
    for path in RECORD_MIGRATION_FILES:
        if re.search(
                r"CREATE\s+TABLE[^;]*?\bpublic\s*\.\s*journal_event\b",
                _strip_sql_comments(path.read_text(encoding="utf-8")),
                re.IGNORECASE | re.DOTALL):
            return path.name
    raise AssertionError(
        "derivation failure: no record migration creates `public.journal_event`, "
        "so the base shape this test measures from is not on disk")


def test_the_reapply_set_covers_every_record_migration_after_the_base_shape():
    """The re-apply set must be CLOSED over the forward amendments (#9800 P2).

    A container is only "already migrated" as far as `journal_event`. Every
    record migration sorting after the file that creates it is a forward
    amendment such a container may not have — while the schema readers
    (`table_columns()`, `refused_props_names()`) parse the FILES, so they emit
    columns and refusals the container does not carry. Concretely: a
    money-bearing Point gets `amount_minor` in its INSERT and the row is lost to
    `42703` while the capture receipt still reports ok (#2782, the same class as
    the narrowing below it, #9602 P2-2), and a pre-#8263 container has no
    DB-side `subject` refusal behind the projection's own drop.

    Derived, not restated: every post-hinge record migration is either on the
    re-apply list or named in `RECORD_REAPPLY_EXCLUDED` WITH a reason, so the
    decision cannot be silent — which is how the two omissions that reopened
    this P2 happened.
    """
    base = _base_record_migration()
    post_base = [p.name for p in RECORD_MIGRATION_FILES if p.name > base]
    assert post_base, "derivation failure: nothing sorts after the base shape"

    applied = [path.name for path, _ in RECORD_REAPPLY_STEPS]
    assert applied == sorted(applied), (
        "the re-apply list must be in apply order: a file may only name a "
        f"relation that an EARLIER entry creates (got {applied})")

    missing = [name for name in post_base
               if name not in applied and name not in RECORD_REAPPLY_EXCLUDED]
    assert not missing, (
        f"{missing} ship after the base shape and are neither re-applied nor "
        "explicitly excluded. A container predating them still takes the "
        "already-migrated branch, and the readers — which parse the FILES — "
        "then emit columns and refusals that container does not have. Add the "
        "entry if the file is re-apply safe, or name it in "
        "RECORD_REAPPLY_EXCLUDED with the reason")

    for name, why in RECORD_REAPPLY_EXCLUDED.items():
        assert why.strip(), f"{name} is excluded from the re-apply with no reason"
        assert name in post_base, (
            f"{name} is excluded but is not a post-base record migration")


def _tables_added_since_the_reapply_set() -> list[str]:
    """The record tables a container migrated by an OLDER tree does not have.

    Derived from the migration files, never restated: every `CREATE TABLE` in a
    record migration that sorts AT OR AFTER the first re-apply entry. That is
    precisely the set of relations the re-apply branch has to reach, so a later
    migration's new table joins it by existing — which is what keeps the
    closure above a GUARD rather than a snapshot of today's defect (#9800 P2).
    """
    first = RECORD_REAPPLY_STEPS[0][0].name
    tables: list[str] = []
    for path in RECORD_MIGRATION_FILES:
        if path.name < first:      # filenames sort in migration order
            continue
        # Spelling-tolerant on purpose (`\s+` spans the newline real migrations
        # put after `CREATE TABLE IF NOT EXISTS`, and the name may be quoted):
        # the derivation feeds a GUARD, so a spelling it does not know is a
        # silently unproven relation. `test_ensure_record_schema_rebuilds_…`
        # closes that hole from the other side, against the declared `creates`.
        # COMMENT-STRIPPED for the same reason the assertions above are: these
        # headers are ~70% prose about alternatives, so a sentence like "rather
        # than a CREATE TABLE public.session_turn" would enter `dropped` as a
        # relation nothing creates and red the required, zero-skip Postgres job
        # on an honest diff (review of 739da11e1). An over-derivation is not the
        # hazard here (a `DO $$ … EXECUTE 'CREATE TABLE public.x' $$` match names
        # a table that really exists); an UNDER-derivation is, and that one is
        # caught by the `declared <= set(dropped)` assertion below.
        tables += re.findall(
            r"CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s+public\s*\.\s*\"?(\w+)\"?",
            _strip_sql_comments(path.read_text(encoding="utf-8")), re.IGNORECASE)
    return sorted(set(tables))


def test_ensure_record_schema_rebuilds_a_missing_record_table():
    """The EXECUTED proof of the closure above (#9800 review P2).

    The stub cases pin the shape of the re-apply; only this one runs the SQL, and
    it runs it on the container the re-apply branch exists for: the record
    present, the tables a LATER migration added absent. Inside a transaction that
    is rolled back, so the shared database a lane or CI points at is untouched.
    """
    dropped = _tables_added_since_the_reapply_set()
    assert dropped, (
        "derivation failure: the re-apply set already covers every record table, "
        "so this test would prove nothing — check the regex, not the tree")
    # The other half of the derivation's soundness, and the one that does NOT go
    # quiet: `dropped` is non-empty today, so a spelling the regex misses would
    # otherwise leave the relation a `creates` entry exists for undropped and
    # unproven — green, and green for the #9800-P2 class it guards. Tying the
    # derivation to the hand-declared truth makes that a red instead (review of
    # 82c16f71f, P3).
    declared = {creates.split(".")[-1]
                for _, creates in RECORD_REAPPLY_STEPS if creates}
    assert declared <= set(dropped), (
        f"the derivation missed {sorted(declared - set(dropped))}: a `creates` "
        "entry is conditional on a relation this test cannot drop, so it proves "
        "nothing about the file it guards")
    conn = _record_db()
    conn.autocommit = False
    try:
        _ensure_record_schema(conn)
        with conn.cursor() as cur:
            for table in dropped:
                cur.execute(f"DROP TABLE IF EXISTS public.{table} CASCADE")
                cur.execute(f"SELECT to_regclass('public.{table}')")
                assert cur.fetchone()[0] is None, (
                    f"the fixture did not reach the older-container shape: "
                    f"public.{table} survived the drop")

        # The already-migrated path, on a container missing those tables.
        # Pre-fix this raised `UndefinedTable` (42P01) out of the tenancy
        # migration, which rolled the whole tenancy posture back with it.
        _ensure_record_schema(conn)

        with conn.cursor() as cur:
            cur.execute(
                # `policyname = tablename || '_app_tenant'`, never a `LIKE '%…'`:
                # psycopg2 reads a bare `%` as a placeholder (`%%` escapes it),
                # and the exact form is what the migration actually creates.
                "SELECT tablename, count(*) FILTER (WHERE policyname = "
                "tablename || '_app_tenant') FROM pg_policies WHERE "
                "schemaname = 'public' AND tablename = ANY(%s) GROUP BY tablename",
                (list(dropped),))
            policies = dict(cur.fetchall())
            for table in dropped:
                cur.execute(f"SELECT to_regclass('public.{table}')")
                assert cur.fetchone()[0] is not None, (
                    f"public.{table} was not re-created, so the file that names "
                    "it aborts 42P01 and takes the role, the grants and the "
                    "other policies down with it (#9800 review P2)")
                assert policies.get(table) == 1, (
                    f"public.{table} came back without its `*_app_tenant` "
                    "policy, so the app role reads zero rows of it")
                cur.execute(f"SELECT has_table_privilege('tortoise_record_app', "
                            f"'public.{table}', 'INSERT')")
                assert cur.fetchone()[0] is True, (
                    f"public.{table} came back without the app role's grant: a "
                    "replay of its records fails 42501 before RLS is consulted")
    finally:
        conn.rollback()
        conn.close()


def test_ensure_record_schema_reaches_the_forward_amendments_it_owes():
    """The EXECUTED half of the closure over FORWARD amendments (#9800 P2).

    The stub and closure tests say a post-base file is on the re-apply list;
    only this one proves the list actually REACHES a container that predates the
    file. The shape matters because the schema readers parse the FILES: with
    `public.point` predating #2782 the projection still emits `amount_minor`,
    the INSERT aborts `42703`, the row is lost and the residue pass reports it
    as *"a NEW defect"* on the current tree — the exact mis-blame the re-apply
    set exists to remove. Same transaction-and-rollback discipline as the leg
    above, so the shared database is left as it was.
    """
    # #11827: `as_of` is retired — a container that predates the retirement
    # migration still has the column, and the re-apply only has to reach the
    # FOUR live ones.
    money_columns = {"amount_minor", "currency", "minor_unit_exponent",
                     "verbatim"}
    conn = _record_db()
    conn.autocommit = False
    try:
        _ensure_record_schema(conn)
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE public.point " + ", ".join(
                f"DROP COLUMN IF EXISTS {column}" for column in sorted(money_columns)))
            cur.execute("ALTER TABLE public.subject "
                        "DROP CONSTRAINT IF EXISTS chk_subject_props_no_derived")
            cur.execute(
                "SELECT count(*) FROM information_schema.columns WHERE "
                "table_schema = 'public' AND table_name = 'point' "
                "AND column_name = 'amount_minor'")
            assert cur.fetchone()[0] == 0, (
                "the fixture did not reach the older-container shape: "
                "`public.point.amount_minor` survived the drop")

        _ensure_record_schema(conn)

        with conn.cursor() as cur:
            cur.execute(
                "SELECT column_name FROM information_schema.columns WHERE "
                "table_schema = 'public' AND table_name = 'point' "
                "AND column_name = ANY(%s)", (sorted(money_columns),))
            restored = {row[0] for row in cur.fetchall()}
            assert restored == money_columns, (
                f"#2782's columns {sorted(money_columns - restored)} were not "
                "re-applied, so a money-bearing Point's INSERT aborts 42703 "
                "UndefinedColumn, the row is never written and the capture "
                "receipt still reports ok (#9800 review P2)")
            cur.execute(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'chk_subject_props_no_derived'")
            row = cur.fetchone()
            assert row is not None, (
                "#8263's `subject` refusal was not re-applied, so an older "
                "container has NO DB-side refusal of a derived `status` and "
                "the only guard is the projection's own drop")
            assert "status" in row[0] and "embedding" in row[0], (
                "the re-applied refusal must be the FULL set: a partial one "
                f"re-opens `embedding` (got {row[0]})")

            # The AUTHORITATIVE half of the privilege pin (#9800 review of
            # 0356d5d25, P3): whatever spelling the file uses, ask Postgres what
            # the boundary role can actually do to the append-only journal.
            for privilege, expected in (("SELECT", True), ("INSERT", True),
                                        ("UPDATE", False), ("DELETE", False),
                                        ("TRUNCATE", False)):
                cur.execute(
                    "SELECT has_table_privilege('tortoise_record_app', "
                    "'public.journal_event', %s)", (privilege,))
                assert cur.fetchone()[0] is expected, (
                    f"the app role's {privilege} on `public.journal_event` is "
                    f"{not expected}: UPDATE/DELETE/TRUNCATE would let it "
                    "rewrite or erase the journal the append-only trigger "
                    "reserves to app.record_journal_purge")
    finally:
        conn.rollback()
        conn.close()


def test_the_reapply_branch_leaves_no_column_the_readers_dropped():
    """A re-applied ADD must not RESURRECT what a later file retired (#12024).

    The closure above asks *"does the container have the columns the readers
    emit?"*. This asks the other direction, which nothing asked and which cost
    the required `test-record-postgres` leg: `20261018000001` adds the money
    columns with `ADD COLUMN IF NOT EXISTS`, so re-applying it on an
    already-migrated container re-creates `public.point.as_of` — after
    `20261110000001` had dropped it. The readers parse the FILES and answer "no
    such column", `cache_projection`'s placement classifier (`_props_from_row`,
    the raise at `cache_projection.py:2426`) knows the name nowhere, and the first
    record row read out of that container raises
    `cache_projection.UnknownRecordColumn: point.as_of`. Measured pre-fix on a
    throwaway pgvector container, from the ARMED list this file drives: the
    capstone's restore legs (D4/D5/D6/D8) went ERROR on the exception and D10
    wedged behind it, taking the 20m job cap with them.

    ⚠️ THE FIXTURE PLANTS THE COLUMN rather than relying on the money entry's
    resurrection, so what is asserted is the branch's END STATE — "nothing a
    container holds is unclassified" — not the narrower "the resurrection does
    not survive". That is deliberately the stronger property: it is the one the
    read path needs, and it also covers a legacy container that still carries
    the column for its own reasons. The resurrection itself is measured on its
    own above, where the entry that prevents it is named.

    The assertion is the INVARIANT the record path assumes, not a list of the
    columns we happen to have retired: whatever a container holds after the
    branch runs must be a column the readers know about, or the next retirement
    reproduces exactly this red. Same transaction-and-rollback discipline as its
    two neighbours, so the shared database is left as it was.
    """
    from tortoise import record_projection as _rp

    retired = "as_of"
    conn = _record_db()
    conn.autocommit = False
    try:
        _ensure_record_schema(conn)
        with conn.cursor() as cur:
            # The LEGACY shape: a container migrated before #11827 still carries
            # the column. `text`, not `date`: that is what `20261018000001`
            # declares, and the DROP is by name. `IF NOT EXISTS` so the fixture
            # is honest on either shape the shared database happens to be in.
            cur.execute(
                f"ALTER TABLE public.point ADD COLUMN IF NOT EXISTS {retired} text")
            cur.execute(
                "SELECT count(*) FROM information_schema.columns WHERE "
                "table_schema = 'public' AND table_name = 'point' "
                "AND column_name = %s", (retired,))
            assert cur.fetchone()[0] == 1, (
                "the fixture did not reach the legacy shape: `public.point.as_of` "
                "is not there to be retired")

        # The already-migrated branch — the one every test file after the first
        # takes in the armed job, and the one the money entry re-adds `as_of`
        # from.
        _ensure_record_schema(conn)

        columns = _rp.table_columns()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM information_schema.columns WHERE "
                "table_schema = 'public' AND table_name = 'point' "
                "AND column_name = %s", (retired,))
            assert cur.fetchone()[0] == 0, (
                f"the already-migrated branch left `public.point.{retired}`, a "
                "column the readers answer 'no such column' for: the money "
                "entry above re-adds it and nothing drops it again, so every "
                "restore of a point row raises UnknownRecordColumn (#12024)")
            for table, expected in columns.items():
                cur.execute(
                    "SELECT column_name FROM information_schema.columns WHERE "
                    "table_schema = 'public' AND table_name = %s", (table,))
                present = {row[0] for row in cur.fetchall()}
                unknown = sorted(present - set(expected))
                assert not unknown, (
                    f"public.{table} holds {unknown} after the branch, and the "
                    "readers' set (parsed from the files) does not classify "
                    "them — the record's read path refuses such a row with "
                    "UnknownRecordColumn instead of projecting it")
    finally:
        conn.rollback()
        conn.close()


# ════════════════════════════════════════════════════════════════════════════
# 10. The ARMED CI LEG (#9551) — the leg a skip cannot hide a disagreement behind
# ════════════════════════════════════════════════════════════════════════════

PYTHON_CI = REPO_ROOT / ".github" / "workflows" / "python-ci.yml"
POSTGRES_PROVISION = (REPO_ROOT / ".github" / "actions"
                      / "postgres-provision" / "provision.sh")
#: The zero-skip decision the armed job applies to its junit XML. A FILE, so it
#: is executable from here (#9772 review P2 — an inline heredoc is only pinnable
#: by substrings of its own text, and those survived deleting the skip clause).
RECORD_LEG_GATE = (REPO_ROOT / ".github" / "scripts"
                   / "record-postgres-leg-gate.py")

#: The capstone file, by the path the job's pytest argument list spells. It is a
#: SEPARATE requirement from this file's own presence: the capstone's D8 leg is the
#: only restore drill on any CI leg, and its self-pin
#: (`test_ci_runs_this_file_in_the_armed_record_job`) cannot fire when the file is
#: not collected at all — a file that does not run cannot assert that it ran.
CAPSTONE_FILE = "tests/test_9567_record_capstone.py"


def _record_ci_job():
    """(job name, job) for the python-ci leg that ARMS the record database.

    `yaml` is imported HERE, not at module scope: this file runs in every lane
    matcher (including the embedded carve-out), and pyyaml is a CI/test-tooling
    dependency this module has no other reason to require.
    """
    import yaml

    jobs = yaml.safe_load(PYTHON_CI.read_text())["jobs"]
    arming = [
        (name, job) for name, job in jobs.items()
        if any(str(step.get("uses", "")).endswith("actions/postgres-provision")
               for step in (job.get("steps") or []))
    ]
    assert arming, (
        "no python-ci job provisions the record's Postgres (#9551): both "
        "Postgres legs then SKIP on every PR, so a new schema↔producer "
        "disagreement of the #9264 class has NO CI failure path at all — the "
        "operator-run command from #9078 is the only thing that ever sees it")
    assert len(arming) == 1, (
        "more than one job arms the record database — the armed leg is one "
        f"named check, not a family: {[name for name, _ in arming]}")
    return arming[0]


def test_ci_arms_the_record_against_a_real_postgres():
    """Indicator (a)/(b) of #9551: a job sets `TEST_RECORD_DB_URI` + the extra.

    The env var is exported by the provisioning action (`$GITHUB_ENV`), not by a
    workflow literal — that is what a `services:` block cannot do on this host
    (#6673) — so both halves are pinned: the job that calls the action, and the
    action that exports the variable.
    """
    name, job = _record_ci_job()
    steps = job.get("steps") or []
    runs = "\n".join(str(step.get("run", "")) for step in steps)

    # The DEFAULT must still be `TEST_RECORD_DB_URI` (the name every existing
    # caller and every leg in this file reads), and the write must go through the
    # variable rather than a second literal — the action now takes the exported
    # name as an input so a job can provision a SECOND server (#9567 D8), and a
    # pin on the raw literal `TEST_RECORD_DB_URI=` would pass while the default
    # silently changed. Both halves are asserted, so neither can drift alone.
    provision = POSTGRES_PROVISION.read_text()
    assert 'DSN_VAR="${POSTGRES_DSN_VAR:-TEST_RECORD_DB_URI}"' in provision, (
        f"{name} provisions a database but the action's exported DSN name no "
        f"longer defaults to {RECORD_DB_ENV}: the legs still skip (#9551)")
    assert 'echo "${DSN_VAR}=' in provision, (
        "the provisioning action no longer writes the DSN under the variable it "
        "resolved — a name passed by a caller would be ignored and the second "
        "server would overwrite the first")
    assert re.search(r"\.\[[^\]]*\bpostgres\b[^\]]*\]", runs), (
        f"{name} does not install the `postgres` extra, so `_record_db()`'s "
        "`importorskip('psycopg2')` skips the legs for the OTHER half of the "
        f"reason and the job passes by skipping (#9551)")
    assert Path(__file__).name in runs, (
        f"{name} arms a database but runs none of this file's legs")
    # ⛔ AND THE CAPSTONE FILE, asserted from HERE rather than only from inside it
    # (#11429 review, fail-open): a pin living in the capstone cannot fire when the
    # capstone is deselected, so dropping one line from the job's pytest list would
    # leave the required job green with D8 — the only restore drill on any CI leg —
    # never executed. This file IS required by the zero-skip gate
    # (`ARMED_LEG_FILES` in `record-postgres-leg-gate.py`), so the two pins chain:
    # deselect the capstone → red here; deselect this file → red at the gate.
    assert CAPSTONE_FILE in runs, (
        f"{name} no longer runs {CAPSTONE_FILE}: its D8 leg is the only restore "
        "drill the record has on a CI leg, and a file that is not collected cannot "
        "red itself")
    # ⛔ The assertion that was here — `"skipped" in runs and "exit 1" in runs`
    # — did not discriminate, and #9772's review PROVED it by mutation: delete
    # the clause that fails the job on a real skip and both substrings survive
    # ("skipped" 8× in the surviving comment/print text, "exit 1" in the
    # missing-junit guard), so the pin certified an assertion-less job. What is
    # pinned instead is the DECISION, in a file this suite can execute against
    # fixture XMLs (`test_the_arm_gate_*` below): the step must CALL that file,
    # and it must not carry a second, inline parser beside it.
    gate_steps = [step for step in steps
                  if RECORD_LEG_GATE.name in str(step.get("run", ""))]
    assert len(gate_steps) == 1, (
        f"{name} runs the legs but no single step applies "
        f"{RECORD_LEG_GATE.name}: without the zero-skip assertion the armed job "
        "is green when the leg skips, which is exactly the shape #9551 exists "
        f"to remove. steps calling it: {len(gate_steps)}")
    gate_run = str(gate_steps[0]["run"])
    assert "junit.xml" in gate_run, (
        "the zero-skip step does not read the junit XML — a skip count taken "
        "from the log text is a rendering, an attribute is the result")
    assert "import xml" not in gate_run and "ET.parse" not in gate_run, (
        "the zero-skip step carries its own inline junit parser again: that "
        "decision is untestable inside YAML (it was — #9772 review P2), so it "
        f"belongs in {RECORD_LEG_GATE.name} and nowhere else")

    # ⛔ PROVISION↔TEARDOWN PAIRING, asserted structurally (#11429 review cycle 3).
    # Two Postgres instances share this one job, so the SECOND provision carries
    # `with.label_var`/`with.dsn_var` to stop `$GITHUB_ENV` (last-one-wins) from
    # making the drill point at itself. Nothing pinned the pairing: both ways to
    # get it wrong are silent. (a) A teardown whose `label_var` differs from its
    # provision's LEAKS the scratch container with no red anywhere. (b) A dropped
    # `dsn_var` makes the second provision overwrite `TEST_RECORD_DB_URI`, so D8
    # skips and the zero-skip gate reports "the record database did not arm" — a
    # red that blames the WRONG database. The rule is structural, so extending the
    # job with a third instance stays green while an unpaired one does not.
    def _uses(step, action: str) -> bool:
        return str(step.get("uses", "")).endswith(f"actions/{action}")

    provisions = [s for s in steps if _uses(s, "postgres-provision")]
    teardowns = [s for s in steps if _uses(s, "postgres-teardown")]

    #: The action's own DEFAULT names (`provision.sh`): a step that omits the input
    #: resolves to these, so a comparison over EXPLICIT inputs only cannot tell a
    #: distinct pair from two steps that both name the default (#11429 cycle 6).
    DEFAULT_LABEL_VAR = "TORTOISE_CI_POSTGRES_LABEL"
    DEFAULT_DSN_VAR = "TEST_RECORD_DB_URI"

    def _resolved(batch, key, default):
        return [(s.get("with") or {}).get(key) or default for s in batch]

    assert len(provisions) == len(teardowns), (
        f"{name} provisions {len(provisions)} Postgres instance(s) but tears "
        f"down {len(teardowns)}: an unmatched provision leaves a container behind "
        f"until the job's runner is reused (#9567 D8)")
    # ⛔ EVERY INSTANCE BEYOND THE FIRST MUST CARRY ITS OWN `label_var` — asserted
    # per step, not only by set equality. `_labels` filters out steps that carry no
    # `label_var`, so dropping the input from BOTH the second provision and its
    # teardown satisfied a bare `==` comparison vacuously: `$GITHUB_ENV` is
    # last-one-wins, so both teardowns then select the SCRATCH label — the scratch
    # container is removed twice and the RECORD container is never removed, which
    # is exactly the leak this pin's docstring claims to catch (#11429 cycle 5,
    # measured: the test still passed with both inputs dropped).
    for kind, batch in (("provision", provisions), ("teardown", teardowns)):
        for position, step in enumerate(batch[1:], start=2):
            assert (step.get("with") or {}).get("label_var"), (
                f"{name}'s {kind} #{position} carries no `label_var`: two "
                "instances would share the default name, so one teardown removes "
                "whichever container the other labelled last and the remaining "
                "one leaks (#9567 D8)")
    # ⛔ THE INVARIANT IS ON RESOLVED NAMES, NOT ON THE EXPLICIT SUBSET. Two
    # spellings are behaviourally identical to the leak rule and must both pass:
    #   (a) the first pair omits its inputs (the default), or
    #   (b) the first pair names the default explicitly.
    # While this compared only explicit values with `len(...) - 1`, (b) REDDENED a
    # correct workflow, and naming the DEFAULT label on the second pair PASSED —
    # with `$GITHUB_ENV` last-one-wins both teardowns would then read the scratch
    # label, removing the scratch container twice and never the record's
    # (#11429 review cycle 6, both measured).
    provision_labels = _resolved(provisions, "label_var", DEFAULT_LABEL_VAR)
    teardown_labels = _resolved(teardowns, "label_var", DEFAULT_LABEL_VAR)
    assert len(set(provision_labels)) == len(provision_labels), (
        f"{name}'s provisions resolve to labels {provision_labels}, which are not "
        "pairwise DISTINCT — two provisions sharing a label make the paired "
        "teardowns ambiguous, and `$GITHUB_ENV` is last-one-wins, so the record's "
        "container would never be removed (#9567 D8)")
    assert sorted(provision_labels) == sorted(teardown_labels), (
        f"{name}'s provision/teardown labels do not pair "
        f"(resolved provision {sorted(provision_labels)}, teardown "
        f"{sorted(teardown_labels)}): a teardown selected by a different label "
        "than its provision removes the WRONG container — or none — and nothing "
        "reds")
    assert DEFAULT_LABEL_VAR not in provision_labels[1:], (
        f"{name}'s instance #2+ resolves to the DEFAULT label "
        f"({DEFAULT_LABEL_VAR}): the second instance must name its own, or the "
        "first instance's teardown removes whichever container was labelled last "
        "(#9567 D8)")
    for teardown in teardowns:
        if (teardown.get("with") or {}).get("label_var"):
            assert str(teardown.get("if")) == "always()", (
                f"{name}'s second teardown is not `if: always()`: when the armed "
                "leg fails, the scratch container outlives the job it was made "
                "for (#9567 D8)")

    # The DSN a provision exports must be the env the DRILL reads. Read from the
    # capstone's own constant rather than restated, so the workflow and the test
    # cannot drift apart silently.
    capstone_src = (REPO_ROOT / CAPSTONE_FILE).read_text()
    scratch_match = re.search(
        r'^SCRATCH_DB_ENV = "([A-Z0-9_]+)"', capstone_src, re.MULTILINE)
    assert scratch_match is not None, (
        f"{CAPSTONE_FILE} no longer declares SCRATCH_DB_ENV — re-anchor this pin")
    scratch_env = scratch_match.group(1)
    dsn_vars = _resolved(provisions, "dsn_var", DEFAULT_DSN_VAR)
    assert sorted(dsn_vars) == sorted([RECORD_DB_ENV, scratch_env]), (
        f"{name}'s provisions resolve to dsn_var {dsn_vars}, but the pair must be "
        f"{{{RECORD_DB_ENV}, {scratch_env}}} (the drill reads {scratch_env}): if "
        "the second container answers to a name nothing reads, D8 skips and the "
        "zero-skip gate blames the record database for it (#9567 D8)")
    assert dsn_vars[0] != dsn_vars[1], (
        f"{name}'s two provisions export the SAME dsn_var ({dsn_vars[0]}): with "
        "`$GITHUB_ENV` last-one-wins the first DSN is overwritten and D8 would "
        "refuse its own target as `refuse_same_database` (#9567 D8)")
    assert scratch_env != RECORD_DB_ENV, (
        f"the drill's scratch env is {RECORD_DB_ENV}, the record's own name: the "
        "second provision would overwrite the first and D8 would refuse its own "
        "target as `refuse_same_database` (#9567 D8)")

    # ⛔ EVERY PROVISIONER THAT IS MIGRATED NEEDS AN IMAGE THAT CAN APPLY THE
    # REGISTRY (#11660 review round 4, P1 — MEASURED). The first provisioner pins
    # `pgvector/pgvector:pg16` and says why; the DRILL's second one passed no
    # `image` and took the action's default, `postgres:16`. But BOTH containers
    # are migrated by `tests/test_9567_record_capstone.py::drilled` →
    # `_ensure_record_schema`, which applies the WHOLE
    # `record_projection.RECORD_MIGRATIONS` registry (a fresh database is absent,
    # so `public.journal_event` is not there and every file runs) — the vector
    # migration included. Its first statement is
    # `CREATE EXTENSION IF NOT EXISTS vector SCHEMA public`, and `IF NOT EXISTS`
    # skips an INSTALLED extension; it cannot make an UNAVAILABLE one appear. On
    # `postgres:16` that is `extension "vector" is not available`, the fixture
    # errors before it seeds anything, `test_D8_…` fails, and the required
    # `test-record-postgres` leg reds on a migration the PR cannot merge without.
    #
    # The rule is stated on the RESOLVED image so a dropped input reds here
    # instead of on a CI leg: the action's own default is the failure mode, which
    # is exactly why comparing explicit inputs only would stay green.
    # Mutation: delete `image: pgvector/pgvector:pg16` from the drill's provision
    # → it resolves to `postgres:16` → this test reds.
    import yaml

    provision_action = yaml.safe_load(
        (POSTGRES_PROVISION.parent / "action.yml").read_text())
    default_image = provision_action["inputs"]["image"]["default"]
    provision_images = _resolved(provisions, "image", default_image)
    for position, image in enumerate(provision_images, start=1):
        assert "pgvector" in str(image), (
            f"{name}'s Postgres instance #{position} resolves to image "
            f"{image!r}, which does not carry the `vector` extension. Every "
            "container in this job is migrated by `_ensure_record_schema` "
            "against the full `RECORD_MIGRATIONS` registry, which now includes "
            "`20261109000001_record_embedding_vector.sql` — on a plain "
            "`postgres:16` that aborts with `extension \"vector\" is not "
            "available` and the required `test-record-postgres` leg reds "
            "(#11660 review round 4, P1)")


def test_the_provision_action_refuses_a_name_bash_cannot_indirect(tmp_path):
    """A NAME input must be a SHELL variable name, not merely alphanumeric.

    `dsn_var`/`label_var` are consumed as INDIRECT references (`${!LABEL_VAR}` in
    the paired teardown), and bash refuses a name beginning with a digit. The
    original identifier check accepted `1FOO` — every character is legal — so such
    a name passed validation, was written into `$GITHUB_ENV`, and then aborted
    `cleanup.sh` under `set -u`, reddening a job on a diff that never touched it
    against the teardown's own contract (#11429 review cycle 5).

    Runs the REAL action script; it validates before any pull or container, so no
    Docker daemon is needed. Mutation: restore the `''|*[!A-Za-z0-9_]*` pattern
    for the name inputs -> `1FOO` is accepted and this test reds.
    """
    env_file = tmp_path / "github_env"
    result = subprocess.run(
        ["bash", str(POSTGRES_PROVISION)],
        capture_output=True, text=True, timeout=120,
        env={**os.environ,
             "POSTGRES_IMAGE": "mirror.gcr.io/postgres:16",
             "POSTGRES_DSN_VAR": "1FOO",
             "GITHUB_ENV": str(env_file)},
    )

    combined = result.stdout + result.stderr
    assert result.returncode == 1, (
        "the provision action accepted a name bash cannot indirect-ref:\n" + combined)
    assert "valid shell variable name" in combined, combined
    assert "1FOO" not in (env_file.read_text() if env_file.exists() else ""), (
        "the invalid name was written into $GITHUB_ENV before the refusal — every "
        "later step of the job would see it")


def test_the_armed_record_leg_can_block_a_merge():
    """Decision 2 of #9551: REQUIRED on day one, not advisory.

    An advisory leg is a check nobody's merge depends on — and this leg already
    had to be armed twice over (the DSN *and* the driver). The aggregate
    `python-ci-gate` is the required context, so the leg must be one of its
    `needs:` AND carry a LEGS row: a `needs:` entry with no row cannot fail
    closed on `skipped` (#5219), and a row with no `needs:` entry is dead.
    """
    name, _job = _record_ci_job()
    gate = yaml_jobs()["python-ci-gate"]

    assert name in (gate.get("needs") or []), (
        f"{name} is not in python-ci-gate.needs — the armed leg cannot block a "
        f"merge, so a red record leg is advisory (#9551 decision 2: REQUIRED)")
    legs = "\n".join(str(step.get("run", "")) for step in gate["steps"])
    assert f"{name}|" in legs, (
        f"{name} has no row in python-ci-gate's LEGS table — a `skipped` "
        "result for it would not fail closed (#5219)")


def yaml_jobs():
    import yaml

    return yaml.safe_load(PYTHON_CI.read_text())["jobs"]


# ── The arm gate's DECISION, executable (#9772 review P2) ──────────────────
#
# The step that asserts the legs RAN used to be an inline heredoc, and the only
# pin on it was two substrings of its own text. Every test below runs the moved
# script (`.github/scripts/record-postgres-leg-gate.py`) as a PROCESS against a
# fixture junit XML, so what is asserted is the exit code and the named problem
# — the effect — rather than a word appearing somewhere in a YAML string.

#: A green armed run: legs from BOTH files this job runs, nothing skipped,
#: nothing failed. ⛔ The classnames are the real MODULES (not `tests.test_9078`),
#: because the gate attributes an armed leg to its FILE and requires one from each
#: — a fixture whose classnames collapse to one module would certify a run the
#: gate exists to refuse (PR #9862 review round 3).
_JUNIT_GREEN = """<testsuites><testsuite name="pytest" tests="4" failures="0" \
 errors="0" skipped="0">
  <testcase classname="tests.test_9078_record_written_by_production_path" \
            name="test_the_public_capture_path_writes_the_record"/>
  <testcase classname="tests.test_9078_record_written_by_production_path" \
            name="test_the_public_capture_path_writes_the_epistemic_layer"/>
  <testcase classname="tests.test_9555_narrative_carrier" \
            name="test_the_public_capture_path_lands_the_narrative_in_the_record"/>
  <testcase classname="tests.test_9567_record_capstone" \
            name="test_D8_the_artifact_restores_into_a_scratch_record_and_the_falsifier_fires"/>
</testsuite></testsuites>"""

#: ⛔ THE `-k "not D8"` SHAPE (#11429 review cycle 2): every other rule is
#: satisfied — both armed files ran, nothing skipped, nothing failed — and the
#: capstone FILE is still in the job's pytest argument list, so the workflow-text
#: pin is green too. Only a required CASE can see it. This is exactly what a lane
#: does to quarantine a flaky leg.
_JUNIT_D8_QUARANTINED = """<testsuites><testsuite name="pytest" tests="3" \
 failures="0" errors="0" skipped="0">
  <testcase classname="tests.test_9078_record_written_by_production_path" \
            name="test_the_public_capture_path_writes_the_record"/>
  <testcase classname="tests.test_9078_record_written_by_production_path" \
            name="test_the_public_capture_path_writes_the_epistemic_layer"/>
  <testcase classname="tests.test_9555_narrative_carrier" \
            name="test_the_public_capture_path_lands_the_narrative_in_the_record"/>
  <testcase classname="tests.test_9567_record_capstone" \
            name="test_D1_every_record_table_exists_on_the_armed_record"/>
</testsuite></testsuites>"""

#: ⛔ THE HOLE a flat leg count cannot see: three armed legs, ALL from one file.
#: `armed = 3 >= 2` certified this; one-armed-leg-per-file does not. This is the
#: shape PR #9862 produced by adding a second file to the job.
_JUNIT_ONE_FILE = """<testsuites><testsuite name="pytest" tests="3" failures="0" \
 errors="0" skipped="0">
  <testcase classname="tests.test_9555_narrative_carrier" \
            name="test_the_public_capture_path_lands_the_narrative_in_the_record"/>
  <testcase classname="tests.test_9555_narrative_carrier" \
            name="test_the_public_capture_path_serves_S9_4_text_by_SOURCE_URL"/>
  <testcase classname="tests.test_9555_narrative_carrier" \
            name="test_the_public_capture_path_serves_S9_4_text_through_the_VERB"/>
</testsuite></testsuites>"""

#: The defect #9551 exists for: the DSN (or the driver) did not arm, so the arms
#: SKIPPED and pytest exited 0 — a run that certified nothing. One green leg from
#: the OTHER file keeps the per-file rule satisfied, so the ONLY problem this
#: fixture can produce is the skip itself.
_JUNIT_REAL_SKIP = """<testsuites><testsuite name="pytest" tests="4" failures="0" \
 errors="0" skipped="2">
  <testcase classname="tests.test_9078_record_written_by_production_path"
            name="test_the_public_capture_path_writes_the_record">
    <skipped type="pytest.skip" message="no record DSN">test_x.py:1711: skip</skipped>
  </testcase>
  <testcase classname="tests.test_9078_record_written_by_production_path"
            name="test_the_public_capture_path_writes_the_epistemic_layer">
    <skipped type="pytest.skip" message="no record DSN">test_x.py:1711: skip</skipped>
  </testcase>
  <testcase classname="tests.test_9555_narrative_carrier"
            name="test_the_public_capture_path_lands_the_narrative_in_the_record"/>
  <testcase classname="tests.test_9567_record_capstone"
            name="test_D8_the_artifact_restores_into_a_scratch_record_and_the_falsifier_fires"/>
</testsuite></testsuites>"""

#: A strict xfail of one armed leg (the engine-dependency pin). It is recorded
#: as `type="pytest.xfail"` AND counted in the suite's `skipped` attribute, so a
#: gate that read the attribute would red this required job for a database that
#: armed perfectly.
_JUNIT_XFAIL = """<testsuites><testsuite name="pytest" tests="4" failures="0" \
 errors="0" skipped="1">
  <testcase classname="tests.test_9078_record_written_by_production_path"
            name="test_the_public_capture_path_writes_the_record"/>
  <testcase classname="tests.test_9078_record_written_by_production_path"
            name="test_the_public_capture_path_writes_the_epistemic_layer">
    <skipped type="pytest.xfail" message="the fold refuses captured Points"/>
  </testcase>
  <testcase classname="tests.test_9555_narrative_carrier"
            name="test_the_public_capture_path_lands_the_narrative_in_the_record"/>
  <testcase classname="tests.test_9567_record_capstone"
            name="test_D8_the_artifact_restores_into_a_scratch_record_and_the_falsifier_fires"/>
</testsuite></testsuites>"""

#: ⛔ THE `xfail` QUARANTINE (#11429 review cycle 3): D8 is PRESENT by name but
#: produced no verdict. Every other rule is satisfied — both armed files ran,
#: nothing counted as a real skip, nothing failed — so a gate that asked only
#: "does a testcase with this name exist" certified it, exit 0. `xfail` is the
#: ordinary way a flaky leg is quarantined, and this leg runs a second container
#: over the network, so it is the most likely thing anyone would quarantine. The
#: xfail exclusion above is right for the ARMED legs (one carries a measured
#: xfail); it must not extend to a REQUIRED case.
_JUNIT_D8_XFAILED = """<testsuites><testsuite name="pytest" tests="4" failures="0" \
 errors="0" skipped="1">
  <testcase classname="tests.test_9078_record_written_by_production_path"
            name="test_the_public_capture_path_writes_the_record"/>
  <testcase classname="tests.test_9078_record_written_by_production_path"
            name="test_the_public_capture_path_writes_the_epistemic_layer"/>
  <testcase classname="tests.test_9555_narrative_carrier"
            name="test_the_public_capture_path_lands_the_narrative_in_the_record"/>
  <testcase classname="tests.test_9567_record_capstone"
            name="test_D8_the_artifact_restores_into_a_scratch_record_and_the_falsifier_fires">
    <skipped type="pytest.xfail" message="flaky: second container"/>
  </testcase>
</testsuite></testsuites>"""

#: One leg deselected out of the run — the Postgres proof never happened.
_JUNIT_DESELECTED = """<testsuites><testsuite name="pytest" tests="1" \
 failures="0" errors="0" skipped="0">
  <testcase classname="tests.test_9078_record_written_by_production_path"
            name="test_the_public_capture_path_writes_the_record"/>
</testsuite></testsuites>"""

#: ⛔ Two files — but not the two this job arms. A gate that counted DISTINCT
#: files (`len(armed_files) >= 2`) would certify this; requiring the SET does not
#: (PR #9862 review round 4). The third module is a real one from another lane.
_JUNIT_WRONG_FILES = """<testsuites><testsuite name="pytest" tests="2" failures="0" \
 errors="0" skipped="0">
  <testcase classname="tests.test_9078_record_written_by_production_path"
            name="test_the_public_capture_path_writes_the_record"/>
  <testcase classname="tests.test_9664_capstone"
            name="test_the_public_capture_path_lands_the_narrative_in_the_record"/>
</testsuite></testsuites>"""

#: A red leg (the ordinary failing case).
_JUNIT_FAILED = """<testsuites><testsuite name="pytest" tests="3" failures="1" \
 errors="0" skipped="0">
  <testcase classname="tests.test_9078_record_written_by_production_path"
            name="test_the_public_capture_path_writes_the_record">
    <failure message="AssertionError">boom</failure>
  </testcase>
  <testcase classname="tests.test_9555_narrative_carrier"
            name="test_the_public_capture_path_lands_the_narrative_in_the_record"/>
</testsuite></testsuites>"""

#: pytest collected nothing (a bad `-k`, a broken module): nothing certified.
#: ⛔ DELIBERATELY NOT FILLED with the DoD legs — its whole subject is `tests="0"`,
#: so filling it would make the fixture non-empty and destroy the falsifier it
#: exists for (#11429 review cycle 5 suggested filling it; refusing that is why a
#: finding is verified before it is applied).
_JUNIT_EMPTY = """<testsuites><testsuite name="pytest" tests="0" failures="0" \
 errors="0" skipped="0"/></testsuites>"""

_D8_NAME = "test_D8_the_artifact_restores_into_a_scratch_record_and_the_falsifier_fires"
_D10_NAME = "test_D10_a_record_table_without_its_policy_fails_closed"


def _capstone_d_leg_names() -> list[str]:
    """Every DoD leg the capstone FILE defines, read from its source.

    Read rather than restated, for the same reason the gate reads it (#11429
    review cycle 4): a hand-maintained list is how eleven of twelve legs stayed
    invisible, and a fixture that drifted from the file would red for a reason
    that has nothing to do with the rule it is testing.
    """
    tree = ast.parse((REPO_ROOT / CAPSTONE_FILE).read_text(encoding="utf-8"))
    return [node.name for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_D")]


_OUTCOME_LEG_MODULE = "test_17571_talking_point_outcomes"
_OUTCOME_CASE_NAMES = (
    "test_pg_outcome_concurrency_lock_wait_and_single_slot_pool",
    "test_pg_outcome_require_read_committed_all_five_sites",
    "test_pg_outcome_conflict_immutability_and_append_only",
    "test_pg_outcome_atomic_rollback_and_pre_commit_guards",
    "test_pg_outcome_stray_event_collision_and_projection_control",
    "test_pg_outcome_cqrs_projection_independence_and_reconciled_fold",
    "test_pg_outcome_locked_quota_recheck_and_denial_handoff",
    "test_pg_outcome_graph_restore_and_cross_tenant_isolation",
)


def _fill_d_legs(xml: str, *, omit: tuple[str, ...] = (), omit_outcome: tuple[str, ...] = ()) -> str:
    """Add a GREEN `<testcase>` for every DoD and required outcome leg not already named.

    ⛔ THE FIXTURES MUST CARRY THE WHOLE SET. The gate requires every `test_D*`
    leg by name, so a fixture that names only D8 now reds for the eleven legs it
    omits — which would make each falsifier below pass for the wrong reason and
    stop discriminating. `omit` is how a fixture says "this one leg is the
    subject": the rest stay green so the only possible problem is the rule under
    test.
    """
    extra_lines = [
        '  <testcase classname="tests.test_9567_record_capstone"\n'
        f'            name="{name}"/>'
        for name in _capstone_d_leg_names()
        if name not in omit and f'name="{name}"' not in xml
    ]
    extra_lines.extend(
        f'  <testcase classname="tests.{_OUTCOME_LEG_MODULE}"\n'
        f'            name="{name}"/>'
        for name in _OUTCOME_CASE_NAMES
        if name not in omit_outcome and f'name="{name}"' not in xml
    )
    if not extra_lines:
        return xml
    cases = "\n".join(extra_lines)
    filled = xml.replace("</testsuite></testsuites>",
                         cases + "\n</testsuite></testsuites>")
    match = re.search(r'tests="(\d+)"', filled)
    assert match is not None, (
        "the fixture lost its `tests=` attribute — re-anchor this helper instead "
        "of deleting it (the gate reads that attribute)")
    total = int(match.group(1)) + len(extra_lines)
    return filled[:match.start()] + f'tests="{total}"' + filled[match.end():]


#: ⛔ FILL EVERY OTHERWISE-GREEN FIXTURE WITH THE WHOLE DoD SET (#11429 review
#: cycle 4). Each of these asserts a verdict that must be attributable to ONE
#: rule; without the other eleven legs present, "exit 1" would also mean "eleven
#: legs were missing", and the falsifier would no longer prove anything about the
#: rule it names.
_JUNIT_GREEN = _fill_d_legs(_JUNIT_GREEN)
_JUNIT_REAL_SKIP = _fill_d_legs(_JUNIT_REAL_SKIP)
_JUNIT_ONE_FILE = _fill_d_legs(_JUNIT_ONE_FILE)
_JUNIT_WRONG_FILES = _fill_d_legs(_JUNIT_WRONG_FILES)
_JUNIT_XFAIL = _fill_d_legs(_JUNIT_XFAIL)
_JUNIT_D8_XFAILED = _fill_d_legs(_JUNIT_D8_XFAILED)
_JUNIT_D8_QUARANTINED = _fill_d_legs(_JUNIT_D8_QUARANTINED, omit=(_D8_NAME,))
#: Filled LATE (the helper is defined below them) so each keeps ONE cause: measured
#: unfilled, these carried 13/13 problems instead of 1, and a later `any()` -> `==`
#: tightening would silently assert about the missing legs (#11429 review cycle 5).
#: `_JUNIT_EMPTY` is the deliberate exception — see its own note.
_JUNIT_DESELECTED = _fill_d_legs(_JUNIT_DESELECTED)
_JUNIT_FAILED = _fill_d_legs(_JUNIT_FAILED)

#: One DoD leg deselected, D8 green — the `-k "not D10"` shape (#11429 review
#: cycle 4). D10 `DROP POLICY`s on the live record, so it is the leg most likely
#: to be quarantined; before the derived rule it CERTIFIED (exit 0).
_JUNIT_D10_DESELECTED = _fill_d_legs(
    """<testsuites><testsuite name="pytest" tests="3" failures="0" \
 errors="0" skipped="0">
  <testcase classname="tests.test_9078_record_written_by_production_path" \
            name="test_the_public_capture_path_writes_the_record"/>
  <testcase classname="tests.test_9078_record_written_by_production_path" \
            name="test_the_public_capture_path_writes_the_epistemic_layer"/>
  <testcase classname="tests.test_9555_narrative_carrier" \
            name="test_the_public_capture_path_lands_the_narrative_in_the_record"/>
</testsuite></testsuites>""",
    omit=(_D10_NAME,))

#: ⛔ A REQUIRED LEG'S NAME IN A FOREIGN MODULE (#11429 review cycle 6): every DoD
#: leg is green EXCEPT that D8's case lives in another module — the shape
#: `--deselect tests/test_9567_record_capstone.py::test_D8_…` plus a same-named stub
#: elsewhere produces. pytest allows the name in both modules, so only the module
#: check can see it.
_JUNIT_D8_IN_FOREIGN_MODULE = re.sub(
    r'classname="tests\.test_9567_record_capstone"(\s+)name="'
    + re.escape(_D8_NAME) + r'"/>',
    r'classname="tests.test_9999_elsewhere"\1name="' + _D8_NAME + r'"/>',
    _JUNIT_GREEN, count=1)
assert _JUNIT_D8_IN_FOREIGN_MODULE != _JUNIT_GREEN, (
    "the D8 stub was not found in _JUNIT_GREEN — re-anchor this fixture")


def _run_leg_gate(tmp_path, xml: str, script: Path | None = None):
    """Run the arm gate as a PROCESS over one fixture XML."""
    path = tmp_path / "junit.xml"
    path.write_text(xml, encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(script or RECORD_LEG_GATE), str(path)],
        capture_output=True, text=True, timeout=120)


def _gate_errors(result) -> list[str]:
    return [line for line in result.stdout.splitlines()
            if line.startswith("::error::")]


def test_the_arm_gate_reds_on_a_real_skip_and_names_it(tmp_path):
    """#9551's defect, executable: a skipped armed leg must FAIL the check.

    The skip is the ONLY problem in an otherwise green run, so this asserts the
    exact problem list — which is what makes the pin discriminating: a gate that
    lost the skip clause reports `[]` and exits 0, and this test reds (proven
    mechanically by `test_deleting_the_skip_clause_...` below).
    """
    result = _run_leg_gate(tmp_path, _JUNIT_REAL_SKIP)

    assert result.returncode == 1, (
        "the gate certified a run in which BOTH Postgres legs skipped — the "
        f"exact defect #9551 exists to remove:\n{result.stdout}")
    assert _gate_errors(result) == [
        "::error::2 leg(s) SKIPPED — the record database did not arm, or the "
        "driver is missing (#9551)"], _gate_errors(result)
    assert "skipped=2" in result.stdout and "armed_capture_legs=3" in result.stdout, (
        "the gate must report the counts it decided on, not just its verdict")


def test_the_arm_gate_reds_when_only_ONE_FILE_contributed_legs(tmp_path):
    """⛔ The hole a flat leg count cannot see (PR #9862 review round 3).

    The job now runs two files. `MIN_ARMED_LEGS = 2` was satisfied by three legs
    from ONE file, so both of the four-layer proof's legs could be deselected and
    the gate would still certify the run — a silent reopening of #9551's exact
    defect, reachable by editing only the pytest argument list. The fixtures use
    the real module classnames, so `from_files` is the discriminating number.
    """
    result = _run_leg_gate(tmp_path, _JUNIT_ONE_FILE)
    assert result.returncode == 1, (
        "the gate certified a run in which a whole FILE's armed legs never ran:\n"
        f"{result.stdout}")
    errors = _gate_errors(result)
    assert any("no armed capture leg ran from "
               "test_9078_record_written_by_production_path" in line
               for line in errors), errors
    assert "from_files=1" in result.stdout, result.stdout


def test_the_arm_gate_reds_when_the_WRONG_two_files_contributed(tmp_path):
    """A distinct-file COUNT is the same defect one level down (round 4).

    `len(armed_files) >= 2` is satisfied by any two modules. The requirement is
    the SET this job arms, so a run whose second file is some other suite's is a
    certificate for nothing — the carrier's legs never executed.
    """
    result = _run_leg_gate(tmp_path, _JUNIT_WRONG_FILES)
    assert result.returncode == 1, result.stdout
    errors = _gate_errors(result)
    assert any("test_9555_narrative_carrier" in line for line in errors), errors
    assert "from_files=2" in result.stdout, result.stdout


def test_the_arm_gate_reds_when_the_D8_drill_is_QUARANTINED(tmp_path):
    """⛔ The `-k "not D8"` route (#11429 review cycle 2).

    Every other rule is satisfied: both armed files ran, nothing skipped, nothing
    failed, and the capstone FILE is still named in the job's pytest argument
    list. That is precisely what quarantining a flaky leg looks like, and it must
    not certify — D8 is the only restore drill on any CI leg.
    """
    result = _run_leg_gate(tmp_path, _JUNIT_D8_QUARANTINED)

    assert result.returncode == 1, (
        "the gate certified a run in which the D8 drill was deselected — a `-k` "
        f"filter hides it:\n{result.stdout}")
    errors = _gate_errors(result)
    assert any("required leg test_D8_" in line for line in errors), errors


def test_the_arm_gate_reds_on_any_deselected_dod_leg_not_just_d8(tmp_path):
    """⛔ One enumerated entry was the SAME defect one `-k` away (#11429 cycle 4).

    `REQUIRED_CASES` held only D8, so `-k "not D10"` — which deselects the drill
    that `DROP POLICY`s on the live record and re-applies the tenancy migration to
    repair it, i.e. the leg most likely to be quarantined — recorded no skip and
    passed every other rule. Measured before the derived rule: exit 0, CERTIFIED.
    The required set is now read from the capstone's own source, so every DoD leg
    is protected and a leg added later needs no second edit here.

    Mutation: restrict the derived set back to D8 -> RED on this test, green on the
    previous one — which is exactly the asymmetry that made this a finding.
    """
    result = _run_leg_gate(tmp_path, _JUNIT_D10_DESELECTED)

    assert result.returncode == 1, (
        "the gate certified a run in which D10 was deselected — only an "
        f"enumerated D8 was protected:\n{result.stdout}")
    errors = _gate_errors(result)
    assert any("test_D10_" in line for line in errors), errors
    assert not any("test_D8_" in line for line in errors), (
        f"D8 was present in this fixture, so it must not be named as missing: {errors}")


def test_the_arm_gate_reds_when_a_dod_leg_is_DELETED_from_the_capstone(tmp_path):
    """⛔ A required set derived ONLY from the artifact is circular (#11429 cycle 5).

    The rule exists to stop a DoD leg vanishing, but it read the leg list from the
    capstone itself — so deleting the `def test_D10_…` line deleted the
    REQUIREMENT with it. Measured on a mirror with every remaining leg green, both
    armed files present and 0 skips: exit 0, no `::error::`. Renaming the leg had
    the same effect. `EXPECTED_CAPSTONE_LEGS` is the static half that catches it;
    the derivation still protects a leg ADDED later.

    Mutation: drop the static tuple from `decide()`'s union -> RED here, and the
    `-k "not D10"` test stays green (it is caught by the derived half).
    """
    source = (REPO_ROOT / CAPSTONE_FILE).read_text(encoding="utf-8")
    mutant = source.replace(f"def {_D10_NAME}(", "def _no_longer_a_dod_leg(")
    assert mutant != source, (
        f"could not rename {_D10_NAME} in {CAPSTONE_FILE} — re-anchor this "
        "falsifier rather than deleting it")

    mirror = tmp_path / "repo"
    (mirror / ".github" / "scripts").mkdir(parents=True)
    (mirror / "tests").mkdir()
    (mirror / "tests" / CAPSTONE_FILE.split("/")[-1]).write_text(
        mutant, encoding="utf-8")
    gate = mirror / ".github" / "scripts" / RECORD_LEG_GATE.name
    gate.write_text(RECORD_LEG_GATE.read_text(encoding="utf-8"), encoding="utf-8")

    result = _run_leg_gate(tmp_path, _JUNIT_D10_DESELECTED, script=gate)

    assert result.returncode == 1, (
        "the gate certified a run after a DoD leg was DELETED from the capstone — "
        f"the required set vanished with the leg it protects:\n{result.stdout}")
    errors = _gate_errors(result)
    assert any(_D10_NAME in line for line in errors), (
        f"expected the deleted leg to be named: {errors}")


def test_the_arm_gate_requires_the_leg_from_the_capstone_MODULE(tmp_path):
    """⛔ A same-named case in another module must not satisfy a required leg.

    The gate was module-aware for ARMED legs but matched a required DoD leg on its
    NAME alone, so `--deselect tests/test_9567_record_capstone.py::test_D8_…` plus
    a same-named stub in any other file the job runs CERTIFIED (measured, exit 0).
    pytest permits the same function name in several modules, so nothing else
    objects — the gate has to say WHERE the leg must live (#11429 review cycle 6).

    Mutation: revert `present` to name-only -> RED here.
    """
    result = _run_leg_gate(tmp_path, _JUNIT_D8_IN_FOREIGN_MODULE)

    assert result.returncode == 1, (
        "a required leg was satisfied by a case in the WRONG module:"
        f"\n{result.stdout}")
    errors = _gate_errors(result)
    assert any(_D8_NAME in line and "did not run in test_9567_record_capstone" in line
               for line in errors), errors
    assert any("another module" in line for line in errors), (
        f"the message should name the decoy, so the reader is not sent hunting: {errors}")


def test_the_arm_gate_passes_a_green_armed_run(tmp_path):
    """The other direction: a certified run must not be red (a gate that cannot
    pass is indistinguishable from a broken job)."""
    result = _run_leg_gate(tmp_path, _JUNIT_GREEN)

    assert result.returncode == 0, result.stdout
    assert _gate_errors(result) == [], _gate_errors(result)


def test_the_arm_gate_reds_on_a_quarantined_required_case(tmp_path):
    """⛔ An `xfail` on D8 must not certify (#11429 review cycle 3).

    The gate excludes `type="pytest.xfail"` from its skip count so a measured
    engine xfail on an ARMED leg does not red the job. Composed with a
    name-presence test for `REQUIRED_CASES`, that certified a run in which the
    record's only restore drill never produced a verdict — one line away from the
    hole `REQUIRED_CASES` was added to close. A required case must have RUN, not
    merely appear.
    """
    result = _run_leg_gate(tmp_path, _JUNIT_D8_XFAILED)

    assert result.returncode == 1, (
        "the gate certified a run in which the D8 drill was xfail-quarantined — "
        f"it produced no verdict:\n{result.stdout}")
    errors = _gate_errors(result)
    assert any("required leg test_D8_" in line for line in errors), errors


def test_the_arm_gate_tolerates_a_strict_xfail(tmp_path):
    """A `pytest.xfail` is not a skip-for-lack-of-a-database.

    One armed leg carries a strict xfail pinned to a MEASURED engine defect, and
    xfail is counted in the suite's `skipped` attribute — so this pins that the
    gate counts SKIPPED TESTCASES and excludes `type="pytest.xfail"`, or the
    required check would red on the day the engine defect returns.
    """
    result = _run_leg_gate(tmp_path, _JUNIT_XFAIL)

    assert result.returncode == 0, result.stdout
    assert "xfailed=1" in result.stdout and "skipped=0" in result.stdout, (
        result.stdout)


def test_the_arm_gate_reds_on_a_failure_a_deselect_and_an_empty_run(tmp_path):
    """The three other ways the run certifies nothing, each named."""
    failed = _run_leg_gate(tmp_path, _JUNIT_FAILED)
    assert failed.returncode == 1, failed.stdout
    assert any("failing/erroring" in line for line in _gate_errors(failed)), (
        _gate_errors(failed))

    deselected = _run_leg_gate(tmp_path, _JUNIT_DESELECTED)
    assert deselected.returncode == 1, deselected.stdout
    assert any("deselected" in line for line in _gate_errors(deselected)), (
        _gate_errors(deselected))

    empty = _run_leg_gate(tmp_path, _JUNIT_EMPTY)
    assert empty.returncode == 1, empty.stdout
    assert any("0 tests collected" in line for line in _gate_errors(empty)), (
        _gate_errors(empty))


def test_the_arm_gate_refuses_to_pass_on_a_missing_or_unreadable_xml(tmp_path):
    """No XML (or an unparseable one) is NOT "no problems found".

    The step this replaced had the missing-file branch inline and the parse
    inside the same heredoc: a parse that never ran would have exited 0 with no
    output, i.e. a silent pass — the rendering-vs-result failure the gate
    exists to refuse. Exit 2 is "nothing was certified", never 0.
    """
    missing = subprocess.run(
        [sys.executable, str(RECORD_LEG_GATE), str(tmp_path / "absent.xml")],
        capture_output=True, text=True, timeout=120)
    assert missing.returncode == 2, missing.stdout
    assert any("no junit XML" in line for line in _gate_errors(missing)), (
        _gate_errors(missing))

    garbage = _run_leg_gate(tmp_path, "<testsuites><testsuite tests=")
    assert garbage.returncode == 2, garbage.stdout
    assert any("unreadable junit XML" in line for line in _gate_errors(garbage)), (
        _gate_errors(garbage))


def test_deleting_the_skip_clause_reds_the_arm_gate(tmp_path):
    """⚠️ The mutation #9772's review used as PROOF, kept as an executable pin.

    The review showed that removing

        if skipped:
            problems.append(f"{skipped} leg(s) SKIPPED — ...")

    from the old inline step left both substring pins green AND the job green on
    a skipped leg. That mutation is applied here instead of argued: the mutated
    script is run on the SAME `_JUNIT_REAL_SKIP` fixture and must exit 0 (i.e.
    the mutation is a real behaviour change, not a syntax error), which is what
    makes `test_the_arm_gate_reds_on_a_real_skip_and_names_it` bind to that
    clause specifically rather than to the fixture happening to fail.

    If the clause's shape moves, this test fails LOUDLY at the anchor rather
    than silently mutating nothing — a mutation test that mutates nothing is
    the vacuity it is supposed to disprove.
    """
    source = RECORD_LEG_GATE.read_text(encoding="utf-8")
    start = source.find("    if skipped:")
    end = source.find("    missing_files = sorted(ARMED_LEG_FILES - set(armed_files))")
    assert start != -1 and end > start, (
        "the skip clause moved — re-point this mutation test at it instead of "
        "deleting the proof that the pin discriminates")
    # ⛔ THE COPY MUST KEEP THE SCRIPT'S OWN LAYOUT. The gate resolves the
    # capstone by `Path(__file__).resolve().parents[2] / "tests" / …`, and fails
    # CLOSED when it cannot read it — correct, but it means a bare copy in
    # /tmp reds for "cannot read the capstone" instead of for the deleted clause,
    # and this proof would silently stop proving anything. Mirror `repo/` so the
    # mutation is the ONLY difference between the two runs.
    mirror = tmp_path / "repo"
    (mirror / ".github" / "scripts").mkdir(parents=True)
    (mirror / "tests").mkdir()
    (mirror / "tests" / CAPSTONE_FILE.split("/")[-1]).write_text(
        (REPO_ROOT / CAPSTONE_FILE).read_text(encoding="utf-8"), encoding="utf-8")
    mutated = mirror / ".github" / "scripts" / "record-postgres-leg-gate.py"
    mutated.write_text(source[:start] + source[end:], encoding="utf-8")

    result = _run_leg_gate(tmp_path, _JUNIT_REAL_SKIP, script=mutated)

    assert result.returncode == 0, (
        "deleting the zero-skip clause did NOT change the verdict, so the "
        f"clause is not what reds a skipped leg:\n{result.stdout}")
    assert _gate_errors(result) == [], _gate_errors(result)


def test_the_arm_gate_is_a_file_the_job_calls_never_an_inline_heredoc():
    """The step's decision must live in the tested file — this is the pointer.

    `test_ci_arms_the_record_against_a_real_postgres` pins that the job CALLS
    it; this pins that the file it calls is the one exercised above (a rename in
    one place and not the other is how a tested decision silently stops being
    the decision that runs).
    """
    assert RECORD_LEG_GATE.is_file(), (
        f"{RECORD_LEG_GATE} is missing — the armed leg's zero-skip assertion "
        "has no tested home again")
    spec = importlib.util.spec_from_file_location(
        "record_postgres_leg_gate", RECORD_LEG_GATE)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader, RECORD_LEG_GATE
    spec.loader.exec_module(module)
    assert callable(module.decide) and callable(module.main), (
        "the gate script exposes no `decide`/`main` — a module whose logic is "
        "unreachable cannot be tested against a fixture, which is the whole "
        "point of moving it out of the YAML")
    # ⛔ BY NAME, not by count: a flat leg count was satisfiable with a whole
    # file's legs deselected, and a COUNT of distinct files is the same defect one
    # level down (two files that are not these two would pass). The set is a
    # property of the JOB's pytest argument list, so adding a third file there
    # means re-deriving this, not retyping it.
    assert frozenset({
        "test_9078_record_written_by_production_path",
        "test_9555_narrative_carrier",
    }) == module.ARMED_LEG_FILES, (
        "the armed FILE SET moved — the job arms the four-layer proof and R7's "
        "narrative carrier, so a third file needs the fixtures re-derived rather "
        "than the set retyped")
    _name, job = _record_ci_job()
    called = [str(step.get("run", "")) for step in (job.get("steps") or [])]
    assert any(RECORD_LEG_GATE.name in run for run in called), (
        f"no step of the armed job calls {RECORD_LEG_GATE.name} — the tested "
        "decision is not the decision that runs")


@pytest.mark.parametrize("mode", ["absent", "wrong_module", "skipped", "xfailed"])
def test_the_arm_gate_enforces_required_outcome_legs_by_module(tmp_path, mode):
    target = _OUTCOME_CASE_NAMES[0]
    if mode == "absent":
        xml = _fill_d_legs(
            _JUNIT_GREEN.replace(
                f'  <testcase classname="tests.{_OUTCOME_LEG_MODULE}"\n'
                f'            name="{target}"/>\n',
                "",
            ),
            omit_outcome=(target,),
        )
    elif mode == "wrong_module":
        xml = _JUNIT_GREEN.replace(
            f'classname="tests.{_OUTCOME_LEG_MODULE}"\n            name="{target}"',
            f'classname="tests.test_9999_elsewhere"\n            name="{target}"',
        )
    elif mode == "skipped":
        xml = _JUNIT_GREEN.replace(
            f'  <testcase classname="tests.{_OUTCOME_LEG_MODULE}"\n'
            f'            name="{target}"/>',
            f'  <testcase classname="tests.{_OUTCOME_LEG_MODULE}"\n'
            f'            name="{target}"><skipped type="pytest.skip" message="skip"/></testcase>',
        )
    else:
        xml = _JUNIT_GREEN.replace(
            f'  <testcase classname="tests.{_OUTCOME_LEG_MODULE}"\n'
            f'            name="{target}"/>',
            f'  <testcase classname="tests.{_OUTCOME_LEG_MODULE}"\n'
            f'            name="{target}"><skipped type="pytest.xfail" message="xfail"/></testcase>',
        )
    assert xml != _JUNIT_GREEN
    result = _run_leg_gate(tmp_path, xml)
    assert result.returncode == 1, result.stdout
    errors = _gate_errors(result)
    assert any(target in line and _OUTCOME_LEG_MODULE in line for line in errors), errors
    if mode == "wrong_module":
        assert any("another module" in line for line in errors), errors
