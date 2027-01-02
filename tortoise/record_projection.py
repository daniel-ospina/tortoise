"""Interface A — the record projection: journal → Postgres, total and idempotent.

WHY THIS MODULE EXISTS
======================
`docs/architecture/STORAGE-ARCHITECTURE.md` §2.0 (owner, 2026-10-08) makes
**Postgres the system of record for every layer** and FalkorDB a **derived hot
cache**. §3 states the invariant that makes that safe:

    derived tables  =  replay(the journal)

`tortoise/projection/` already *is* a replay of the journal — into FalkorDB.
It is therefore the **derived cache's** fold, and a cache rebuilt from a cache
proves nothing. This module is the **record's own** fold (Interface A, epic
`#7879` item 3, issue **#7969**): the same journal, replayed into Postgres.

The issue states four properties, and each is a property of this module rather
than an aspiration:

1. **Every journal event type has a defined Postgres mutation.** Every record
   type in :data:`RECORD_MUTATIONS` carries one — a node materialization, a
   targeted patch, a delete, a relation upsert, or an explicit
   :class:`NoRecordEffect` **with a written reason**.
2. **Idempotent** — a second replay of the same journal produces the same
   record. Every mutation is written so that re-applying it is a no-op: node
   upserts are `ON CONFLICT … DO UPDATE SET` (same values ⇒ same row), patches
   are `UPDATE … SET` to absolute values, deletes are `DELETE`. The journal
   position is *also* recorded (`public.journal_event`, keyed on
   `(org_id, graph_id, seq)`) so the record can say which records it consumed.
3. **Total** — an event with no handler is a **failure, not a skip**. This is
   `#5285`'s rule, applied to the record's destination. `#3585`'s non-folded
   collector made the *graph* fold fail closed; this module is the record's
   equivalent, and it fails at the same place for the same reason: **two
   equally incomplete projections compare equal**, so a fold that silently
   skips an event manufactures a vacuous green.
4. **A field is PRIMARY iff the journal carries it** (§3's per-write test).
   The projection is where that rule becomes executable, so the property→column
   decision is **read from the schema on disk**, never restated here: a property
   with a column is written, a property the schema refuses (the EP-scalar
   carve-out) is **never** written, and a property with neither a column nor a
   carve-out lands in the table's declared `props` tail. A DERIVED value can
   therefore not become authoritative through this door — the schema's
   `chk_*_props_no_derived` CHECK is the backstop, and this module does not rely
   on it being the first line.

WHAT THIS MODULE DELIBERATELY IS NOT
====================================
* **Not the write chokepoint.** §2.3/Interface C is `#7951` — one live path that
  appends the journal, applies the record projection and applies the cache
  projection. This module is the *second* step of that path; it does not route
  live writes.
* **Not the cache projection.** Record → FalkorDB is `#7971` (Interface B).
* **Not a second declaration of the placement table.** `#7968`'s
  `tests/test_record_schema_placement.py` pins §17.5's table to the SQL; this
  module consumes the SQL.
* **No migration-safety apparatus.** Owner scope ruling 2026-10-10: the only
  customer is the dogfood instance. No dual-write, backfill, cutover or
  rollback-parity surface appears here, and none should be added.

TENANCY IS A PER-CALL ARGUMENT AT THIS LAYER, NEVER AMBIENT
===========================================================
Every layer row is keyed by `(org_id, graph_id)` with a foreign key to
`public.graphs`. Both are **required keyword arguments** of every entry point
here (:func:`mutations_for`, :func:`replay_plan`, :func:`replay`), and of the
seam that drives them (`record_writer.RecordWriter.write`, #9194): at this
layer there is deliberately no module-level default, no ContextVar and no
environment fallback. `test_this_module_has_no_ambient_tenant_READER` executes
the half of that a scan can execute — no environment reader and no
`contextvars` — while the parameter half (each coordinate required on its own)
is executed by the refusal leg in `tests/test_record_projection.py` for these
three entry points, and by
`test_the_seam_refuses_a_call_that_cannot_name_its_tenant` for
`RecordWriter.write` / `write_records`, which is what a production caller
touches. What defeats the SCAN, and only the scan, is an ACTIVE obfuscated
read (`org_id = getattr(os, "environ").get("TORTOISE_RECORD_ORG_ID") or
org_id`, `__import__("os")`): spelled that way it still reds the same value
legs as the plain spelling (measured, three of them) — while a DORMANT
spelling of it defeats both, like any dormant read (measured, all green). What
escapes BOTH instruments is a read that never fires on a fixture path — a
body-local fallback to a module constant (`org_id = org_id or
_DEFAULT_TENANT[0]`, signature still required), or a carrier DEFINED ELSEWHERE
(a `ContextVar` imported from another module — for the record's tenant,
`record_writer.use_record_tenant`, whose production caller #9192 installed in
`mcp_auth.OrgResolutionMiddleware`): the scan parses THIS file only, so a read
of that carrier here is invisible to it, and no fixture in this file arms one.
Measured: all legs stay green on both. A signature default, however, IS
caught — by the refusal leg on these entry points, and by the seam leg on
`RecordWriter.write` / `write_records`. These limits are SUMMARISED here and
MEASURED in `tests/test_record_projection.py`, except the signature one, which
is pinned in both test files.

The reason is the failure mode, not taste. The hosted lane builds one SDK per
tenant graph and its capture executor is process-wide, so a tenant resolved
from anything process-global files tenant A's rows under tenant B **with no
error** — the row is well-formed and the FK only checks that the graph exists.
An environment pair is not a mitigation for that: env is process-global, so it
is the same single value for every tenant the process serves. A caller that
cannot name its tenant must refuse.

⚠️ WHERE THE AMBIENT CARRIER ARRIVES, and this module cannot see it (its scan
parses ONE file). The surface #9192 names is `record_writer.use_record_tenant`,
a ContextVar with a `TORTOISE_RECORD_ORG_ID`/`_GRAPH_ID` fallback for a
SINGLE-TENANT deployment. On this tree it EXISTS — the carrier landed in #9231
(`tortoise/record_writer.py`: `_RECORD_TENANT`, `use_record_tenant()`,
`record_tenant()`) — and #9192 supplied the two halves it was missing:

* **The production caller.** `mcp_auth.OrgResolutionMiddleware.dispatch`
  enters `record_writer.use_record_tenant(org_id, graph_id)` around
  `call_next`, from the `(org_id, graph_id)` that lane already resolves per
  request — so a write anywhere under the request, on the loop or on a
  context-copying pool worker, is filed under the REQUEST's tenant. It is
  installed only when the resolution NAMED a graph, and only on the
  CONTROL-PLANE lane: the self-host registry's `graph_id` is a Falkor `g_<hex>`
  node id with no `public.graphs` row, so installing it would be a row the FK
  cannot satisfy. Since #10025 an org-wide credential is no longer outside
  that: its tenant is read from `default_graph_id`, the org's active
  `kind='default'` `public.graphs` row that `20261028000001` materializes and
  provisioning mints (`supabase_control.ensure_default_graph_row`), and an org
  with no such row still refuses (`no_tenant`) rather than guessing. The
  hosted REST lane carries the SAME pair by value rather than through this
  `ContextVar` — `hosted_api._data_sdk` → `sdk._bind_record_tenant` — which is
  the seam its `TortoiseSDK` reads. Since #10046 every request credential is
  named on that lane too (`hosted_api._session_user_org` and
  `tortoise.oauth.resolve_oauth_access_token` stamp the same
  `default_graph_id`). The lanes that build their OWN SDK — the background
  indexing jobs and the seed runners — are wired since #10047
  (`hosted_api._bind_default_graph_record_tenant`, same `record_tenant_for`
  answer, org default graph by construction).
* **The arming gate.** `record_tenant()` reads the `ContextVar` first and
  consults the env pair ONLY when the deployment declared itself single-tenant
  (`record_writer.single_tenant_declared()` → `TORTOISE_RECORD_SINGLE_TENANT`,
  default ABSENT = multi-tenant). Undeclared, the pair is ignored: the armed
  write is refused and counted `no_tenant`, never filed under a process-global
  value. So "scope wins over env" is now a fail-closed rule, not a precedence
  convention — the failure mode left is a named refusal.

The precedence this layer implements is unchanged — **scope always wins**, a
half-configured pair is refused rather than completed — and the arming surface
is pinned in `tests/test_9192_tenant_armed_by_request.py`
(`test_an_undeclared_process_refuses_the_environment_tenant`,
`test_a_declared_single_tenant_deployment_still_arms_by_env`). The regression
pins for THIS layer remain `test_two_tenants_in_one_process_do_not_cross_write`
and `test_two_tenants_through_the_seam_never_cross_write`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import re
import sys
import threading
import time
import unicodedata
import weakref
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

if TYPE_CHECKING:
    from tortoise.source_identity import SourceEditIdentity

__all__ = [
    "GRAPH_TIER",
    "JOURNAL_EVENT_TYPES",
    "NARRATIVE_RECORD_TYPE",
    "NARRATIVE_TABLE",
    "PACKAGED_MIGRATIONS",
    "PLAN_BUILD_PHASE_ATTR",
    "RECORD_MUTATIONS",
    "RECORD_ONLY_TIER",
    "ROLE_POSTURE_SQL",
    "SIMPLE_QUERY_MULTI_STATEMENT_CAPABILITY",
    "TENANT_GUC",
    "TENANT_GUC_PROLOGUE_SQLS",
    "TENANT_GUC_PROLOGUE_WARM_SQLS",
    "TENANT_GUC_SCOPE_SQL",
    "TENANT_GUC_SCOPE_WARM_SQL",
    "TENANT_GUC_SQL",
    "TENANT_GUC_WARM_SQL",
    "TENANT_SCOPE_SQL",
    "THE_RECORD_TABLES",
    "TURNS_RECORD_TYPE",
    "TURNS_SNAPSHOT_KEYS",
    "TURNS_SNAPSHOT_OPTIONAL_KEYS",
    "TURNS_SNAPSHOT_UNATTESTABLE_KEYS",
    "JournalPositionCollision",
    "OutcomeSinkCollisionError",
    "RecordProjectionError",
    "RecordStatementError",
    "RefusedJournalOperation",
    "ReplayReport",
    "UnknownJournalRecordType",
    "column_types",
    "jsonb_columns",
    "mutations_for",
    "refused_props_names",
    "replay",
    "replay_plan",
    "scope_connection",
    "snake",
    "table_columns",
    "to_dollar_placeholders",
]

REPO_ROOT = Path(__file__).resolve().parent.parent

_LOGGER = logging.getLogger(__name__)

RECORD_MIGRATIONS: tuple[str, ...] = (
    # THE REGISTRY, not merely the set of files that shape a column. Every
    # `*_record_*.sql` the wheel ships must be named here — both directions are
    # pinned by `tests/test_9231_record_migrations_trigger.py` — because the
    # FILENAME is the only total partition of "is this the record's schema".
    # `tests/test_record_projection.py` infers the same set from the SQL's
    # SHAPE, which is a heuristic over spellings: a column added by a spelling
    # it does not recognise (an `ALTER` inside a `DO` block, `ADD` without
    # `COLUMN`) would be shipped by the wheel and read by nobody, with nothing
    # red. An entry that contributes no column therefore still belongs here.
    "20261012000001_record_event_stream.sql",
    "20261012000002_record_semantic.sql",
    "20261012000003_record_epistemic.sql",
    "20261012000004_record_procedural.sql",
    # The erasure RPC (#7968, PR #8179 review P2): a SECURITY DEFINER function,
    # so it contributes NO column to `table_columns()` and no name to
    # `refused_props_names()` (measured: both are identical with and without
    # it). It is listed anyway, per the registry rule above — leaving it out was
    # the 1-of-7 gap #9550 measured.
    "20261012000005_record_org_purge_rpc.sql",
    # A FORWARD migration re-declaring a refusal. Migrations are append-only
    # history, so a later refusal (`subject.props` gains `status`, #8263)
    # arrives as `ALTER TABLE … ADD CONSTRAINT` — and the schema read below
    # must see it, or the record projection would emit a props tail the
    # constraint refuses and hand a caller a crash instead of a drop.
    "20261014000001_record_subject_props_no_derived.sql",
    # A FORWARD migration adding COLUMNS (`ALTER TABLE public.point ADD COLUMN`,
    # #2782's money value). Same reason: without it `table_columns()` reports
    # the pre-ALTER schema, so `_split_properties` would leave an amount in the
    # `props` tail and `cache_projection` would not project it.
    "20261018000001_record_point_money_value_2782.sql",
    # A FORWARD migration DROPPING a COLUMN (`ALTER TABLE public.point DROP
    # COLUMN as_of`, #11827). It contributes no column and no refusal, so no
    # reader needs it for its PARSE — it is listed for the registry reason the
    # tuple's own header states: the filename is the only total partition of
    # "is this the record's schema", and `test_9231_record_migrations_trigger`
    # pins both directions. Leaving it out would also leave the reader silently
    # blind to a future edit that grew a DROP into something the parsers do
    # care about.
    "20261110000001_record_point_retire_as_of_11827.sql",
    # A FORWARD migration NARROWING a column's TYPE (`ALTER TABLE public.session
    # ALTER COLUMN capture_redactions TYPE integer`, #9264). The readers do not
    # parse this form, and deliberately: the projection hands a non-`dict`/
    # `list` value through unchanged, so the column's declared type was the only
    # thing disagreeing with the producer's integer count. It is registered so
    # the schema read and the placement pin still see one authoritative file
    # list — an unregistered migration is invisible to every reader.
    "20261022000001_record_session_capture_redactions_integer.sql",
    # §9.1's narrative home (#9555, R7): a NEW table, not an ALTER, so the
    # reader must see it or `_split_properties` would refuse every narrative
    # column and the projection would write nothing while reporting success.
    "20261023000001_record_session_narrative.sql",
    # #9555/R7: the narrative CARRIER, recorded on the SCHEMA as COMMENT ON
    # (append-only — the table's own creation file cannot be edited, #1095).
    # Contributes no COLUMN, so it is listed for the registry reason above: the
    # filename is the only total partition of "is this the record's schema", and
    # an unlisted migration is invisible to the reverse direction of
    # `tests/test_9231_record_migrations_trigger.py`.
    "20261024000001_record_session_narrative_carrier.sql",
    # The tenancy boundary itself (#9554, epic #7879): the app role, its table
    # grants and the tenant GUC. It contributes NO column and no refusal — and
    # it is listed anyway, per the registry rule above. Leaving it out was the
    # 1-of-8 gap the #9600 review cycle 1 measured: the wheel ships it
    # (`pyproject.toml`'s `*_record_*.sql` glob matches) and
    # `tests/test_9231_record_migrations_trigger.py` reds on the omission, so
    # the registry is the tuple or it is nothing.
    "20261025000001_record_tenancy_role_and_guc.sql",
    # #9967 review P2 — an INDEX, contributing no column and no refusal, listed
    # for the registry reason above: `pyproject.toml`'s `*_record_*.sql` glob
    # ships it, and `tests/test_9231_record_migrations_trigger.py` reds on the
    # omission. It is not decorative to the projection: `#9956`'s row-key
    # resolution adds a `canonical_url = $1` predicate to EVERY source write, and
    # without this index that arm is a tenant-wide sequential scan once per
    # statement (measured: ~8.7 ms per write at 20,000 rows), which makes a
    # journal rebuild O(rows × sources) instead of O(rows).
    "20261025000002_record_source_canonical_index.sql",
    # #9881 — the KEY MOVE: `Object`/`Subject` key on the stable `id` instead of
    # the mutable `name`, which is what lets `EntityMutated op=rename` be a patch.
    # It is listed for the registry reason above AND because it RE-DECLARES
    # `node_identity.key_property`, which `key_properties()` must be able to see:
    # a reader stuck on the CREATE TABLE would hand the cache projection the
    # pre-move contract (`Object -> name`) while the database enforced the
    # post-move one.
    "20261027000001_record_semantic_id_key.sql",
    "20261029000001_record_point_cache_tier.sql",
    # #10620 — R4's remaining half: `public.point.search_keys` NARROWED to
    # `text`, because the producers emit the graph's flat space-joined STRING
    # and a `jsonb` column refused every record carrying one (302 rows dropped
    # while /health read ok). It contributes no COLUMN and no refusal, and it is
    # listed anyway, per the registry rule above: `pyproject.toml`'s
    # `*_record_*.sql` glob ships it, so an unlisted file is invisible to
    # `tests/test_9231_record_migrations_trigger.py`'s reverse direction.
    "20261102000002_record_point_search_keys_text.sql",
    # #12894 stage C — the ORDINAL ALLOCATOR: `public.record_cursor`, its
    # tenancy policy, and the first record table granted UPDATE **without**
    # DELETE (⛔ not "the first UPDATE grant": `20261025000001` grants
    # SELECT/INSERT/UPDATE/DELETE to the app role on nine record tables; the
    # one exception is `journal_event`, which is SELECT+INSERT only). It
    # contributes no COLUMN the projection reads, so it is listed for the
    # registry reason this tuple's header states (the filename is the only total
    # partition of "is this the record's schema"), and because the BACKUP must
    # carry the counter WITH the rows it numbers: a restore that returned a
    # populated `journal_event` and a counter at 0 would restart the allocator
    # at 1 and collide with every existing position (round-1 finding B3).
    "20261116000001_record_cursor_allocator.sql",
    # #12894 stage C — the byte meter's EXECUTE grant for `tortoise_record_app`,
    # split OUT of the allocator file above. ⛔ THE SPLIT IS LOAD-BEARING: the
    # allocator file is `creates`-conditional in `RECORD_REAPPLY_STEPS` (its
    # policies take an ACCESS EXCLUSIVE lock on the counter table, the #12399
    # deadlock), so after the first apply it is never re-applied and a grant at
    # its tail could never fire on a container whose metering migration arrived
    # later — measured as `has_function_privilege(… 'EXECUTE') = false`, a meter
    # that raised `InsufficientPrivilege`, and an org charged 0 bytes. This file
    # creates no table, so it is always re-applied (that is the whole point) and
    # it is listed here for the registry reason this tuple's header states: the
    # filename is the only total partition of "is this the record's schema".
    "20261116000002_record_cursor_meter_grant.sql",
    # #11642 / #4051 V1 — the vector move: `CREATE EXTENSION vector`, the
    # `record_embedding_vector(jsonb)` converter, three GENERATED
    # `embedding_vec public.vector(384)` columns and their HNSW indexes. It
    # contributes three COLUMN NAMES (which is why the type vocabulary was
    # widened for `vector`) but NO bindable column — every one is GENERATED
    # ALWAYS — and no refusal. It is listed for the registry reason above:
    # `tests/test_9231_record_migrations_trigger.py` reds on an unlisted file.
    "20261109000001_record_embedding_vector.sql",
    # #13220 — `object`/`subject` get the SAME shape (`embedding jsonb`,
    # `embedding_vec` GENERATED, an HNSW index), which is what makes their
    # fingerprints durable in the record and pgvector-indexable at all
    # (owner ruling 2026-11-17; standard `STORAGE-ARCHITECTURE.md` §14.3 V3's
    # remaining half, and the §17.5 override that file states). It contributes FOUR
    # columns under TWO names — two bindable (`embedding`, one per table, which the
    # record writer derives) and two GENERATED (`embedding_vec`, one per table) —
    # counted per COLUMN, the way the entry above counts its three — and it
    # relaxes NO props refusal: `chk_object_props_no_derived` /
    # `chk_subject_props_no_derived` still refuse `embedding` (and `status`) in the
    # props tail.
    "20261117000001_record_object_subject_embedding.sql",
    # #13094 steps 1–2 — the change feed's RECORD HOME: `public.graph_event`,
    # one row per `:GraphEvent` node, mirroring the node's five properties. It is
    # listed for the registry reason this tuple's header states (the filename is
    # the only total partition of "is this the record's schema"), AND because
    # `table_columns()` must see the table: the mirror's INSERT binds `seq`, `ts`,
    # `type`, `event_id` and `payload`, so a reader stuck on the CREATE TABLE
    # before this file would hand the coverage census a column set the database
    # does not have. ⛔ It is deliberately NOT a `NODE_TABLES` entry: this is a
    # STORE, not a projection, and a record view of it would resurrect the shape
    # on a rebuild — the `#4664` invariant the table's own COMMENT states.
    "20261201000001_record_graph_event.sql",
    # #13103 — the GIN indexes the RECORD-SERVED LEXICAL SET READ needs
    # (`tortoise/record_text.py`). It contributes no COLUMN, no refusal and no
    # policy: two expression indexes per table and nothing else. It is listed for
    # the registry reason this tuple's header states — `pyproject.toml`'s
    # `*_record_*.sql` glob ships it, so an unlisted file is invisible to
    # `tests/test_9231_record_migrations_trigger.py`'s reverse direction — AND
    # because the index is what decides whether the lexical read is a GIN scan
    # or a sequential scan over the tenant's whole population.
    #
    # ⛔ THE TWO SENTENCES THAT STOOD HERE ARE NOW FALSE and are corrected rather
    # than left to mislead the next reader: they said "It does NOT move the text
    # index: §6.2 is unchanged, the graph's `db.idx.fulltext` leg is still
    # primary, and these indexes are reached only by the tail". `#15597` moved the
    # index (owner ruling 2026-12-07), so this GIN index IS the primary lexical
    # surface, and the graph answers only when the record could not.
    "20261206000001_record_text_search_index.sql",
    # #15597: the two fulltext labels the move needed and #13103 did not index
    # (`:Event`, `:Source`), so the graph can stop carrying all five. Listed here
    # because the wheel ships it and the reader iterates THIS tuple — an unlisted
    # file is read by nobody (the reverse direction of
    # `tests/test_9231_record_migrations_trigger.py`).
    "20261209000001_record_text_search_all_labels.sql",
    # #15597 review P1: `:Point`'s record text must hold `quote`, the third field
    # of the graph's own index (`sparse.POINT_INDEX_TEXT_FIELDS`), or retiring the
    # graph index loses a capability `#11682` added on purpose. A FORWARD
    # migration (drop + recreate) because `20261206000001` has shipped and a
    # mutated migration is one that never runs again. ⛔ Named `*_record_*.sql`
    # for the registry reason this tuple's header states — an index-only file
    # still has to reach the wheel and the reverse-direction pin.
    "20261209000002_record_point_text_includes_quote.sql",
    # #15734 — `Event` keys on `id`, not `event_id` (parent #15702 slice 1). It
    # contributes the re-declared `node_identity.key_property` CASE (`Event ->
    # 'id'`) that `key_properties()` takes the LAST of, plus the back-filled
    # `id` column. Listed for the registry reason this tuple's header states: an
    # unlisted `*_record_*.sql` file reaches neither this reader nor
    # `tests/test_9231_record_migrations_trigger.py`'s reverse direction.
    "20261210000005_record_event_id_key.sql",
    # #15708 — the alias MIRROR's record-side index: `public.object` /
    # `public.subject` / `public.point` gain a GIN index over their props'
    # `_aliasText` (the flat string `alias_policy.derive_alias_text` produces),
    # so the record leg's text read reaches a captured alias (`#15597` retired the
    # graph index on a record-backed store, so this index IS the answering
    # surface). It contributes no COLUMN and no refusal — two expression indexes
    # and nothing else — and it is listed for the registry reason this tuple's
    # header states: `pyproject.toml`'s `*_record_*.sql` glob ships it, so an
    # unlisted file is read by nobody and the reverse direction of
    # `tests/test_9231_record_migrations_trigger.py` reds on it.
    "20261211000001_record_text_aliases.sql",
    # #15735 (parent #15702 slice 2) -- `Source` keys on the IMMUTABLE canonical
    # `id`, not on `url`. This file re-declares the full `node_identity.key_property`
    # CASE (`Source -> 'id'`), backfills an `id` for the id-less rows with
    # `coalesce(url, canonical_url)` -- the row's OWN stored url, NOT a derived
    # `src_<…>` value, because a pre-#15735 row already names its identity (the
    # source key WAS the url) and the graph's heal (`source_identity._heal_source_id`)
    # stamps that same url onto an id-less node, so `id = <url>` reproduces exactly
    # the identity the record row, the relation FKs and the pre-#15735 journal line
    # already hold. ⛔ Deriving `src_<sha256(canonical_url)[:16]>` here would RE-KEY
    # every id-less row off the key those three already carry -- the re-key class
    # this slice exists to remove. The derivation belongs only where nothing
    # addresses a node at all (`deterministic_source_id`, the fold's stub mint).
    # The file also re-pins `chk_source_node_key_is_contract_key` as
    # `id IS NOT NULL AND url IS NOT NULL AND node_key = id` (the `node_key = url`
    # half goes: it is the pin that made an immutable id and a mutable url unable
    # to coexist on one row). It contributes no NEW column, and it is listed for
    # the registry reason this tuple's header states -- an unlisted
    # `*_record_*.sql` file reaches neither this reader nor the reverse direction
    # of `tests/test_9231_record_migrations_trigger.py` -- and because the
    # `key_property` re-declaration IS read (`key_properties()` takes the LAST
    # declaration, which is what `cache_projection.KEY_PROPERTY` projects).
    "20261212000001_record_source_id_key.sql",
    # #15781 (#15705 Phase 1) — SKOS ConceptScheme & Concept foundation: creates
    # `public.concept_scheme` and `public.concept` (with guarded pgvector
    # `embedding_vec`), extends `node_identity` with `'Concept' -> 'id'`, and
    # enforces DAG acyclicity on `BROADER` relations via `prevent_broader_cycle()`.
    "20261212000010_record_skos_concept_foundation.sql",
    # #15783 (#15705 Phase 3) — SKOS Type Schemes: widens `concept.status` CHECK
    # with `'deprecated'`, adds nullable `kind_concept_id`/`genre_concept_id` +
    # indexes to entity tables, backfills deterministic `cpt_*` IDs, and
    # inserts `HAS_KIND`/`HAS_GENRE` relations where Concepts exist.
    "20261214022242_record_skos_columns.sql",
    "20261214022244_record_skos_type_schemes.sql",
    "20261214022246_record_skos_points_1.sql",
    "20261214022247_record_skos_points_2.sql",
    "20261214022250_record_skos_points_3.sql",
    "20261214022252_record_skos_points_4.sql",
    "20261214022254_record_skos_points_5.sql",
    "20261214022256_record_skos_points_6.sql",
    "20261214022258_record_skos_points_finish.sql",
    "20261214022259_record_skos_cleanup.sql",
    "20261214022301_record_skos_relations.sql",
    "20261214022303_record_skos_point_index.sql",
    "20261214022305_record_skos_object_index.sql",
    "20261214022307_record_skos_subject_index.sql",
    "20261214022309_record_skos_event_index.sql",
    "20261214022311_record_skos_source_indexes.sql",
    # #16378 — Source anonymous retry durability (Option C-2):
    # `public.source_edit_binding` binds each delivery to its recorded owner
    # and capture time so a retry after URL reuse cannot edit the replacement
    # Source. It contributes no COLUMN the
    # projection reads (`source_edit_binding` is in `THE_RECORD_TABLES` for the
    # dump/RLS/census surfaces, not for `table_columns()`), and it is listed
    # for the registry reason this tuple's header states: `pyproject.toml`'s
    # `*_record_*.sql` glob ships it, so an unlisted file is invisible to
    # `tests/test_9231_record_migrations_trigger.py`'s reverse direction.
    "20261216020000_record_source_edit_binding.sql",
    # #16472 — the batch lifecycle read's index seek. Four partial
    # `journal_event` indexes (the id-coordinate arm, the object-name arm, and
    # the two `about_entities` spellings) so `_LIFECYCLE_EVENTS_FOR_BATCH_SQL`
    # is an index seek instead of a tenant-wide sequential scan. They
    # contribute no COLUMN and no refusal; they are listed for the registry
    # reason this tuple's header states — `pyproject.toml`'s `*_record_*.sql`
    # glob ships them, so an unlisted file is invisible to
    # `tests/test_9231_record_migrations_trigger.py`'s reverse direction.
    "20261216030000_record_journal_lifecycle_id_index.sql",
    "20261216030001_record_journal_recorded_indexes.sql",
    # #16497 (parent #15705) — backfill pre-SKOS `public.point.tags` JSONB
    # values into `core:topics` Topic Concepts (`public.concept_scheme`,
    # `public.node_identity`, `public.concept`) and `public.relation('TAGGED')`
    # so `rebuild_from_record` preserves TAGGED edges for pre-SKOS Points.
    # Contributes no new column or refusal; listed in the registry tuple so
    # `pyproject.toml`'s `*_record_*.sql` glob and `test_9231` stay closed.
    "20261216235959_record_skos_topics_backfill.sql",
    # #16378 Slice 2 — Session anonymous retry durability (Option C-2):
    # `public.session_delivery_binding` binds each SessionRecorded /
    # SessionDeleted delivery to its session and deterministic decision so a
    # retry cannot revive a deleted Session or mutate its replacement. It
    # contributes no COLUMN the projection reads; it is listed for the registry
    # reason this tuple's header states.
    "20261217000000_record_session_delivery_binding.sql",
    # #16614 — hardened SECURITY DEFINER lexical search RPCs for all five
    # FTS GIN-indexed record tables (`point`, `object`, `subject`, `event`,
    # `source`) so `tortoise_record_app` (NOBYPASSRLS) hits the GIN indexes
    # instead of scanning every tenant row behind the non-LEAKPROOF RLS barrier.
    # Contributes no COLUMN or table; listed for the registry closure pinned by
    # `tests/test_9231_record_migrations_trigger.py`.
    "20261217010000_record_lexical_rls_search_rpc.sql",
    # #16656 — partial `targetObjectId` index (`idx_journal_event_recorded_target_object_id`)
    # plus hardened SECURITY DEFINER `record_lifecycle_events_for_batch` RPC so
    # `tortoise_record_app` (NOBYPASSRLS) hits all five partial indexes on
    # `public.journal_event` instead of full-scanning behind the non-LEAKPROOF
    # jsonb RLS barrier. Contributes no COLUMN or table; listed for registry
    # closure pinned by `tests/test_9231_record_migrations_trigger.py`.
    "20261217030000_record_lifecycle_events_rls_rpc.sql",
    # #9710 — the `:Source` stub-completion discriminator recorded as a
    # record-only COLUMN (`public.source.stub_completion` boolean). The
    # journal payload already carries `_stub_completion` (kept out of the
    # `props` tail by `_RECORD_ONLY_KEYS`); the column makes the fact decidable
    # from the ROW so `cache_projection`'s per-label ON CREATE rule can
    # suppress the creator-only `version`/`externalId` defaults on a stub
    # completion.
    "20261218000000_record_source_stub_completion.sql",
    # #14712 — the capture intake queue's record home: `public.capture_intake`
    # carries the accepted-but-unprocessed capture INDEX (staged-body pointer +
    # fingerprint, never turn text) in Postgres so a graph rebuild/replay cannot
    # drop an accepted turn. Contributes the table's columns; listed for the
    # registry closure pinned by `tests/test_9231_record_migrations_trigger.py`.
    "20261218000100_record_capture_intake.sql",
    # #16861 — partial Session lifecycle indexes on `public.journal_event`
    # (`idx_journal_event_session_lifecycle` and
    # `idx_journal_event_session_lifecycle_seq`). Every key and partial
    # predicate column is LEAKPROOF so `tortoise_record_app` (NOBYPASSRLS) can
    # use them instead of scanning the ~5 GB journal on every Session write.
    # Contributes no COLUMN or table; listed for registry closure pinned by
    # `tests/test_9231_record_migrations_trigger.py`.
    "20261219000000_record_journal_session_lifecycle_index.sql",
    # #16871 — forward-only redefinition of `_skos_resolve_legacy()` mapping
    # `risk`/`dev:risk` to the promoted `core:risk` Concept and adding the
    # finance/gtm composable pack kinds. Contributes no COLUMN or table;
    # listed for the same registry closure.
    "20261219010000_record_skos_legacy_kind_map_16871.sql",
    # Partial btree indexes on `(org_id, graph_id) WHERE embedding_vec IS NOT NULL`
    # across all vector-bearing record tables so `record_vector._record_vector_count()`
    # executes as an Index-Only Scan instead of timing out on a full-table Seq Scan
    # (5,103 ms on live-v4 `public.point`). Contributes no COLUMN or table; listed
    # for the registry closure pinned by `tests/test_9231_record_migrations_trigger.py`.
    "20261223010000_record_vector_coverage_indexes.sql",
    # Two-phase pairwise-AND + single-LATERAL `to_tsvector` redefinition of
    # `record_lexical_search_point` and `record_lexical_search_object` so multi-term
    # conversational queries stop scoring 56,000+ single-common-term rows (11.1 s
    # QueryCanceled) while preserving all five #16614 security invariants and exact
    # score/ORDER BY parity. Contributes no COLUMN or table; listed for closure.
    "20261223020000_record_lexical_twophase_point_rpc.sql",
    # Metadata-only stored `search_tsv tsvector` column + write-time maintenance
    # trigger + autovacuum visibility-map tuning on `public.point`, plus
    # `coalesce(t.search_tsv, to_tsvector(...))` in `record_lexical_search_point`.
    # Contributes `point.search_tsv` (DB-trigger-maintained, listed in
    # `GENERATED_COLUMNS` so journal projection never binds it).
    "20261223030000_record_point_search_tsv_and_autovacuum.sql",
    # Three-phase bounded `record_lexical_search_point` (Phase 1A exact-AND ->
    # Phase 1B bounded pairwise-AND LIMIT 1500 -> Phase 2 bounded single-term OR
    # LIMIT 1500) so multi-term natural prompts cannot score tens of thousands
    # of unbackfilled rows under 'simple' config (#17222). Contributes no column
    # or table; listed for registry closure.
    "20261224000000_record_lexical_point_bounded_phase1.sql",
    # #13632 — persisted dense-leg vector coverage verdicts so cold workers
    # re-hydrate the write-stop and read contract instead of losing it across
    # restarts and re-accumulating graph vectors (#16052). Listed here so the
    # wheel, backup/schema checks, and `test_9231` stay closed.
    "20261224010000_record_vector_coverage.sql",
    # #17300 — bounded `pg_catalog.md5(...)` partial B-tree indexes on the
    # `canonical_name` column and the `props->>'canonical_name'` arms, plus
    # hardened SECURITY DEFINER `record_object_ids_by_name` /
    # `record_subject_ids_by_name` RPCs with exact equality rechecks so
    # pre-write entity name lookups stop Seq Scanning under RLS (`NOBYPASSRLS`)
    # without B-tree entry overflow (54000). Contributes no COLUMN or table;
    # listed for registry closure.
    "20261225030000_record_entity_name_lookup_indexes.sql",
    # #17371 — bounded `pg_catalog.md5(...)` partial B-tree indexes on
    # `public.point` dedup key (`btrim(props->>'key', _KEY_INDEX_TRIM_SET)`)
    # and `content`, plus hardened SECURITY DEFINER `record_point_dedup_hit`
    # RPC with exact equality rechecks so `_resolve_record_dedup_hit` stops
    # Seq Scanning 3.17 GB `public.point` under RLS (`NOBYPASSRLS`) without
    # B-tree entry overflow (54000). Contributes no COLUMN or table; listed
    # for registry closure.
    "20261225040000_record_point_dedup_indexes.sql",
    # #17224 — Phase 1 memory-injection feedback loop: compact telemetry
    # (`memory_injection_events`) + judgements (`memory_feedback_judgements`)
    # and the 180-day retention purge helper. Two non-node record tables, listed
    # for the registry closure and the backup/schema/RLS readers.
    "20261225070000_record_memory_feedback.sql",
    # #17224 — bounded md5 parent-session correlation indexes on `public.session`
    # + hardened SECURITY DEFINER `record_child_sessions_by_parent` RPC so
    # per-turn captured sessions (`props->>'source'`, `props->>'parent_session_id'`)
    # correlate to conversation-level injection events without Seq Scanning
    # under `NOBYPASSRLS`. Contributes no column or table; listed for closure.
    "20261225080000_record_session_parent_correlation.sql",
    # #17402 — bounded 3-phase lexical search RPCs (`record_lexical_search_point`
    # Phase 1A single-term cap + `300`-row candidate bounds across `point`,
    # `object`, and `event`). Function-only; listed for registry closure.
    "20261225090000_record_lexical_bounded_all.sql",
    # #17475 — additive halfvec HNSW indexes alongside the float32 indexes.
    "20261226010000_record_embedding_halfvec_hnsw.sql",
    # #17475 contract — drop the five legacy float32 HNSW indexes once the
    # halfvec HNSW indexes are valid and serving.
    "20261227015000_record_drop_legacy_float32_hnsw.sql",
    "20261228020000_record_lexical_space_prefilter.sql",
    "20261229070000_record_extraction_checkpoints.sql",
    # #17224 — Phase-3 calibration telemetry: nullable compact `surfaced_scores`
    # jsonb column on `public.memory_injection_events` (whitelisted numeric /
    # closed-enum retrieval scores per surfaced ref, zero prose).
    "20261230183000_record_memory_feedback_scores.sql",
    # #17571 Stage 1 — dedicated append-only Postgres table for talking-point
    # outcome receipts (`public.outcome_sink_receipts`) plus unified
    # `public.record_table_is_append_only()` trigger function shared with
    # `public.journal_event`. NOT a node table.
    "20261231010000_record_outcome_sink_receipts.sql",
    "20261231165437_record_entity_trgm.sql",
)

#: The tenancy GUC every record RLS policy reads (`*_read_org`, `*_app_tenant`).
#: One name, one definition: the record migrations read it and
#: :data:`TENANT_GUC_SQL` is the only place production code sets it. The two
#: halves are compared in `tests/test_record_tenancy_guc.py`, because a renamed
#: GUC makes every policy read NULL — which is zero rows and no error.
TENANT_GUC = "app.current_org_id"

#: The ordinal allocator's counter table (`#12894`). Named once, here, because
#: the combined tenant prologue (#14524) reads its presence row in the same
#: round trip as the tenant scope.
RECORD_CURSOR_TABLE = "record_cursor"

#: The ONE statement that establishes the record's tenant on a connection.
#: `is_local` is the third argument and is deliberately `true` — transaction
#: scoped, never session scoped (R6). A session `SET` is the failure mode, not
#: the mechanism: on the shared pooler's transaction mode (:6543) session state
#: does not survive between transactions, so the same code would silently read
#: zero rows; on session mode (:5432, R1's DSN today) it would survive onto a
#: pooled connection reused by the NEXT tenant, which returns another tenant's
#: rows instead. Transaction-local is correct under both, so the DSN can move
#: without a code change. Bound as a parameter: an org id is never interpolated
#: into SQL.
#:
#: ⛔ THE COMBINED PROLOGUE (#14524). #13722's diagnosis put one live record write
#: at 6–8 blocking round trips: two tenant-prologue statements, the cursor
#: presence probe, three plan statements and a commit. The prologue statements
#: are now sent as ONE round trip — a two-statement simple query whose SECOND
#: statement reads the GUC back and the connecting role's posture, plus the
#: `record_cursor` presence row for the graph (`graph_id`, bound as the second
#: parameter). The read-back is still a SEPARATE statement executed after the
#: `set_config`, so the "the setting took effect" fact is verified by the server
#: rather than assumed inside one statement; psycopg2's simple-query protocol
#: sends both commands in a single Query message, which is what removes the
#: round trip. `conn.autocommit` is refused in Python before this statement
#: (`_apply_tenant_scope`): a multi-statement simple query is wrapped in one
#: implicit transaction, so the read-back inside it would pass even in autocommit
#: mode while the NEXT statement would see the GUC discarded. Refusing the
#: driver flag closes that shape explicitly.
#:
#: The two constants below are assigned after :data:`THE_RECORD_TABLES` so the
#: role-posture predicate can inline that constant table set as a SQL literal
#: (no bind parameter beyond the org and the graph), keeping the prologue's
#: bind list `(org_id, graph_id)`. The legacy single-statement spellings
#: (`_TENANT_SET_SQL`, `TENANT_SCOPE_SQL`, `TENANT_SCOPE_VERIFY_SQL`) remain for
#: the connection-scope fallback a DB-API double takes when it answers only the
#: pre-#14524 single-statement rows.
_TENANT_SET_SQL = f"SELECT set_config('{TENANT_GUC}', %s, true)"


#: The OTHER half of the same guarantee, on the same round trip (#9600 review
#: cycle 2, P2): the GUC read-back says the tenant took effect, and this says the
#: CONNECTED ROLE cannot bypass the policies that read it. Both are needed for
#: RLS to be the boundary rather than a decoration, and neither implies the
#: other — a `postgres`/`service_role` DSN sets the GUC perfectly, reads it back
#: perfectly, and evaluates no policy at all.
#:
#: Four ways to bypass, all measured on the connection itself rather than
#: inferred from the DSN string:
#:
#: 1. `rolsuper` — a superuser bypasses RLS unconditionally;
#: 2. `rolbypassrls` — `service_role`'s attribute, and the trap the decision
#:    document names;
#: 3. MEMBERSHIP in any of the above. Policy applicability follows
#:    `has_privs_of_role`, so `GRANT service_role TO tortoise_record_app` makes
#:    `*_service_role_all USING (true)` apply to the app role while
#:    `rolbypassrls` still reads `false` (measured on `postgres:16.15`; the
#:    migration header and the posture suite both pin it). Asserted as
#:    `'USAGE'`, not `'MEMBER'`, because `NOINHERIT` (or a `WITH INHERIT FALSE`
#:    grant) makes the policies inapplicable and `USAGE` false — the two agree.
#:    Generic over every bypassing role, so no role name has to exist for
#:    the check to run — `pg_has_role(current_user, 'service_role', 'USAGE')`
#:    would raise on a plain Postgres that has no such role;
#: 4. TABLE OWNERSHIP (or membership of the owning role). Owners bypass RLS
#:    unless `FORCE ROW LEVEL SECURITY` is set, which is exactly why the
#:    `postgres` DSN in R1's documented pre-change shape was rejected — it is
#:    the owner of every record table (`THE_RECORD_TABLES` — twelve since #13094 added `graph_event`,
#:    eleven before it from #12894's `record_cursor`).
#:
#: `current_setting(...)` keeps the GUC read-back and the role posture in ONE
#: verify statement. Since #14524 production sends that verify as the SECOND
#: statement of the combined prologue (`TENANT_GUC_SQL` / `TENANT_GUC_WARM_SQL`),
#: in the same simple-query message as `set_config` — one round trip, while the
#: read-back stays a separate statement executed after the set. `TENANT_SCOPE_SQL`
#: (cold) and `TENANT_SCOPE_VERIFY_SQL` (warm) remain the statements a DB-API
#: double that answers only the pre-#14524 row shapes is completed through.
#: The org id and the table names still travel as bind parameters (the combined
#: statement inlines the fixed :data:`THE_RECORD_TABLES` set and binds only
#: `(org_id, graph_id)`).

#: The ROLE POSTURE half of `TENANT_SCOPE_SQL` below, on its own, so the SAME four
#: predicates decide "does this connection bypass RLS?" on every path that asks
#: — the tenant scope (which REQUIRES non-bypassing) and R9's backup (which
#: REQUIRES bypassing, one of the three purposes R6 names). Two copies of these
#: predicates would be two answers to one question, and the backup's copy would
#: be the one nobody re-reads: #9801 is exactly that failure — a backup verb
#: connected as the app role, counted ZERO rows under the `*_app_tenant`
#: policies, and reported the record as EMPTY.
def _role_posture_select(tables_expression: str = "ANY(%s)") -> str:
    """The bypassing predicate, with the record-table set as an expression.

    Built once per spelling so the legacy bind-parameter query and the combined
    prologue (which inlines the fixed :data:`THE_RECORD_TABLES` names as a SQL
    literal to keep its bind list to `(org_id, graph_id)`) cannot drift: ONE
    definition, two renderings.
    """
    return (
        "       r.rolsuper OR r.rolbypassrls "
        "       OR EXISTS (SELECT 1 FROM pg_roles g "
        "                   WHERE g.oid <> r.oid "
        "                     AND (g.rolsuper OR g.rolbypassrls) "
        "                     AND pg_has_role(r.oid, g.oid, 'USAGE')) "
        "       OR EXISTS (SELECT 1 FROM pg_class c "
        "                    JOIN pg_namespace n ON n.oid = c.relnamespace "
        "                   WHERE n.nspname = 'public' "
        f"                     AND c.relname = {tables_expression} "
        "                     AND (c.relowner = r.oid "
        "                          OR pg_has_role(r.oid, c.relowner, 'USAGE'))) "
        "       AS bypassing "  # named so a mapping-shaped row (RealDict) can be read
    )


_ROLE_POSTURE_SELECT = _role_posture_select()

#: The posture ALONE: ``(role, bypassing)`` for ``current_user``, with no GUC in
#: the statement. For a caller whose obligation is the OPPOSITE of the scope's —
#: R9's ``pg_dump``/``pg_restore``, which R6 names as a legitimate bypass purpose
#: because a backup must see every tenant. ``role`` is selected so a refusal can
#: NAME the role instead of blaming the data (#9801). Takes ONE bind parameter:
#: the table set, exactly like :data:`TENANT_SCOPE_SQL`.
ROLE_POSTURE_SQL = (
    "SELECT r.rolname AS role, "
    + _ROLE_POSTURE_SELECT
    + "  FROM pg_roles r "
    " WHERE r.rolname = current_user"
)

TENANT_SCOPE_SQL = (
    f"SELECT current_setting('{TENANT_GUC}', true) AS tenant, "
    + _ROLE_POSTURE_SELECT
    + "  FROM pg_roles r "
    " WHERE r.rolname = current_user"
)

#: The GUC read-back ALONE — the warm-connection verify (#13722 Fix 5.1). The
#: role posture is a property of the CONNECTION'S ROLE and does not change
#: between transactions on the same pooled handle, so once a real driver
#: connection has been verified non-bypassing the posture query is skipped.
#: The GUC set + read-back STILL run on EVERY transaction so an autocommit
#: connection or a pooler that dropped the transaction-local setting is
#: refused exactly as before. Returns ``(tenant,)``.
TENANT_SCOPE_VERIFY_SQL = (
    f"SELECT current_setting('{TENANT_GUC}', true) AS tenant"
)

def _sql_text_array(values: tuple[str, ...]) -> str:
    """A PostgreSQL `text[]` literal for a FIXED Python tuple of identifiers."""
    return ("ARRAY[" + ", ".join("'" + value.replace("'", "''") + "'" for value in values)
            + "]::text[]")


#: Per-CONNECTION role posture cache (#13722 Fix 5.1): raw driver connection →
#: ``bypassing`` boolean. Weak-keyed so a closed connection's entry disappears
#: with it, and explicitly invalidated when the pool discards/resets a handle
#: (`record_projection.invalidate_role_posture`). Only real driver connections
#: are cached — a unit-test double's posture is answered by its own fake and is
#: never memoized across tests (which would let one test's fake posture leak
#: into the next replay pin that expects the full TENANT_SCOPE_SQL statement).
_ROLE_POSTURE_CACHE: weakref.WeakKeyDictionary[Any, bool] = weakref.WeakKeyDictionary()
_ROLE_POSTURE_CACHE_LOCK = threading.Lock()

#: Transient per-thread call plumbing for :func:`scope_connection` (#14524).
#: ``replay()`` must keep calling the ONE public ``scope_connection(conn,
#: org_id)`` seam (tests intercept it, and #9600 makes it the single tenant-scope
#: door), yet the combined prologue wants to include the caller's graph's
#: ``record_cursor`` presence row in the same round trip. The graph id and the
#: resulting scope facts are therefore handed across that two-argument seam on a
#: thread-local cleared immediately after the call — NOT an ambient tenant
#: default: the tenant itself is still the explicit ``org_id`` argument and the
#: graph id is still the explicit replay argument; read callers never set this
#: and get ``graph_id=None`` (no cursor row).
_SCOPE_CALL_STATE = threading.local()


def _raw_connection(conn: Any) -> Any:
    """Unwrap the pool/proxy layer to the driver's own connection object."""
    seen: set[int] = set()
    current = conn
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        inner = None
        for attr in ("_raw", "_conn", "connection"):
            candidate = getattr(current, attr, None)
            if (candidate is not None and candidate is not current
                    and not isinstance(candidate, (str, bytes))):
                inner = candidate
                break
        if inner is None:
            break
        current = inner
    return current


def _driver_mro_modules(raw: Any) -> frozenset[str]:
    """The modules defining `raw`'s class and every class it inherits from.

    ⛔ INHERITANCE, NOT THE CONCRETE CLASS'S OWN MODULE (#18007). A psycopg2
    connection built through an application `connection_factory` subclass — or
    a psycopg3 connection subclass — has the APPLICATION's module in
    `type(raw).__module__`. Inspecting only that missed the driver, so the
    autocommit refusal was bypassed and psycopg3 subclasses were sent bound
    multi-statement SQL. The MRO still names the driver's own base class, and
    this check needs no driver import (the PGlite drill and every DB-free pin
    stay stdlib-only).
    """
    return frozenset((cls.__module__ or "") for cls in type(raw).__mro__)


def _is_psycopg2_connection(raw: Any) -> bool:
    """Is `raw` a psycopg2 connection (including application subclasses)?

    psycopg2 client-side-interpolates a simple query, so the combined
    one-round-trip prologue (#14524) is valid only for this driver family.
    """
    return any(module == "psycopg2" or module.startswith("psycopg2.")
               for module in _driver_mro_modules(raw))


def _is_psycopg3_connection(raw: Any) -> bool:
    """Is `raw` a psycopg v3 connection (extended protocol by default)?

    psycopg3 rejects a multi-statement simple query carrying bind parameters
    (`42601 cannot insert multiple commands into a prepared statement`), where
    psycopg2 client-side-interpolates and sends one simple query. Such a
    connection keeps the pre-#14524 two-statement prologue; psycopg2 (the
    production record driver) takes the combined one-round-trip form.
    """
    return any(module == "psycopg" or module == "psycopg3"
               or module.startswith(("psycopg.", "psycopg3."))
               for module in _driver_mro_modules(raw))


def _is_real_driver_connection(raw: Any) -> bool:
    """Does `raw`'s MRO name the psycopg2 or psycopg v3 driver family?

    Positive inheritance check over the MRO, so an application-defined driver
    subclass is still recognised. A test double that models the driver base
    (see `tests/_record_driver_doubles.py`) also matches this — it is a pure
    family predicate, used ONLY for the autocommit refusal before the prologue
    (#14524, #18007). Gating the per-connection posture cache on a genuinely
    real session is `_posture_cache_eligible`'s `isinstance` check.
    """
    return _is_psycopg2_connection(raw) or _is_psycopg3_connection(raw)


#: Optional capability a DB-API bridge can declare on the connection when it
#: cannot carry a multi-statement simple query WITH bind parameters in one round
#: trip. psycopg2 supports it (it client-side-interpolates params and sends one
#: simple query); psycopg3's extended protocol and single-statement bridges
#: (PGlite's `query` RPC) reject it with `42601 cannot insert multiple commands
#: into a prepared statement`.
SIMPLE_QUERY_MULTI_STATEMENT_CAPABILITY = "supports_multi_statement_simple_query"


def _supports_combined_prologue(raw: Any) -> bool:
    """Can `raw` carry set_config + verify as one parameterized simple query?

    #18007/#18008: a connection may explicitly declare the capability via
    :data:`SIMPLE_QUERY_MULTI_STATEMENT_CAPABILITY` (PGlite declares False);
    that declaration wins. Otherwise the default is a POSITIVE inheritance
    check for psycopg2 (including application `connection_factory` subclasses),
    the only driver whose client-side interpolation sends the combined
    simple-query message. psycopg3 subclasses and unknown/non-psycopg2 drivers
    keep the legacy two-statement prologue.
    """
    if raw is None:
        return False
    declared = getattr(raw, SIMPLE_QUERY_MULTI_STATEMENT_CAPABILITY, None)
    if declared is not None:
        return bool(declared)
    return _is_psycopg2_connection(raw)


def _posture_cache_eligible(raw: Any) -> bool:
    """Only a REAL driver connection's posture is cached.

    A unit-test double is not a session whose role can be memoized safely — its
    fake cursor answers `TENANT_SCOPE_SQL` and its tests pin that statement's
    presence per replay. A double may carry the driver's module in its MRO (to
    pin the combined-prologue path DB-free, #18007); the stricter `isinstance`
    against the installed driver's own connection class is what makes a session
    real, and only that session's role posture is memoized.
    """
    if raw is None:
        return False
    if _is_psycopg2_connection(raw):
        # A real psycopg2 connection implies `psycopg2.extensions` is already
        # in sys.modules; reading it there never imports the driver as a side
        # effect of a DB-free pin.
        module = sys.modules.get("psycopg2.extensions")
        connection_cls = getattr(module, "connection", None) if module else None
        return connection_cls is not None and isinstance(raw, connection_cls)
    if _is_psycopg3_connection(raw):
        module = sys.modules.get("psycopg")
        connection_cls = getattr(module, "Connection", None) if module else None
        return connection_cls is not None and isinstance(raw, connection_cls)
    return False


def invalidate_role_posture(conn: Any) -> None:
    """Drop a connection's cached role posture (on pool discard/reset).

    Best-effort and never raises: the pool's close/reset paths must never fail
    because a cache entry could not be evicted.
    """
    try:
        raw = _raw_connection(conn)
        if raw is None:
            return
        with _ROLE_POSTURE_CACHE_LOCK:
            _ROLE_POSTURE_CACHE.pop(raw, None)
    except Exception:
        pass


#: Where the schema lives when this module is INSTALLED rather than checked out.
#: `supabase/migrations` is mapped into the wheel as the `tortoise.
#: record_migrations` package (`pyproject.toml` `package-dir`), so a wheel has
#: the very files `table_columns()` parses. Without it every ARMED live write in
#: a wheel install raised before the first statement and was counted
#: `write_failed` — the record stayed empty while the wiring gate read green,
#: because the gate is static and the tests were repo-shaped (#9231 review P2).
PACKAGED_MIGRATIONS = Path(__file__).resolve().parent / "record_migrations"

#: The record's own tables (the procedural layer is views over these).
THE_RECORD_TABLES: tuple[str, ...] = (
    "node_identity",
    "journal_event",
    "source_edit_binding",
    "session_delivery_binding",
    "source",
    "event",
    "session",
    "object",
    "subject",
    "point",
    "relation",
    # #12894 stage C — the per-graph POSITION ALLOCATOR. Not a layer table, and
    # not a node table: it is the record's own ordinal counter, and it is here
    # because everything this tuple drives must know about it — the dump
    # (`record_backup`), the manifest column pin, the pre-backup counts, the RLS
    # posture read, and the tenancy census. Leaving it out is round-1 finding
    # B3: a restore returns a populated `journal_event` with the counter at 1,
    # so every new position collides and is swallowed.
    "record_cursor",
    # NOT a node table: the §9.1 narrative home (#9555). It is here because
    # `table_columns()` parses `CREATE TABLE` only for the tables this tuple
    # names, and the narrative columns must be readable as COLUMNS (PRIMARY,
    # §3) rather than pushed into a props tail the schema does not keep.
    "session_narrative",
    # NOT a node table either, and NOT a projection: the change feed's record
    # home (#13094, migration 20261201000001). It is here because everything this
    # tuple drives must know about it — the dump and the manifest column pin
    # (`record_backup`), the RLS posture read, the pre-backup counts and the
    # tenancy census (`TENANT_SCOPE_SQL`) — and because `table_columns()` parses
    # `CREATE TABLE` only for the tables named here, while the mirror's INSERT
    # binds its five columns by name. Leaving it out is the `#12894` round-1 B3
    # shape one level over: a backup would return a tenant's record rows with the
    # feed's home silently absent, and no reader would say so.
    "graph_event",
    # #15781 (#15705 Phase 1) — SKOS ConceptScheme & Concept foundation tables.
    "concept_scheme",
    "concept",
    # #14712 — the capture intake queue's durable record table. NOT a node
    # table: it holds the queue row (staged-body pointer + fingerprint) for one
    # accepted-but-unprocessed capture. Listed here so the dump/restore, the RLS
    # posture read, the pre-backup counts and `table_columns()` all know it.
    "capture_intake",
    # Per-session v2 extraction progress and fenced writer leases (#16215).
    "extraction_checkpoints",
    # #13632 — persisted dense-leg vector coverage verdicts (org_id, graph_id,
    # label). Not a node table: stores substantive coverage verdicts so cold
    # workers re-hydrate the contract across deploys (#16052). Listed here so
    # dump/restore, RLS posture, counts, and tenancy checks all cover it.
    "record_vector_coverage",
    # #17224 — compact memory-injection feedback tables. NOT node tables: they
    # hold opaque IDs + closed enums + metrics (never transcript prose), and
    # are listed so dump/restore, RLS posture, counts, tenant census and the
    # schema readers all cover them.
    "memory_injection_events",
    "memory_feedback_judgements",
    # #17571 Stage 1 — dedicated append-only Postgres table for talking-point
    # outcome receipts (Option B-tx). NOT a node table: listed so dump/restore,
    # RLS posture, counts, tenancy checks, and schema readers all cover it.
    "outcome_sink_receipts",
)

#: The combined write-prologue statements (#14524), assigned here so the role
#: posture can inline :data:`THE_RECORD_TABLES`. `%s` #1 is always the org id
#: (`_TENANT_SET_SQL`); `%s` #2 is the graph id (the `record_cursor` presence
#: row). The cold form reads the role posture; the warm form reuses a real
#: driver connection's cached non-bypassing posture (#13722 Fix 5.1). Both still
#: execute `set_config` and the read-back as two statements in one round trip.
_COMBINED_ROW_TABLES = _sql_text_array(tuple(THE_RECORD_TABLES))
TENANT_GUC_SQL = (
    f"{_TENANT_SET_SQL}; "
    f"SELECT current_setting('{TENANT_GUC}', true) AS tenant, "
    + _role_posture_select(f"ANY({_COMBINED_ROW_TABLES})")
    + ", rc.seq AS cursor_seq, rc.mode AS cursor_mode "
    "  FROM pg_roles r "
    "  LEFT JOIN public." + RECORD_CURSOR_TABLE + " rc "
    f"    ON rc.org_id = current_setting('{TENANT_GUC}', true) "
    "   AND rc.graph_id = %s "
    " WHERE r.rolname = current_user"
)
TENANT_GUC_WARM_SQL = (
    f"{_TENANT_SET_SQL}; "
    f"SELECT current_setting('{TENANT_GUC}', true) AS tenant, "
    "       rc.seq AS cursor_seq, rc.mode AS cursor_mode "
    "  FROM (SELECT 1) AS one "
    "  LEFT JOIN public." + RECORD_CURSOR_TABLE + " rc "
    f"    ON rc.org_id = current_setting('{TENANT_GUC}', true) "
    "   AND rc.graph_id = %s"
)

#: The SCOPE-ONLY combined prologue (#14524 review): `set_config` plus the GUC
#: read-back and role posture in ONE round trip, but with NO `record_cursor`
#: join and a single `(org_id,)` bind. Every `scope_connection` caller that is
#: not an enumerated replay (read doors, `position=False`/SKOS-seed writes,
#: `allocate=True`) must not reference the allocator table at all: a database
#: that has not reached `20261116000001_record_cursor_allocator.sql` must keep
#: reading and writing as it did before #14524, and those paths never paid the
#: presence probe. The joined `TENANT_GUC_*` forms are reserved for the
#: enumerated replay that actually consumes the presence row.
TENANT_GUC_SCOPE_SQL = (
    f"{_TENANT_SET_SQL}; "
    f"SELECT current_setting('{TENANT_GUC}', true) AS tenant, "
    + _role_posture_select(f"ANY({_COMBINED_ROW_TABLES})")
    + "  FROM pg_roles r "
    " WHERE r.rolname = current_user"
)
TENANT_GUC_SCOPE_WARM_SQL = (
    f"{_TENANT_SET_SQL}; "
    f"SELECT current_setting('{TENANT_GUC}', true) AS tenant "
    "  FROM (SELECT 1) AS one"
)

#: The two combined-prologue spellings per posture state: the joined form (used
#: by an enumerated replay that consumes the presence row) and the scope-only
#: form (read doors and non-position/allocating replays). One tuple so callers
#: and tests can ask "is this the tenant prologue?" without missing one.
TENANT_GUC_PROLOGUE_SQLS = (TENANT_GUC_SQL, TENANT_GUC_SCOPE_SQL)
TENANT_GUC_PROLOGUE_WARM_SQLS = (TENANT_GUC_WARM_SQL, TENANT_GUC_SCOPE_WARM_SQL)

#: The per-layer node tables, and the canonical key column each one pins
#: `node_key` to (W1/Interface E: `(label, key)`, never a bare id).
NODE_TABLES: dict[str, tuple[str, str]] = {
    # table: (node_label, key column)
    # #15702 slice 2 — `Source` keys on the IMMUTABLE canonical `id`, not on
    # `url`. `url` is a mutable natural key (a rename moves it) and, since
    # #5012, not even single-valued per identity (`canonicalUrl`/`urlAliases`
    # hold the rest), so a row keyed on it cannot express the model. The two
    # columns hold the SAME value for every row written before this change
    # (`SourceCreated`/`DocumentCreated` both stamped `id`), so this is a change
    # of which column is authoritative for NEW rows, not a key move —
    # `20261212000001_record_source_id_key.sql` backfills only the rows that
    # carry no `id` at all.
    "source": ("Source", "id"),
    # #15734 — `Event` keys on the canonical `id`, not on `event_id`. The two
    # columns hold the SAME value (`_heal_event_identity` on the graph,
    # `20261210000005_record_event_id_key.sql` on the record), so this is a
    # change of which column is authoritative, not a key move; `event_id`
    # remains a mirrored alias and stays NOT NULL.
    "event": ("Event", "id"),
    "session": ("Session", "id"),
    # #9881 — `Object`/`Subject` key on the STABLE `id`, not on `name`. Under
    # #3590 the name is a MUTABLE natural key that two live entities may share,
    # so a name-keyed row cannot distinguish two incarnations, and a rename
    # either duplicates a row or orphans the one it replaced. With `id` as the
    # key a rename is an ordinary column patch (`name = $new`): the key never
    # moves, so nothing has to cascade through `node_identity` and `relation`.
    "object": ("Object", "id"),
    "subject": ("Subject", "id"),
    "point": ("Point", "id"),
}

#: node label → the record table that materializes it (the inverse of
#: :data:`NODE_TABLES`). An edge endpoint names its label, and the relation's
#: `(label, key)` FK is into `node_identity`, so the endpoint's key must be the
#: label's CANONICAL key (`Object`/`Subject`→`id` since #9881, `Source`→`id` since
#: #15702 slice 2, `Point`/`Session`→`id`, `Event`→`id` since #15734), resolved
#: from the projection's own node row — never the raw journal id.
_LABEL_TABLES: dict[str, str] = {
    label: table for table, (label, _key_column) in NODE_TABLES.items()
}

#: The columns an `EntityMutated`/`EntityLinked` record's identity
#: (`payload["id"]`) is matched against, per node table. The graph fold matches
#: the label's OR-set identity (`_ENTITY_ID_PROP` +
#: `_CANONICAL_ENTITY_SECONDARY_ID_PROPS`), and the record matches the identity
#: it STORES.
#:
#: Every table matches `node_key`, the leading column of its
#: `(org_id, graph_id, node_key)` primary key. Each node table's CHECK
#: constraint pins `node_key = id` — `point`/`session`/`event` from the original
#: record schema (Event re-pinned by #15734), `object`/`subject` since #9881
#: (`chk_*_node_key_is_contract_key`, migration `20261027000001`), `source`
#: since #15735 (`chk_source_node_key_is_contract_key`, migration
#: `20261212000001`) — so `node_key = %s` is the SAME identity predicate as
#: `id = %s`, answered by an Index Scan/Index Only Scan on the primary key.
#: Matching `id` is NOT interchangeable: `id` has no index of its own, and
#: PostgreSQL cannot rewrite `id = %s` through the CHECK constraint, so on
#: `public.object` (147 MB live) every resolve becomes a full Seq Scan (#16860).
#:
#: ⛔ Do not add `id` back, or widen `object`/`subject` to `("id", "name")`:
#: `EntityMutated` and `EntityLinked` payloads ARE ids, and an unranked
#: `id = %s OR name = %s` is a UNION with no precedence — it can pick a
#: different row than the fold's `MATCH {id:$id}` and fan an edge out over two
#: carriers. `_endpoint_resolution`'s `prefer=` lever exists for that ordering
#: problem; this table is not where it belongs.
#:
#: ⛔ NOT EVERY EDGE ENDPOINT IS ADDRESSED THIS WAY, and #9972 is what happens
#: when one silently is. A STRUCTURAL `DirectEdgeRepoint` descriptor (pass-2b)
#: names its target by the node's **replay key** — `stub_key`
#: (`projection/edges.py`) emits a `name` for
#: `aboutSubject`/`aboutObject`/`aboutEvent`/`aboutPoint` and a `url` for
#: `aboutDocument`/`extractedFrom` — because the GRAPH resolves it that way
#: (`resolve_structural_target`). Resolving it through THIS table matched a
#: node property against `node_key`, which is a successful 0-row statement: the
#: successor's edge was never written, in silence. That family has its own
#: resolver (`_structural_target_resolution`) instead.
_ENTITY_MATCH_COLUMNS: dict[str, tuple[str, ...]] = {
    "point": ("node_key",),
    "session": ("node_key",),
    "event": ("node_key",),
    "object": ("node_key",),
    "subject": ("node_key",),
    "source": ("node_key",),
}

#: The ONE declaration of the `_emit_event` ENVELOPE keys (`sdk._JOURNAL_ENVELOPE_KEYS`
#: aliases this tuple). The graph fold (`projection/edges.py::_fold_concept_linked`)
#: and the record projection (`_skos_mutation_statements::link_concept`) both derive
#: their strip set from it, so the three surfaces cannot drift.
JOURNAL_ENVELOPE_KEYS: tuple[str, ...] = (
    "type", "id", "point", "payload",
    "event_id", "ts", "recorded_ts", "initiated_by", "projection_version",
    "seq", "_skos_inferred",
)

#: ``_emit_event`` owns these envelope keys; they are never node properties.
ENVELOPE_KEYS: frozenset[str] = frozenset({
    "type", "ts", "event_id", "initiated_by", "projection_version", "seq",
    # ⚠️ `agent_id` is DELIBERATELY NOT here, though the record must not keep it
    # as a NODE prop: this set is not only a props set — `_journal_row` filters
    # the DURABLE `public.journal_event.payload` through it, while the JSONL
    # journal keeps `agent_id` (`sdk._journal_record_payload` subtracts
    # `_JOURNAL_ENVELOPE_KEYS`, which does not name it). Adding it here truncated
    # the record's own event stream on every API-door record — a NEW divergence
    # between the two journals, introduced by the fix whose premise is that they
    # must not diverge (#9078 review). The props strip is `_RECORD_ONLY_KEYS`'
    # job, and `test_agent_id_is_dropped_like_the_fold_drops_it` is the leg that
    # keeps it.
})

#: The ONE record type whose whole job is to carry §9.1's narrative into the
#: record (#9555 / R7). Declared ONCE here and imported by its producer
#: (`hosted_api._narrative_carrier`), so the producer and the registry cannot
#: spell the type differently — the class of defect that made
#: `create_document(type="SourceCreated")` journal nothing at all.
NARRATIVE_RECORD_TYPE = "SessionNarrated"

#: The ONE record type whose whole job is to carry a capture's raw TURN SET into
#: the record (#10017, step 3 of the ruling on that issue). Declared ONCE here and
#: imported by its producer (`sdk._write_capture_turns`), for the same reason as
#: :data:`NARRATIVE_RECORD_TYPE`: a producer and a registry that spell one type
#: two ways is the class of defect that made
#: `create_document(type="SourceCreated")` journal nothing at all.
#:
#: ⚠️ STEP 7 EMITS IT NOW (this change), and the two halves have to be read
#: together or the swap looks like a data loss:
#:
#:   * the per-turn `PointAdded` records it replaces ARE the record's turn-row
#:     write (`_write_capture_turns` issues no row statement of its own, and the
#:     graph write is already skipped once the record is armed — measured: drop
#:     them and the record projects zero turn rows). So the carrier must give the
#:     record that row write in the SAME change: `_turn_row_statements`, one
#:     `public.point` row per turn at `cache_tier = 'record_only'`.
#:   * the GRAPH half is `projection/__init__.py::_NO_PROJECTION_FOLD` — declared
#:     there so both replay engines treat the type as recognized-and-not-folded
#:     instead of "unrecognized event type" / `record_non_folded`.
#:
#: ⛔ AND STEP 7 INHERITS A THIRD STORE, not just the two this type names. The
#: per-turn `PointAdded` records it replaces are ALSO the `:GraphEvent` /
#: claim-transition stream — `sdk._GRAPH_EVENT_TYPES`, `shared_state.events
#: .CLAIM_EVENT_TYPES`, and `docs/event-catalog.md`'s `PointAdded` row ("one per
#: `{session_id}_t{i}` turn Point") — which is what `poll_events` serves.
#:
#: **THE DECISION THIS CHANGE RECORDS (it was required by #10017's own
#: instruction of 2026-10-27T03:21:55Z, "either a store-only per-turn emission or
#: the recorded decision to drop turns from `poll_events`"): turns LEAVE
#: `poll_events` on the record-armed lane, and NO store-only emission replaces
#: them.** The reason is the one that decides it: on this lane the writer
#: deliberately stores no turn NODE, so a `:GraphEvent` about a turn would
#: advertise an entity the graph does not hold — a subscriber would be told about
#: a Point no graph read can return. ⛔ AND NOTHING COMPENSATES FOR IT ON THE
#: FEED: `SessionRecorded` is NOT in `_GRAPH_EVENT_TYPES` either, so it writes no
#: `:GraphEvent` row and `poll_events` (which serves `event_store.read_after`)
#: never sees it — on the armed lane the change feed's visibility therefore ends
#: with the EXTRACTION lane's claim Points, which are unaffected and stay
#: `PointAdded`. The capture's own session-level record is JSONL only (durable
#: in `public.journal_event` / the journal file), and the whole transcript is
#: served by `get_session_detail` from the record, which is where §9.1/D1 puts
#: it — a READ, not an announcement. Do not write a comment here claiming the
#: feed still announces the capture; it does not. `TurnsRecorded` must NOT be
#: added to `_GRAPH_EVENT_TYPES` to "restore" the rows — that set's shape is a
#: recorded decision, and adding a JSONL-only carrier to it would make an event
#: with no entity. Pinned by `tests/test_10017_turn_carrier_replay.py`
#: (`test_an_armed_capture_writes_NO_graph_event_for_its_turns`), so the drop is a
#: stated decision rather than an untested side effect of a type rename.
TURNS_RECORD_TYPE = "TurnsRecorded"

#: ⛔ THE PAYLOAD IS PINNED TO THE WRITER'S, so step 7 is a MOVE and not a
#: reshape. Each entry of the carrier's ``turns`` list is one of the
#: ``_turn_snapshot`` dicts `sdk._write_capture_turns` builds today, verbatim —
#: these keys ALWAYS, plus ONE of the embedding-identity branches
#: (``embedding_preserved`` XOR the three stamps) and INDEPENDENTLY
#: ``embeddingText`` on the enriched branch, MINUS (never partially) the
#: ``TURNS_SNAPSHOT_UNATTESTABLE_KEYS`` when the writer could not attest them.
#: ⛔ "at most one key of the optional set" was the sentence here until #10523
#: review P3, and it is FALSE on the enriched preserved capture the writer can
#: now emit: that snapshot carries ``embedding_preserved`` AND ``embeddingText``
#: — two optional keys, because the text is a separate question from the vector's
#: identity. `_assert_snapshot_contract(optional=…)` takes a SET, so the two
#: coexist without tripping the contract; the prose, not the code, was wrong. The
#: ``contains_session`` link rides the EVENT ENVELOPE rather than the per-turn
#: dicts, exactly as it does for `PointAdded` (#3947: it is a capture-write
#: STRUCTURAL fact, restored by the projection's edge fold, and never a node
#: property the live write does not set).
#:
#: `tests/test_10017_record_carrier.py` reads the snapshots a REAL capture emits
#: — one with no vector, one that ENCODED one, one that PRESERVED one — and
#: compares them to these sets, so the pin is against the producer rather than
#: against this comment.
TURNS_SNAPSHOT_KEYS: frozenset[str] = frozenset({
    "id", "content", "pointKind", "speaker", "is_episodic", "status",
    "createdAt", "embedding",
})
#: ``embedding_preserved`` rides a snapshot ONLY when the live write PRESERVED a
#: prior vector instead of encoding one (#5004 round 3). The three IDENTITY
#: stamps are the other branch: `embeddings.stamp_journal_embedding(payload,
#: creating=True)` adds `embedding_model` / `embedding_revision` /
#: `embedding_text_hash` to the journalled point when the write DID encode one,
#: and deliberately withholds them from a preserved vector — that vector may come
#: from a DIFFERENT model, so attesting the active one would record a false
#: origin, the failure #5004/R1 exists to prevent. So these keys are optional one
#: branch at a time, NOT absent in practice. ⛔ Step 7 must carry them VERBATIM: a
#: carrier that kept `embedding` but dropped the identity would replay a vector
#: with no origin, which is the silent model change the stamps expose.
TURNS_SNAPSHOT_OPTIONAL_KEYS: frozenset[str] = frozenset({
    "embedding_preserved",
    # #11821 P0: the width the snapshot's vector text was written at. OPTIONAL
    # for the same reason as the identity stamps below: `stamp_journal_embedding`
    # is the only writer and it is GUARDED at the call site (`#5148` — a write
    # must not depend on an import), so a capture whose seam was unimportable
    # journals the vector with no width — exactly the pre-#11821 shape, which
    # this set must keep accepting.
    "embedding_width",
    "embedding_model", "embedding_revision", "embedding_text_hash",
    # #8488 scope 1: the enriched text the turn's vector describes rides the
    # snapshot ONLY on the branch where the gate was ON and the enrichment
    # produced a text. It stays OPTIONAL because the OFF branch is byte-identical
    # to pre-#8488 (no key at all). ⛔ Step 7 carries it VERBATIM for the same
    # reason as the identity stamps: a carrier that kept the vector and dropped
    # the text it describes would replay exactly the #4194 lie the field exists
    # to close.
    "embeddingText",
})
#: The keys a snapshot MAY OMIT — TOGETHER — when the writer could not attest the
#: stored value (#10021 review P3). ``sdk._write_capture_turns`` journals
#: ``status``/``createdAt`` as what the write LEAVES, and both folds apply them
#: ABSOLUTELY, so a capture whose prior-row read failed must OMIT both keys
#: (``_UNATTESTABLE``) rather than assert its own ``now``/``draft`` — which would
#: re-stamp ``created_at`` and DEMOTE a promoted turn on the store of record.
#:
#: ⛔ WHAT THE OMISSION BUYS IS THE **UPDATE** ARM, NOT BOTH (#10021 review P3).
#: ``_upsert_statement`` builds the ``INSERT ... (columns)`` list and the
#: ``DO UPDATE SET`` list from the SAME ``col_values`` keys (its ``columns =``
#: and ``updates =`` lines), so
#: an omitted key is absent from both: a row that ALREADY exists keeps its values
#: (the half the writer needs), and a row that does NOT exist takes the column's
#: declared DEFAULT — or NULL, since ``public.point.status`` / ``created_at`` are
#: nullable ``text`` with no default (PostgreSQL: "each column not present in the
#: explicit or implicit column list will be filled with a default value, either
#: its declared default value or null if there is none"). The fresh-row NULL is a
#: RECORDED RESIDUAL, stated at its producer (`sdk._write_capture_turns`) and
#: pinned by `tests/test_10000_turns_record_only.py::
#: test_the_omitted_pair_is_safe_on_the_update_arm_only`. ⚠️ A `coalesce(EXCLUDED.
#: c, point.c)` on the conflict arm would NOT close it — on a fresh insert
#: ``EXCLUDED.c`` IS that NULL; only a column DEFAULT would.
#:
#: ⛔ THIS SET IS WHY THE ALWAYS-SET ABOVE CAN KEEP ITS PROMISE. Declaring
#: ``status``/``createdAt`` unconditional while an arm omits them left the pin
#: that reads a REAL capture (``tests/test_10017_record_carrier.py``) passing only
#: because its leg never reached that arm — a capture that did would red it with a
#: message naming the wrong cause. The variance is now declared here instead of
#: living where only the writer knows it.
TURNS_SNAPSHOT_UNATTESTABLE_KEYS: frozenset[str] = frozenset({
    "status", "createdAt",
})

#: The `public.point.cache_tier` domain (#10017 R2). The column's own CHECK
#: (`supabase/migrations/20261029000001_record_point_cache_tier.sql`) is the authority
#: the database enforces; this pair is the value the PROJECTION writes, and
#: `tests/test_10017_turn_carrier_replay.py` pins the two declarations together
#: so a domain change cannot land on one side only.
#:
#:   * ``graph``       — the record and the cache both hold the row (the default,
#:                       and every row written before the tier existed).
#:   * ``record_only`` — the record holds it, the graph must not (§9.1's tier).
#:                       `cache_projection.read_record_view` skips these rows, so
#:                       `rebuild_from_record` and a journal rebuild agree.
GRAPH_TIER = "graph"
RECORD_ONLY_TIER = "record_only"

#: The journal's record-type vocabulary. Sourced from the graph fold's own
#: dispatch (`tortoise/projection/`) and the producers' emit sites, and pinned
#: by `tests/test_record_projection.py` against both. A type that appears in a
#: producer but not here is exactly the silent-skip defect totality forbids.
JOURNAL_EVENT_TYPES: frozenset[str] = frozenset({
    "PointAdded",
    "OperatorAdded",
    "PointPromoted",
    "OperatorPromoted",
    "PointRevised",
    "PointRetracted",
    "PointSuperseded",
    "PointInvalidated",
    "PointsMerged",
    "OperatorAnnotated",
    "ConfidenceChanged",
    "EdgeMessageChanged",
    "EntityMutated",
    "ObjectRegistered",
    "ObjectSuperseded",
    "SubjectAdded",
    "EventRecorded",
    "SourceCreated",
    "SourceVersioned",
    "DocumentCreated",
    "SessionRecorded",
    NARRATIVE_RECORD_TYPE,
    TURNS_RECORD_TYPE,
    "SessionDeleted",
    "EntityLinked",
    "DirectEdgeCreated",
    "DirectEdgeDeleted",
    "DirectEdgeRepoint",
    "BatchIdStamped",
    "DedupeRecorded",
    "DedupeRejected",
    "EntityBindingRefused",
    "IngestStarted",
    "CalibrationRecorded",
    "FencedWriteAborted",
    # SKOS taxonomy (#15781, #15705 Phases 1–3)
    "ConceptSchemeUpserted",
    "ConceptCreated",
    "ConceptUpdated",
    "ConceptSuperseded",
    "ConceptLinked",
    "EntityKindSet",
    "EntityTagged",
    "EntityUntagged",
    # Choice-set journal (#15195 / #16417) — `docs/architecture/CHOICE-SETS.md`
    # §6.4. The set is not an operator: membership lives in `:GraphEvent` rows
    # (`public.graph_event`), folded directly by
    # `choice_sets._journal_rows_from_record`, while
    # the carrier `hasMember` edges project via `DirectEdgeCreated` and the pair
    # operators via `OperatorAdded`.
    "SetCreated",
    "MemberAdded",
    "MemberRetired",
    # Provenance-tagged reversible entity merge (#16644) — entity property
    # updates (`aliases`, `externalIds`, `resolved_from`, `merge_receipt`,
    # `merge_history`, `dedup_rejected_targets`) project via `EntityMutated`;
    # these records carry the merge/reversal receipt and edge-repoint replay
    # descriptors for `rebuild_all`.
    "EntityMerged",
    "EntityMergeReversed",
})


class RecordProjectionError(Exception):
    """Base class — a record projection failure is loud, never a warning."""


#: The attribute :func:`replay` stamps on an exception raised while the PLAN was
#: being built — i.e. BEFORE any statement ran (#11783).
#:
#: It exists because the exception CLASS cannot answer that question: the base
#: :class:`RecordProjectionError` is also what a STORE or CONFIG refusal raises
#: after the connection is up (the tenant-GUC read-back, a bypassing role, the
#: cutover guard), and :class:`RecordStatementError` covers a statement that
#: executed and failed. ⚠️ A schema that is NOT ON DISK is the one such refusal
#: that lands on the OTHER side (`table_columns()` runs inside the plan build),
#: so it is stamped like any other plan-build refusal — the operator line names
#: the redeploy for it rather than pretending one bucket fits every cause.
#: `record_writer` counts a
#: plan-build refusal apart from `write_failed`, and the phase is the fact that
#: separates them — see the marking site in :func:`replay` for why it is an
#: attribute set at ONE call site rather than a new class raised at many.
PLAN_BUILD_PHASE_ATTR = "record_plan_phase"


class RecordStatementError(RecordProjectionError):
    """One PLAN statement failed to execute — naming WHICH one, and why (#10620).

    ``replay()`` used to let the driver's exception escape unadorned, and the
    only consumer that logs it (`record_writer.RecordWriter.write`) formatted
    ``type(exc).__name__`` — so a live deployment reported
    ``the record write failed … (InvalidTextRepresentation)`` and nothing else.
    That is exactly enough information to know a row was lost and NOT enough to
    know which one or why: 302 point records were dropped by ONE column
    (``public.point.search_keys`` declared ``jsonb``, producer emitting a flat
    string) over five hours, and the deployment's own log could not name it.

    The message therefore carries, all of it derived from the statement that
    actually ran rather than from a guess: the driver's own PRIMARY message
    (:func:`_driver_fault` — its SQLSTATE and its terse ``M`` field, never the
    ``DETAIL``/``CONTEXT`` fields that quote the refused row), the statement's
    ordinal, its verb and table, and the columns it wrote with their (bounded)
    values. The primary message is the half that names the FAULT (``invalid input
    syntax for type json``); the columns are the half that names the SUBJECT.
    Neither alone answers "which column, which row, why".

    ⛔ ``str(exc)`` IS NOT CARRIED, on purpose (#10648 review P2): on a driver
    error it is the protocol's fields CONCATENATED, so the value this line
    withholds (`search_keys=<15 chars withheld>`) came back verbatim through the
    driver's own `CONTEXT` clause. See :func:`_primary_message`.

    ⛔ THE MESSAGE FORM IS COMPOSED TO FIT THE WRAPPING CONSUMER'S BUDGET
    (:func:`_failure_line`), because `record_writer._bounded_cause` keeps the
    HEAD of a message: a line over its limit loses the TAIL, which is where that
    form puts the driver's fault clause — the half that says what went wrong
    (#10648 review P2). ⚠️ That budget argument holds for the MESSAGE arm only,
    and this note said it as though it covered the class: the cause form puts the
    fault at the HEAD and :func:`Statement.attribution` — a column list of
    unbounded length — in the TAIL, so an over-budget cause-form line loses the
    SUBJECT instead. Nothing is lost that matters (`_bounded_cause` is applied to
    a message this class RECEIVES, not to one it composes, and both arms keep the
    fault), but a reader who trusted the sentence above would size the two arms
    wrongly (#10726 review, P3).

    ⚠️ TWO CALL SHAPES, because two lineages of this attribution met in the
    batch fold and both are load-bearing:

    * ``RecordStatementError(<message>)`` — what :func:`replay` raises, with the
      line composed by :func:`_failure_line` around
      :func:`_statement_attribution` (verb, table, declared columns, and the
      driver's cause, all budgeted together).
    * ``RecordStatementError(statement, cause, index=…, total=…)`` — what a
      caller that still HOLDS the :class:`Statement` passes (a repair script, a
      backfill, a test): the message is then
      :func:`Statement.attribution` (``value_types()``, i.e. the Python type of
      every bound value and whether a `jsonb`-column string parses) plus the
      cause, so neither form can produce a report missing the fault clause.

    ⛔ THE CAUSE FORM ALSO ADMITS A BARE STRING, because the signature does
    (``statement: Statement | str``). A message string passed WITH a cause
    degrades to its own text instead of raising: calling ``.attribution()`` on a
    `str` would replace the driver's real cause with an ``AttributeError``
    raised from the reporter itself — the "lost row nobody can attribute"
    failure this class exists to end. Both arms keep the fault clause, so no
    call shape is a trap.

    ⛔ AND BOTH ARMS COMPOSE THE FAULT CLAUSE THE SAME WAY — ``_driver_fault``
    (#11121). This one composed it as ``type(cause).__name__: {cause}``, i.e.
    ``str(cause)``, which on a driver error is the protocol's fields
    CONCATENATED: the ``DETAIL``/``CONTEXT`` clause quotes the refused row or a
    prefix of its values, so the withhold documented above was true of the
    message arm and false of the cause arm. The leak is entirely the DRIVER's
    clause — the cause arm's own half (:meth:`Statement.attribution`) renders
    ``value_types()`` and carries no bound value at all, and
    :func:`_column_pair` is reached only from the message arm — so what came
    back verbatim was *whatever the driver chose to quote*, not necessarily every
    withheld value: pre-fix, on this PR's own fixture, the refused ``search_keys``
    token reappeared. That fixture names nothing but ``search_keys`` in its
    ``DETAIL``/``CONTEXT``, so it witnesses the leak rather than its extent — a
    `CHECK` violation's ``DETAIL`` quotes the whole row, and none of the other
    withheld columns has to appear for this arm to be the wrong place to compose
    the clause. ``RecordStatementError``
    carries neither ``diag`` nor ``pgcode``, and ``record_writer._bounded_cause``
    narrows only on the OUTER exception's own ``diag``/``pgcode``, so it could
    not repair this either — before this change it took its ``str(exc)`` branch
    with the driver's ``DETAIL`` already embedded here. Those are two permanent
    facts and one PRE-FIX consequence, and the tense is load-bearing (#11124
    review cycle 4): the facts are unchanged, which is why this layer is the
    only place the leak can be closed, but the consequence is not — the
    narrowing still runs on every one of these errors and no longer has a driver
    ``DETAIL`` to find.

    ⚠️ AND THE NARROWING IS NOW SHAPE-BLIND, which is the one thing this fix
    costs (#11124 review P3). :func:`_primary_message` falls back to the FIRST
    LINE of ``str(exc)`` for every exception, not only a driver-shaped one, so a
    multi-line NON-driver cause keeps its first line and drops the rest —
    measured, on a `Statement` cause: ``ValueError("line one\\nline two")``
    reported ``ValueError: line one`` where the pre-fix arm carried both. A cause
    whose FIRST line is BLANK keeps nothing at all: ``splitlines()`` yields the
    empty head, :func:`_primary_message` returns ``""``, and
    :func:`_driver_fault` renders the type alone — ``ValueError("\\nline two")``
    reports ``failed (ValueError)`` with no ``…``/``<withheld>`` marker, i.e.
    indistinguishable from a cause that genuinely carried no message
    (#11124 review cycle 3). It is
    the same narrowing the message arm has applied SINCE #10648 (before it,
    :func:`replay` composed ``f"{type(exc).__name__}: {exc!s}"`` — full
    ``str(exc)`` — and only then took ``_driver_fault(exc)`` inside
    ``_failure_line``), so the two arms are now consistent
    rather than newly wrong. Stated because ``_bounded_cause`` escapes newlines
    rather than dropping them (`record_writer._bounded_text`), i.e. pre-fix those
    lines DID reach the log stream.
    ⚠️ Cited by SYMBOL, not by line: two review cycles in a row found this
    paragraph's line numbers dead, because every prose insertion above the call
    site moves it (the second correction was measured against the pre-edit file).
    A name survives an insertion; a number does not.

    ⚠️ THE COST IS BOUNDED TO A MULTI-LINE **NON-DRIVER** CAUSE, and that
    qualifier is load-bearing rather than decorative (#11124 review cycle 2):
    the only in-tree multi-line cause is DRIVER-SHAPED — the
    :class:`_DriverShapeError` double in
    ``tests/test_9548_record_search_keys_shape.py`` (the other ``pgcode``/``diag``
    double in-tree, :class:`_DriverError` in
    ``tests/test_record_searchkeys_10620.py``, is never passed as a *cause*) —
    and for that shape :func:`_primary_message` returns the protocol's
    single-line ``M`` field, so nothing is lost. It is the plain
    ``Exception("a\\nb")`` shape that loses its tail, and no in-tree caller
    passes one.

    No in-tree PRODUCTION caller builds this form today (only :func:`replay`
    raises the class, via the message form; the cause form is built by this
    module's own tests), which is exactly why it is pinned by a test rather than
    left as a trap for the repair script or backfill the form is documented for.
    """

    def __init__(self, statement: Statement | str,
                 cause: BaseException | None = None, *,
                 index: int = -1, total: int = -1) -> None:
        if cause is None:
            super().__init__(statement)
            return
        where = (f"statement {index + 1}/{total}" if index >= 0 and total > 0
                 else "statement")
        detail = (statement.attribution()
                  if isinstance(statement, Statement) else str(statement))
        super().__init__(
            f"{where} failed ({_driver_fault(cause)}) — {detail}"
        )


class UnknownJournalRecordType(RecordProjectionError):
    """Interface A's *total* clause: an event with no handler is a FAILURE.

    Raised for a record type this projection does not know at all. `#5285`
    asserts `rebuild == live` for the graph; the record's half is that a
    replay which cannot account for every record it consumed cannot claim to
    be the record.
    """


class RefusedJournalOperation(RecordProjectionError):
    """A record this projection knows but will not silently materialize.

    Distinct from :class:`UnknownJournalRecordType` on purpose: a **declared**
    refusal (e.g. an `EntityMutated` op no writer produces yet) is a different
    fact from an **undeclared** type, and collapsing the two would hide which
    one a new producer tripped.
    """


class JournalPositionCollision(RecordProjectionError):
    """An absorbed journal position holds content this write would not produce, or one this
    write captured at a different instant (#9318).

    `public.journal_event` is keyed `(org_id, graph_id, seq)`, and the schema
    calls that key *"the idempotency key: applying a position twice is a
    no-op"*. That is true of a **replay** — the same record, numbered the same
    way — and false of a **collision**. The ordinal is a fact of ONE journal
    FILE (`EventLog.append`, #9190) while the key is per `(org, graph)`: a
    tenant holding two durable journals numbers each from 1, so their positions
    land on each other. So does any journal whose numbering resumes below the
    tenant's existing high-water mark — a restore, a rotation, a truncation, a
    rebuild (`#9318`'s reachability comment, `tortoise/backup.py:638`).

    The table is append-only by TRIGGER, so the row that arrived first KEEPS the
    key and the later record's layer rows are written underneath a position row
    naming a different event. Before this class existed that was silent: the
    live write reported `applied`, the wiring gate printed `WIRED`, and no
    counter moved. A mis-index is not a gap — the record then answers questions
    about position N with another journal's record.

    ⛔ WHAT THIS IS NOT: a violation of idempotency. Re-applying the SAME
    position with the SAME content is a replay, stays a SILENT no-op, and never
    raises this. `replay()` asks Postgres to compare the surviving row's
    `event_type`/`payload`/`recorded_at` with what it was about to write, and
    that comparison is NECESSARY but not sufficient for a refusal: a difference
    it can read as this record's own drift (same type, same capture, moved
    payload, and no contradicting identity — see below) is silent, and a
    capture-time difference alone IS a refusal even
    though the content matches. A guard that turned every replay into an error
    would be a worse defect than the one it fixes, which is why the comparison
    is content AND capture, not merely "the key was taken".

    ⛔ AND IT RETIRES — BY DELETION, ATOMIC WITH THE KEY CHANGE. This is a
    DETECTOR, not the repair: the fix is journal IDENTITY in the key — a journal
    column, or a per-tenant ordinal allocator — which is `#12894`'s schema
    decision and deliberately NOT taken here (two designs of one ordinal is the
    duplication this lane refuses to add).
    ⛔ **DELETE THIS GUARD WITH THE KEY CHANGE; leaving it in place converts
    legitimate old-journal replays into REFUSALS.** The earlier wording here
    claimed that once the key carries the journal "this guard simply never fires"
    — that is backwards (#12904 review P1-4). After `#12894` a conflict IS
    same-journal-same-seq, so a payload difference there is necessarily THIS
    record's own DERIVATION DRIFT — and a drift whose identities still AGREE (or
    are one-sided / absent) is absorbed SILENTLY (reported to NOBODY: no
    exception, no counter, no log line), so the guard does not speak to that
    case. What it would still REFUSE is everything
    the drift split does not absorb: a capture time this record's OWN derivation
    moved, an identity value that derivation re-keyed at the same instant, and
    every difference a `ts`-less write cannot compare at all — i.e.
    legitimate replays of ONE journal, turned into refusals by a guard the key
    change has made unnecessary.
    And it could not even produce a coherent refusal —
    :func:`_refuse_a_journal_collision` reads the position statement's bind
    parameters POSITIONALLY, so the new key re-binds them (`journal_id` as
    `seq`, `seq` as `event_type`) and the guard now BAILS on a shape it does not
    recognise instead of guessing. Retirement is therefore a deletion on the
    same commit as the key change, listed as an acceptance item on `#12894`.

    The message names the position and BOTH SIDES — two records, or one record
    and its earlier derivation — by `event_type`, payload digest and payload
    size. It does not name a journal, because the row carries
    no journal identity to name — that absence is precisely what `#12894`
    decides. It also quotes no payload text: the record's own failure lines
    withhold content, and a payload can carry the tenant's own words.

    ⚠️ THE ONE CASE THAT IS NOT A COLLISION: DERIVATION DRIFT (#12904 P0-1).
    The comparison is between the durable payload and the payload THIS TREE
    derives now, and the durable one is a snapshot of a DERIVATION
    (`_journal_row` strips `ENVELOPE_KEYS`; that set is an actively argued
    surface, not a constant — see its own note about `agent_id`). A change to
    that derivation therefore makes an OLD row's content differ from what this
    tree would write for the SAME record at the SAME position.

    That is not a second record, and refusing it made every position written
    before the change un-replayable — the repair story (`replay` heals the
    record) silently version-pinned to the tree that wrote the row, which is the
    OPPOSITE of the idempotency this class exists to protect. `recorded_at` is
    what makes the two SEPARABLE, mostly: it is stamped at CAPTURE
    (`_journal_row` binds
    `COALESCE(%s::timestamptz, now())`), so a re-derivation of the payload
    preserves it, while a second write normally brings its own. ⚠️ "Mostly" is
    load-bearing: an equal instant does not PROVE one record — the "⚠️ RESIDUAL —
    WHAT THE VERDICT STILL CANNOT SEE" section below is where it does not — it is only the
    coordinate the drift reading rests on. The verdict is therefore:

    * same `event_type`, same `recorded_at`, different payload, AND an identity
      reading in `_SILENT_IDENTITY_STATES` (`agrees`/`one_sided`/`none` — the
      allow-list, never "not `disagrees`") ⇒ **READ AS DRIFT**: the same record,
      re-derived. Reported to
      NOBODY — no exception, no counter, no log line. The POSITION row was
      already consumed and stays as the first derivation wrote it (the table is
      append-only by trigger); the LAYER rows this write re-derives do LAND —
      the guard returns without raising, so the write reaches its own commit and
      the record is repaired to the new derivation. That is the repair story,
      and it is why this arm is silent rather than fatal;
    * anything else ⇒ a COLLISION, and this class.

    ⛔ THE POLARITY THAT DECIDES THE TIE: silence is EARNED, never defaulted.
    The guard is silent on ONE piece of POSITIVE evidence that the position
    holds THIS record — the conflict query returning NO row: identical type AND
    payload, which for a `ts`-bearing write is also an identical capture, while a
    `ts`-less write's capture disjunct is INERT (it compares nothing, so the
    instant went unexamined — see `capture_state="unknown"`) — and on ONE GATED
    READING: identical type AND identical capture time, which is the DRIFT
    reading and NOT evidence of identity, taken ONLY when the two payloads do
    not name contradicting identities (`_identity_evidence`). ⚠️ A content match
    at a DIFFERENT capture is NOT silent: the `recorded_at` arm selects it and
    it refuses (that is the shape `#9318` names). A difference it cannot
    attribute to drift is NOT silently absorbed. Besides the capture-time
    difference named just above there are TWO of them, and neither is a content
    difference in the SQL sense:
    (1) this write carrying no `ts`, so its capture time cannot be compared, and
    (2) a pair at one instant whose payloads name CONTRADICTING identities
    (`disagrees` — the drift shape is one record with its own identities intact,
    so a contradiction rules it out). ⛔ There is no third: the complement of
    `_SILENT_IDENTITY_STATES` is exactly `disagrees` today, so an unenumerated
    state a later edit adds would join (2)'s arm, not form a new one.
    Both refuse, and BOTH carry a false-red cost:
    the first is residual shape (a), and a SUBSET of the second is shape (c) — a
    one-record re-derivation that re-keyed a shared identity value, which the
    durable line cannot tell from a second journal. The three shapes are listed at
    the end of this section.

    ⛔ AND WHAT THE REFUSAL MAY STILL NOT DO: assert ONE cause. What reaches
    this class is a different `event_type` at the row, a different capture time,
    a payload pair whose identities CONTRADICT at one capture instant, or a
    comparison this write cannot make for want of a `ts` — and each admits
    more than one story: a second durable journal, a
    restore, a rotation or a rebuild numbering below the high-water mark on one
    reading; a derivation that moved a record's own `ts`, re-keyed its identity,
    or a write with none to compare, on another. The message therefore states
    the possibilities ONCE
    and appends only the MECHANICAL reading of the two payloads
    (:func:`_identity_evidence`) — what identities they both carry, whether they
    agree, disagree, exist on one side only, or are not comparable. That reading
    is a fact about the payloads and supports no cause on its own, so it may not
    CHOOSE one for the diagnosis: the durable payload carries no record id at all
    (`event_id` is stripped by `ENVELOPE_KEYS`, and there is no journal column),
    and `id`/`node_key`/`session_id` are COORDINATES a record shares with its
    neighbours. Three earlier cuts of this class let the reading DECIDE the
    diagnosis — "the SAME record", "two DIFFERENT records", "two records about
    one node" — and each was falsified in review for exactly that reason.
    ⛔ IT DOES DECIDE ONE THING (#9318): whether a same-type/same-capture payload
    difference is absorbed as drift or refused as a collision. That is a use of
    the FACT (`disagrees` rules out the drift shape: one record re-derived with
    its own identities intact), not a cause — the
    refusal's message still names both causes, because a contradiction is
    undecidable between a second journal and a re-keyed record.

    ⚠️ RESIDUAL — WHAT THE VERDICT STILL CANNOT SEE, stated rather than implied
    (#12904 P0-2, restated after the `recorded_at` arm). `_journal_row` builds
    the durable payload by filtering `ENVELOPE_KEYS` out of the record, so the
    row carries none of `event_id`, `initiated_by` or `projection_version`: two
    records differing ONLY in those bind identical content AND identical
    capture, and are absorbed as one. **Only `event_id` is unrecoverable in the
    sense that matters** — it is the field that would have identified a record,
    and no comparison of the durable row can reach it; `initiated_by` and
    `projection_version` are compared by nothing here either, but neither names
    a record. `ts` is NOT in that list: it is carried as `recorded_at` and this
    guard now compares it, which is why the reachable #9318 shape — two durable
    journals ingesting the SAME document, apart only in capture time — is
    REFUSED rather than absorbed.
    ⛔ THE MIRROR SHAPE, AND WHY IT IS NOW REFUSED (#9318). A pair differing only
    in payload at ONE capture instant used to land on the drift reading with
    `_identity_evidence` never consulted — so where it would have answered
    `disagrees` (the durable row naming `obj-a` against this write's `obj-b`) the
    refuting evidence was discarded and TWO DIFFERENT RECORDS were absorbed as
    one. Two different records CAN share an instant: `ts` is a per-record value
    the EMISSION path supplies (`_journal_row` binds `record.get("ts")`, and
    `_emit_event` accepts a `recorded_ts`, minting `now_iso()` only when none is
    given — `sdk.py`), so nothing ties the instant to the record's identity — a
    caller of that seam may hand one clock reading to several records, and two
    independent mints can also land on the same microsecond. ⚠️ ITS COST WAS NOT
    ONLY THE MISSING ERROR: the POSITION row was absorbed (append-only, it keeps
    the first record's content) while the second record's LAYER rows were applied
    and COMMITTED — the guard returned without raising, so the write reached its
    own `commit()` — i.e. its content landed at the first record's position,
    which is the mis-index shape `#9318` exists to stop.
    ⛔ THE DRIFT READING IS THEREFORE GATED ON THE IDENTITY EVIDENCE (the option
    B recommended on `#9318`, and the one taken): `disagrees` refuses; `agrees`
    (the common re-derivation — same node id, moved payload), `one_sided` and
    `none` keep the silent repair path, because refusing THOSE is what made every
    position written before a payload-derivation change un-replayable (#12904
    P0-1). The boundary is pinned in both directions by
    `tests/test_9318_journal_collision.py`
    (`test_a_same_capture_instant_pair_is_REFUSED_when_the_identities_disagree`,
    `test_a_re_derived_record_replays_SILENTLY`,
    `test_a_same_capture_pair_with_no_comparable_identity_stays_SILENT`,
    `test_a_ONE_SIDED_identity_at_one_instant_stays_SILENT` — one leg per state,
    so a future tightening that would break the state a reader expects to survive
    reds on ITS leg rather than on the unit reads alone).
    ⚠️ WHAT STILL CANNOT BE SEEN: a pair that shares an instant AND whose
    identities do not CONTRADICT — `agrees` (a shared node coordinate, moved
    payload), `one_sided` (exactly one side writes an identity) or `none` (no
    COMMON comparable identity — neither side names one, each names only keys the
    other does not, or both name one in scopes that cannot be paired, e.g. a
    snapshot section on one side and the top level on the other)
    — reads as drift, because a coordinate cannot identify a record and a
    pairing that never happens cannot contradict. `#12894`'s journal IDENTITY in
    the key removes that with the rest of the residual, because two journals can
    then no longer meet at one position at all.
    ⛔ The remaining false-red subset, named rather than implied — and it has THREE
    shapes, not two. (a) A write with NO `ts` whose payload derivation has changed
    at a position an earlier derivation wrote: `COALESCE(..., now())` gives such a
    row a real `recorded_at` while this write has none to compare against, so the
    difference cannot be attributed to drift and is refused. (b) A record whose
    derivation MOVED its own `ts`: that takes the `recorded_at` arm and is
    REFUSED, although it is one record re-derived, because before #9318's identity
    gate the capture time was the only signature a second journal had (P0-2) —
    and a moved `ts` is still refused on that ground alone, since a contradicting
    identity needs a pair that AGREES on the instant to be seen at all. (c) A one-record re-derivation
    that RE-KEYED a shared identity value at the SAME capture instant (#9318's
    identity gate): `disagrees` refuses it, and the gate cannot separate a
    re-keyed record from a second journal — the recorded line is the only
    evidence, and it is the same evidence in both stories. Refusing is the deliberate direction:
    the alternative — treating an unexplained difference as drift — is the silent
    absorption this class was built to end. `#12894`'s journal IDENTITY in the
    key removes the whole residual, because two journals can then no longer meet
    at one position at all.

    What would remove the residual rather than describe it: a derivation-version
    discriminator INSIDE the durable payload (`projection_version` is stripped
    by `ENVELOPE_KEYS` today, so it is invisible to the row), or `event_id`
    carried as its own column. Both are payload/key shape changes with their own
    blast radius and are NOT taken here — they belong with `#12894`, whose key
    decision retires the detector entirely.
    """

    def __init__(self, *, org_id: str, graph_id: str, seq: int,
                 event_type: Any, payload_digest: str, payload_bytes: int,
                 stored_event_type: Any, stored_payload_digest: str,
                 stored_payload_bytes: int,
                 # ⛔ REQUIRED, no defaults (#9318 round 16). Both defaults used
                 # to sit on states that RENDER A MEASURED FACT — `unknown`
                 # prints "This write carries no `ts`" and `none` prints "no
                 # identity key is comparable" — so a construction that omitted
                 # them asserted a measurement nobody took (measured: a bare
                 # construction about a record WITH a `ts` printed the `ts`-less
                 # clause). A caller that genuinely could not read the state says
                 # so; it cannot inherit one.
                 identity_state: str,
                 identity_detail: str | None,
                 capture_state: str) -> None:
        self.org_id = org_id
        self.graph_id = graph_id
        self.seq = seq
        self.event_type = event_type
        self.payload_digest = payload_digest
        self.payload_bytes = payload_bytes
        self.stored_event_type = stored_event_type
        self.stored_payload_digest = stored_payload_digest
        self.stored_payload_bytes = stored_payload_bytes
        #: ``agrees`` / ``disagrees`` / ``one_sided`` / ``none`` — what the
        #: identities both payloads carry say (:func:`_identity_evidence`). A
        #: mechanical FACT about the two payloads, appended to a diagnosis that
        #: names both possible causes unconditionally. ⛔ It decides ONE thing and
        #: not the cause: `disagrees` is the gate on the DRIFT arm (#9318), so a
        #: same-instant pair naming different identities refuses rather than
        #: absorbing. It still does not name WHICH cause applies — a shared `id`
        #: is a node coordinate, and even a contradiction is undecidable between
        #: "a second journal" and "this record re-keyed since". `agrees` does NOT
        #: mean "one record" — a shared `id` is a node coordinate (see the class
        #: docstring).
        self.identity_state = identity_state
        #: ``differs`` / ``matches`` / ``unknown`` — whether the two sides were
        #: CAPTURED at the same instant (`recorded_at`, stamped by the journal, so
        #: a payload re-derivation preserves it). The mechanical half of the
        #: drift-vs-second-write split (#12904 P0-1), printed because it is what
        #: makes the refusal checkable: `differs` says the surviving row names an
        #: instant this write does not (a second journal's record there, or this
        #: record's own `ts` moved by a derivation — see the class's false-red
        #: shapes); `matches` says it names the SAME instant, so the capture-time
        #: story cannot explain the refusal (a second record there, or this record
        #: re-keyed); `unknown` is a write carrying no `ts` at all. Like
        #: ``identity_state`` it is a FACT about the comparison; it does not choose
        #: between the stories it lists.
        self.capture_state = capture_state
        # ⛔ EVERY BRANCH GUARDS ITS DETAIL (#9318 round 18). `identity_detail` is
        # typed `str | None`, and interpolating a missing one printed
        # "they share None" / "they disagree on None" — a claim about the payloads
        # that nobody measured, which is the sentence class the branch below was
        # fixed for. A caller with no detail gets a statement about the READING.
        if identity_state == "agrees":
            evidence = (f"they share {identity_detail}" if identity_detail
                        else "the identity readings agree")
        elif identity_state == "disagrees":
            evidence = (f"they disagree on {identity_detail}" if identity_detail
                        else "the identity readings contradict")
        elif identity_state == "one_sided":
            evidence = identity_detail or "only one side carries an identity"
        elif identity_state == "none":
            evidence = "no identity key is comparable between them"
        # ⛔ NO DEFAULT SENTENCE FOR A STATE NOBODY ENUMERATED (#9318 round 17).
        # The `else` this replaces printed `none`'s sentence for ANY other state
        # and discarded the caller's detail — i.e. it asserted "no identity key is
        # comparable" while the measurement it was handed said otherwise. That is
        # the same defect the required-keyword constructor closes one level up, and
        # the state it hits is exactly the one the gate's allow-list exists to
        # refuse. So the caller's own reading is printed, and only a caller that
        # supplied none gets a statement ABOUT the reading rather than a claim
        # about the payloads.
        else:
            evidence = (identity_detail
                        or f"the identity reading is {identity_state!r}")
        diagnosis = (
            f"either a DIFFERENT record claimed this position — a second "
            f"durable journal, a restore, a rotation, or a rebuild numbering "
            f"below the high-water mark — or this record's own derivation no "
            f"longer produces what that row holds (a derivation can move its "
            f"capture time, re-key an identity, omit keys this write would "
            f"carry, or produce a payload this write has no capture time to "
            f"compare against). The durable "
            f"payload carries no record id, so the record cannot tell which; "
            f"{evidence}"
        )
        # ⛔ THE CAPTURE CLAUSE (#12904 P0-2). The arm that compares
        # `recorded_at` is what turned a `ts`-only difference from an invisible
        # absorption into this refusal, so the message says which side of it
        # fired. No timestamp is PRINTED: the relation is the whole fact, and a
        # rendered instant is one more datum on a log line whose budget is
        # already shared with the payload digests.
        capture = {
            "differs": (
                "This write and the surviving row were CAPTURED at different "
                "times (`recorded_at`), which a re-derivation of the payload "
                "alone does not change. "),
            # ⛔ `matches` HAS A CLAUSE OF ITS OWN (#9318). Two things changed
            # with the identity gate: this state became REACHABLE for a
            # same-type refusal (before it, a same-type, same-instant pair always
            # took the drift return), and for that pair the capture-time story is
            # the ONLY one a reader would otherwise supply — while the arm's own
            # facts exclude it. So the clause says what this state rules OUT; it
            # names no cause in, which is why it does not choose between the two
            # the diagnosis holds open.
            "matches": (
                "This write and the surviving row were CAPTURED at the same "
                "instant (`recorded_at`), so a capture-time difference cannot "
                "explain it. "),
            "unknown": (
                "This write carries no `ts`, so its capture time cannot be "
                "compared with the surviving row's. "),
        }.get(capture_state, "")
        # ⛔ The CONSEQUENCE is cause-neutral too (review cycle 5). The earlier
        # wording — "every row written under it would be indexed by ANOTHER
        # RECORD's event" — re-asserted the one cause the sentence above just
        # said it cannot decide, and it is outright false under the
        # derivation-change cause: there, the surviving row IS this record's own
        # event. What is true under BOTH causes is what is written here.
        consequence = "the record cannot file this write's rows at that position"
        # ⛔ WHICH DIFFERENCE THIS LINE NAMES (review cycle 7). The diagnosis below
        # is CONTENT-shaped, and the capture arm is the one shape where the
        # content can be BYTE-IDENTICAL: for a `ts`-only pair the two digests
        # printed above MATCH, so saying "the surviving row's content is not what
        # this write would produce" would be refuted by this very line.
        if payload_digest != stored_payload_digest:
            content = ("The surviving row's content is not what this write would "
                       "produce")
        else:
            # ⛔ PAYLOAD-IDENTICAL IS NOT "ONLY THE CAPTURE TIME" (review cycle 8).
            # `ENVELOPE_KEYS` strips `type`, so two DIFFERENT record types bind
            # the SAME payload — naming the capture time alone would be false for
            # them, on the line that prints both types.
            differs = []
            if stored_event_type != event_type:
                differs.append("the record TYPE")
            if capture_state == "differs":
                differs.append("the CAPTURE TIME")
            # Singular takes a singular verb: the sentence an operator pastes
            # into a ticket read "only the CAPTURE TIME differ" (review P2).
            content = (
                "The surviving row's PAYLOAD is IDENTICAL to what this write "
                "would produce; "
                + (("only " + differs[0] + " differs") if len(differs) == 1
                   else ("only " + " and ".join(differs) + " differ")
                   if differs else "the difference is not in the payload")
            )
        super().__init__(
            f"journal position {seq} of ({org_id!r}, {graph_id!r}) already "
            f"holds {stored_event_type!r} ({stored_payload_digest}, "
            f"{stored_payload_bytes} B of payload) while this write is "
            f"{event_type!r} ({payload_digest}, {payload_bytes} B). "
            f"{capture}"
            f"{content} — {diagnosis} — so {consequence}. The "
            f"journal still holds this record; the position row cannot be "
            f"repaired while the key carries no journal identity (#12894), "
            f"and `journal_event` is append-only by trigger."
        )




# ════════════════════════════════════════════════════════════════════════════
# The mutation vocabulary. One small algebra, declared per record type.
# ════════════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class Node:
    """A node table, its canonical label, and the column holding the node key."""

    table: str
    label: str
    key_column: str


@dataclass(frozen=True)
class NodeSnapshot:
    """Materialize (upsert) a node row from a property dict.

    ``path`` names the sub-dict that carries the node's properties (`"point"`
    for the snapshot-carrying record types); ``None`` means the record's own
    flat payload *is* the property dict. ``key_from`` names the payload field
    that holds the canonical key when it is not itself inside the snapshot.
    """

    node: Node
    path: str | None
    key_from: str
    drop: frozenset[str] = frozenset()


@dataclass(frozen=True)
class NodePatch:
    """Apply absolute values to an EXISTING row (never creates one).

    A patch on a row the record does not hold is a 0-row no-op — the same
    verdict the graph fold reaches for a revision of an unknown id, and the
    reason a patch must not be an upsert: registering a node from a *mutation*
    record would materialize a row the journal never created.
    """

    node: Node
    key_from: str
    literals: tuple[tuple[str, Any], ...] = ()
    #: Property names taken verbatim from the flat payload. ``None`` means
    #: "every flat payload key that is not record-only" (the `PointRevised`
    #: extras / the `annotator_*` dims); an empty set means "none".
    from_payload: frozenset[str] | None = None
    #: ``(column, payload key)`` renames when the journal's key differs.
    renames: tuple[tuple[str, str], ...] = ()
    #: Renamed source keys whose explicit JSON null means "not supplied" — no
    #: column write at all — rather than a clear.
    null_is_absent: frozenset[str] = frozenset()


@dataclass(frozen=True)
class NodeDelete:
    """Remove an existing row (a re-delete is a 0-row no-op).

    ``companion_deletes`` names rows the same record removes beside the node
    itself — the record's half of the graph's ``DETACH DELETE``. The fold's
    ``SessionDeleted`` removes the session's agentSession ``:Source`` stub
    (``url = session:{id}``) in the SAME step, so the record must too or the
    note claiming it would be describing behaviour the code does not
    implement. The template's ``{key}`` is the deleted node's key.

    ⛔ THE THIRD SLOT IS THE MATCH COLUMNS, AND IT IS NOT OPTIONAL for a
    companion whose key is not its ``node_key``. `SessionDeleted`'s companion is
    named by a URL template while a `:Source` row is keyed on its `id` since
    `#15735` — so `("node_key",)` matched NOTHING and the record kept a
    `:Source` the graph had deleted (measured on the repo's own PGlite drill: a
    record-sourced rebuild resurrected a hard-deleted session source). A
    companion states the column its template names.
    """

    node: Node
    key_from: str
    companion_deletes: tuple[tuple[Node, str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class NodesDelete:
    """Remove ONE row per key in a LIST payload field (a merge's losers).

    Why a second delete shape rather than a wider :class:`NodeDelete`: the
    field a merge carries is a LIST of ids (``merge_ids``), not one key, and
    overloading ``key_from`` to mean "sometimes one key, sometimes a list"
    would make the two shapes indistinguishable at the declaration. One effect,
    one shape — the ``#5285`` totality rule applies to the vocabulary too.

    ``match`` is the identity the graph fold deletes by, and it is stated per
    declaration for the same reason :data:`_ENTITY_MATCH_COLUMNS` exists: the
    record's ``node_key`` column IS the journal id for every node table —
    ``object``/``subject`` since #9881 and ``source`` since #15735 pin
    ``node_key = id`` — so a ``node_key`` predicate matches the journal id on
    the indexed primary key. A declaration whose key is not the node's key
    (a URL-named companion) states the column its key names instead.
    """

    node: Node
    keys_from: str
    match: tuple[str, ...] = ("node_key",)


@dataclass(frozen=True)
class RelationUpsert:
    """One row per edge, per `ONTOLOGY.md` §8's reification rule."""

    rel_type_from: str = "edge_type"
    src_from: str = "src"
    tgt_from: str = "tgt"
    attrs: tuple[str, ...] = ("direction", "confidence", "weight", "label",
                              "batch_id", "source_version")


@dataclass(frozen=True)
class RelationDelete:
    """Remove a relation row (the `delete_only` leg of a repoint)."""

    rel_type_from: str = "edge_type"
    src_from: str = "src"
    tgt_from: str = "tgt"


@dataclass(frozen=True)
class NoRecordEffect:
    """A record type that legitimately produces NO record row.

    ``reason`` is mandatory and is the whole point: a declared no-op is a
    decision a reviewer can check, while an undeclared one is the silent skip
    Interface A forbids. Every entry here must be justified by the *record's*
    semantics — not by "we did not get to it".
    """

    reason: str


@dataclass(frozen=True)
class OpDispatch:
    """`EntityMutated` — one record type with an ``op`` discriminator.

    `#3299` chose one record type over one-per-label×operation; the replay
    dispatches on ``op``. Ops not produced by any writer are declared and
    REFUSED rather than guessed (`#3377`/`#4769`) — and since `#9881` that set is
    **empty**: the one member it had, `rename`, was refused on the premise that
    a rename moves the canonical key, and the key moved to the stable `id`
    instead (`NODE_TABLES`), which makes the rename a patch. `refused_ops` stays
    as a field because the declaration is still a decision: an op some future
    writer produces and the fold cannot apply belongs here, with its reason.

    ``never_store`` is the record's own half of the §2.6 split: `Object.status`
    and `Subject.status` are **projection-owned caches** (the fold's docstring),
    and BOTH are refused by the schema's props CHECK (`Object` from #8179,
    `Subject` from the forward migration 20261014000001/#8263) — so the
    projection must not make either authoritative through the props tail. This
    set is the mutation path's second line; the snapshot path is covered by
    `refused_props_names()`, which reads the same CHECKs from disk.
    `Point.status` is NOT in this set: a Point's lifecycle IS journaled
    (`PointRetracted`/`…Superseded`) and `point.status` is a PRIMARY column.

    ⚠️ ``never_store`` is the REFUSAL half of the split and says nothing about
    who COMPUTES the value — #9974 measured the gap that left: the record stored
    nothing, the cache derived nothing, and a record-sourced rebuild
    materialized a superseded entity with NO `status`, which
    `live._terminal_excluded` reads as LIVE. The computing half is now TWO legs
    of `cache_projection` — `DERIVED_FROM_RECORD` (from this module's own PRIMARY
    carriers, `superseded_by` / `superseded_at`, the same OR-predicate the
    record's `public.*_current_status` views use) and `EVENT_STREAM_FOLDS`, which
    reads THREE record shapes out of `public.journal_event.payload` (this
    module's own layer-1 record): the connector/pack vocabulary (#10198), an
    explicit state op's `state.status` (#9974), and the CREATION record's own
    `status` (`ObjectRegistered` / `SubjectAdded` — #9974's birth leg, and the
    FOURTH status writer overall once the supersession carriers are counted, so
    a census that stopped at the two stream legs above left the birth writer
    reading as unowned here). So an explicit `restatus` is no longer
    uncomputable: it is dropped HERE by design and folded THERE from the record
    itself — and neither is a birth status the record seeded. (This paragraph
    used to end "those stay an ownership decision, not a silent success" — true
    before the state-op leg, and the contradiction the detail gate caught.)
    """

    table_for_label: Mapping[str, str]
    patch_ops: frozenset[str]
    delete_ops: frozenset[str]
    refused_ops: Mapping[str, str]
    never_store: Mapping[str, frozenset[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class SkosMutation:
    """SKOS ConceptScheme / Concept / Concept-relation Postgres record mutation."""

    action: str
    table: str


@dataclass(frozen=True)
class Mutation:
    """The declared mutation for one record type (a documented union)."""

    effect: (
        NodeSnapshot | NodePatch | NodeDelete | NodesDelete
        | RelationUpsert | RelationDelete | OpDispatch | SkosMutation | NoRecordEffect
    )
    note: str = ""


#: **The registry.** Every member of :data:`JOURNAL_EVENT_TYPES` has an entry;
#: `tests/test_record_projection.py` asserts that in both directions, so a new
#: producer fails this suite rather than disappearing at replay time.
RECORD_MUTATIONS: dict[str, Mutation] = {
    # ── Epistemic layer: Points and operator Points ──────────────────────────
    # The `…Added` / `…Promoted` / dedup record types all carry a FULL point
    # snapshot (`payload["point"]`), which is what the graph fold indexes too
    # (`_apply_one`'s `points[p["id"]] = p`), so the record projects the same
    # dict the fold does. `id` rides the envelope OR the snapshot, and this
    # module reads both carriers (`_key_value`'s `fallback`): the capture writer
    # emits `PointAdded` with the id ONLY in `payload["point"]` (#9078, measured
    # on the live door).
    "PointAdded": Mutation(
        NodeSnapshot(Node("point", "Point", "id"), path="point", key_from="id"),
        note="full snapshot under `point`; identity keys are record-only and "
             "are dropped by `drop`",
    ),
    "OperatorAdded": Mutation(
        NodeSnapshot(Node("point", "Point", "id"), path="point", key_from="id"),
    ),
    "PointPromoted": Mutation(
        NodeSnapshot(Node("point", "Point", "id"), path="point", key_from="id"),
        note="#17426 — a marked (embedding_omitted) promotion carries no "
             "embedding column, preserving the existing row's vector; a "
             "historical promotion that still carries `embedding` writes it",
    ),
    "OperatorPromoted": Mutation(
        NodeSnapshot(Node("point", "Point", "id"), path="point", key_from="id"),
    ),
    "DedupeRecorded": Mutation(
        NodeSnapshot(Node("point", "Point", "id"), path="point", key_from="id"),
        note="#784 — the payload is the point snapshot the audit inspected",
    ),
    "DedupeRejected": Mutation(
        NodeSnapshot(Node("point", "Point", "id"), path="point", key_from="id"),
    ),
    "EntityBindingRefused": Mutation(
        # AUDIT-ONLY — no record effect, and that is a DECISION, not an omission.
        # The graph folds this type NOWHERE (`projection/__init__.py::
        # _NO_PROJECTION_FOLD`, #1370: "a refused/suspected subject binding is an
        # AUDIT record — the edge it declined to write must NOT be replayed from
        # it"), so a Point mutation here materialized a row no writer ever
        # created: an ungated upsert on a fresh graph produces a stub point whose
        # props are the refusal's forensics (#9078 review, measured — 3 such rows
        # in one capture). The producer is FLAT anyway
        # (`subject_binding._journal_refusal`: `id=point_id, point_id=..., role=...`),
        # so the previous `path="point"` declaration refused every real write
        # while the fixture's invented carrier kept the suite green.
        NoRecordEffect(
            "#1370 — an audit record: the graph folds it nowhere, so the record "
            "must not invent the point it declined to bind. The event stream "
            "keeps the refusal (journal_event), and the point's own write "
            "records carry its state."),
    ),
    # #902/A10: batch_id (+ content_hash / mitigates_operator_id /
    # mitigation_strength) restore, replayed from the batch snapshot.
    "BatchIdStamped": Mutation(
        # FLAT: `sdk._emit_event(_BATCH_ID_RECORD_TYPE, id=point_id, **extra)`
        # carries the batch props on the envelope, never under a `point`. A
        # schema-refused prop (`content_hash`) is DROPPED by `_split_properties`,
        # not raised — see its docstring. A PATCH, never a snapshot: the graph
        # folds this type NOWHERE (`projection/__init__.py::_NO_PROJECTION_FOLD`
        # — #902/A10 restores it in pass-2b with `MATCH (p:Point {id:$pid}) SET
        # p.batch_id = $bid`, a MATCH that cannot create), so an upsert here
        # invented the row. It is the same defect as `EntityBindingRefused`
        # above, and it is reachable: #9187 replays SEGMENTS (`first_seq=41`), so
        # a stamp whose `PointAdded` sits outside the segment is the ordinary
        # case, not a corner. A patch stores the §17.5-PRIMARY `batch_id` and is
        # a 0-row no-op when the point is genuinely absent — the fold's verdict.
        #
        # ⚠️ An explicit allow-list, NOT `from_payload=None`. The producer emits a
        # WIDER flat payload (`sdk._emit_batch_id_record`: `content_hash`,
        # `mitigates_operator_id`, `mitigation_strength`), and pass-2b restores the
        # stamp with `SET p.batch_id = $bid` and nothing else — so
        # `mitigates_operator_id` would land in `point.props` as a key no journal
        # replay ever writes, and a record-sourced rebuild copies the tail verbatim
        # (`cache_projection._props_from_row`). Same defect class as `agent_id`
        # above (#9200 review, P2). `content_hash` is schema-refused and
        # `mitigates_operator_id` is folded nowhere, so neither may pass;
        # `mitigation_strength` is a real `public.point` column.
        NodePatch(Node("point", "Point", "id"), key_from="id",
                  from_payload=frozenset({"batch_id", "mitigation_strength"})),
    ),
    # ⚠️ `new_content` is the journal's own name for the revised `content`; it
    # is NOT a node property of that name, so it is renamed rather than written
    # into `props`. The fold writes `p["content"] = new_content`.
    "PointRevised": Mutation(
        NodePatch(
            Node("point", "Point", "id"),
            key_from="id",
            renames=(("content", "new_content"),),
            # `new_content: null` is "no content edit" (#5240, #16304): the
            # graph fold keeps the stored text, so the record must not clear it.
            null_is_absent=frozenset({"new_content"}),
        ),
        note="extras ride the flat payload verbatim (an `annotator_*` key here "
             "is a node property of that exact name, never aliased)",
    ),
    "OperatorAnnotated": Mutation(
        NodePatch(
            Node("point", "Point", "id"),
            key_from="id",
            from_payload=frozenset({
                "annotator_bias",
                "annotator_precision",
                "annotator_consistency",
                "annotator_directness",
            }),
            renames=(
                ("annotator_bias", "bias"),
                ("annotator_precision", "precision"),
                ("annotator_consistency", "consistency"),
                ("annotator_directness", "directness"),
            ),
        ),
        note="#3689 — allowlists canonical `annotator_*` dims and their "
             "documented short aliases, with canonical names taking precedence",
    ),
    "PointRetracted": Mutation(
        NodePatch(Node("point", "Point", "id"), key_from="id",
                  literals=(("status", "retracted"),),
                  from_payload=frozenset({"valid_to"}),
                  renames=(("updated_at", "ts"),)),
        note="tombstone — the node is KEPT (the hard delete is EntityMutated). "
             "#4282: `valid_to` rides the payload when the retraction named a "
             "WINDOW END (the `valid_until`/`invalid_at` field on "
             "`update_knowledge`, beta row 22) — the caller's instant is the "
             "datum, so the record carries it and the fold replays it verbatim "
             "instead of a rebuild losing it; the DECLARATION half is pinned by "
             "`tests/test_4282_phase2_merges.py`, and the PARITY half (the "
             "producer really puts the key on the record, the rebuild really "
             "restores it, and the durability gate stays clean) by "
             "`tests/test_4282_dated_retraction_durability.py` — a declared "
             "`from_payload` on a record that never carries the key is exactly "
             "the vacuous shape that file exists to prevent",
    ),
    "PointSuperseded": Mutation(
        NodePatch(Node("point", "Point", "id"), key_from="id",
                  literals=(("status", "superseded"), ("outdated", True)),
                  # ⚠️ NOT `valid_from`: the producer emits the SUCCESSOR's window
                  # start under that name (#4021) and the fold writes it
                  # verbatim as the PREDECESSOR's `validTo` (`valid_to`), never
                  # as the predecessor's own `validFrom`. The old point's
                  # `validFrom` already rides `PointAdded`; writing the
                  # successor's start here would invert/rewrite the window.
                  from_payload=frozenset({"valid_to", "expired_at",
                                          "valid_to_precision"}),
                  renames=(("superseded_by", "new_id"),
                           ("updated_at", "ts"))),
        note="§17.5 names this record as the carrier of `validTo`/`expiredAt`/"
             "`outdated`; the fold replays them verbatim "
             "(`SET n.status='superseded', n.outdated=true, n.validTo=$vt, "
             "n.expiredAt=$ea`) — and does NOT touch `validFrom`, which is why "
             "the payload's `valid_from` (the successor's start) is not stored",
    ),
    "PointInvalidated": Mutation(
        NodePatch(Node("point", "Point", "id"), key_from="id",
                  literals=(("outdated", True),),
                  from_payload=frozenset({"valid_to", "expired_at",
                                          "valid_to_precision"}),
                  renames=(("superseded_by", "corrected_by"),
                           ("updated_at", "ts"))),
        note="#2488 — `outdated` flag + CORRECTS; no status change. §17.5's "
             "carrier for `validTo`/`expiredAt` — the fold replays both "
             "verbatim, so the record's columns carry them too",
    ),
    # ⚠️ THE EP-SCALAR CARVE-OUT, in its executable form: `confidence` is
    # DERIVED (§2.0/§17.5 — recomputed from the structure, "never stored as
    # authority"), and the record has no column for it. The record's mutation
    # for this record type is therefore, correctly, *none* — and it is declared
    # rather than dropped, so the day a writer starts using it for something
    # else the decision is visible.
    "ConfidenceChanged": Mutation(
        NoRecordEffect(
            "EP carve-out (STORAGE-ARCHITECTURE §2.0/§17.5): confidence is "
            "recomputed from the structure and is never stored as authority. "
            "`public.point` has no `confidence` column and its props CHECK "
            "refuses the name, so the record's correct mutation is none. The "
            "`outdated=true` terminal leg rides PointInvalidated's flag, and "
            "`_graph_id`/`_nid`/`reason` are replay bookkeeping (DERIVED)."
        ),
    ),
    "EdgeMessageChanged": Mutation(
        NoRecordEffect(
            "EP carve-out, the EDGE half of `ConfidenceChanged`'s (STORAGE-"
            "ARCHITECTURE §2.0/§17.5): `msg_alpha`/`msg_beta`/`back_msg_*` are "
            "EP runtime message parameters, recomputed by the next "
            "propagation from the structure and never stored as authority — "
            "`public.relation` has no such column and no props tail entry for "
            "them, so the record's correct mutation is none. The record is "
            "GRAPH-REPLAY state only: it makes a FalkorDB rebuild faithful "
            "(#5380, the edge half of #2884), and `derived = replay(journal)` "
            "holds without the RECORD becoming their owner."
        ),
    ),
    "PointsMerged": Mutation(
        # #9892 — the refusal is GONE, and it was refused for the wrong reason.
        #
        # The merge this tree implements is "delete the merged-away Points": the
        # graph fold's WHOLE mutation for the type is `_EntityHandlers._delete(mid)`
        # (`MATCH (n:Point {id:$id}) DETACH DELETE n`) once per `merge_ids` entry
        # (`projection/entities.py`, reached from `apply()`'s arm, `rebuild_all`'s
        # pass-1b and `_apply_one`). `keep_id` is READ NOWHERE in `tortoise/`
        # outside this module — the survivor is not patched, and no unit re-points
        # an edge; `DETACH` drops the loser's incident relations instead.
        #
        # So this pair — the identity parent, then the node row — IS the faithful
        # mutation, and it is the same pair `EntityMutated op=delete` emits. The
        # issue's option 2 (derive a re-point from `keep_id`/`merge_ids` + the
        # `relation` rows) is REJECTED: it would make the record richer than the
        # graph fold, so `rebuild_from_record` would mint edges a journal replay
        # deletes and the two rebuild routes would disagree.
        #
        # The refusal also cost more than a poor record: the plan never
        # materialized, so the merge got no `journal_event` POSITION row either and
        # a later replay could not see it was consumed.
        NodesDelete(Node("point", "Point", "id"), keys_from="merge_ids"),
        note="#9892 — one hard delete per `merge_ids` entry, the graph fold's "
             "own mutation (`DETACH DELETE`); the cascade removes the loser's "
             "incident relations, and `keep_id` is not written because no "
             "unit on the graph side reads it",
    ),
    "EntityMutated": Mutation(
        OpDispatch(
            table_for_label={
                "Point": "point",
                "Object": "object",
                "Subject": "subject",
                "Event": "event",
                "Source": "source",
                "Session": "session",
            },
            patch_ops=frozenset({"revise", "restatus", "supersede", "rename"}),
            delete_ops=frozenset({"delete"}),
            # #9881 — EMPTY, deliberately, and it was emptied by a decision, not
            # by drift. `rename` was the only declared refusal here (#3377/#4769:
            # *"a rename MOVES the canonical key (Object/Subject key = `name`), so
            # it is a key migration, not a patch"*). That premise is now false: the
            # key is the stable `id` (see `NODE_TABLES`), so a rename is the one
            # thing the record CAN express as a patch — `UPDATE … SET name=$new
            # WHERE id=$id`, key untouched, nothing to cascade through
            # `node_identity` or `relation`. The op is listed in `patch_ops` above
            # with the other state ops; the graph fold has implemented this arm all
            # along (`_ENTITY_MUTATION_STATE_OPS`), which is why the record's
            # refusal was the only thing between the producer (#3590's write
            # surface) and its own journal.
            refused_ops={},
            never_store={
                "object": frozenset({"status"}),
                "subject": frozenset({"status"}),
            },
        ),
        note="#3299/#3300/#3311/#3312/#1423/#9881 — one record type, dispatched "
             "on `op`; `state` carries absolute values the graph STORED, and each "
             "state op is a patch against the node's stable KEY (an `op=rename` "
             "writes `state.name` into the `name` COLUMN and leaves `node_key` "
             "alone — the key is the `id`)",
    ),
    # ── Semantic layer ───────────────────────────────────────────────────────
    "ObjectRegistered": Mutation(
        # #9881 — keyed on the id, not the name: under #3590 `name` is mutable and
        # two live entities may share it, so it cannot be a key. A payload with no
        # `id` is REFUSED here (`_key_value`) rather than materializing an id-less
        # row the schema would then reject mid-transaction — the id-less legacy
        # journal line is #3590's open decision D2, and the record cannot represent
        # it, so it says so at the door instead of dropping it.
        NodeSnapshot(Node("object", "Object", "id"), path=None, key_from="id"),
    ),
    "ObjectSuperseded": Mutation(
        NodePatch(
            Node("object", "Object", "id"),
            key_from="id",
            from_payload=frozenset(),
            renames=(("superseded_by", "supersedes_by"),
                     ("superseded_at", "ts"),
                     ("validTo", "valid_to"),
                     ("validToPrecision", "valid_to_precision")),
        ),
        note="#1350 — `supersededBy` is journal-carried verbatim (PRIMARY); "
             "`Object.status` is NOT written (projection-owned cache, §2.6) "
             "and `supersededAt` comes from the record's own envelope `ts`; "
             "#3644 — the payload's `valid_to`/`valid_to_precision` are renamed "
             "to the graph's canonical `validTo`/`validToPrecision` in the "
             "`props` tail, so a record-sourced rebuild keeps the predecessor's "
             "closed window; "
             "#9881 — keyed by the node's `id`, and there is NO `name` "
             "fallback: a line carrying no `id` is REFUSED at the door by "
             "`_key_value`. That refusal is what keeps the failure LOUD, and "
             "the reason is measured rather than rhetorical: a name-matched "
             "patch would match ZERO rows once `node_key` is the id — SILENCE, "
             "not an error — and the schema's pin cannot catch it either: this "
             "mutation emits ONE `UPDATE` and never rewrites "
             "`name`/`id`/`node_key`, so `chk_object_node_key_is_contract_key` "
             "is re-evaluated on an unchanged key triple and can never fire",
    ),
    "SubjectAdded": Mutation(
        NodeSnapshot(Node("subject", "Subject", "id"), path=None, key_from="id"),
    ),
    # ── The event stream, materialized (the episodic layer) ──────────────────
    "EventRecorded": Mutation(
        # #15734 — keyed on the canonical `id`, with a fallback to the legacy
        # `eventId` (`_key_value`). The fallback is not a second identity: a
        # PRE-#15734 journal line carries only `eventId`, and the backlog must
        # still fold; once folded, `id` and `eventId` are the same value.
        NodeSnapshot(Node("event", "Event", "id"), path=None,
                     key_from="id"),
        note="the key column is `id`; the Event is named by the payload's "
             "`id`/`eventId` (the fold's MERGE key is `id`, with `eventId` as "
             "the mirrored read alias), NEVER the `_emit_event` envelope "
             "`event_id` — that is a per-record ULID, record-only",
    ),
    "SourceCreated": Mutation(
        # #15702 slice 2 — keyed on the canonical `id`, with the legacy `url`
        # spelling as `_key_value`'s fallback. Not a second identity: every
        # record either carries `id` (both doors stamp it) or names the identity
        # by `url` alone, and the fallback derives the SAME id the graph fold
        # heals an id-less node with.
        NodeSnapshot(Node("source", "Source", "id"), path=None, key_from="id"),
    ),
    "DocumentCreated": Mutation(
        NodeSnapshot(Node("source", "Source", "id"), path=None, key_from="id",
                     drop=frozenset({"content", "doc_status", "docStatus",
                                     "objectKind", "object_kind",
                                     # `projection/entities.py`: these "ride the
                                     # DocumentCreated event and must never
                                     # persist as node props".
                                     "source_url", "suppress_embedding",
                                     # #17218: the graph fold drops the caller's
                                     # `version` and computes the §4.6 ordinal;
                                     # binding a caller string (default "") to
                                     # the integer `public.source.version` is a
                                     # 22P02.
                                     "version"})),
        note="§9.3/§9.5 Q3 — a document is a `:Source`; the retired "
             "`content`/`doc_status`/`objectKind` props have no column AND are "
             "scrubbed by the graph fold (`_upsert_document`), so storing them "
             "would leave the record holding state the node removed",
    ),
    "SourceVersioned": Mutation(
        NodeSnapshot(Node("source", "Source", "id"), path=None, key_from="id",
                     drop=frozenset({"previousContentHash", "previousValidTo"})),
        note="#5024/T6 — the prior version's hash and window are RECORD-ONLY "
             "keys (`_SOURCE_HANDLED` keeps them off the node; the single "
             "`:Source` row holds only the current version)",
    ),
    "SessionRecorded": Mutation(
        NodeSnapshot(Node("session", "Session", "id"), path=None, key_from="id"),
        note="partial capture and commit records merge onto one row — see the "
             "first-writer-wins / last-writer-wins split below. #9599: a BLANK "
             "session id is NOT refused here, deliberately — the RECORD keeps "
             "what the client sent (it is the faithful carrier, and a Postgres "
             "key is addressable), while the GRAPH fold refuses it because the "
             "engine cannot serve a blank indexed key back to an equality "
             "seek. #9599's own body names this asymmetry as the expected "
             "state ('the journal fold then minted a duplicate :Session … "
             "while the Postgres record projection (no such quirk) held the "
             "row'). Pinned by tests/test_9599_blank_session_id.py — do not "
             "'fix' one side to match the other without deciding which "
             "projection is authoritative.",
    ),
    # ── §9.1's narrative carrier (#9555, R7) ─────────────────────────────────
    NARRATIVE_RECORD_TYPE: Mutation(
        NoRecordEffect(
            "#9555/R7 — the §9.1 narrative's own carrier, emitted by hosted "
            "capture and commit so the narrative "
            "and the raw turn text have a home in the record instead of only a "
            "field on whichever row happened to hold them. It materialises NO "
            "node on purpose: §9.1 places the narrative 'not in the graph, not a "
            "Document node, not a Point', because a narrative is a searchable "
            "string with no confidence and no topological weight. Its record "
            "effect is contributed by the SHAPE-KEYED secondary projection "
            "(`_narrative_statements`, which fires for any record naming its "
            "session and carrying `story_arc`/`capture_redactions`/`turn_count`), "
            "so the statement set for a CARRYING payload is not empty even "
            "though no declared node effect exists — pinned by "
            "tests/test_9555_narrative_carrier.py and by "
            "tests/test_record_projection.py's totality fixture."
        ),
    ),
    # ── §9.1's raw-TURN carrier (#10017) ─────────────────────────────────────
    TURNS_RECORD_TYPE: Mutation(
        NoRecordEffect(
            "#10017 — §9.1's raw-turn carrier: one capture's turn set on ONE "
            "record, where the capture writer emits one `PointAdded` per turn "
            "today. It materialises NO node, and that is the ruling rather than "
            "an omission: §9.1's D1 places the raw transcript 'not in the "
            "graph, not a `Document` node, not a `Point`' (owner, 2026-09-23: "
            "the same rule applies to raw turns). Its RECORD home is "
            "`public.point` — the table `record_read` already serves the "
            "transcript from — with `cache_tier = 'record_only'`; NOT a new "
            "table, and its row statement is the CARRIER-KEYED secondary "
            "projection `_turn_row_statements` (step 7 of the ruling, landed "
            "with the producer that emits this type). The "
            "tier cannot ride the event payload: `_RECORD_ONLY_KEYS` strips it "
            "before the insert, so the row statement names the COLUMN "
            "explicitly (`_turn_row_statements`, #10070's named shape). "
            "Declaring `NoRecordEffect` here is deliberate and is NOT the "
            "same statement as \"the carrier writes nothing\": "
            "`projection/__init__.py::_NO_PROJECTION_FOLD` folds the type "
            "nowhere (the GRAPH half), while the row/home half is keyed on "
            "the CARRIER in the shape-keyed pass — so a replay writes one "
            "`public.point` row per turn and no node, and the two rebuild "
            "routes agree for the right reason. A `NodeSnapshot` effect "
            "cannot express it: the payload is a LIST of snapshots, not one. "
            "The payload is pinned to the writer's per-turn snapshot; see "
            "TURNS_SNAPSHOT_KEYS."
        ),
    ),
    "SessionDeleted": Mutation(
        NodeDelete(
            Node("session", "Session", "id"), key_from="id",
            companion_deletes=(
                # named by a URL, so matched on the `url` COLUMN — the row's
                # `id` is opaque and its `node_key` IS that id.
                (Node("source", "Source", "url"), "session:{key}", ("url",)),
            ),
        ),
        note="#7951 — the hard-delete carrier; the session's agentSession "
             "`:Source` stub is a `Source` row keyed `session:{id}` and is "
             "removed with it (the fold's `remove_source=True`)",
    ),
    # ── Edges ────────────────────────────────────────────────────────────────
    "EntityLinked": Mutation(
        RelationUpsert(),
        note="#3664 — flat logical endpoints; `edge_type` and both labels are "
             "validated against a frozen vocabulary by the graph fold. The "
             "journal addressing id is the GRAPH id, while `relation`'s FK key "
             "is the label's canonical key, so the endpoint is resolved from "
             "the projection's own node row (an absent endpoint lands no "
             "edge — the fold's `absent` verdict)",
    ),
    "DirectEdgeCreated": Mutation(
        RelationUpsert(),
        note="A10/#1048 — §4.4's canonical flat descriptor, shared with "
             "DirectEdgeRepoint",
    ),
    "DirectEdgeDeleted": Mutation(
        RelationDelete(),
        note="#17152 — durable structural edge removal; deletes the concrete "
             "public.relation row matching (org, graph, rel_type, src, tgt)",
    ),
    "DirectEdgeRepoint": Mutation(
        RelationUpsert(),
        note="A10 pass-2b — same flat descriptor; a `delete_only` leg removes "
             "the old edge and is carried by the record's own key",
    ),
    # ── Bookkeeping: declared no-ops, with the reason each one is one ────────
    "IngestStarted": Mutation(
        NoRecordEffect(
            "audit-only run marker (`_NO_PROJECTION_FOLD`): no graph effect, "
            "and the journal position itself is already in "
            "`public.journal_event`, which is the record of what happened"
        ),
    ),
    "CalibrationRecorded": Mutation(
        NoRecordEffect(
            ":Meta milestone marker (audit) — `_NO_PROJECTION_FOLD`; the value "
            "it records is a calibration constant recomputed from the corpus, "
            "not a node property"
        ),
    ),
    "FencedWriteAborted": Mutation(
        NoRecordEffect(
            "ordinal-preserving tombstone replacing a non-tail journal line "
            "aborted by the analytic fence before commit; no graph or record "
            "effect"
        ),
    ),
    # ── Choice-set journal (#15195 / #16417) ─────────────────────────────────
    # `docs/architecture/CHOICE-SETS.md` §6.4: membership lives in the journal
    # itself, read directly from `public.graph_event` by
    # `choice_sets._journal_rows_from_record`, with no separate Postgres layer
    # table. The carrier `hasMember` edges project via `DirectEdgeCreated` and
    # the pair operators via `OperatorAdded`. Declaring all three here as
    # `NoRecordEffect` keeps Interface A total (#5285) without inventing a node
    # row no writer ever created; the journal position row is still written by
    # the replay/allocator, so the record keeps what happened.
    "SetCreated": Mutation(
        NoRecordEffect(
            "#15195/#16417 — `docs/architecture/CHOICE-SETS.md` §6.4: a set has "
            "no record layer row of its own. Its identity (`source`/`word`/"
            "`charge`) is the journal row itself, folded directly from "
            "`public.graph_event` by `choice_sets._journal_rows_from_record`; "
            "the carrier `hasMember` edges project via `DirectEdgeCreated` and "
            "the pair operators via `OperatorAdded`. Declared rather than "
            "skipped so Interface A stays total (#5285)."
        ),
    ),
    "MemberAdded": Mutation(
        NoRecordEffect(
            "#15195/#16417 — `docs/architecture/CHOICE-SETS.md` §6.4: the "
            "membership record (member + its operator-ids snapshot) IS the "
            "journal row, consumed directly by `choice_sets.fold_journal` from "
            "`public.graph_event`; the carrier `hasMember` edge and pair "
            "operators are projected by `DirectEdgeCreated` / `OperatorAdded`. "
            "No layer row is written here, so the record's mutation is none — "
            "declared rather than skipped so Interface A stays total (#5285)."
        ),
    ),
    "MemberRetired": Mutation(
        NoRecordEffect(
            "#15195/#16417 — `docs/architecture/CHOICE-SETS.md` §6.4: "
            "`MemberRetired` ends membership in the journal fold (the bare "
            "`hasMember` edge survives, and the set's pair operators are "
            "removed by their own delete records). Membership state is read "
            "directly from `public.graph_event`, so there is no separate "
            "record layer row; declared rather than skipped so Interface A "
            "stays total (#5285)."
        ),
    ),
    # ── SKOS taxonomy (#15781, #15705 Phase 1) ───────────────────────────────
    "ConceptSchemeUpserted": Mutation(
        SkosMutation("upsert_scheme", table="concept_scheme"),
        note="#15781 — SKOS ConceptScheme upsert into public.concept_scheme",
    ),
    "ConceptCreated": Mutation(
        SkosMutation("upsert_concept", table="concept"),
        note="#15781 — SKOS Concept upsert into public.node_identity + public.concept",
    ),
    "ConceptUpdated": Mutation(
        SkosMutation("update_concept", table="concept"),
        note="#15781 — partial attribute/status update on public.concept",
    ),
    "ConceptSuperseded": Mutation(
        SkosMutation("supersede_concept", table="concept"),
        note="#15781 — mark Concept superseded with superseded_by/superseded_at",
    ),
    "ConceptLinked": Mutation(
        SkosMutation("link_concept", table="relation"),
        note="#15781 — SKOS BROADER/RELATED/EXACT_MATCH edge in public.relation",
    ),
    "EntityKindSet": Mutation(
        SkosMutation("set_entity_kind", table="relation"),
        note="#15783 — set entity kind_concept_id/genre_concept_id + HAS_KIND/HAS_GENRE",
    ),
    "EntityTagged": Mutation(
        SkosMutation("tag_entity", table="relation"),
        note="#15782 — cross-layer Entity -[:TAGGED]-> Concept edge in public.relation",
    ),
    "EntityUntagged": Mutation(
        SkosMutation("untag_entity", table="relation"),
        note="#15782 — delete Entity -[:TAGGED]-> Concept edge from public.relation",
    ),
    # ── Reversible entity merge provenance (#16644) ──────────────────────────
    "EntityMerged": Mutation(
        NoRecordEffect(
            "#16644 — entity property updates (`aliases`, `externalIds`, "
            "`resolved_from`, `merge_receipt`, `merge_history`) project via "
            "`EntityMutated`; this record carries the merge provenance receipt "
            "and incident-edge repoint descriptor in `public.journal_event` "
            "for deterministic `rebuild_all` replay. Declared rather than "
            "skipped so Interface A stays total (#5285)."
        ),
    ),
    "EntityMergeReversed": Mutation(
        NoRecordEffect(
            "#16644 — entity property restorations (`status`, cleared "
            "`resolved_from`, `dedup_rejected_targets`, survivor delta "
            "removal, reversed receipt) project via `EntityMutated`; this "
            "record carries the reversal receipt and edge-restoration "
            "descriptor in `public.journal_event` for deterministic "
            "`rebuild_all` replay. Declared rather than skipped so Interface "
            "A stays total (#5285)."
        ),
    ),
}

#: Asserted at import time so a registry edit cannot silently lose a type.
assert set(RECORD_MUTATIONS) == set(JOURNAL_EVENT_TYPES), (
    "RECORD_MUTATIONS and JOURNAL_EVENT_TYPES must agree in both directions"
)


# ════════════════════════════════════════════════════════════════════════════
# The schema is read from disk, never restated. (§3: "a field is PRIMARY iff
# the journal carries it" — the projection is where that becomes executable.)
# ════════════════════════════════════════════════════════════════════════════

_DERIVED_CHECK_RE = re.compile(
    r"chk_[a-z_]+_props_no_derived\s+CHECK\s*\(\s*NOT\s*\(\s*props\s*\?\|"
    r"\s*ARRAY\[(.*?)\]\s*::text\[\]\s*\)\s*\)",
    re.S,
)
_TABLE_RE = re.compile(
    r"CREATE TABLE IF NOT EXISTS public\.([a-z_]+)\s*\((.*?)\n\);\s*\n", re.S
)
#: The SAME refusal carried by a FORWARD migration: `ALTER TABLE public.<t> …
#: ADD CONSTRAINT chk_<t>_props_no_derived CHECK (…)`. A landed migration is
#: never edited (append-only history), so a later refusal arrives this way —
#: and the schema read must see it, or the projection would emit a props tail
#: the constraint refuses (#8263). `[^;]*?` keeps the match inside one
#: statement (DROP CONSTRAINT …, ADD CONSTRAINT … is a single ALTER).
_ALTER_DERIVED_CHECK_RE = re.compile(
    r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?public\.([a-z_]+)\b"
    r"[^;]*?ADD\s+CONSTRAINT\s+chk_[a-z_]+_props_no_derived\s+CHECK\s*\("
    r"\s*NOT\s*\(\s*props\s*\?\|"
    r"\s*ARRAY\[(.*?)\]\s*::text\[\]\s*\)\s*\)",
    re.S,
)
#: A FORWARD migration that ADDS a COLUMN: `ALTER TABLE public.<t> ADD COLUMN
#: [IF NOT EXISTS] <col> <type>, …;`. Append-only history means a landed
#: `CREATE TABLE` can only ever GAIN a column this way (#2782: the money value),
#: so a schema read that understands only `CREATE TABLE` reports the record
#: poorer than it is — `_split_properties` would push the value into the `props`
#: tail and `cache_projection` would drop it as unplaced, while §17.5's pin
#: reports the PRIMARY property as MISSING COLUMN.
#: ⚠️ `ONLY` is part of the spelling: `ALTER TABLE ONLY public.point …` is
#: pg_dump's canonical form, and a reader that cannot see it reports a column the
#: live schema no longer has — a DROP read as absent is fail-OPEN. ONE matcher
#: serves every ALTER shape (`_ordered_column_ops` reads ADD and DROP from the
#: same body), so the keyword is added here and not per-shape.
_ALTER_ADD_COLUMN_RE = re.compile(
    r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?public\.([a-z_]+)\b([^;]*?);",
    re.S
)
_ADDED_COLUMN_RE = re.compile(
    r"ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?\"?([a-z_][a-z0-9_]*)\"?",
    re.I,
)
#: A FORWARD migration that DROPS a COLUMN: `ALTER TABLE public.<t> DROP COLUMN
#: [IF EXISTS] <col>` (#11827 retired `point.as_of`). The mirror of the ADD rule
#: above, and it needs the mirror for the same reason: history is append-only, so
#: a landed column can only ever be REMOVED this way, and a read that understood
#: only the ADD would keep reporting a column the database no longer has.
#: ⛔ That is not cosmetic — `_split_properties` would place a LEGACY `asOf`
#: (which `rebuild_all` replays verbatim) into `as_of`, and the record's insert
#: would fail on a column that does not exist, i.e. the record would refuse
#: exactly the legacy rows the projection exists to carry. With the drop read,
#: the retired name falls through to the open-set `props` tail, which is where a
#: legacy value belongs.
_DROPPED_COLUMN_RE = re.compile(
    r"DROP\s+COLUMN\s+(?:IF\s+EXISTS\s+)?\"?([a-z_][a-z0-9_]*)\"?",
    re.I,
)


def _complete(path: Path) -> bool:
    """Does `path` hold every record migration this module parses?"""
    return all((path / name).exists() for name in RECORD_MIGRATIONS)


def _migrations_dir() -> Path:
    """The record's schema directory — the checkout first, the wheel second.

    The repo checkout is PREFERRED, and the packaged copy is what an INSTALLED
    `tortoise` has: a wheel ships no `supabase/` tree, so without the second
    location `table_columns()` raised `RecordProjectionError` before a single
    statement and every armed live write failed — the record empty, the gate
    green (#9231 review P2). ⚠️ Since #4625 "preferred" is a RESOLUTION order,
    not a per-call freshness guarantee: the resident schema is read once per
    process, so an edit to these files is seen by the next RESOLUTION (a
    redeploy, or `_release_schema_cache()`), not by the next record write — the
    deployed image bakes them in (`migrations_source: "checkout"`).

    ⛔ ZERO ARGUMENTS, deliberately: `tests/test_health_build_identity_10447.py`
    patches this NAME with a zero-arg callable, and patch-by-name is the
    documented seam for "the migrations moved". Giving it parameters would make
    that seam raise `TypeError` from inside a plan build, so the freshness
    question is answered elsewhere (`_resident_entry` / `_release_schema_cache`)
    rather than here.
    """
    repo = REPO_ROOT / "supabase" / "migrations"
    if _complete(repo):
        return repo
    if _complete(PACKAGED_MIGRATIONS):
        return PACKAGED_MIGRATIONS
    # Neither is complete: name the repo path so the failure reads as the
    # missing-schema case, and `table_columns()` reports BOTH locations.
    return repo


def _read_migrations(migrations_dir: Path | None = None) -> str:
    """The concatenated SQL only — `_read_migrations_state` carries the completeness."""
    return _read_migrations_state(migrations_dir)[0]


def _read_migrations_state(
        migrations_dir: Path | None = None) -> tuple[str, bool]:
    """The concatenated SQL, and whether EVERY registered migration was read.

    ⛔ THE COMPLETENESS IS DECIDED BY THE SAME `exists()` THAT DECIDES WHETHER TO
    READ (#4625 review, F1a). A separate `_complete()` call AFTER the read is a
    check of a LATER instant than the read it certifies: one file appearing in
    between makes it return True for a join that is still short. Measured on that
    shape: nineteen files read, the twentieth copied in mid-call, `_complete()`
    True — and the nineteen-file join was memoised as the process's schema,
    freezing a column map missing that migration's columns with no error and no
    production caller of the refresh verb (the row-drop class #9548 exists to
    end). Deciding it here, per file, from the stat the read already performs,
    costs nothing extra and cannot disagree with the bytes returned.
    """
    base = migrations_dir or _migrations_dir()
    parts: list[str] = []
    complete = True
    for name in RECORD_MIGRATIONS:
        path = base / name
        if not path.exists():
            complete = False
            continue
        parts.append(path.read_text(encoding="utf-8"))
    return "\n".join(parts), complete


#: How many distinct migration fingerprints the parsed-schema cache holds.
#:
#: Bounded because the process is long-lived and a test suite builds dozens of
#: temporary migration trees; on overflow the whole cache is dropped rather than
#: evicted one entry at a time, which is enough because the live set is tiny.
#: ⛔ PRODUCTION HOLDS **ZERO** ENTRIES HERE (#4625). This map is reachable only by
#: a caller that names an EXPLICIT migrations directory: the record write path
#: (`migrations_dir=None`) reads the process's own schema from
#: :data:`_RESIDENT_SCHEMA` and never touches this cache at all, so it gains no
#: entry per file state — that per-file-state growth is exactly what #4625 removed
#: from the serving thread.
#: For those explicit-directory callers the population is NOT static: the key is
#: `(tree, fingerprint)`, so one tree holds one entry per distinct FILE STATE it
#: observes — an edit, an addition, a removal. Stale states are exactly what the
#: wholesale drop clears (#9558).
_SCHEMA_CACHE_LIMIT = 8

#: `{(base, fingerprint): {"sql": str | None, "parsed": {name: result}}}` —
#: at most one entry per observed `(tree, fingerprint)` pair, so one migration
#: TREE can hold several while its files change (#9558 / R10).
_SCHEMA_CACHE: dict[tuple[str, tuple], dict[str, Any]] = {}
_SCHEMA_CACHE_LOCK = threading.Lock()

#: The process's RESIDENT schema — the ONE entry a record write reads (#4625).
#:
#: `{"entry": {"base": Path, "sql": …, "parsed": {…}}}` while resolved, empty
#: before the first consult and after a refresh. Resolved ONCE and never
#: revalidated per call, so a warm process pays ZERO filesystem operations on the
#: migration files — not a `read_text`, not an `open`, not even a `stat` — for
#: every record it writes. ⛔ THE KEY IS NOT A FINGERPRINT, on purpose: a
#: fingerprint IS a `stat` pass, and #4625's production record is a write path
#: that touched the filesystem at all — all TWENTY registered `.sql` files read
#: inside a `replay_plan` on the single serving thread, inside a 52.406 s block
#: (`RECORD_MIGRATIONS` is 20 entries at the deployed sha `e74cf1d13d`, measured).
#: The freshness argument that used to justify the per-call cost — and how it is
#: answered now — is at :func:`_schema_entry`.
_RESIDENT_SCHEMA: dict[str, dict[str, Any]] = {}


def _release_schema_cache() -> None:
    """Drop every parsed schema, resident included. THE refresh verb (#9558).

    Two callers, one verb. A caller that names an explicit directory is
    revalidated by the migration FILES themselves (see :func:`_schema_entry`),
    so it needs nothing — but the RESIDENT entry that every production record
    write reads is resolved once by design (#4625), so a long-lived process that
    must PROVE a fresh read has to say so here. That is also what the pins that
    assert a schema edit is seen use.
    """
    with _SCHEMA_CACHE_LOCK:
        _SCHEMA_CACHE.clear()
        _RESIDENT_SCHEMA.clear()


def _resident_entry() -> dict[str, Any]:
    """The schema entry for the migrations THIS PROCESS serves, resolved once.

    The single entry the record write path reads (#4625). It holds the resolved
    directory, the concatenated SQL and every parse of it, exactly like a
    fingerprint entry — the only difference is that nothing re-checks the files
    after the first consult.

    ⚠️ `_migrations_dir()` is called INSIDE the lock and exactly once per
    RESOLUTION (not once per process, and never per record): it walks the
    candidate locations IN ORDER and stops at the first complete one
    (:func:`_complete` is an `exists()` per registered migration — measured, 20 on
    a checkout deployment, which never probes the packaged copy because the repo
    tree answers first), so calling it per record was itself part of the measured
    cost. Other callers
    resolve it independently — `tortoise/hosted_api.py` does at IMPORT time for
    `/health`'s `migrations_source`/head pair (#10447), `column_types(None)`,
    `_read_migrations(None)` and both `RecordProjectionError` message paths do at
    their own call sites — which is fine (it is a cheap resolution, and none of
    them is the record write), but "exactly once per process" was simply false. It stays a zero-argument, patch-by-name seam for
    `tests/test_health_build_identity_10447.py`; a patched resolver is honoured
    by the NEXT resolution, i.e. after :func:`_release_schema_cache`.

    ⚠️ AN ABSENT-OR-INCOMPLETE SCHEMA DOES SELF-HEAL HERE, and the cost of that is
    BOUNDED PER CONSULT BUT NOT PER PLAN — stated no wider than the code, because
    an earlier revision of this paragraph said "bounded" and that read as though a
    whole plan paid it once. `_entry_sql_state` memoises a read only when every registered
    migration was actually read, so neither a total absence nor a
    PARTIALLY-present tree is frozen — a partial tree is the silent shape (the
    read SKIPS absent files, so the join is non-empty and simply short), and
    freezing it would hand the record write a column map missing the absent
    migration's columns, the row-drop class #9548 exists to end. An
    absence→appear (or incomplete→complete) transition **within the directory this
    entry resolved** is therefore seen by the very next consult, kept because the
    alternative is a permanent, self-inflicted `RecordProjectionError` (or a
    silently short map) on the record write path with no production caller for the
    refresh verb to cure it (#4625 review).
    ⛔ STATED NO WIDER THAN THE CODE: the DIRECTORY is bound once, at the first
    consult (`_migrations_dir()` below), so this is NOT the pre-#4625 self-heal in
    full — that re-resolved the directory per consult. A process whose first
    consult found NEITHER location complete is bound to the repo path until a
    refresh, so a packaged copy that becomes complete later is not picked up (and
    the process keeps re-reading per consult while the repo tree stays incomplete).
    No production shape is known to reach it — both resolver candidates are
    rebuilt/installed before a process consults them — and it is disclosed rather
    than closed because closing it means a per-consult resolver probe, which is the
    `stat` pass #4625 exists to remove.
    While the tree is not complete the process pays one read per CONSULT, and a
    consult is not one per plan: `table_columns`/`refused_props_names` are read
    once per plan, while `jsonb_columns` is read once per BOUND STRING PARAMETER
    (`_jsonb_or_scalar`) — so on a degraded tree that leg re-reads the present
    files per parameter. Its PARSE is cached per SQL text (see
    :func:`jsonb_columns`), which is what keeps an incomplete tree from
    re-parsing once per parameter, but the READ is not avoided: this branch trades
    it for the self-heal. Once a COMPLETE set is readable the read stops too and
    the zero-filesystem-operations property holds from then on.
    """
    with _SCHEMA_CACHE_LOCK:
        entry = _RESIDENT_SCHEMA.get("entry")
        if entry is None:
            entry = {"base": _migrations_dir(), "sql": None, "parsed": {}}
            _RESIDENT_SCHEMA["entry"] = entry
        return entry


def _migrations_fingerprint(base: Path) -> tuple:
    """A cheap identity for the migration FILES a schema parse would consume.

    `(name, mtime_ns, size, inode, ctime_ns)` per record migration, in
    `RECORD_MIGRATIONS` order. This is what makes the cache below safe to keep:
    the parse is reused only while every file it was built from is, as far as the
    filesystem can cheaply say, the file that is there now.

    ⛔ IT IS ONLY CONSULTED FOR AN EXPLICITLY NAMED DIRECTORY (#4625). The
    process's own RESIDENT schema (:func:`_resident_entry`) is never
    fingerprinted, because the fingerprint is itself a `stat` of every file — and
    the defect measured was a write path that touched the filesystem at all, not
    one that touched it expensively. See :func:`_schema_entry` for what carries
    freshness there and what was given up.

    WHY IT IS SUFFICIENT — and exactly how far it reaches. The surface this
    reader can be invalidated BY is the CONTENT of the files it parses: the
    reader walks `RECORD_MIGRATIONS`, so a migration file OUTSIDE that tuple is
    invisible to it with or without a cache (it is a code constant, and a
    process that has not been redeployed does not read a new name at all — a
    boundary this cache neither creates nor widens). Within that tuple: a changed
    file moves `mtime_ns`/`size`, a file replaced by `git checkout`/`cp`/`mv`/an
    editor's write-and-rename changes `mtime_ns`, `size` or `inode`, and a
    DISAPPEARED file is recorded as absent — so the map can never be rebuilt from
    a file that is no longer the schema.

    ⚠️ **`ctime_ns` is in the key because `mtime_ns` alone is not enough, and the
    tool that breaks it is ordinary.** `cp -p`, `rsync -a`/`-t`, `install -p`,
    `tar -xp` and Docker's `COPY` all PRESERVE the source's mtime as a matter of
    course, so a same-length content change delivered that way moves neither
    `size` nor `mtime_ns` — and a key on those two alone serves the pre-change
    map indefinitely (measured on a copy of this tree: five migrations rewritten
    `content`→`contenu`, stat unchanged, stale map served). `ctime` is the field
    those tools CANNOT restore — the kernel bumps it on every content or metadata
    change, and setting it back needs privilege a migration burn does not have —
    so the key now covers the whole reachable surface rather than the
    append-mostly one.

    ⚠️ **The residual, measured rather than dismissed — and it applies HERE, on
    the default filesystem.** A stat-preserving rewrite is still invisible inside
    one inode-clock tick, because `ctime` granularity is COARSE on ordinary Linux
    filesystems: measured on this box on **ext4** (`/dev/root`, both `/tmp` and
    the repo worktree), a write plus `utime` microseconds apart leaves
    `st_ctime_ns` IDENTICAL (delta 0 ns). So a `cp -p` landing inside a single
    tick can be served from the pre-edit map until any other stat field of any
    registered file moves. ⛔ Do not read this as "an exotic mount" — it is the
    common case, which is why the test below advances the inode clock explicitly
    instead of hoping a tick boundary falls between two calls.

    Closing it completely needs a content digest, and that was MEASURED and
    rejected — with the arithmetic quoted from the SAME measurement, because an
    earlier revision of this docstring compared the digest against one pass
    instead of against the win: one fingerprint pass is 0.160–0.169 ms (`fingerprint-cost.json`),
    blake2b over the same files is 0.543–0.592 ms (measured over the FIFTEEN
    registered at the #9558 head, 129,355 bytes; `RECORD_MIGRATIONS` is twenty at
    this head, so both sides of the comparison scale with the population)
    (`fingerprint-cost.json` — min and mean, the same convention as the pass's
    0.160–0.169), and the cached read it
    would guard saves ~1.2 ms PER CONSULT (uncached `table_columns()` 1.546–1.588
    ms → warm cached 0.332–0.353 ms, medians from the committed run set), so a
    digest ADDS 0.374–0.432 ms net of the pass it replaces — **~30–36 % of the
    win** (cross-paired: 0.374/1.256 = 29.8 %, 0.432/1.193 = 36.2 %). The ratio is
    stated PER CONSULT on purpose and holds at the per-record
    scale: `replay_plan` drives BOTH cached readers, so a record pays two consults
    and therefore two digests, and both sides of the fraction double. ⚠️ Read that
    against the artifact's bullet (a), which charges the column half as 2 × this
    one consult's delta — the artifact's convention, since the committed probe priced
    only THIS reader; the second reader parses the same bytes with different regexes
    and a reviewer measured its delta at ~0.79× this one's (2.39–2.51 ms under the
    convention, 2.14–2.25 ms at that ratio, of a 14.98–16.28 ms win; connection half
    ~83–87 %), a SENSITIVITY rather than a bound. One consult alone is NOT the
    column half of the win. Real but
    not decisive, and not worth it for a residual that needs an archive extraction
    landing inside a single inode-clock tick. The trade is therefore explicit:
    covered for every writer except that one. The test reds it if the fingerprint
    stops changing on an edit, an edit-of-an-edit, a same-size rewrite with a
    burned tick, a same-size rewrite with the mtime RESTORED, or a removal.
    """
    entries: list[tuple] = []
    for name in RECORD_MIGRATIONS:
        try:
            info = (base / name).stat()
        except OSError:
            # Absent is a fact worth fingerprinting: an EXPLICIT-directory entry
            # keyed on this fingerprint must MISS when a file disappears, so a
            # caller that sees a removal never serves a cached "complete" map.
            # ⚠️ That is the explicit-directory mode only. The RESIDENT entry is
            # resolved once and NEVER revalidated (`_RESIDENT_SCHEMA`), so a file
            # disappearing under it is NOT observed — by design, and the reason
            # every resident reader gates its memo on a completeness flag and
            # `table_columns` re-reads while the tree is incomplete.
            entries.append((name, None))
            continue
        entries.append((name, info.st_mtime_ns, info.st_size, info.st_ino,
                        info.st_ctime_ns))
    return tuple(entries)


def _schema_entry(migrations_dir: Path | None) -> dict[str, Any]:
    """The cache entry for the schema being read (#9558, #4625).

    TWO KINDS OF READER, TWO INVALIDATION COSTS, AND THE SPLIT IS THE FIX.

    * `migrations_dir is None` — "the schema THIS PROCESS serves", which is what
      every production record write asks for. Resolved ONCE
      (:func:`_resident_entry`) and never revalidated per call, so the write path
      performs NO filesystem operation on the migration files at all: no
      `read_text`, no `open`, no `stat`, no directory probe. The deployed image
      bakes these files in (`migrations_source: "checkout"` in the same
      `/health` payload), so re-reading them per record buys only the promise of
      seeing an edit that a redeploy would deliver anyway.
    * an EXPLICIT directory — a caller asking about THAT tree, now. Every test
      and every tool. Keyed on the file fingerprint, so an edit, an addition or
      a removal is a cache MISS with no refresh verb needed. This is the mode
      the S6 pins drive and their guarantee is unchanged (#9558).

    ⛔ WHAT USED TO CARRY THE FRESHNESS, AND WHY IT IS NOW A VERB. The promise
    "a migration landing underneath a running process is seen without a restart"
    was carried by a 5 s TTL on the `jsonb` map and by the fingerprint pass on
    this one. Both ran ON THE WRITE PATH; #4625 is the production record of what
    that costs — the TTL arm was caught reading `.sql` files inside a
    `replay_plan` on the single serving thread, inside a 52.406 s loop block,
    with customers refused in the same window. A refresh is therefore something
    a caller ASKS for, and there is exactly ONE verb for seeing an edit:
    `_release_schema_cache()`. ⛔ `_jsonb_cache_clear()` is NOT its second
    spelling — every resident reader parses the entry's memoised SQL, so popping
    the `jsonb` view re-parses THE SAME BYTES and an edit stays invisible. What is
    lost is bounded and stated: an edit to the files of a RUNNING process is seen
    by its next resolution, not by its next record.

    One stat pass (:func:`_migrations_fingerprint`) replaces "read and
    regex-parse twenty migration files" — measured at 1.546–1.588 ms per call
    (median, when the population was fifteen) against a warm page cache — which the live record door paid ONCE PER PLAN
    (`replay_plan` calls :func:`table_columns` and :func:`refused_props_names`
    once, BEFORE its record loop — `record_projection.py`'s `columns = table_columns()`
    / `refused = refused_props_names()`). It is still exactly that for an explicit
    directory; it is now zero for the resident one.

    ⚠️ The lock guards the DICT, not the entries. `entry["sql"]` and
    `entry["parsed"][…]` are filled OUTSIDE it — deliberately, and only because
    every write is IDEMPOTENT: two threads racing on one entry compute the same
    bytes and the same map, each assignment is atomic under the GIL, and the
    cost of losing the race is a duplicated parse, never a wrong answer. The
    same argument covers `_SCHEMA_CACHE.clear()` detaching an entry another
    thread is still filling (it fills its own copy; the next call re-parses).
    ⛔ A future field that is NOT idempotent needs the lock around its write;
    this comment is the reason the omission is safe today, not a licence to
    copy it.
    """
    if migrations_dir is None:
        return _resident_entry()
    base = migrations_dir
    key = (str(base), _migrations_fingerprint(base))
    with _SCHEMA_CACHE_LOCK:
        entry = _SCHEMA_CACHE.get(key)
        if entry is None:
            if len(_SCHEMA_CACHE) >= _SCHEMA_CACHE_LIMIT:
                _SCHEMA_CACHE.clear()
            entry = {"base": base, "sql": None, "parsed": {}}
            _SCHEMA_CACHE[key] = entry
        return entry


def _entry_sql_state(entry: dict[str, Any]) -> tuple[str, bool]:
    """The concatenated migration SQL for `entry`, and whether it is COMPLETE.

    ⛔ ONLY A COMPLETE READ IS MEMOISED, AND THAT IS THE ONLY THING THE CACHE
    TRUSTS (#4625 review, F1). ⚠️ `complete` is NOT "a property of this call's own
    read" — on a cache hit there is no read here at all, and the flag is `True`
    because `entry["sql"]` is only ever ASSIGNED on the complete branch; see "THE
    FLAG CERTIFIES THE BYTES RETURNED" below, which is the corrected statement.
    `_read_migrations_state` skips every
    absent file, so the read is lossy in two directions: total absence yields
    `""`, and a tree that is PARTIALLY present yields a non-empty join of only the
    files that happened to be there. An entry that memoised either would freeze it
    for the life of the process — every later `table_columns()` raising without
    touching the disk (total absence), or answering a map silently short of the
    migrations that were missing (partial), which is the row-drop class #9548
    exists to end. The only cure would be `_release_schema_cache()`, which has no
    production caller, and pre-#4625 the next consult healed because the entry was
    keyed on a fingerprint that MOVED.

    ⛔ THE FLAG CERTIFIES THE BYTES RETURNED, NOT WHO READ THEM. When this call
    performs the read it is that read's completeness; when the entry already holds
    the SQL it is `True` because a COMPLETE read is the only thing ever memoised
    there — so the bytes returned are the certified ones, which is exactly what a
    caller deriving an answer FROM THEM needs. (An earlier revision of this
    paragraph claimed the flag was "this call's, not the entry's", which is FALSE
    for the memoised branch: no read happens there at all.)
    ⛔ AND EVERY RESIDENT READER PARSES THESE SAME BYTES — not merely the same
    FILES. What is stored here is the COMMENT-STRIPPED text
    (:func:`_strip_sql_comments`), and the column map, the refusal carve-out and
    the `jsonb` name set all parse that one string. ⛔ Stripping at the STORE, not
    at each parser, is load-bearing: a record migration carries its DOWN direction
    in comments, and `_ALTER_ADD_COLUMN_RE` is `re.S`, so a commented
    `-- ALTER TABLE public.point ADD COLUMN … jsonb;` is a live match for a parser
    that reads raw text and not for one that strips. Measured on that shape:
    `table_columns()` kept the column while `jsonb_columns()` had no such name and
    `_jsonb_or_scalar` bound the value as a RAW string — the `22P02` row-drop
    class, from two readers disagreeing about PRE-PROCESSING rather than about the
    tree. Nothing else reads `entry["sql"]`, and on the current tree the parse
    payloads are identical either way (verified), so this removes the class without
    moving an answer.

    The healthy path is untouched: a first read that finds a complete tree still
    memoises, so a warm process keeps its zero-filesystem-operations property.
    The explicit-directory mode is unaffected in the direction that matters: its
    entry is keyed on the migration fingerprint (`_schema_entry`), so an
    edit/addition/removal is a cache MISS there whether or not this is memoised.
    """
    memoised = entry["sql"]
    if memoised is not None:
        return memoised, True
    sql, complete = _read_migrations_state(entry["base"])
    # ⛔ STRIP ON BOTH BRANCHES, and return exactly what a warm call would return.
    # Two divergences hide here and both were measured: returning the RAW read
    # while storing the stripped form made the cold parse differ from every warm
    # one, and returning raw on the INCOMPLETE branch gave the partially-present
    # tree a different TEXT than the complete one — on that path a commented
    # `-- ALTER TABLE … ADD COLUMN … jsonb;` (a record migration's DOWN direction,
    # and `_ALTER_ADD_COLUMN_RE` is `re.S`) was read as its UP, by all three
    # readers at once. Pre-#4625 the `jsonb` reader stripped per file and did not
    # have this bug; the partial path must not reintroduce it.
    stripped = _strip_sql_comments(sql)
    if complete:
        entry["sql"] = stripped
    return stripped, complete


def _parse_record_tables(sql: str) -> dict[str, frozenset[str]]:
    tables: dict[str, frozenset[str]] = {}
    for name, body in _TABLE_RE.findall(sql):
        if name not in THE_RECORD_TABLES:
            continue
        columns = {m.group(1).strip('"') for m in _COLUMN_RE.finditer(body)}
        # `props` is spelled `props jsonb NOT NULL DEFAULT …` — matched above.
        tables[name] = frozenset(columns)
    return tables


def _ordered_column_ops(
        sql: str) -> list[tuple[int, str, str, str, str | None]]:
    """`(position, table, column, kind, type)` for every forward ADD/DROP.

    ``kind`` is ``"add"`` (``type`` is the declared type) or ``"drop"``
    (``type`` is ``None``). ⛔ ORDERED BY POSITION IN THE SQL, not grouped by
    kind, because one real migration does BOTH to the same name in ONE
    statement: `20261027000001_record_semantic_id_key.sql` drops
    `node_identity.key_property` (it is `GENERATED ALWAYS`, so it cannot be
    altered in place) and re-declares it a few characters later. A reader that
    applied "every add, then every drop" deleted a column that migration
    re-declares — measured as `table_columns()` and `column_types()` disagreeing
    about the same table, and `_split_properties` then moving `keyProperty` into
    the free-form `props` tail.
    """
    ops: list[tuple[int, str, str, str, str | None]] = []
    for match in _ALTER_ADD_COLUMN_RE.finditer(sql):
        table, body = match.group(1), match.group(2)
        if table not in THE_RECORD_TABLES:
            continue
        for found in _ADDED_COLUMN_TYPED_RE.finditer(body):
            ops.append((match.start() + found.start(), table, found.group(1),
                        "add", found.group(2).lower()))
        for found in _DROPPED_COLUMN_RE.finditer(body):
            ops.append((match.start() + found.start(), table, found.group(1),
                        "drop", None))
    return sorted(ops)


def _parse_added_columns(sql: str) -> dict[str, frozenset[str]]:
    """`{table: {column}}` from forward `ALTER TABLE … ADD COLUMN` migrations.

    The same forward-migration rule `refused_props_names()` follows for a
    re-declared refusal (#8263), applied to the column set: a landed migration
    is never edited, so a column added after the fact arrives as an ALTER and
    the schema read must see it (#2782's five money columns).
    """
    added: dict[str, set[str]] = {}
    for table, body in _ALTER_ADD_COLUMN_RE.findall(sql):
        if table not in THE_RECORD_TABLES:
            continue
        for column in _ADDED_COLUMN_RE.findall(body):
            added.setdefault(table, set()).add(column)
    return {table: frozenset(cols) for table, cols in added.items()}


#: THE declared-type vocabulary. One place, read by all three statement-shape
#: readers below (#11075).
#:
#: ⛔ A TYPE NOT IN THIS LIST IS INVISIBLE TO EVERY READER. `column_types()`,
#: `jsonb_columns()` and (for the typed shapes) the narrowing reader all match
#: through this alternation, so a column of an unlisted type is silently SKIPPED
#: — it is neither typed nor `jsonb`, which means a bound parameter's encoding and
#: the declared-type pin both stop seeing it. Before #11075 the list was seven
#: terms (`text|jsonb|integer|boolean|bigint|double precision|timestamptz`), and
#: the record's own migrations happened to use only those seven; a `numeric`,
#: `uuid`, `date`, `smallint`, `real`, `json`, `varchar` or array column would
#: have joined the schema outside every pin with nothing red. Widen it HERE,
#: never at a call site, and never by adding a second list.
#:
#: Ordering is load-bearing: longer spellings precede their prefixes
#: (`timestamp with time zone` before `timestamp`, `jsonb` before `json`), and a
#: trailing `\b` keeps `json` from matching the `jsonb` that follows it.
_DECLARED_TYPE_ALTERNATION = (
    r"timestamp\s+with\s+time\s+zone"
    r"|timestamp\s+without\s+time\s+zone"
    r"|double\s+precision"
    r"|character\s+varying"
    r"|timestamptz|timestamp"
    r"|bigserial|smallserial|serial|bigint|smallint|integer"
    r"|numeric|decimal|real"
    r"|boolean|jsonb|json|text|varchar|uuid|bytea|date"
    # #11642 — the vector payload's INDEXED projection (`pgvector`). Widened here
    # rather than at a call site, per the rule above, because
    # `20261109000001_record_embedding_vector.sql` declares three columns of this
    # type and `tests/test_11075_record_declared_type_contract.py`'s migration-
    # text closure reds on any column the vocabulary cannot capture. ⛔ Being in
    # this list does NOT make these columns bindable: they are GENERATED ALWAYS,
    # so Postgres refuses an `INSERT`/`UPDATE` that names one, and
    # :data:`GENERATED_COLUMNS` is what keeps the projection from ever trying
    # (see the `embedding_vec` entry there — a bound `vector` parameter would be
    # adapted by the driver as an ARRAY and fail on the column type).
    r"|vector"
    # Precomputed FTS projection (`public.point.search_tsv`, maintained by
    # `trg_point_maintain_search_tsv` in 20261223030000). Listed in
    # `GENERATED_COLUMNS` so journal projection never binds or emits it.
    r"|tsvector"
)

#: One column definition of a `CREATE TABLE`, with its TYPE. The name-only
#: reader above exists to answer "does the table have this column"; this one
#: answers "what SHAPE does the column take", which is the question a bound
#: parameter's encoding depends on (#9548) and the whole of the declared-type
#: contract pin (#11075). The `[]` suffix is part of the TYPE, not decoration:
#: a PostgreSQL array column accepts a list and refuses a bare scalar, so a
#: reader that dropped it would certify a list bound to `text` (#11075).
_COLUMN_TYPE_RE = re.compile(
    r'^\s*("?([a-z_][a-z0-9_]*)"?)\s+'
    r'((?:' + _DECLARED_TYPE_ALTERNATION + r')\b(?:\[\])?)',
    re.M | re.I)

#: `table_columns()`'s column matcher — an ALIAS of `_COLUMN_TYPE_RE`, not a
#: second list (#11075 review P2). It used to carry its own seven-term type
#: alternation, so widening the vocabulary for the declared-type pin would have
#: left the PLACEMENT reader (`_split_properties`) unable to see a
#: `numeric`/`uuid`/`date` column: the column would be typed and
#: closure-enforced by the pin while its value was still pushed into the `props`
#: tail. One list, two readers — widening it widens both, which is the point.
_COLUMN_RE = _COLUMN_TYPE_RE

#: A `--` line comment or a `/* … */` block comment, stripped before a migration
#: is PARSED.
#:
#: ⛔ WHY THIS EXISTS AND WHY IT IS NOT COSMETIC. The narrowing migrations carry
#: their own DOWN direction in a trailing SQL comment
#: (`20261102000002_record_point_search_keys_text.sql`: "`ALTER TABLE public.point
#: ALTER COLUMN search_keys TYPE jsonb`"), because a migration is never edited and
#: the reversal has to be recorded somewhere. A reader that parses the raw file
#: therefore sees the UP narrowing and the DOWN reversal **and keeps whichever
#: comes last** — the DOWN — so it reports the superseded `jsonb` for a column
#: that is `text` in the live database. It happens not to bite today only because
#: each commented line is prefixed with `--`, which breaks the `\s+` joins the
#: statement regexes need; that is an accident of the comment's formatting, not a
#: property of the reader (#11075). Stripping comments first makes the property
#: real. Quote-aware: `--` inside a string literal is not a comment, and a
#: `$$ … $$` body is kept VERBATIM — it is where both narrowing migrations put
#: the `ALTER COLUMN … TYPE` this reader needs, so editing inside it would be the
#: thing that hid them.

#: A forward migration that ADDS a COLUMN with a TYPE — the type is what
#: `_ADDED_COLUMN_RE` above does not keep, and `table_columns()` unions the same
#: statements (append-only history adds a column that way, #2782). ⛔ The TYPE
#: comes from the same CLOSED vocabulary as `_COLUMN_TYPE_RE`, with NO terminator
#: lookahead: what follows the type is arbitrary (`NOT NULL DEFAULT '{}'::jsonb`,
#: or end-of-statement), and a lookahead demanding `,;)\n` immediately after it
#: matches NONE of this repo's own forward migrations (measured).
_ADDED_COLUMN_TYPED_RE = re.compile(
    r"ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?\"?([a-z_][a-z0-9_]*)\"?\s+"
    r"((?:" + _DECLARED_TYPE_ALTERNATION + r")\b(?:\[\])?)",
    re.I | re.S)

#: A forward migration that NARROWS or WIDENS an existing column's type:
#: `ALTER TABLE public.<t> ALTER COLUMN <c> TYPE <type> [NOT NULL] [USING …]`.
#: Append-only history means a landed type DECISION can only be reversed this way
#: (#9264 turned `session.capture_redactions` from `jsonb` into `integer`), so a
#: reader that understood only `CREATE TABLE` would report a `jsonb` column the
#: live database no longer has. ⛔ Same rule as above — only the leading
#: `TYPE <type>` token matters, never what follows it: a terminator lookahead here
#: silently MISSED `… TYPE text NOT NULL` (measured), and that is the NARROWING
#: direction. The name would have stayed in the `jsonb` set and every string
#: bound to the now-`text` column would be JSON-QUOTED — no error, no counter,
#: silent corruption.
_ALTER_COLUMN_TYPE_RE = re.compile(
    r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?public\.([a-z_]+)\s+"
    r"ALTER\s+COLUMN\s+\"?([a-z_][a-z0-9_]*)\"?\s+TYPE\s+"
    r"((?:" + _DECLARED_TYPE_ALTERNATION + r")\b(?:\[\])?)",
    re.S | re.I)


#: ⛔ THREE READERS, ONE RESIDENT ENTRY (#9558, #4625). `table_columns()` / `refused_props_names()` are read ONCE PER BATCH by
#: `replay_plan`, and `jsonb_columns()` is read once per string PARAMETER — but
#: all three answer from the process's RESIDENT schema
#: (:func:`_resident_entry`): resolved once, then zero filesystem operations per
#: call. ⛔ WHAT FRESHNESS REMAINS, STATED NO WIDER THAN THE CODE (#4625 review):
#: an edit to the migration FILES of a running process is NEVER seen by that
#: process — there is no per-call `stat` and no TTL left to notice it, so an
#: already-resolved entry answers from its first parse for the life of the
#: process. What is guaranteed is narrower and is the reason that is acceptable:
#: (a) the migrations are baked into the deployed image (`migrations_source:
#: "checkout"`), so an edit is a redeploy there; (b) an ABSENT or
#: PARTIALLY-PRESENT schema is not memoised, so absence→appear AND
#: incomplete→complete heal on the next consult (:func:`_entry_sql_state` /
#: :func:`_read_migrations_state` gate the SQL memo on a per-FILE completeness
#: flag — every registered migration actually read — so a PARTIAL tree is re-read
#: per consult instead of freezing a silently SHORT map; and
#: :func:`table_columns` / :func:`refused_props_names` / :func:`jsonb_columns`
#: each gate their own memo on the completeness of the read behind it);
#: and (c) a caller that must SEE an edit has a verb — `_release_schema_cache()`,
#: which drops the SQL, the column map and every parse together. ⛔
#: `_jsonb_cache_clear()` is NOT an interchangeable spelling of it, and since the
#: resident `jsonb` reader parses the SAME memoised SQL as the other two it no
#: longer even refreshes its own view: popping that memo forces a RE-PARSE OF THE
#: SAME BYTES, so after an edit it returns the unchanged answer with no signal that
#: nothing was refreshed (measured: after an `ADD COLUMN … jsonb` and an
#: `_jsonb_cache_clear()`, both the name set AND the column map still lack the
#: column, while `_declared_types_for_dir(tree)` has it; only
#: `_release_schema_cache()` makes either see it). It exists so a test or tool can
#: re-derive the encoding view without disturbing anything else; anything that must
#: RE-RESOLVE the schema calls `_release_schema_cache()`. The earlier wording in this block ("The map cannot go stale
#: mid-process") was wider than the code and is corrected here rather than
#: deleted, because the invariant it once carried is worth answering in place:
#: *"`supabase/migrations` is applied by a workflow separate from the app deploy,
#: so a long-lived process must never keep answering a map it parsed before a
#: migration landed"*. Both halves now measure differently — the DEPLOY half is
#: real (`.github/workflows/supabase-deploy.yml` does apply migrations in a run
#: separate from `deploy-hosted.yml`), but the SKEW it describes is between the
#: database and the files this reader parses, and those files come from the
#: process's own IMAGE (`migrations_source: "checkout"` names the image, not the
#: DB). A migration landing in Postgres cannot rewrite the image's files under a
#: running process, so this cache does not widen that skew: it is a code-level
#: read of code-shipped DDL either way. A deployment that mounts a mutable
#: checkout is the one shape where that stops holding, and it refreshes by
#: redeploying like the image does.
#: ⚠️ IT USED TO BE A 5 s TTL, and #4625 is the measurement that retired it: the
#: TTL expiring under load put a 20-file `read_text` sweep inside `replay_plan`
#: on the single serving thread. A "cheap" expiry is not cheap when the work
#: behind it is a file read.
#:
#: ⛔ NOT A `ContextVar` PER PLAN BUILD, which would have no window at all: this
#: module is FORBIDDEN an ambient carrier — `tests/test_record_projection.py::
#: test_this_module_has_no_ambient_tenant_READER` reads `contextvars` itself as
#: ambient state, because a value that outlives a call is one value for every
#: tenant the process serves.


def _jsonb_cache_clear() -> None:
    """Drop the memoised `jsonb` name map. NOT a refresh verb — see below.

    ⛔ THIS DOES NOT MAKE AN EDIT VISIBLE. Every resident reader parses the schema
    entry's memoised SQL, so dropping the `jsonb` view makes `jsonb_columns()`
    RE-PARSE THE SAME BYTES and answer what it answered before (measured: after
    `ADD COLUMN … jsonb` and a clear, the column is absent from BOTH
    `jsonb_columns()` and `table_columns()`, while `_declared_types_for_dir(tree)`
    has it; only :func:`_release_schema_cache` makes either see it). The one verb
    for seeing an edit is that one.

    The map is memoised on the RESIDENT entry, so that is what this drops; the
    loop over `_SCHEMA_CACHE` is belt-and-braces for an explicit-directory entry
    that ever memoises one. ⚠️ None does today, and the reason is NOT a fingerprint
    key: `jsonb_columns(dir)` parses the directory directly on every call
    (`_jsonb_columns_for_dir`), never touching `_schema_entry` or
    `_migrations_fingerprint` — measured: with `_migrations_fingerprint` stubbed
    to raise, `jsonb_columns(dir)` still answers while `table_columns(dir)` raises.
    So the loop is defensive in the strict sense: there is no such entry to find.
    Cheap and idempotent: it removes computed results, never the file state they
    were derived from.

    ⚠️ LAST-WRITER-WINS, unlike :func:`_release_schema_cache`. A reader that
    computed the map outside the lock re-assigns it after this `pop`, so a clear
    racing a reader can resurrect the pre-clear parse; `_release_schema_cache`
    cannot, because it DETACHES the entry the reader is filling. Neither verb has
    a production caller, so this is a tests-and-pins cost — but the two verbs are
    not equally safe and pretending otherwise is how a test verb becomes a
    production promise.

    Nothing in production calls it (the deployed schema is immutable); it is a
    RESET for pins, so that dropping the derived view does not have to be a `del`
    on a private dict. ⛔ A process — or a pin — that must PROVE a fresh read asks
    :func:`_release_schema_cache`, the one verb that can see an edit; this one
    re-parses the same certified bytes and cannot. The pin that asserts an edit is
    seen is `tests/test_9548_record_search_keys_shape.py::test_a_synthetic_tree_reaches_the_forward_and_fail_closed_arms`,
    which drives the EXPLICIT-DIRECTORY path's per-call re-read and never calls
    this function at all — this function is only a `finally:` reset in the
    parse-CONT pin beside it, which makes no edit-visibility assertion — and
    `tests/test_4625_schema_reads_off_write_path.py::test_the_jsonb_reset_cannot_make_an_edit_visible`
    pins that difference on the RESIDENT path, so the sentence above is
    executable rather than asserted.
    """
    with _SCHEMA_CACHE_LOCK:
        resident = _RESIDENT_SCHEMA.get("entry")
        if resident is not None:
            resident["parsed"].pop("jsonb_columns", None)
            # …and the SQL-keyed memo the incomplete branch uses (#4625): leaving
            # it behind would let the next consult sit on a stale answer.
            resident["parsed"].pop("jsonb_columns_partial", None)
        for entry in _SCHEMA_CACHE.values():
            entry["parsed"].pop("jsonb_columns", None)
            entry["parsed"].pop("jsonb_columns_partial", None)


def _scan_sql(sql: str):
    """Split `sql` into `(start, end, kind)` spans: "code", "literal", or a comment.

    ⛔ THIS IS THE ONE SCANNER, and it is a scanner rather than a regex for the
    reasons `_strip_sql_comments` records below. It exists SEPARATELY because a
    caller sometimes needs to know WHAT a character is, not just what survives:
    `;` inside a string literal is not a statement terminator, and reading it as
    one hides a declaration (measured: `DEFAULT 'a;b'` before a `CHECK (…)` made
    the constraint's own statement look like `b',` and the declaration vanished —
    `tests/test_record_schema_placement.py`'s props-ban read). `code` vs the rest
    is the answer, and nobody should grow a second scanner to get it.
    """
    i, n, start = 0, len(sql), 0
    while i < n:
        char = sql[i]
        if char == "$":
            delimiter = re.match(r"\$[A-Za-z_]*\$", sql[i:])
            if delimiter:
                tag = delimiter.group(0)
                close = sql.find(tag, i + len(tag))
                end = n if close == -1 else close + len(tag)
                if i > start:
                    yield (start, i, "code")
                yield (i, end, "literal")
                i = start = end
                continue
        if sql.startswith("/*", i):
            # ⛔ POSTGRESQL NESTS BLOCK COMMENTS (`/* a /* b */ c */` is ONE
            # comment), so a first `*/` is NOT the end. `find()` was the whole
            # implementation and it measured a real misread: a commented-out
            # `ADD CONSTRAINT … props_no_derived` inside an outer comment stayed in
            # the text as CODE once the inner `*/` closed it, so a downstream
            # reader could take a disabled declaration for an executed one
            # (measured on the props-ban read, review of #13265 round 5).
            depth, j = 1, i + 2
            while j < n and depth:
                if sql.startswith("/*", j):
                    depth += 1
                    j += 2
                elif sql.startswith("*/", j):
                    depth -= 1
                    j += 2
                else:
                    j += 1
            if i > start:
                yield (start, i, "code")
            yield (i, j, "block_comment")
            i = start = j
            continue
        if char == '"':
            # PostgreSQL DOUBLE-QUOTED IDENTIFIERS can contain `'`, `;`, `--` and
            # `/*`, all of which are DATA there. Not skipping them made the scanner
            # read an identifier's `--` as a comment and DELETE real DDL after it on
            # the same line — measured: `ALTER TABLE … RENAME COLUMN "a--b" TO c;`
            # followed by a real props-ban DROP left BOTH the parse and the guard's
            # count blind to that DROP, i.e. a silent green pass. `""` is an escaped
            # quote, the same rule as `''` in a literal.
            j = i + 1
            while j < n:
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            i = j
            continue
        if sql.startswith("--", i):
            j = i
            while j < n and sql[j] != "\n":
                j += 1
            if i > start:
                yield (start, i, "code")
            yield (i, j, "line_comment")
            i = start = j
            continue
        if char == "'":
            # `E'…'` / `e'…'` — a backslash escapes ONLY there: a PLAIN `'C:\'` is
            # a complete literal under `standard_conforming_strings=on` (the PG
            # default), so treating every literal as escape-carrying swallows the
            # closing quote and never leaves quote mode (#11075 review P2).
            # ⛔ NOT "any preceding E": `LIKE'C:\'` ends with the `E` of `LIKE`,
            # so arming escapes there made the literal swallow the rest of the file
            # and a real `DROP` after it became invisible — GREEN over a dropped ban
            # (round 11 P3, measured; latent because the corpus's `E'…'` are all
            # space-preceded). The prefix must be a FREE-standing `e`/`E`.
            escapes = (
                i > 0
                and sql[i - 1] in ("E", "e")
                and (i < 2 or not (sql[i - 2].isalnum() or sql[i - 2] in "_$"))
            )
            j = i + 1
            while j < n:
                if escapes and sql[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":  # '' — an escaped quote
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            if i > start:
                yield (start, i, "code")
            yield (i, j, "literal")
            i = start = j
            continue
        i += 1
    if start < n:
        yield (start, n, "code")


def _strip_sql_comments(sql: str) -> str:
    """The migration text with `--` and `/* … */` comments removed.

    Deliberately a scanner rather than one regex: a `--` or `/*` INSIDE a string
    literal is data, not a comment, and a migration that stores a comment-holding
    string (a `COMMENT ON COLUMN` right below one of these files does) would be
    truncated by the regex form. The newline of a `--` comment is KEPT, so a
    column definition on the following line stays `^`-anchored for
    :data:`_COLUMN_TYPE_RE`. LITERALS are kept verbatim, including a `$$` body,
    because that is where the narrowing migrations put the `ALTER COLUMN … TYPE`
    the reader must see.
    """
    # ⛔ A BLOCK COMMENT BECOMES ONE SPACE, deliberately NOT nothing. In PostgreSQL
    # a comment is WHITESPACE, so deleting it merges the tokens around it:
    # `DROP/* the ban is being retired */CONSTRAINT chk_…` became
    # `DROPCONSTRAINT chk_…`, which matches no pattern, so a REAL DROP was
    # invisible and the props-ban pin stayed green over a database whose ban had
    # been dropped (round 9 P2, measured). Every removed comment gets the space,
    # line comments included: their newline would also separate tokens, but one
    # rule for both is simpler to reason about than two.
    #
    # DOUBLE-QUOTED IDENTIFIERS are skipped whole (see the scanner), so a `'`, `;`,
    # `--` or `/*` inside one is data and never opens a literal, a statement or a
    # comment. Before that, a `--` inside an identifier deleted the rest of its
    # line, and a real DROP on that line vanished from BOTH the parse and the
    # props-ban guard's count — silent, because both lost the same event.
    return "".join(
        sql[start:end] if kind in ("code", "literal") else " "
        for start, end, kind in _scan_sql(sql)
    )


def _declared_types_for_dir(migrations_dir: Path) -> dict[str, dict[str, str]]:
    """`{table: {column: declared_type}}` for ONE migrations directory.

    THE one parse over the MIGRATIONS DIRECTORY. `column_types()` (the whole map,
    for the #11075 contract pin) and `jsonb_columns(migrations_dir=…)` (the
    explicit-directory mode) answer through it, and its result is what
    :func:`_declared_types_from_chunks` produces from one chunk per file.

    ⛔ IT IS NOT "the one parse every reader answers through": the RESIDENT readers
    parse the schema entry's memoised, comment-stripped SQL through
    :func:`_declared_types_from_chunks` instead, and that is deliberate — all three
    must parse the SAME text or they can disagree. The consequence is stated rather
    than denied: this function RE-READS the files on every call, so on a resolved
    resident entry an edit can be visible here and not there until
    `_release_schema_cache()`. That is the documented trade (`_schema_entry`), and
    `#11075`'s pin is a per-call CONTRACT read, not the encoder's source of truth;
    the encoder and the column map, which must never disagree, both come from the
    certified SQL.

    Three statement shapes, in file order (append-only history: the LAST
    declaration wins, which is the rule `key_properties()` applies):

      1. `CREATE TABLE … ( <col> <type> … )` — the base;
      2. `ALTER TABLE … ADD COLUMN [IF NOT EXISTS] <col> <type>` — a column a
         landed table can only ever gain this way (#2782);
      3. `ALTER TABLE … ALTER COLUMN <col> TYPE <type>` — a type DECISION
         reversed (#9264). ⚠️ The load-bearing one: a reader that skips it
         reports the superseded type, and the obvious "fix" for the resulting
         false red — exempt the column, or revert the narrowing — re-creates the
         outage the pin exists to prevent (#11075);
      4. `ALTER TABLE … DROP COLUMN <col>` — a SUBTRACTION, not a declaration: a
         column the live schema does not have is not a declared type (#11827's
         `public.point.as_of`).

    ⚠️ The four shapes are ordered by their POSITION IN THE FILE, not grouped by
    kind, because one real migration both drops and re-adds the same name in ONE
    statement: `20261027000001_record_semantic_id_key.sql` drops
    `node_identity.key_property` (it is `GENERATED ALWAYS`, so it cannot be
    altered in place) and re-declares it in the same `ALTER TABLE … DROP COLUMN
    … , ADD COLUMN …`. Grouping "all adds, then all drops" deleted the column the
    file re-declares, and the #11075 pin then reddened on a correct tree
    (measured). Position order makes the re-add win because the ADD is later in
    the text — and a CREATE TABLE always sorts before the ALTERs that follow it.

    Comments are stripped first (:func:`_strip_sql_comments`), so a migration's
    recorded DOWN direction cannot be read as its UP.

    ⚠️ NO COMPLETENESS FLAG IS RETURNED, and that is deliberate (#4625 review):
    this reader has NO memo, so there is nothing a short answer could be stored
    under. The completeness the F2 argument is about is the RESIDENT path's, and
    it is decided AND consumed there — :func:`_entry_sql_state` returns
    `(sql, complete)` from the same `exists()` that decided whether to read, so a
    partial tree is never memoised as a short join. A `(map, complete)` tuple
    here would have no consumer: both call sites of this view take the map alone.
    """
    chunks: list[str] = []
    for name in RECORD_MIGRATIONS:
        path = migrations_dir / name
        if not path.exists():
            continue
        chunks.append(_strip_sql_comments(path.read_text(encoding="utf-8")))
    return _declared_types_from_chunks(chunks)


def _declared_types_from_chunks(chunks: list[str]) -> dict[str, dict[str, str]]:
    """THE parse, over already comment-stripped SQL chunks in file order.

    One implementation serves the DIRECTORY reader and the RESIDENT one (#4625
    review, fourth round). The resident `jsonb_columns()` cannot afford a second,
    independent parse: it and `table_columns()`/`refused_props_names()` would then
    read DIFFERENT things — the others answer from the schema entry's memoised
    SQL, while a re-reading jsonb reader sees an edited or removed file — and the
    two could disagree about a column's declared type with nothing red. That
    disagreement is the `22P02` row-drop class this module documents: the column
    map keeps the column (so the writer puts the value in a column) while the
    `jsonb` name set has lost it (so the value is bound UNENCODED).

    ⛔ `chunks` is a LIST so the caller controls the boundaries: the directory
    reader passes ONE CHUNK PER FILE (comments stripped per file, which is what a
    migration's DOWN direction requires), the resident reader passes the whole
    certified SQL as ONE chunk (already joined, stripped once). The two are
    equivalent for the append-only history here — a comment cannot span a file
    boundary, and a global position ordering is the file ordering the loop below
    already relies on — and `tests/test_4625_schema_reads_off_write_path.py` pins
    them EQUAL on the real tree, so a future divergence reds instead of
    silently changing how one column is encoded.
    """
    found: dict[str, dict[str, str]] = {}
    for sql in chunks:
        # (position, table, column, type-or-None-for-a-drop)
        ops: list[tuple[int, str, str, str | None]] = []
        for match in _TABLE_RE.finditer(sql):
            table, body = match.group(1), match.group(2)
            if table not in THE_RECORD_TABLES:
                continue
            for column_match in _COLUMN_TYPE_RE.finditer(body):
                ops.append((match.start() + column_match.start(), table,
                            column_match.group(2),
                            column_match.group(3).lower()))
        for match in _ALTER_COLUMN_TYPE_RE.finditer(sql):
            table, column, type_name = match.groups()
            if table not in THE_RECORD_TABLES:
                continue
            ops.append((match.start(), table, column, type_name.lower()))
        # ⚠️ Per STATEMENT, not per file, and by sub-position inside the body:
        # `_ALTER_ADD_COLUMN_RE`'s body is the text between `ALTER TABLE public.<t>`
        # and the `;`, so an ALTER that both drops and re-adds a name yields both
        # ops from ONE match. Attribution is by that match's own offset, so the
        # DROP and the ADD that follows it stay in the order the SQL states them.
        for position, table, column, kind, type_name in _ordered_column_ops(sql):
            ops.append((position, table, column,
                        None if kind == "drop" else type_name))
        for _position, table, column, type_name in sorted(ops):
            here = found.setdefault(table, {})
            if type_name is None:
                here.pop(column, None)
            else:
                here[column] = type_name
    return found


def _jsonb_columns_for_dir(migrations_dir: Path) -> frozenset[str]:
    """`jsonb_columns()` for ONE already-resolved migrations directory.

    A VIEW of :func:`_declared_types_for_dir`, not a second parse (#11075): the
    encoding rule and the declared-type contract pin then answer from ONE
    reading of the migrations, so they cannot disagree about what the schema
    says. Keyed by `(table, column)` while collecting, so a per-table narrowing
    cannot delete a column that is `jsonb` in ANOTHER record table; flattened to
    names at the end (the one caller is handed a column name and nothing else).
    """
    declared = _declared_types_for_dir(migrations_dir)
    if not declared:
        # ⛔ FAIL CLOSED, like `table_columns()`. An EMPTY set is the worst
        # answer this function can give: it silently stops the #9548 encoding
        # and the row drops come back with no signal at all. A partial tree (a
        # migration missing) still yields a map — narrower, and the pin on
        # #9264's narrowing is what notices — so only the "no schema at all"
        # case is refused here.
        raise RecordProjectionError(
            "the record schema is not on disk — no CREATE TABLE for any record "
            f"table was found in {migrations_dir}. The jsonb encoding rule "
            "reads the DECLARED column types from those files, and an empty "
            "answer would silently stop serialising a scalar bound to a jsonb "
            "column — the row-drop class #9548 exists to end."
        )
    return frozenset(
        column
        for table, columns in declared.items()
        for column, type_name in columns.items()
        if type_name == "jsonb"
    )


def column_types(migrations_dir: Path | None = None) -> dict[str, dict[str, str]]:
    """`{table: {column: declared_type}}` for the record's tables (#11075).

    The DECLARED TYPE half of the write path's contract: a column's declared
    type has now refused its producer's value twice (#9264 `jsonb` ← integer,
    #10593 `jsonb` ← the graph's flat string), both times dropping the row while
    the journal stayed intact and `/health` read `ok: true`. This function is
    what a pin compares the writer's BOUND VALUE against. ⛔ It does NOT answer
    from the same parse the writer's `jsonb` encoding uses on the default path:
    this one RE-READS the directory per call, while the writer's map comes from the
    resident entry's memoised SQL. Both run the SAME parser
    (:func:`_declared_types_from_chunks`), so the ANSWERS cannot differ for one
    tree state — but on a process whose entry is already resolved, an edit is
    visible here and not there until `_release_schema_cache()` (measured: append
    `ALTER TABLE … ADD COLUMN delta_probe jsonb` and this reports it while the
    encoder does not). That is the documented trade, and it is where a contract pin
    and the encoder can part company.
    Parsed, never restated — a hand-copied type table is a second declaration of
    the schema, and the second declaration is the one that goes stale. The three
    shapes (CREATE TABLE, ADD COLUMN, ALTER COLUMN … TYPE) and the widened
    vocabulary are documented at :func:`_declared_types_for_dir` and
    :data:`_DECLARED_TYPE_ALTERNATION`.

    ⛔ NOT CACHED, and that is a CALL-FREQUENCY decision rather than an oversight
    (#9558): this is a contract read a pin performs, not a per-record read. The
    readers `replay_plan` drives per batch — `table_columns()` and
    `refused_props_names()` — and the map that runs once per string PARAMETER
    (`jsonb_columns`) all answer from the process's RESIDENT schema
    (:func:`_resident_entry`), resolved once and never re-read ONCE THAT READ
    FOUND A COMPLETE TREE — an ABSENT or PARTIALLY-present tree is re-read on
    every consult so it can self-heal (:func:`_resident_entry`'s own note, and the
    two `…_heals_without_the_refresh_verb` pins). Caching this one would buy
    nothing measured and add a third invalidation rule to keep correct.
    """
    return _declared_types_for_dir(migrations_dir or _migrations_dir())


def jsonb_columns(migrations_dir: Path | None = None) -> frozenset[str]:
    """The record's `jsonb` COLUMN NAMES, parsed from the migrations.

    Keyed by column NAME, not `(table, column)`, because the one caller
    (:func:`_jsonb_or_scalar`) is handed a column name and nothing else. That is
    sound only while no `jsonb` column shares its name with a non-`jsonb`
    column of another record table — an invariant a name-keyed map can silently
    break, so it is PINNED
    (`tests/test_9548_record_search_keys_shape.py`) rather than assumed; the
    PARSE is per `(table, column)`, and only its result is flattened.

    A `CREATE TABLE` is the base; a FORWARD `ALTER TABLE … ADD COLUMN` and
    `ALTER TABLE … ALTER COLUMN … TYPE` are applied over it, because append-only
    history can only change a column's shape that way. #9264 is the concrete case
    and it MATTERS here: `session.capture_redactions` is declared `jsonb` in the
    base shape and narrowed to `integer` by its own forward migration, so a
    reader that stopped at `CREATE TABLE` would call an integer column a
    document container.

    ⛔ RE-PARSING PER PARAMETER IS NOT AN OPTION: `_jsonb_or_scalar` runs once per
    string parameter of every statement, so an un-memoised parse is the whole
    cost of a plan build. The answer is memoised ON THE PROCESS'S RESIDENT SCHEMA
    (:func:`_resident_entry`) — parsed at most once per process, then zero
    filesystem operations per call ONCE A COMPLETE SET WAS READABLE (an ABSENT or
    PARTIALLY-present tree is re-READ per consult so it can self-heal — the PARSE
    is reused while the bytes are unchanged, keyed on the SQL text — pinned by
    `test_a_partial_jsonb_read_does_not_freeze_the_name_set`). ⛔ `_jsonb_cache_clear()`
    drops ONLY this memo, and because this reader now parses the schema entry's
    certified SQL, dropping it re-parses THE SAME BYTES: it is not a way to see an
    edit. `_release_schema_cache()` is. ⛔ IT WAS A 5 s TTL UNTIL #4625, and the TTL is the defect: an expiry
    under load re-read and re-parsed TWENTY `.sql` files INSIDE `replay_plan`, on
    the single serving thread, which is what the production stack caught
    (`_jsonb_or_scalar` → `jsonb_columns` → `_jsonb_columns_for_dir` →
    `_declared_types_for_dir` → `pathlib.read_text`). A bounded window is only
    cheap when the work behind it is cheap; this work is a file read.
    """
    if migrations_dir is not None:
        return _jsonb_columns_for_dir(migrations_dir)
    entry = _resident_entry()
    names = entry["parsed"].get("jsonb_columns")
    if names is not None:
        return names
    # ⛔ THE PARSE IS CACHED PER SQL TEXT, NOT ONLY PER COMPLETE ENTRY (#4625
    # review). This reader is consulted once per BOUND STRING PARAMETER
    # (`_jsonb_or_scalar`), and on an ABSENT/PARTIAL tree the SQL is deliberately
    # NOT memoised — so without this the parse ran once per parameter, per record,
    # inside `replay_plan`. Measured on a tree missing one migration: 0.854 s for
    # 20 records against 0.025 s on the complete tree (~34x), 40 parses for 20
    # records — the stack shape #4625 exists to remove, reintroduced on the branch
    # that self-heals. Keying on the SQL STRING keeps the self-heal: a new read
    # yields a new string, so the cache misses and the answer is recomputed.
    sql, complete = _entry_sql_state(entry)
    # ⛔ `sql` is already comment-stripped by `_entry_sql_state`, and the other two
    # readers parse that same string — do NOT strip again here, or this reader sees
    # different TEXT than they do (the divergence the freshness block measures).
    partial_memo = entry["parsed"].get("jsonb_columns_partial")
    if sql and partial_memo is not None and partial_memo[0] == sql:
        return partial_memo[1]
    declared = _declared_types_from_chunks([sql]) if sql else {}
    if not declared:
        raise RecordProjectionError(
            "the record schema is not on disk — no CREATE TABLE for any "
            f"record table was found in {entry['base']}. The jsonb encoding "
            "rule reads the DECLARED column types from those files, and an "
            "empty answer would silently stop serialising a scalar bound to a "
            "jsonb column — the row-drop class #9548 exists to end.")
    names = frozenset(
        column
        for table, columns in declared.items()
        for column, type_name in columns.items()
        if type_name == "jsonb"
    )
    if complete:
        entry["parsed"]["jsonb_columns"] = names
    else:
        # …the incomplete answer is cached against the bytes it came from, so a
        # partial tree pays ONE parse per plan instead of one per bound parameter,
        # and heals as soon as the read yields different bytes.
        entry["parsed"]["jsonb_columns_partial"] = (sql, names)
    return names


def table_columns(migrations_dir: Path | None = None) -> dict[str, frozenset[str]]:
    """`{table: {column}}` for the record's tables, parsed from the migrations.

    Parsed rather than restated: a hand-copied column list is a second
    declaration of the schema, and the second declaration is the one that goes
    stale. `#7968`'s own pin does the same thing for the placement table.

    A `CREATE TABLE` is the base; a FORWARD `ALTER TABLE … ADD COLUMN` is
    unioned over it, because append-only history means a landed table can only
    gain a column that way (#2782, the same rule as `refused_props_names`).

    CACHED, AND THE TWO MODES DIFFER ON PURPOSE (#9558 / R10, #4625). This used
    to be deliberately uncached "so a migration edit can never be read stale" —
    correct about the risk, wrong about the price. The price was measured when the
    door called it once per JOURNAL RECORD: every record re-read and
    re-regex-parsed the migration files — FIFTEEN of them at that head, twenty now
    (`record_writer` priced it at "~4 ms of plan materialization"). ⚠️ Both frequencies are true and they are the
    SAME call: one `replay_plan` is one batch, and the door calls it once per plan
    (before the record loop), so the pre-#9558 cost was paid once per BATCH — what
    #9558 removed was the per-RECORD read, and what #4625 removed is the re-read at
    that unchanged frequency. It is now served from
    the process's RESIDENT schema
    (:func:`_resident_entry`) — resolved once, zero filesystem operations per
    call ONCE THAT RESOLUTION READ A COMPLETE TREE — because the deployed image
    bakes those files in. ⚠️ An ABSENT or PARTIALLY-present tree is re-read on
    every consult instead, and that is the self-heal
    `test_an_absent_schema_heals_without_the_refresh_verb` /
    `test_a_partially_present_schema_heals_without_the_refresh_verb` pin: the
    memoised answer is never a short join (:func:`_entry_sql_state`). A caller
    that names
    an EXPLICIT directory keeps exact file-level invalidation: the entry is keyed
    on each migration file's `(name, mtime_ns, size, inode, ctime_ns)`
    (:func:`_migrations_fingerprint`), so an edit, an addition or a removal is a
    cache MISS — the S6 surface's requirement that a cached column map cannot
    diverge from the live schema silently. Refreshing an explicit tree costs one
    stat pass (0.160–0.169 ms of pure `stat`, measured over the FIFTEEN files
    registered at the #9558 head — `RECORD_MIGRATIONS` is twenty at this head, so
    the pass scales with the population; the whole cached call, which also copies
    the map, measures 0.460–0.583 ms at that population)
    versus the read+parse+regex 1.582–1.651 ms it replaces. For the resident
    schema the refresh is a VERB (`_release_schema_cache()`), not a per-batch
    `stat`: #4625 measured that the WRITE PATH paid filesystem work on the serving
    thread (the TTL arm re-reading twenty `.sql` files); the fingerprint/stat pass
    was on that path too and is what the resident entry removes, but ⛔ do not
    attribute the 52.406 s stack to it — that chain never reached it.

    ⚠️ The returned dict is a fresh copy on every call, exactly as before: a
    caller that edits the map it was handed mutates its own copy, never the
    process's. The VALUES are `frozenset`s and are shared — they are immutable,
    so sharing one cannot be observed.
    """
    entry = _schema_entry(migrations_dir)
    cached = entry["parsed"].get("table_columns")
    if cached is not None:
        return dict(cached)
    sql, complete = _entry_sql_state(entry)
    tables = _parse_record_tables(sql)
    for table, added in _parse_added_columns(sql).items():
        if table in tables:
            tables[table] = tables[table] | added
    # …and a forward `ALTER TABLE … [ADD|DROP] COLUMN` is applied in the order
    # the SQL states it (#11827, #2782): a drop SHRINKS the set, and one
    # migration both drops and re-adds the same name — see
    # :func:`_ordered_column_ops`.
    for _position, table, column, kind, _type in _ordered_column_ops(sql):
        if table not in tables:
            continue
        if kind == "add":
            tables[table] = tables[table] | {column}
        else:
            tables[table] = tables[table] - {column}
    missing = [t for t in THE_RECORD_TABLES if t not in tables]
    if missing:
        raise RecordProjectionError(
            "the record schema is not on disk — no CREATE TABLE found for "
            f"{missing}. The record projection targets `#7968`'s migrations, "
            f"read from {_migrations_dir()} (repo checkout) or from "
            f"{PACKAGED_MIGRATIONS} (installed package — a wheel ships the "
            "record's migrations there)."
        )
    # ⛔ THE SAME RULE AS `_entry_sql_state` (#4625 review): `complete` certifies
    # the BYTES THIS CALL PARSED — its own read's flag, or, on a hit, the fact
    # that `entry["sql"]` is assigned ONLY on the complete branch — so a map
    # parsed from a SHORT read is never stored, not even when another thread has
    # since memoised a complete read onto the same entry. ⚠️ Do NOT restate this
    # as "this call's own read": on a hit there is no read here to have a flag.
    # Memoising a short column map is invisible (every record table is
    # present, so the `missing` guard above cannot fire) and it would let the
    # record write a row without the absent migration's columns, which is the
    # row-drop class `#9548` exists to end.
    if complete:
        entry["parsed"]["table_columns"] = tables
    return dict(tables)


#: `WHEN '<label>' THEN '<key property>'` — the pairs of `node_identity`'s
#: GENERATED CASE. Anchored on the column definition below rather than applied to
#: the whole SQL, because other record DDL carries CASE expressions of its own
#: (the procedural VIEWs) and an unanchored scan would read those as contract
#: declarations.
_KEY_PROPERTY_WHEN_RE = re.compile(r"WHEN\s+'(\w+)'\s+THEN\s+'([^']+)'")
_KEY_PROPERTY_ANCHOR_RE = re.compile(
    r"key_property\s+text\s+NOT NULL\s+GENERATED ALWAYS AS\s*\(")


def key_properties(migrations_dir: Path | None = None) -> dict[str, str]:
    """`{label: the property that is the label's canonical key}` — from the DDL.

    Read from `public.node_identity`'s generated CASE, never restated: a store
    that disagrees with the W1 contract is not supposed to be able to write the
    row at all, so the DDL is the contract's one home (`#7955`).

    ⚠️ **The LAST declaration wins.** Migrations are append-only history, so a
    key move arrives as a forward `ALTER TABLE … ADD COLUMN … GENERATED …`
    re-declaring the CASE (`#9881` moved `Object`/`Subject` from `name` to `id`),
    not as an edit of the `CREATE TABLE`. A reader that read only the original
    file would report the PRE-move contract while the live database enforced the
    post-move one — the record would key a node by a property its own `node_key`
    no longer holds. This is the same rule `refused_props_names()` applies to a
    forward refusal, applied to a declaration that can CHANGE rather than only
    grow, which is why it takes the last block instead of a union.
    """
    sql = _read_migrations(migrations_dir)
    blocks: list[str] = []
    for anchor in _KEY_PROPERTY_ANCHOR_RE.finditer(sql):
        start = anchor.end()
        end = sql.find("END", start)
        if end > start:
            blocks.append(sql[start:end])
    found = dict(_KEY_PROPERTY_WHEN_RE.findall(blocks[-1])) if blocks else {}
    missing = [label for _table, (label, _col) in NODE_TABLES.items()
               if label not in found]
    if missing:
        raise RecordProjectionError(
            f"public.node_identity declares no key_property for {missing} — the "
            "cache projection's key contract has no home; re-read the parser "
            f"against {_migrations_dir()}"
        )
    return found


def refused_props_names(migrations_dir: Path | None = None) -> dict[str, frozenset[str]]:
    """`{table: {name refused as a props key}}` — the carve-out, from the SQL.

    These are the names the schema itself refuses: the EP scalars (§17.5) and
    the projection-owned caches. The record must not store them as authority,
    and the projection drops them **by name** rather than relying on the CHECK
    to catch it later.

    Cached on the process's RESIDENT schema, the same entry as
    :func:`table_columns` and with the same invalidation (#9558 / R10, #4625):
    `replay_plan` calls this next to `table_columns` once per batch, so an
    uncached parse here is the other half of the per-batch migration read, and a
    per-call `stat` to revalidate it is one of the filesystem costs #4625 took off
    the serving thread (the one its production stack actually caught was the TTL
    arm's re-read; the `stat` pass is removed for the same reason, not because it
    appears in that stack). The copy-on-return rule is the same too.

    ⛔ AN EMPTY READ IS NOT MEMOISED — the same rule, and the same reason, as
    :func:`_entry_sql_state` (#4625 review): `{}` is not `None`, so a parse of an
    ABSENT schema stored here would satisfy the probe below for the life of the
    process. The reader would then never see an absence→appear transition and
    would answer "no name is refused" forever, which is not a slow path: the
    derived/EP-scalar names stop being dropped BY NAME and the row is instead
    rejected by `chk_*_props_no_derived` — the row-loss class the carve-out at
    :func:`table_columns` exists to prevent.
    ⛔ NOTHING HERE CAN MEMOISE AN ABSENCE, and no reader is the exception: this
    one returns before its memo when the read was not complete (below), and
    `_entry_sql_state` assigns `entry["sql"]` only on its `complete` branch, so
    there is never a stored empty or short SQL for a reader to be certified
    against. The resident `jsonb_columns()` shares that rule through the same
    flag; `_jsonb_columns_for_dir`'s fail-closed raise is the EXPLICIT-directory
    path, not this one (the poison pin at
    `tests/test_4625_schema_reads_off_write_path.py` shows the resident read stays
    silent while the explicit-directory read raises).
    """
    entry = _schema_entry(migrations_dir)
    cached = entry["parsed"].get("refused_props_names")
    if cached is not None:
        return dict(cached)
    sql, complete = _entry_sql_state(entry)
    out: dict[str, frozenset[str]] = {}
    # Bound each table to ITS OWN `CREATE TABLE … );` body (`_TABLE_RE`, the
    # same regex `table_columns` uses). Splitting on the CREATE headers alone
    # would run the LAST table's block to the end of the concatenated SQL, so a
    # later forward `ALTER` (#8263) would be misread as belonging to whichever
    # table happened to be last.
    for table, body in _TABLE_RE.findall(sql):
        if table not in THE_RECORD_TABLES:
            continue
        names: set[str] = set()
        for arr in _DERIVED_CHECK_RE.findall(body):
            names |= {n.strip().strip("'") for n in arr.split(",") if n.strip()}
        out[table] = frozenset(n for n in names if n)
    # Forward migrations re-declare a refusal rather than rewrite the CREATE
    # TABLE (append-only history). Apply them over the parsed tables — the set
    # only ever GROWS, so an ALTER that names fewer keys cannot silently
    # re-open a name an earlier migration closed.
    for table, arr in _ALTER_DERIVED_CHECK_RE.findall(sql):
        if table not in out:
            continue
        extra = frozenset(n.strip().strip("'") for n in arr.split(",") if n.strip())
        out[table] = out[table] | extra
    # ⛔ THE MEMO IS TAKEN ONLY OVER CERTIFIED BYTES — this call's read's flag, or,
    # on a cache hit, SQL that a PREVIOUS COMPLETE read stored — never over a short
    # or absent join (#4625 review, F1). ⚠️ Do NOT restate it as "this call's own
    # read": `replay_plan` calls `table_columns()` and then `refused_props_names()`,
    # so the first plan already reaches this block on the HIT branch, where no read
    # happens (the paragraph below is the long form). `_entry_sql_state` refuses to
    # store an ABSENT or PARTIALLY-PRESENT read, but the answer derived FROM that
    # read would store just as permanently: `cached` at the top is tested with
    # `is not None`, so an
    # empty (or SHORT) map memoised on the unfinished path is returned FOREVER
    # without reading again — the §17.5 carve-out this function IS would be
    # silently disabled for the life of the process (refused names land in the
    # `props` tail, and `chk_*_props_no_derived` then rejects the row), cured only
    # by `_release_schema_cache()`, which has no production caller. Measured at
    # an earlier head: with `_migrations_dir()` pointed at an empty tree,
    # `refused_props_names()` returned `{}` and still returned `{}` after every
    # migration file was copied in, while `table_columns()` healed — it RAISES
    # before its memo, and that asymmetry is what made this invisible.
    # ⛔ `complete` certifies the bytes this call RETURNED: this call's own read's
    # flag, or — on a cache hit — the fact that `entry["sql"]` was stored by a
    # PREVIOUS COMPLETE read (that is `_entry_sql_state`'s memo branch, which
    # answers `True`). ⚠️ Do NOT restate that as "the LOCAL flag, not
    # `entry["sql"] is not None`": on a hit the flag IS that expression, and there
    # is no read here to have a local flag. What makes the hit safe is WHERE THE
    # WRITE IS — `entry["sql"]` is assigned only on `_entry_sql_state`'s `complete`
    # branch, so no ABSENT and no SHORT join is ever stored, and therefore no
    # reader can be certified `True` over one. A schema that is present and
    # genuinely refuses nothing still memoises normally.
    if not complete:
        return dict(out)
    entry["parsed"]["refused_props_names"] = out
    return dict(out)


def snake(prop: str) -> str:
    """camelCase → snake_case, preserving leading underscores.

    The SAME rule `#7968`'s schema↔placement pin uses, and preserving the
    leading underscore matters for the same reason: `_nid`/`_graph_id` are
    replay bookkeeping (DERIVED), while `graph_id` is the record's tenancy
    column — collapsing the underscore would let a DERIVED name look satisfied.
    """
    return re.sub(r"(?<!^)(?=[A-Z])", "_", prop).lower()


#: Journal keys that name the record itself rather than a node property: the
#: `_emit_event` envelope, the snapshot carrier, and the JSONL-only link/batch
#: markers. They are never written as columns and never fall into `props`.
#:
#: ⚠️ Deliberately NARROW. `id`, `name`, `label`, `key`, `op` and `state` are
#: NOT here even though `EntityMutated`/`EntityLinked` treat them as record
#: coordinates: for a `Point` snapshot `label` is a real PRIMARY property
#: (operator label), for `Object`/`Subject` `name` is a PRIMARY column but NOT
#: the key — the key is `id` since #9881 — and for `Event` `id` mirrors
#: `eventId` (#122). Those two dispatch paths read
#: their coordinates directly, so a global drop would silently lose a PRIMARY
#: field from the layer rows — exactly the "record poorer than the history"
#: failure Interface A forbids.
_RECORD_ONLY_KEYS: frozenset[str] = frozenset({
    "type", "ts", "event_id", "initiated_by", "projection_version", "seq",
    # #9078 review: the graph's ONE global skip-set (`projection/entities.py::
    # _META_KEYS`) strips `agent_id` before it reaches a node, so a record that
    # kept it wrote a props key a journal replay never does — and a
    # record-sourced rebuild copies the props tail VERBATIM
    # (`cache_projection._props_from_row`), so the two rebuild paths diverged on
    # every API-door record. ⚠️ `actor_user_id` is DELIBERATELY NOT here: §17.5
    # places it as a PRIMARY record property, so the record stores it even
    # though the cache node does not carry it (the record is the truth; the
    # cache is the projection). `test_record_projection`'s storable-primary leg
    # is what keeps that distinction honest.
    "agent_id",
    # #15707 axis 3: the recording-audit trailer is ENVELOPE metadata, never a
    # node property. `projection/entities.py::_META_KEYS` is its GRAPH half
    # (the `agent_id` precedent directly above), and the record half is here so
    # a record-sourced rebuild cannot materialize a property the journal replay
    # never writes.
    # ⚠️ It is deliberately NOT in `ENVELOPE_KEYS`: that set also filters the
    # DURABLE `public.journal_event.payload`, so adding it there would truncate
    # the record's own event stream — the exact `agent_id` divergence (`#9078`)
    # this comment's paragraph describes.
    "recorded_by",
    "recording_context",
    # #10017 R2: a PLACEMENT declaration, not a derived value.
    # ⛔ This is the RECORD's strip set, and deleting it as "redundant now that
    # the column exists and the schema refuses it" would be a silent data
    # disaster: `_split_properties` checks `column in cols` BEFORE `refused`, so
    # a payload `cache_tier` is written to the COLUMN — the refusal cannot catch
    # it. Without this entry any `PointAdded` could set
    # `cache_tier='record_only'` and hide a real graph point from the cache.
    # The GRAPH half is `projection/entities.py::_META_KEYS` (the `agent_id`
    # precedent — the record strip alone was never sufficient for that key).
    # ⛔ And because this strips it, the tier can NOT be set through an event
    # payload: it is dropped before the insert, so the row lands the DEFAULT
    # `graph` and the turn would be materialised again. It is written as its own
    # column statement instead — `_turn_row_statements` below writes the
    # `TURNS_RECORD_TYPE` carrier's rows with the tier COLUMN set for exactly
    # this reason, and REFUSES a row it cannot place.
    "cache_tier",
    "point", "contains_session", "keep_id", "merge_ids", "corrects",
    # #5097 review P2: the capture path's STUB-COMPLETION discriminator. It
    # selects `_upsert_source`'s write behaviour (suppresses the ON CREATE
    # creator-only defaults and admits the capture replay props), is listed in
    # `_META_KEYS` so it never reaches a `:Source` node, and `create_source` /
    # `_sanitize_props` / MCP refuse it as a caller key. The RECORD layer is the
    # third home and it was missing: a `SourceCreated` snapshot is a
    # `path=None` NodeSnapshot, so the record's flat payload IS the property
    # dict, and the key fell into the `source.props` jsonb tail — which
    # `cache_projection` copies back onto the node verbatim. Same class as the
    # sibling `contains_session` above.
    "_stub_completion",
    # #9710: the record-only COLUMN spelling (and its camelCase alias), the
    # same discriminator under its other name — a payload key must never write
    # the column directly (`_split_properties` would map `stub_completion` into
    # `public.source.stub_completion` because the migration column exists).
    "stub_completion", "stubCompletion",
    # #9451: the sibling discriminator on the same record — "this record's
    # `ingestedAt` is the instant the live write STORED", which selects
    # `_upsert_source`'s ON MATCH behaviour. Same three homes as `_stub_completion`
    # above (`projection/entities.py::_META_KEYS`, `sdk._sanitize_props` /
    # `sdk.create_source`, MCP `_SERVER_MANAGED_PROPS`); the RECORD layer is the
    # fourth, and without it the key would fall into the `source.props` jsonb
    # tail that `cache_projection._props_from_row` copies back onto the node
    # verbatim.
    "_ingestedAtStored", "_skos_inferred",
    # Creating-record embedding identity (a DESCRIPTION of the record, never a
    # node property — the fold's `_POINT_HANDLED` drops them too).
    "embedding_model", "embedding_revision", "embedding_text_hash",
    "embedding_preserved",
    # #11821 P0: the WIDTH the payload's vector text was written at (`f32` /
    # `f64`, `embeddings.JOURNAL_VECTOR_WIDTH_KEY`). A description of the
    # JOURNAL's encoding, in the same class as the identity stamps above: it is
    # not a record column and must not fall into the record's `props` jsonb,
    # where `cache_projection._props_from_row` would copy it back onto the node
    # as a live-only property a rebuild never restores.
    "embedding_width",
    # #17426: a marked `PointPromoted` omits the duplicate vector; the missing
    # `embedding` column leaves an existing row's vector untouched. Never a
    # record column or a props-tail key.
    "embedding_omitted",
    # #10010 review P1: the dedup fold's RECORD flag (a description of the
    # record, never node state — `_POINT_HANDLED` drops it on replay too). It
    # states that this creation-shaped record folded evidence into an EXISTING
    # Point; without the entry it would fall into the record's `props` jsonb and
    # `cache_projection._props_from_row` would copy it back onto the node.
    "evidence_fold",
    # #16224: the connector event's stable Object id (`targetObjectId`) is a
    # replay coordinate the live fold and the record's SQL narrowing READ; it
    # is not Event data. Without this entry the flat payload key falls into the
    # record's `props` jsonb tail, which `cache_projection._props_from_row`
    # copies back onto the node verbatim — a node property the graph fold
    # deliberately keeps off (`projection/entities.py::_META_KEYS`). It is NOT
    # in `ENVELOPE_KEYS`: the durable `journal_event.payload` must keep the key
    # because `_LIFECYCLE_EVENTS_SQL` reads it.
    "targetObjectId",
    # #1843 (Slice 1a): the connector event's SOURCE reference target
    # (`sourceObjectId`) — the same envelope-routing shape as `targetObjectId`
    # above. Without this entry the flat payload key falls into the record's
    # `props` jsonb tail, which `cache_projection._props_from_row` copies back
    # onto the node verbatim (a property the graph fold keeps off via
    # `_EVENT_HANDLED`). Deliberately NOT in `ENVELOPE_KEYS` for the same
    # reason as `targetObjectId`: the durable payload must keep it so journal
    # replay can wire `(Source)-[:references]->(Object)`.
    "sourceObjectId",
    # #8398 / #16575: `aboutLinks` is EventRecorded edge DATA (replayed into
    # relations / cache edges), never Event node content; the graph fold strips
    # it via `_EVENT_HANDLED`, so `public.event.props` must strip it too.
    "aboutLinks",
    # #14691 Wave 2 PR-B: additive `(Source)-[:references]->(Event)` provenance
    # carriers; stripped from node props here and in `entities.py::_META_KEYS`.
    "provenance_source_url",
    "provenance_source_kind",
})

#: #12949: the Point operator's INPUT descriptor is an edge rendering, never a
#: Point node property — the live fold encodes it as IMPL/INPUT edges and
#: `_POINT_HANDLED` skips it, while `_operator_relation_statements` reads it
#: from the raw snapshot into `public.relation` rows. On any OTHER label
#: (`:Object`/`:Subject`/`:Event`/`:Source`) `operator` is an ordinary user
#: property the live fold persists, so the exclusion is label-scoped here and
#: only a `Point` row may drop it.
_LABEL_SCOPED_RECORD_ONLY_KEYS: dict[str, frozenset[str]] = {
    "Point": frozenset({"operator"}),
}


def _record_only_keys_for(label: str) -> frozenset[str]:
    """The record-only strip set for a node of ``label`` (label-scoped #12949)."""
    return _RECORD_ONLY_KEYS | _LABEL_SCOPED_RECORD_ONLY_KEYS.get(
        label, frozenset())


# ════════════════════════════════════════════════════════════════════════════
# Statement emission
# ════════════════════════════════════════════════════════════════════════════


class OutcomeSinkCollisionError(RecordProjectionError):
    """An insert-only outcome Event collided with an existing public.event row."""


@dataclass(frozen=True)
class Statement:
    """One parameterized SQL statement plus its parameters."""

    sql: str
    params: tuple[Any, ...]
    #: Aligned with ``params``: when this tuple is NON-EMPTY it has exactly one
    #: entry per parameter, and ``param_columns[i]`` is the record COLUMN the
    #: i-th parameter is bound to. An EMPTY tuple means the statement carries NO
    #: attribution (the journal row, the relation/direct-edge/narrative builders)
    #: — a declared gap, not a claim of alignment: nothing here could name those
    #: parameters, and inventing `""` placeholders would make the map look total
    #: while still naming nothing. Exists for ATTRIBUTION, not execution.
    #: ⚠️ WHY IT EXISTS AT ALL: when Postgres refuses a parameter it names the
    #: offending VALUE's position in the statement text (`...  'event', 'arm b
    #: content', 'live', 'err4032 r...`) and never the column, so a failure log
    #: built from the driver's message alone cannot say WHICH column disagreed
    #: with the graph. #9548 lost 302 rows to exactly that silence: every one was
    #: reported as `InvalidTextRepresentation` and nothing else.
    #: ⚠️ `None` is ACCEPTED here at RUNTIME and normalized to `()` in
    #: :meth:`__post_init__`. It is not a third spelling this module invented: on
    #: `main` the third positional field WAS `columns`, so
    #: `Statement(sql, params, None)` — a real in-tree call shape,
    #: `tests/test_record_searchkeys_10620.py::
    #: test_an_unattributed_update_names_every_set_column` — lands in THIS field
    #: after the fold put `param_columns` third (#9956). `None` and `()` mean the
    #: same thing here ("declines to state the pairing"), so the normalization is
    #: faithful rather than a repair — but leaving `None` in the field made the
    #: REPORTER a trap (#10726 review P3): `value_types()` iterated it and raised
    #: `TypeError` from inside the report, replacing the driver's real cause with
    #: a traceback from the diagnostic. Do not delete the normalization while an
    #: in-tree caller spells this field `None`.
    param_columns: tuple[str, ...] = ()

    #: The columns this statement writes, in `params` order — or ``None`` when
    #: they cannot be paired off positionally. The upsert's key may be a
    #: database-computed :class:`_SqlExpr` (#9956): a scalar subquery carrying its
    #: OWN parameter inside the `VALUES` list, which keeps the COUNT equal while
    #: shifting every later pairing by one. A builder that knows this therefore
    #: declines to state the pairing (#10620, `_statement_attribution`), and a
    #: failure line names the columns without inventing their values.
    columns: tuple[str, ...] | None = None

    #: Adaptive split metadata for a `TurnsRecorded` `public.point` batch
    #: (#17162). Excluded from equality/repr so the plan contract stays the
    #: SQL + params pair; only `replay(..., adaptive_turn_batches=True)` reads it.
    adaptive: _AdaptiveTurnPointBatch | None = field(
        default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        """Normalize `param_columns=None` to `()` — see that field's note.

        Frozen, so this is `object.__setattr__`: the coercion is the whole point
        (every reader, present and future, then sees a tuple), and it is done
        HERE rather than at each read site so a new reader cannot reintroduce
        the trap by iterating the field directly.
        """
        if self.param_columns is None:
            object.__setattr__(self, "param_columns", ())

    def render(self) -> str:
        """A readable one-liner for logs and hover-less debugging."""
        return f"{self.sql} -- {self.params!r}"

    def value_types(self) -> str:
        """`column=python_type[→jsonb(shape)]` for every parameter it binds.

        Two halves, and the SECOND is the one built for #9548. The Python type
        alone stopped being diagnostic the moment this fix landed: a `str` bound
        to a `jsonb` column IS the correct shape now (the column takes a JSON
        scalar), so an un-suffixed `column=str` reads identically for a good
        binding and for the defect it was added for. So a `jsonb`-column `str`
        parameter also reports whether it IS a JSON document: `→jsonb` when it
        parses, `→jsonb(NOT a JSON document)` when it does not. Never raises: a
        schema that cannot be read must not replace the driver's cause with its
        own.

        ⚠️ THE COLUMN THESE SHAPES ARE ILLUSTRATED ON IS `payload`, NOT
        `search_keys` (#10726 review P3). `public.point.search_keys` — the
        column #9548 was filed against — is `text` since #10620's
        `20261102000002_record_point_search_keys_text.sql`, so it can no longer
        produce either `→jsonb` suffix and an un-suffixed `search_keys=str`
        there is now the CORRECT answer rather than a map miss. `payload` is
        still declared `jsonb`, so all three shapes remain reachable on it —
        which is why the pin below builds its hand-made `Statement` on
        `payload` for the same reason.

        ⛔ WHAT THE THREE SHAPES MEAN, and the one that carries a MAP miss
        (#10692 review P2 — the earlier version of this docstring sold
        `→jsonb(NOT a JSON document)` as "exactly the pre-fix binding, visible
        in the log line", which overstated it):

          * `payload=str→jsonb` — the good binding: a `str` the map says is a
            `jsonb` column, and whose value parses as a JSON document.
          * `payload=str` — **NO `→jsonb` suffix at all**. This is the one a
            stale/partial `jsonb_columns()` map produces, and it is the miss
            the encoder cannot see either (the encoder reads the SAME map), so
            the ABSENCE of the suffix is the signal: the parameter was bound to
            a column this module does not believe is `jsonb`, i.e. it went to
            the driver VERBATIM. Read it that way — an un-suffixed string
            parameter on a column the migrations declare `jsonb` is the #9548
            condition, not a clean binding.
          * `payload=str→jsonb(NOT a JSON document)` — a `str` bound to a
            column the map DOES call `jsonb` whose value is not JSON. ⚠️
            DEFENSIVE ONLY: no statement builder in this module can produce it
            today, because `_jsonb_or_scalar` `json.dumps`-es every `str` bound
            to a `jsonb` column before it becomes a parameter, and the only
            other `str` parameters here (`org_id`, `graph_id`, `node_key`, `id`,
            `url`) are not `jsonb` columns. It stays because it is the read-out
            for the shape #9548 shipped — a caller that builds a `Statement`
            OUTSIDE these builders (a repair script, a hand-written backfill)
            gets the shape named rather than an opaque `str` — and it is PINNED
            as that by `tests/test_9548_record_search_keys_shape.py::
            test_the_pre_fix_binding_shape_is_still_readable_when_built_by_hand`
            (a hand-built `Statement`, labelled defensive-only), so this is a
            tested branch rather than claimed coverage.
        """
        try:
            jsonb = jsonb_columns()
        except Exception:
            jsonb = frozenset()
        pairs: list[str] = []
        seen: set[int] = set()
        # No guard here on purpose: `param_columns` is normalized to a tuple in
        # `__post_init__`, so a guard at this site would be unreachable code —
        # and a branch nothing can reach is coverage that is not there, this
        # method's own subject (#10692 review P2). The field is the place to fix
        # it, and `test_a_none_pairing_cannot_make_the_reporter_raise` pins it.
        for index, name in enumerate(self.param_columns):
            if not name or index in seen or index >= len(self.params):
                continue
            seen.add(index)
            value = self.params[index]
            declared = ""
            if name in jsonb:
                declared = "→jsonb"
                if isinstance(value, str):
                    try:
                        json.loads(value)
                    except (TypeError, ValueError):
                        declared = "→jsonb(NOT a JSON document)"
            pairs.append(f"{name}={type(value).__name__}{declared}")
        return ", ".join(pairs)

    def attribution(self) -> str:
        """The failing statement, as much of it as a log line may carry."""
        types = self.value_types()
        columns = f" columns[{types}]" if types else ""
        return f"statement {self.sql[:120]!r}{columns}"


@dataclass(frozen=True)
class _SqlExpr:
    """A value the DATABASE computes, in place of a literal parameter.

    A plan statement normally binds one `%s` per parameter. Some values cannot
    be decided when the plan is built because they are a function of the record
    the plan is being applied ON TOP OF — the key of a URL-variant `:Source` row
    is the name of whichever row already holds that canonical identity, and that
    only the store can answer (#9956, ``_source_address``).

    ``sql`` is a self-contained fragment (here: a scalar subquery) whose own
    placeholders are ``params``; the statement builders interleave it in place
    of the `%s` they would otherwise emit. Executed inside the caller's
    transaction, AFTER ``replay``'s tenant prologue, so it reads exactly what the
    plan is about to write against — and it sees rows written by EARLIER
    statements of the same replay, which is what makes journal order the fold's
    order.

    ``_render_value`` is the ONLY reader: a builder that stringified an
    `_SqlExpr` instead would emit a dataclass repr into SQL.
    """

    sql: str
    params: tuple[Any, ...] = ()


def _render_value(value: Any) -> tuple[str, tuple[Any, ...]]:
    """`(placeholder, params)` for a literal OR a database-computed value."""
    if isinstance(value, _SqlExpr):
        return value.sql, value.params
    return "%s", (value,)


def _jsonb_or_scalar(column: str, value: Any) -> Any:
    """`jsonb` columns take serialized JSON; everything else passes through.

    The caller supplies the value; this module does not coerce, because a
    journal carrying a string where the record's column is `boolean` is a
    journal/record disagreement and coercing it here would hide it.

    ⛔ A `jsonb` COLUMN IS A DOCUMENT CONTAINER, NOT A LIST (#9548). A bare
    string bound to it is a JSON *scalar* — `search_keys` WAS the case: the graph
    stores it SPACE-JOINED (`flatten_search_keys_prop`, because FalkorDB's
    Point FULLTEXT index cannot match an array-valued property, #5482) and the
    journal carries the node's own value. Passing that string through unencoded
    made Postgres read it as raw JSON TEXT and refuse EVERY such record with
    `22P02` ("invalid input syntax for type json"); the seam counted one
    `write_failed` and dropped the row. 302 drops were measured live at #9548.
    ⚠️ That column is `text` since #10620 (`20261102000002_record_point_search_
    keys_text.sql`), so THIS function now passes that one string through
    untouched — the rule below still governs every column that IS `jsonb`, and
    a live column added back to `jsonb_columns()` gets encoded.

    ⚠️ `json.dumps` — not "store the array instead". The record is a CACHE OF
    THE GRAPH (`cache_projection.node_from_row` reads this column straight back
    onto the node), so the column must hold what a rebuild can materialize
    without a repair pass: a JSON ARRAY reads back as a Python `list`, which is
    the array-valued `search_keys` the FTS index cannot match — the breakage
    moves from writes to reads (#10203/#5444 exist only to repair graphs that
    carry one). A JSON STRING reads back as the graph's own flat `str`.

    Which columns are `jsonb` is READ FROM THE MIGRATIONS (`jsonb_columns`),
    never restated here: a hand-copied type list is a second declaration of the
    schema, and the second declaration is the one that goes stale.
    """
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    if isinstance(value, str) and column in jsonb_columns():
        return json.dumps(value)
    return value


#: The record's own bookkeeping columns — supplied by the projection, never by
#: a journal payload. A payload property whose `snake()` form collides with one
#: of these must land in the `props` tail: routing it to the column either
#: emitted that column TWICE (`INSERT … (…, props, props)` — Postgres refuses
#: `column "props" specified more than once`) or silently rewrote the row's
#: identity (`node_key` via a `NodePatch`). `props` is itself the open-set tail,
#: so a node property literally named `props` nests inside it, preserving the
#: graph's property instead of dropping it.
_BOOKKEEPING_COLUMNS: frozenset[str] = frozenset({
    "org_id", "graph_id", "props",
    "node_label", "node_key",
    "rel_type", "src_label", "src_key", "tgt_label", "tgt_key", "idx",
})

#: Columns POSTGRES computes, so a payload naming one contributes NOTHING.
#:
#: `#11642` added the first ones: `embedding_vec` on `point`/`source`/`event` is
#: `GENERATED ALWAYS AS (record_embedding_vector(embedding)) STORED` — the
#: ANN-indexed projection of the payload's `embedding`. Three separate reasons
#: it must never be bound, and only the FIRST is enforced by the database:
#:
#:   1. Postgres refuses it outright (`column "embedding_vec" can only be
#:      updated to DEFAULT` — measured), so binding it turns a record write into
#:      a raise;
#:   2. binding it would also make it possible for the column to disagree with
#:      `embedding`, which is the whole reason it is generated rather than a
#:      trigger-maintained second writer;
#:   3. the value the projection holds is a JSON list, and the driver adapts a
#:      Python list to a Postgres ARRAY — so even a hypothetical non-generated
#:      `vector` column would fail the bind with a type error rather than
#:      storing a vector.
#:
#: A payload naming one is DROPPED (like the DERIVED carve-out), not pushed into
#: the `props` tail: the tail is the graph's open property set, and a generated
#: column is not a node property — nothing produces one, and a copy in the tail
#: would be a value the graph does not carry.
GENERATED_COLUMNS: frozenset[str] = frozenset({
    # The legacy SKOS bridge computes provenance in PostgreSQL. Keep these
    # flags out of journal bindings and out of reconstructed cache properties.
    "_skos_kind_auto", "_skos_genre_auto",
    "embedding_vec",
    # DB-trigger-maintained FTS projection (`20261223030000`): never bound by
    # Python journal replay and never reconstructed into cache properties.
    "search_tsv",
})

#: DERIVED names that now HAVE a column, and may still never be carried by a
#: payload — the record's own derivation writes them (#13220).
#:
#: This is the half of §17.5 the 2026-11-17 owner ruling did NOT spend, and it
#: needs its own declaration because the two rules now overlap: `embedding` on
#: `object`/`subject` is a DERIVED value (recomputed from the carried `name`, §2.4)
#: that the ruling requires INDEXED in Postgres, so the column exists — but if the
#: ordinary payload path could write it, a journal line could land an arbitrary
#: vector as record AUTHORITY, which is the thing the carve-out exists to prevent.
#: The graph fold makes the same choice for the same reason: `_upsert_object` /
#: `_upsert_subject` call `encode_for_row(name)` and IGNORE a carried `embedding`.
#:
#: ⇒ a payload naming one is DROPPED (the DERIVED carve-out's mutation), and the
#: only writer is the `derived` argument :func:`_declared_mutations` binds straight
#: into `col_values`. `tests/test_record_projection.py::test_no_derived_or_
#: volatile_property_is_ever_stored` is the capstone that demanded this: without
#: it the column alone made a carried `embedding` storable as authority.
#:
#: ⚠️ `event`/`source` are NOT here, and that is not an oversight — but this is
#: TWO different reasons, and stating one for both was false for the second
#: (review of #13265 P3, verified in the fold):
#:
#:   * **`event`** — a PRIMARY property the journal DOES carry (`#5004`'s stamp,
#:     a caller's vector through `add_event(**extra)`) and `_upsert_event`
#:     HONOURS it (`embedding = inner.get("embedding")`), so refusing it here
#:     would make the record poorer than the history (Interface A's failure).
#:     `derived_embedding_columns` closes the other side: `EventRecorded` derives
#:     NOTHING when the record already carries a vector, so the two routes cannot
#:     disagree.
#:   * **`source`** — the same NAME, a different property, and the reason it is
#:     not here is NOT "the record never derives one" any more: since `#13418`
#:     `derived_embedding_columns` derives a vector for `SourceCreated` too — from
#:     `_searchText`, the ONE text the record row is known to hold (it is the key
#:     the split binds `_search_text` from; a title-only record states no text and
#:     derives nothing) — and for `DocumentCreated` (from `_build_search_text`,
#:     `#13412`). It stays out of this table for TWO narrower reasons:
#:     * `SourceCreated` HONOURS a carried vector (like `event`):
#:       `_SOURCE_EXTRA_PROPS` (`projection/entities.py`) declares `embedding` a
#:       caller passthrough, so the caller's vector is the node's own and the
#:       record must not recompute over it — the derivation already skips that
#:       case, so refusing the name here would make the record POORER than the
#:       history (Interface A's failure);
#:     * a carried `source.embedding` therefore stays a legal payload value,
#:       which is what `#3018`/`#5004` require of a caller-supplied vector.
#:     ⚠️ CONSEQUENCE, stated because nothing pins it: for a `DocumentCreated`
#:     record the derived binding runs AFTER the split (`col_values[column] =
#:     value` in `_declared_mutations`), so a CARRIED `source.embedding` is
#:     OVERWRITTEN by the derived vector on the derived route — the value the
#:     graph holds, so that route is the parity-correct one — while a replay that
#:     passes NO `derived` (today: `tools/record_runner.py`) keeps the carried
#:     value: one journal line, two different `public.source.embedding` values
#:     depending on route. Deriving is the right side to be on; making the
#:     no-derived route agree is the `record_runner` half of the follow-up the
#:     migration header names.
DERIVED_COLUMNS: dict[str, frozenset[str]] = {
    "object": frozenset({"embedding"}),
    "subject": frozenset({"embedding"}),
}


# ── #13207: the point baseline TRIPLE, normalized ATOMICALLY ──────────────────
#
# `public.point` carries TWO paired CHECKs, and the producer used to satisfy
# neither:
#
#   chk_point_baseline_author_set  CHECK (baseline_source IS NULL
#                                        OR baseline_source = 'set-by-author')
#   chk_point_baseline_complete    CHECK ((baseline_source IS NULL)
#                                              = (baseline_alpha IS NULL)
#                                          AND (baseline_source IS NULL)
#                                              = (baseline_beta IS NULL))
#
# The narrowed exception is DELIBERATE (#7955 correction to §17.5; the
# migration header and `docs/epics/2026-10-10-7879-postgres-record/03-schema.md`
# §3.1 both state it): `baseline_source='set-by-author'` with the
# `(baseline_alpha, baseline_beta)` it names is a NON-RECONSTRUCTIBLE input and
# therefore PRIMARY, while `system-default` / `inherited-from-source` are
# RECOMPUTABLE — the same class as `ep_alpha`/`ep_beta`/`baseline_set` — and are
# storable nowhere. This module must NOT widen either CHECK; it must stop
# emitting a shape they refuse.
#
# The three keys are ONE value: a source with no pair breaks the completeness
# CHECK, a pair with no source breaks it in the other direction, and a
# recomputable token breaks the author-set CHECK. So the split's per-key loop is
# the wrong grain — a lone `baseline_alpha` would be written while its siblings
# were dropped. `_normalize_point_baseline` decides the triple ONCE, before the
# loop, and either binds all three or none.
#
# WHY OMIT RATHER THAN RAISE (#11783 / #14746): a malformed or incomplete
# triple is one node's defect, and raising would roll back the WHOLE batch —
# the `record_runner` `REFUSED … ROLLED BACK` shape that costs every unrelated
# record in the batch. So the rule is "store what can be stored, declare what
# could not": WARN, omit the triple, land the rest of the row.
#
# ⛔ ALL THREE ARE OMITTED TOGETHER, never partially. On an UPSERT the absent
# columns are simply not in the `SET` list, so an existing author-set row keeps
# the prior it already holds instead of being half-cleared. On a PATCH the same
# absence means "do not touch", which is the same rule from the other side.

#: The ONE `baseline_source` token the record can hold (§3.1's narrowed
#: exception). Anything else in this column is a CHECK violation by definition.
_AUTHOR_BASELINE_SOURCE = "set-by-author"

#: Tokens the record RECOMPUTES — never authority, never storable
#: (`DERIVED_COLUMNS`' rule, spelled for the column that used to carry them).
_RECOMPUTABLE_BASELINE_SOURCES = frozenset({
    "system-default",
    "inherited-from-source",
})

#: The three columns that are ONE atomic triple (#13207).
_BASELINE_TRIPLE_COLUMNS = frozenset({
    "baseline_source", "baseline_alpha", "baseline_beta",
})


def _baseline_number(value: Any) -> float | None:
    """A Beta operand the `double precision` column holds EXACTLY, else None.

    A Boolean is not a count (`True` is `1` to `float()` and would silently
    become a prior — the #11702 cycle-21 refusal), a string is a parse rather
    than a number, and NaN/±inf are storable-but-unreadable: every reader then
    reports the prior ABSENT while the row claims one. All four are `None` here
    so the caller's warning names the triple instead of the store raising.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):  # pragma: no cover — guarded above
        return None
    return number if math.isfinite(number) else None


def _normalize_point_baseline(props: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``props`` with the `public.point` baseline triple made ATOMIC.

    Three outcomes, and no fourth:

      * **`set-by-author` with a usable pair** → all three keys bound, the pair
        as `float`. The pair is read from `baseline_alpha`/`baseline_beta` and
        falls back to the FalkorDB-shaped `ep_alpha`/`ep_beta` — the spelling
        every journal written before this fix carries (the producer wrote the
        author's prior under the names the record REFUSES). That fallback is
        what lets a historical journal be replayed: without it, every point
        ever created with a `credibility` would still be omitted, and a backfill
        could never land those rows.
      * **a recomputable token** (`system-default`, `inherited-from-source`) →
        the triple is bound as ``(None, None, None)`` and NO warning is logged.
        These are the normal, expected tokens on most points (every decide part
        is born `system-default`), so warning here would bury the genuine
        defects in a per-point wall of noise. ⛔ The explicit NULLs are
        load-bearing, not tidiness: an OMITTED column is one an `UPDATE` /
        `ON CONFLICT DO UPDATE` never touches, so a snapshot that carried the
        token would leave a stale author triple in the record for ever and a
        record-sourced rebuild would hydrate the author's discarded prior back
        onto the graph — all-NULL is a legal row under both CHECKs.
        ⛔ **SCOPE OF THAT GUARD:** the cleared arm fires when a payload carries
        the recomputable token, and since #13207 the producer that moves an
        author-set point to `inherited-from-source` DOES journal it —
        `_apply_source_inheritance` calls `_set_point_baseline`, which appends a
        `PointRevised` carrying the statement's outcome (token + pair cleared),
        so this normalisation CLEARS the row on the transition instead of
        leaving a stale triple for a record-sourced rebuild to hydrate back.
        (`ep_alpha`/`ep_beta`/`baseline_set` stay in `_POINT_DENY` and no record
        carries them; that residual is the writer's, not this normalisation's.)
      * **anything else** — a missing/unknown source, an orphaned pair, a
        non-finite or non-numeric operand, an incomplete author-set triple →
        the triple is OMITTED (not cleared) and ONE warning names what was in
        hand. Omitting keeps whatever the row already holds: a malformed
        payload is a payload defect, and clearing a good prior because a
        snapshot arrived mangled would lose the author's input.

    The key spelling is normalized through :func:`snake` so `baselineAlpha` and
    `baseline_alpha` are the same column, exactly as `_split_properties`
    resolves them. ⛔ COLLISION PRECEDENCE IS CANONICAL-FIRST AND ORDER-STABLE:
    when a payload carries two spellings of one column the snake spelling wins,
    and within one spelling the FIRST key in the payload wins (dict insertion =
    the journal line's own key order). Iterating a SET here made the winner
    Python's string-hash order, so one journal line replayed to different rows
    under different `PYTHONHASHSEED` values — a broken record fidelity no reader
    could reproduce.
    """
    carried = {k for k in props if snake(k) in _BASELINE_TRIPLE_COLUMNS}
    if not carried:
        return dict(props)
    # ORDER-STABLE precedence, never set iteration (see the docstring): the
    # canonical spelling is consulted first, then the payload's own key order.
    by_column: dict[str, Any] = {}
    for canonical in ("baseline_source", "baseline_alpha", "baseline_beta"):
        if canonical in props:
            by_column[canonical] = props[canonical]
    for key, value in props.items():
        if key in carried and snake(key) not in by_column:
            by_column[snake(key)] = value
    remainder = {k: v for k, v in props.items() if k not in carried}
    source = by_column.get("baseline_source")
    # ⛔ `isinstance(source, str)` IS LOAD-BEARING, not defensive typing: a
    # non-STR token (a list, a dict, a number) would make the set-membership
    # test below raise `TypeError: unhashable type` out of the SPECIFIC
    # `RecordProjectionError` taxonomy, and an uncaught TypeError refuses the
    # WHOLE batch — the `REFUSED … ROLLED BACK` class this function exists to
    # end (#11783/#14746). `EventAPI.add_point` journals caller `fields`
    # verbatim (it never reaches `_sanitize_props`), so a list-valued token is
    # reachable from a hand-authored journal replay. A non-str token is an
    # UNKNOWN source and takes the warn-and-omit arm below, like any other.
    if isinstance(source, str) and source in _RECOMPUTABLE_BASELINE_SOURCES:
        # ⛔ CANONICAL ORDER, never the frozenset: `_BASELINE_TRIPLE_COLUMNS`
        # is a SET, and iterating it here made the emitted column order depend
        # on Python's string-hash seed (measured: three distinct orders across
        # `PYTHONHASHSEED=0..5` for one `system-default` payload). The values
        # are identical, but the ordered SQL text `_upsert_statement` builds
        # varies per process, which flakes any statement-digest comparison —
        # and this is the MOST COMMON shape (every decide part is born
        # `system-default`).
        cleared = dict(remainder)
        for column in ("baseline_source", "baseline_alpha", "baseline_beta"):
            cleared[column] = None
        return cleared
    alpha = _baseline_number(by_column.get("baseline_alpha"))
    beta = _baseline_number(by_column.get("baseline_beta"))
    if source == _AUTHOR_BASELINE_SOURCE:
        # ⛔ BOTH OR NEITHER, never per-operand, and gated on PRESENCE rather
        # than on resolution: the fallback exists for a HISTORICAL journal, where
        # the producer wrote the prior ONLY under the graph's `ep_*` spelling and
        # no canonical column is present. Two ways to get it wrong, both
        # measured: a per-operand fallback assembles a pair the graph never held
        # (`{baseline_alpha: 1.1, ep_beta: 9.9}` binds `(1.1, 9.9)`, and
        # `{baseline_alpha: 1.1, baseline_beta: NaN, ep_beta: 7.0}` binds
        # `(1.1, 7.0)`), and a RESOLUTION test falls back when the canonical pair
        # is present but unusable (`{baseline_alpha: NaN, baseline_beta: NaN,
        # ep_alpha: 1.1, ep_beta: 1.0}` bound `(1.1, 1.0)` — a DERIVED value in
        # the PRIMARY column, in the shape arm 3 promises to omit). Either way a
        # rebuild is handed a prior the live graph never used (§17.5). A
        # half-canonical or canonical-but-unusable triple is an incomplete
        # author-set triple and takes the warn-and-omit arm below.
        if "baseline_alpha" not in by_column and "baseline_beta" not in by_column:
            alpha = _baseline_number(props.get("ep_alpha"))
            beta = _baseline_number(props.get("ep_beta"))
        if alpha is not None and beta is not None:
            out = dict(remainder)
            out["baseline_source"] = _AUTHOR_BASELINE_SOURCE
            out["baseline_alpha"] = alpha
            out["baseline_beta"] = beta
            return out
        _LOGGER.warning(
            "record projection: omitting an INCOMPLETE author-set baseline "
            "(%r with alpha=%r beta=%r) — `chk_point_baseline_complete` "
            "requires the pair, so the row lands WITHOUT a prior rather than "
            "taking the batch down (#13207, #11783)",
            source, by_column.get("baseline_alpha"),
            by_column.get("baseline_beta"))
        return remainder
    if any(by_column.get(column) is not None
           for column in _BASELINE_TRIPLE_COLUMNS):
        _LOGGER.warning(
            "record projection: omitting a baseline triple the record cannot "
            "hold — baseline_source=%r (the column accepts only %r) with "
            "alpha=%r beta=%r. A lone pair is stored nowhere either: "
            "`chk_point_baseline_complete` pairs the columns (#13207)",
            source, _AUTHOR_BASELINE_SOURCE, by_column.get("baseline_alpha"),
            by_column.get("baseline_beta"))
    return remainder


_POINT_ADDRESSES = ("source_turn_id", "span_start", "span_end")


def _point_address(value: Any) -> Any:
    """Recover integer evidence addresses from TEXT, preserving opaque ids."""
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 19:
        number = int(value)
        # Graph integers are signed 64-bit. Do not turn an opaque id into
        # an unwritable value or collapse a zero-padded identifier.
        if number < 2**63 and str(number) == value:
            return number
    return value


# #9202: a numeric epoch names an instant, the same digits supplied as a
# string do not. Preserve the original numeric type beside a TEXT window
# column (including bool as in validity._names_an_instant). Rows without
# that evidence remain text.
_POINT_BOUNDS = {"valid_from": "validFrom", "valid_to": "validTo", "expired_at": "expiredAt"}

# #16311: the Point TEXT columns whose values may be a JSON-serialized LIST
# (`extractedFrom` is `str | list[str]`, `sourceVersionTransit` is a list of
# pairs). The type evidence rides beside the column in the `props` jsonb tail,
# so the reader decodes ONLY what this writer encoded: a literal source name
# shaped like JSON stays a string, and legacy unmarked rows stay text.
_POINT_JSON_ARRAY_MARKERS = {
    "extracted_from": "_recordJsonList_extractedFrom",
    "source_version_transit": "_recordJsonList_sourceVersionTransit",
}
_POINT_JSON_ARRAY_MARKER_PROPS = frozenset(_POINT_JSON_ARRAY_MARKERS.values())


def _point_json_array(value: Any, evidence: Any) -> Any:
    """Decode a JSON-encoded LIST only when the writer marked the column."""
    if evidence is True and isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            return value
        if isinstance(decoded, list):
            return decoded
    return value


def _point_bound(value: Any, original: Any) -> Any:
    """Restore the input type only when the authoritative column agrees."""
    if isinstance(original, bool) and value == str(original).lower():
        return original
    if type(original) in (int, float) and isinstance(value, str):
        from decimal import Decimal, InvalidOperation

        try:
            if Decimal(value) == Decimal(str(original)):
                return original
        except InvalidOperation:
            pass
    return value


def _merged_props(table: str, base: str, columns: Mapping, tail: Mapping) -> str:
    """Replacing or clearing a window field also replaces its old type evidence."""
    if table != "point":
        return base
    stale = [prop for column, prop in _POINT_BOUNDS.items() if column in columns and prop not in tail]
    stale.extend(marker for column, marker in _POINT_JSON_ARRAY_MARKERS.items()
                 if column in columns and marker not in tail)
    # PointInvalidated/Superseded and PointRevised spell these differently.
    for name in ("validFromPrecision", "validToPrecision"):
        if name in tail:
            stale.append(snake(name))
        elif snake(name) in tail:
            stale.append(name)
    # PostgreSQL binds subtraction more tightly than JSONB concatenation.
    return f"({base})" + "".join(f" - '{key}'" for key in stale) if stale else base


_PERSISTABLE_MAX_DEPTH = 32


def _point_semantics_storable(value: Any, *, allow_list: bool, _depth: int = 0) -> bool:
    """True when FalkorDB stores a Point ``semantics`` value verbatim."""
    if isinstance(value, bool):
        return True
    if isinstance(value, int):
        return -(1 << 63) <= value <= (1 << 63) - 1
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, str):
        if "\x00" in value:
            return False
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True
    if allow_list and _depth < _PERSISTABLE_MAX_DEPTH and isinstance(value, (list, tuple)):
        return all(
            item is not None and _point_semantics_storable(item, allow_list=True, _depth=_depth + 1)
            for item in value
        )
    return False


def _normalize_annotator_dim(value: Any) -> tuple[bool, float | None]:
    """Validate and normalize a value for `public.point.annotator_*` (`double precision`).

    Accepts ``None`` (SQL NULL clear) or a finite non-boolean numeric value
    (matching ``_baseline_number``), returning ``(True, float_or_none)``.
    Rejects booleans, strings, lists/tuples, mappings, non-finite floats, and
    overflowing integers so one malformed dimension is omitted instead of
    raising PostgreSQL SQLSTATE 22P02/42804 or discarding valid siblings.
    """
    if value is None:
        return True, None
    number = _baseline_number(value)
    if number is None:
        return False, None
    return True, number


def _split_properties(
    table: str,
    props: Mapping[str, Any],
    *,
    columns: Mapping[str, frozenset[str]],
    refused: Mapping[str, frozenset[str]],
    drop: frozenset[str] = frozenset(),
    patch: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split a journal property dict into `(columns, props_tail)`.

    Three destinations, and no fourth:
      * a property with a column is written to that column — UNLESS the
        column is the record's own bookkeeping (`_BOOKKEEPING_COLUMNS`) or a
        declared `DERIVED_COLUMNS` name for this table, neither of which a
        payload may ever write. ⛔ THE SECOND EXCEPTION IS THE ONE TO READ
        FIRST (#13220): once `object`/`subject` gained an `embedding` COLUMN,
        a carried `embedding` is met by the `DERIVED_COLUMNS` arm BELOW and
        `continue`s — it is DROPPED, never resolved to the column, because the
        record's own derivation is that column's only writer (see
        `mutations_for`'s `derived` paragraph, which bypasses the split for
        exactly that reason). The carve-out is stated in the migration's
        `⛔ AND THE ORDERING IS THE OTHER WAY ROUND` block too;
      * a property the schema refuses as a props key is **dropped** (it is
        DERIVED/VOLATILE — recomputed from the structure, never authority);
      * everything else lands in the declared `props` tail.

    An explicit ``drop`` set carries the RECORD-ONLY keys — journal keys that
    describe the record rather than the node (`previousContentHash`,
    `previousValidTo`, a snapshot's identity keys).

    ``patch`` says the statement this split is FOR is a PATCH (`UPDATE … SET
    col = %s`), not a create-or-update upsert. It reaches exactly one rule — a
    Mapping-valued ``_POINT_FLATTEN_COLUMNS`` key, whose two graph doors differ
    and whose record half must match the door it shares a record type with
    (#11783, measured: see `_record_column_value`). ⛔ WHICH RECORDS IT CAN
    REACH: `patch=True` is passed by the whole `NodePatch` feed and by the
    `EntityMutated` patch arm, so EIGHT record types reach it — `PointRevised`,
    `EntityMutated`, `OperatorAnnotated`, `BatchIdStamped`, `PointRetracted`,
    `PointSuperseded`, `PointInvalidated`, `ObjectSuperseded`. Only TWO can
    carry a MAPPING-valued flatten key: `PointRevised` (`from_payload=None`,
    so the caller's props ride verbatim) and `EntityMutated` (the whole
    applied `state` map). `OperatorAnnotated` is allowlisted to the four
    canonical annotator dims (`from_payload`), matching graph replay; the
    other five declare their keys (`from_payload` / `renames` /
    `literals`) and none of them is a flatten column.
    """
    if table == "point":
        # A payload may never forge the list-type evidence; the writer owns it.
        if any(k in props for k in _POINT_JSON_ARRAY_MARKER_PROPS):
            props = {k: v for k, v in props.items()
                     if k not in _POINT_JSON_ARRAY_MARKER_PROPS}
        # #13207 — the baseline triple is ONE value, so it is decided BEFORE the
        # per-key loop. Splitting it per key would write a lone `baseline_alpha`
        # beside a dropped `baseline_source` and violate
        # `chk_point_baseline_complete` / `chk_point_baseline_author_set`.
        props = _normalize_point_baseline(props)
        if "semantics" in props:
            _sem_v = props["semantics"]
            if not patch:
                if _sem_v is None or not _point_semantics_storable(_sem_v, allow_list=False):
                    props = {k: v for k, v in props.items() if k != "semantics"}
            else:
                if _sem_v is None or not _point_semantics_storable(_sem_v, allow_list=True):
                    props = {**props, "semantics": None}
    cols = columns[table]
    # Resolve aliases before snake() collapses them into the same column.
    # Leave the journal and any properties without a typed column untouched.
    if table in _LEGACY_KIND_COLUMN_BY_TABLE:
        from tortoise.skos_kind_resolver import _normalize_type_ids, normalize_kind_aliases

        normalized = dict(props)
        normalize_kind_aliases(normalized)
        if "kind_concept_id" in cols:
            _normalize_type_ids(
                normalized,
                axes=("kind", "genre") if "genre_concept_id" in cols else ("kind",),
            )
        props = normalized
    refused_here = refused.get(table, frozenset())
    # ⚠️ PER-TABLE, because §17.5 places `actor_user_id` as a PRIMARY property of
    # the EPISODIC (session) layer ONLY, and `session` is the one table with the
    # column. Everywhere else the graph's global skip-set (`projection/entities.py::
    # _META_KEYS`, "rebuild replay must NOT leak it as a node property") strips
    # it, so a record that kept it in the props tail made a journal replay and a
    # record-sourced rebuild disagree about the same node (#9078 review). It
    # cannot go in `_RECORD_ONLY_KEYS`: that would drop the Session PRIMARY the
    # storable-property pin exists to protect.
    table_columns_here = columns.get(table, frozenset())
    col_values: dict[str, Any] = {}
    tail: dict[str, Any] = {}
    for prop, value in props.items():
        if prop in _STORED_ONLY_IF_COLUMNED and prop not in table_columns_here:
            continue
        column = snake(prop)
        if prop in drop or column in drop:
            continue
        # #9710 review: the stub-completion marker column is record-only and
        # has one writer (the stated payload key handled in `_declared_mutations`).
        # No payload/state spelling — including a case variant such as
        # `StubCompletion`, whose `snake()` collapses to the column name — may
        # bind it through the generic property split.
        if column in ("stub_completion", "_stub_completion"):
            continue
        if column in GENERATED_COLUMNS:
            # Postgres computes it; binding it RAISES (#11642). See
            # `GENERATED_COLUMNS` for why it is dropped rather than tailed.
            continue
        if column in _BOOKKEEPING_COLUMNS:
            # A payload may never write the record's own coordinates. The
            # property is preserved as DATA in the tail instead — dropping it
            # would make the record poorer than the graph, which is the
            # failure Interface A forbids.
            tail[prop] = value
        elif column in DERIVED_COLUMNS.get(table, frozenset()):
            # A DERIVED name whose column now exists (#13220). The column is the
            # record's own derivation's to write and NEVER a payload's: storing a
            # carried one would make a recomputed value authority (§2.4/§17.5).
            continue
        elif column in cols:
            resolved = _record_column_value(table, column, value, patch=patch)
            if resolved is _OMIT:
                # A blank derived form contributes no column — see `_OMIT`.
                continue
            col_values[column] = resolved
        elif prop in refused_here or column in refused_here:
            # DERIVED/VOLATILE — the carve-out. Dropping is the correct
            # mutation; storing it would make a recomputed value authority.
            continue
        else:
            tail[prop] = value
    if table == "point":
        for column, name in _POINT_BOUNDS.items():
            number = col_values.get(column)
            if isinstance(number, int) or (isinstance(number, float) and math.isfinite(number)):
                tail[name] = number
        # Decide the list type from the column's FINAL value: two spellings of
        # the same column collapse to one, and the marker must describe what
        # that column actually holds.
        for column, marker in _POINT_JSON_ARRAY_MARKERS.items():
            if isinstance(col_values.get(column), (list, tuple)):
                tail[marker] = True
    return col_values, tail


#: `public.point.search_keys` is TEXT, and the graph's canonical form for it is
#: the flat space-joined STRING (`projection/entities.py::flatten_search_keys_prop`,
#: the ONE flattener the write path runs — `PointAdded` journal snapshots carry
#: its output). A snapshot taken from a RAW graph value can still carry a LIST
#: (`sparse.py`: "raw graph values may still be arrays"), and once #10620 narrowed
#: the column to `text` a list would otherwise reach `_jsonb_or_scalar` and be
#: serialized into it as `["a", "b"]` — storing a SECOND representation of a datum
#: whose one form is `a b`. That is exactly the failure #10620 exists to end, so
#: the record boundary flattens with the same rule instead of serializing.
#: The rule is restated here (not imported) because this module deliberately has
#: NO imports beyond the standard library — it must be loadable without the graph
#: stack — and
#: `tests/test_record_searchkeys_10620.py::test_the_record_flattener_agrees_with_the_graph_flattener`
#: pins the two implementations together, presence included, so they cannot drift.
class _Omit:
    """A property with no column value at all — writes NOTHING, not NULL.

    Distinct from ``None``, which is a VALUE: the upsert's
    ``ON CONFLICT … SET search_keys = EXCLUDED.search_keys`` would copy a NULL
    over a value an earlier record landed, while the graph's fold MERGES props
    (`SET n += $props`) and the graph's own flattener POPS a blank key — so the
    two stores would disagree exactly where this module exists to keep them
    equal (#10620 review P2).
    """


_OMIT = _Omit()


#: The Point properties the RECORD boundary flattens, mirroring
#: ``projection.entities._POINT_FLATTEN_LIST_PROPS`` — the graph's ONE home of the
#: rule. The two cannot be imported into each other: this module deliberately
#: loads with NO imports beyond the standard library, because
#: ``supabase/tests/pglite/validate.mjs`` execs it STANDALONE
#: (``spec_from_file_location("record_projection", <path>)``) and it must be
#: importable without the graph stack. The dependency runs the OTHER way —
#: ``sdk``, ``record_writer``, ``hosted_api`` and ``cache_projection`` import THIS
#: module, and ``projection/`` names it in prose only — so the rule is restated here and
#: the pair is pinned by
#: ``tests/test_record_searchkeys_10620.py::test_the_record_flattener_agrees_with_the_graph_flattener``,
#: which now iterates the GRAPH declaration — so a key added there without being
#: added here reds instead of silently storing a second representation.
#: ⛔ `quote` joined both declarations with `#11682`: it is a declared FULLTEXT
#: field a write door can receive as a list, and flattening it on the graph side
#: ONLY re-created the #10620 drift in the other direction (graph `a b c`, record
#: `["a b", "c"]`, and a record-sourced rebuild re-materialised the array the
#: index cannot match). `content` is NOT here (a string by contract).
#: ⚠️ BOTH rules are WRITE-PATH: they govern a value written from now on. A row
#: written before they landed can still hold a JSON-array TEXT in the (already
#: `text`) column, which the column's owner reads straight back onto the node as
#: a String — the graph-side repair is List-shaped (`typeof(...) = 'List'`) and
#: cannot see it (#11784).
_POINT_FLATTEN_COLUMNS: frozenset = frozenset({"search_keys", "quote"})


def _record_column_value(table: str, column: str, value: Any, *,
                         patch: bool = False) -> Any:
    """The value the RECORD's column takes, for the properties that have a rule.

    Two rules, both about ONE datum having ONE representation: a list form of any
    ``_POINT_FLATTEN_COLUMNS`` key is space-joined exactly as the graph's
    ``flatten_search_keys_prop`` joins it, and a MAPPING form of the same key
    contributes no column — never a JSON serialization of it — and, since
    #11783, never a refusal that takes the whole record write with it.

    ``patch`` selects which of the graph's TWO doors this record type shares a
    write with, because they disagree about a Mapping and this module's whole
    job is to hold the same value as the door that just wrote:

    * ``patch=False`` — a CREATE/UPSERT record (`PointAdded`): the graph's fold
      filters the Mapping out (`_is_persistable_prop_value` refuses it,
      `_persist_extra_props` `continue`s), so `SET n += $props` never carries the
      key and a map-merge leaves an existing property ALONE. Addressed here by
      ``_OMIT`` (writes nothing, not NULL).
    * ``patch=True`` — a PATCH record (`PointRevised`): `update_point` binds the
      caller's whole props bag into `SET n += $props` (`sdk.py`), the transport
      gate `_journal_safe_params` DEGRADES the unwritable Mapping to ``null``,
      and a null inside a map-merge REMOVES the property. Addressed here by
      ``None`` — the column is CLEARED, because the graph cleared its property.
      ⛔ The two are not interchangeable: omitting on a patch would leave the
      record holding a value the node no longer has, i.e. the same divergence in
      the opposite direction.

    ⚠️ THAT SECOND ARM MIRRORS THE LIVE DOOR — not the graph's `PointRevised` REPLAY
    fold, which differs here for a PRE-EXISTING reason (`#2946`/`#2795`: that fold is an
    explicit allow-list — annotator dims, `BELIEF_PROPS`, `tags`, validity, provenance,
    embedding text — carrying NO generic props). Measured 2026-11-26: the live
    `_update_point(pid, quote={...})` leaves no `quote`, while replaying
    `PointRevised{quote: ...}` leaves the previous one intact. ⛔ `search_keys` is NOT
    simply that case: with `new_content` and not `skip_content` (a superseding
    creation sets it) the fold RE-DERIVES it (#10203, `identifier_tokens_enabled()`
    ON by default), so a record-sourced NULL and a replayed alias differ by that
    derivation. But a `search_keys`-only revision carries no content, so there the
    fold keeps the old alias and this IS the missing-prop case. So the two stores
    disagree — pre-existing WITHOUT this arm, and `#2946`'s question. This arm
    guarantees the narrower thing: the record holds what the write left behind — for `PointRevised`/`EntityMutated` (and `OperatorAnnotated`, which is allowlisted to the four canonical annotator dims).
    """
    if table == "point" and column in _POINT_FLATTEN_COLUMNS and isinstance(
            value, Mapping):
        # ⛔ A MAPPING NEVER REFUSES THE RECORD (#11783), and WHICH COLUMN VALUE
        # it produces depends on the door — see this function's docstring. The
        # raise this replaced dropped the WHOLE RECORD WRITE, and that is
        # measured, not hypothetical (2026-11-26, hosted `tortoise-y4mjjq`):
        # `/health` reported `record.degraded_reasons.write_failed` climbing
        # 0 → 34 → 46 → 182 in ~24 h while `record_writes_applied` reached 3190 and
        # the database was healthy (2.5–3.6 ms). One property's VALUE SHAPE was
        # taking its whole row — and every other property in it — out of the
        # record, while the graph committed the same write. A value shape must not
        # drop a write: store what can be stored, DECLARE what could not
        # (docs/ax/ax-principles.md, #10183), and let the rest of the row land.
        #
        # ⛔ THE UPDATE ARM IS MEASURED, NOT ASSUMED (2026-11-26, the lane's own
        # FalkorDB): `_create_point(…, quote="the stored span")` then
        # `_update_point(pid, quote={"a": 1})` logs `#7369: degraded 1 parameter
        # value(s) FalkorDB cannot write (props.quote) to null before dispatch;
        # statement='MATCH (n:Point {id:$id}) SET n += $props …'` and the node
        # goes from `quote='the stored span'` to `quote=None` (the key is gone
        # from `keys(n)`). Its pre-fix record half KEPT the old value — `_OMIT` —
        # which is why `patch` exists rather than a single `_OMIT` for both.
        # ⚠️ The add/create half is the other way round and equally reachable:
        # `EventAPI.add_point` splats `**fields` verbatim, and its graph fold
        # SKIPS the Mapping (so the node keeps an existing value) — `_OMIT`
        # matches it. ⛔ `create_point` reaches NEITHER: its snapshot is built
        # through `_journal_snapshot_from_create_map`, which runs every value
        # through `_stored_prop_value` and OMITS a Mapping, so a create's record
        # write already succeeded without the key.
        #
        # THE DECLARATION is the WARNING below — the column and the value's TYPE,
        # never the value itself (a `quote` is the user's own text). It is emitted
        # per occurrence on purpose: the graph's own `#7369` warning fires once per
        # STATEMENT (naming up to eight degraded keys), so neither store is
        # silent about the key and the record's line stays attributable per write.
        #
        # ⛔ SUPERSESSION NOTE — `20261102000002_record_point_search_keys_text.sql`
        # (#11783 review round 1, P2). That migration's header was written when
        # this arm REFUSED the value, and it still says so in three places that
        # this arm's change makes FALSE:
        #
        #   * its "WHERE THE CONVERSION IS DELIBERATELY BROADER THAN THE WRITE
        #     PATH" section states that `_record_column_value("point",
        #     "search_keys", <dict>)` REFUSES (`RecordProjectionError`);
        #   * it concludes from that "the write path's refusal is what keeps that
        #     lenience from becoming a second representation going forward";
        #   * it says `tests/test_record_searchkeys_10620.py` "executes each one
        #     (**plus the writer's refusal of the object shape**)".
        #
        # At this head the arm never refuses: it OMITS the column on a
        # create/upsert (`_OMIT`) and CLEARS it on a patch (`None`), per the two
        # doors' measured behaviour above, and that test asserts THE OUTCOME
        # (omitted/cleared), not a refusal. The migration file CANNOT be
        # corrected in place — `.github/scripts/check-migration-append-only`
        # refuses any `M` of a base-tree migration ("migrations are append-only
        # history"), which its own header repeats — so the correction lives HERE,
        # at the write rule the header mis-describes and where a reader sent to
        # that section lands. What survives of its reasoning unchanged: this arm
        # is still why no NEW row can arrive as an object, and the value is still
        # never serialized (no second representation, #10620). What changed is
        # only the FATE of the rest of the row.
        _LOGGER.warning(
            "record column point.%s %s: the value arrived as a %s, which no "
            "property can hold. The graph's %s, and %s — never "
            "serialized into a text column as a second representation (#10620) "
            "and never a reason to drop the rest of the row (#11783). Fix the "
            "PRODUCER if this value is meant to persist.",
            column, "CLEARED" if patch else "omitted",
            type(value).__name__,
            ("`SET n += $props` cannot carry it, so the transport degrades it to "
             "null and a null in a map-merge REMOVES the property")
            if patch else
            ("fold SKIPS it (`_is_persistable_prop_value` refuses a Mapping, so "
             "`SET n += $props` never carries the key), leaving any previous "
             "value alone"),
            ("the column follows the node" if patch else "the column is left as it was"),
        )
        return None if patch else _OMIT
    if table == "point" and column in _POINT_FLATTEN_COLUMNS and isinstance(
            value, (list, tuple)):
        flat = " ".join(str(item).strip() for item in value if str(item).strip())
        # The graph POPS a blank list (`flatten_search_keys_prop`: "an empty/blank
        # list pops the key … so a blank list never clears an existing value"),
        # and its fold merges. So a blank form contributes NO column here either.
        return flat if flat else _OMIT
    if table == "source" and column == "version":
        # #17218: `public.source.version` is an integer. A caller's metadata
        # string (`""` default, `"1.0"`, …) must never reach the bind as a
        # non-integer and raise 22P02; a valid base-10 integer is coerced, and
        # anything else is omitted/cleared with a type-only warning.
        if value is None:
            return None
        if (isinstance(value, int) and not isinstance(value, bool)
                and -2147483648 <= value <= 2147483647):
            return value
        if isinstance(value, str):
            stripped = value.strip()
            if re.fullmatch(r"[+-]?[0-9]+", stripped):
                # `int()` refuses digit runs over Python's 4300-digit limit;
                # an unbounded string must fall through to the guard's warning,
                # never raise at the record-projection boundary (#17219 review).
                try:
                    number = int(stripped)
                except ValueError:
                    number = None
                if number is not None and -2147483648 <= number <= 2147483647:
                    return number
        _LOGGER.warning(
            "record column source.%s %s: the value arrived as a %s, which "
            "cannot be bound to the integer column (public.source.version). "
            "The column is %s. Fix the PRODUCER if this value is meant to "
            "persist.",
            column, "CLEARED" if patch else "omitted",
            type(value).__name__,
            "cleared to NULL" if patch else "left as it was",
        )
        return None if patch else _OMIT
    return value


def _node_table(node: Node, columns: Mapping[str, frozenset[str]]) -> str:
    if node.table not in columns:
        raise RecordProjectionError(
            f"unknown record table {node.table!r} — not one of {sorted(columns)}"
        )
    return node.table


def _key_value(node: Node, payload: Mapping[str, Any], key_from: str,
               *, fallback: Mapping[str, Any] | None = None) -> str:
    """The node key, and the schema's own pin that it is the label's key.

    A record whose key column is absent cannot be projected: the schema's
    `chk_*_node_key_is_contract_key` would refuse the write anyway, and a
    `node_key = <NULL>` comparison is SQL NULL (not FALSE), so the failure
    would be silent. Fail here instead, where the record is known.

    *fallback* is the record's own SNAPSHOT (`record[effect.path]`), consulted
    only when the envelope carries no usable key. Measured on #9078's lane: the
    capture writer emits `PointAdded`/`PointPromoted` with the id ONLY inside
    `payload["point"]` and no envelope `id` at all, while the comment on
    `RECORD_MUTATIONS` asserts the opposite ("`id` rides the envelope, not the
    snapshot"). The graph fold read `inner = event.get("point") or event` all
    along, so the snapshot was always a legitimate source. Reading the envelope
    FIRST keeps every producer that does carry the id byte-identical.
    """
    value = payload.get(key_from)
    if value is None and key_from in ("event_id", "eventId"):
        # The Event's canonical key is the payload's `eventId` (the fold's
        # MERGE key is `inner.get("id") or inner.get("eventId")`); the
        # envelope `event_id` is a per-record ULID and must never be used.
        value = payload.get("eventId") or payload.get("id")
    elif value is None and key_from == "id" and node.label == "Event":
        # ⛔ #15734 — `id` is the Event's CANONICAL key, and a PRE-#15734
        # journal line carries only `eventId` (the old key). The record is
        # `replay(journal)`, so the whole backlog has to fold; refusing these
        # here would drop every historical Event out of the record. The
        # fallback reads the ALIAS the line does carry, and what lands is the
        # same value `id` would have held — a shape swap, never a second
        # identity. Labelled, so the dispatch above (which resolves a bare
        # `id` for Point/Object/Subject/Session) cannot be widened by it.
        value = payload.get("eventId")
    # ⛔ #15702 slice 2 — a `:Source`'s canonical key is its IMMUTABLE `id`
    # (`NODE_TABLES["source"]`). Two record vintages reach this arm:
    #
    #   * `id` present — every line either door ever wrote (`SourceCreated`
    #     stamps the source key, `DocumentCreated` the document id). Used
    #     VERBATIM: for a pre-#15735 line that value is the node's `url`, which
    #     is precisely the id the graph holds for that node, so carrying it is
    #     what keeps this a shape swap instead of a key move.
    #   * `id` absent — a hand-written or foreign line that names its identity
    #     by `url` alone. The deterministic derivation is the SAME value the
    #     graph fold heals an id-less node with (`_upsert_source` falls back to
    #     `source_identity.deterministic_source_id`), so the two sides agree on
    #     the identity instead of one of them inventing a key.
    if key_from == "id" and node.label == "Source":
        # ⛔ `url` is a PRESENT-but-unusable value, which is a different failure
        # from an absent one and must NOT be repaired here: `public.source`
        # pins `url IS NOT NULL` (it is the lookup property every by-url reader
        # resolves), so emitting a row with `url = ''`/`NULL` is refused by the
        # schema AFTER `node_identity` has already been inserted inside the
        # caller's transaction. Refuse where the record is known (#9200 P2).
        # ⛔ AN EXPLICIT `None` IS ABSENT, and this distinction is measured
        # (#15735 review, P0). `EventAPI.add_document` — and every `tortoise
        # ingest` door behind it — always EMITS `source_url`, with value `None`
        # when the caller named no provenance. Treating a present key as "the
        # producer named an identity it cannot express" refused EVERY such
        # document record, permanently: `plan_refused` is a counter plus a
        # warning, never a raise, and a replay of the same line re-refuses. The
        # unusable arm is for a value the producer MEANT — `""` or a non-string.
        _url = payload.get("url") or payload.get("source_url")
        _named = any(
            payload.get(k) is not None for k in ("url", "source_url"))
        if _named and not (isinstance(_url, str) and _url):
            raise RecordProjectionError(
                f"record has no usable 'url' key for {node.label} "
                f"(got {_url!r}) — `public.source.url` is NOT NULL and is the "
                "lookup property every by-url reader resolves, so a row with an "
                "unusable one cannot be written")
        # ⛔ A line that carries NO id at all names its identity only by `url`
        # (a hand-written or foreign journal). Its key is the DETERMINISTIC
        # derivation, which is the SAME value the graph mints when the same
        # identity reaches a fold-time stub with no node to adopt — so the two
        # sides agree instead of one of them inventing a key.
        #
        # ⛔ A line that DOES carry an id keeps it VERBATIM, for EVERY record
        # type. A pre-#15735 `SourceCreated` carries the source key (which was
        # the url) and the graph's heal stamps exactly that value onto an id-less
        # node, so carrying it is what makes the record and the graph agree; a
        # `DocumentCreated` carries a `doc_<rel-path>` / ULID id the graph never
        # re-derives. Deriving for either would MOVE a row off the key the graph
        # holds — the class this slice exists to remove, re-introduced on the
        # record side (`#15735` review).
        from tortoise.source_identity import deterministic_source_id
        _ids = payload.get("id")
        if not (isinstance(_ids, str) and _ids) and (
                isinstance(_url, str) and _url):
            value = deterministic_source_id(_url)
    if fallback is not None and (not isinstance(value, str) or not value):
        value = fallback.get(key_from)
        if value is None and key_from in ("event_id", "eventId"):
            value = fallback.get("eventId") or fallback.get("id")
        elif value is None and key_from == "id" and node.label == "Event":
            # The same #15734 backlog arm as the envelope read above, one
            # source over: a pre-#15734 line puts the id in the SNAPSHOT.
            value = fallback.get("eventId")
    if not isinstance(value, str) or not value:
        raise RecordProjectionError(
            f"record has no usable {key_from!r} key for {node.label} "
            f"(got {value!r}) — a row whose node_key is not the label's key "
            "resolves to nothing, in silence"
        )
    return value


def _key_list(record: Mapping[str, Any], keys_from: str) -> list[str]:
    """The ids a record carries under `keys_from`, in the fold's own reading.

    This is `_norm`'s carrier rule, not a new one: the graph fold reads the
    NORMALIZED record, and `_norm` is `{**ev, **ev["point"]}` when `point` is a
    dict — so `{"type": "PointsMerged", "point": {"merge_ids": [...]}}` is a
    SUPPORTED journal shape (`tests/test_projection.py::test_falkor_apply_
    points_merged_nested_format`, #325), and its ids sit one level down **and
    WIN over an envelope copy of the same key**. Read nested first, then flat,
    for exactly that reason; a non-dict `point` is ignored, as `_norm` ignores
    it.

    The entry filter is the fold's, verbatim (`for mid in ev.get("merge_ids")
    or []` + `isinstance(mid, str)`): a non-str entry is skipped in both. The two
    must agree on a MALFORMED record for the same reason they must agree on a
    well-formed one — a divergence is a rebuild that produces a different graph
    than the journal.

    An absent/empty field is `[]`, which is a 0-statement no-op: the fold's
    `merge_ids: []`/missing arm deletes nothing and does not raise, and
    `tests/test_projection.py` pins that a `PointsMerged` with no ids must not
    error.
    """
    nested = record.get("point")
    value = (nested.get(keys_from) if isinstance(nested, Mapping) else None)
    if value is None:
        value = record.get(keys_from)
    if value is None:
        return []
    if not isinstance(value, Iterable) or isinstance(value, Mapping):
        # Not a shape any producer emits and not one the fold can iterate as
        # ids — it would raise a bare TypeError mid-replay with no record named.
        # ⚠️ ONE deliberate divergence, named: a MAPPING is refused here while
        # the fold would iterate its KEYS and delete by them. No producer emits
        # that shape, and deleting Points named by a dict's keys is the kind of
        # silent loss this module exists to refuse.
        raise RecordProjectionError(
            f"record's {keys_from!r} is not an iterable of ids "
            f"(got {type(value).__name__}: {value!r})"
        )
    return [key for key in value if isinstance(key, str)]


def _identity_birth_sql(live_write: bool) -> str:
    # A rebuilt identity with no surviving birth time has unknown age. PostgreSQL's
    # negative infinity keeps it outside any finite grace window. A conflict
    # always preserves the original clock, including on replay and re-registration.
    return "now()" if live_write else "'-infinity'::timestamptz"


def _identity_statement(org_id: str, graph_id: str, node: Node,
                        key: str | _SqlExpr, *, live_write: bool, skip_unbound: bool = False,
                        gate: _SqlExpr | None = None) -> Statement:
    """The `(label, key)` FK parent. Written first, always.

    `public.node_identity` is why a relation's endpoints are real composite
    foreign keys (S6). Every node write is preceded by its identity row, and
    the insert is `DO NOTHING` on conflict so a re-replay is a no-op.

    *key* may be an `_SqlExpr` (#9956): a `:Source` row's key is a RESOLUTION of
    the record's raw spelling, so the identity parent must be filed under the
    same resolved key as the node row — a literal here and a resolution there
    would put the two rows under two identities and the composite FK on
    `public.source` would refuse the pair.
    """
    key_sql, key_params = _render_value(key)
    values = f"%s, %s, %s, {key_sql}, {_identity_birth_sql(live_write)}"
    source = f"VALUES ({values})"
    where: list[str] = []
    params: list[Any] = [org_id, graph_id, node.label, *key_params]
    if skip_unbound:
        where.append(f"{key_sql} IS NOT NULL")
        params.extend(key_params)
    if gate is not None:
        where.append(gate.sql)
        params.extend(gate.params)
    if where:
        source = f"SELECT {values} WHERE " + " AND ".join(where)
    return Statement(
        "INSERT INTO public.node_identity "
        f"(org_id, graph_id, node_label, node_key, created_at) {source} "
        "ON CONFLICT (org_id, graph_id, node_label, node_key) DO NOTHING",
        tuple(params),
    )


def _node_column_sql(column: str) -> str:
    """Quote the reserved point."when" only in SQL, keeping binding metadata raw."""
    return '"when"' if column == "when" else column


def _pg_analytic_event_sql(
    cur_p: str,
    inc_p: str,
    *,
    is_event_recorded: bool,
    cur_event_status_sql: str = "event.event_status",
    inc_event_status_sql: str | None = None,
    inc_event_status_is_terminal: bool = False,
) -> tuple[str, str, str]:
    """Build Postgres SQL mirroring graph analytic Event monotonicity and lifecycle rules."""
    from tortoise.live import TERMINAL_EXCLUDED_STATUSES, TERMINAL_STAGE_SLOT

    term_statuses_sql = ", ".join(
        f"'{s}'" for s in sorted(TERMINAL_EXCLUDED_STATUSES)
    )

    def _pos_int(p: str, key: str) -> str:
        return (
            f"(CASE WHEN coalesce(jsonb_typeof({p}->'{key}'), '') = 'number' "
            f"AND ({p}->>'{key}') ~ '^[1-9][0-9]{{0,17}}\\Z' "
            f"THEN ({p}->>'{key}')::bigint ELSE 0 END)"
        )

    def _run_sr(p: str, key: str) -> str:
        return (
            f"(CASE WHEN coalesce(jsonb_typeof({p}->'{key}'), '') = 'string' "
            f"AND ({p}->>'{key}') ~ '\\|sr=[1-9][0-9]{{0,17}}\\Z' "
            f"THEN (substring(({p}->>'{key}') FROM '\\|sr=([1-9][0-9]{{0,17}})\\Z'))::bigint ELSE 0 END)"
        )

    def _eff(p: str) -> str:
        return (
            f"GREATEST({_pos_int(p, 'sourceRevision')}, "
            f"{_pos_int(p, 'lastVerifiedSourceRevision')}, "
            f"{_run_sr(p, 'snapshotRunId')}, "
            f"{_run_sr(p, 'retractedByRunId')})"
        )

    def _term(
        p: str,
        *,
        ev_status_sql: str | None = None,
        ev_status_const: bool = False,
    ) -> str:
        if ev_status_sql is not None:
            col_term = f"coalesce({ev_status_sql}, '') IN ({term_statuses_sql})"
        elif ev_status_const:
            col_term = "TRUE"
        else:
            col_term = "FALSE"
        return (
            f"coalesce((coalesce({p}->>'status', '') IN ({term_statuses_sql}) "
            f"OR ({col_term}) "
            f"OR coalesce(nullif({p}->'outdated', 'null'::jsonb), 'false'::jsonb) <> 'false'::jsonb "
            f"OR coalesce(nullif({p}->'isClosed', 'null'::jsonb), 'false'::jsonb) <> 'false'::jsonb "
            f"OR coalesce({p}->>'pipelineSlot', '') = '{TERMINAL_STAGE_SLOT}' "
            f"OR nullif(coalesce({p}->>'supersededBy', ''), '') IS NOT NULL), false)"
        )

    def _ts_val(p: str, key: str) -> str:
        # Pure-SQL Howard Hinnant UTC-microsecond parser matching
        # tortoise.connectors.analytic_base._iso_utc_us / _STRICT_ISO_UTC_RE
        # without `%` (safe under psycopg2 parameter binding) or `$` anchors.
        return (
            "(SELECT CASE WHEN _c.ts_us >= -62135596800000000::bigint "
            "AND _c.ts_us <= 253402300799999999::bigint "
            "THEN _c.ts_us ELSE NULL::bigint END "
            "FROM (SELECT 1) AS _o "
            "CROSS JOIN LATERAL ("
            f"SELECT regexp_match("
            f"btrim({p}->>'{key}', ' ' || chr(9) || chr(10) || chr(11) || chr(12) || chr(13)), "
            "'^([0-9]{4})-([0-9]{2})-([0-9]{2})[Tt ]([0-9]{2}):([0-9]{2})"
            "(?::([0-9]{2})(?:\\.([0-9]+))?)?"
            "([Zz]|[+-]([0-9]{2})(?::([0-9]{2})(?::([0-9]{2}))?|([0-9]{2})([0-9]{2})?)?)?\\Z'"
            ") AS m) AS _r "
            "CROSS JOIN LATERAL ("
            "SELECT "
            "(_r.m[1])::int AS y, "
            "(_r.m[2])::int AS mo, "
            "(_r.m[3])::int AS d, "
            "(_r.m[4])::int AS hh, "
            "(_r.m[5])::int AS mi, "
            "coalesce((_r.m[6])::int, 0) AS ss, "
            "CASE WHEN _r.m[7] IS NULL THEN 0::bigint ELSE left(_r.m[7] || '000000', 6)::bigint END AS us, "
            "coalesce((_r.m[9])::int, 0) AS tzh, "
            "coalesce((_r.m[10])::int, (_r.m[12])::int, 0) AS tzm, "
            "coalesce((_r.m[11])::int, (_r.m[13])::int, 0) AS tzs"
            ") AS _p1 "
            "CROSS JOIN LATERAL ("
            "SELECT "
            "_r.m IS NOT NULL "
            "AND _p1.y >= 1 AND _p1.y <= 9999 "
            "AND _p1.mo >= 1 AND _p1.mo <= 12 "
            "AND _p1.d >= 1 "
            "AND ((_p1.mo IN (1,3,5,7,8,10,12) AND _p1.d <= 31) "
            "OR (_p1.mo IN (4,6,9,11) AND _p1.d <= 30) "
            "OR (_p1.mo = 2 AND _p1.d <= CASE "
            "WHEN (mod(_p1.y, 4) = 0 AND mod(_p1.y, 100) <> 0) OR mod(_p1.y, 400) = 0 "
            "THEN 29 ELSE 28 END)) "
            "AND _p1.hh >= 0 AND _p1.hh <= 23 "
            "AND _p1.mi >= 0 AND _p1.mi <= 59 "
            "AND _p1.ss >= 0 AND _p1.ss <= 59 "
            "AND _p1.tzh >= 0 AND _p1.tzh <= 23 "
            "AND _p1.tzm >= 0 AND _p1.tzm <= 59 "
            "AND _p1.tzs >= 0 AND _p1.tzs <= 59 AS ok, "
            "CASE WHEN _p1.mo <= 2 THEN _p1.y - 1 ELSE _p1.y END AS y2, "
            "CASE WHEN _p1.mo > 2 THEN _p1.mo - 3 ELSE _p1.mo + 9 END AS mp, "
            "CASE WHEN _r.m[8] IS NULL OR _r.m[8] IN ('Z', 'z') THEN 0::bigint "
            "ELSE (CASE WHEN left(_r.m[8], 1) = '-' THEN -1::bigint ELSE 1::bigint END) "
            "* (_p1.tzh::bigint * 3600::bigint + _p1.tzm::bigint * 60::bigint + _p1.tzs::bigint) END AS offset_s"
            ") AS _p2 "
            "CROSS JOIN LATERAL ("
            "SELECT CASE WHEN _p2.ok THEN "
            "(((_p2.y2 / 400)::bigint * 146097::bigint "
            "+ ((_p2.y2 - (_p2.y2 / 400) * 400)::bigint * 365::bigint "
            "+ ((_p2.y2 - (_p2.y2 / 400) * 400) / 4)::bigint "
            "- ((_p2.y2 - (_p2.y2 / 400) * 400) / 100)::bigint "
            "+ ((153 * _p2.mp + 2) / 5 + _p1.d - 1)::bigint) "
            "- 719468::bigint) * 86400::bigint "
            "+ _p1.hh::bigint * 3600::bigint + _p1.mi::bigint * 60::bigint + _p1.ss::bigint - _p2.offset_s) "
            "* 1000000::bigint + _p1.us "
            "ELSE NULL::bigint END AS ts_us"
            ") AS _c "
            f"WHERE coalesce(jsonb_typeof({p}->'{key}'), '') = 'string')"
        )

    mono_keys_arr = (
        "ARRAY['observedAt','lastVerifiedObservedAt','retractedObservedAt',"
        "'snapshotRunId','retractedByRunId','sourceRevision','lastVerifiedSourceRevision']"
    )
    cur_eff = _eff(cur_p)
    inc_eff = _eff(inc_p)
    is_analytic = (
        f"(nullif(coalesce({cur_p}->>'snapshotCoordinate', ''), '') IS NOT NULL "
        f"OR nullif(coalesce({inc_p}->>'snapshotCoordinate', ''), '') IS NOT NULL "
        f"OR {cur_eff} > 0 OR {inc_eff} > 0 "
        f"OR ({cur_p} ?| {mono_keys_arr}) OR ({inc_p} ?| {mono_keys_arr}))"
    )
    stale_rev_cond = (
        f"({cur_eff} > 0 AND {inc_eff} < {cur_eff})"
        if is_event_recorded
        else f"({cur_eff} > 0 AND {inc_eff} > 0 AND {inc_eff} < {cur_eff})"
    )
    cur_term = _term(cur_p, ev_status_sql=cur_event_status_sql)
    inc_term = _term(
        inc_p,
        ev_status_sql=inc_event_status_sql,
        ev_status_const=inc_event_status_is_terminal,
    )
    stale_or_resurrect = (
        f"({is_analytic} AND (({cur_term} AND NOT {inc_term}) OR {stale_rev_cond}))"
    )
    obs_keys = ("observedAt", "lastVerifiedObservedAt", "retractedObservedAt")
    obs_adv_parts = []
    obs_keep_parts = []
    for ok in obs_keys:
        c_ts = _ts_val(cur_p, ok)
        i_ts = _ts_val(inc_p, ok)
        obs_adv_parts.append(
            f"'{ok}', CASE WHEN {i_ts} IS NOT NULL AND ({c_ts} IS NULL OR {i_ts} > {c_ts}) "
            f"THEN {inc_p}->'{ok}' ELSE NULL END"
        )
        obs_keep_parts.append(
            f"'{ok}', CASE WHEN {c_ts} IS NOT NULL AND ({i_ts} IS NULL OR {i_ts} <= {c_ts}) "
            f"THEN {cur_p}->'{ok}' ELSE NULL END"
        )
    rev_keep_parts = []
    for rk in ("sourceRevision", "lastVerifiedSourceRevision"):
        c_r = _pos_int(cur_p, rk)
        i_r = _pos_int(inc_p, rk)
        rev_keep_parts.append(
            f"'{rk}', CASE WHEN {c_r} > 0 AND {i_r} <= {c_r} THEN {cur_p}->'{rk}' ELSE NULL END"
        )
    run_keep_parts = []
    for run_k in ("snapshotRunId", "retractedByRunId"):
        c_sr = _run_sr(cur_p, run_k)
        i_sr = _run_sr(inc_p, run_k)
        run_keep_parts.append(
            f"'{run_k}', CASE WHEN {c_sr} > 0 AND {i_sr} < {c_sr} THEN {cur_p}->'{run_k}' ELSE NULL END"
        )
    obs_advance_only = f"({cur_p} || jsonb_strip_nulls(jsonb_build_object({', '.join(obs_adv_parts)})))"
    eff_inc_p = (
        f"(CASE WHEN {cur_term} AND ({inc_p} ? 'status') "
        f"AND coalesce({inc_p}->>'status', '') NOT IN ({term_statuses_sql}) "
        f"THEN ({inc_p} - 'status') ELSE {inc_p} END)"
    )
    mono_preserve = (
        f"(({cur_p} || {eff_inc_p}) || jsonb_strip_nulls(jsonb_build_object("
        f"{', '.join([*rev_keep_parts, *run_keep_parts, *obs_keep_parts])})))"
    )
    merged_props_sql = (
        f"CASE WHEN NOT {is_analytic} THEN ({cur_p} || {inc_p}) "
        f"WHEN {stale_or_resurrect} THEN {obs_advance_only} "
        f"ELSE {mono_preserve} END"
    )
    assert "%" not in stale_or_resurrect and "%" not in merged_props_sql and "%" not in is_analytic
    assert "$" not in stale_or_resurrect and "$" not in merged_props_sql and "$" not in is_analytic
    return (stale_or_resurrect, merged_props_sql, is_analytic)


@cache
def _unicode_nfkc_map() -> tuple[str, str]:
    """PG16 knows Unicode 15. Unicode 16 added outlined ASCII letters and digits."""
    outlined = "".join(map(chr, range(0x1CCD6, 0x1CCFA)))
    return outlined, unicodedata.normalize("NFKC", outlined)


@cache
def _unicode_composition_data() -> tuple[str, str, str, str, str]:
    """Supplement PG16 only for scripts with new Unicode 16 marks or compositions."""
    # Arabic, Todhri, Garay, Tulu-Tigalari, Gurung Khema, Kirat Rai and Ol Onal.
    newer = (
        "\u0897\U000105c0-\U000105ff\U00010d69-\U00010d6d"
        "\U00011380-\U000113ff\U00016100-\U00016139"
        "\U00016d40-\U00016d7f\U0001e5ee\U0001e5ef"
    )
    if not unicodedata.combining("\U000113ce"):
        return "(?!)", "", "", "{}", "{}"

    is_new = re.compile(f"[{newer}]").fullmatch
    marks, classes, decompositions, pairs = [], [], {}, {}
    for ch in map(chr, range(128, 0x110000)):
        if cc := unicodedata.combining(ch):
            # Parallel strings let translate() look up a class without parsing JSON.
            marks.append(ch)
            classes.append(chr(cc))
        if not is_new(ch):
            continue
        decomposition = unicodedata.decomposition(ch)
        if decomposition and not decomposition.startswith("<"):
            decompositions[ch] = unicodedata.normalize("NFD", ch)
            pair = "".join(chr(int(code, 16)) for code in decomposition.split())
            if len(pair) == 2 and unicodedata.normalize("NFC", pair) == ch:
                pairs[pair] = ch
    return (
        f"[{newer}]", "".join(marks), "".join(classes),
        json.dumps(decompositions, ensure_ascii=False),
        json.dumps(pairs, ensure_ascii=False),
    )


@cache
def _unicode_casefold_map() -> tuple[str, str, str]:
    """Avoid locale-sensitive lower(). Only expansions need a JSON lookup."""
    simple, expansions = {}, {}
    for ch in map(chr, range(0x110000)):
        folded = ch.casefold()
        if folded != ch:
            (simple if len(folded) == 1 else expansions)[ch] = folded
    return (
        "".join(simple), "".join(simple.values()),
        json.dumps(expansions, ensure_ascii=False, separators=(",", ":")),
    )


@cache
def _unicode_alias_classes() -> tuple[str, str]:
    """Compact PostgreSQL bracket ranges for Python's alphanumerics and whitespace."""
    def ranges(matches: Callable[[str], bool]) -> str:
        parts = []
        for matched, run in groupby(map(chr, range(0x110000)), matches):
            if matched:
                span = "".join(run)
                parts.append(span if len(span) == 1 else f"{span[0]}-{span[-1]}")
        return "".join(parts)

    return ranges(str.isalnum), ranges(str.isspace)


def _subject_alias_merge(record: Mapping) -> _SqlExpr:
    """Bind admitted spellings before conflict resolution, including the incoming name.

    The surviving name is only known under the row lock. One extra candidate
    allows for removing that name before applying the alias limit. Keep each
    source record with its spelling so a duplicate cannot grant visibility.
    """
    from tortoise.alias_policy import (
        MAX_ENTITY_ALIAS_CHARS,
        MAX_ENTITY_ALIAS_WORDS,
        MAX_ENTITY_ALIASES,
    )
    from tortoise.entity_visibility import alias_key, alias_source_map, subject_alias_candidates

    sources = alias_source_map(record.get("aliasSources"))
    admitted, retired = subject_alias_candidates(record)
    candidates = []
    for alias in admitted:
        candidates.append([alias, sources.get(alias_key(alias))])
    alnum, whitespace = _unicode_alias_classes()
    ws = "[" + "".join(rf"\u{ord(ch):04x}" if ch != "-" else ch for ch in whitespace) + "]"
    # Fold source spellings with the same key as the aliases. Keep them
    # outside the winners so unattached provenance never admits an alias.
    sql = rf"""(
        WITH raw_sources AS (
            SELECT regexp_replace(subject.props->>'aliasSources', '^{ws}+|{ws}+$', '', 'g') AS raw
        ), stored AS (
            -- json_each decodes even unrelated strings. Reserve "" for an
            -- unrepresentable token; a real empty ID trims away like a space.
            SELECT CASE WHEN raw IS JSON AND raw ~ '\\u|""' THEN (
                SELECT string_agg(CASE
                    WHEN token[1] = '""' THEN '" "'
                    WHEN left(token[1], 1) = '"' AND NOT pg_input_is_valid(token[1], 'jsonb')
                        THEN '""'
                    ELSE token[1] END, '' ORDER BY pos)
                FROM regexp_matches(raw, '"(?:[^"\\]|\\.)*"|[^"]+', 'g')
                    WITH ORDINALITY tokens(token, pos)
            ) ELSE raw END AS encoded FROM raw_sources
        ), source_map AS (
            -- json.loads replaces a duplicate value without moving the key.
            SELECT DISTINCT ON (key) key, value, min(ord) OVER (PARTITION BY key) AS first_ord
            FROM stored, json_each(
                CASE WHEN encoded IS JSON OBJECT THEN encoded::json ELSE '{{}}'::json END)
                WITH ORDINALITY entries(key, value, ord)
            ORDER BY key, ord DESC
        ), source_records AS (
            SELECT src, ord FROM stored, json_array_elements(
                CASE WHEN encoded IS JSON ARRAY THEN encoded::json ELSE '[]'::json END)
                WITH ORDINALITY records(src, ord)
            UNION ALL
            SELECT json_build_object('alias', key, 'sources', value), first_ord FROM source_map
        ), stored_aliases AS (
            SELECT ord,
                   btrim(regexp_replace(item #>> '{{}}', '{ws}+', ' ', 'g')) AS spelling
            FROM jsonb_array_elements(CASE jsonb_typeof(subject.props->'aliases')
                WHEN 'array' THEN subject.props->'aliases'
                WHEN 'string' THEN jsonb_build_array(subject.props->'aliases')
                ELSE '[]'::jsonb END) WITH ORDINALITY a(item, ord)
            WHERE jsonb_typeof(item) = 'string'
        ), spellings AS (
            SELECT 0 AS side, 0 AS ord, COALESCE(NULLIF(subject.name, ''), EXCLUDED.name) AS spelling,
                   NULL::text AS provenance
            UNION ALL
            SELECT 1, ord, spelling, NULL FROM stored_aliases
            UNION ALL
            SELECT 2, ord, item->>0, item->>1
            FROM json_array_elements(%s::json) WITH ORDINALITY incoming(item, ord)
            UNION ALL
            SELECT 3, ord, src->>'alias', (
                SELECT CASE WHEN bool_or(value::text = '""') THEN '[]' ELSE
                    COALESCE('[' || string_agg(to_json(trimmed.id)::text, ',' ORDER BY pos)
                        FILTER (WHERE trimmed.id <> '') || ']', '[]') END
                FROM json_array_elements(CASE json_typeof(ids)
                    WHEN 'array' THEN ids WHEN 'string' THEN json_build_array(ids)
                    ELSE '[]'::json END) WITH ORDINALITY ids_list(value, pos)
                CROSS JOIN LATERAL (
                    SELECT regexp_replace(value #>> '{{}}', '^{ws}+|{ws}+$', '', 'g') AS id
                ) trimmed
                WHERE json_typeof(value) = 'string')
            FROM source_records
            CROSS JOIN LATERAL (SELECT COALESCE(src->'sources', src->'scope_ids') AS ids) s
            WHERE json_typeof(src->'alias') = 'string'
        ), expanded AS (
            SELECT *, CASE WHEN octet_length(spelling) = length(spelling)
                           THEN '0-9A-Za-z' ELSE %s END AS alnum,
                CASE WHEN octet_length(spelling) = length(spelling) THEN spelling
                ELSE translate(translate(spelling, '‘’ʼ', repeat(chr(39), 3)), %s, %s)
                END AS mapped
            FROM spellings
        ), composed AS MATERIALIZED (
            SELECT *, normalize(mapped, NFKC) AS surface FROM expanded
        ), normalized AS MATERIALIZED (
            -- A mark unknown to PG16 can interrupt both ordering and composition.
            -- Decompose again so it can move across an already composed accent.
            SELECT *, btrim(regexp_replace(CASE WHEN octet_length(surface) = length(surface)
                OR length(surface) < 2 OR surface COLLATE "C" !~ %s THEN surface ELSE (
                WITH RECURSIVE letters AS (
                    SELECT pos, sub, part, COALESCE(ascii(NULLIF(translate(part, %s, %s), part)), 0) AS cc
                    FROM unnest(string_to_array(normalize(surface, NFD), NULL)) WITH ORDINALITY chars(ch, pos),
                         unnest(string_to_array(COALESCE(%s::jsonb ->> ch, ch), NULL))
                             WITH ORDINALITY parts(part, sub)
                ), runs AS (
                    SELECT *, count(*) FILTER (WHERE cc = 0) OVER (ORDER BY pos, sub) AS run
                    FROM letters
                ), ordered AS (
                    SELECT part, cc, row_number() OVER (ORDER BY run, cc, pos, sub) AS idx FROM runs
                ), compose(idx, prefix, starter, marks, last_cc) AS (
                    SELECT 0::bigint, ''::text, ''::text, ''::text, 0
                    UNION ALL
                    SELECT o.idx,
                        CASE WHEN joined IS NULL AND cc = 0 THEN prefix || starter || marks ELSE prefix END,
                        COALESCE(joined, CASE WHEN cc = 0 THEN part ELSE starter END),
                        CASE WHEN joined IS NOT NULL THEN marks WHEN cc = 0 THEN '' ELSE marks || part END,
                        CASE WHEN joined IS NULL THEN cc ELSE last_cc END
                    FROM compose c JOIN ordered o ON o.idx = c.idx + 1
                    CROSS JOIN LATERAL (
                        SELECT CASE WHEN starter <> '' AND (last_cc = 0 OR last_cc < cc)
                            THEN COALESCE(%s::jsonb ->> (starter || part),
                                CASE WHEN length(normalize(starter || part, NFC)) = 1
                                    THEN normalize(starter || part, NFC) END) END AS joined
                    ) pair
                )
                SELECT prefix || starter || marks FROM compose ORDER BY idx DESC LIMIT 1
            ) END, '{ws}+', ' ', 'g')) AS nfkc FROM composed
        ), folded AS MATERIALIZED (
            -- All Python whitespace has already been collapsed to ASCII space.
            SELECT *, '[' || alnum || '_]' AS word, '[' || alnum || ']' AS letter_or_number,
                regexp_replace(btrim(CASE WHEN octet_length(nfkc) = length(nfkc)
                THEN lower(nfkc COLLATE "C")
                ELSE (SELECT string_agg(COALESCE(expansions ->> ch, ch), '' ORDER BY pos)
                      FROM (SELECT translate(nfkc, %s, %s) AS simple, %s::jsonb AS expansions) translated,
                           unnest(string_to_array(simple, NULL)) WITH ORDINALITY letters(ch, pos))
                END) COLLATE "C", '^(?:(?:the|an|a)(?=[ _]) *)+', '') AS raw
            FROM normalized
        ), unhashed AS (
            SELECT *, regexp_replace(raw, '^#+(?=' || word || ')', '') AS token FROM folded
        ), separated AS (
            SELECT *, btrim(regexp_replace(regexp_replace(token,
                '(?<=' || word || ')\.|(?<=.)[-–—−](?=.)|^[-–—−](?!' || letter_or_number ||
                ')|(?<!' || letter_or_number || ')[-–—−]$', ' ', 'g'),
                $sep$[ _\\/,;:|&'"()\[\]{{}}<>@!?]+$sep$, ' ', 'g')) AS clean
            FROM unhashed
        ), keyed AS (
            SELECT *, CASE WHEN clean ~ word THEN clean WHEN clean = '' THEN token ELSE raw END AS key
            FROM separated
        ), retirement AS (
            SELECT %s::text AS key
        ), winners AS (
            SELECT DISTINCT ON (key) * FROM keyed
            WHERE side IN (0, 2) OR (side = 1 AND key IS DISTINCT FROM (SELECT key FROM retirement)
                AND length(spelling) BETWEEN 1 AND {MAX_ENTITY_ALIAS_CHARS}
                AND regexp_count(spelling COLLATE "C", letter_or_number || '+') <= {MAX_ENTITY_ALIAS_WORDS})
            ORDER BY key, side, ord
        ), admitted AS (
            -- Even filtered legacy spellings retain ownership of their sources.
            SELECT *, CASE WHEN EXISTS (
                SELECT 1 FROM keyed old WHERE old.side = 1 AND old.key = w.key
            ) THEN (
                SELECT src.provenance FROM keyed src WHERE src.side = 3 AND src.key = w.key
                ORDER BY src.ord DESC LIMIT 1
            ) ELSE provenance END AS sources
            FROM winners w WHERE side > 0 ORDER BY side, ord LIMIT {MAX_ENTITY_ALIASES}
        )
        SELECT CASE WHEN count(*) = 0 AND NOT EXISTS (
            SELECT 1 FROM keyed JOIN retirement USING (key) WHERE side = 1
        ) THEN '{{}}'::jsonb ELSE jsonb_build_object(
            'aliases', COALESCE(jsonb_agg(spelling ORDER BY side, ord), '[]'::jsonb),
            '_aliasText', COALESCE(string_agg(spelling, ' ' ORDER BY side, ord), ''),
            'aliasSources', '[' || COALESCE(string_agg(
                '{{"alias":' || to_json(spelling)::text || ',"sources":' || sources || '}}',
                ',' ORDER BY side, ord), '') || ']') END
        FROM admitted
    )"""
    return _SqlExpr(sql, (json.dumps(candidates, ensure_ascii=False, separators=(",", ":")),
                          alnum, *_unicode_nfkc_map(), *_unicode_composition_data(), *_unicode_casefold_map(), retired))


def _upsert_statement(
    org_id: str,
    graph_id: str,
    node: Node,
    key: str | _SqlExpr,
    col_values: Mapping[str, Any],
    tail: Mapping[str, Any],
    *,
    insert_only: bool = False,
    skip_unbound: bool = False,
    document: bool = False,
    subject_registration: Mapping | None = None,
    gate: _SqlExpr | None = None,
) -> Statement:
    columns = ["org_id", "graph_id", "node_label", "node_key", *col_values, "props"]
    # `key` and any column value may be a database-computed `_SqlExpr` (#9956);
    # `_render_value` is the one place that turns either shape into SQL+params.
    key_sql, key_params = _render_value(key)
    placeholders_list: list[str] = ["%s", "%s", "%s", key_sql]
    params: list[Any] = [org_id, graph_id, node.label, *key_params]
    # Aligned with `params` (see `Statement.param_columns`): the four leading
    # bindings are the record's own scope/key columns, then one entry per
    # parameter the column's value expands to — a `_SqlExpr` can expand to
    # several, which is why the name is repeated rather than zipped per column.
    # ⛔ `key` IS A `_SqlExpr` TOO (#9956) and can expand to SEVEN parameters (a
    # resolved `:Source` key is a `COALESCE(<6-param subquery>, %s)`), so its
    # name must be repeated `len(key_params)` times. Seeding it ONCE misaligned
    # every later name: measured on a `SourceCreated` plan, 20 params against 14
    # names, `url_aliases` reported against a `graph_id` and the real `jsonb`
    # parameter unnamed — i.e. defect 2 re-created on the one table that carries
    # the most `jsonb` columns (`tests/test_9548_...::
    # test_every_statement_s_param_columns_align_with_its_params` pins it).
    param_columns: list[str] = ["org_id", "graph_id", "node_label",
                               *(["node_key"] * len(key_params))]
    for column, value in col_values.items():
        fragment, values = _render_value(
            value if isinstance(value, _SqlExpr)
            else _jsonb_or_scalar(column, value))
        placeholders_list.append(fragment)
        params.extend(values)
        param_columns.extend([column] * len(values))
    placeholders_list.append("%s")
    params.append(json.dumps(tail))
    param_columns.append("props")
    placeholders = ", ".join(placeholders_list)
    # IDEMPOTENCE, stated once: re-applying the same record writes the same
    # absolute values onto the same row. A second replay of the journal
    # therefore produces the same record (Interface A's second clause).
    # FIDELITY: the `props` tail is MERGED, not replaced — the graph fold
    # applies an open-set tail with `SET n += $props` (entities.py), so a
    # partial carrier (a second `SessionRecorded`, a `SourceVersioned`) that
    # omitted a prop an earlier record landed would otherwise drop it from the
    # record while the graph preserved it.
    # ⛔ #15735 review P2: `_upsert_source` ON MATCH never rewrites `s.url`
    # (repeat URL variants append to `urlAliases` and leave the stored `url`
    # intact). Overwriting `source.url` with `EXCLUDED.url` on conflict would
    # make a variant re-registration diverge between graph and Postgres.
    # Registration also preserves the raw source kind. Only revisions
    # change it. Keep the matching inference too. A supplied concept
    # or a revised document genre remains independent.
    # #16333: a `DocumentCreated` is a PARTIAL update in the graph fold — its
    # fixed clause COALESCEs the stored value when the incoming field is NULL
    # (and `contentHash` preserves on BOTH NULL and "", because the fold gates
    # on `$ch IS NULL OR $ch = ''`). Without the same rule here a title re-emit
    # that omits metadata erases it from `public.source` while the live graph
    # and journal replay keep it. `""` still clears where the fold's coalesce
    # lets it (summary/session_id/…) — only `content_hash` treats empty as
    # absent. `about_entities`/`updated_at` are deliberately excluded: the fold
    # writes them as edges/server-managed values, not as preserve-on-NULL
    # properties. `version` is not preserve-on-NULL either: it follows the
    # `_upsert_document` §4.6 ordinal rule (1 on create, +1 on a content-hash
    # change), matching `content_hash`.
    _DOC_PRESERVE_ON_NULL = frozenset({
        "title", "document_kind", "format", "topics", "summary",
        "session_id", "source_path", "needs_extraction",
        "document_knowledge_domain", "authored_by", "owned_by",
        "managed_by", "governing_agreement", "domain", "created_at",
    })

    _ev_stale_sql: str | None = None
    _ev_merged_props: str | None = None
    _ev_is_analytic: str | None = None
    _ev_term_statuses_sql = ""
    if node.table == "event" and not insert_only:
        from tortoise.live import TERMINAL_EXCLUDED_STATUSES

        _ev_term_statuses_sql = ", ".join(
            f"'{s}'" for s in sorted(TERMINAL_EXCLUDED_STATUSES)
        )
        _ev_stale_sql, _ev_merged_props, _ev_is_analytic = _pg_analytic_event_sql(
            "event.props",
            "EXCLUDED.props",
            is_event_recorded=True,
            cur_event_status_sql="event.event_status",
            inc_event_status_sql="EXCLUDED.event_status",
        )

    def assignment(column: str) -> str:
        if subject_registration is not None and column == "name":
            return "name = COALESCE(subject.name, EXCLUDED.name)"
        if subject_registration is not None and column == "embedding":
            return ("embedding = CASE "
                    "WHEN subject.name IS NULL OR subject.name = EXCLUDED.name "
                    "THEN COALESCE(EXCLUDED.embedding, subject.embedding) "
                    "ELSE subject.embedding END")
        if node.table == "event" and _ev_stale_sql is not None:
            if column == "event_status" and _ev_is_analytic is not None:
                return (
                    f"event_status = CASE WHEN {_ev_stale_sql} OR ({_ev_is_analytic} "
                    f"AND coalesce(event.event_status, '') IN ({_ev_term_statuses_sql}) "
                    f"AND coalesce(EXCLUDED.event_status, '') NOT IN ({_ev_term_statuses_sql})) "
                    "THEN event.event_status ELSE EXCLUDED.event_status END"
                )
            return f"{column} = CASE WHEN {_ev_stale_sql} THEN event.{column} ELSE EXCLUDED.{column} END"
        if node.table == "session" and column in (
                "commit_count", "draft_count", "value_nodes_created"):
            # A delayed snapshot of cumulative commit totals cannot undo a later commit.
            return f"{column} = GREATEST(session.{column}, EXCLUDED.{column})"
        if node.table == "session" and column == "actor_user_id":
            # A later commit can update a session without changing who created it.
            return "actor_user_id = COALESCE(session.actor_user_id, EXCLUDED.actor_user_id)"
        if column == "created_at" and node.table in ("object", "subject", "session"):
            # First creation time is first-wins on the live fold
            # (`coalesce(existing, incoming)`); adopt only when a legacy/stub row lacks it.
            return f"created_at = COALESCE({node.table}.created_at, EXCLUDED.created_at)"
        if node.table == "source":
            if document and column == "document_kind" and isinstance(col_values[column], _SqlExpr):
                return "document_kind = COALESCE(source.document_kind, EXCLUDED.document_kind)"
            if column in ("url", "canonical_url", "source_kind"):
                return f"{column} = COALESCE(NULLIF(source.{column}, ''), EXCLUDED.{column})"
            if document and col_values.get("document_kind") == "transcript" and (
                    column == "document_kind" or
                    (column == "genre_concept_id" and "_skos_genre_auto" in col_values)):
                # Match the document writer's metered-genre guard (#5140).
                return (f"{column} = CASE WHEN source.document_kind <> 'transcript' "
                        f"THEN source.{column} ELSE EXCLUDED.{column} END")
            if column == "kind_concept_id" and "_skos_kind_auto" in col_values:
                # A retained, unmapped raw kind must stay unmapped even
                # when the incoming document default has a known concept.
                return ("kind_concept_id = CASE WHEN NULLIF(source.source_kind, '') IS NULL "
                        "OR source.source_kind = EXCLUDED.source_kind "
                        "THEN COALESCE(source.kind_concept_id, EXCLUDED.kind_concept_id) "
                        "ELSE source.kind_concept_id END")
            if column == "stub_completion":
                # First stated arm wins, and an UNSTATED (NULL) legacy row
                # KEEPS its unknown marker: a later capture record must not
                # flip NULL -> TRUE and suppress creator-only defaults the
                # legacy row's live node may hold (#9710 review). A creator
                # arm (FALSE) is still adopted when the row has no statement
                # of the fact yet; a stated TRUE/FALSE never flips.
                return ("stub_completion = CASE "
                        "WHEN source.stub_completion IS NOT NULL "
                        "THEN source.stub_completion "
                        "WHEN EXCLUDED.stub_completion IS FALSE THEN FALSE "
                        "ELSE NULL END")
            if document and column == "content_hash":
                return ("content_hash = COALESCE(NULLIF(EXCLUDED.content_hash, ''), "
                        "source.content_hash)")
            if document and column == "version":
                if "content_hash" in col_values:
                    return (
                        "version = CASE "
                        "WHEN EXCLUDED.content_hash IS NULL OR EXCLUDED.content_hash = '' "
                        "THEN COALESCE(source.version, 1) "
                        "WHEN source.content_hash IS NULL OR source.content_hash = '' "
                        "OR source.content_hash <> EXCLUDED.content_hash "
                        "THEN COALESCE(source.version, 0) + 1 "
                        "ELSE COALESCE(source.version, 1) END"
                    )
                return "version = COALESCE(source.version, 1)"
            if document and column in _DOC_PRESERVE_ON_NULL:
                return f"{column} = COALESCE(EXCLUDED.{column}, source.{column})"
        return f"{column} = EXCLUDED.{column}"

    updates = ", ".join(assignment(_node_column_sql(c)) for c in col_values)
    if updates:
        updates += ", "
    merged = (
        _ev_merged_props
        if _ev_merged_props is not None
        else _merged_props(node.table, f"{node.table}.props || EXCLUDED.props", col_values, tail)
    )
    if subject_registration is not None:
        incoming = "EXCLUDED.props"
        if "canonical_name" in tail:
            incoming += (
                " - CASE WHEN subject.props->>'canonical_name' IS NULL THEN ARRAY[]::text[] "
                "ELSE ARRAY['canonical_name'] END"
            )
            merged = f"subject.props || ({incoming})"
        if subject_registration.get("aliases"):
            # Only the alias patch may replace stored fields. An empty patch is a no-op.
            aliases = _subject_alias_merge(subject_registration)
            merged = (
                f"subject.props || ({incoming} - 'aliases' - 'aliasSources' - '_aliasText') "
                f"|| {aliases.sql}"
            )
            params.extend(aliases.params)
            param_columns.extend(["props"] * len(aliases.params))
    updates += f"props = {merged}"
    source = f"VALUES ({placeholders})"
    where: list[str] = []
    if skip_unbound:
        where.append(f"{key_sql} IS NOT NULL")
    if gate is not None:
        where.append(gate.sql)
    if where:
        source = f"SELECT {placeholders} WHERE " + " AND ".join(where)
        if skip_unbound:
            params.extend(key_params)
            param_columns.extend(["node_key"] * len(key_params))
        if gate is not None:
            params.extend(gate.params)
            param_columns.extend([""] * len(gate.params))
    sql = (
        f"INSERT INTO public.{node.table} ({', '.join(map(_node_column_sql, columns))}) "
        f"{source} "
        "ON CONFLICT (org_id, graph_id, node_key) "
        + ("DO NOTHING" if insert_only else f"DO UPDATE SET {updates}")
    )
    # An expression with its own bindings makes positional attribution
    # ambiguous (#10620). SQL literals like the inference flags consume no
    # parameters and are already omitted from param_columns.
    exact = not isinstance(key, _SqlExpr) and not any(
        isinstance(value, _SqlExpr) and value.params for value in col_values.values())
    # ⛔ BOTH fields are named, never positional. `Statement` carries `sql, params,
    # param_columns, columns` — the fold's #9956 field is THIRD and main's #10620
    # field is FOURTH — so the pre-re-integration spelling (`Statement(sql, params,
    # <columns>)`, correct on main where `columns` WAS third) silently bound main's
    # column list into `param_columns` and left `columns` None: main's
    # value-withholding and the fold's per-parameter naming were both dead, and
    # `tests/test_record_searchkeys_10620.py` reds 4 pins on it.
    return Statement(sql, tuple(params),
                     param_columns=tuple(param_columns),
                     columns=tuple(param_columns) if exact else None)


@dataclass(frozen=True)
class _InsertOnlyEventStatement(Statement):
    """An Option B-tx insert-only Event statement (`ON CONFLICT DO NOTHING`)."""

    event_id: str = ""


def _prefer_source_id(org_id: str, graph_id: str, key: str, fallback: _SqlExpr) -> _SqlExpr:
    """An indexed stable identity precedes a potentially ambiguous address."""
    return _SqlExpr(
        "COALESCE((SELECT node_key FROM public.source "
        f"WHERE org_id = %s AND graph_id = %s AND node_key = %s), {fallback.sql})",
        (org_id, graph_id, key, *fallback.params),
    )


def _source_raw_owner(org_id: str, graph_id: str, ref: str, mint: _SqlExpr | None = None) -> _SqlExpr:
    """Only a genuine miss permits minting. Multiple raw owners are a refusal."""
    missing = mint or _SqlExpr("NULL")
    return _SqlExpr(
        f"(SELECT CASE count(*) WHEN 0 THEN {missing.sql} WHEN 1 THEN min(node_key) END "
        "FROM public.source WHERE org_id = %s AND graph_id = %s AND url = %s)",
        (*missing.params, org_id, graph_id, ref),
    )


def _source_mutation_target(org_id: str, graph_id: str, key: str) -> _SqlExpr:
    """Match the stable ID first, then one unambiguous raw URL in this graph."""
    return _prefer_source_id(org_id, graph_id, key, _source_raw_owner(org_id, graph_id, key))


@dataclass(frozen=True)
class _SourceAllocation:
    """Offset within a batch whose absolute positions have yet to be issued."""

    offset: int


class _SourceDecision(Statement):
    """Return the exact owner used by the following allocated Source mutation."""


class _SessionDecision(Statement):
    """Record one Session delivery decision and publish it transaction-locally."""


@dataclass(frozen=True)
class _RelationUpsertStatement(Statement):
    """A relation INSERT that names the edge it was asked to materialize.

    Carried so `replay` can report a 0-row insert: the SQL joins both resolved
    endpoints, so a missing endpoint (or an ambiguous legacy untyped id) lands
    no row BY DESIGN. Silence there is indistinguishable from a true absence;
    the warning names the edge type, endpoints and labels instead.
    """

    rel_type: str = ""
    src_id: str = ""
    tgt_id: str = ""
    src_label: str | None = None
    tgt_label: str | None = None


def _source_edit_statements(
    org_id: str, graph_id: str, key: str, record: Mapping[str, Any],
    col_values: Mapping[str, Any], tail: Mapping[str, Any], position: int | _SourceAllocation | None,
) -> list[Statement]:
    """Bind once, including a rejected resolution, then patch only that ID.

    Both statements run inside the replay transaction. A concurrent inserter
    waits at the unique key and reads the winner in the next statement.
    The journal still performs its own collision check after the mutation.
    """
    if record.get("_source_id_bound") is True:
        # Current SDK edits name the ID read from the successful write.
        # A missing ID is a miss, even on the first projection of this edit.
        return [_patch_statement(org_id, graph_id, Node("source", "Source", "id"),
                                 key, col_values, tail, bound=_SqlExpr("%s", (key,)))]
    statements, bound = _bind_source_owner(
        org_id, graph_id, record, position, _source_mutation_target(org_id, graph_id, key),
    )
    # The Source triggers synchronize both edges from the effective row.
    statements.append(_patch_statement(org_id, graph_id, Node("source", "Source", "id"),
                                       key, col_values, tail, bound=bound))
    return statements


def _bind_source_owner(
    org_id: str, graph_id: str, record: Mapping[str, Any],
    position: int | _SourceAllocation | None, target: _SqlExpr, *, registration: bool = False,
) -> tuple[list[Statement], _SqlExpr]:
    """Bind a registration or edit before applying it in the same transaction."""
    from tortoise.source_identity import source_edit_identity

    identity = source_edit_identity(record, registration=registration)
    digest = identity.digest
    numbered = isinstance(position, int)
    edit_key = f"seq:{position}" if numbered else digest
    available = _SqlExpr("")
    if numbered:
        # Only a NEW journal position can acquire a decision. Replaying
        # a pre-binding row must leave the original gap visible, including
        # when the anonymous read-back no longer carries the event ID.
        available = _SqlExpr(
            "WHERE NOT EXISTS (SELECT 1 FROM public.journal_event "
            "WHERE org_id = %s AND graph_id = %s AND seq = %s) ",
            (org_id, graph_id, position),
        )
    # Each issued position needs its own evidence, even when its owner is
    # NULL. A later successful edit at the same instant cannot supply it.
    unaccounted = None
    if position is None and not record.get("ts") and not record.get("event_id"):
        # Without either identifier even the original capture time is unknown.
        target = _SqlExpr(
            "CASE WHEN NOT EXISTS (SELECT 1 FROM public.journal_event WHERE org_id = %s AND graph_id = %s "
            f"AND event_type = %s AND payload = %s::jsonb) THEN {target.sql} END",
            (org_id, graph_id, record.get("type"), journal_payload(record, org_id=org_id, graph_id=graph_id), *target.params),
        )
    elif position is None:
        # A historical journal can supply its own timestamp and omit the ID.
        # For an undated original, any unbound occurrence is ambiguous.
        unaccounted = _SqlExpr(
            "EXISTS (SELECT 1 FROM public.journal_event j "
            "WHERE org_id = %s AND graph_id = %s AND event_type = %s AND payload = %s::jsonb "
            "AND (%s::timestamp IS NULL OR recorded_at = %s::timestamp AT TIME ZONE 'UTC') "
            "AND NOT EXISTS (SELECT 1 FROM public.source_edit_binding b "
            "WHERE b.org_id = j.org_id AND b.graph_id = j.graph_id AND b.edit_key = 'seq:' || j.seq))",
            (org_id, graph_id, record.get("type"), journal_payload(record, org_id=org_id, graph_id=graph_id), identity.instant, identity.instant),
        )
        if record.get("event_id"):
            # A known ID has its own binding. Only a new resolution is unsafe.
            target = _SqlExpr(f"CASE WHEN NOT {unaccounted.sql} THEN {target.sql} END",
                              (*unaccounted.params, *target.params))
    if not numbered or record.get("event_id"):
        # Never resolve a numbered edit again when reading back its payload.
        target = _SqlExpr(
            f"(SELECT CASE WHEN count(*) = 0 THEN {target.sql} "
            "WHEN count(owner_id) = count(*) AND min(owner_id) = max(owner_id) THEN min(owner_id) END "
            "FROM public.source_edit_binding WHERE org_id = %s AND graph_id = %s "
            "AND digest = %s)",
            (*target.params, org_id, graph_id, digest),
        )
    if unaccounted and not record.get("event_id"):
        # Even one unknown historical owner makes the journal alias unsafe.
        target = _SqlExpr(f"CASE WHEN NOT {unaccounted.sql} THEN {target.sql} END",
                          (*unaccounted.params, *target.params))
    statements = [Statement(
        "INSERT INTO public.source_edit_binding (org_id, graph_id, edit_key, digest, owner_id) "
        f"SELECT %s, %s, %s, %s, {target.sql} {available.sql}ON CONFLICT DO NOTHING",
        (org_id, graph_id, edit_key, digest, *target.params, *available.params),
    )]
    if numbered and record.get("event_id"):
        # A journal-only fold may have bound this position before seeing
        # its event ID. Recover that ID from the original decision, never
        # from the current URL. Remember a gap as a refusal for the ID
        # without filling the missing position or changing a known ID.
        statements.append(Statement(
            "INSERT INTO public.source_edit_binding (org_id, graph_id, edit_key, digest, owner_id) "
            "SELECT %s, %s, %s, %s, (SELECT owner_id FROM public.source_edit_binding "
            "WHERE org_id = %s AND graph_id = %s AND edit_key = %s) "
            "WHERE NOT EXISTS (SELECT 1 FROM public.source_edit_binding "
            "WHERE org_id = %s AND graph_id = %s AND digest = %s) ON CONFLICT DO NOTHING",
            (org_id, graph_id, digest, digest, org_id, graph_id, edit_key, org_id, graph_id, digest),
        ))
    if not numbered:
        # Recheck after INSERT. Even a previously unambiguous delivery can
        # now match multiple numbered edits with different original owners.
        bound = _SqlExpr(
            "(SELECT min(owner_id) FROM public.source_edit_binding WHERE org_id = %s AND graph_id = %s "
            "AND digest = %s HAVING count(owner_id) = count(*) AND min(owner_id) = max(owner_id))",
            (org_id, graph_id, digest),
        )
        if unaccounted and not record.get("event_id"):
            # ON CONFLICT can preserve a newer binding for this same alias.
            bound = _SqlExpr(f"CASE WHEN NOT {unaccounted.sql} THEN {bound.sql} END",
                             (*unaccounted.params, *bound.params))
    else:
        bound = _source_bound_id(org_id, graph_id, edit_key)
    if isinstance(position, _SourceAllocation):
        # Freeze the aggregate *before* the mutation. The bare alias can
        # still name A when the aggregate refused A and B, and a later
        # event in this batch can change that aggregate again. Use the
        # same transaction-local value for every statement of this event.
        statements.append(_SourceDecision(
            "SELECT %s, %s, NULLIF(set_config('app.source_owner', "
            f"coalesce({bound.sql}, ''), true), '')",
            (position.offset, digest, *bound.params),
        ))
        bound = _SqlExpr("NULLIF(current_setting('app.source_owner'), '')")
    _bind_journal_time(statements, org_id, graph_id, record, position, edit_key, identity,
                       bound.sql if isinstance(position, _SourceAllocation) else "owner_id")
    return statements, bound


def _bind_allocated_sources(
    cursor: Any, decisions: list[tuple[int, str, str | None]], org_id: str, graph_id: str, first: int,
) -> None:
    """Copy each Source decision, including refusals, to its fresh journal position."""
    if decisions:
        offsets, digests, owners = zip(*decisions, strict=True)
        cursor.execute(
            "INSERT INTO public.source_edit_binding (org_id, graph_id, edit_key, digest, owner_id) "
            "SELECT %s, %s, issued.key, issued.digest, issued.owner_id "
            "FROM unnest(%s::text[], %s::text[], %s::text[]) issued(key, digest, owner_id)",
            (org_id, graph_id, [f"seq:{first + i}" for i in offsets], list(digests), list(owners)),
        )


def _bind_journal_time(
    statements: list[Statement], org_id: str, graph_id: str, record: Mapping[str, Any],
    position: int | _SourceAllocation | None, edit_key: str, identity: SourceEditIdentity, owner_sql: str,
) -> None:
    """Retain every original decision, including NULL, for anonymous read-back."""
    if identity.journal_alias:
        # Also record unpositioned deliveries. An anonymous retry can only
        # use this alias when all identified deliveries agree on one owner.
        alias = "%s::text"
        params: tuple[Any, ...] = (identity.journal_alias,)
    elif position is not None and not record.get("ts"):
        # Undated deliveries get transaction time or the previously consumed
        # position's actual journal timestamp, even on an allocated retry.
        instant = "now()"
        params = (identity.prefix,)
        if isinstance(position, int):
            instant = ("COALESCE((SELECT recorded_at FROM public.journal_event "
                       "WHERE org_id = %s AND graph_id = %s AND seq = %s), now())")
            params += (org_id, graph_id, position)
        alias = f"""%s || to_char({instant} AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US')"""
    else:
        return
    statements.append(Statement(
        "INSERT INTO public.source_edit_binding (org_id, graph_id, edit_key, digest, owner_id) "
        # Allocation uses the frozen aggregate, including NULL when the
        # bare digest names A but another position names B. A refusal must
        # survive even if an earlier edit in this transaction used the same time.
        "SELECT org_id, graph_id, edit_key || ':' || alias || "
        "CASE WHEN decided IS NULL THEN ':refused' ELSE '' END, alias, decided FROM ("
        f"SELECT *, {alias} AS alias, {owner_sql} AS decided "
        "FROM public.source_edit_binding WHERE org_id = %s AND graph_id = %s AND edit_key = %s "
        ") AS original ON CONFLICT DO NOTHING",
        (*params, org_id, graph_id, edit_key),
    ))


def _source_bound_id(org_id: str, graph_id: str, edit_key: str) -> _SqlExpr:
    return _SqlExpr(
        "(SELECT owner_id FROM public.source_edit_binding WHERE org_id = %s AND graph_id = %s AND edit_key = %s)",
        (org_id, graph_id, edit_key),
    )


def _session_allow_new_sql(
    org_id: str, graph_id: str, record: Mapping[str, Any], session_id: str,
    digest: str, position: int | _SourceAllocation | None,
) -> _SqlExpr:
    """SQL predicate: may this delivery apply the first time it is recorded?

    Numbered positions are ordered against later applied bindings and later
    genuine journal deliveries (so an upgrade retry of an old record cannot
    revive/delete a newer incarnation), and against an earlier copy of the same
    journal delivery (a retry appended at a fresh position with no binding row
    yet).  Allocated/unpositioned deliveries use their deterministic digest as
    identity, so a repeated delivery is refused once any binding for that
    digest exists.

    A dated (or identified) delivery has a stable identity across positions, so
    an identical earlier delivery is a retry.  An anonymous UNDATED delivery
    has only its payload, so numbered order is its identity: a later position
    is a legitimate re-capture (e.g. the #7951 bare re-capture journal).
    """
    from tortoise.source_identity import session_edit_identity

    identity = session_edit_identity(record)
    # Only an anonymous undated retry can match the alias of a stored
    # identified delivery. For every other digest the OR would force a scan
    # of the entire graph instead of probing the digest index (#17162).
    binding_match = "b.digest = %s"
    binding_params = (digest,)
    if digest == identity.undated_alias:
        undated_suffix = hashlib.sha256(b"").hexdigest()
        binding_match = (
            "(b.digest = %s OR (length(b.digest) = 129 "
            "AND substr(b.digest, 65, 1) = ':' "
            f"AND substr(b.digest, 1, 65) || '{undated_suffix}' = %s))"
        )
        binding_params = (digest, digest)

    numbered = isinstance(position, int)
    if not numbered:
        sql = (
            "NOT EXISTS (SELECT 1 FROM public.session_delivery_binding b "
            "WHERE b.org_id = %s AND b.graph_id = %s AND "
            + binding_match + ")"
        )
        params: list[Any] = [org_id, graph_id, *binding_params]
        # The partial index `idx_journal_event_session_lifecycle` is on
        # LEAKPROOF columns only and is predicated on the literal event-type
        # pair, so the query must spell that literal IN list itself (a bound
        # `j.event_type = %s` cannot prove the partial predicate), and a known
        # instant is compared directly (an `IS NULL OR` wrapper leaves
        # recorded_at unusable in the Index Cond).
        recorded_at = (
            "AND j.recorded_at = %s::timestamp AT TIME ZONE 'UTC' "
            if identity.instant is not None else ""
        )
        recorded_at_params: tuple[Any, ...] = (
            (identity.instant,) if identity.instant is not None else ()
        )
        if not record.get("event_id"):
            # The journal drops event_id, so a payload match is a delivery
            # identity only for an anonymous record; an identified record's
            # identity (its event_id) is checked by the binding digest above.
            # A bound journal row belongs to a known delivery and must not
            # refuse a genuinely new anonymous one.
            sql += (
                " AND NOT EXISTS (SELECT 1 FROM public.journal_event j "
                "WHERE j.org_id = %s AND j.graph_id = %s "
                "AND j.event_type IN ('SessionRecorded', 'SessionDeleted') "
                "AND j.event_type = %s "
                "AND j.payload = %s::jsonb "
                + recorded_at
                + "AND NOT EXISTS (SELECT 1 FROM public.session_delivery_binding jb "
                "WHERE jb.org_id = %s AND jb.graph_id = %s "
                "AND jb.edit_key = 'seq:' || j.seq))"
            )
            params.extend((org_id, graph_id, record.get("type"),
                           journal_payload(record, org_id=org_id, graph_id=graph_id), *recorded_at_params,
                           org_id, graph_id))
        else:
            # An identified retry during the pre-binding upgrade window has
            # no binding digest yet. Only an UNBOUND journal row is evidence
            # of that pre-binding delivery; a bound row belongs to a known
            # event_id and must not refuse a genuinely new incarnation.
            sql += (
                " AND NOT EXISTS (SELECT 1 FROM public.journal_event j "
                "WHERE j.org_id = %s AND j.graph_id = %s "
                "AND j.event_type IN ('SessionRecorded', 'SessionDeleted') "
                "AND j.event_type = %s "
                "AND j.payload = %s::jsonb "
                + recorded_at
                + "AND NOT EXISTS (SELECT 1 FROM public.session_delivery_binding b "
                "WHERE b.org_id = %s AND b.graph_id = %s "
                "AND b.edit_key = 'seq:' || j.seq))"
            )
            params.extend((org_id, graph_id, record.get("type"),
                           journal_payload(record, org_id=org_id, graph_id=graph_id), *recorded_at_params,
                           org_id, graph_id))
        return _SqlExpr(sql, tuple(params))

    payload = journal_payload(record, org_id=org_id, graph_id=graph_id)
    instant = identity.instant
    event_type = record.get("type")
    identified = bool(record.get("event_id"))
    positional_only = instant is None and not identified
    clauses: list[str] = []
    params: list[Any] = []

    def add(sql: str, *values: Any) -> None:
        clauses.append(sql)
        params.extend(values)

    add(
        "NOT EXISTS (SELECT 1 FROM public.session_delivery_binding b "
        "WHERE b.org_id = %s AND b.graph_id = %s AND b.session_id = %s "
        "AND b.seq IS NOT NULL AND b.seq > %s AND b.applied)",
        org_id, graph_id, session_id, position,
    )
    # An applied unpositioned delivery is newer than every numbered position.
    # When this numbered position ALREADY carries a journal row (a pre-binding
    # historical delivery replayed at its own position), it must not override
    # that unpositioned state; a genuinely new numbered delivery is not yet in
    # journal_event when its binding is evaluated.
    add(
        "NOT EXISTS (SELECT 1 FROM public.session_delivery_binding u "
        "WHERE u.org_id = %s AND u.graph_id = %s AND u.session_id = %s "
        "AND u.seq IS NULL AND u.applied AND u.edit_key = u.digest "
        "AND NOT EXISTS (SELECT 1 FROM public.session_delivery_binding c "
        "WHERE c.org_id = %s AND c.graph_id = %s AND c.digest = u.digest "
        "AND c.seq IS NOT NULL AND c.applied) "
        "AND EXISTS (SELECT 1 FROM public.journal_event j "
        "WHERE j.org_id = %s AND j.graph_id = %s AND j.seq = %s "
        "AND j.event_type IN ('SessionRecorded', 'SessionDeleted')))",
        org_id, graph_id, session_id, org_id, graph_id,
        org_id, graph_id, position,
    )
    if positional_only:
        add(
            "NOT EXISTS (SELECT 1 FROM public.journal_event j "
            "WHERE j.org_id = %s AND j.graph_id = %s AND j.seq > %s "
            "AND j.event_type IN ('SessionRecorded', 'SessionDeleted') "
            "AND (j.payload->>'id') = %s)",
            org_id, graph_id, position, session_id,
        )
    else:
        add(
            "NOT EXISTS (SELECT 1 FROM public.journal_event j "
            "WHERE j.org_id = %s AND j.graph_id = %s AND j.seq > %s "
            "AND j.event_type IN ('SessionRecorded', 'SessionDeleted') "
            "AND (j.payload->>'id') = %s "
            "AND NOT EXISTS (SELECT 1 FROM public.journal_event k "
            "WHERE k.org_id = %s AND k.graph_id = %s "
            "AND k.seq < j.seq AND k.event_type = j.event_type "
            "AND k.event_type IN ('SessionRecorded', 'SessionDeleted') "
            "AND k.payload = j.payload "
            + ("AND k.recorded_at = j.recorded_at " if instant is not None else "")
            + "))",
            org_id, graph_id, position, session_id, org_id, graph_id,
        )
    if not positional_only:
        recorded_at = (
            "AND j.recorded_at = %s::timestamp AT TIME ZONE 'UTC' "
            if instant is not None else ""
        )
        recorded_at_params: tuple[Any, ...] = (
            (instant,) if instant is not None else ()
        )
        if not identified:
            add(
                "NOT EXISTS (SELECT 1 FROM public.journal_event j "
                "WHERE j.org_id = %s AND j.graph_id = %s AND j.seq < %s "
                "AND j.event_type IN ('SessionRecorded', 'SessionDeleted') "
                "AND j.event_type = %s AND j.payload = %s::jsonb "
                + recorded_at + ")",
                org_id, graph_id, position, event_type, payload,
                *recorded_at_params,
            )
        else:
            # Identified retry in the pre-binding upgrade window: match only
            # an UNBOUND earlier journal row (a bound row belongs to a known
            # event_id and must not refuse a genuinely new incarnation).
            add(
                "NOT EXISTS (SELECT 1 FROM public.journal_event j "
                "WHERE j.org_id = %s AND j.graph_id = %s AND j.seq < %s "
                "AND j.event_type IN ('SessionRecorded', 'SessionDeleted') "
                "AND j.event_type = %s AND j.payload = %s::jsonb "
                + recorded_at
                + "AND NOT EXISTS (SELECT 1 FROM public.session_delivery_binding b "
                "WHERE b.org_id = %s AND b.graph_id = %s "
                "AND b.edit_key = 'seq:' || j.seq))",
                org_id, graph_id, position, event_type, payload,
                *recorded_at_params, org_id, graph_id,
            )
        add(
            "NOT EXISTS (SELECT 1 FROM public.session_delivery_binding b "
            "WHERE b.org_id = %s AND b.graph_id = %s AND "
            + binding_match + " "
            "AND b.edit_key <> %s)",
            org_id, graph_id, *binding_params, f"seq:{position}",
        )
    else:
        # Anonymous undated re-capture keeps positional identity (#7951),
        # except when an applied UNPOSITIONED delivery exists: then a
        # same-digest numbered retry must not resurrect old state — the
        # identity may live in a binding row OR only in the journal (the
        # pre-binding upgrade window).
        add(
            "NOT EXISTS (SELECT 1 FROM public.session_delivery_binding b "
            "WHERE b.org_id = %s AND b.graph_id = %s AND "
            + binding_match + " "
            "AND b.edit_key <> %s "
            "AND EXISTS (SELECT 1 FROM public.session_delivery_binding u "
            "WHERE u.org_id = %s AND u.graph_id = %s AND u.session_id = %s "
            "AND u.seq IS NULL AND u.applied AND u.edit_key = u.digest "
            "AND NOT EXISTS (SELECT 1 FROM public.session_delivery_binding c "
            "WHERE c.org_id = %s AND c.graph_id = %s AND c.digest = u.digest "
            "AND c.seq IS NOT NULL AND c.applied)))",
            org_id, graph_id, *binding_params, f"seq:{position}",
            org_id, graph_id, session_id, org_id, graph_id,
        )
        add(
            "NOT EXISTS (SELECT 1 FROM public.journal_event j "
            "WHERE j.org_id = %s AND j.graph_id = %s AND j.seq < %s "
            "AND j.event_type IN ('SessionRecorded', 'SessionDeleted') "
            "AND j.event_type = %s AND j.payload = %s::jsonb "
            "AND NOT EXISTS (SELECT 1 FROM public.session_delivery_binding jb "
            "WHERE jb.org_id = %s AND jb.graph_id = %s "
            "AND jb.edit_key = 'seq:' || j.seq) "
            "AND EXISTS (SELECT 1 FROM public.session_delivery_binding u "
            "WHERE u.org_id = %s AND u.graph_id = %s AND u.session_id = %s "
            "AND u.seq IS NULL AND u.applied AND u.edit_key = u.digest "
            "AND NOT EXISTS (SELECT 1 FROM public.session_delivery_binding c "
            "WHERE c.org_id = %s AND c.graph_id = %s AND c.digest = u.digest "
            "AND c.seq IS NOT NULL AND c.applied)))",
            org_id, graph_id, position, event_type, payload,
            org_id, graph_id,
            org_id, graph_id, session_id, org_id, graph_id,
        )
    return _SqlExpr(" AND ".join(clauses), tuple(params))


def _session_replay_ok_sql(
    org_id: str, graph_id: str, session_id: str, position: int,
    instant: str | None, *, positional_only: bool = False,
) -> _SqlExpr:
    """SQL predicate: re-applying the latest numbered delivery is idempotent."""
    clauses: list[str] = []
    params: list[Any] = []

    def add(sql: str, *values: Any) -> None:
        clauses.append(sql)
        params.extend(values)

    add(
        "NOT EXISTS (SELECT 1 FROM public.session_delivery_binding b "
        "WHERE b.org_id = %s AND b.graph_id = %s AND b.session_id = %s "
        "AND b.seq IS NOT NULL AND b.seq > %s AND b.applied)",
        org_id, graph_id, session_id, position,
    )
    # An applied unpositioned delivery is newer than any numbered position:
    # an own-position replay must not roll its state back. An allocated
    # delivery's seq-NULL receipt has a positioned copy of the same digest
    # and is not an unpositioned delivery.
    add(
        "NOT EXISTS (SELECT 1 FROM public.session_delivery_binding b "
        "WHERE b.org_id = %s AND b.graph_id = %s AND b.session_id = %s "
        "AND b.seq IS NULL AND b.applied AND b.edit_key = b.digest "
        "AND NOT EXISTS (SELECT 1 FROM public.session_delivery_binding c "
        "WHERE c.org_id = %s AND c.graph_id = %s "
        "AND c.digest = b.digest AND c.seq IS NOT NULL AND c.applied) "
        "AND b.ordinal > COALESCE((SELECT cur.ordinal "
        "FROM public.session_delivery_binding cur "
        "WHERE cur.org_id = %s AND cur.graph_id = %s "
        "AND cur.edit_key = 'seq:' || %s::bigint), 0))",
        org_id, graph_id, session_id, org_id, graph_id,
        org_id, graph_id, position,
    )
    if positional_only:
        add(
            "NOT EXISTS (SELECT 1 FROM public.journal_event j "
            "WHERE j.org_id = %s AND j.graph_id = %s AND j.seq > %s "
            "AND j.event_type IN ('SessionRecorded', 'SessionDeleted') "
            "AND (j.payload->>'id') = %s)",
            org_id, graph_id, position, session_id,
        )
    else:
        add(
            "NOT EXISTS (SELECT 1 FROM public.journal_event j "
            "WHERE j.org_id = %s AND j.graph_id = %s AND j.seq > %s "
            "AND j.event_type IN ('SessionRecorded', 'SessionDeleted') "
            "AND (j.payload->>'id') = %s "
            "AND NOT EXISTS (SELECT 1 FROM public.journal_event k "
            "WHERE k.org_id = %s AND k.graph_id = %s "
            "AND k.seq < j.seq AND k.event_type = j.event_type "
            "AND k.event_type IN ('SessionRecorded', 'SessionDeleted') "
            "AND k.payload = j.payload "
            + ("AND k.recorded_at = j.recorded_at " if instant is not None else "")
            + "))",
            org_id, graph_id, position, session_id, org_id, graph_id,
        )
    return _SqlExpr(" AND ".join(clauses), tuple(params))


def _bind_session_journal_time(
    statements: list[Statement], org_id: str, graph_id: str,
    record: Mapping[str, Any], position: int | _SourceAllocation | None,
    edit_key: str, identity: Any,
) -> None:
    """Retain the anonymous journal spelling for live read-back."""
    if identity.journal_alias:
        alias = "%s::text"
        params: tuple[Any, ...] = (identity.journal_alias,)
    elif position is not None and not record.get("ts"):
        instant = "now()"
        params = (identity.prefix,)
        if isinstance(position, int):
            instant = ("COALESCE((SELECT recorded_at FROM public.journal_event "
                       "WHERE org_id = %s AND graph_id = %s AND seq = %s), now())")
            params += (org_id, graph_id, position)
        alias = f"%s || to_char({instant} AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US')"
    elif (position is None and not record.get("ts")
            and identity.undated_alias != identity.digest):
        # An unpositioned undated identified delivery: keep its anonymous
        # journal spelling as a binding row too, so digest-based record guards
        # refuse an anonymous retry of the same delivery (matching the graph
        # markers written for it).
        alias = "%s::text"
        params = (identity.undated_alias,)
    else:
        return
    statements.append(Statement(
        "INSERT INTO public.session_delivery_binding "
        "(org_id, graph_id, edit_key, digest, session_id, kind, seq, applied) "
        "SELECT %s, %s, edit_key || ':' || alias || "
        "CASE WHEN applied THEN '' ELSE ':refused' END, alias, session_id, kind, seq, applied "
        "FROM (SELECT *, " + alias + " AS alias "
        "FROM public.session_delivery_binding WHERE org_id = %s AND graph_id = %s "
        "AND edit_key = %s) AS original ON CONFLICT DO NOTHING",
        (org_id, graph_id, *params, org_id, graph_id, edit_key),
    ))


def _existing_session_sql(org_id: str, graph_id: str, session_id: str) -> _SqlExpr:
    return _SqlExpr(
        "EXISTS (SELECT 1 FROM public.session s "
        "WHERE s.org_id = %s AND s.graph_id = %s AND s.node_key = %s)",
        (org_id, graph_id, session_id),
    )


def _session_binding_plan(
    org_id: str, graph_id: str, record: Mapping[str, Any],
    position: int | _SourceAllocation | None,
) -> tuple[list[Statement], _SqlExpr | None]:
    """Bind one SessionRecorded / SessionDeleted delivery before its mutation."""
    from tortoise.source_identity import session_edit_identity

    record_type = record.get("type")
    if record_type not in ("SessionRecorded", "SessionDeleted"):
        return [], None
    node = Node("session", "Session", "id")
    session_id = _key_value(node, record, "id")
    kind = "recorded" if record_type == "SessionRecorded" else "deleted"
    identity = session_edit_identity(record)
    digest = identity.digest
    numbered = isinstance(position, int)
    edit_key = f"seq:{position}" if numbered else digest
    offset = position.offset if isinstance(position, _SourceAllocation) else None
    seq_value = position if numbered else None
    allow = _session_allow_new_sql(
        org_id, graph_id, record, session_id, digest, position,
    )
    if kind == "recorded" and record.get("recovery_terminal") is True:
        # Recovery writes the outcome of an existing Session. A delete ordered
        # ahead of that outcome takes precedence in both record and graph replay.
        existing = _existing_session_sql(org_id, graph_id, session_id)
        allow = _SqlExpr(f"({allow.sql}) AND {existing.sql}", (*allow.params, *existing.params))
    statements: list[Statement] = []
    gate = _SqlExpr("current_setting('app.session_apply', true) = '1'")
    if numbered:
        replay_ok = _session_replay_ok_sql(
            org_id, graph_id, session_id, position, identity.instant,
            positional_only=(identity.instant is None
                             and not bool(record.get("event_id"))),
        )
        # One plain INSERT (idempotent via ON CONFLICT DO NOTHING) also
        # publishes the final decision in the transaction-local GUC that the
        # mutation/narrative gates read, so those gates carry no journal
        # position and the narrative statement stays order-independent.
        sql = (
            "INSERT INTO public.session_delivery_binding "
            "(org_id, graph_id, edit_key, digest, session_id, kind, seq, applied) "
            "SELECT s.o, s.g, s.ek, s.dg, s.sv, s.kd, s.sq, "
            "CASE WHEN set_config('app.session_apply', "
            "CASE WHEN EXISTS (SELECT 1 FROM public.session_delivery_binding b "
            "WHERE b.org_id = %s AND b.graph_id = %s AND b.edit_key = %s) "
            "THEN CASE WHEN COALESCE((SELECT b.applied FROM public.session_delivery_binding b "
            "WHERE b.org_id = %s AND b.graph_id = %s AND b.edit_key = %s), false) "
            "AND (" + replay_ok.sql + ") THEN '1' ELSE '' END "
            "ELSE CASE WHEN s.ap THEN '1' ELSE '' END END, true) IS NOT NULL "
            "THEN s.ap ELSE s.ap END "
            "FROM (SELECT %s AS o, %s AS g, %s AS ek, %s AS dg, %s AS sv, "
            "%s AS kd, %s::bigint AS sq, (" + allow.sql + ") AS ap) s "
            "ON CONFLICT DO NOTHING"
        )
        params = (
            org_id, graph_id, edit_key,
            org_id, graph_id, edit_key,
            *replay_ok.params,
            org_id, graph_id, edit_key, digest, session_id, kind, seq_value,
            *allow.params,
        )
        statements.append(Statement(sql, params))
    else:
        sql = (
            "WITH allow AS (SELECT (" + allow.sql + ") AS ok), "
            "ins AS ("
            "INSERT INTO public.session_delivery_binding "
            "(org_id, graph_id, edit_key, digest, session_id, kind, seq, applied) "
            "SELECT %s, %s, %s, %s, %s, %s, %s, ok FROM allow "
            "ON CONFLICT DO NOTHING RETURNING applied), "
            "final AS ("
            "SELECT CASE WHEN EXISTS (SELECT 1 FROM ins) THEN (SELECT applied FROM ins) "
            "ELSE false END AS apply) "
            "SELECT %s, %s, %s, %s, CASE WHEN apply THEN '1' ELSE '' END, "
            "NULLIF(set_config('app.session_apply', "
            "CASE WHEN apply THEN '1' ELSE '' END, true), '') "
            "FROM final"
        )
        params = (
            *allow.params,
            org_id, graph_id, edit_key, digest, session_id, kind, seq_value,
            offset, digest, session_id, kind,
        )
        statements.append(_SessionDecision(sql, params))
    _bind_session_journal_time(
        statements, org_id, graph_id, record, position, edit_key, identity,
    )
    return statements, gate


def _bind_allocated_sessions(
    cursor: Any, decisions: list[tuple[Any, ...]], org_id: str, graph_id: str, first: int,
) -> None:
    """Copy each pre-allocation Session decision to its fresh journal position."""
    rows = [row for row in decisions if row and row[0] is not None]
    if not rows:
        return
    keys = [f"seq:{first + int(row[0])}" for row in rows]
    digests = [row[1] for row in rows]
    sessions = [row[2] for row in rows]
    kinds = [row[3] for row in rows]
    applied = [str(row[4]) == "1" for row in rows]
    cursor.execute(
        "INSERT INTO public.session_delivery_binding "
        "(org_id, graph_id, edit_key, digest, session_id, kind, seq, applied) "
        "SELECT %s, %s, issued.key, issued.digest, issued.session_id, issued.kind, "
        "issued.seq, issued.applied "
        "FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[], %s::bigint[], %s::boolean[]) "
        "AS issued(key, digest, session_id, kind, seq, applied) "
        "ON CONFLICT DO NOTHING",
        (org_id, graph_id, keys, digests, sessions, kinds,
         [first + int(row[0]) for row in rows], applied),
    )
    # The journal-alias row was written before allocation knew the ordinal;
    # copy it at the issued position too (an append-only table cannot UPDATE),
    # so a restored journal-spelling replay finds the alias marker at its own
    # position rather than a NULL-seq mismatch.
    cursor.execute(
        "INSERT INTO public.session_delivery_binding "
        "(org_id, graph_id, edit_key, digest, session_id, kind, seq, applied) "
        "SELECT %s, %s, 'seq:' || issued.seq || ':alias:' || alias_row.digest, "
        "alias_row.digest, alias_row.session_id, alias_row.kind, "
        "issued.seq, issued.applied "
        "FROM unnest(%s::text[], %s::bigint[], %s::boolean[]) "
        "AS issued(digest, seq, applied) "
        "JOIN public.session_delivery_binding alias_row "
        "ON alias_row.org_id = %s AND alias_row.graph_id = %s "
        "AND alias_row.seq IS NULL "
        "AND alias_row.digest <> issued.digest "
        "AND alias_row.edit_key IN (issued.digest || ':' || alias_row.digest, "
        "issued.digest || ':' || alias_row.digest || ':refused') "
        "ON CONFLICT DO NOTHING",
        (org_id, graph_id, digests,
         [first + int(row[0]) for row in rows], applied,
         org_id, graph_id),
    )



def _patch_statement(
    org_id: str,
    graph_id: str,
    node: Node,
    key: str,
    col_values: Mapping[str, Any],
    tail: Mapping[str, Any],
    match: tuple[str, ...] = ("node_key",),
    *, bound: _SqlExpr | None = None,
) -> Statement:
    _ev_patch_stale_sql: str | None = None
    _ev_patch_merged_props: str | None = None
    _ev_patch_is_analytic: str | None = None
    _ev_patch_term_statuses_sql = ""
    _ev_patch_inc_ev_term = False
    if node.table == "event" and (col_values or tail):
        from tortoise.live import TERMINAL_EXCLUDED_STATUSES, is_terminal_status

        _inc_ev_st_val = col_values.get("event_status")
        _ev_patch_inc_ev_term = (
            isinstance(_inc_ev_st_val, str)
            and is_terminal_status(_inc_ev_st_val, False, is_closed=None, stage_slot=None)
        )
        _ev_patch_term_statuses_sql = ", ".join(
            f"'{s}'" for s in sorted(TERMINAL_EXCLUDED_STATUSES)
        )
        _ev_patch_stale_sql, _ev_patch_merged_props, _ev_patch_is_analytic = _pg_analytic_event_sql(
            "event.props",
            "_p._inc",
            is_event_recorded=False,
            cur_event_status_sql="event.event_status",
            inc_event_status_is_terminal=_ev_patch_inc_ev_term,
        )
    sets: list[str] = []
    params: list[Any] = []
    param_columns: list[str] = []
    for column, value in col_values.items():
        fragment, values = _render_value(_jsonb_or_scalar(column, value))
        col_sql = _node_column_sql(column)
        if _ev_patch_stale_sql is not None:
            if (
                column == "event_status"
                and _ev_patch_is_analytic is not None
                and not _ev_patch_inc_ev_term
            ):
                sets.append(
                    f"{col_sql} = CASE WHEN {_ev_patch_stale_sql} OR ({_ev_patch_is_analytic} "
                    f"AND coalesce(event.event_status, '') IN ({_ev_patch_term_statuses_sql})) "
                    f"THEN event.{col_sql} ELSE {fragment} END"
                )
            else:
                sets.append(f"{col_sql} = CASE WHEN {_ev_patch_stale_sql} THEN event.{col_sql} ELSE {fragment} END")
        else:
            sets.append(f"{col_sql} = {fragment}")
        params.extend(values)
        param_columns.extend([column] * len(values))
    if _ev_patch_merged_props is not None:
        if tail:
            sets.append(f"props = {_ev_patch_merged_props}")
            params.append(json.dumps(tail))
            param_columns.append("props")
    else:
        merged = _merged_props(node.table, "props || %s::jsonb" if tail else "props", col_values, tail)
        if merged != "props":
            sets.append(f"props = {merged}")
        if tail:
            params.append(json.dumps(tail))
            param_columns.append("props")
    if not sets:
        # A patch with nothing to write is a 0-row no-op by construction; make
        # it a real statement so the caller still sees the record was consumed.
        sets.append("node_key = node_key")
    from_clause = ""
    if _ev_patch_stale_sql is not None and (col_values or tail):
        from_clause = "FROM (SELECT %s::jsonb AS _inc) AS _p " if tail else "FROM (SELECT '{}'::jsonb AS _inc) AS _p "
    written_columns = tuple(param_columns)
    params.extend((org_id, graph_id))
    param_columns.extend(("org_id", "graph_id"))
    if bound is not None:
        predicate = f"node_key = {bound.sql}"
        params.extend(bound.params)
        # A bound predicate can be a literal transaction-local GUC
        # (`current_setting(...)`, zero parameters) — extending three names
        # over zero parameters misaligned `param_columns` with `params`.
        if len(bound.params) == 1:
            param_columns.append("node_key")
        elif bound.params:
            # The third bind is a lookup key in the binding table (edit_key /
            # digest), not a column on the node table — attribute it as a
            # non-column parameter rather than naming a column that does not
            # exist on `node.table`.
            param_columns.extend(("org_id", "graph_id", *([""] * (len(bound.params) - 2))))
    elif node.table == "source":
        target, values = _render_value(_source_mutation_target(org_id, graph_id, key))
        predicate = f"node_key = {target}"
        params.extend(values)
        param_columns.extend(("org_id", "graph_id", "node_key", "org_id", "graph_id", "url"))
    else:
        params.extend([key] * len(match))
        param_columns.extend(match)
        predicate = " OR ".join(f"{c} = %s" for c in match)
        if len(match) > 1:
            predicate = f"({predicate})"
    sql = (
        f"UPDATE public.{node.table} SET {', '.join(sets)} "
        f"{from_clause}"
        f"WHERE org_id = %s AND graph_id = %s AND {predicate}"
    )
    # Both fields named — see the note in `_upsert_statement`. `param_columns` is
    # the fold's per-PARAMETER list (#9956: `sets` columns in `params` order,
    # then `props`, then the predicate's `org_id`/`graph_id`/`match`), which is
    # NOT the same thing as main's `columns` (the columns this statement
    # WRITES); a patch has both, and taking one side left the other dead.
    return Statement(sql, tuple(params),
                     param_columns=tuple(param_columns),
                     columns=written_columns)


def _delete_statement(
    org_id: str,
    graph_id: str,
    node: Node,
    key: str,
    match: tuple[str, ...] = ("node_key",),
    *,
    gate: _SqlExpr | None = None,
) -> Statement:
    predicate = " OR ".join(f"{c} = %s" for c in match)
    if len(match) > 1:
        predicate = f"({predicate})"
    gate_sql = f" AND ({gate.sql})" if gate is not None else ""
    return Statement(
        f"DELETE FROM public.{node.table} "
        f"WHERE org_id = %s AND graph_id = %s AND {predicate}{gate_sql}",
        (org_id, graph_id, *([key] * len(match)), *(() if gate is None else gate.params)),
    )


def _identity_delete_statement(
    org_id: str,
    graph_id: str,
    node: Node,
    key: str,
    match: tuple[str, ...] = ("node_key",),
    *,
    gate: _SqlExpr | None = None,
) -> Statement:
    """The FK parent's removal — the record's half of the graph's `DETACH DELETE`.

    `node_identity` is the composite-FK parent of BOTH the node row and every
    incident `relation` row, and the schema declares both FKs `ON DELETE
    CASCADE` for exactly this purpose. A bare node `DELETE` therefore left the
    identity row and each incident edge alive — the record kept edges to a node
    it had removed, while the graph's `MATCH … DETACH DELETE n` (the fold's
    `_delete_entity_by_id`) dropped the node AND its edges.

    Every node table pins `node_key = id` (#9881 for `Object`/`Subject`, #15735
    for `Source`), so a delete matches the journal id on the indexed `node_key`.
    The match column is still resolved through the table (rather than assumed)
    because a declaration may name another column (the `SessionDeleted`
    companion matches by `url`), so the identity row's key is resolved from the
    node row — which still exists at this point, because this statement MUST
    run before `_delete_statement`. The
    subquery reads the node table, so the cascade then removes that row and
    every incident relation.
    """
    predicate = " OR ".join(f"{c} = %s" for c in match)
    if len(match) > 1:
        predicate = f"({predicate})"
    gate_sql = f" AND ({gate.sql})" if gate is not None else ""
    return Statement(
        "DELETE FROM public.node_identity "
        "WHERE org_id = %s AND graph_id = %s AND node_label = %s "
        f"AND node_key IN (SELECT node_key FROM public.{node.table} "
        f"WHERE org_id = %s AND graph_id = %s AND {predicate}{gate_sql})",
        (org_id, graph_id, node.label, org_id, graph_id, *([key] * len(match)),
         *(() if gate is None else gate.params)),
    )


def _delete_statements(
    org_id: str,
    graph_id: str,
    node: Node,
    key: str,
    match: tuple[str, ...] = ("node_key",),
    cache_tier: Any = None,
    *,
    gate: _SqlExpr | None = None,
) -> list[Statement]:
    """A hard delete: the identity parent FIRST (so the subquery sees the node
    row), then the node row. The identity delete cascades the incident edges,
    matching the graph's `DETACH DELETE`; the explicit node delete is the
    child-first form and a no-op once the cascade has run.

    ``cache_tier`` is the #10017 R1 discriminator, and it exists because ONE op
    cannot mean two end-states (#3300). Absent — every producer before #10017,
    and every producer whose removal is real — the entity leaves BOTH stores.
    ``record_only`` says the graph-tier copy is what is being removed and the
    RECORD keeps the row: the graph fold still hard-deletes the node (it never
    reads this key), and the record DEMOTES the row's tier instead of deleting
    it.

    ⛔ Why the demote and not the delete (`delete_point`'s `DELETE FROM
    public.point` is the wrong shape here, and not by a little): the turns
    #10017's purge removes from the graph are the SAME rows the copy phase just
    put in the record, verified row-for-row by `tools/turn_parity_census.py`
    BEFORE the delete is allowed. Deleting them would destroy the transcript the
    purge exists to preserve — and it would happen immediately, not only on a
    later replay, because `_emit_event` hands every appended record straight to
    `record_writer.write_live_record` (the ONE production record door —
    `write_records` is the batch/replay door, not this path). The demote is also
    what keeps the two REBUILD routes agreeing: leave the row at its `graph`
    default and `rebuild_from_record` re-creates the node the journal rebuild
    correctly omits (`cache_projection.read_record_view`'s tier predicate is the
    other half).

    **OVERRIDES:** #10017 R1's recorded record-side mechanism (an
    identity-then-row `DELETE`, `record_projection.py`'s `_delete_statements`
    tier-less arm) — a tier-scoped removal's RECORD effect is a TIER DEMOTE
    (`UPDATE public.point SET cache_tier = 'record_only'`) instead. R1's
    premise, that journaling the removal "needs **no new mechanism**", holds on
    the GRAPH fold (still a hard `DETACH DELETE`, unchanged) and is wrong on the
    record fold, where it would delete the very rows the purge's census just
    verified. Recorded on the issue (#10017) as well, which is the artifact the
    lane that builds the gated purge tool reads first.

    ``record_only`` is the only value a DELETE may carry: `graph` would name a
    tier the row is not being left in, and the column exists only on
    `public.point`, so a tier-scoped delete of any other label is refused rather
    than emitted as SQL against a column that is not there.
    """
    if cache_tier is not None:
        if cache_tier != RECORD_ONLY_TIER or node.table != "point":
            raise RefusedJournalOperation(
                f"EntityMutated op='delete' on {node.label!r} carries "
                f"cache_tier={cache_tier!r}: the only tier-scoped removal is "
                f"`{RECORD_ONLY_TIER}` on a `Point` (the one table with the "
                "tier column). A `graph`-tier delete names a state the row is "
                "not left in, and any other label has no column to demote.")
        return [_tier_demote_statement(org_id, graph_id, key, match)]
    return [
        _identity_delete_statement(org_id, graph_id, node, key, match, gate=gate),
        _delete_statement(org_id, graph_id, node, key, match, gate=gate),
    ]


def _tier_demote_statement(
    org_id: str,
    graph_id: str,
    key: str,
    match: tuple[str, ...] = ("node_key",),
) -> Statement:
    """The record's half of a graph-tier removal: the row STAYS, its tier moves.

    A 0-row no-op when the record does not hold the row, which is the same
    verdict the graph fold reaches for a delete of an absent node — a removal
    record is never a creating record.
    """
    predicate = " OR ".join(f"{c} = %s" for c in match)
    if len(match) > 1:
        predicate = f"({predicate})"
    return Statement(
        "UPDATE public.point SET cache_tier = %s "
        f"WHERE org_id = %s AND graph_id = %s AND {predicate}",
        (RECORD_ONLY_TIER, org_id, graph_id, *([key] * len(match))),
    )


def _relation_coordinates(
    rel: RelationUpsert | RelationDelete,
    payload: Mapping[str, Any],
) -> tuple[str, str | None, str, str | None, str, Any]:
    """The `(rel_type, src_label, src, tgt_label, tgt, idx)` of an edge record.

    A missing endpoint label stays ``None`` — it is NOT defaulted to ``Point``.
    Legacy ``DirectEdgeCreated`` descriptors omitted the endpoint types, and
    silently filing every such id under ``public.point`` loses an Object /
    Subject link (it resolves no row) or, worse, attaches a colliding id to the
    wrong table. The caller resolves an untyped endpoint across the epistemic
    tables ONLY when exactly one table holds that id in this scope.
    """
    rel_type = payload.get(rel.rel_type_from) or payload.get("type_of_edge")
    src = payload.get(rel.src_from) or payload.get("source_id")
    tgt = payload.get(rel.tgt_from) or payload.get("target_id")
    if not isinstance(rel_type, str) or not rel_type:
        raise RecordProjectionError(
            f"edge record has no usable edge type (got {rel_type!r}) — an "
            "edge with no predicate is not a relation"
        )
    if rel_type == "uses":
        rel_type = "access"
    def _label(name: str, *keys: str) -> str | None:
        raw = next((payload[k] for k in keys if payload.get(k) not in (None, "")), None)
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise RecordProjectionError(
                f"edge record {name} must be a non-empty string when present "
                f"(got {raw!r})"
            )
        return raw
    src_label = _label("source_label", "source_label", "src_label")
    tgt_label = _label("target_label", "target_label", "tgt_label")
    if not isinstance(src, str) or not isinstance(tgt, str) or not src or not tgt:
        raise RecordProjectionError(
            f"edge record has no usable endpoints (src={src!r}, tgt={tgt!r})"
        )
    return rel_type, src_label, src, tgt_label, tgt, payload.get("idx", 0)


def _endpoint_resolution(
    org_id: str,
    graph_id: str,
    label: str,
    journal_id: str,
    alias: str = "",
    *,
    match: tuple[str, ...] | None = None,
    values: Sequence[Any] | None = None,
    order_by: str | None = None,
    prefer: tuple[str, Any] | None = None,
) -> tuple[str, list[Any]]:
    """The node row an edge endpoint addresses, keyed by the label's key column.

    The graph fold addresses an `EntityLinked` endpoint by **`id`** —
    `MATCH (t:{label} {id:$tid})` in
    `projection/entities.py::_fold_entity_linked_reason` — and that is what the
    producers emit (`sdk.py::link_entity` passes `o.id`;
    `subject_binding._resolve_target` returns `n.id`). But the RECORD's
    canonical key is each table's `node_key`, which the schema pins to `id`
    for `Object`/`Subject` (#9881; `name` is a mutable natural key and never
    the identity), `Source` (#15735; key moved off the mutable `url`), and
    `Point`/`Session`/`Event` (#15734 re-pinned `Event`; `event_id` remains a
    mirrored read alias). `relation.src_key`/`tgt_key` are composite FKs into
    `node_identity`.

    Writing the raw journal id straight through could therefore attach the edge
    to a PHANTOM identity (e.g. pre-#9881, when an Object was keyed by its
    `name` rather than `id`), which the hard-delete cascade could never reach —
    the record kept an edge to a node it had removed. This resolves `node_key`
    from the projection's own node
    row, matching the journal id with the SAME predicate the hard-delete
    cascade uses (:data:`_ENTITY_MATCH_COLUMNS`), and the caller joins on the
    result: an endpoint with no row produces **no relation at all**, which is
    the fold's own `"absent"` verdict rather than a minted phantom.

    *match* overrides the label's default columns. *values* supplies a
    value per column (default: journal_id). Source provenance has additional
    ambiguity and adoption rules and goes through `_source_reference`.

    *order_by* appends `ORDER BY <column> COLLATE "C" LIMIT 1`. A multi-column
    match can hit more than one row (several Sources may share a canonical
    form), and `resolve_source_key` picks the LOWEST `url` on ties — without the
    clause the record would pick arbitrarily and could wire the edge to a
    different Source than the graph did, on the same journal line.

    ⚠️ THE `COLLATE "C"` IS LOAD-BEARING, NOT DECORATION (#9967 review P1).
    `resolve_source`'s `ORDER BY s.url LIMIT 1` is the GRAPH's ordering, and
    FalkorDB compares strings by BYTE order. A bare `ORDER BY node_key` is
    ordered by the DATABASE's collation instead, and that is neither byte order
    nor even stable across builds — measured on the exact pair this file's
    `#9956` tests use (`https://example.com/a/b` + the `Example.COM/…` variant,
    both sharing the canonical form):

    * `postgres:16` (glibc `en_US.utf8`) → the lowercase spelling sorts first;
    * `postgres:16-alpine` (musl `en_US.utf8`) → the `Example.COM` spelling
      sorts first;
    * both images with `COLLATE "C"` → `Example.COM` first, which is byte order
      ('E' = 0x45 < 'e' = 0x65) and therefore FalkorDB's answer.

    So a host-case variant — the COMMONEST URL variant, and the shape of the
    pre-`#9956` duplicate population this resolver folds — would pick a
    DIFFERENT row than the graph depending only on which Postgres image the
    record runs on. The row COUNT was never affected; WHICH row absorbs the
    folded `title`/`document_kind` was. `COLLATE "C"` is the one spelling of
    "the graph's own order" that both consumers (row key and edge endpoint)
    inherit from this single fragment.

    *prefer* orders one matched COLUMN ahead of the rest: `ORDER BY CASE WHEN
    <column> = %s THEN 0 ELSE 1 END[, <order_by>] LIMIT 1`. A `match` predicate
    is a UNION, and a union has no precedence — but `resolve_source_key` does:
    it queries `canonicalUrl` FIRST and returns there, considering the raw
    spelling only afterwards (adopt-on-touch, then a second canonical query). A
    plain `ORDER BY <key>` over the union therefore expresses a different rule,
    and on a record holding two Sources for one identity it can wire the edge to
    the node the fold would not have chosen — the same class of divergence the
    `id`-fallback exclusion above exists to stop.
    """
    table = _LABEL_TABLES.get(label)
    if table is None:
        raise RecordProjectionError(
            f"edge endpoint names label {label!r}, which is not a record node "
            f"label ({sorted(_LABEL_TABLES)})"
        )
    if match is None:
        match = _ENTITY_MATCH_COLUMNS.get(table, ("node_key",))
    predicate = " OR ".join(f"{column} = %s" for column in match)
    if len(match) > 1:
        predicate = f"({predicate})"
    ordering: list[str] = []
    preferred: list[Any] = []
    if prefer is not None:
        preferred_column, preferred_value = prefer
        ordering.append(f"CASE WHEN {preferred_column} = %s THEN 0 ELSE 1 END")
        preferred.append(preferred_value)
    if order_by:
        # BYTE order, always (#9967 review P1): the tiebreak is
        # `resolve_source_key`'s `ORDER BY s.url LIMIT 1`, and FalkorDB orders
        # strings by bytes while a default-collation `ORDER BY` orders them by
        # the DATABASE's locale — which differs between glibc and musl builds.
        ordering.append(f'{order_by} COLLATE "C"')
    tail = f" ORDER BY {', '.join(ordering)} LIMIT 1" if ordering else ""
    bound = list(values) if values is not None else [journal_id] * len(match)
    if len(bound) != len(match):
        raise RecordProjectionError(
            f"endpoint {alias} binds {len(bound)} value(s) for "
            f"{len(match)} match column(s) {match!r}"
        )
    # An empty *alias* yields a bare parenthesised SELECT — i.e. a SCALAR
    # subquery, which is how the node-key resolver below reuses this one
    # resolution rule instead of restating it (#9956).
    return (
        f"(SELECT node_key FROM public.{table} "
        f"WHERE org_id = %s AND graph_id = %s AND {predicate}{tail})"
        f"{' ' + alias if alias else ''}",
        [org_id, graph_id, *bound, *preferred],
    )


def _untyped_endpoint_resolution(
    org_id: str,
    graph_id: str,
    journal_id: str,
    alias: str,
) -> tuple[str, list[Any]]:
    """Resolve a LEGACY untyped edge endpoint WITHOUT guessing on an id collision.

    Old ``DirectEdgeCreated`` descriptors named only ``src``/``tgt`` (the SDK
    emits explicit ``source_label``/``target_label`` since #16228). When exactly
    one epistemic table holds the id the record recovers that node. The
    aggregate's ``HAVING count(*) = 1`` makes a missing OR ambiguous endpoint
    produce ZERO rows — never a cross-type mis-attachment.

    ⛔ A colliding id is a DELIBERATE divergence from the journal fold: the
    fold sweeps ``EPISTEMIC_LABELS`` and takes the first match (``Point``), so
    the live graph still has that edge while the record writes no row for it.
    That is the point — the record must not silently guess the table a reused
    id belongs to (#16228); the warning in ``replay`` names the refusal.
    """
    selects: list[str] = []
    params: list[Any] = []
    for label in _EPISTEMIC_LABELS:
        table = _LABEL_TABLES[label]
        key_column = NODE_TABLES[table][1]
        match_columns = _ENTITY_MATCH_COLUMNS.get(table, ("node_key",))
        if len(match_columns) != 1:
            raise RecordProjectionError(
                f"the {label} endpoint resolves on {len(match_columns)} columns "
                f"{match_columns} — an untyped edge endpoint is ONE journal id, "
                "so this resolver can match exactly one"
            )
        selects.append(
            f"SELECT '{label}' AS node_label, {key_column} AS node_key "
            f"FROM public.{table} WHERE org_id = %s AND graph_id = %s "
            f"AND {match_columns[0]} = %s"
        )
        params.extend([org_id, graph_id, journal_id])
    return (
        f"(SELECT min(node_label) AS node_label, min(node_key) AS node_key "
        f"FROM ({' UNION ALL '.join(selects)}) epistemic "
        f"HAVING count(*) = 1) {alias}",
        params,
    )


def _source_address(
    org_id: str, graph_id: str, ref: str, *, mint: _SqlExpr | None = None,
    document_id: str | None = None,
) -> _SqlExpr:
    """Select one current address, optionally minting only on a genuine miss.

    Registered canonical addresses outrank adoptable legacy spellings.
    A reference can also name an immutable ID, ahead of a raw URL shadow.
    A registration instead checks its explicit ID separately. A derived ID
    is never evidence that an old owner still holds this address.

    Canonical ties use byte order just like the graph. Keep tied raw owners
    so the aggregate refuses them, even when a mint expression was supplied.
    """
    normalized = _normalize_source_url(ref)
    if mint is not None:
        fallback = _source_raw_owner(org_id, graph_id, ref, mint)
    elif document_id is not None:
        # A document can name an existing ID, and on a genuine miss
        # retains that literal ID independently of its provenance Source.
        raw = _source_raw_owner(org_id, graph_id, ref, _SqlExpr("%s", (document_id,)))
        fallback = _prefer_source_id(org_id, graph_id, document_id, raw)
    else:
        fallback = _source_mutation_target(org_id, graph_id, ref)
    # Keep the indexed canonical and stable lookups separate from a raw
    # URL scan (#9967). An ambiguous legacy spelling is a refusal, not a
    # miss that should fall through to a mint or another target.
    return _SqlExpr(
        "COALESCE((SELECT node_key FROM public.source WHERE org_id = %s AND graph_id = %s "
        "AND canonical_url IN (%s, %s) ORDER BY CASE WHEN canonical_url = %s THEN 0 ELSE 1 END, "
        'url COLLATE "C", node_key COLLATE "C" LIMIT 1), '
        f"(SELECT CASE count(*) WHEN 0 THEN {fallback.sql} WHEN 1 THEN min(node_key) END FROM ("
        "SELECT node_key FROM public.source WHERE org_id = %s AND graph_id = %s "
        "AND canonical_url IS NULL AND url IN (%s, %s) "
        'ORDER BY url COLLATE "C" FETCH FIRST 1 ROW WITH TIES) AS legacy))',
        (org_id, graph_id, normalized, ref, normalized, *fallback.params, org_id, graph_id, normalized, ref),
    )


def _adopt_source_reference(
    org_id: str,
    graph_id: str,
    ref: str,
    *,
    gate: _SqlExpr | None = None,
) -> Statement:
    """Persist first-touch adoption so a later normalized reference resolves after restore."""
    normalized = _normalize_source_url(ref)
    owner = _source_address(org_id, graph_id, ref)
    gate_sql = f" AND {gate.sql}" if gate is not None else ""
    gate_params = gate.params if gate is not None else ()
    return _SourceAdoption(
        "UPDATE public.source SET canonical_url = CASE WHEN url IN (%s, %s) THEN %s END "
        "WHERE org_id = %s AND graph_id = %s AND canonical_url IS NULL AND url IS NOT NULL "
        f"AND node_key = {owner.sql}{gate_sql} RETURNING node_key, url, canonical_url",
        (normalized, ref, normalized, org_id, graph_id, *owner.params, *gate_params),
    )


class _SourceAdoption(Statement):
    """An ID-only reference has no URL to normalize until the record resolves it."""

    def finish(self, cursor: Any, org_id: str, graph_id: str) -> None:
        if cursor.rowcount != 1:
            return
        key, url, canonical = cursor.fetchone()
        if canonical is None:
            cursor.execute(
                "UPDATE public.source SET canonical_url = %s WHERE org_id = %s AND graph_id = %s "
                "AND node_key = %s AND canonical_url IS NULL AND url = %s",
                (_normalize_source_url(url), org_id, graph_id, key, url),
            )


def _source_reference(org_id: str, graph_id: str, ref: str, alias: str) -> tuple[str, list[Any]]:
    """One endpoint for Point writes and both sides of structural repoints."""
    owner = _source_address(org_id, graph_id, ref)
    if not alias:
        return owner.sql, list(owner.params)
    return (f"(SELECT node_key FROM (SELECT {owner.sql} AS node_key) AS resolved "
            f"WHERE node_key IS NOT NULL) {alias}", list(owner.params))


def _relation_upsert_statement(
    org_id: str,
    graph_id: str,
    rel: RelationUpsert,
    payload: Mapping[str, Any],
    columns: Mapping[str, frozenset[str]],
    refused: Mapping[str, frozenset[str]],
    *,
    src_match: tuple[str, ...] | None = None,
    src_provenance: bool = False,
    provenance: bool = False,
    gate: _SqlExpr | None = None,
) -> list[Statement]:
    """One `relation` row, with both endpoints resolved from record rows.

    Provenance references use the same Source selector as a structural repoint.

    ON CONFLICT is a REPLAY, not a re-link — with ONE exception.
    `source_version` (the #5256 read-version anchor) is written by the fold
    through `_anchor_on_create` (`ON CREATE SET r.sourceVersion = …`), whose rule
    `_link_source` states: *"a re-link must not ADVANCE a recorded version"*.
    Emitting `source_version = EXCLUDED.source_version` on the conflict path
    would let a LATER record for the same edge (a re-emitted `PointAdded` —
    `create_point` appends one before a DETACH DELETE and may append a second; a
    promote snapshot; a second ref of one Point resolving onto the same Source)
    overwrite an anchor the journal route keeps, and the two rebuild routes would
    then disagree about the same journal. So the anchor is written ON CREATE
    ONLY: `source_version` is dropped from the update list entirely, which is
    the fold's own rule rather than an approximation of it. Every OTHER
    attribute stays latest-record-wins (`direction`/`confidence`/`weight`/
    `label`/`batch_id` are edge STATE the later record legitimately corrects,
    not a recorded read version).
    """
    rel_type, src_label, src, tgt_label, tgt, idx = _relation_coordinates(rel, payload)
    if rel_type == "tests":
        idx = 0  # No operator slots. One row per pair.
    col_values, tail = _split_properties(
        "relation", {k: payload[k] for k in rel.attrs if k in payload},
        columns=columns, refused=refused,
    )
    token = payload.get("carrierToken")
    if rel_type == "hasMember" and isinstance(token, str) and token:
        tail["carrierTokens"] = [token]
    # The endpoints are RESOLVED, never minted: the fold's `MATCH … MERGE`
    # creates no endpoints, and an infinite source of phantom `node_identity`
    # rows is exactly what let a link survive its object's hard delete. The
    # `FROM` join yields ZERO rows when either endpoint is absent, so the whole
    # insert is a no-op — the fold's `"absent"` verdict, not a dropped edge
    # that still materializes a key.
    columns_ = ["org_id", "graph_id", "rel_type", "src_label", "src_key",
                "tgt_label", "tgt_key", "idx", *col_values, "props"]
    if src_label is not None and tgt_label is not None:
        # EXPLICIT labels: preserve the established statement shape byte for
        # byte (the label is a bound value and each endpoint resolves in ONE
        # declared table).
        src_select, src_params = (
            _source_reference(org_id, graph_id, src, "src")
            if src_provenance
            else _endpoint_resolution(
                org_id, graph_id, src_label, src, "src", match=src_match)
        )
        if provenance:
            tgt_select, tgt_params = _source_reference(org_id, graph_id, tgt, "tgt")
        else:
            tgt_select, tgt_params = _endpoint_resolution(
                org_id, graph_id, tgt_label, tgt, "tgt")
        select_list = ", ".join([
            "%s", "%s", "%s", "%s", "src.node_key", "%s", "tgt.node_key", "%s",
            *(["%s"] * len(col_values)), "%s",
        ])
        params: list[Any] = [
            org_id, graph_id, rel_type, src_label, tgt_label, idx,
            *(_jsonb_or_scalar(c, v) for c, v in col_values.items()),
            json.dumps(tail), *src_params, *tgt_params,
        ]
    else:
        # LEGACY / PARTIAL untyped descriptor: resolve an omitted label across
        # the epistemic tables ONLY if exactly one holds the id. The label is a
        # COLUMN of the endpoint subselect, never a guessed value.
        src_label_sql: str
        tgt_label_sql: str
        if src_label is None and src_provenance:
            raise RecordProjectionError(
                f"edge record {rel_type!r} names a provenance source but "
                "omits source_label — a legacy untyped id cannot be resolved "
                "against the Source selector without guessing its table"
            )
        if src_label is None:
            src_select, src_params = _untyped_endpoint_resolution(
                org_id, graph_id, src, "src")
            src_label_sql = "src.node_label"
        else:
            src_select, src_params = (
                _source_reference(org_id, graph_id, src, "src")
                if src_provenance
                else _endpoint_resolution(
                    org_id, graph_id, src_label, src, "src", match=src_match)
            )
            src_label_sql = "%s"
        if tgt_label is None and provenance:
            raise RecordProjectionError(
                f"edge record {rel_type!r} has a provenance target but omits "
                "target_label — a legacy untyped id cannot be resolved "
                "against the Source selector without guessing its table"
            )
        if tgt_label is None:
            tgt_select, tgt_params = _untyped_endpoint_resolution(
                org_id, graph_id, tgt, "tgt")
            tgt_label_sql = "tgt.node_label"
        else:
            tgt_select, tgt_params = (
                _source_reference(org_id, graph_id, tgt, "tgt")
                if provenance
                else _endpoint_resolution(
                    org_id, graph_id, tgt_label, tgt, "tgt")
            )
            tgt_label_sql = "%s"
        select_parts: list[str] = ["%s", "%s", "%s"]
        params = [org_id, graph_id, rel_type]
        if src_label_sql == "%s":
            select_parts.append("%s")
            params.append(src_label)
        else:
            select_parts.append(src_label_sql)
        select_parts.append("src.node_key")
        if tgt_label_sql == "%s":
            select_parts.append("%s")
            params.append(tgt_label)
        else:
            select_parts.append(tgt_label_sql)
        select_parts.extend(["tgt.node_key", "%s"])
        params.append(idx)
        params.extend(_jsonb_or_scalar(c, v) for c, v in col_values.items())
        params.append(json.dumps(tail))
        params.extend(src_params)
        params.extend(tgt_params)
        select_list = ", ".join([
            *select_parts,
            *(["%s"] * (len(col_values) + 1)),
        ])
    # A later binding shares the live edge. Merge on the row being
    # updated, so concurrent adds cannot overwrite one another's tokens.
    props_update = "props = EXCLUDED.props"
    if rel_type == "hasMember":
        # Plain membership writes have no token array. Merge their other
        # properties without replacing the existing array with SQL NULL.
        props_update = (
            "props = (COALESCE(relation.props, '{}'::jsonb) || (EXCLUDED.props - 'carrierTokens')) "
            "|| CASE WHEN NOT (EXCLUDED.props ? 'carrierTokens') OR "
            "(relation.props->'carrierTokens') @> (EXCLUDED.props->'carrierTokens') "
            "THEN '{}'::jsonb ELSE jsonb_build_object('carrierTokens', "
            "COALESCE(relation.props->'carrierTokens', '[]'::jsonb) || "
            "(EXCLUDED.props->'carrierTokens')) END"
        )
    updates = ", ".join(
        props_update if column == "props" else f"{column} = EXCLUDED.{column}"
        for column in [*col_values, "props"]
        # ON CREATE ONLY (#5256 / #5199): the anchor is written by the INSERT
        # and never by the conflict path — see the docstring. Dropping it here
        # (rather than filling a NULL) is literally `_anchor_on_create`: the
        # fold does not touch `r.sourceVersion` on a re-link, so a row whose
        # edge already existed keeps whatever it was created with.
        if column != "source_version"
    )
    guard = ""
    if rel_type == "tests":
        # Resolve ambiguous legacy IDs before checking their layers. Never
        # select a different endpoint merely because it fits the new shape.
        source_layer = "src.node_label" if src_label is None else "%s"
        target_layer = "tgt.node_label" if tgt_label is None else "%s"
        guard = (
            f"WHERE {source_layer} IN ('Object', 'Event') AND {target_layer} = 'Point' "
            "AND EXISTS (SELECT 1 FROM public.point p WHERE p.org_id = %s "
            "AND p.graph_id = %s AND p.node_key = tgt.node_key "
            "AND p.is_operator IS NOT TRUE AND p.op_type IS NULL) "
        )
        params.extend(label for label in (src_label, tgt_label) if label is not None)
        params.extend((org_id, graph_id))
    if gate is not None:
        guard += f"AND {gate.sql} " if guard else f"WHERE {gate.sql} "
        params.extend(gate.params)
    return [_RelationUpsertStatement(
        f"INSERT INTO public.relation ({', '.join(columns_)}) "
        f"SELECT {select_list} FROM {src_select}, {tgt_select} {guard}"
        "ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, "
        f"tgt_label, tgt_key, idx) DO UPDATE SET {updates}",
        tuple(params),
        rel_type=rel_type, src_id=src, tgt_id=tgt,
        src_label=src_label, tgt_label=tgt_label,
    )]


def _entity_unlink_statement(
    org_id: str,
    graph_id: str,
    payload: Mapping[str, Any],
) -> Statement:
    """Remove the concrete relation row an ``EntityLinked op="unlink"`` names.

    #16552 review P2 — the record-route half of the retraction: ``EntityLinked``
    normally UPSERTs, but an ``op="unlink"`` record must DELETE the row (and
    must not re-insert it). Endpoints resolve exactly like the upsert — the
    declared table for an explicit label, the guarded one-table match for a
    legacy untyped id — so an absent or ambiguous endpoint is a constrained
    no-op rather than a phantom or wrong-type key.
    """
    rel_type, src_label, src, tgt_label, tgt, idx = _relation_coordinates(
        RelationUpsert(), payload)
    if src_label is None:
        src_select, src_params = _untyped_endpoint_resolution(
            org_id, graph_id, src, "src")
        src_label_sql = "src.node_label"
    else:
        src_select, src_params = _endpoint_resolution(
            org_id, graph_id, src_label, src, "src")
        src_label_sql = "%s"
    if tgt_label is None:
        tgt_select, tgt_params = _untyped_endpoint_resolution(
            org_id, graph_id, tgt, "tgt")
        tgt_label_sql = "tgt.node_label"
    else:
        tgt_select, tgt_params = _endpoint_resolution(
            org_id, graph_id, tgt_label, tgt, "tgt")
        tgt_label_sql = "%s"
    # `%s` binds POSITIONALLY in SQL-text order: the two USING sub-selects
    # appear before the WHERE, so their params come FIRST. (The upsert's
    # select-list placeholders precede its FROM sub-selects; a DELETE has no
    # select list, so the two orders are not interchangeable.)
    label_params: list[Any] = []
    if src_label_sql == "%s":
        label_params.append(src_label)
    if tgt_label_sql == "%s":
        label_params.append(tgt_label)
    return Statement(
        f"DELETE FROM public.relation USING {src_select}, {tgt_select} "
        "WHERE public.relation.org_id = %s AND public.relation.graph_id = %s "
        "AND public.relation.rel_type = %s "
        f"AND public.relation.src_label = {src_label_sql} "
        "AND public.relation.src_key = src.node_key "
        f"AND public.relation.tgt_label = {tgt_label_sql} "
        "AND public.relation.tgt_key = tgt.node_key "
        "AND public.relation.idx = %s",
        (*src_params, *tgt_params,
         org_id, graph_id, rel_type, *label_params, idx),
    )


def _relation_delete_statement(
    org_id: str,
    graph_id: str,
    rel: RelationUpsert | RelationDelete,
    payload: Mapping[str, Any],
) -> Statement:
    """Remove one relation row — the `delete_only` leg of a `DirectEdgeRepoint`.

    A `delete_only` descriptor (#2489, the supersede no-self-edge guard)
    describes the edge the graph DELETES: the OLD point (`src`) and the
    successor point its edge terminated at (`tgt`). BOTH endpoints are
    `:Point`, so the descriptor's `target_label` — which names the STRUCTURAL
    rel family, not the edge's actual target — is deliberately ignored here;
    using it would target a nonexistent `(Point, Source, …)` row (and the
    upsert path additionally minted a phantom `node_identity` for it). No
    identity row is minted: a delete materializes nothing.
    """
    rel_type, _src_label, src, _tgt_label, tgt, idx = _relation_coordinates(
        rel, payload)
    return Statement(
        "DELETE FROM public.relation WHERE org_id = %s AND graph_id = %s "
        "AND rel_type = %s AND src_label = 'Point' AND src_key = %s "
        "AND tgt_label = 'Point' AND tgt_key = %s AND idx = %s",
        (org_id, graph_id, rel_type, src, tgt, idx),
    )


# ════════════════════════════════════════════════════════════════════════════
# §4.4 pass-2b: a STRUCTURAL `DirectEdgeRepoint` is a MOVE, not an upsert
# (#9972 + #9973 — the two halves of ONE mutation)
# ════════════════════════════════════════════════════════════════════════════
#
# `DirectEdgeRepoint` carries TWO descriptor shapes with DIFFERENT meanings, and
# the record treated them as one (`RelationUpsert()` at the descriptor's own
# `src`):
#
#   * 2a DIRECT (`edge_type` ∉ the structural rel set) — `src` is already the
#     SUCCESSOR (`sdk.py` `src=new_id`) and `tgt` is an endpoint ID. An upsert at
#     `src` is right; nothing moves.
#   * 2b STRUCTURAL (`edge_type` ∈ the structural rel set) — `src` is the point
#     being SUPERSEDED (`sdk.py` `src=old_id`) and `tgt` is the target's
#     **replay key**, which `stub_key` (`projection/edges.py`) mints as a NAME
#     for `aboutSubject`/`aboutObject`/`aboutEvent`/`aboutPoint` and as a `url`
#     for `aboutDocument`/`extractedFrom`. The descriptor means MOVE.
#
# Two silent defects followed, both measured on a real Postgres (PGlite, every
# migration applied — `supabase/tests/pglite/validate.mjs`):
#
#   #9972 — the target was resolved against the label's KEY column (`object.id`)
#           while the descriptor names its `name`, so the `INSERT … SELECT`
#           yielded no row: a successful 0-row statement, no error, nothing on
#           `record_write_failures`, and the graph holding the edge.
#   #9973 — nothing was ever DELETED and the row that did land was filed at the
#           SUPERSEDED point: `relation` kept an edge the graph removed and the
#           successor never got it, so a record-sourced rebuild resurrects it.
#
# Either half alone is unobservable (a target-only fix writes the same wrong row
# with its attributes erased by the `ON CONFLICT` path; a move-only fix deletes
# and re-creates against a target that resolved to nothing), which is why they
# land together. The graph side is the oracle and is mirrored, not re-invented:
# `projection/__init__.py` pass-2b resolves the target through
# `resolve_structural_target`, deletes the resurrection at `old`, and re-creates
# it at its DIRECT successor — and skips the whole descriptor when
# `_final(src) == src` or when the resolved target IS the destination (the
# E2E-11.6 no-self-edge contract).

#: rel → the label of the STRUCTURAL target, restated from
#: `projection/edges.py::STRUCTURAL_REL_LABELS`. ⛔ For THIS family the label is
#: derived from the REL and never read off the descriptor's `target_label`: that is
#: what the graph does (`STRUCTURAL_REL_LABELS[etype]` — the journal fold IGNORES
#: the field for these rels), and a `target_label` that disagreed with the rel
#: would otherwise file the row under a label the fold never resolved. ⚠️ The
#: ID-ADDRESSED family (#9836, `_ID_ADDRESSED_STRUCTURAL_RELS`) is the opposite
#: case and reads the descriptor's label: its rels fix no label (see that
#: constant).
#:
#: The map is a ROUTER: membership is what distinguishes a 2b KEY-ADDRESSED
#: structural descriptor from a 2a direct one — and, together with the
#: id-addressed set below, from the ID-ADDRESSED family, which is also a MOVE and
#: routes through the same statements.
#:
#: Restated rather than imported for the STANDALONE reason every other constant
#: in this block is (the PGlite harness `spec_from_file_location`s this module,
#: so a package-relative import raises there) and pinned to the fold's own map —
#: both directions — by
#: `tests/test_record_projection.py::test_the_structural_repoint_map_is_the_folds_own`.
_STRUCTURAL_REL_LABELS: dict[str, str] = {
    "aboutSubject": "Subject",
    "aboutObject": "Object",
    "aboutEvent": "Event",
    "aboutPoint": "Point",
    "aboutDocument": "Source",
    "extractedFrom": "Source",
}

#: The structural repoint rels whose target is addressed by the descriptor's
#: OWN label rather than by a label derived from the rel (#9836), and HOW each
#: label is addressed: the node's own IDENTITY property — `id` for
#: Point/Subject/Object **and Event** (`public.event.node_key = id` since
#: #15734; `eventId` is the mirrored read alias, never the key) — and `url` for
#: a `:Source`. Restated from
#: `projection/edges.py::ID_ADDRESSED_STRUCTURAL_RELS` /
#: `ID_ADDRESSED_TARGET_ADDRESSING` for the STANDALONE reason every other constant
#: in this block is (the PGlite harness `spec_from_file_location`s this module, so
#: a package-relative import raises there) and pinned to the fold's own constant —
#: both directions — by `tests/test_9836_id_addressed_repoint.py`.
#:
#: ⛔ WHY THESE ARE NOT ROWS OF `_STRUCTURAL_REL_LABELS`. That map is
#: `rel -> ONE label` and is ALSO the router. Neither property holds: a Point has
#: no `name` (so the Point arm below cannot resolve one) and `wasDerivedFrom`'s
#: target label is not a function of the rel (ONTOLOGY §3.2 says Object->Object;
#: its writers type-check nothing). So the label travels on the DESCRIPTOR
#: (`target_label`, which the live emitter fills with the label it observed) and
#: is validated against this map before it reaches SQL.
#:
#: ⛔ `Source` IS A MEMBER, addressed by its `id` (#15702 slice 2 / #15735).
#: It is NOT an epistemic label, but it IS in
#: :data:`RECORD_ADDRESSABLE_EDGE_LABELS` (#9833): pass-2b's
#: `DirectEdgeCreated` sweep probes `(*EPISTEMIC_LABELS, "Source")` by `id`, and
#: `public.source.node_key` is its `id` (`chk_source_node_key_is_contract_key`),
#: which is the property the graph's replay arm matches (a pre-#15735 descriptor
#: carrying a `url` still resolves when that url IS the row's id). Reading the
#: old epistemic-only sweep boundary as this family's boundary is what made the
#: earlier revision decline the descriptor and leave the row behind while live
#: moved the edge.
_ID_ADDRESSED_STRUCTURAL_RELS: frozenset[str] = frozenset({
    # #18001: every DECLARED structural predicate in the id-addressed transfer
    # family — the set is the transfer vocabulary minus the snapshot-derivable
    # rels (which resolve by their natural replay key through
    # `_STRUCTURAL_REL_LABELS`) and minus the documented non-transferable
    # contracts (`related` #5025, `tests` #17200, `hasMember` CHOICE-SETS).
    # Restated here because this module is loaded standalone by the PGlite
    # harness; pinned equal to `projection.edges.ID_ADDRESSED_STRUCTURAL_RELS`
    # by `tests/test_9836_id_addressed_repoint.py`.
    "aboutAction", "aboutSource", "access", "authoredBy", "consideredIn",
    "dependsOn", "hasPart", "holdsRole", "managedBy", "memberOf", "ownedBy",
    "participatesIn", "performs", "produces", "realises", "references",
    "reportsTo", "selectedIn", "serves", "wasDerivedFrom",
})
_ID_ADDRESSED_TARGET_ADDRESSING: dict[str, str] = {
    "Point": "id",
    "Subject": "id",
    "Object": "id",
    "Event": "id",
    # #15702 slice 2 — a `:Source` is addressed by its IMMUTABLE `id`, the same
    # property `NODE_TABLES["source"]` now keys the row on. Before this the
    # scheme was `url` because a Source had no guaranteed id to address; that
    # was the absence this slice removes, not a different addressing rule.
    # `node_key` (which the resolver below matches) IS the `id`, so a descriptor
    # written by the OLD emitter — carrying a url, which for every pre-#15735
    # row IS its id — still resolves unchanged.
    "Source": "id",
}

#: The five EDGE attributes a structural `DirectEdgeRepoint` carries, restated
#: from `projection/edges.py::DIRECT_EDGE_ATTR_KEYS` — the ONE vocabulary the
#: live carry (`sdk.supersede_point`), the pass-2b replay fold and this move all
#: read (#10139). Restated rather than imported for the STANDALONE reason above
#: (the PGlite harness `spec_from_file_location`s this module with the stdlib
#: only, so a `tortoise.…` import would not resolve there) and pinned to the
#: fold's own tuple — both directions — by
#: `tests/test_record_projection.py::test_the_structural_carry_reads_the_folds_own_vocabulary`.
#:
#: ⛔ `source_version` is deliberately NOT a member, on either side: the fold
#: writes this anchor as `sourceVersion` and its transfer/replay drops it, so a
#: member here would make the record CARRY an attribute the graph loses — a new
#: divergence in place of the old one. The record contract also forbids
#: re-applying it on a re-link ("a re-link must not ADVANCE a recorded version").
_DIRECT_EDGE_ATTR_KEYS: tuple[str, ...] = (
    "direction", "confidence", "weight", "label", "batch_id",
)

#: The statuses the graph's terminal gate EXCLUDES, restated from
#: `live.TERMINAL_EXCLUDED_STATUSES` (same STANDALONE reason; pinned by
#: `test_the_terminal_status_set_is_the_canonical_ones`).
#:
#: It is here because the graph's structural delete-leg is guarded by
#: `projection/__init__.py::_src_is_terminal`, which asks
#: `live._terminal_excluded` (a code-review P1: under id-reuse `src` may be a
#: RE-CREATED **live** incarnation whose edges are legitimately its own, and
#: moving them clobbers a live point). `_terminal_excluded`'s vocabulary is
#: `TERMINAL_EXCLUDED_STATUSES` — `TERMINAL_STATUS_VALUES` **plus `deprecated`**,
#: which is not a legal create-time status (`live.py`) but IS present in legacy
#: graphs and must never be served as current. Pinning this set to
#: `TERMINAL_STATUS_VALUES` alone made the record's gate NARROWER than the fold's
#: by exactly that member, so a legacy `deprecated` point was moved by the graph
#: and skipped by the record.
_TERMINAL_POINT_STATUSES: tuple[str, ...] = (
    "archived", "deprecated", "outdated", "retracted", "superseded",
)

#: The pipeline slot that records an ending, restated from
#: `live.TERMINAL_STAGE_SLOT` for the SAME STANDALONE reason as the status set
#: above (this module is loaded by file path in the PGlite harness, where
#: `tortoise.live` is not importable). Pinned to the canonical literal by
#: `test_the_position_axis_is_read_from_the_props_carrier`.
_TERMINAL_POINT_SLOT: str = "terminal"

#: The position-axis prop NAMES, the ones a `public.point` row can carry in its
#: `props` tail (the journal names `_split_properties` tails verbatim).
#:
#: ⛔ THE PAIRING IS LOAD-BEARING, and the values must not swap (#15122): swapping
#: them makes any pipeline-slot-bearing point read TERMINAL and re-parents
#: `public.relation` rows at LIVE points; re-pointing an arm at the other constant
#: does the same from one side. Both are pinned against the literal spellings in
#: `test_the_position_axis_is_read_from_the_props_carrier`. There is deliberately
#: no tuple over the two names — each arm reads its own constant, so an ordered
#: listing would be a test fixture living in production code.
#:
#: ⛔ Not "written by" either: `pipeline.stage_move_props` emits BOTH names among
#: others, but it is NOT the writer of `isClosed` on a `:Point` — that is the props
#: passthrough, which stores a non-boolean verbatim (the REACHABLE residual
#: `live.py:184-199` records). The DOOR is what pins the carrier.
_POSITION_PROP_IS_CLOSED: str = "isClosed"
_POSITION_PROP_PIPELINE_SLOT: str = "pipelineSlot"

#: The bound on the `superseded_by` chase. The graph's `_final` walks its fold
#: map, which cannot cycle; the record's is a table walk, so the recursion is
#: both depth-bounded and `path`-guarded. The MOVE reads ONE hop (`depth = 2`,
#: the direct successor live named); the deeper hops exist because a chain's
#: earlier descriptors each resolve at their own successor.
#:
#: ⚠️ NO DESTINATION ⇒ NOTHING MOVES, and that promise is only kept because the
#: DELETE carries the same "a destination exists" conjunct as the INSERT: gating
#: the delete on `_src_is_terminal(src)` + "src HAS a successor" alone fired the
#: DELETE while the INSERT's `dest` subquery was empty, so a chain the record
#: cannot resolve DELETED the row and wrote no replacement.
_SUPERSEDE_CHAIN_DEPTH = 32


def _terminal_point_sql(alias: str) -> str:
    """The SQL mirror of `live._terminal_expression`'s four arms over one
    `public.point` alias: lifecycle word, legacy `outdated`, `isClosed`, and a
    stage in the `terminal` pipeline slot.

    The statuses are INLINED rather than bound: they are a fixed vocabulary this
    module declares (never caller input), and keeping them out of the parameter
    list is what lets the two statements below reuse one parameter block. They
    are pinned to the canonical set by the test named on
    :data:`_TERMINAL_POINT_STATUSES`, so an inlined literal cannot drift silently.

    The legacy flag is read from the `outdated` COLUMN, not from `props`: the
    record writes it as a column (`PointSuperseded`/`PointInvalidated` declare it
    as a `NodePatch` literal, and `_split_properties` routes a payload key to the
    column whenever the table has one — measured: `PointAdded{point:{…,
    outdated:true}}` emits `(…, status, outdated, props) VALUES (…, 'live', true,
    '{}')`). A `props ->> 'outdated'` leg is therefore DEAD — it was always NULL,
    so a `PointInvalidated` point (flag set, status untouched) read as LIVE here
    while the fold read it as terminal.

    ⛔ THE POSITION AXIS (#15116) IS THE OPPOSITE CASE, and the `outdated`
    lesson is why it is worth stating: it reads `props` BECAUSE there is no
    column to read. `public.point` has no `is_closed` and no `pipeline_slot`
    column, and neither name is in the schema's `chk_point_props_no_derived`
    refusal list, so the `props` tail is the marker's only **column-less**
    destination — the same carrier the rest of this layer already reads
    (`record_vector`, `props.get("isClosed")`). ⛔ "Column-less" is not "live":
    the split's other destinations still apply (`drop`, `_STORED_ONLY_IF_COLUMNED`,
    `GENERATED_COLUMNS`, `DERIVED_COLUMNS`, the refusal arm), plus
    `_RECORD_ONLY_KEYS` and each effect's `from_payload`/`renames` upstream — and
    any one of them eating this name makes the arm INERT with the schema
    assertions still green (two review cycles each measured a different path to
    that). `tests/test_record_projection.py::
    test_the_position_axis_is_read_from_the_props_carrier` drives a REAL
    `PointRevised` record and requires both names in the emitted `props`
    parameter; that test, not this paragraph, is what keeps the carrier live.

    ⛔ WHICH DOOR PUTS THE MARKER IN THE RECORD — stated because the obvious
    reading is WRONG and a lane that trusts it will measure #15116 still live
    (verified against the producers, not their names):
      * `sdk.update_point(..., isClosed=True)` — `emit_props`
        (`sdk.py:24248-24253`) reaches `_emit_event("PointRevised", **emit_props)`,
        so the marker IS journalled and DOES land in this `props` tail;
      * creation snapshots (`PointAdded`) carry it the same way;
      * ⛔ `sdk.update_knowledge(point_id, isClosed=True)` does NOT: its Point arm
        journals only `journaled_updates` (annotator dims + `mentions`,
        `sdk.py:56047-56051`) and `_BELIEF_PROPS` (`sdk.py:8882`), so `isClosed`
        is applied to the LIVE GRAPH and never journalled — and when nothing else
        changes, no record is emitted at all (`sdk.py:57832-57835`). The marker is
        then absent from `public.point.props` and this arm correctly reads the row
        it is GIVEN (live), which is a WRITE-SIDE residual, not a defect of this
        predicate. `live.py:519-524` makes the same statement about the GRAPH,
        where it is true, and it is not evidence about the journal.

    ⛔ WHAT THIS ARM CAN AND CANNOT CHANGE — measured, because the honest scope is
    narrower than "#15116 was a live resurrection" and a reader who believes the
    stronger claim will plan the wrong follow-up. This predicate feeds the chain
    MOVE, whose anchor is the descriptor's `src` — the point being superseded —
    read from `public.point` AS THE RECORD HOLDS IT AT THAT MOMENT. On every
    PRODUCER-ordered journal the `PointSuperseded` patch has already written
    `status='superseded'` + `outdated=true` on that row BEFORE the descriptors
    run (that patch's own literals, and `sdk.supersede_point`'s order), so the
    LIFECYCLE arm already answers and these `OR` arms — monotone — cannot change
    the verdict. The arms decide only where the record's anchor is closed on the
    POSITION axis alone: a journal carrying `superseded_by` without the patch,
    which no producer emits. `supabase/tests/pglite/validate.mjs`'s
    `9972-closed` case is exactly that shape, executed against a real database
    (and its `isClosed: false` twin), so the arms cannot rot into decoration
    unnoticed. So: the defect was an INCOMPLETE MIRROR (four arms in the Cypher
    gate, two here) with a fail-open direction, not a measured row loss on a
    producer journal — and the `props`-carrier arm changes no existing verdict
    wherever the anchor is already terminal.
    """
    literals = ", ".join(f"'{status}'" for status in _TERMINAL_POINT_STATUSES)
    return (f"({alias}.status IN ({literals}) "
            f"OR coalesce({alias}.outdated, false) = true "
            # The position axis, in the POSITIVE direction — the mirror of
            # `_terminal_expression`'s two `<> false` / `= 'terminal'` arms. A
            # row carrying NEITHER prop coalesces to `(false, '')` and keeps its
            # verdict. A row that DOES carry one gains a terminal reading where
            # the lifecycle arm did not already have one — see the docstring: for
            # a producer-ordered journal the anchor is already terminal, so this
            # is mirror fidelity there, and a verdict change only on the
            # `superseded_by`-without-patch shape.
            #
            # ⛔ `<> 'false'::jsonb` on the JSONB VALUE, never `->> = 'true'` on
            # its TEXT (measured): `->>` stringifies, so a
            # stored `1`/`"yes"` became `'1'`/`'yes'` and read LIVE here while
            # BOTH the Cypher arm (`coalesce(n.isClosed, false) <> false`) and
            # this layer's own `record_vector` leg (`bool()`, so truthy) called it
            # ENDED — i.e. the text form reintroduced the delete-leg resurrection
            # this arm exists to close, for every TRUTHY non-boolean. Why the
            # Cypher arm answers TRUE for a non-boolean at all: **FalkorDB compares
            # types STRICTLY** (`live.py:410-414`), so a non-boolean matches the
            # `<> false` comparison while it matched NEITHER side of the old
            # `= true` / `= false` pair — NOT a type-rank comparison (jsonb does
            # rank its scalars, Null<String<Number<Boolean<Array<Object; FalkorDB's
            # is strict-type inequality). This arm needs only one property: values
            # of different types never compare equal. It agrees with the measured
            # Cypher table (`live.py:174-178`) because both were measured. The FALSY
            # non-boolean class (`0`, `0.0`, `""`) is NOT out of contract the way
            # `outdated` is — `live.py:184-199` records it explicitly: `isClosed`
            # rides the props passthrough VERBATIM (`update_knowledge(id,
            # isClosed=0)` STORES the integer), so it is REACHABLE, the residual is
            # INHERITED from #13034, and the fix is intake normalisation — not a
            # cast here. This arm follows the CYPHER arms rather than `bool()`
            # because it mirrors the LIVE gate — ⛔ NOT because "the record rebuilds
            # what the Cypher legs materialised", which is FALSE on the replay route
            # (verified: `isClosed`/`pipelineSlot` appear
            # NOWHERE in `projection/__init__.py`, so `_revise_point`'s enumerated
            # `set_clauses` never replays the position axis). So a point closed
            # after creation LOSES the marker in a `rebuild_all`, while this arm
            # (which reads the journalled props) keeps it: that fold gap is a
            # separate residual — a WRITE/REPLAY-side defect, filed as **#15129**
            # (it owns the record-vs-rebuild MOVE divergence too) and out of scope
            # here — and on this value class the intra-layer
            # consequence is stated rather than hidden: `record_vector`'s `bool()`
            # leg reads LIVE where this arm reads TERMINAL. Same root cause and
            # same value class as #13034's Python/Cypher asymmetry, but NEWLY
            # VISIBLE between these two record-side readers: before this arm the
            # MOVE's gate ignored the position axis outright, so the two could not
            # disagree.
            # `nullif(..., 'null'::jsonb)` is what keeps a JSON `null` (and an
            # absent prop) coalescing to `false`.
            f"OR {_terminal_position_sql(alias)})")


def _terminal_position_sql(alias: str) -> str:
    """Position endings shared by the supersession walk and keyword reads."""
    return (f"coalesce(nullif({alias}.props -> '{_POSITION_PROP_IS_CLOSED}', "
            f"'null'::jsonb), 'false'::jsonb) <> 'false'::jsonb "
            f"OR coalesce({alias}.props ->> '{_POSITION_PROP_PIPELINE_SLOT}', '')"
            f" = '{_TERMINAL_POINT_SLOT}'")


def _supersede_chain_cte(org_id: str, graph_id: str,
                        src: str) -> tuple[str, list[Any]]:
    """`projection/__init__.py::_final(src)` as a recursive CTE (#9973).

    The record already stores the successor link the chase needs —
    `public.point.props->>'superseded_by'`, written by the `PointSuperseded`
    patch (`renames=(("superseded_by", "new_id"), …)`) — so no graph read is
    involved. `node_key` IS the Point's `id`
    (`chk_point_node_key_is_contract_key`), which is why the root of the walk and
    its hops use the same column.

    Columns: `node_key` (this hop), `next_id` (its successor, NULL at the end),
    `depth` (1 = `src`), `path` (the cycle guard — Postgres forbids a second
    reference to the recursive CTE, so the walk carries its own path), and
    `terminal` — `_terminal_point_sql` for THIS hop, i.e. the POSITIVE-direction
    restatement of `live._terminal_expression`, the De Morgan dual of
    `live._terminal_excluded`, which is what `_src_is_terminal` reads on the
    graph side. ⛔ NOT `live.is_terminal_status`: that Python arm answers the
    falsy-non-boolean class differently from the Cypher arms (#13034's inherited
    residual, `live.py:184-199`). ⛔ And NOT what the graph's REPLAY materialises:
    `_revise_point` folds no position axis (#15129), so `_src_is_terminal` over a
    REVISED-and-rebuilt node and this column can disagree, and the record's MOVE
    then fires where a rebuild-driven `_terminal_excluded` would not. (That
    divergence cannot arise through the supersede chain itself: the
    `PointSuperseded` patch sets `status='superseded'`, which survives a rebuild.)
    This column's commitment is to the CYPHER ARMS on one stored value, nothing
    further.
    """
    terminal = _terminal_point_sql("n")
    return (
        "WITH RECURSIVE succ(node_key, next_id, depth, path, terminal) AS ("
        "SELECT p.node_key, NULLIF(p.props ->> 'superseded_by', ''), 1, "
        f"ARRAY[p.node_key], {_terminal_point_sql('p')} "
        "FROM public.point p "
        "WHERE p.org_id = %s AND p.graph_id = %s AND p.node_key = %s "
        "UNION ALL "
        "SELECT n.node_key, NULLIF(n.props ->> 'superseded_by', ''), "
        f"s.depth + 1, s.path || n.node_key, {terminal} "
        "FROM succ s JOIN public.point n "
        "ON n.org_id = %s AND n.graph_id = %s AND n.node_key = s.next_id "
        "WHERE s.depth < %s AND NOT (n.node_key = ANY (s.path))"
        ") ",
        [org_id, graph_id, src, org_id, graph_id, _SUPERSEDE_CHAIN_DEPTH],
    )


def _structural_target_resolution(org_id: str, graph_id: str, label: str,
                                 rel: str, key: str,
                                 alias: str,
                                 by_id: bool = False) -> tuple[str, list[Any]]:
    """`projection/edges.py::resolve_structural_target` as a scalar subquery.

    The four name-keyed labels resolve by **`name`** — never by `id`, which is
    the whole of #9972 — and a name held by TWO OR MORE carriers resolves to
    NOTHING (`HAVING count(*) = 1`), never to an arbitrary pick. That is #5509's
    discipline, which the graph applies in `_refuse_ambiguous_target` (it records
    the non-folded entry and skips the descriptor); a name that does not name ONE
    identity has no target, and `LIMIT 1` would let the record land an edge on a
    different carrier than the graph did.

    ⛔ `by_id=True` (#9836/#18001) is the OTHER addressing, and it is not a fifth
    arm of the map below: for the ID-ADDRESSED family (every transferred
    structural predicate not in the derivable set) the rel need not fix a
    label, so the label arrives on the DESCRIPTOR and the key is
    either the node's OWN `id` — the resolution is then `_endpoint_resolution`,
    the same one every other edge endpoint in this module uses — or, for a
    `:Source` target, its `id` (matched on `node_key` alone since #15735; a
    pre-#15735 descriptor's `url` still resolves when that url IS the row's id,
    and no union can resolve a url onto a different Source's id). The arms below
    are the NAME/url-by-REL family and stay untouched.

    Per label (each verified against the fold's own arm):

    * `Subject`/`Object`/`Event` → `name` (a PRIMARY column on all three).
    * `Point` → `props->>'name'`: `public.point` has **no `name` column** (its key
      is the id), while the graph's generic arm matches `MATCH (x:Point
      {name:$key})` — a Point property, which the record stores in the props
      tail. Without this arm an `aboutPoint` descriptor would fall back to an
      id match against a NAME and land 0 rows (or worse, an unrelated point).
    * `Source` + `aboutDocument` → `node_key` (= the Source's `id` since #15735;
      a pre-#15735 `url` still resolves when it IS the row's id) AND
      `document_kind IS NOT NULL`, the kind test `resolve_structural_target`
      states is LOAD-BEARING on the descriptor route (a descriptor keyed on
      `node_key` alone cannot tell a document from a provenance `:Source`;
      refusing skips the descriptor instead of mis-pointing it). Resolve-only,
      as there: never invented.
    * `Source` + `extractedFrom` uses the same unique endpoint as a Point
      write, including stable IDs and legacy addresses.

    ⛔ NOTHING IS MINTED. The fold mints a `Subject`/`Source` stub on a miss; the
    record never does — its standing rule for every edge family is that an
    endpoint is RESOLVED from the record's own rows and an absent endpoint lands
    no row (`_relation_upsert_statement`). Minting from an edge directive would
    materialize a node the journal never created, which is the divergence class
    #9078 refuses. The residual is named rather than papered over: for the two
    stubbable labels the GRAPH may hold a stub the RECORD does not, so a
    descriptor that resolves in the graph can land no row here.
    """
    if label == "Source" and rel == "extractedFrom":
        return _source_reference(org_id, graph_id, key, alias)
    if by_id:
        # ⛔ #9836 — the ID-ADDRESSED arm, and it is deliberately NOT a new rule.
        #
        # For an EPISTEMIC label it delegates to `_endpoint_resolution`, the
        # resolution EVERY other edge endpoint in this module uses (the
        # `DirectEdgeCreated` arm and both legs of the 2a-DIRECT descriptor).
        # `relation.src_key`/`tgt_key` are composite FKs into `node_identity`, so
        # the endpoint must be filed by the label's CANONICAL key — for every
        # node table that is `node_key`, which the schema pins to `id`
        # (`_ENTITY_MATCH_COLUMNS`) — and that is exactly what this call
        # produces, from the record's own rows, without minting.
        #
        # ⛔ A `:Source` target is matched on `node_key` alone (`id` since
        # #15735) — never letting an unbound `url` string match an arbitrary
        # Source column. The graph's twin arm
        # (`resolve_structural_target(by_url=...)`) resolves identically, so one
        # descriptor cannot land two different rows.
        #
        # ⛔ THE GRAPH RESOLVES IT THE SAME WAY and that is the whole point: pass-2b
        # (#9836) matches `(x:{label} {id:$id})` — or `{url:$url}` for a Source —
        # the id-addressed twin of this match, so one descriptor cannot land on two
        # different nodes/rows.
        # ⛔ #5509's refusal (a NAME held by 2+ carriers resolves to NOTHING, never
        # to an arbitrary pick) has no analogue for the `id`/`url` arms and none is
        # invented: both are primary identity keys rather than mutable natural
        # keys, and the schema's own `node_identity` uniqueness makes the
        # label-keyed lookup single-valued. That is the reason the two families
        # cannot share one resolver, not an omission.
        #
        # A label outside the addressable set is a REFUSAL, not a fallback: the
        # caller validates it too, so reaching this line with one means the
        # descriptor vocabulary changed without this arm following it.
        scheme = _ID_ADDRESSED_TARGET_ADDRESSING.get(label)
        if scheme is None:
            raise RecordProjectionError(
                f"id-addressed structural edge {rel!r} names target label "
                f"{label!r}, which is not an addressable target label "
                f"({sorted(_ID_ADDRESSED_TARGET_ADDRESSING)})"
            )
        if scheme == "url" or label == "Source":
            # ⛔ `node_key` ALONE, for a `:Source` (#15702 slice 2). `node_key`
            # IS the `id` (`chk_source_node_key_is_contract_key`), so this is an
            # exact identity match on the primary key. One property, no union:
            # a descriptor must not be able to land two different rows.
            return _endpoint_resolution(org_id, graph_id, label, key, alias,
                                        match=("node_key",))
        return _endpoint_resolution(org_id, graph_id, label, key, alias)
    table = _LABEL_TABLES.get(label)
    if table is None:
        raise RecordProjectionError(
            f"structural edge {rel!r} names target label {label!r}, which is "
            f"not a record node label ({sorted(_LABEL_TABLES)})"
        )
    if label == "Source":
        # aboutDocument: RESOLVE-ONLY, and only a DOCUMENT. `node_key` IS the
        # Source's `id` since #15702 slice 2 — the same property the fold's
        # `resolve_structural_target` matches — so this arm stays as narrow as
        # the fold's kind test. ⛔ It deliberately does NOT also match the `url`
        # COLUMN: measured on the PGlite drill (#9972), a `url` disjunct let the
        # descriptor resolve a PROVENANCE `:Source` the fold's
        # `documentKind IS NOT NULL` test skips, and the row's `tgt_key` was
        # rewritten onto it — the record LOOSER than the fold, which is the one
        # direction Interface A forbids.
        return (
            f"(SELECT min(t.node_key) AS node_key FROM public.{table} t "
            "WHERE t.org_id = %s AND t.graph_id = %s AND t.node_key = %s "
            "AND t.document_kind IS NOT NULL HAVING count(*) = 1)"
            f"{' ' + alias if alias else ''}",
            [org_id, graph_id, key],
        )
    column = "props ->> 'name'" if label == "Point" else "name"
    return (
        f"(SELECT COALESCE("
        f"(SELECT t.node_key FROM public.{table} t "
        f"WHERE t.org_id = v.org_id AND t.graph_id = v.graph_id "
        f"AND t.node_key = v.key), "
        f"(SELECT min(t.node_key) FROM public.{table} t "
        f"WHERE t.org_id = v.org_id AND t.graph_id = v.graph_id "
        f"AND t.{column} = v.key HAVING count(*) = 1)"
        f") AS node_key "
        f"FROM (VALUES (%s, %s, %s)) AS v(org_id, graph_id, key))"
        f"{' ' + alias if alias else ''}",
        [org_id, graph_id, key],
    )


def _structural_repoint_statements(
    org_id: str,
    graph_id: str,
    record: Mapping[str, Any],
    columns: Mapping[str, frozenset[str]] | None = None,
    refused: Mapping[str, frozenset[str]] | None = None,
) -> list[Statement] | None:
    """The MOVE a 2b structural `DirectEdgeRepoint` describes (#9972/#9973).

    Returns `None` for every other shape — a 2a direct descriptor, a malformed
    one, a `delete_only` guard — so those keep the existing path byte for byte
    (a 2a `src` is ALREADY the successor and an upsert `DELETE`s nothing).

    Returns `[]` — this shape, and NO mutation — for an ID-ADDRESSED descriptor
    (`#9836`) whose `target_label` is not an addressable label. ⛔ An EMPTY LIST,
    not `None`: `None` sends the descriptor back to the plain-upsert fall-through
    in `_declared_mutations`, which has no superseded-endpoint gate — it would
    write a relation row AT the retired point (or raise, for a label the record
    cannot address) while the graph leg `continue`s. That is the
    `live != record-rebuild` divergence this family exists to close, one shape
    over. `[]` is the record's half of the graph's SKIP: a descriptor neither
    route can address moves NOTHING and deletes NOTHING, and the plain-upsert
    path is NOT that no-op (unreachable from a live producer either way — the
    producer only emits a label `id_addressed_target` resolved).

    Two statements, in this order, and both gated on the SAME condition: the
    descriptor has an effect only when `src` is (a) TERMINAL and (b) has a
    surviving successor — i.e. exactly `_src_is_terminal(src)` and
    `_final(src) != src` on the graph side. Without the gate the pair would
    delete a live point's own edge and re-create it under a successor that a
    dropped supersede fold never produced; with it, the no-move case (a live
    re-created incarnation, a self-supersede) is a clean no-op instead of the
    delete-then-insert churn that erased `confidence` in the measured
    target-only attempt.

    1. `DELETE` the row at the SUPERSEDED point — the resurrection the graph's
       delete-leg removes. Keyed on the resolved target, as the fold's re-query
       is (`MATCH (old)-[r]->(t) WHERE ID(t)=$tid`); `idx` is deliberately NOT in
       the predicate, because the graph deletes the edge by its INTERNAL id (the
       descriptor carries no `idx`, and the structural writers all leave it 0).
    2. `INSERT` the same row at the DIRECT successor — `succ[src]`, the point
       the supersede that emitted this descriptor actually named — WITH the
       descriptor's TRANSFERRED attributes (the `⛔ #10303` block below this
       docstring). ⛔ ONE HOP, not `_final(src)` (the terminal endpoint of the
       chain): the graph's transfer is `supersede_point(old, new)`'s
       `MERGE (new)-[:<rel>]->(t) ON CREATE SET nr += $attrs`, so the edge is
       created at `new` and each LATER supersede carries it one more hop with
       the value it holds at that moment. Resolving straight to the terminal
       collapses a chain's descriptors onto one destination row — and a sibling
       pair's too — and the two shapes then need OPPOSITE precedence: a chain's
       LAST transfer created the final edge (so its payload must win), a sibling
       pair's FIRST did (so its payload must win). One INSERT per descriptor, at
       ITS OWN successor, gets both right for free: the `ON CONFLICT` clause does
       the job `ON CREATE SET` does on the graph side, and the next link's DELETE
       removes the intermediate row exactly as live's supersede removes the
       intermediate edge.
       `ON CONFLICT … DO NOTHING`, not `DO UPDATE`, because since `#10139` the
       graph's transfer is `MERGE (s)-[:<rel>]->(t) ON CREATE SET nr += $attrs`
       (`projection/__init__.py`, the pass-2b structural replay leg): `ON
       CREATE`, so #9417's rule holds — a successor's OWN live value wins — and
       `DO NOTHING` is that SAME precedence on this side of the house. A row the
       successor does not have is INSERTED carrying the retired edge's
       attributes; a row it already has is left untouched, byte for byte,
       exactly as `ON CREATE SET` leaves it. `DO UPDATE` would overwrite the
       successor's value with the retired point's — the measured 0.91 → 0.42
       regression `#9417`'s review P1 exists to prevent — and `<rel>` is the
       INTERPOLATED `etype`, not a parameter: Cypher
       refuses a parameter as a relationship type (`-[:$param]->` is invalid —
       Neo4j Cypher Manual, Syntax → Parameters), which is why the writer
       f-string-formats the type into the pattern. The no-self-edge predicate
       (`destination != resolved target`) mirrors the fold's `E2E-11.6` guard:
       a chain that collapses the endpoints onto one node must not mint
       `(X)-[:aboutPoint]->(X)`.

    ⛔ #10303 (P1): the moved row CARRIES the transferred attributes — the same
    `_DIRECT_EDGE_ATTR_KEYS` set the fold replays, read FLAT off the descriptor
    exactly as `sdk.supersede_point` emits them (`_relation_upsert_statement`'s
    consumer reads an attribute payload the same way, `{k: payload[k] for k in
    rel.attrs}`). Before this, the descriptor carried the values (#10139) and
    this route still wrote an empty row: the journal-rebuild and record-rebuild
    routes then disagreed about the same journal on a data-bearing property,
    which is the `#9553` class this module polices. They are routed by
    `_split_properties`, not by this function: `direction`/`confidence`/
    `weight`/`label`/`batch_id` are COLUMNS of `public.relation`, so they land on
    the row's columns (and the `props` tail stays `{}` for them); a name with no
    column would land in the tail instead. ⚠️ So the record's own `props` tail is
    NOT where to look for the carry — the columns are.

    ⚠️ NAMED RESIDUALS, not fixed here: (a) `sourceVersion` is NOT carried — the
    fold's transfer and replay drop it too (a pre-existing `extractedFrom`
    anchor loss `projection/edges.py` states), so the two routes agree by both
    losing it rather than the record keeping an attribute the graph does not
    have; (b) `#2488`'s
    survivor-filtered `succ` map has no record-side expression, so an id-reuse
    journal (a point re-created live under a used id) is resolved here as
    `point.status` says at the moment the record runs — which is the LIVE order,
    not the rebuild's post-filter one; (c) a CYCLIC supersede does NOT agree
    with the graph route once it carries a descriptor PER HOP. This walk is
    `path`-guarded and moves ONE hop per descriptor (ending at the LAST hop's
    successor), while pass-2b's `_final` returns the first REPEATED node, so
    `_final(src) == src` and its create is SKIPPED — after the delete-leg above
    that guard has already removed the edge the previous hop created, leaving the
    graph with NO edge. The two agree only on the ONE-HOP cycle the PGlite
    `9972-cycle` case pins (both land on that hop's successor, `y`), which is
    what live did; `#2498` makes the multi-hop shape unproducible by a live
    writer (the closing hop is refused — a dead target cannot be
    re-terminalized), so this is a fabricated-journal-only divergence, named
    here rather than described as agreement. Pinned by
    `tests/test_pointsuperseded_rebuild.py`::
    `test_a_cycle_with_a_descriptor_per_hop_loses_the_edge_at_rebuild`.
    """
    etype = record.get("edge_type")
    # TWO routes, ONE mutation (#9836). The router is the REL SET, and the two
    # families differ in exactly one thing: HOW the target is addressed.
    #
    #   * the snapshot-derivable family (`_STRUCTURAL_REL_LABELS`) addresses it by
    #     the label's NATURAL replay key — the label is a function of the rel;
    #   * the id-addressed family (every transferred structural predicate not in
    #     the derivable set) addresses it by the node's OWN `id`, and the label
    #     is whatever the DESCRIPTOR observed live. It is read off the record
    #     and validated against the addressable
    #     set before it reaches SQL — the same allowlist discipline the graph's
    #     replay leg applies, so a forged or stale label can never interpolate
    #     into a query it was not checked against.
    #
    # ⛔ `None` (not this shape) keeps every other descriptor on the existing path
    # byte for byte: a 2a direct descriptor (`src` is already the successor), a
    # `delete_only` guard (handled by its own arm) and a malformed record.
    by_id = isinstance(etype, str) and etype in _ID_ADDRESSED_STRUCTURAL_RELS
    if by_id:
        label = record.get("target_label")
        if (not isinstance(label, str)
                or label not in _ID_ADDRESSED_TARGET_ADDRESSING):
            # A descriptor whose label cannot be addressed moves NOTHING and
            # deletes NOTHING — never a partial move (the DELETE without the
            # INSERT is the measured defect the atomic `moved` gate exists to
            # prevent, one line below). The graph leg SKIPS the same descriptor
            # (`continue`), so the two routes agree on the miss — and `[]` is
            # how this layer says SKIP: returning `None` would fall through to
            # `_relation_upsert_statement`, whose plain upsert has no
            # superseded-endpoint gate and therefore writes a row at the RETIRED
            # point (or raises `RecordProjectionError` for a label outside the
            # node vocabulary) where the graph holds nothing.
            return []
    else:
        label = (_STRUCTURAL_REL_LABELS.get(etype)
                 if isinstance(etype, str) else None)
        if label is None:
            return None
    src, tgt = record.get("src"), record.get("tgt")
    if not (isinstance(src, str) and src and isinstance(tgt, str) and tgt):
        return None  # malformed: the existing path raises the same refusal
    rel_type, _src_label, _src, _tgt_label, _tgt, idx = _relation_coordinates(
        RelationUpsert(), record)
    cte, cte_params = _supersede_chain_cte(org_id, graph_id, src)
    # TWO renderings of the SAME resolution: the DELETE compares one column to a
    # bare SCALAR subquery, the INSERT joins the aliased one as a FROM item. One
    # rule, one helper — the alias is the only difference, so neither can drift.
    tgt_scalar, tgt_scalar_params = _structural_target_resolution(
        org_id, graph_id, label, rel_type, tgt, "", by_id=by_id)
    tgt_select, tgt_params = _structural_target_resolution(
        org_id, graph_id, label, rel_type, tgt, "tgt", by_id=by_id)
    # The move exists only for a TERMINAL src with a surviving successor AND a
    # reachable DESTINATION — the DIRECT successor's own row (`depth = 2`), or
    # the explicit live top named by a reconciliation pending-owner descriptor.
    # The third conjunct is what makes the pair atomic: a successor whose
    # `point` row the record does not hold (or a path-guarded cycle that never
    # leaves `src`) leaves `dest` empty, so without it the DELETE ran and the
    # INSERT wrote nothing: the row left the superseded point and never landed
    # anywhere.
    dest_override = record.get("dest")
    if isinstance(dest_override, str) and dest_override:
        dest_from_sql = (
            "SELECT p.node_key AS node_key FROM public.point p "
            "WHERE p.org_id = %s AND p.graph_id = %s AND p.node_key = %s"
        )
        dest_scalar = (
            "(SELECT p.node_key FROM public.point p "
            "WHERE p.org_id = %s AND p.graph_id = %s AND p.node_key = %s)"
        )
        dest_params = [org_id, graph_id, dest_override]
        moved = ("(SELECT terminal FROM succ WHERE depth = 1) "
                 "AND EXISTS (SELECT 1 FROM succ WHERE next_id IS NOT NULL) "
                 f"AND EXISTS ({dest_scalar})")
    else:
        dest_from_sql = "SELECT node_key FROM succ WHERE depth = 2"
        dest_params = []
        moved = ("(SELECT terminal FROM succ WHERE depth = 1) "
                 "AND EXISTS (SELECT 1 FROM succ WHERE next_id IS NOT NULL) "
                 "AND EXISTS (SELECT 1 FROM succ WHERE depth = 2)")
    delete = Statement(
        f"{cte}DELETE FROM public.relation "
        "WHERE org_id = %s AND graph_id = %s AND rel_type = %s "
        "AND src_label = 'Point' "
        "AND src_key = (SELECT node_key FROM succ WHERE depth = 1) "
        f"AND tgt_label = %s AND tgt_key = {tgt_scalar} "
        f"AND {moved}",
        [*cte_params, org_id, graph_id, rel_type, label,
         *tgt_scalar_params, *dest_params],
    )
    carried = {k: record[k] for k in _DIRECT_EDGE_ATTR_KEYS if k in record}
    col_values, tail = _split_properties(
        "relation", carried,
        columns=columns if columns is not None else table_columns(),
        refused=refused if refused is not None else refused_props_names(),
    )
    attr_columns = list(col_values)
    insert_columns = ["org_id", "graph_id", "rel_type", "src_label",
                      "src_key", "tgt_label", "tgt_key", "idx",
                      *attr_columns, "props"]
    select_list = ", ".join([
        "%s", "%s", "%s", "'Point'", "dest.node_key", "%s", "tgt.node_key",
        "%s", *(["%s"] * len(attr_columns)), "%s",
    ])
    insert = Statement(
        f"{cte}INSERT INTO public.relation ({', '.join(insert_columns)}) "
        f"SELECT {select_list} "
        f"FROM ({dest_from_sql}) dest, "
        f"{tgt_select} "
        "WHERE dest.node_key <> tgt.node_key "
        f"AND {moved} "
        "ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, "
        "tgt_label, tgt_key, idx) DO NOTHING",
        [*cte_params, org_id, graph_id, rel_type, label, idx,
         *(_jsonb_or_scalar(c, v) for c, v in col_values.items()),
         json.dumps(tail), *dest_params, *tgt_params, *dest_params],
    )
    if label == "Source" and rel_type == "extractedFrom":
        return [_adopt_source_reference(org_id, graph_id, tgt), delete, insert]
    return [delete, insert]


def _op_dispatch_statements(
    org_id: str,
    graph_id: str,
    dispatch: OpDispatch,
    payload: Mapping[str, Any],
    columns: Mapping[str, frozenset[str]],
    refused: Mapping[str, frozenset[str]],
    source_position: int | _SourceAllocation | None = None,
) -> list[Statement]:
    op = payload.get("op")
    label = payload.get("label")
    if not isinstance(op, str):
        raise RecordProjectionError("EntityMutated record carries no `op`")
    if op in dispatch.refused_ops:
        raise RefusedJournalOperation(f"EntityMutated op={op!r}: {dispatch.refused_ops[op]}")
    table = dispatch.table_for_label.get(str(label))
    if table is None:
        raise RecordProjectionError(
            f"EntityMutated names label {label!r}, which is not a record node "
            f"label ({sorted(dispatch.table_for_label)})"
        )
    node = Node(table, str(label), NODE_TABLES[table][1])
    state = payload.get("state")
    state = state if isinstance(state, Mapping) else {}
    # ── #15708: derive the alias MIRROR, in Python, exactly once ──
    # A record whose `state` carries `aliases` must also carry `_aliasText`, or the
    # record leg's text expression (`record_lexical.LABEL_SERVED`, now
    # `... || coalesce(props->>'_aliasText', '')`) indexes nothing for it — and a
    # record-sourced rebuild would materialise a node the journal replay makes
    # searchable. Deriving it here (rather than in the trigger/SQL) is deliberate:
    # `_aliasText`'s ORDERING is part of its value — the graph's fold derives it
    # with `alias_policy.derive_alias_text` — and a `string_agg(DISTINCT …)` in
    # SQL has no stable order, which would make live and replay disagree on the
    # property. ONE derivation, in the language the graph side uses.
    # ⛔ A COPY: `payload["state"]` is the caller's dict and is also read by the
    # journal; writing a derived key into it would change the record's own bytes.
    _state = dict(state)
    if "aliases" in _state and "_aliasText" not in _state:
        # ⛔ ABSOLUTE, never a relative import: this module is loaded BY FILE PATH
        # by `supabase/tests/pglite/validate.mjs` as a PACKAGE-LESS module, so a
        # relative import anywhere on the plan path raises `ImportError` and kills
        # the schema drill — the exact hazard the allocator note below records
        # (measured again here: `#7969 record projection` died on it). The absolute
        # form resolves under BOTH loads ONLY because the harness puts the repo
        # root on `sys.path` for it: ⛔ THIS COMMENT STOOD HERE CLAIMING "the drill
        # runs at the repo root and the tree is installed", AND BOTH HALVES WERE
        # FALSE (measured on 1d8a2f23 — the workflow `cd`s into
        # `supabase/tests/pglite` before `npm run validate`, so `-c`'s `sys.path[0]`
        # was that directory and this line raised `ModuleNotFoundError: No module
        # named 'tortoise'`, redding `schema-drill`). The premise is now carried by
        # code, not by a sentence: `PROJECTION_PY` inserts the tree above
        # `tortoise/` at `sys.path[0]` before it execs this file.
        from tortoise.alias_policy import derive_alias_text

        _derived_text = derive_alias_text(_state.get("aliases"))
        if _derived_text is not None:
            _state["_aliasText"] = _derived_text
    state = _state
    # The record's identity is the journal `id` — the SAME key the graph fold
    # matches (`_ENTITY_ID_PROP`). Since #9881 (`Object`/`Subject`) and #15735
    # (`Source`) every label this dispatch reaches pins `node_key = id`, so
    # `_ENTITY_MATCH_COLUMNS` matches the journal id on the indexed `node_key`;
    # `state.name`/`state.url` remain a defensive fallback for a LEGACY state
    # record that carries no id (a pre-key-move spelling; a row that no longer
    # holds that key simply matches 0 rows, a no-op).
    key = (payload.get("id") or payload.get("key")
           or state.get("name") or state.get("url"))
    if not isinstance(key, str) or not key:
        raise RecordProjectionError(f"EntityMutated op={op!r} carries no key")
    match = _ENTITY_MATCH_COLUMNS.get(table, ("node_key",))
    if op in dispatch.delete_ops:
        # SDK deletes already journal the stable ID (a URL for ID-less
        # legacy Sources). Retrying one must never resolve a new URL owner.
        return _delete_statements(org_id, graph_id, node, key, match=match,
                                  cache_tier=payload.get("cache_tier"))
    if op in dispatch.patch_ops:
        # #9881 — `state` is the write's FULL applied map, and for a rename that
        # map contains the new `name`. It used to be filtered out of the patch
        # because `name` WAS the key: writing it would have moved the key without
        # moving `node_key`, which the schema's `chk_*_node_key_is_contract_key`
        # refuses. The key is the `id` now, so `name` is an ORDINARY mutable
        # column and the applied map is written as it stands — a rename moves the
        # name and nothing else.
        #
        # ⛔ A rename names its entity by its STABLE ID and nothing else. The
        # `state.name` fallback below exists for state ops that name a legacy
        # node; for a rename it would be exactly backwards ("rename the entity
        # whose name is X to Y" is the pre-#3590 model, and it cannot say WHICH
        # of two same-name entities was renamed). Refuse it here, where the
        # record is known, instead of emitting a patch that matches 0 rows.
        if op == "rename" and not isinstance(payload.get("id"), str):
            raise RecordProjectionError(
                "EntityMutated op='rename' carries no `id`: a rename names its "
                "entity by the STABLE id (#3590/#9881), so a record that only "
                "carries a name cannot say which entity moved, and patching by "
                "name would rename 0 rows — or the wrong one — in silence")
        col_values, tail = _split_properties(
            table, dict(state),
            columns=columns, refused=refused,
            # #10017 R2: `cache_tier` is a placement declaration, so the
            # `EntityMutated` path must drop it too. Without it a `state` map
            # carrying the tier writes `object.props`/`subject.props`, and a
            # record-sourced rebuild sets it on the node while the journal
            # replay strips it (`_META_KEYS`) — the two rebuild routes diverging
            # on a property, which is the class this change exists to close.
            drop=dispatch.never_store.get(table, frozenset()) | {"cache_tier"},
            # This arm ends in `_patch_statement`, and the graph's
            # `EntityMutated` fold writes `state` through the same
            # `SET n += $props` an update does — so a Mapping-valued flatten
            # column is CLEARED on both sides, not kept (#11783, measured: see
            # `_record_column_value`).
            patch=True,
        )
        # Mirror the graph: a trust edit keeps the existing type even
        # when its explicit Concept equals the old tier's inferred one.
        if not (table == "source" and op == "revise" and payload.get("source_trust")):
            _inject_kind_concept_columns(table, col_values, columns, payload)
        # ⛔ A RENAME THAT APPLIES NO NAME IS THE SILENT-KEEP DEFECT (#9881).
        #
        # `_patch_statement`'s "a patch with nothing to write is a 0-row no-op by
        # construction" fallback (`SET node_key = node_key`) is DELIBERATE for an
        # op whose content lives in a column the layer table refuses — #9974's
        # status-only `restatus` is exactly that shape (`never_store={"status"}`,
        # and that residual is tracked there, not changed here). A RENAME has no
        # such shape: its whole content IS the new name, so the same fallback can
        # only ever mean "keep the OLD name and report the mutation consumed".
        #
        # The shape is REACHABLE and this tree declares it: `name` is a reserved
        # `EntityMutated` envelope key (`projection::_ENTITY_MUTATION_RESERVED_KEYS`,
        # accepted by the one builder, `sdk._journal_entity_mutation(name=…)`),
        # and the GRAPH's fold is loud about a record carrying it — that builder's
        # own note says such a record "unfolds and is reported as a fold miss"
        # (`_warn_entity_mutation_fold_miss`: "a state-op miss is not exempt",
        # #3585). A silent RECORD half is how a replay and a rebuild come to
        # disagree about a node's name with no error at any layer, which is the
        # class #9881 exists to end.
        #
        # So: refuse it, by name, and say where the name has to arrive instead.
        # The producer's own record can never hit this — the ONE classifier
        # returns `"rename"` only where the applied map carries `name`
        # (`projection::classify_entity_mutation_op`) — so this guards the
        # unproduced/legacy shapes without blocking a real write.
        if op == "rename" and "name" not in col_values and "name" not in tail:
            raise RecordProjectionError(
                "EntityMutated op='rename' applies no `name`: the record would "
                "keep the OLD name and report the mutation consumed, in "
                "silence. A rename's whole content is the new name, so it must "
                "arrive in `state['name']` — the applied map the writer "
                "journals (#3590, `sdk._journal_entity_mutation`) — and not "
                "only as the envelope's reserved top-level `name`, which the "
                "graph's own fold does not read (#4769) and which would leave "
                "the two stores disagreeing with no error at any layer. "
                "Refusing here instead of emitting a 0-effect patch.")
        if table == "source":
            if ("url" in col_values and not col_values.get("canonical_url")
                    and "canonical_url" in columns[table]):
                col_values["canonical_url"] = _normalize_source_url(col_values["url"])
            # The Source row's SKOS triggers sync both edges from the effective
            # assignments and stable key. Re-resolving a former URL after the
            # UPDATE could target a different Source or miss the row entirely.
            return _source_edit_statements(org_id, graph_id, key, payload, col_values, tail, source_position)
        predicate = " OR ".join(f"{c} = %s" for c in match)
        if len(match) > 1:
            predicate = f"({predicate})"
        if node.table == "event" and (col_values or tail):
            from tortoise.live import is_terminal_status

            _ev_mut_inc_ev_st = col_values.get("event_status")
            _ev_mut_inc_term = (
                isinstance(_ev_mut_inc_ev_st, str)
                and is_terminal_status(_ev_mut_inc_ev_st, False, is_closed=None, stage_slot=None)
            )
            _ev_mut_rel_stale, _, _ = _pg_analytic_event_sql(
                "event.props",
                "_p._inc",
                is_event_recorded=False,
                cur_event_status_sql="event.event_status",
                inc_event_status_is_terminal=_ev_mut_inc_term,
            )
            _ev_mut_pred = " OR ".join(f"event.{c} = %s" for c in match)
            if len(match) > 1:
                _ev_mut_pred = f"({_ev_mut_pred})"
            src_key_select = (
                "SELECT event.node_key FROM public.event event "
                "CROSS JOIN (SELECT %s::jsonb AS _inc) AS _p "
                f"WHERE event.org_id = %s AND event.graph_id = %s AND {_ev_mut_pred} "
                f"AND NOT ({_ev_mut_rel_stale})"
            )
            src_params = (json.dumps(tail), org_id, graph_id, *([key] * len(match)))
        else:
            src_key_select = (
                f"SELECT node_key FROM public.{node.table} "
                f"WHERE org_id = %s AND graph_id = %s AND {predicate}"
            )
            src_params = (org_id, graph_id, *([key] * len(match)))
        # A typed provenance stub has no kind change in the patch, yet
        # the inserted row needs its type edge. Constrain this to the
        # stored assignment so a seed cannot replace a registration's pin.
        if table == "source" and payload.get("source_trust") and not col_values.get("kind_concept_id"):
            stub_kind = payload["source_trust"].get("kindConceptId")
            if stub_kind and "kind_concept_id" in columns[table]:
                src_key_select += " AND kind_concept_id = %s"
                src_params = (*src_params, stub_kind)
            else:
                stub_kind = None
        else:
            stub_kind = None
        rel_cols = {**col_values, "kind_concept_id": stub_kind} if stub_kind else col_values
        return [
            _patch_statement(org_id, graph_id, node, key, col_values, tail, match=match),
            *_kind_concept_relation_statements(
                org_id, graph_id, node.table, node.label,
                col_values=rel_cols,
                src_key_select=src_key_select,
                src_params=src_params,
            ),
        ]
    raise RecordProjectionError(
        f"EntityMutated op={op!r} is neither patched nor deleted nor declared "
        "refused — an undeclared op is the silent-skip defect"
    )


#: Record properties that are authority ONLY where the table has a column for
#: them. `actor_user_id` is §17.5-PRIMARY on the Episodic (session) layer and
#: nowhere else; the graph's `_META_KEYS` skip-set strips it from every other
#: node, so storing it in another table's props tail would make a record-sourced
#: rebuild diverge from a journal replay (see `_split_properties`).
_STORED_ONLY_IF_COLUMNED = frozenset({"actor_user_id"})

#: The envelope name a producer may NEST its node under instead of flattening it.
#: ONE entry, because only one exists: the fold unwraps exactly this carrier —
#: `inner = event.get("event", event)` (`projection/entities.py`, and the same
#: shape in `projection/__init__.py`) — and `ConversationMiner` is the producer
#: that uses it. Do NOT widen this list speculatively: an entry no fold reads
#: would materialize a row the folder never makes, which is the case the
#: snapshot guard below exists to prevent.
_NESTED_NODE_CARRIERS = ("event",)


def _nested_node_carrier(record: Mapping[str, Any],
                         key_from: str,
                         label: str | None = None) -> Mapping[str, Any] | None:
    """The nested mapping that CARRIES *key_from*, or None.

    Only consulted when the envelope itself cannot be keyed, so it can widen the
    accepted producer shapes and never re-point a record that already resolves.

    *label* widens the SEARCH to the label's mirrored key aliases, and exists
    because #15734 moved `Event`'s canonical key to `id` while the producers did
    not move with it: `ConversationMiner` emits `{event: {eventId: …}}` with no
    `id` at all, and a search for `id` alone would refuse every mined event
    (#9078's defect, re-opened from the other side). The alias is a SEARCH key
    here; what comes back is still resolved by `_key_value`, which is where the
    canonical answer is decided.
    """
    keys = (key_from, "eventId") if (label == "Event" and key_from == "id") \
        else (key_from,)
    for name in _NESTED_NODE_CARRIERS:
        nested = record.get(name)
        if isinstance(nested, Mapping) and any(
                nested.get(key) is not None for key in keys):
            return nested
    return None


#: `(record type, envelope key, rel type, source label, target label)` — the
#: edges a record carries as a *structural directive on its envelope* rather
#: than as a node property, so no `NodeSnapshot` column can hold them.
#:
#: `contains_session` (#3947) is the capture turn loop's
#: `(:Session)-[:CONTAINS]->(:Point)` link: the SDK/hosted writer MERGEs the
#: edge live and journals the session id on the `PointAdded`/`OperatorAdded`
#: ENVELOPE (`sdk.py::_write_capture_turns`), deliberately NOT in the point
#: payload, because a Point property of that name would let a caller forge a
#: container link on replay.
#:
#: ⛔ THE GAP THIS CLOSES (R5 / #9553, class 2). `_RECORD_ONLY_KEYS` drops
#: `contains_session` — correctly, it must never become a node prop — and that
#: drop ALSO dropped the EDGE: the record materialized the turn Point and no
#: `relation` row, so a **journal** rebuild restored the CONTAINS link (its fold
#: reads the same envelope key, `projection/__init__.py` →
#: `_upsert_point_edges(contains_session=…)`) while a **record-sourced** rebuild
#: did not. A capture therefore landed `relation` rows = 0 and lost the whole
#: session container on the S3/S9 route.
#:
#: The set is keyed on the RECORD TYPE, not on the node label, because the fold
#: honours the key for exactly `PointAdded`/`OperatorAdded`
#: (`projection/__init__.py::apply`). A label-keyed rule would let a stray
#: `contains_session` on any other Point record mint a `relation` row the graph
#: never wrote — the record richer than the graph, which is the one direction
#: Interface A forbids.
#:
#: ⛔ NOT covered here, named so the next reader does not infer it. Point-PROPERTY
#: edges are carried by their OWN declarations, not this one:
#: `_POINT_PROPERTY_RELATIONS` (class 1, `extractedFrom`) and
#: `_OPERATOR_RELATION_RECORDS` (class 3 — the operator's `IMPL`/`NAND`/`hasPart`,
#: its reverse `INPUT`, and the canonical `mitigated_by` mirror).
#:
#: The STRUCTURAL predicates (`ownedBy`/`hasPart`/`dependsOn`/`wasDerivedFrom`,
#: `references`, the bare `about*` mints) are class 4, and they are carried by the
#: `DirectEdgeCreated` descriptor this module already handles below — the missing
#: half was the PRODUCER, not this fold. Since `#9553` the structural-edge lane's
#: two mints journal that record (`projection/edges.py::_record_structural_edges`
#: ← `TortoiseSDK._record_structural_edge`), so those edges land a `relation` row
#: with `source_label`/`target_label` naming the endpoints' tables. What stays
#: missing is NAMED, not implied:
#:   * `tags` → `TAGGED`: the target is a `:Tag` node and `NODE_TABLES` has no
#:     `tag` table, so the record holds no `(Tag, key)` identity for
#:     `relation.tgt_key`'s composite FK to point at — a schema decision, not a
#:     projection one;
#:   * a `:Source` endpoint (`aboutDocument`, `:Source`-anchored `references`):
#:     now carried — pass-2b sweeps `:Source` by its canonical `id` alongside
#:     `EPISTEMIC_LABELS` (`projection/edges.py`, `RECORD_ADDRESSABLE_EDGE_LABELS`).
#:     A legacy id-less `:Source` is still declined and reported per write.
#:   * `about*` when no `EntityLinked` record exists is now carried by the bare
#:     `create_about_edge` mint, on the same `DirectEdgeCreated` route.
#:   * ⚠️ **THE `idx` RESIDUAL (#9844), measured, not inferred.** A
#:     `DirectEdgeCreated` descriptor carries no `idx`, so
#:     `_relation_coordinates` defaults it to `0` — while `relation`'s conflict key
#:     INCLUDES `idx` and an operator's own `hasPart`/`IMPL`/`NAND` rows carry
#:     `idx = enumerate(inputs)`. Mint the edge the operator's record already
#:     carries at `idx >= 1` and the record gains a SECOND row for ONE graph edge
#:     (measured: `create_operator("composedOf", a, [b])` then
#:     `create_edge("hasPart", op, b)` leaves the LIVE graph unchanged at two rows
#:     — the `MERGE` is property-agnostic and dedups onto the `idx=1` edge — while
#:     the record route computes `(op, b, hasPart, 0)` beside `(op, b, hasPart, 1)`).
#:     The PRODUCER cannot fix it (the mint takes no property parameter, §9.6, and
#:     cannot read the `idx` the existing edge carries), so the fix belongs to this
#:     layer and needs its own test: insert only when no row already exists for the
#:     `(org, graph, rel_type, src, tgt)` triple, for the `DirectEdgeCreated` family
#:     only, so `DirectEdgeRepoint` and the re-linking families are untouched.
#:     Filed as **#9844**.
_ENVELOPE_RELATIONS: tuple[tuple[str, str, str, str, str], ...] = (
    ("PointAdded", "contains_session", "CONTAINS", "Session", "Point"),
    ("OperatorAdded", "contains_session", "CONTAINS", "Session", "Point"),
    # #10017 R2/step 7: the carrier's turns are `public.point` rows for the SAME
    # session the per-turn `PointAdded` records linked, so the `relation` rows the
    # record holds are unchanged by the producer turnover — `_turn_row_statements`
    # applies this directive once PER TURN (one envelope, N targets).
    (TURNS_RECORD_TYPE, "contains_session", "CONTAINS", "Session", "Point"),
)


def _writable_endpoint_id(value: Any) -> bool:
    """True when the FOLD would key a node on `value` — `_writable_container_id`.

    ⛔ The fold is the authority. `_upsert_point_edges` gates a
    `contains_session` on truthiness (`isinstance(contains_session, str) and
    contains_session`) and then hands it to `_link_session`, whose gate is
    `projection._writable_container_id` — `_writable_id` (rejects a non-str, the
    empty string, a NUL and a lone surrogate) PLUS the BLANK refusal. This
    predicate must stay value-for-value equal to it; a stricter rule here would
    make the record POORER than the graph and a looser one would make it
    RICHER, and both are rebuild-lane divergences.

    The BLANK refusal is measured, not stylistic, and it is why an earlier draft
    of this module could not simply call `_writable_id` (#9553 review P2): on an
    indexed graph (`_ensure_indexes` creates `CREATE INDEX FOR (s:Session) ON
    (s.id)`) FalkorDB's equality filter does not match a whitespace-only string
    (#9599) — `MATCH (s:Session) RETURN s.id` lists `'   '` while `MATCH
    (s:Session {id:'   '})` returns 0 — so `_link_session` re-MERGEs a DUPLICATE
    `:Session` and then lands NO edge, while Postgres (no such quirk) would
    happily hold the row. Streaming the row anyway would rebuild a relation the
    graph never wrote, so the refusal lives in `_writable_container_id` and BOTH
    folds use it.

    Restated rather than imported because this module is loaded STANDALONE —
    the PGlite harness `spec_from_file_location`s it, so a package-relative
    import raises there. The two are pinned EQUAL over a value table by
    `tests/test_record_projection.py::test_the_envelope_endpoint_gate_is_the_folds_own_rule`,
    so a drift in either one is a red.

    The NUL / lone-surrogate refusals are not cosmetic on THIS side either:
    Postgres refuses a NUL in `text` and the driver cannot encode a lone
    surrogate, so admitting either would turn a fold SKIP into a failed
    replay.
    """
    if not isinstance(value, str) or not value or not value.strip():
        return False
    if "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False  # lone surrogate
    return True


def _envelope_relation_statements(
    org_id: str,
    graph_id: str,
    record: Mapping[str, Any],
    record_type: Any,
    target_key: str,
    columns: Mapping[str, frozenset[str]],
    refused: Mapping[str, frozenset[str]],
) -> list[Statement]:
    """The `relation` rows a record's ENVELOPE directs, as upserts.

    Returned AFTER the node upsert by the caller so the target endpoint's
    `node_identity` row exists before the insert — `relation.src_key`/`tgt_key`
    are composite FKs into it, and an FK violation here lands on
    `record_write_failures`, invisible without #9551 (the ordering half of
    G4).

    The SOURCE endpoint is resolved, never minted (`_endpoint_resolution`), so a
    session the record does not hold produces ZERO rows instead of a phantom
    identity — the fold's own `"absent"` verdict. That is the honest answer for
    a pre-#3664 journal (no `SessionRecorded`, so no `session` row) and it
    matches the fold only partially: `_link_session` MINTs a minimal
    `:Session` stub on that path. The record does NOT copy that fallback —
    minting a node from an edge directive would materialize a `session` row no
    record created, which is the divergence class #9078 review refused.

    An endpoint id is admitted by `_writable_endpoint_id` — the fold's own
    rule (`projection._writable_container_id`), NOT a stricter one. A
    non-string, an EMPTY or BLANK string, a NUL or a lone surrogate emits
    nothing; the blank case is the one that LOOKS like a divergence and is not
    (see that predicate's docstring: an indexed graph cannot match a
    whitespace-only key, so the fold lands no edge for it either).

    A SAME-ID pair (`contains_session == the Point's id`) is NOT refused. The
    fold's `_link_session` MATCHes `(s:Session {id:$sid})` and
    `(t:Point {id:$tid})` as two separate BOUND variables, so with `sid == tid`
    the differing labels still bind two distinct nodes and the MERGE writes the
    edge. `relation` holds it just as well — `node_identity` (and the composite
    FK behind both endpoint columns) is keyed on `(label, key)`, so
    `(Session, x)` and `(Point, x)` are two identities, not one. An earlier
    draft refused this pair on the false premise that "one node cannot be both
    ends"; the producer cannot emit it today (`_capture_turn_id` suffixes the
    session id) but the record's job is to mirror the fold, not to encode
    today's producer.
    """
    statements: list[Statement] = []
    for rel_type_of, env_key, rel_type, src_label, tgt_label in _ENVELOPE_RELATIONS:
        if rel_type_of != record_type or tgt_label != "Point":
            continue
        source = record.get(env_key)
        if not _writable_endpoint_id(source):
            continue
        statements.extend(_relation_upsert_statement(
            org_id, graph_id, RelationUpsert(),
            {
                "edge_type": rel_type,
                "src": source,
                "tgt": target_key,
                "source_label": src_label,
                "target_label": tgt_label,
            },
            columns=columns, refused=refused,
        ))
    return statements


#: R5 / #9553 **class 1** — the edges the graph fold derives from a Point's own
#: PROPERTIES, keyed `(record type, prop, rel_type, target label)`.
#:
#: ⛔ WHY A DECLARATION AND NOT A SPECIAL CASE. `_upsert_point_edges`
#: (`projection/entities.py`) is the fold's ONE edge writer. What it derives from
#: the payload:
#:
#:   * `extractedFrom` → `(Point)-[:extractedFrom]->(Source)`, one edge per ref,
#:     fanned out many-to-many (#3263) by `_link_source` — **carried HERE**;
#:   * `contains_session` → CONTAINS — carried by the ENVELOPE directive above
#:     (`_ENVELOPE_RELATIONS`, class 2, #9594);
#:   * `p.operator` → `IMPL`/`NAND`/`hasPart` + the reverse `INPUT` + the
#:     canonical `mitigated_by` reverse (`edges.py::_create_edges`) — **carried
#:     by `_OPERATOR_RELATION_RECORDS`, class 3**: the carrier is the Point's own
#:     descriptor, and the pair is emitted together there, so the record's edge
#:     census agrees with the journal's for both halves. Its endpoints resolve
#:     across FOUR labels (:Point/:Subject/:Object/:Event, #7902), which is why
#:     that family builds its own row statement (labels as subselect columns);
#:   * `aboutEntities` → `about*` — the PointAdded snapshot itself is not
#:     resolved here (`_create_about_edges` runs a live name cascade); live
#:     Point creation now mints those edges through `create_about_edge`, whose
#:     `DirectEdgeCreated` carrier projects them. `EntityLinked` (#3664) carries
#:     capture-resolved edges. The stored-vs-derived ruling for `about*` is KEEP
#:     (owner, 2026-09-23);
#:   * `tags` → `TAGGED` — NOT carried here: the target is a `:Tag` node, and
#:     `NODE_TABLES` has no `tag` table, so the record holds no `(Tag, key)`
#:     identity for `relation.tgt_key`'s composite FK to point at. That family
#:     needs a record-side `:Tag` node first, which is a schema decision, not a
#:     projection one.
#:
#: The ONE family carried above (`extractedFrom`) covers the materialisation
#: types below; the rest are named above and in `04-projection.md` §3 /
#: `08-hosted-prerequisites.md` §R5 so the next reader meets the boundary
#: instead of inferring it from a green suite.
#:
#: ⛔ FOUR TYPES, NOT TWO — AND THE FOLD'S TWO ROUTES DO NOT AGREE ABOUT THEM.
#: `apply()` materialises a Point from FOUR arms, and three of them reach
#: `_upsert_point_edges` (which reads the payload's FULL ref set through
#: `_point_all_source_refs` — `extractedFromAll` when the payload states a
#: non-empty list, else `extractedFrom` — with no type gate of its own):
#:
#:   * `PointAdded` / `OperatorAdded` → `self._upsert(p)`;
#:   * `PointPromoted` → `self._upsert(gated_promote_payload(p, …))`;
#:   * `OperatorPromoted` → `self._upsert(_promotion_point_with_operator(p))`.
#:
#: Neither wrapper drops `extractedFrom` (`gated_promote_payload` withholds
#: `status` only; `_promotion_point_with_operator` only SYNTHESISES the nested
#: `operator` key), and promote emitters journal the full `get_point(id)`
#: property set (`sdk.promote_point`) — so a promote-only record (the #2256
#: capture case, where the promote IS the operator's only durable record)
#: re-derives the provenance edge on the `apply()` route. `_JOURNAL_POINT_
#: MATERIALIZATION_TYPES` names exactly these four, and the record follows it:
#: declining the two promote rows would leave the record POORER than the graph
#: on the engine `rebuild` / `recover_from_log` actually run.
#:
#: The two rebuild routes genuinely diverge here — `rebuild_all`'s pass 2 gates
#: on `PointAdded`/`OperatorAdded` only (`projection/__init__.py`, "Pass 2 edge
#: wiring") — so on THAT route the promote-derived edge is not re-derived at all.
#: The record follows `apply()` deliberately: it is the chronological, journal-
#: order engine, and carrying the edge cannot be wrong when the record holds the
#: payload that derives it (the row is FK-bound to a Point and a Source the
#: record itself materialised — nothing is minted). The pass-2 gate is named in
#: `04-projection.md` §3 so the narrower route is visible rather than inferred.
#: A normal `PointAdded` → `PointPromoted` journal converges on ONE row: the
#: relation's UNIQUE identity keys the upsert, and a promote snapshot carrying a
#: NEW ref adds a second row exactly as the fold's `MERGE` adds a second edge.
_POINT_PROPERTY_RELATIONS: tuple[tuple[str, str, str, str], ...] = (
    ("PointAdded", "extractedFrom", "extractedFrom", "Source"),
    ("OperatorAdded", "extractedFrom", "extractedFrom", "Source"),
    ("PointPromoted", "extractedFrom", "extractedFrom", "Source"),
    ("OperatorPromoted", "extractedFrom", "extractedFrom", "Source"),
)

#: The one declared POINT property whose refs the record reads through the fold's
#: own fallback (`_point_all_source_refs`) instead of off the named property.
#: `_fold_source_evidence` keeps it a scalar and carries the folded set beside it
#: on `extractedFromAll` (#7704), so the record has to read the SET — the same
#: selector the journal replay's `_upsert_point_edges` uses — or it materialises
#: one edge where the graph holds N.
#: ⚠️ All four declared rows name this ONE property today, so the selector's
#: `else` arm (`_point_property_refs` off the named prop) is a FORWARD guard for
#: a second declared point property, not a live branch: nothing constructs it
#: and no pin reds if it is wrong. Said here so it is not read as coverage.
_POINT_FOLDED_PROP = "extractedFrom"


#: ``tortoise/source_identity.py``'s canonicalisation constants, restated for the
#: STANDALONE load (the PGlite harness `spec_from_file_location`s this module, so
#: a package-relative import raises there). Pinned to the originals over a value
#: table by `tests/test_record_projection.py::test_the_source_canonicaliser_is_the_folds_own`.
_SOURCE_NETWORK_SCHEMES: frozenset = frozenset({"http", "https"})
_SOURCE_DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443}
_SOURCE_TRACKING_PARAMS: frozenset = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "utm_name", "utm_reader", "utm_creative_format",
    "utm_marketing_tactic", "utm_source_platform",
    "fbclid", "gclid", "dclid", "gbraid", "wbraid", "msclkid",
    "mc_cid", "mc_eid", "igshid", "mkt_tok", "_hsenc", "_hsmi",
    "yclid", "twclid", "vero_id",
})


def _normalize_source_url(url: Any) -> Any:
    """`source_identity.normalize_source_url` — the Source's canonical identity.

    The fold does NOT address a ``:Source`` by the raw ``extractedFrom`` ref:
    `_mint_source_stub` calls `resolve_source_key` FIRST, which canonicalises the
    ref and returns the ``url`` of any Source already registered under that
    canonical form, and only then MERGEs. So a point whose ref is a TRACKING-PARAM
    or trailing-slash VARIANT of a registered Source lands its edge on the
    REGISTERED node, not on the variant spelling.

    A record that matched the raw ref alone would therefore resolve onto no row
    and land NOTHING while the journal rebuild restored the edge — a silent
    provenance loss on exactly the family this change carries (#9553 review P1).
    This restates the canonicaliser so the record can mirror that resolution.

    Restated rather than imported for the same STANDALONE reason as the sibling
    helpers; pinned value-for-value to the original over a table that exercises
    every branch (network/non-network, tracking params, query sort, default port,
    IPv6, fragment, trailing slash, malformed) by
    `test_the_source_canonicaliser_is_the_folds_own`.
    """
    if not isinstance(url, str) or not url:
        return url
    scheme_sep = url.find(":")
    if scheme_sep <= 0:
        return url
    scheme = url[:scheme_sep].lower()
    if scheme not in _SOURCE_NETWORK_SCHEMES:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if parts.scheme.lower() not in _SOURCE_NETWORK_SCHEMES:
        return url
    host = (parts.hostname or "").lower()
    if not host:
        return url
    if ":" in host:  # IPv6 literal — urlsplit strips the brackets
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        return url
    if port is not None and port != _SOURCE_DEFAULT_PORTS.get(scheme):
        host = f"{host}:{port}"
    path = parts.path or "/"
    while "//" in path:
        path = path.replace("//", "/")
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    if not path:
        path = "/"
    kept = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in _SOURCE_TRACKING_PARAMS
    ]
    kept.sort()
    return urlunsplit((scheme, host, path, urlencode(kept), ""))


def _point_raw_refs(value: Any) -> list[Any]:
    """`_point_source_refs`'s normalisation: the refs the fold would FAN OUT.

    A bare `str` is ONE ref (never iterated character-wise), any other value is a
    sequence, and falsy members are skipped. The CONTAINER gate is
    `_link_source`'s: a `str` or a `list`/`tuple` is a ref collection, and
    anything ELSE fans out to NOTHING (`#8171` review P1: a dict was
    `list()`-ed into its KEYS and each key minted as its own `:Source` —
    invented provenance). Restated rather than imported because this module is
    loaded STANDALONE (`spec_from_file_location`, where a package-relative
    import raises).
    """
    if isinstance(value, str):
        refs = [value]
    elif isinstance(value, (list, tuple)):
        refs = list(value)
    else:
        return []
    return [ref for ref in refs if ref]


def _point_property_refs(value: Any) -> list[str]:
    """The refs of a point PROPERTY that can land a `relation` row, per ref.

    The graph rejects blank references before deriving a Source ID and
    skips non-string or unwritable endpoints. Keep the same rule here so
    journal replay and record restoration agree on provenance.
    """
    return [ref for ref in _point_raw_refs(value)
            if _writable_endpoint_id(ref)]


def _point_all_source_refs(snapshot: Mapping[str, Any]) -> list[Any]:
    """`_point_all_source_refs`'s rule: the Point's FULL held ref set (#7704).

    A dedup fold keeps the convenience property ``extractedFrom`` a SCALAR (or
    the array the Point was born with) — it is what ``query`` matches by
    EQUALITY — and carries the folded set on ``extractedFromAll``. The two
    replay-side writers that must see EVERY ref read this: the ``#5256``
    carrier filter (`_point_source_transit`) and the edge fold
    (`_upsert_point_edges`). A payload from before that split carries no
    ``extractedFromAll`` at all, so the scalar/array is the FALLBACK — never
    ``[]``, which would silently drop a pre-#7704 record's provenance.

    Restated rather than imported for the same STANDALONE reason as the
    siblings, and pinned EQUAL to the fold's own over a value table by
    `tests/test_record_projection.py::test_the_fold_ref_selector_is_the_records_own`.

    ⛔ The record lane needed this for a reason the journal lane does not have:
    `_fold_source_evidence` emits its `PointAdded` through
    `_write_record_projection`, so a fold's payload is a RECORD too. Read off
    the scalar alone, the record of a folded claim derived ONE `relation` row
    and ONE carrier pair where the graph holds N — record POORER than graph,
    the direction `_point_property_relation_statements` names as forbidden, and
    invisible to `check_consistency` (which compares graph against JOURNAL).
    """
    all_refs = snapshot.get("extractedFromAll")
    if isinstance(all_refs, (list, tuple)) and all_refs:
        return [ref for ref in all_refs if ref]
    return _point_raw_refs(snapshot.get("extractedFrom"))


def _point_all_property_refs(snapshot: Mapping[str, Any]) -> list[str]:
    """The FOLD's ref set, filtered by the same writer gate as
    :func:`_point_property_refs` — one `relation` statement per surviving ref.

    Applied to `_point_all_source_refs` rather than to a property, because the
    fold's set spans two properties: the scalar `extractedFrom` and the folded
    list beside it.
    """
    return [ref for ref in _point_all_source_refs(snapshot)
            if _writable_endpoint_id(ref)]


def _point_source_versions(snapshot: Mapping[str, Any]) -> dict[str, str]:
    """The `{raw ref: hash}` anchors the fold stamps on those edges (#5256).

    `_link_source` writes `r.sourceVersion` from the Point's OWN
    `sourceVersionTransit` carrier, through the shared `_point_source_transit`
    selector, whose decision is FOUR rules and all four are restated here:

    1. the carrier is accepted ALL-OR-NOTHING — one malformed pair (not a
       2-element `[str, str]` with both members non-blank) and the payload
       contributes NO anchor, rather than the well-formed half of one;
    2. no ref at all ⇒ no anchor (the carrier is a transit for an edge that
       will be written, so a stray carrier writes nothing). The ref set is the
       Point's FULL one — `extractedFromAll` when the payload states it, else
       `extractedFrom` (#7704), which is the fold's own
       `_point_all_source_refs`: a fold re-keys a retained pair to the spelling
       its own list uses, and that spelling lives on the folded surface, so a
       scalar-only gate would drop a held ref's recorded read-version from the
       record while the journal replay stamped it;
    3. a pair naming a ref this Point does NOT carry is dropped
       (`kept = [[k, h] for k, h in pairs if any(k == r for r in refs)]`), so a
       carrier whose every pair is foreign yields NO anchor;
    4. a pair is keyed by the RAW ref spelling — the journal-stable key — and a
       DUPLICATE keeps the LAST pair (both sides build their map by
       comprehension over the same pair order).

    Restated rather than imported for the same standalone reason as
    :func:`_point_raw_refs`; the two are pinned equal over a value table by
    `tests/test_record_projection.py::test_the_source_version_selector_is_the_folds_own`.
    """
    pairs = snapshot.get("sourceVersionTransit")
    if not isinstance(pairs, (list, tuple)) or not pairs:
        return {}
    for pair in pairs:
        if not (isinstance(pair, (list, tuple)) and len(pair) == 2
                and isinstance(pair[0], str) and pair[0].strip()
                and isinstance(pair[1], str) and pair[1].strip()):
            return {}
    refs = _point_all_source_refs(snapshot)
    if not refs:
        return {}
    return {pair[0]: pair[1] for pair in pairs if pair[0] in refs}


def _point_property_relation_statements(
    org_id: str,
    graph_id: str,
    record_type: Any,
    snapshot: Mapping[str, Any] | None,
    target_key: str,
    columns: Mapping[str, frozenset[str]],
    refused: Mapping[str, frozenset[str]],
) -> list[Statement]:
    """The `relation` rows a record's own POINT PROPERTIES derive (class 1).

    Returned AFTER the node upsert by the caller — `relation`'s endpoints are
    composite FKs into `node_identity` — and both endpoints are RESOLVED from the
    record's own node rows, never minted.

    The provenance target uses the same address resolution as a structural
    repoint. See `_source_address` for canonical, legacy, ID and raw URL order.

    ⛔ TWO HONEST GAPS, stated rather than papered over — neither is the
    variant case above, which is now RESOLVED to the fold's own answer. A THIRD
    one, about which RECORDS carry this family at all, is named at the end.

    (a) ORDERING. The row lands only when the Source's own record precedes the
    Point's — the capture path materialises the session Source BEFORE extraction
    (`sdk.py::_materialize_session_source`), and a document/link ref names a
    Source journaled when it was created, so the live order holds. For a journal
    that orders them the other way the record's insert finds no `source` row and
    lands nothing, while `rebuild_all`'s pass 2 re-derives edges AFTER every node
    is folded and would restore it. That is the `absent` verdict this projection
    gives every relation rather than a fabricated endpoint, and a record-sourced
    rebuild is expected to be fed in journal order (#9190).

    (b) NO RECORD ROW AT ALL. A ref naming a Source the record never saw — the
    fold's `_link_source` MINTS an UNJOURNALED stub for one (`_mint_source_stub`,
    #5024) — has no `source` row and so no `(Source, key)` identity for
    `relation.tgt_key`'s composite FK. The record lands no row, by design: minting
    a node from an edge directive would materialise a Source no record created,
    the record richer than the graph. Same absent verdict, same reason, as the
    CONTAINS envelope family (#9594).

    (c) THE FOLD'S TWO ROUTES DISAGREE ABOUT THE RECORD SET, and the record
    follows `apply()`. `apply()` re-derives this family from FOUR point-
    materialisation arms (`PointAdded`, `OperatorAdded`, `PointPromoted`,
    `OperatorPromoted` — none of the payload wrappers drops `extractedFrom`),
    while `rebuild_all`'s pass 2 re-derives it for the two CREATION types only
    (`projection/__init__.py`, "Pass 2 edge wiring"). `_POINT_PROPERTY_RELATIONS`
    declares all four: the record is a durable capture of the journal, so
    declining the promote rows would make it POORER than the graph on the
    chronological engine `rebuild` / `recover_from_log` run — the direction
    Interface A forbids — for exactly the #2256 population whose promote IS the
    operator's only record. The divergence that follows is on the pass-2 side
    (a full rebuild re-derives no promote edge), named here and in
    `04-projection.md` §3 rather than left to be discovered.

    ⛔ AND ONE RULE THE RECORD NOW SHARES WITH `_anchor_on_create`: the anchor
    is written ON CREATE ONLY — a replay of the same edge neither advances nor
    fills `source_version` (`_relation_upsert_statement` omits it from the
    update list, which is literally `ON CREATE SET`). For two refs of one Point
    resolving onto the SAME Source with different hashes, the first ref's anchor
    therefore wins on both routes, instead of the last INSERT winning.
    """
    if not isinstance(snapshot, Mapping):
        return []
    declared = [(prop, rel_type, tgt_label)
                for type_of, prop, rel_type, tgt_label in _POINT_PROPERTY_RELATIONS
                if type_of == record_type]
    if not declared:
        return []
    statements: list[Statement] = []
    for prop, rel_type, tgt_label in declared:
        versions = _point_source_versions(snapshot)
        # #7704: the FOLD's set, not the property it happens to leave a scalar.
        # `_fold_source_evidence` keeps `extractedFrom` as the survivor's OWN
        # creating source (so the EQUALITY read door keeps answering) and
        # carries the folded refs on `extractedFromAll`, which the journal
        # replay already reads through `_point_all_source_refs`. Read off the
        # scalar here, the record derived ONE row for a claim the graph holds N
        # edges for, and a record-sourced rebuild (`rebuild_from_record`,
        # #9556) then materialised N-1 fewer `extractedFrom` edges than live
        # and than `rebuild_all`. Nothing reported it: `check_consistency`
        # compares graph against JOURNAL, never graph against record.
        # The `else` arm is a FORWARD guard (all four declared rows name
        # `_POINT_FOLDED_PROP` today), named at that constant.
        for ref in (_point_all_property_refs(snapshot)
                    if prop == _POINT_FOLDED_PROP
                    else _point_property_refs(snapshot.get(prop))):
            payload: dict[str, Any] = {
                "edge_type": rel_type,
                "src": target_key,
                "tgt": ref,
                "source_label": "Point",
                "target_label": tgt_label,
            }
            # #5256: the read-version anchor the fold stamps ON CREATE — and the
            # record writes through ON CONFLICT, so the anchor is the ONE
            # attribute the upsert never rewrites (`_relation_upsert_statement`
            # drops it from the update list). It is a PRIMARY column
            # (`relation.source_version` → the cache projection's
            # `sourceVersion` property, `cache_projection.placement_columns`),
            # not a props key, and absent/empty means NO anchor on both routes.
            anchor = versions.get(ref)
            if anchor:
                payload["source_version"] = anchor
            provenance = tgt_label == "Source" and rel_type == "extractedFrom"
            if provenance:
                statements.append(_adopt_source_reference(org_id, graph_id, ref))
            statements.extend(_relation_upsert_statement(
                org_id, graph_id, RelationUpsert(), payload,
                columns=columns, refused=refused, provenance=provenance,
            ))
    return statements


_EVENT_CONNECTOR_SOURCE_KINDS: frozenset[str] = frozenset({
    "github_issue",
    "github_pr",
    "linear_card",
    "slack_message",
    "linear_cycle",
})


def _event_source_relation_statements(
    org_id: str,
    graph_id: str,
    record_type: Any,
    record: Mapping[str, Any],
    event_key: str,
    columns: Mapping[str, frozenset[str]],
    refused: Mapping[str, frozenset[str]],
    *,
    event_gate: _SqlExpr | None = None,
) -> list[Statement]:
    """Project durable `(Source)-[:references]->(Event)` for `EventRecorded` provenance."""
    if record_type != "EventRecorded" or not isinstance(record, Mapping):
        return []
    nested = _nested_node_carrier(record, "id", label="Event")
    has_top_source = bool(
        (isinstance(record.get("sourceUrl"), str) and record["sourceUrl"].strip())
        or (
            isinstance(record.get("sourceKind"), str)
            and record["sourceKind"].strip() in _EVENT_CONNECTOR_SOURCE_KINDS
            and isinstance(record.get("source"), str)
            and record["source"].strip()
        )
    )
    inner: Mapping[str, Any] = (
        nested if (nested is not None and not has_top_source) else record
    )
    raw_url = inner.get("sourceUrl")
    raw_kind = inner.get("sourceKind")
    raw_source = inner.get("source")
    source_refs: list[str] = []
    if isinstance(raw_url, str) and raw_url.strip():
        source_refs.append(raw_url.strip())
    elif (
        isinstance(raw_kind, str)
        and raw_kind.strip() in _EVENT_CONNECTOR_SOURCE_KINDS
        and isinstance(raw_source, str)
        and raw_source.strip()
    ):
        source_refs.append(raw_source.strip())
    raw_prov_url = inner.get("provenance_source_url") or record.get("provenance_source_url")
    if isinstance(raw_prov_url, str) and raw_prov_url.strip():
        prov_ref = raw_prov_url.strip()
        if prov_ref not in source_refs:
            source_refs.append(prov_ref)
    if not source_refs:
        return []
    statements: list[Statement] = []
    for source_ref in source_refs:
        if not _writable_endpoint_id(source_ref):
            continue
        payload = {
            "edge_type": "references",
            "src": source_ref,
            "tgt": event_key,
            "source_label": "Source",
            "target_label": "Event",
        }
        statements.append(_adopt_source_reference(org_id, graph_id, source_ref, gate=event_gate))
        statements.extend(_relation_upsert_statement(
            org_id,
            graph_id,
            RelationUpsert(),
            payload,
            columns=columns,
            refused=refused,
            src_provenance=True,
            gate=event_gate,
        ))
    return statements


#: The epistemic label set, in the order the record's endpoint resolver tries it
#: (#7902: an operator endpoint may carry ANY of these four, owner ruling
#: #7813). Restated for the STANDALONE load and pinned to the original —
#: `tortoise/live.py::EPISTEMIC_LABELS` — by
#: `tests/test_record_projection.py::test_the_epistemic_label_order_is_the_folds_own`,
#: because the ORDER decides which label a row is filed under when one id
#: somehow exists in two tables and the fold's own probe is unordered.
_EPISTEMIC_LABELS: tuple[str, ...] = ("Point", "Subject", "Object", "Event")

#: #9553 **class 3** — the typed edge `_create_edges` derives from an operator's
#: own `{op_type, inputs}` descriptor (`projection/edges.py`). The mapping is the
#: fold's literal, restated: an op_type the fold does not know mints no typed
#: edge at all, only the reverse `INPUT`.
_OPERATOR_REL_TYPES: dict[str, str] = {
    "IMPL": "IMPL",
    "NAND": "NAND",
    # #12067: `coherence` is stored on the IMPL edge type — the mechanism of
    # record is the node's `op_type`, and leaving the third mechanism out of this
    # map made a REBUILT graph price it as inert (a P0: the replay map and the
    # writer had drifted).
    #
    # ⛔ RESTATED HERE ON PURPOSE, and the restatement is CHECKED, not trusted:
    # `tests/test_record_projection.py::test_the_operator_rel_type_map_is_the_folds_own`
    # asserts this map equals `ep.MECHANISM_REL_TYPES` on every mechanism. A
    # module-level `from tortoise.ep import MECHANISM_REL_TYPES` is NOT an option:
    # this module is loaded STANDALONE (by file path, stdlib only, no venv) by
    # `supabase/tests/pglite/validate.mjs`, where the `tortoise` package is not
    # importable at all — and dragging it in would also pull numpy into a
    # stdlib-only harness (#12067 review round 5, P1).
    "coherence": "IMPL",
    # The four composition spellings all land the ONE `hasPart` predicate.
    "composedOf": "hasPart",
    "decomposesInto": "hasPart",
    "contains": "hasPart",
    "wraps": "hasPart",
}

#: How the operator descriptor is read from a record's snapshot. `nested` is
#: `snapshot["operator"]`; `synthesized` additionally mirrors
#: `projection._promotion_point_with_operator`, which rebuilds the nested shape
#: from FLAT props because promotion emitters journal `get_point` snapshots.
_NESTED_OPERATOR = "nested"
_SYNTHESIZED_OPERATOR = "synthesized"

#: `(record type, how its operator descriptor is read)` — EXACTLY the records
#: whose materialisation calls `_upsert_point_edges` → `_create_edges`.
#:
#: ⛔ WHY THESE FOUR. `apply()` reaches the edge writer from four
#: point-materialisation arms (`projection/__init__.py:11563` for
#: `PointAdded`/`OperatorAdded`, `:11643` for `PointPromoted`, `:11673` for
#: `OperatorPromoted`), while `rebuild_all`'s pass 2 re-derives them for the two
#: CREATION types only. The record follows `apply()` — the chronological engine
#: `rebuild` / `recover_from_log` run — because declining a promote row would
#: make the record POORER than the graph on the engine that folds in order, for
#: exactly the #2256 population whose promote IS the operator's only record.
#: The divergence that follows is on the pass-2 side (a full rebuild re-derives
#: no promote edge) and is named in `04-projection.md` §3, not left to be found.
#:
#: ⚠️ `PointPromoted` is `nested`, NOT `synthesized`: `apply()` applies the
#: promotion synthesis (`_promotion_point_with_operator`) to the
#: `OperatorPromoted` arm ONLY, so a flat `PointPromoted` snapshot reaches
#: `_create_edges` with no `operator` key and the fold writes no edge. Reading
#: `op_type`/`inputs` there would mint a row the graph never wrote.
_OPERATOR_RELATION_RECORDS: tuple[tuple[str, str], ...] = (
    ("PointAdded", _NESTED_OPERATOR),
    ("OperatorAdded", _NESTED_OPERATOR),
    ("PointPromoted", _NESTED_OPERATOR),
    ("OperatorPromoted", _SYNTHESIZED_OPERATOR),
)


def _operator_descriptor(
    record_type: Any,
    snapshot: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    """The `{op_type, inputs}` descriptor `_create_edges` would read, or None.

    ⛔ BOTH gates are the fold's, and the second one is a `dict` test on purpose.
    A truthy non-`dict` degrades to no edges there (`_create_edges`:
    `if not isinstance(op, dict): return`) and to no rows here, so a custom
    `Mapping` — which passes `isinstance(x, Mapping)` but is not a `dict` — must
    NOT be accepted: the record would be richer than the graph.

    The synthesis gate is KEY PRESENCE, not `None`-ness. `_upsert_point_edges`
    reaches `_create_edges` only `if p.get("operator")` (so a falsy descriptor
    withholds the call), and `_promotion_point_with_operator` refuses to
    synthesize when the key EXISTS at all (`"operator" in p`). A snapshot
    carrying `{"operator": None, "is_operator": True, "op_type": "IMPL"}` is
    therefore edge-less on BOTH fold halves — reading `descriptor is None` here
    would synthesize one and emit `IMPL`/`INPUT` rows the graph never wrote, a
    silent topology change from a record the fold ignores.
    """
    how = dict(_OPERATOR_RELATION_RECORDS).get(record_type) \
        if isinstance(record_type, str) else None
    if how is None or not isinstance(snapshot, Mapping):
        return None
    descriptor = snapshot.get("operator")
    # `_promotion_point_with_operator(p)`: `if p.get("is_operator") and
    # p.get("op_type")` → `{"op_type": p["op_type"], "inputs": p.get("inputs")
    # or []}`. Restated verbatim: the polarity and the `or []` both decide
    # whether a real edge is restored.
    if (how == _SYNTHESIZED_OPERATOR and "operator" not in snapshot
            and snapshot.get("is_operator") and snapshot.get("op_type")):
        descriptor = {"op_type": snapshot["op_type"],
                      "inputs": snapshot.get("inputs") or []}
    return descriptor if isinstance(descriptor, dict) else None


def _writable_epistemic_id(value: Any) -> bool:
    """True when the FOLD would key an operator input on `value`.

    `projection._writable_id`, restated: a non-`str`, the EMPTY string, a NUL and
    a lone surrogate are refused — and a WHITESPACE-ONLY value is deliberately
    ADMITTED (#9599), which is the difference between this predicate and
    :func:`_writable_endpoint_id`.

    ⛔ WHY THE DIFFERENCE IS LOAD-BEARING, and why the Session family's rule
    cannot be reused here. `_writable_container_id` refuses a blank key because
    `_link_session` addresses the container with an INLINE property MATCH
    (`(s:Session {id:$sid})`), which FalkorDB answers from the `:Session(id)`
    range index, and an indexed equality filter does not match a
    whitespace-only string (#9599). This family's probe is not that shape:
    `_create_edges` addresses an input with a LABEL DISJUNCTION plus a `WHERE`
    (`MATCH (o:Point {id:$oid}), (s) WHERE (s:Point OR … ) AND s.id = $sid`) —
    a SCAN, where the ordinary string comparison applies. MEASURED on the fold
    through this code path (review round 2): a blank input id gets a `:Point`
    stub minted and BOTH edges landed (`IMPL`, `INPUT`), and the same holds when
    a node already carries the blank key.

    So refusing a blank input here would make the record POORER than the graph
    on exactly the edge this change exists to carry — the direction Interface A
    forbids — and would do it on a stated-but-false reason. The refusal set is
    therefore `_writable_id`'s, value for value; pinned by
    `test_the_operator_input_gate_is_the_folds_own_rule`.

    The NUL / lone-surrogate refusals are not cosmetic on THIS side either:
    Postgres refuses a NUL in `text` and the driver cannot encode a lone
    surrogate, so admitting either would turn a fold skip into a failed replay.
    A ≥20-character id bearing one is the case where the fold's own `else`
    branch has no gate and its probe RAISES (measured: `ResponseError: Failed to
    parse query parameter`); the record skips it instead, which is the fail-safe
    half of the same verdict — no edge on either route, and no aborted write.
    """
    if not isinstance(value, str) or not value:
        return False
    if "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False  # lone surrogate
    return True


def _is_non_operator_snapshot(snapshot: Mapping[str, Any]) -> bool:
    """`projection/entities.py::is_non_operator_payload`, restated.

    The polarity is load-bearing: `not p.get("is_operator")` is ALSO true when
    the key is ABSENT, and the EventAPI / extractor / ingest producer emits an
    `OperatorAdded` with no flag at all — that form would authorise a
    `mitigated_by` row for every generic IMPL operator on the main write path.
    Pinned value-for-value against the fold by
    `test_the_mitigation_gates_are_the_folds_own`.
    """
    return snapshot.get("is_operator") is False


def _project_operator_identity(record_type: str, snapshot: Mapping[str, Any], props: dict) -> None:
    """Match the two absolute SETs in the graph's Point snapshot fold.

    A corrected snapshot must clear a prior operator type, even on an upsert.
    A mitigation carries a descriptor for its target and remains a statement.
    """
    op = _operator_descriptor(record_type, snapshot)
    mitigation = bool(op) and _is_non_operator_snapshot(snapshot)
    props["is_operator"] = not mitigation and (bool(op) or snapshot.get("is_operator") is True)
    props["op_type"] = None if mitigation else (op or snapshot).get("op_type")


def _has_usable_mitigation_strength(snapshot: Mapping[str, Any]) -> bool:
    """`projection/entities.py::has_usable_mitigation_strength`, restated.

    `mitigate_operator`'s own accepted domain: a real `int`/`float` (a `bool`
    included on purpose — the writer accepts one) inside `[0, 1]`. A map / list /
    None is dropped by the writer's passthrough, a non-numeric value persists but
    is unreadable, and an out-of-band value is refused by the writer's band
    check — none of them is a mitigation a live call could have written, so none
    of them may authorise the reconstructed dampening.

    Refusal is TOTAL and fail-safe: `isinstance` admits an `int`/`float`
    SUBCLASS whose comparison raises, and a hand-edited record must land NO row
    rather than abort the record write after the engine has started replaying.
    The band comparison IS the finiteness check (`10**400` fails it by
    comparison, never by `OverflowError`), exactly as the fold states.
    """
    value = snapshot.get("mitigation_strength")
    if not isinstance(value, (int, float)):
        return False
    try:
        return bool(0 <= value <= 1)
    except Exception:
        return False


def _epistemic_endpoint(
    org_id: str,
    graph_id: str,
    journal_id: str,
    alias: str,
) -> tuple[str, list[Any]]:
    """The `(label, node_key)` row an operator input addresses, resolved.

    ⛔ WHY THIS IS NOT `_endpoint_resolution`. That helper takes the LABEL as an
    argument, because every other edge family knows it: an `EntityLinked`
    record names both labels, a `DirectEdgeCreated` descriptor defaults to
    `Point`, and the class-1 target is a `Source`. An operator's input does NOT
    come with one: `_create_edges`
    probes `MATCH (s) WHERE (s:Point OR s:Subject OR s:Object OR s:Event) AND
    s.id = $sid`, so the label is whatever the graph happened to hold. The
    record therefore has to answer label AND key from one lookup, and
    `relation.src_label`/`tgt_label` are bound as VALUES by
    `_relation_upsert_statement` — hence a resolver that returns both, and a
    statement built for it below.

    The probe is the fold's, `s.id = $sid`, over the four tables; first label in
    :data:`_EPISTEMIC_LABELS` order wins. The KEY is each label's canonical one,
    read from :data:`NODE_TABLES` (`id` for every label — the schema pins
    `node_key = id`), because `relation.src_key`/`tgt_key` are composite FKs
    into `node_identity` — writing the raw journal id for a Subject would
    address a phantom identity the hard-delete cascade can never reach (the
    same defect `_endpoint_resolution` exists to prevent).

    ⛔ WHICH COLUMN carries `s.id` is per label — :data:`_ENTITY_MATCH_COLUMNS`
    is the one answer, and this resolver DERIVES from it rather than restating
    it (a second spelling is how this family drifted onto `event.id` in the
    first place). Every label here resolves on `node_key`, the indexed primary
    key column the schema pins to `id` (`chk_*_node_key_is_contract_key`;
    `Event` re-pinned by #15734 with `event_id` as a mirrored alias). `Event`
    is where assuming a non-key column cost the record the edge: the dominant
    `EventRecorded` producers — `mining._make_event` (nested `{eventId: …}`, no
    `id`) and `github_map.issue_to_event`/`pr_to_event` (`eventId` only) — never
    fill the top-level `id`. The graph still keys such a node `id == eventId`
    (`_upsert_event`'s unconditional `props["id"] = eid`, `eid = inner.get("id")
    or inner.get("eventId")`), so the fold's `s.id = $sid` probe matched and
    wrote both edges while an `id`-matching record write filed no `relation` row
    at all: R5 class 3, silently open on the Event arm (`#9553` review).

    ⚠️ RESIDUAL, named: a payload carrying BOTH `id` and a DIFFERENT `eventId`
    would key the record row on the `eventId` while the fold's MERGE key is the
    `id` — the record and the graph would then disagree about the node's
    identity, which is upstream of this resolver and not something a match
    column can repair. No producer emits that shape (both dominant producers
    emit `eventId` alone), so it is stated, not handled.

    ⚠️ BOUND, stated rather than discovered — and it is the record that is
    POORER, not two arbitrary-but-equal choices. The fold's probe BINDS `s` to
    every node holding that id (`_create_edges`' `MATCH … WHERE (s:Point OR
    s:Subject OR s:Object OR s:Event) AND s.id = $sid` then `MERGE`), so a
    duplicated id yields one typed/`INPUT` edge pair PER node, while this
    resolver files the row under ONE label (`ORDER BY pref LIMIT 1`). Ids are
    ULIDs minted per node, so two nodes share one only through a hand-written
    graph. The row is absent-but-one rather than wrong; a one-row-per-candidate
    -label form cannot express "every label that matched", so the bound is the
    record's, not a choice the graph also makes.
    """
    selects: list[str] = []
    params: list[Any] = []
    for pref, label in enumerate(_EPISTEMIC_LABELS):
        table = _LABEL_TABLES[label]
        # Each label's CANONICAL key, taken from :data:`NODE_TABLES` — the table's
        # declared key column, the same one `_key_value` writes.
        #
        # ⛔ DERIVED, not spelled. This line used to read
        # `"node_key" if label in ("Point","Event") else "name"`, a SECOND
        # declaration of the key contract, and #9881's key move (Object/Subject
        # `name` → `id`) made it wrong: the resolver selected the row's `name`
        # while `node_identity` held its `id`, so every operator edge over a
        # Subject/Object landed a `tgt_key` the FK refused. `Point`→`id` and
        # `Event`→`id` (#15734; previously `event_id`) both derive from
        # `NODE_TABLES`, so this is one rule for every label rather than a
        # special case per label.
        key_column = NODE_TABLES[table][1]
        # The FOLD's match column is `s.id`, and WHICH record column carries it
        # is `_ENTITY_MATCH_COLUMNS`' own answer — DERIVED here, never restated.
        # A second spelling of that fact is exactly how the Event arm came to
        # match `event.id`, the one column its dominant producers leave NULL, and
        # silently filed no row (#9553 review). Matching the key also keeps the
        # per-(label, id) index instead of a column no producer must fill.
        # This family resolves ONE column per label: the row carries one journal
        # id per endpoint, and the pair-per-input fan-out assumes the fixed
        # parameter block. A multi-column entry is REFUSED rather than silently
        # read as "first".
        match_columns = _ENTITY_MATCH_COLUMNS[table]
        if len(match_columns) != 1:
            raise RecordProjectionError(
                f"the {label} endpoint resolves on {len(match_columns)} columns "
                f"{match_columns} — an operator input is ONE journal id, so "
                "this family can match exactly one"
            )
        match_column = match_columns[0]
        selects.append(
            f"SELECT '{label}' AS node_label, {key_column} AS node_key, "
            f"{pref} AS pref FROM public.{table} "
            f"WHERE org_id = %s AND graph_id = %s AND {match_column} = %s"
        )
        params.extend([org_id, graph_id, journal_id])
    return (
        f"(SELECT node_label, node_key, pref FROM ({' UNION ALL '.join(selects)}) "
        f"epistemic ORDER BY pref LIMIT 1) {alias}",
        params,
    )


def _operator_relation_statement(
    org_id: str,
    graph_id: str,
    rel_type: str,
    src_id: str,
    tgt_id: str,
    idx: int,
) -> Statement:
    """One `relation` row whose endpoints carry their OWN labels.

    The same shape `_relation_upsert_statement` emits, with two differences the
    family forces:

    * the labels come from the endpoint subselects, so they are COLUMNS of the
      `SELECT` rather than parameters — an operator input's label is a fact the
      graph holds, not one the record may assume;
    * `ON CONFLICT … DO NOTHING`. These rows carry NO attribute: the fold writes
      `{idx}` on the typed/reverse edges and nothing at all on `mitigated_by`
      (`projection/edges.py::_create_edges`), and `idx` is part of the conflict
      key — so a replay has nothing to correct, and `DO NOTHING` is exactly the
      idempotent form. (`DO UPDATE SET props = EXCLUDED.props`, which the other
      families use, is for rows whose attributes a later record legitimately
      supersedes; it would be a no-op here and would misstate the contract.)
    """
    src_select, src_params = _epistemic_endpoint(org_id, graph_id, src_id, "src")
    tgt_select, tgt_params = _epistemic_endpoint(org_id, graph_id, tgt_id, "tgt")
    return Statement(
        "INSERT INTO public.relation (org_id, graph_id, rel_type, src_label, "
        "src_key, tgt_label, tgt_key, idx) "
        "SELECT %s, %s, %s, src.node_label, src.node_key, tgt.node_label, "
        "tgt.node_key, %s "
        f"FROM {src_select}, {tgt_select} "
        "ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, "
        "tgt_label, tgt_key, idx) DO NOTHING",
        (org_id, graph_id, rel_type, idx, *src_params, *tgt_params),
    )


def _operator_relation_statements(
    org_id: str,
    graph_id: str,
    record_type: Any,
    snapshot: Mapping[str, Any] | None,
    target_key: str,
) -> list[Statement]:
    """The `relation` rows an OPERATOR's own descriptor derives (class 3).

    ⛔ THE GAP THIS CLOSES (R5 / #9553, class 3). An operator's `IMPL`/`NAND`/
    `hasPart` edge, its reverse `INPUT`, and (for a mitigation) the canonical
    `mitigated_by` mirror exist ONLY as `_create_edges` Cypher, driven from the
    `{op_type, inputs}` descriptor in the Point's snapshot. The record
    materialised the operator's `point` row and emitted no `relation` row, so a
    **journal** rebuild restored the epistemic topology while a
    **record**-sourced rebuild restored the claims and none of their structure —
    the loss the epic's "destroyed and rebuilt without data loss" acceptance is
    about, since `compute_operator_weight` reads exactly these edges.

    For each input, mirroring `_create_edges` VALUE FOR VALUE:

    * a KNOWN `op_type` → `(operator)-[:<REL> {idx}]->(input)` AND
      `(input)-[:INPUT {idx}]->(operator)`;
    * an UNKNOWN `op_type` → the reverse `INPUT` only (`rel_type` is None);
    * `IMPL` from a NON-operator Point carrying a usable
      `mitigation_strength` → additionally `(input)-[:mitigated_by]->
      (operator)`, the canonical reverse `mitigate_operator` writes (#5048,
      #4937). Both gates are the fold's own, restated above.

    ⚠️ Iteration mirrors `enumerate(op.get("inputs") or [])` verbatim, INCLUDING
    its tolerance of a container the fold never guards: a dict iterates its keys
    and a string its characters there, and the same members are read here. They
    simply land no row, because the fold mints a STUB node for an input that does
    not resolve and a stub has no record row to resolve from — the `absent`
    verdict this projection gives every relation, never a minted endpoint.
    """
    descriptor = _operator_descriptor(record_type, snapshot)
    if descriptor is None:
        return []
    try:
        rel_type = _OPERATOR_REL_TYPES.get(descriptor.get("op_type"))
    except TypeError:
        # An unhashable `op_type` (a corrupt record) raises out of `dict.get`,
        # and this function is reached from a fold declared TOTAL — a record
        # write must never abort mid-replay after the engine has started. The
        # fold raises on the same payload; the record fails SAFE instead (no
        # typed edge, and the reverse `INPUT` below, which is what an unknown
        # op_type gets there too).
        rel_type = None
    mitigation = (
        rel_type == "IMPL"
        and _is_non_operator_snapshot(snapshot)
        and _has_usable_mitigation_strength(snapshot)
    )
    try:
        members = list(enumerate(descriptor.get("inputs") or []))
    except TypeError:
        # A non-iterable `inputs` is a malformed record: the fold would raise on
        # it, and a record write must never abort mid-replay after the engine has
        # started — no rows, no invented endpoints (fail-safe, like every other
        # refusal on this path).
        return []
    statements: list[Statement] = []
    for idx, source in members:
        # The fold's own member gate: a non-string member is malformed and
        # skipped (`if not isinstance(src, str): continue`), and an unwritable
        # id is skipped. The id predicate is `_writable_id`'s, NOT the
        # blank-refusing container rule — see :func:`_writable_epistemic_id`:
        # this family's probe is a label-disjunctive SCAN, so the fold really
        # does land the edges for a blank key, and refusing it here would make
        # the record poorer than the graph.
        if not isinstance(source, str) or not _writable_epistemic_id(source):
            continue
        if rel_type is not None:
            statements.append(_operator_relation_statement(
                org_id, graph_id, rel_type, target_key, source, idx))
            statements.append(_operator_relation_statement(
                org_id, graph_id, "INPUT", source, target_key, idx))
            if mitigation:
                statements.append(_operator_relation_statement(
                    org_id, graph_id, "mitigated_by", source, target_key, 0))
        else:
            statements.append(_operator_relation_statement(
                org_id, graph_id, "INPUT", source, target_key, idx))
    return statements


def _turn_row_statements(
    record: Mapping[str, Any],
    org_id: str,
    graph_id: str,
    columns: Mapping[str, frozenset[str]] | None = None,
    refused: Mapping[str, frozenset[str]] | None = None,
    *, live_write: bool,
) -> list[Statement]:
    """The `public.point` rows :data:`TURNS_RECORD_TYPE` contributes — its HOME.

    #10017's ruling places a capture's raw turns OUTSIDE the graph and IN the
    record (§9.1/D1, owner 2026-09-23), and `public.point` is the table
    `record_read` already serves the transcript from. So the carrier is a
    `NoRecordEffect` mutation on the GRAPH axis and a row writer on the HOME
    axis, exactly as the narrative carrier is (§9555's `_narrative_statements`).

    ⛔ WHY A SECONDARY PROJECTION AND NOT A `NodeSnapshot` EFFECT. The payload is
    a ``turns`` LIST — one record per capture, main's landed shape (#10129) —
    while a `NodeSnapshot` mutation addresses exactly one node. Keying the rows
    on the CARRIER keeps one decision in one place and makes the live write and a
    full replay run the SAME statement, which is what keeps the record
    `replay(journal)`: a row written by the producer directly would leave
    `replay` unable to reconstruct it.

    ⛔ THE TIER IS STATED HERE, AND IT IS NOT OPTIONAL. It cannot ride the
    payload (`_RECORD_ONLY_KEYS` strips `cache_tier` before `_split_properties`
    sees it — the strip is what stops a `PointAdded` from hiding a real graph
    point), so a row that did not state it would land the schema DEFAULT
    `'graph'` and `read_record_view` would hand the turn to `record_plan`: the
    record route would re-materialise the very node the carrier exists to keep
    out of the graph (#10067). So this function REFUSES a row it cannot place
    rather than falling back to the default.

    The turn snapshot is the WRITER'S OWN (`sdk._write_capture_turns`, pinned
    key-for-key by :data:`TURNS_SNAPSHOT_KEYS`), and it goes through the same
    ``_split_properties`` split every other point row does — so a column the
    snapshot carries lands as a column, an undeclared key lands in the props
    tail, and a refused key is refused — without a second, drifting spelling of
    that rule.
    """
    if record.get("type") != TURNS_RECORD_TYPE:
        return []
    columns = columns if columns is not None else table_columns()
    refused = refused if refused is not None else refused_props_names()
    turns = record.get("turns")
    if not isinstance(turns, (list, tuple)) or not turns:
        raise RecordProjectionError(
            f"{TURNS_RECORD_TYPE!r} carries no `turns` list "
            f"(got {type(turns).__name__}) — a carrier that carries no turn "
            "would report a capture as filed while the record holds none of "
            "its transcript")
    node = Node("point", "Point", "id")
    _node_table(node, columns)
    rows: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for index, snapshot in enumerate(turns):
        if not isinstance(snapshot, Mapping):
            raise RecordProjectionError(
                f"{TURNS_RECORD_TYPE!r} turns[{index}] is "
                f"{type(snapshot).__name__}, not a snapshot mapping")
        key = _key_value(node, snapshot, "id")
        _keys = _record_only_keys_for(node.label)
        props = {k: v for k, v in snapshot.items() if k not in _keys}
        props["id"] = key
        col_values, tail = _split_properties(
            node.table, props, columns=columns, refused=refused)
        col_values[node.key_column] = key
        # The row's own declaration that it is not graph state. Stated on the
        # COLUMN, never in `tail` (the tail is what `cache_projection` copies
        # back onto a node verbatim).
        col_values["cache_tier"] = RECORD_ONLY_TIER
        rows.append((key, col_values, tail))
    # Duplicate turn ids would otherwise hit ON CONFLICT twice inside one
    # multi-row statement; the per-turn path preserves last-write-wins.
    if len({key for key, _cv, _tail in rows}) != len(rows):
        statements: list[Statement] = []
        for key, col_values, tail in rows:
            statements.append(_identity_statement(org_id, graph_id, node, key, live_write=live_write))
            statements.append(
                _upsert_statement(org_id, graph_id, node, key, col_values, tail))
            statements.extend(_envelope_relation_statements(
                org_id, graph_id, record, TURNS_RECORD_TYPE, key,
                columns, refused))
        return statements
    statements = []
    keys = [key for key, _cv, _tail in rows]
    for start in range(0, len(keys), _TURN_IDENTITY_BATCH_SIZE):
        statements.append(_batch_identity_statement(
            org_id, graph_id, node,
            keys[start:start + _TURN_IDENTITY_BATCH_SIZE], live_write=live_write))
    statements.extend(_batch_turn_rows_statements(
        org_id, graph_id, node, rows, columns[node.table]))
    # AFTER every identity + row upsert: the session endpoint must already be
    # in `node_identity` and the turn rows in `public.point`.
    statements.extend(_batch_turn_relation_statements(
        org_id, graph_id, record, keys))
    return statements


#: Rows per batched turn statement (#13722). A carrier of 500 turns used to emit
#: 1,501 statements (identity + row + relation per turn), so a single capture
#: spent minutes in Postgres round trips at production latency.
_TURN_ROW_BATCH_SIZE = 100
_TURN_IDENTITY_BATCH_SIZE = 1000
#: Cost bounds for `public.point` upserts (#17162): production's `public.point`
#: maintains a 530 MB HNSW index on generated `embedding_vec`, a 118 MB GIN FTS
#: index over `content`/`search_keys`/`quote`/`_aliasText`, and per-row SKOS
#: triggers. A 100-row embedded or large-text batch exceeded the 5 s live write
#: `statement_timeout` (`QueryCanceled/57014`), tripping the per-turn FalkorDB
#: rescue fallback. 15-row embedded batches still breached the 5 s live timeout
#: under HNSW maintenance after #17403, so bound embedded inserts to 4 rows
#: (~3.7x less per-statement HNSW work than 15) while keeping cheap vectorless
#: batches at `_TURN_ROW_BATCH_SIZE`.
_TURN_POINT_EMBEDDED_BATCH_SIZE = 4
_TURN_POINT_TEXT_BATCH_MAX_CHARS = 32_000
_TURN_POINT_TEXT_COLUMNS = ("content", "search_keys", "quote")
#: Savepoint for one turn-point batch statement (#17162). Released after every
#: statement, so reusing the name across batches is safe.
_ADAPTIVE_TURN_SAVEPOINT = "tortoise_turn_batch"
#: Share one timeout budget across splits and the single-row retry (#17162).
#: It covers the full halving depth of the largest vectorless chunk.
_ADAPTIVE_TURN_SPLIT_MAX_TIMEOUTS = max(3, _TURN_ROW_BATCH_SIZE.bit_length())


def _turn_row_has_embedding(col_values: Mapping[str, Any]) -> bool:
    emb = col_values.get("embedding")
    if emb is None:
        return False
    if isinstance(emb, (list, tuple)):
        return len(emb) > 0
    if isinstance(emb, str):
        stripped = emb.strip()
        if not stripped or stripped == "null":
            return False
        return not (
            stripped.startswith("[")
            and stripped.endswith("]")
            and not stripped[1:-1].strip()
        )
    return True


def _turn_row_text_chars(
    col_values: Mapping[str, Any], tail: Mapping[str, Any],
) -> int:
    total = 0
    for col in _TURN_POINT_TEXT_COLUMNS:
        val = col_values.get(col)
        if val is not None:
            total += len(val) if isinstance(val, str) else len(str(val))
    alias = tail.get("_aliasText")
    if alias is not None:
        total += len(alias) if isinstance(alias, str) else len(str(alias))
    return total


def _iter_turn_row_chunks(
    group: list[tuple[str, Mapping[str, Any], Mapping[str, Any]]],
) -> list[list[tuple[str, Mapping[str, Any], Mapping[str, Any]]]]:
    chunks: list[list[tuple[str, Mapping[str, Any], Mapping[str, Any]]]] = []
    chunk: list[tuple[str, Mapping[str, Any], Mapping[str, Any]]] = []
    embedded_in_chunk = 0
    text_chars_in_chunk = 0
    for item in group:
        _key, col_values, tail = item
        has_emb = _turn_row_has_embedding(col_values)
        row_chars = _turn_row_text_chars(col_values, tail)
        next_rows = len(chunk) + 1
        next_emb = embedded_in_chunk + (1 if has_emb else 0)
        next_chars = text_chars_in_chunk + row_chars
        if chunk and (
            next_rows > _TURN_ROW_BATCH_SIZE
            or (next_emb > 0 and next_rows > _TURN_POINT_EMBEDDED_BATCH_SIZE)
            or next_chars > _TURN_POINT_TEXT_BATCH_MAX_CHARS
        ):
            chunks.append(chunk)
            chunk = []
            embedded_in_chunk = 0
            text_chars_in_chunk = 0
        chunk.append(item)
        if has_emb:
            embedded_in_chunk += 1
        text_chars_in_chunk += row_chars
    if chunk:
        chunks.append(chunk)
    return chunks


def _batch_identity_statement(
    org_id: str, graph_id: str, node: Node, keys: list[str], *, live_write: bool,
) -> Statement:
    return Statement(
        "INSERT INTO public.node_identity "
        "(org_id, graph_id, node_label, node_key, created_at) "
        f"SELECT %s, %s, %s, k, {_identity_birth_sql(live_write)} FROM unnest(%s::text[]) AS k "
        "ON CONFLICT (org_id, graph_id, node_label, node_key) DO NOTHING",
        (org_id, graph_id, node.label, list(keys)),
    )


def _turn_update_condition(
    col_names: tuple[str, ...], tail_expr: str, schema: frozenset[str],
    org_id: str, graph_id: str,
) -> tuple[str, tuple[Any, ...]]:
    """Avoid rewriting unchanged turn rows and their indexes (#17162).

    Compare the locked row to the SET expressions, including merged props.
    Leave historical schemas and explicit kind assignments on the original
    update path. INSERT triggers already resolved EXCLUDED's kind and search
    vector. An unknown kind retains an existing inferred ID on UPDATE.
    """
    if ("point_kind" not in col_names or "kind_concept_id" in col_names
            or not {"kind_concept_id", "_skos_kind_auto", "search_tsv"} <= schema):
        return "", ()
    changed = [
        f"point.{col} IS DISTINCT FROM EXCLUDED.{col}"
        for col in map(_node_column_sql, col_names)
    ]
    # The INSERT vector only represents the UPDATE when an omitted
    # search input does not survive from the old row.
    changed.extend(f"point.{col} IS NOT NULL"
                   for col in ("content", "search_keys", "quote") if col not in col_names)
    changed.extend((
        f"point.props IS DISTINCT FROM ({tail_expr})",
        "(point.props->>'_aliasText') IS DISTINCT FROM (EXCLUDED.props->>'_aliasText')",
        "point.search_tsv IS DISTINCT FROM EXCLUDED.search_tsv",
        "point._skos_kind_auto IS NOT TRUE",
        "(EXCLUDED.kind_concept_id IS NOT NULL AND "
        "point.kind_concept_id IS DISTINCT FROM EXCLUDED.kind_concept_id)",
        # _skos_sync_relation removes stale targets and restores the idx=0
        # edge. Probe by source only: a popular target can span the graph.
        # Bind the tenant pair as parameters so the tenant-scoped statement
        # guards can verify every tenant site positionally.
        "(SELECT count(*) FILTER (WHERE r.tgt_key IS DISTINCT FROM point.kind_concept_id) > 0 "
        "OR (point.kind_concept_id IS NOT NULL AND count(*) FILTER (WHERE r.idx = 0) = 0) "
        "FROM public.relation r WHERE r.org_id = %s AND r.graph_id = %s "
        "AND r.src_label = point.node_label AND r.src_key = point.node_key "
        "AND r.rel_type = 'HAS_KIND' AND r.tgt_label = 'Concept')",
    ))
    return " WHERE " + " OR ".join(changed), (org_id, graph_id)


def _batch_turn_rows_statements(
    org_id: str, graph_id: str, node: Node,
    rows: list[tuple[str, Mapping[str, Any], Mapping[str, Any]]],
    schema: frozenset[str],
) -> list[Statement]:
    """Batch the turn `public.point` upserts by column shape.

    Rows are grouped by the columns they actually carry so an omitted optional
    column keeps its existing row value instead of being overwritten with NULL.
    """
    groups: dict[tuple[tuple[str, ...], str], list[
        tuple[str, Mapping[str, Any], Mapping[str, Any]]]] = {}
    for key, col_values, tail in rows:
        tail_expr = _merged_props(
            "point", "point.props || EXCLUDED.props", col_values, tail)
        sig = (tuple(col_values.keys()), tail_expr)
        groups.setdefault(sig, []).append((key, col_values, tail))
    statements: list[Statement] = []
    for (col_names, tail_expr), group in groups.items():
        updates = ", ".join(
            f"{_node_column_sql(c)} = EXCLUDED.{_node_column_sql(c)}"
            for c in col_names
        )
        updates += (", " if updates else "") + f"props = {tail_expr}"
        condition, update_params = _turn_update_condition(
            col_names, tail_expr, schema, org_id, graph_id)
        updates += condition
        for chunk in _iter_turn_row_chunks(group):
            statements.append(_render_turn_row_chunk_statement(
                org_id, graph_id, node, col_names, updates, chunk,
                update_params=update_params))
    return statements


@dataclass(frozen=True)
class _AdaptiveTurnPointBatch:
    """Re-buildable metadata for one turn `public.point` batch (#17162).

    A fixed row/char cap still cannot bound one statement's wall-clock cost:
    HNSW/GIN maintenance, TOAST/IO, and triggers vary with cache and load. So a
    batch that hits the live 5 s `statement_timeout` is split instead of losing
    the whole carrier to the per-turn FalkorDB fallback.
    """

    org_id: str
    graph_id: str
    node: Node
    col_names: tuple[str, ...]
    updates: str
    rows: tuple[tuple[str, Mapping[str, Any], Mapping[str, Any]], ...]
    update_params: tuple[Any, ...] = ()

    def statements(self, max_rows: int) -> list[Statement]:
        size = max(1, int(max_rows))
        return [
            _render_turn_row_chunk_statement(
                self.org_id, self.graph_id, self.node, self.col_names,
                self.updates, list(self.rows[start:start + size]),
                update_params=self.update_params)
            for start in range(0, len(self.rows), size)
        ]


def _render_turn_row_chunk_statement(
    org_id: str, graph_id: str, node: Node,
    col_names: tuple[str, ...], updates: str,
    chunk: Sequence[tuple[str, Mapping[str, Any], Mapping[str, Any]]],
    *, update_params: tuple[Any, ...] = (),
) -> Statement:
    params: list[Any] = []
    param_columns: list[str] = []
    values_sql: list[str] = []
    exact = True
    for key, col_values, tail in chunk:
        fragments: list[str] = []
        for name, fragment, values in (
            ("org_id", "%s", [org_id]),
            ("graph_id", "%s", [graph_id]),
            ("node_label", "%s", [node.label]),
            ("node_key", *_render_value(key)),
        ):
            fragments.append(fragment)
            params.extend(values)
            param_columns.extend([name] * len(values))
            if name == "node_key" and len(values) != 1:
                exact = False
        for column in col_names:
            fragment, values = _render_value(
                _jsonb_or_scalar(column, col_values[column]))
            fragments.append(fragment)
            params.extend(values)
            param_columns.extend([column] * len(values))
            if len(values) != 1:
                exact = False
        fragments.append("%s")
        params.append(json.dumps(tail))
        param_columns.append("props")
        values_sql.append("(" + ", ".join(fragments) + ")")
    columns_sql = ", ".join(map(_node_column_sql, [
        "org_id", "graph_id", "node_label", "node_key",
        *col_names, "props",
    ]))
    written_columns = tuple(param_columns)
    if update_params:
        params.extend(update_params)
        condition_columns = ("org_id", "graph_id")
        param_columns.extend(condition_columns[:len(update_params)])
    return Statement(
        f"INSERT INTO public.point ({columns_sql}) "
        f"VALUES {', '.join(values_sql)} "
        "ON CONFLICT (org_id, graph_id, node_key) DO UPDATE SET "
        + updates,
        tuple(params),
        param_columns=tuple(param_columns),
        columns=written_columns if exact else None,
        adaptive=_AdaptiveTurnPointBatch(
            org_id=org_id, graph_id=graph_id, node=node,
            col_names=col_names, updates=updates,
            rows=tuple(chunk), update_params=update_params,
        ),
    )


def _batch_turn_relation_statements(
    org_id: str, graph_id: str, record: Mapping[str, Any], keys: list[str],
) -> list[Statement]:
    statements: list[Statement] = []
    for rel_type_of, env_key, rel_type, src_label, tgt_label in _ENVELOPE_RELATIONS:
        if rel_type_of != TURNS_RECORD_TYPE or tgt_label != "Point":
            continue
        source = record.get(env_key)
        if not _writable_endpoint_id(source):
            continue
        src_table = _LABEL_TABLES.get(src_label)
        tgt_table = _LABEL_TABLES.get(tgt_label)
        if src_table is None or tgt_table is None:
            raise RecordProjectionError(
                f"edge endpoint names labels {src_label!r} -> {tgt_label!r}, "
                f"which are not record node labels ({sorted(_LABEL_TABLES)})")
        for start in range(0, len(keys), _TURN_ROW_BATCH_SIZE):
            chunk = keys[start:start + _TURN_ROW_BATCH_SIZE]
            statements.append(Statement(
                "INSERT INTO public.relation "
                "(org_id, graph_id, rel_type, src_label, src_key, "
                "tgt_label, tgt_key, idx, props) "
                "SELECT %s, %s, %s, %s, src.node_key, %s, tgt.node_key, "
                "%s, %s::jsonb "
                "FROM unnest(%s::text[]) AS t(tgt_key) "
                f"JOIN public.{src_table} src "
                "  ON src.org_id = %s AND src.graph_id = %s "
                " AND src.node_key = %s "
                f"JOIN public.{tgt_table} tgt "
                "  ON tgt.org_id = %s AND tgt.graph_id = %s "
                " AND tgt.node_key = t.tgt_key "
                "ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, "
                "tgt_label, tgt_key, idx) DO UPDATE SET props = EXCLUDED.props",
                (
                    org_id, graph_id, rel_type, src_label, tgt_label, 0,
                    json.dumps({}), list(chunk),
                    org_id, graph_id, source,
                    org_id, graph_id,
                ),
            ))
    return statements


def mutations_for(
    record: Mapping[str, Any],
    *,
    org_id: str,
    graph_id: str,
    columns: Mapping[str, frozenset[str]] | None = None,
    refused: Mapping[str, frozenset[str]] | None = None,
    derived: Mapping[str, Any] | None = None,
    live_write: bool = False,
    source_position: int | _SourceAllocation | None = None,
    insert_only_event_key: tuple[str, str, str] | None = None,
) -> list[Statement]:
    """The Postgres mutations for ONE journal record. **Total by construction.**

    Raises :class:`UnknownJournalRecordType` for a record type the registry
    does not declare, and :class:`RefusedJournalOperation` for a declared
    refusal. Both are failures — neither is a skip.

    The record's DECLARED mutation comes first; the §9.1 narrative home
    (:func:`_narrative_statements`, #9555) is appended when THIS record
    carries the narrative or the capture counts that home is keyed on. The
    append is per-record and idempotent, so a replay in journal order builds
    the same row the live path built — **CONDITIONAL since #13220, and the
    condition is ``derived``**: a column this module can only receive from the
    caller (`object`/`subject` `embedding` today) is `NULL` on a replay that
    passes no ``derived``, so "the same row" holds only when the replayer
    supplies what the live writer supplied. `tools/record_runner.py`'s fold does
    NOT today (see #13220's migration header, "THE COLUMN ARRIVES EMPTY"), which
    is a stated gap rather than a property of this function.

    ``derived`` (#13220) — column values the RECORD computes that the JOURNAL
    does not carry, bound into the column **after** the ONE split
    (:func:`_split_properties`) has run — which is what lets it bypass the
    `DERIVED_COLUMNS` refusal a CARRIED value meets (`_split_properties`
    `continue`s on that arm, so a carried `object`/`subject` `embedding` is
    DROPPED, not resolved to the column), and what keeps it out of the `props`
    tail. Merging these values into the payload instead would send them through
    that same refusal arm and the feature would write nothing at all. The two
    column guards the split applies are re-checked on the derived path below, so
    a derived name cannot reach a `GENERATED` or a bookkeeping column; their
    OUTCOMES are not the split's in both cases — for `GENERATED_COLUMNS` it is
    the same (`continue` on both arms), for `_BOOKKEEPING_COLUMNS` it is
    STRICTER (the split preserves the value as data in the `props` tail, this
    path drops it, because `derived`'s only producer is the record itself and it
    never supplies a bookkeeping name). The merge is gated on `column in
    columns[node.table]` the same way. It is a
    PARAMETER
    and not something this module computes, for two reasons that are both
    structural rather than stylistic:

    * a derived value's PRODUCER is ambient (it needs the embedder), and this
      module's statement set is pinned DB-FREE and deterministically
      (`tests/test_11075_record_declared_type_contract.py` closes over every
      declared column and reds if a column is bound in one environment and not
      another). Computing it here would make those pins depend on whether a
      model happened to load;
    * it must never reach `public.journal_event.payload` — that row is the
      record's copy of the JOURNAL line, and a value it invented would make a
      record-sourced rebuild and a JSONL rebuild disagree. The caller that owns
      the write seam (`record_writer.RecordWriter.write`) passes it here, and
      :func:`replay_plan` threads it per record, so the journal insert stays
      verbatim.
    """
    session_plan, session_gate = _session_binding_plan(
        org_id, graph_id, record, source_position,
    )
    return [
        *session_plan,
        *_declared_mutations(
            record, org_id=org_id, graph_id=graph_id,
            columns=columns, refused=refused, derived=derived,
            source_position=source_position, session_gate=session_gate, live_write=live_write,
            insert_only_event_key=insert_only_event_key,
        ),
        *_narrative_statements(record, org_id, graph_id, gate=session_gate),
        # #10017 step 7: the raw-turn carrier's HOME home — one `public.point`
        # row per turn at `cache_tier = 'record_only'`, and no node anywhere.
        *_turn_row_statements(record, org_id, graph_id, columns, refused, live_write=live_write),
    ]


def _skos_scheme_row(
    org_id: str, graph_id: str, record: Mapping[str, Any],
) -> tuple[str, str, str, str, str, str, str, Any]:
    """Validate a ``ConceptSchemeUpserted`` record and return its INSERT row.

    Shared by the single-record projection and the batched seed path (#13722)
    so the two cannot drift on validation or on the bound values.
    """
    from tortoise.concept_cache import VALID_GOVERNANCE_MODES, VALID_SCHEME_ROLES
    from tortoise.ids import deterministic_scheme_id

    slug = record.get("slug")
    if not isinstance(slug, str) or not slug.strip():
        raise RecordProjectionError("ConceptSchemeUpserted requires non-empty 'slug'")
    sid = record.get("id") or deterministic_scheme_id(slug)
    if not isinstance(sid, str) or not sid.strip():
        raise RecordProjectionError("ConceptSchemeUpserted requires non-empty 'id'")
    role = record.get("role") or "topic"
    if role not in VALID_SCHEME_ROLES:
        raise RecordProjectionError(f"ConceptSchemeUpserted invalid role {role!r}")
    gov = record.get("governance_mode") or record.get("governanceMode") or "open"
    if gov not in VALID_GOVERNANCE_MODES:
        raise RecordProjectionError(
            f"ConceptSchemeUpserted invalid governance_mode {gov!r}"
        )
    title = record.get("title") or slug
    desc = record.get("description")
    return (org_id, graph_id, sid, slug, role, gov, str(title), desc)


def _skos_concept_row(
    org_id: str, graph_id: str, record: Mapping[str, Any],
) -> tuple[tuple[str, str, str], tuple[Any, ...]]:
    """Validate a ``ConceptCreated`` record and return both INSERT rows.

    Returns ``(node_identity_params, concept_params)`` — the same two tuples
    :func:`_skos_mutation_statements` binds, shared with the batched seed path
    (#13722).
    """
    from tortoise.concept_cache import VALID_CONCEPT_ORIGINS, VALID_CONCEPT_STATUSES
    from tortoise.ids import concept_id_for_origin

    scheme_id = record.get("scheme_id") or record.get("schemeId")
    slug = record.get("slug")
    origin = record.get("origin") or "runtime"
    scheme_slug = record.get("scheme_slug") or record.get("schemeSlug") or ""
    if not isinstance(scheme_id, str) or not scheme_id.strip():
        raise RecordProjectionError("ConceptCreated requires non-empty 'scheme_id'")
    if not isinstance(slug, str) or not slug.strip():
        raise RecordProjectionError("ConceptCreated requires non-empty 'slug'")
    if origin not in VALID_CONCEPT_ORIGINS:
        raise RecordProjectionError(f"ConceptCreated invalid origin {origin!r}")
    cid = record.get("id")
    if not cid and isinstance(scheme_slug, str) and scheme_slug.strip():
        cid = concept_id_for_origin(origin, scheme_slug, slug)
    if not isinstance(cid, str) or not cid.strip():
        raise RecordProjectionError("ConceptCreated requires non-empty 'id'")
    pref_label = record.get("pref_label") or record.get("prefLabel") or slug
    if not isinstance(pref_label, str) or not pref_label.strip():
        raise RecordProjectionError("ConceptCreated requires non-empty 'pref_label'")
    status = record.get("status") or "live"
    if status not in VALID_CONCEPT_STATUSES:
        raise RecordProjectionError(f"ConceptCreated invalid status {status!r}")
    raw_alts = record.get("alt_labels", record.get("altLabels", []))
    if isinstance(raw_alts, str):
        alts = [raw_alts.strip()] if raw_alts.strip() else []
    elif isinstance(raw_alts, Sequence):
        alts = [str(a).strip() for a in raw_alts if isinstance(a, str) and a.strip()]
    else:
        alts = []
    definition = record.get("definition")
    pack_id = record.get("pack_id") or record.get("packId")
    raw_beh = record.get("behavior")
    beh = raw_beh if isinstance(raw_beh, Mapping) else {}
    emb = record.get("embedding")
    emb_json = json.dumps(list(emb)) if isinstance(emb, Sequence) and not isinstance(emb, (str, bytes)) else None
    scope_note = record.get("scope_note", record.get("scopeNote"))
    sup_by = record.get("superseded_by") or record.get("supersededBy")
    sup_at = record.get("superseded_at") or record.get("supersededAt")
    known_keys = {
        "type", "ts", "event_id", "seq", "initiated_by", "projection_version",
        "id", "scheme_id", "schemeId", "scheme_role", "schemeRole",
        "scheme_slug", "schemeSlug", "slug", "pref_label", "prefLabel",
        "alt_labels", "altLabels", "definition", "scope_note", "scopeNote",
        "status", "origin", "pack_id", "packId", "behavior", "embedding",
        "superseded_by", "supersededBy", "superseded_at", "supersededAt",
    }
    tail = {k: v for k, v in record.items() if k not in known_keys}
    if isinstance(scope_note, str):
        tail["scope_note"] = scope_note
    behavior_json = json.dumps(dict(beh))
    return (
        (org_id, graph_id, cid),
        (
            org_id, graph_id, cid, cid, scheme_id, slug, pref_label,
            json.dumps(alts), definition, status, origin, pack_id,
            behavior_json, emb_json, sup_by, sup_at,
            json.dumps(tail),
        ),
    )


def _skos_link_row(
    org_id: str, graph_id: str, record: Mapping[str, Any],
) -> tuple[str, str, str, str]:
    """Validate a ``ConceptLinked`` record and return its relation row.

    Returns ``(rel_type, props_json, src_id, tgt_id)`` — shared with the
    batched seed path (#13722).
    """
    from tortoise.concept_cache import SKOS_REL_TYPES

    src_id = record.get("src_id") or record.get("srcId") or record.get("src")
    tgt_id = record.get("tgt_id") or record.get("tgtId") or record.get("tgt")
    rel_type = record.get("rel_type") or record.get("edge_type") or record.get("relType")
    if not isinstance(src_id, str) or not src_id.strip():
        raise RecordProjectionError("ConceptLinked requires non-empty 'src_id'")
    if not isinstance(tgt_id, str) or not tgt_id.strip():
        raise RecordProjectionError("ConceptLinked requires non-empty 'tgt_id'")
    if not isinstance(rel_type, str) or rel_type not in SKOS_REL_TYPES:
        raise RecordProjectionError(f"ConceptLinked invalid rel_type {rel_type!r}")
    known = _RECORD_ONLY_KEYS | set(JOURNAL_ENVELOPE_KEYS) | {
        "src_id", "srcId", "src", "tgt_id", "tgtId", "tgt",
        "rel_type", "edge_type", "relType", "props",
        "actor_user_id", "embedding",
    }
    tail: dict[str, Any] = {}
    raw_props = record.get("props")
    if isinstance(raw_props, Mapping):
        for k, v in raw_props.items():
            if isinstance(k, str) and k not in known and v is not None:
                tail[k] = v
    for k, v in record.items():
        if isinstance(k, str) and k not in known and v is not None:
            tail[k] = v
    return (rel_type, json.dumps(tail), src_id, tgt_id)


#: Max rows per batched SKOS seed relation INSERT (#13722). Kept small so the
#: ``prevent_broader_cycle`` trigger's per-row recursive ancestor walk stays well
#: under ``PROVISION_STATEMENT_TIMEOUT_MS`` (3000 ms) even on a cold cache.
SKOS_SEED_LINK_CHUNK = 32

_SKOS_SEED_EVENT_TYPES = frozenset({
    "ConceptSchemeUpserted",
    "ConceptCreated",
    "ConceptLinked",
})


def skos_seed_statements(
    events: Sequence[Mapping[str, Any]], *, org_id: str, graph_id: str,
) -> list[Statement] | None:
    """Batched per-table ``unnest(...)`` statements for a SKOS seed event list.

    Returns ``None`` when *events* contains any type this batched path does not
    own, so the caller falls back to the per-event :func:`replay` path and the
    exact ordering/semantics of arbitrary SKOS mutation streams are unchanged.

    The row validation and parameter building are the SAME helpers the single
    record path uses (:func:`_skos_scheme_row`, :func:`_skos_concept_row`,
    :func:`_skos_link_row`), so a batched seed and a per-event replay cannot
    drift. ``ConceptLinked`` rows are chunked at :data:`SKOS_SEED_LINK_CHUNK`
    per statement; the inner joins on ``public.concept`` preserve the
    missing-endpoint-no-row semantics of the single-row statement.
    """
    if not events or any(ev.get("type") not in _SKOS_SEED_EVENT_TYPES
                         for ev in events):
        return None

    scheme_rows: list[tuple[Any, ...]] = []
    concept_node_rows: list[tuple[str, str, str]] = []
    concept_rows: list[tuple[Any, ...]] = []
    link_rows: list[tuple[str, str, str, str]] = []
    for ev in events:
        ev_type = ev.get("type")
        if ev_type == "ConceptSchemeUpserted":
            scheme_rows.append(_skos_scheme_row(org_id, graph_id, ev))
        elif ev_type == "ConceptCreated":
            node_params, concept_params = _skos_concept_row(org_id, graph_id, ev)
            concept_node_rows.append(node_params)
            concept_rows.append(concept_params)
        else:
            link_rows.append(_skos_link_row(org_id, graph_id, ev))

    statements: list[Statement] = []
    if scheme_rows:
        cols = list(zip(*scheme_rows, strict=True))
        statements.append(Statement(
            "INSERT INTO public.concept_scheme "
            "(org_id, graph_id, id, slug, role, governance_mode, title, description) "
            "SELECT t.org_id, t.graph_id, t.id, t.slug, t.role, "
            "t.governance_mode, t.title, t.description "
            "FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[], "
            "%s::text[], %s::text[], %s::text[], %s::text[]) "
            "AS t(org_id, graph_id, id, slug, role, governance_mode, title, description) "
            "ON CONFLICT (org_id, graph_id, id) DO UPDATE SET "
            "slug = EXCLUDED.slug, role = EXCLUDED.role, "
            "governance_mode = EXCLUDED.governance_mode, "
            "title = EXCLUDED.title, "
            "description = COALESCE(EXCLUDED.description, public.concept_scheme.description), "
            "updated_at = now()",
            tuple(list(col) for col in cols),
        ))

    if concept_node_rows:
        node_cols = list(zip(*concept_node_rows, strict=True))
        statements.append(Statement(
            "INSERT INTO public.node_identity "
            "(org_id, graph_id, node_label, node_key) "
            "SELECT t.org_id, t.graph_id, 'Concept', t.node_key "
            "FROM unnest(%s::text[], %s::text[], %s::text[]) "
            "AS t(org_id, graph_id, node_key) "
            "ON CONFLICT (org_id, graph_id, node_label, node_key) DO NOTHING",
            tuple(list(col) for col in node_cols),
        ))

    if concept_rows:
        concept_cols = list(zip(*concept_rows, strict=True))
        statements.append(Statement(
            "INSERT INTO public.concept "
            "(org_id, graph_id, node_key, id, scheme_id, slug, pref_label, "
            "alt_labels, definition, status, origin, pack_id, behavior, "
            "embedding, superseded_by, superseded_at, props) "
            "SELECT t.org_id, t.graph_id, t.node_key, t.id, t.scheme_id, "
            "t.slug, t.pref_label, t.alt_labels::jsonb, t.definition, "
            "t.status, t.origin, t.pack_id, t.behavior::jsonb, "
            "t.embedding::jsonb, t.superseded_by, "
            "t.superseded_at::timestamptz, t.props::jsonb "
            "FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[], "
            "%s::text[], %s::text[], %s::text[], %s::text[], %s::text[], "
            "%s::text[], %s::text[], %s::text[], %s::text[], %s::text[], "
            "%s::text[], %s::text[], %s::text[]) "
            "AS t(org_id, graph_id, node_key, id, scheme_id, slug, "
            "pref_label, alt_labels, definition, status, origin, pack_id, "
            "behavior, embedding, superseded_by, superseded_at, props) "
            "ON CONFLICT (org_id, graph_id, node_key) DO UPDATE SET "
            "scheme_id = EXCLUDED.scheme_id, slug = EXCLUDED.slug, "
            "pref_label = EXCLUDED.pref_label, alt_labels = EXCLUDED.alt_labels, "
            "status = EXCLUDED.status, origin = EXCLUDED.origin, "
            "behavior = CASE WHEN EXCLUDED.behavior = '{}'::jsonb "
            "THEN public.concept.behavior ELSE EXCLUDED.behavior END, "
            "definition = COALESCE(EXCLUDED.definition, public.concept.definition), "
            "pack_id = COALESCE(EXCLUDED.pack_id, public.concept.pack_id), "
            "embedding = COALESCE(EXCLUDED.embedding, public.concept.embedding), "
            "superseded_by = COALESCE(EXCLUDED.superseded_by, public.concept.superseded_by), "
            "superseded_at = COALESCE(EXCLUDED.superseded_at, public.concept.superseded_at), "
            "props = public.concept.props || EXCLUDED.props, updated_at = now()",
            tuple(list(col) for col in concept_cols),
        ))

    for start in range(0, len(link_rows), SKOS_SEED_LINK_CHUNK):
        chunk = link_rows[start:start + SKOS_SEED_LINK_CHUNK]
        rel_types, props, src_ids, tgt_ids = zip(*chunk, strict=True)
        statements.append(Statement(
            "INSERT INTO public.relation "
            "(org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props) "
            "SELECT %s, %s, t.rel_type, 'Concept', src.node_key, 'Concept', "
            "tgt.node_key, 0, t.props::jsonb "
            "FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[]) "
            "AS t(rel_type, props, src_id, tgt_id) "
            "JOIN public.concept src "
            "  ON src.org_id = %s AND src.graph_id = %s AND src.node_key = t.src_id "
            "JOIN public.concept tgt "
            "  ON tgt.org_id = %s AND tgt.graph_id = %s AND tgt.node_key = t.tgt_id "
            "ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, "
            "tgt_label, tgt_key, idx) DO UPDATE SET props = EXCLUDED.props",
            (
                org_id, graph_id,
                list(rel_types), list(props), list(src_ids), list(tgt_ids),
                org_id, graph_id, org_id, graph_id,
            ),
        ))

    return statements


def _skos_mutation_statements(
    org_id: str,
    graph_id: str,
    action: str,
    record: Mapping[str, Any],
    columns: Mapping[str, frozenset[str]],
    source_position: int | _SourceAllocation | None = None,
) -> list[Statement]:
    """Emit SQL statements for a SKOS ConceptScheme / Concept / ConceptLinked / TAGGED event."""
    from tortoise.concept_cache import (
        TOPIC_ENTITY_LABELS,
        VALID_CONCEPT_STATUSES,
    )

    if action == "upsert_scheme":
        return [Statement(
            "INSERT INTO public.concept_scheme "
            "(org_id, graph_id, id, slug, role, governance_mode, title, description) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (org_id, graph_id, id) DO UPDATE SET "
            "slug = EXCLUDED.slug, role = EXCLUDED.role, "
            "governance_mode = EXCLUDED.governance_mode, "
            "title = EXCLUDED.title, "
            "description = COALESCE(EXCLUDED.description, public.concept_scheme.description), "
            "updated_at = now()",
            _skos_scheme_row(org_id, graph_id, record),
        )]

    if action == "upsert_concept":
        node_params, concept_params = _skos_concept_row(org_id, graph_id, record)
        _coalesce_assigns = ", ".join(
            f"{col} = COALESCE(EXCLUDED.{col}, public.concept.{col})"
            for col in ("definition", "pack_id", "embedding", "superseded_by", "superseded_at")
        )
        # ⛔ `behavior` must not be ASSIGNED blindly (#16015 review P1).
        # `public.concept.behavior` is `NOT NULL DEFAULT '{}'`, so the INSERT always
        # binds a real jsonb and `EXCLUDED.behavior` is `'{}'` — never NULL — when the
        # record omits the value. `behavior = EXCLUDED.behavior` therefore WIPED the
        # stored payload, while the FalkorDB fold of the same event keeps it
        # (`entities.py::_upsert_concept`, `behaviorJson=coalesce($behavior_json,
        # c.behaviorJson)`, where an empty dict binds `None`). Core/pack Concept ids are
        # deterministic by design (`ids.deterministic_concept_id`: re-seeding
        # reproduces the same canonical id), so a re-seed IS that replay — and the
        # payload it would have lost is `behavior`, the pack/admin-only governance
        # config nothing can re-derive (Q3), i.e. the record contradicting itself about
        # the very thing it is the System of Record for. The guard is expressed as an
        # EMPTY-OBJECT test rather than an extra parameter, because the empty object is
        # exactly what the INSERT binds in the omission case; it also removes the
        # inverse divergence the same review measured (an explicit `{}` clearing the
        # column while the graph kept its value — now neither store clears).
        return [
            Statement(
                "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                "VALUES (%s, %s, 'Concept', %s) "
                "ON CONFLICT (org_id, graph_id, node_label, node_key) DO NOTHING",
                node_params,
            ),
            Statement(
                "INSERT INTO public.concept "
                "(org_id, graph_id, node_key, id, scheme_id, slug, pref_label, "
                "alt_labels, definition, status, origin, pack_id, behavior, "
                "embedding, superseded_by, superseded_at, props) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (org_id, graph_id, node_key) DO UPDATE SET "
                "scheme_id = EXCLUDED.scheme_id, slug = EXCLUDED.slug, "
                "pref_label = EXCLUDED.pref_label, alt_labels = EXCLUDED.alt_labels, "
                "status = EXCLUDED.status, origin = EXCLUDED.origin, "
                "behavior = CASE WHEN EXCLUDED.behavior = '{}'::jsonb "
                "THEN public.concept.behavior ELSE EXCLUDED.behavior END, "
                f"{_coalesce_assigns}, "
                "props = public.concept.props || EXCLUDED.props, updated_at = now()",
                concept_params,
            ),
        ]

    if action == "update_concept":
        cid = record.get("id")
        if not isinstance(cid, str) or not cid.strip():
            raise RecordProjectionError("ConceptUpdated requires non-empty 'id'")
        pref_label = record.get("pref_label", record.get("prefLabel"))
        has_alts = "alt_labels" in record or "altLabels" in record
        alts_json = None
        if has_alts:
            raw_alts = record.get("alt_labels", record.get("altLabels", []))
            if isinstance(raw_alts, str):
                alts = [raw_alts.strip()] if raw_alts.strip() else []
            elif isinstance(raw_alts, Sequence):
                alts = [str(a).strip() for a in raw_alts if isinstance(a, str) and a.strip()]
            else:
                alts = []
            alts_json = json.dumps(alts)
        definition = record.get("definition")
        scope_note = record.get("scope_note", record.get("scopeNote"))
        status = record.get("status")
        if status is not None and status not in VALID_CONCEPT_STATUSES:
            raise RecordProjectionError(f"ConceptUpdated invalid status {status!r}")
        raw_beh = record.get("behavior")
        beh_json = json.dumps(dict(raw_beh)) if isinstance(raw_beh, Mapping) else None
        if isinstance(scope_note, str):
            return [Statement(
                "UPDATE public.concept SET "
                "pref_label = COALESCE(%s, pref_label), "
                "alt_labels = COALESCE(%s, alt_labels), "
                "definition = COALESCE(%s, definition), "
                "status = COALESCE(%s, status), "
                "behavior = COALESCE(%s, behavior), "
                "props = public.concept.props || jsonb_build_object('scope_note', %s::text), "
                "updated_at = now() "
                "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                (pref_label, alts_json, definition, status, beh_json, scope_note,
                 org_id, graph_id, cid),
            )]
        return [Statement(
            "UPDATE public.concept SET "
            "pref_label = COALESCE(%s, pref_label), "
            "alt_labels = COALESCE(%s, alt_labels), "
            "definition = COALESCE(%s, definition), "
            "status = COALESCE(%s, status), "
            "behavior = COALESCE(%s, behavior), "
            "updated_at = now() "
            "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
            (pref_label, alts_json, definition, status, beh_json,
             org_id, graph_id, cid),
        )]

    if action == "supersede_concept":
        cid = record.get("id")
        if not isinstance(cid, str) or not cid.strip():
            raise RecordProjectionError("ConceptSuperseded requires non-empty 'id'")
        merged_into = record.get("merged_into") or record.get("mergedInto")
        sup_by = (
            record.get("superseded_by")
            or record.get("supersededBy")
            or merged_into
        )
        sup_at = record.get("superseded_at") or record.get("supersededAt") or record.get("ts")
        stmts = [Statement(
            "UPDATE public.concept SET "
            "status = 'superseded', "
            "superseded_by = COALESCE(%s, superseded_by), "
            "superseded_at = COALESCE(%s, now()), "
            "updated_at = now() "
            "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
            (sup_by, sup_at, org_id, graph_id, cid),
        )]
        has_merge_fields = (
            merged_into is not None
            or "absorbed_alt_labels" in record
            or "absorbedAltLabels" in record
        )
        if isinstance(sup_by, str) and sup_by.strip() and sup_by != cid and has_merge_fields:
            raw_absorbed = record.get("absorbed_alt_labels", record.get("absorbedAltLabels", []))
            if isinstance(raw_absorbed, str):
                absorbed = [raw_absorbed.strip()] if raw_absorbed.strip() else []
            elif isinstance(raw_absorbed, Sequence):
                absorbed = [str(a).strip() for a in raw_absorbed if isinstance(a, str) and a.strip()]
            else:
                absorbed = []
            if absorbed:
                stmts.append(Statement(
                    "UPDATE public.concept "
                    "SET alt_labels = ("
                    "SELECT COALESCE(jsonb_agg(elem ORDER BY first_ord), '[]'::jsonb) "
                    "FROM ("
                    "SELECT elem, min(ord) AS first_ord "
                    "FROM jsonb_array_elements_text(public.concept.alt_labels || %s::jsonb) "
                    "WITH ORDINALITY AS t(elem, ord) "
                    "GROUP BY elem"
                    ") dedup"
                    "), updated_at = now() "
                    "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                    (json.dumps(absorbed), org_id, graph_id, sup_by),
                ))
            # Drop incoming TAGGED + SKOS edges on old concept that would become self-loops
            # or duplicate an existing edge onto target.
            stmts.append(Statement(
                "DELETE FROM public.relation r "
                "WHERE r.org_id = %s AND r.graph_id = %s "
                "AND r.rel_type IN ('TAGGED', 'BROADER', 'RELATED', 'EXACT_MATCH') "
                "AND r.tgt_label = 'Concept' AND r.tgt_key = %s "
                "AND ("
                "(r.src_label = 'Concept' AND r.src_key = %s) "
                "OR EXISTS ("
                "SELECT 1 FROM public.relation dup "
                "WHERE dup.org_id = r.org_id AND dup.graph_id = r.graph_id "
                "AND dup.rel_type = r.rel_type "
                "AND dup.src_label = r.src_label AND dup.src_key = r.src_key "
                "AND dup.tgt_label = 'Concept' AND dup.tgt_key = %s "
                "AND dup.idx = r.idx"
                ")"
                ")",
                (org_id, graph_id, cid, sup_by, sup_by),
            ))
            # Drop incoming BROADER edges on old concept that would close a
            # transitive [:BROADER*1..16] cycle onto target when repointed.
            stmts.append(Statement(
                "WITH RECURSIVE broader_anc(node_key, depth) AS ("
                "SELECT r0.tgt_key, 1 FROM public.relation r0 "
                "WHERE r0.org_id = %s AND r0.graph_id = %s "
                "AND r0.rel_type = 'BROADER' AND r0.src_label = 'Concept' AND r0.tgt_label = 'Concept' "
                "AND r0.src_key = %s "
                "UNION "
                "SELECT r1.tgt_key, a.depth + 1 "
                "FROM broader_anc a "
                "JOIN public.relation r1 "
                "ON r1.org_id = %s AND r1.graph_id = %s "
                "AND r1.rel_type = 'BROADER' AND r1.src_label = 'Concept' AND r1.tgt_label = 'Concept' "
                "AND r1.src_key = a.node_key "
                "WHERE a.depth < 16"
                ") "
                "DELETE FROM public.relation r "
                "WHERE r.org_id = %s AND r.graph_id = %s "
                "AND r.rel_type = 'BROADER' AND r.src_label = 'Concept' AND r.tgt_label = 'Concept' "
                "AND r.tgt_key = %s "
                "AND r.src_key IN (SELECT node_key FROM broader_anc)",
                (org_id, graph_id, sup_by, org_id, graph_id, org_id, graph_id, cid),
            ))
            stmts.append(Statement(
                "UPDATE public.relation SET tgt_key = %s "
                "WHERE org_id = %s AND graph_id = %s "
                "AND rel_type IN ('TAGGED', 'BROADER', 'RELATED', 'EXACT_MATCH') "
                "AND tgt_label = 'Concept' AND tgt_key = %s "
                "AND EXISTS ("
                "SELECT 1 FROM public.concept c "
                "WHERE c.org_id = %s AND c.graph_id = %s AND c.node_key = %s"
                ")",
                (sup_by, org_id, graph_id, cid, org_id, graph_id, sup_by),
            ))
            # Drop outgoing SKOS edges on old concept that would become self-loops
            # or duplicate an existing edge from target, then re-point remaining outgoing SKOS edges.
            stmts.append(Statement(
                "DELETE FROM public.relation r "
                "WHERE r.org_id = %s AND r.graph_id = %s "
                "AND r.rel_type IN ('BROADER', 'RELATED', 'EXACT_MATCH') "
                "AND r.src_label = 'Concept' AND r.tgt_label = 'Concept' "
                "AND r.src_key = %s "
                "AND ("
                "r.tgt_key = %s "
                "OR EXISTS ("
                "SELECT 1 FROM public.relation dup "
                "WHERE dup.org_id = r.org_id AND dup.graph_id = r.graph_id "
                "AND dup.rel_type = r.rel_type "
                "AND dup.src_label = 'Concept' AND dup.src_key = %s "
                "AND dup.tgt_label = r.tgt_label AND dup.tgt_key = r.tgt_key "
                "AND dup.idx = r.idx"
                ")"
                ")",
                (org_id, graph_id, cid, sup_by, sup_by),
            ))
            # Drop outgoing BROADER edges on old concept that would close a
            # transitive [:BROADER*1..16] cycle onto target when repointed.
            stmts.append(Statement(
                "WITH RECURSIVE broader_desc(node_key, depth) AS ("
                "SELECT r0.src_key, 1 FROM public.relation r0 "
                "WHERE r0.org_id = %s AND r0.graph_id = %s "
                "AND r0.rel_type = 'BROADER' AND r0.src_label = 'Concept' AND r0.tgt_label = 'Concept' "
                "AND r0.tgt_key = %s "
                "UNION "
                "SELECT r1.src_key, d.depth + 1 "
                "FROM broader_desc d "
                "JOIN public.relation r1 "
                "ON r1.org_id = %s AND r1.graph_id = %s "
                "AND r1.rel_type = 'BROADER' AND r1.src_label = 'Concept' AND r1.tgt_label = 'Concept' "
                "AND r1.tgt_key = d.node_key "
                "WHERE d.depth < 16"
                ") "
                "DELETE FROM public.relation r "
                "WHERE r.org_id = %s AND r.graph_id = %s "
                "AND r.rel_type = 'BROADER' AND r.src_label = 'Concept' AND r.tgt_label = 'Concept' "
                "AND r.src_key = %s "
                "AND r.tgt_key IN (SELECT node_key FROM broader_desc)",
                (org_id, graph_id, sup_by, org_id, graph_id, org_id, graph_id, cid),
            ))
            stmts.append(Statement(
                "UPDATE public.relation SET src_key = %s "
                "WHERE org_id = %s AND graph_id = %s "
                "AND rel_type IN ('BROADER', 'RELATED', 'EXACT_MATCH') "
                "AND src_label = 'Concept' AND src_key = %s "
                "AND tgt_label = 'Concept' "
                "AND EXISTS ("
                "SELECT 1 FROM public.concept c "
                "WHERE c.org_id = %s AND c.graph_id = %s AND c.node_key = %s"
                ")",
                (sup_by, org_id, graph_id, cid, org_id, graph_id, sup_by),
            ))
        return stmts

    if action == "link_concept":
        rel_type, props_json, src_id, tgt_id = _skos_link_row(org_id, graph_id, record)
        return [Statement(
            "INSERT INTO public.relation "
            "(org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props) "
            "SELECT %s, %s, %s, 'Concept', src.node_key, 'Concept', tgt.node_key, 0, %s "
            "FROM (SELECT node_key FROM public.concept "
            "WHERE org_id = %s AND graph_id = %s AND node_key = %s) src, "
            "(SELECT node_key FROM public.concept "
            "WHERE org_id = %s AND graph_id = %s AND node_key = %s) tgt "
            "ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, "
            "tgt_label, tgt_key, idx) DO UPDATE SET props = EXCLUDED.props",
            (
                org_id, graph_id, rel_type, props_json,
                org_id, graph_id, src_id,
                org_id, graph_id, tgt_id,
            ),
        )]

    if action == "set_entity_kind":
        entity_id = (
            record.get("entity_id")
            or record.get("entityId")
            or record.get("id")
            or record.get("key")
        )
        entity_label = (
            record.get("entity_label")
            or record.get("entityLabel")
            or record.get("label")
        )
        _entity_tables = {
            "Object": "object",
            "Subject": "subject",
            "Point": "point",
            "Event": "event",
            "Source": "source",
        }
        if not isinstance(entity_id, str) or not entity_id.strip():
            raise RecordProjectionError("EntityKindSet requires non-empty 'entity_id' / 'id'")
        if not isinstance(entity_label, str) or entity_label not in _entity_tables:
            raise RecordProjectionError(
                f"EntityKindSet invalid entity_label {entity_label!r}"
            )
        table = _entity_tables[entity_label]
        from tortoise.skos_kind_resolver import resolve_kind_concept_id

        _reg_cc = _record_concept_cache()
        from tortoise.skos_kind_resolver import explicit_type_ids

        type_ids = explicit_type_ids(record)
        kcid = type_ids.get("kind")
        infer_kind = not (isinstance(kcid, str) and kcid.strip())
        if infer_kind:
            raw_kind = (
                record.get("kind")
                or record.get("objectKind")
                or record.get("subjectKind")
                or record.get("pointKind")
                or record.get("eventKind")
                or record.get("sourceKind")
            )
            kcid = (
                resolve_kind_concept_id(
                    raw_kind, table=table, concept_cache=_reg_cc,
                    fallback_to_other=False,
                )
                if isinstance(raw_kind, str)
                else None
            )
        gcid = type_ids.get("genre")
        infer_genre = not (isinstance(gcid, str) and gcid.strip())
        if table == "source" and infer_genre:
            raw_genre = (
                record.get("genre")
                or record.get("documentKind")
                or record.get("document_kind")
            )
            gcid = (
                resolve_kind_concept_id(
                    raw_genre, table="document", concept_cache=_reg_cc,
                    fallback_to_other=False,
                )
                if isinstance(raw_genre, str)
                else None
            )
        if not kcid and not (table == "source" and gcid):
            raise RecordProjectionError(
                "EntityKindSet requires kindConceptId/kind_concept_id or genreConceptId/genre_concept_id"
            )
        stmts: list[Statement] = []
        set_clauses: list[str] = []
        update_params: list[Any] = []
        col_values: dict[str, Any] = {}
        for axis, cid, inferred in (("kind", kcid, infer_kind), ("genre", gcid, infer_genre)):
            if not cid or (axis == "genre" and table != "source"):
                continue
            col_values[f"{axis}_concept_id"] = cid
            set_clauses.append(f"{axis}_concept_id = %s")
            update_params.append(cid)
            flag = f"_skos_{axis}_auto"
            if inferred and flag in columns.get(table, ()):
                col_values[flag] = _SqlExpr("TRUE")
                set_clauses.append(f"{flag} = TRUE")
        if table == "source":
            return _source_edit_statements(org_id, graph_id, entity_id, record, col_values, {}, source_position)
        elif table in ("object", "subject"):
            # `node_key` is the indexed primary-key column and the schema pins
            # `node_key = id` (chk_*_node_key_is_contract_key), so matching the
            # journal id here uses the index instead of a full Seq Scan on the
            # unindexed `id` column (#16860).
            where_sql = "WHERE org_id = %s AND graph_id = %s AND node_key = %s"
            where_params = (org_id, graph_id, entity_id)
            src_key_select = (
                f"SELECT node_key FROM public.{table} "
                "WHERE org_id = %s AND graph_id = %s AND node_key = %s"
            )
            src_params = (org_id, graph_id, entity_id)
        else:
            where_sql = "WHERE org_id = %s AND graph_id = %s AND node_key = %s"
            where_params = (org_id, graph_id, entity_id)
            src_key_select = (
                "SELECT node_key FROM public.node_identity "
                "WHERE org_id = %s AND graph_id = %s AND node_label = %s AND node_key = %s"
            )
            src_params = (org_id, graph_id, entity_label, entity_id)
        stmts.append(Statement(
            f"UPDATE public.{table} SET {', '.join(set_clauses)} {where_sql}",
            (*update_params, *where_params),
        ))
        stmts.extend(_kind_concept_relation_statements(
            org_id, graph_id, table, entity_label,
            col_values=col_values,
            src_key_select=src_key_select,
            src_params=src_params,
        ))
        return stmts

    if action in ("tag_entity", "untag_entity"):
        entity_label = record.get("entity_label") or record.get("entityLabel")
        entity_id = record.get("entity_id") or record.get("entityId")
        concept_id = record.get("concept_id") or record.get("conceptId")
        if not isinstance(entity_label, str) or entity_label not in TOPIC_ENTITY_LABELS:
            raise RecordProjectionError(
                f"{record.get('type') or action} invalid entity_label {entity_label!r}"
            )
        if not isinstance(entity_id, str) or not entity_id.strip():
            raise RecordProjectionError(
                f"{record.get('type') or action} requires non-empty 'entity_id'"
            )
        if not isinstance(concept_id, str) or not concept_id.strip():
            raise RecordProjectionError(
                f"{record.get('type') or action} requires non-empty 'concept_id'"
            )
        if action == "untag_entity":
            return [Statement(
                "DELETE FROM public.relation "
                "WHERE org_id = %s AND graph_id = %s "
                "AND rel_type = 'TAGGED' "
                "AND src_label = %s AND src_key = %s "
                "AND tgt_label = 'Concept' AND tgt_key = %s",
                (org_id, graph_id, entity_label, entity_id, concept_id),
            )]
        known = {
            "type", "ts", "event_id", "seq", "initiated_by", "projection_version",
            "entity_label", "entityLabel", "entity_id", "entityId",
            "concept_id", "conceptId",
            "tag_label", "tagLabel", "tag_labels", "tagLabels",
        }
        tail = {k: v for k, v in record.items() if k not in known}
        return [Statement(
            "INSERT INTO public.relation "
            "(org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props) "
            "SELECT %s, %s, 'TAGGED', %s, src.node_key, 'Concept', tgt.node_key, 0, %s "
            "FROM (SELECT node_key FROM public.node_identity "
            "WHERE org_id = %s AND graph_id = %s AND node_label = %s AND node_key = %s) src, "
            "(SELECT node_key FROM public.concept "
            "WHERE org_id = %s AND graph_id = %s AND node_key = %s) tgt "
            "ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, "
            "tgt_label, tgt_key, idx) DO UPDATE SET props = EXCLUDED.props",
            (
                org_id, graph_id, entity_label, json.dumps(tail),
                org_id, graph_id, entity_label, entity_id,
                org_id, graph_id, concept_id,
            ),
        )]

    raise RecordProjectionError(f"unknown SKOS mutation action {action!r}")


_LEGACY_KIND_COLUMN_BY_TABLE: dict[str, str] = {
    "object": "object_kind",
    "subject": "subject_kind",
    "point": "point_kind",
    "event": "event_kind",
    "source": "source_kind",
}


def _kind_concept_relation_statements(
    org_id: str,
    graph_id: str,
    table: str,
    entity_label: str,
    *,
    col_values: Mapping[str, Any],
    src_key_select: str,
    src_params: tuple[Any, ...],
) -> list[Statement]:
    """Emit idempotent ``HAS_KIND`` / ``HAS_GENRE`` ``public.relation`` statements."""
    if table not in _LEGACY_KIND_COLUMN_BY_TABLE:
        return []
    stmts: list[Statement] = []
    axes = ("kind", "genre") if table == "source" else ("kind",)
    for axis in axes:
        column = f"{axis}_concept_id"
        cid_val = col_values.get(column)
        if not isinstance(cid_val, str) or not cid_val.strip():
            continue
        cid_clean = cid_val.strip()
        rel_type = "HAS_" + axis.upper()
        select, params = src_key_select, src_params
        if f"_skos_{axis}_auto" in col_values:
            # The bridge may retain an explicit assignment. Never undo its
            # edge with the candidate inferred before the row was locked.
            select = (
                f"SELECT node_key FROM public.{table} WHERE org_id = %s AND graph_id = %s "
                f"AND {column} = %s AND node_key IN ({src_key_select})"
            )
            params = (org_id, graph_id, cid_clean, *src_params)
        # #14524: the stale-edge DELETE and the current-edge INSERT travel as
        # ONE round trip. The two touch different target keys by construction
        # (the DELETE excludes `tgt_key = cid_clean`, the INSERT writes exactly
        # that target), and the INSERT's ON CONFLICT DO NOTHING absorbs the
        # already-present edge — so the data-modifying CTE's unordered execution
        # yields the same rows the two sequential statements produced, while
        # removing one blocking round trip per kind axis on every node write.
        delete_params = (
            org_id, graph_id, rel_type, entity_label, cid_clean,
            *params,
        )
        insert_params = (
            org_id, graph_id, rel_type, entity_label,
            *params,
            org_id, graph_id, cid_clean,
        )
        stmts.append(Statement(
            "WITH deleted AS ("
            "DELETE FROM public.relation "
            "WHERE org_id = %s AND graph_id = %s AND rel_type = %s "
            "AND src_label = %s AND tgt_label = 'Concept' AND tgt_key <> %s "
            f"AND src_key IN ({select})"
            ") INSERT INTO public.relation "
            "(org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props) "
            f"SELECT %s, %s, %s, %s, src.node_key, 'Concept', tgt.node_key, 0, '{{}}'::jsonb "
            f"FROM ({select}) src, "
            "(SELECT node_key FROM public.concept "
            "WHERE org_id = %s AND graph_id = %s AND node_key = %s) tgt "
            "ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, "
            "tgt_label, tgt_key, idx) DO NOTHING",
            (*delete_params, *insert_params),
        ))
    return stmts


def _record_concept_cache() -> Any:
    """Return loaded PackRegistry ConceptCache for custom-pack resolution, or None."""
    try:
        from tortoise.domain_loader import _get_registry

        reg = _get_registry()
        return getattr(reg, "concept_cache", None) if reg is not None else None
    except Exception:
        return None


def _inject_kind_concept_columns(
    table: str,
    col_values: dict[str, Any],
    columns: Mapping[str, frozenset[str]],
    record: Mapping[str, Any],
) -> None:
    """Keep resolved SDK IDs replayable without pinning them as explicit (#16191).

    Unmarked IDs retain their historical explicit semantics. Raw kinds still
    resolve here for older journals and writers without SDK-side resolution.
    """
    from tortoise.skos_kind_resolver import resolve_kind_concept_id

    legacy = _LEGACY_KIND_COLUMN_BY_TABLE.get(table)
    if legacy is None:
        return
    tbl_cols = columns.get(table, frozenset())
    inferred = record.get("_skos_inferred")
    axes = [("kind", table, legacy)]
    if table == "source":
        axes.append(("genre", "document", "document_kind"))
    for axis, scheme, raw_column in axes:
        column = f"{axis}_concept_id"
        if column not in tbl_cols:
            continue
        raw = col_values.get(raw_column)
        value = col_values.get(column)
        if value and not (isinstance(value, str) and not value.strip()):
            if not isinstance(inferred, list) or axis not in inferred:
                continue
        else:
            col_values.pop(column, None)
            if not isinstance(raw, str) or not raw.strip():
                continue
            cid = resolve_kind_concept_id(
                raw, table=scheme, concept_cache=_record_concept_cache(),
                fallback_to_other=False,
            )
            if cid is None:
                continue
            col_values[column] = cid
        flag = f"_skos_{axis}_auto"
        if flag in tbl_cols:
            col_values[flag] = _SqlExpr("TRUE")


def _bind_derived_columns(
    node: Node,
    col_values: dict[str, Any],
    derived: Mapping[str, Any] | None,
    columns: Mapping[str, frozenset[str]],
) -> None:
    """Bind the RECORD's own derived column values onto a node's column map.

    #13220 — the values the RECORD computes that the JOURNAL does not carry
    (`object`/`subject` fingerprints, an event's composed vector, a SOURCE
    row's text vector, and since #15975 a `PointRevised` content edit's point
    vector). Bound AFTER `_split_properties` and not merged into `props`, so one
    name cannot behave differently depending on who supplied it in the same
    dict — the rule nobody could read.

    ⛔ NOT ONLY `DERIVED_COLUMNS` ANY MORE. `event`/`document`/`source` are
    served from the record (`record_vector.LABEL_SERVED`) and their payloads DO
    carry `embedding` (a caller's passthrough, e.g. `_SOURCE_EXTRA_PROPS`), so on
    those three the payload may write the column through the ordinary split.
    What is enforced here is "the record's derivation is the LAST writer WHERE IT
    WRITES", not "the payload may not write it" (which is what the original
    comment said, and it was false for three of the five labels) and not "a
    carried value is always overwritten": `event`, `source` and `PointRevised`
    derive NOTHING when the record carries a vector, so there the payload's own
    value is the one that stands (see the `source` paragraph on
    `DERIVED_COLUMNS`). `DERIVED_COLUMNS` still names the labels where a
    payload value is REFUSED (`object`/`subject`).

    ONE helper on BOTH the `NodeSnapshot` and the `NodePatch` arms — a second
    copy of this rule is how the patch arm came to drop the derived column
    altogether (#15975).
    """
    for column, value in (derived or {}).items():
        if column in GENERATED_COLUMNS or column in _BOOKKEEPING_COLUMNS:
            # Postgres computes it / the payload may not write it: the same two
            # arms the split applies, restated here so a derived name cannot
            # reach a column the schema refuses.
            continue
        if column in columns.get(node.table, frozenset()):
            col_values[column] = value


def _declared_mutations(
    record: Mapping[str, Any],
    *,
    org_id: str,
    graph_id: str,
    columns: Mapping[str, frozenset[str]] | None = None,
    refused: Mapping[str, frozenset[str]] | None = None,
    derived: Mapping[str, Any] | None = None,
    live_write: bool = False,
    source_position: int | _SourceAllocation | None = None,
    session_gate: _SqlExpr | None = None,
    insert_only_event_key: tuple[str, str, str] | None = None,
) -> list[Statement]:
    """The mutation :data:`RECORD_MUTATIONS` declares for ONE record."""
    columns = columns if columns is not None else table_columns()
    refused = refused if refused is not None else refused_props_names()
    record_type = record.get("type")
    mutation = RECORD_MUTATIONS.get(record_type) if isinstance(record_type, str) else None
    if mutation is None:
        raise UnknownJournalRecordType(
            f"{record_type!r} has no declared record mutation — Interface A is "
            "TOTAL: an event with no handler is a failure, not a skip (#5285's "
            "rule applied to the record). Declare it in RECORD_MUTATIONS."
        )
    effect = mutation.effect
    if isinstance(effect, NoRecordEffect):
        return []
    if isinstance(effect, OpDispatch):
        patches = _op_dispatch_statements(org_id, graph_id, effect, record, columns, refused, source_position)
        if (record.get("label") == "Source" and record.get("op") == "revise"
                and record.get("source_trust")):
            # A Point can mint only a cache stub. Establish its exact key in
            # this transaction before patching, even when another Source
            # owns that ID as a URL. Never replace an existing snapshot.
            from tortoise.source_identity import _trust_source_stub

            key = record["id"]
            node = Node("source", "Source", "id")
            stub = _trust_source_stub(record["source_trust"])
            values, tail = _split_properties("source", {"id": key, **stub},
                                             columns=columns, refused=refused)
            # Only a newly inserted placeholder gets this marker. A trust
            # write cannot attest to the registration's contents or to
            # earlier extractedFrom edges. Keep it out of automatic eviction
            # even after a metadata edit, until the record is repaired.
            tail["_sourceTrustSeed"] = True
            return [_identity_statement(org_id, graph_id, node, key, live_write=live_write),
                    _upsert_statement(org_id, graph_id, node, key, values, tail, insert_only=True),
                    *patches]
        return patches
    if isinstance(effect, SkosMutation):
        return _skos_mutation_statements(org_id, graph_id, effect.action, record, columns, source_position)
    if isinstance(effect, RelationUpsert):
        if (record_type != "DirectEdgeCreated"
                and (record.get("edge_type") or record.get("type_of_edge")) == "tests"):
            return []  # Only an explicit structural creation can name a test target.
        if record_type == "EntityLinked":
            if (record.get("edge_type") or record.get("type_of_edge")) == "CONTAINS":
                # No fallback labels or endpoint aliases for session membership.
                if (record.get("edge_type") != "CONTAINS" or "point" in record
                        or record.get("source_label") != "Session" or record.get("target_label") != "Point"
                        or record.get("op") not in (None, "link")
                        or not _writable_endpoint_id(record.get("source_id"))
                        or not _writable_endpoint_id(record.get("target_id"))):
                    return []
                record = {k: record[k] for k in (
                    "source_label", "source_id", "target_label", "target_id", "edge_type")}
            op = record.get("op")
            if op == "unlink":
                # #16552 review P2: the retraction half of EntityLinked — DELETE
                # the concrete row instead of upserting the edge back.
                return [_entity_unlink_statement(org_id, graph_id, record)]
            if op is not None and op != "link":
                # The graph fold treats an unknown op as malformed and writes
                # nothing; the record route matches it rather than falling
                # through to the upsert (which would resurrect the edge).
                return []
        if record.get("delete_only") is True:
            # #2489/#7969: a `delete_only` descriptor is the graph's pass-2b
            # delete of a resurrected phantom edge. An UPSERT here re-created
            # the edge the graph removed; a DELETE is the faithful mutation.
            return [_relation_delete_statement(org_id, graph_id, effect, record)]
        if record_type == "DirectEdgeRepoint":
            # #9972/#9973: the STRUCTURAL (2b) shape means MOVE — resolve the
            # target by its replay key, remove the row at the superseded point,
            # and re-create it at the DIRECT successor live named. `None` = not that shape (the 2a
            # direct descriptor, whose `src` is already the successor), and it
            # keeps the plain upsert below byte for byte. `[]` = the ID-ADDRESSED
            # family's SKIP (a descriptor whose target label neither route can
            # address): the graph leg `continue`s on the same record, so the
            # record must write nothing — the upsert below is NOT that no-op
            # (it has no superseded-endpoint gate), which is why the skip is
            # returned here rather than as `None`.
            moved = _structural_repoint_statements(
                org_id, graph_id, record, columns, refused)
            if moved is not None:
                return moved
        return _relation_upsert_statement(org_id, graph_id, effect, record,
                                          columns, refused)
    if isinstance(effect, RelationDelete):
        if record_type == "DirectEdgeDeleted":
            return [_entity_unlink_statement(org_id, graph_id, record)]
        return [_relation_delete_statement(org_id, graph_id, effect, record)]
    if isinstance(effect, NodeSnapshot):
        node = effect.node
        _node_table(node, columns)
        snapshot = record.get(effect.path) if effect.path is not None else None
        if effect.path is not None and not isinstance(snapshot, Mapping):
            raise RecordProjectionError(
                f"{record_type!r} carries no `{effect.path}` snapshot to "
                "project — registering from a record that does not carry "
                "the node would materialize a row the journal never wrote"
            )
        _omitted_embedding = (
            record_type == "PointPromoted"
            and isinstance(snapshot, Mapping)
            and snapshot.get("embedding_omitted") is True
        )
        # Envelope key FIRST (every producer that carries one is unchanged),
        # then the snapshot's — the capture writer puts the id ONLY in the
        # snapshot (#9078, measured; see `_key_value`).
        try:
            key = _key_value(
                node, record, effect.key_from,
                fallback=snapshot if isinstance(snapshot, Mapping) else None)
        except RecordProjectionError:
            # A producer may NEST its node under its own envelope key instead of
            # flattening it — `ConversationMiner` emits
            # `{type: "EventRecorded", event: {...}}`, and the fold handles both
            # carriers explicitly (`projection/entities.py`: "Handles both nested
            # (…event:{eventId:…}) and flat (eventId at top level) formats
            # transparently"). Without this leg every mined event was refused
            # (#9078 review, measured) — the record would lose them in silence.
            nested = _nested_node_carrier(
                record, effect.key_from,
                label=node.label) if effect.path is None else None
            if nested is None:
                raise
            key = _key_value(node, nested, effect.key_from)
            _keys = _record_only_keys_for(node.label)
            props = {k: v for k, v in nested.items() if k not in _keys}
            props.setdefault(effect.key_from, key)
        else:
            _keys = _record_only_keys_for(node.label)
            if effect.path is None:
                props = {k: v for k, v in record.items() if k not in _keys}
                props.setdefault(effect.key_from, key)
            else:
                props = {k: v for k, v in snapshot.items() if k not in _keys}
                props[effect.key_from] = key
        if _omitted_embedding:
            props.pop("embedding", None)
        if record_type in dict(_OPERATOR_RELATION_RECORDS) and isinstance(snapshot, Mapping):
            _project_operator_identity(record_type, snapshot, props)
        # ── #15708: the alias MIRROR on the SNAPSHOT arm too ──
        # `ObjectRegistered`/`SubjectAdded`/`PointAdded` carry a node's `aliases`
        # array and no `_aliasText` (the graph derives it on write). Without this
        # the record leg — the leg that ANSWERS on a record-backed store, since
        # `#15597` retires the graph index — indexed NOTHING for a captured alias,
        # and a record-sourced rebuild materialised a node whose text index the
        # journal replay would have populated. Derived with the SAME function the
        # graph uses, for the same ordering reason the `EntityMutated` arm states.
        # ⛔ The gate is `derive_alias_text`, not an `isinstance(list|tuple)` test:
        # `aliases` is undeclared-but-writable, so an ENTITY payload can carry a
        # BARE STRING (`create_entity(..., aliases="Acme Corp")` passes
        # `_sanitize_props` verbatim and is journaled as a string). A type test
        # skipped exactly that shape, leaving it with no mirror AND a string where
        # the node holds an array — the alias unsearchable on the record leg, and
        # the two stores disagreeing about the property's shape.
        # ⛔ AND THE ENTITY CONCESSION DOES NOT EXTEND TO `:Point` (#15708 review
        # P3). A `Point`'s writer is `entities.stated_point_aliases`, which
        # requires a `list`/`tuple` and writes NOTHING for a bare string, whereas
        # `normalize_entity_aliases` DOES accept one for an entity. Wrapping here
        # for BOTH labels made the record hold and index an alias the point's node
        # never accepted — the inverse of the divergence this block closes:
        # `search_knowledge` on the record leg returned a point the graph could not
        # resolve for that spelling. The label decides, exactly as the writer does.
        from tortoise.alias_policy import derive_alias_text

        if record_type == "SubjectAdded":
            from tortoise.journal_fold import subject_registration_props, valid_subject_name

            if not valid_subject_name(props.get("name")):
                return []

            props = subject_registration_props(None, props)
        elif "aliases" in props:
            _raw_aliases = props["aliases"]
            if node.label != "Point" and isinstance(_raw_aliases, str):
                _raw_aliases = [_raw_aliases]
            # ⛔ THE SAME NORMALISATION THE WRITER APPLIES, not a blank-filter
            # approximation of it. The entity writer unions through
            # `normalize_entity_aliases` (dedupe on the fold, cap 16, length/word
            # bounds), so a store-side value taken from the RAW array would hold
            # (and index) spellings the node refused — and `record_lexical` serves
            # `props->>'_aliasText'` VERBATIM, so a 40-item array would be indexed
            # in full while the node holds 16. A `Point`'s writer is the lighter
            # `stated_point_aliases` (no cap: a forced merge is bounded already),
            # so the label decides which rule this row mirrors.
            _alias_list: list[str] = []
            if isinstance(_raw_aliases, (list, tuple)):
                if node.label == "Point":
                    _alias_list = [a for a in _raw_aliases
                                   if isinstance(a, str) and a.strip()]
                else:
                    from tortoise.alias_policy import normalize_entity_aliases

                    _alias_list = normalize_entity_aliases(
                        _raw_aliases, canonical_name=props.get("name"),
                        filter_generic=False)
            _derived_alias_text = derive_alias_text(_alias_list)
            if _alias_list and _derived_alias_text is not None:
                props = {**props, "aliases": _alias_list,
                         "_aliasText": _derived_alias_text}
            else:
                # ⛔ AND THE KEY IS DROPPED WHEN NOTHING WOULD BE WRITTEN. The
                # graph writer states aliases only when the array is non-empty
                # (`entities._union_entity_aliases` / `stated_point_aliases`), so
                # recording `aliases: ""`/`[]`/`7` would make the two stores
                # disagree about the property AND about its SHAPE — the invariant
                # this whole block exists to hold, one case short of it before
                # this line. Dropping the key is also what keeps `props ||` doing
                # the right thing: a record carrying no alias key leaves an earlier
                # array alone, exactly as the node keeps its stored array.
                props = {k: v for k, v in props.items() if k != "aliases"}
        col_values, tail = _split_properties(node.table, props, columns=columns,
                                            refused=refused, drop=effect.drop)
        if record_type == "DocumentCreated":
            # A document's own immutable id is its lookup address only when no
            # URL is supplied or the supplied URL already belongs to a
            # DIFFERENT Source row: that field must not reclassify another
            # Source. A free supplied URL remains the document's lookup key,
            # and the graph fold (_upsert_document) applies the same ownership
            # guard so the two stores agree on url/canonicalUrl (#16488).
            #
            # ⚠️ NEW ROWS ONLY: the source upsert's ON CONFLICT assignment is
            # `url = COALESCE(NULLIF(source.url, ''), EXCLUDED.url)` (and the
            # same for canonical_url), so an existing row stored under the
            # document id keeps that stored slug. Replaying this corrected
            # plan does not heal it; no SQL migration is added here.
            if record.get("id"):
                supplied = col_values.get("url")
                if isinstance(supplied, str) and supplied and supplied != key:
                    canonical_supplied = _normalize_source_url(supplied)
                    canonical_key = _normalize_source_url(key)
                    owned = (
                        "EXISTS (SELECT 1 FROM public.source WHERE org_id = %s "
                        "AND graph_id = %s AND node_key <> %s "
                        "AND (url IN (%s, %s) OR canonical_url IN (%s, %s)))"
                    )
                    params = (org_id, graph_id, key, supplied, canonical_supplied,
                              supplied, canonical_supplied)
                    col_values["url"] = _SqlExpr(
                        f"CASE WHEN {owned} THEN %s ELSE %s END",
                        (*params, key, supplied))
                    if "canonical_url" in columns.get("source", frozenset()):
                        col_values["canonical_url"] = _SqlExpr(
                            f"CASE WHEN {owned} THEN %s ELSE %s END",
                            (*params, canonical_key, canonical_supplied))
                else:
                    col_values["url"] = key
                    col_values.pop("canonical_url", None)
            # #5013 Q2. A caller's provenance kind cannot retype a new
            # document. Recompute any SDK inference for the document axis.
            if "source_kind" in columns.get("source", ()):
                col_values["source_kind"] = "document"
                inferred = record.get("_skos_inferred")
                if isinstance(inferred, list) and "kind" in inferred:
                    col_values.pop("kind_concept_id", None)
            if "document_kind" in columns.get("source", ()) and col_values.get("document_kind") is None:
                # Use the graph writer's non-NULL default only on creation.
                col_values["document_kind"] = _SqlExpr("''")
            if "version" in columns.get("source", ()):
                # §4.6 ordinal, matching `_upsert_document` ON CREATE (the
                # caller's `version` was dropped from props above).
                col_values["version"] = 1
        _inject_kind_concept_columns(node.table, col_values, columns, record)
        _bind_derived_columns(node, col_values, derived, columns)
        # #9710 — the stub-completion discriminator rides the record's own
        # `_stub_completion` payload key (server-managed, stripped from the
        # props tail by `_RECORD_ONLY_KEYS`) onto a RECORD-ONLY COLUMN so the
        # cache projection's per-label ON CREATE rule can decide the
        # creator-only defaults without fabricating them on a node the live
        # fold leaves bare. Written only when the payload states it, so a later
        # record that does not re-state the flag cannot clear it.
        col_values.pop("stub_completion", None)
        if (record_type == "SourceCreated" and node.table == "source"
                and isinstance(record.get("_stub_completion"), bool)
                and "stub_completion" in columns.get("source", frozenset())):
            # #9710: the marker arm rides the payload's own `_stub_completion`
            # key on a `SourceCreated` record ONLY (the two stated producers:
            # `create_source`'s CREATE arm FALSE, the capture completion TRUE).
            # `DocumentCreated`, `SourceVersioned`, and a non-bool marker stay
            # NULL — "unknown/other writer" — so the cache rule applies no
            # divergent `_upsert_source` defaults for them.
            col_values["stub_completion"] = record["_stub_completion"]
        if node.key_column not in col_values or col_values[node.key_column] is None:
            col_values[node.key_column] = key
        # ⛔ `event_id` IS A MIRROR OF THE EVENT'S CANONICAL KEY, AND THE SCHEMA
        # DEMANDS IT IN EVERY ROW (#15734).
        #
        # `20261210000005_record_event_id_key.sql` pins
        # `CHECK (id IS NOT NULL AND event_id IS NOT NULL AND node_key = id)`: the
        # key moved to `id`, but `event_id` stays NOT NULL because it is the read
        # alias every `.eventId` consumer and every response contract still reads
        # — "a row without it is a row a reader cannot find its identity on". So a
        # row that binds `id` MUST bind `event_id` to the SAME value.
        #
        # The split cannot supply it, and that is the whole defect this closes: a
        # producer that emits the canonical `id` and no `eventId` (measured:
        # `TortoiseSDK.checkpoint()` at `sdk.py:48256`) puts `id` in the column set
        # and NOTHING on `event_id`, so the INSERT below omitted the column and
        # Postgres refused the row — every checkpoint record was unprojectable,
        # and `derived == replay(journal)` failed on it. The legacy `eventId`-only
        # line was fine by accident (its `eventId` prop snake-cases onto the
        # column); the canonical line was not.
        #
        # ⚠️ ALWAYS OVERWRITE, never "only when the payload omitted it". A mirror
        # that may disagree with what it mirrors is not a mirror — and here the
        # disagreement is REAL, not hypothetical: a payload carrying `id: A` and
        # `eventId: B` would otherwise land a row whose `id`/`node_key` is `A`
        # while every `.eventId` reader resolves `B`, two identities for one
        # Event. It would also break the very invariant this file exists for,
        # because the GRAPH fold resolves the same pair the same way and does NOT
        # honour a carried alias: `projection/entities.py::_upsert_event` computes
        # `eid = inner.get("id") or inner.get("eventId")` and then writes
        # `props = {"id": eid, …, "eventId": eid}` — the canonical key OVERWRITES
        # the payload's `eventId`. So a replay produces `id == eventId == A`, and
        # a record that preserved `B` would be the one place the two rebuild
        # routes disagree. The carried alias is repaired to the canonical key.
        # Pinned by `tests/test_15734_event_canonical_id.py`.
        if node.table == "event" and "event_id" in columns.get("event", frozenset()):
            col_values["event_id"] = key
        # ⛔ THE `:Source` ROW KEY IS A RESOLUTION, NOT THE RECORD'S RAW SPELLING
        # (#9956 — the record half of #5140 finding 12, whose graph half landed
        # in #9952). The graph folds a URL-variant document identity onto ONE
        # `:Source`; this layer keyed the row on the record's raw id, so a
        # `DocumentCreated` whose id was a variant of an already-registered
        # source planned a SECOND `public.source` row for one graph node
        # (measured on Postgres 16: 2 rows / 1 node), and a record-sourced
        # rebuild resurrected the duplicate in silence.
        #
        # A Source has an immutable ID and a mutable address. Registration
        # binds a decision, while DocumentCreated keeps the document fallback.
        #
        # ⚠️ AND THE COLLISION THIS MAKES REACHABLE ON THE RECORD, the same one
        # the graph half names (`_upsert_document`): a document id whose canonical
        # form equals an EXISTING non-document `:Source` now folds onto that row
        # too, so the record's `public.source` row gains `document_kind`/`title`
        # exactly as the node gains `documentKind`/`title`. It is not a new rule
        # here — the identically-spelled form already behaved this way, and #9952
        # pinned the graph side as CURRENT behaviour — but a VARIANT now reaches
        # it. Whether promotion should also move the type axis is #9536's
        # contract, not this projection's.
        #
        # ⚠️ REPLAY AXIS, stated where the next reader will ask: this changes
        # what a plan COMPUTES, never the meaning of a row already written. No
        # re-key, no backfill, no migration — an existing record keeps every row
        # it has (a STORE that already holds the duplicate keeps it until
        # someone coalesces it deliberately; a rebuild from an empty record now
        # yields ONE row, where it used to yield two).
        registration: list[Statement] = []
        resolved_key: str | _SqlExpr = key
        _raw_url: Any = None
        if node.table == "source":
            # Ordinary payloads cannot set or clear eviction evidence.
            tail.pop("_sourceTrustSeed", None)
            tail.pop("_preserveSearchText", None)
            _raw_url = col_values.get("url")
            if not (isinstance(_raw_url, str) and _raw_url):
                _raw_url = key
            if record_type in ("SourceCreated", "SourceVersioned"):
                # Adopt canonical spellings first, then one current raw URL.
                # A URL-derived ID may be held by a previous owner that moved.
                explicit_id = isinstance(record.get("id"), str) and bool(record.get("id"))
                mint = _SqlExpr(
                    # An explicit ID is never suffixed. For a derived ID,
                    # occupied or retired IDs extend the chain. Bindings
                    # remain authoritative after their Source is deleted.
                    "(WITH RECURSIVE candidates(id, n) AS (SELECT %s::text, 1 UNION ALL "
                    "SELECT %s::text || '-' || (c.n + 1)::text, c.n + 1 FROM candidates c "
                    "WHERE NOT %s AND (EXISTS (SELECT 1 FROM public.source s "
                    "WHERE s.org_id = %s AND s.graph_id = %s AND s.node_key = c.id) "
                    "OR EXISTS (SELECT 1 FROM public.source_edit_binding b "
                    "WHERE b.org_id = %s AND b.graph_id = %s AND b.owner_id = c.id))) "
                    "SELECT id FROM candidates ORDER BY n DESC LIMIT 1)",
                    (key, key, explicit_id, org_id, graph_id, org_id, graph_id),
                )
                target = _source_address(org_id, graph_id, _raw_url, mint=mint)
                if explicit_id:
                    target = _prefer_source_id(org_id, graph_id, key, target)
                registration, resolved_key = _bind_source_owner(
                    org_id, graph_id, record, source_position, target, registration=True,
                )
            else:
                # DocumentCreated resolves by its own immutable id, so a
                # supplied URL belonging to another Source cannot reclassify
                # that Source onto this document.
                registration.append(_adopt_source_reference(org_id, graph_id, key))
                resolved_key = _source_address(org_id, graph_id, key, document_id=key)
            col_values[node.key_column] = resolved_key
        # Preserve explicit canonical addresses. On a legacy row with no
        # address the upsert adopts the normalized registration spelling.
        if (node.table == "source"
                and "canonical_url" in columns.get("source", frozenset())):
            # #15702 slice 2: the key is the node's IMMUTABLE `id`, so the
            # canonical identity is now derived from the `url` COLUMN (the
            # lookup property) and only falls back to the key when the record
            # carries no url at all (a `DocumentCreated`, whose identity IS its
            # `did`). Deriving from the key unconditionally would canonicalise
            # the id — a `src_…` value normalises to itself, i.e. the column
            # would hold the id and the very subquery that resolves a URL
            # variant (`_source_address`) could no longer find the row.
            _canon = _normalize_source_url(_raw_url)
            if not col_values.get("canonical_url"):
                col_values["canonical_url"] = _canon
            # `url` is NOT NULL on the table and is the property every by-url
            # reader resolves, so a record that names its identity by `id`
            # alone (`DocumentCreated`) still lands one.
            col_values.setdefault("url", _raw_url)
            # `chk_source_node_key_is_contract_key` pins `node_key = id`, and
            # `resolved_key` is the resolved row key, so the `id` COLUMN has to
            # follow it — exactly as the Event arm above repairs `event_id` to
            # the canonical key. A payload `id` that survived here would leave a
            # row whose key and identity column disagree, which the CHECK
            # refuses mid-transaction.
            if "id" in columns.get("source", frozenset()):
                col_values["id"] = resolved_key
        _ev_rel_gate: _SqlExpr | None = None
        if isinstance(resolved_key, _SqlExpr):
            _node_src_select = (
                f"SELECT node_key FROM public.{node.table} "
                "WHERE org_id = %s AND graph_id = %s "
                f"AND node_key = {resolved_key.sql}"
            )
            _node_src_params: tuple[Any, ...] = (
                org_id, graph_id, *resolved_key.params,
            )
        elif node.table == "event":
            from tortoise.live import is_terminal_status

            _ev_rel_inc_ev_st = col_values.get("event_status")
            _ev_rel_inc_term = (
                isinstance(_ev_rel_inc_ev_st, str)
                and is_terminal_status(_ev_rel_inc_ev_st, False, is_closed=None, stage_slot=None)
            )
            _ev_rel_stale, _, _ = _pg_analytic_event_sql(
                "event.props",
                "_p._inc",
                is_event_recorded=True,
                cur_event_status_sql="event.event_status",
                inc_event_status_is_terminal=_ev_rel_inc_term,
            )
            _node_src_select = (
                "SELECT event.node_key FROM public.event event "
                "CROSS JOIN (SELECT %s::jsonb AS _inc) AS _p "
                "WHERE event.org_id = %s AND event.graph_id = %s AND event.node_key = %s "
                f"AND NOT ({_ev_rel_stale})"
            )
            _node_src_params = (json.dumps(tail), org_id, graph_id, resolved_key)
            _ev_rel_gate = _SqlExpr(f"EXISTS ({_node_src_select})", _node_src_params)
        else:
            _node_src_select = (
                f"SELECT node_key FROM public.{node.table} "
                "WHERE org_id = %s AND graph_id = %s AND node_key = %s"
            )
            _node_src_params = (org_id, graph_id, resolved_key)
        _use_insert_only = (
            record_type == "EventRecorded"
            and node.table == "event"
            and isinstance(resolved_key, str)
            and insert_only_event_key == (org_id, graph_id, resolved_key)
        )
        _node_stmt = _upsert_statement(
            org_id, graph_id, node, resolved_key, col_values,
            tail, insert_only=_use_insert_only,
            skip_unbound=node.table == "source",
            document=record_type == "DocumentCreated",
            subject_registration=record if record_type == "SubjectAdded" else None,
            gate=session_gate if node.table == "session" else None,
        )
        if _use_insert_only:
            _node_stmt = _InsertOnlyEventStatement(
                sql=_node_stmt.sql,
                params=_node_stmt.params,
                param_columns=_node_stmt.param_columns,
                columns=_node_stmt.columns,
                adaptive=_node_stmt.adaptive,
                event_id=resolved_key,
            )
        return [
            *registration,
            _identity_statement(org_id, graph_id, node, resolved_key, live_write=live_write,
                                skip_unbound=node.table == "source",
                                gate=session_gate if node.table == "session" else None),
            _node_stmt,
            # AFTER the identity + node upsert: an edge endpoint must already
            # be in `node_identity` or the composite FK refuses the insert.
            *_kind_concept_relation_statements(
                org_id, graph_id, node.table, node.label,
                col_values=col_values,
                src_key_select=_node_src_select,
                src_params=_node_src_params,
            ),
            *_envelope_relation_statements(
                org_id, graph_id, record, record_type, key, columns, refused),
            # AND the edges this record's own PROPERTIES derive (R5 class 1).
            # Same ordering rule for the same reason; the target Source row is
            # resolved from the record, never minted.
            *_point_property_relation_statements(
                org_id, graph_id, record_type,
                snapshot if isinstance(snapshot, Mapping) else None,
                key, columns, refused),
            *_event_source_relation_statements(
                org_id, graph_id, record_type, record, key, columns, refused,
                event_gate=_ev_rel_gate),
            # AND the epistemic topology this record's own OPERATOR descriptor
            # derives (R5 class 3): the typed edge, its reverse INPUT, and the
            # canonical mitigated_by mirror. Same ordering rule again, and the
            # endpoints are resolved across the four epistemic labels — never
            # minted, so an input the fold stubs lands no row.
            *_operator_relation_statements(
                org_id, graph_id, record_type,
                snapshot if isinstance(snapshot, Mapping) else None, key),
        ]
    if isinstance(effect, NodePatch):
        node = effect.node
        key = _key_value(node, record, effect.key_from)
        _keys = _record_only_keys_for(node.label)
        props: dict[str, Any] = dict(effect.literals)
        if effect.from_payload:
            if record_type == "OperatorAnnotated":
                for k, v in record.items():
                    if k in _keys or k not in effect.from_payload:
                        continue
                    ok, normalized = _normalize_annotator_dim(v)
                    if ok:
                        props[k] = normalized
            else:
                props.update({
                    k: v for k, v in record.items()
                    if k not in _keys and k in effect.from_payload
                })
        elif effect.from_payload is None:
            # `PointRevised`: the extras ride the flat payload VERBATIM, so
            # every non-record key is a node property — except a key that is
            # the rename's own source (`new_content` names the revised
            # `content`; it is not a property of its own).
            renamed_sources = {src for _, src in effect.renames}
            props.update({k: v for k, v in record.items()
                          if k not in _keys
                          and k not in renamed_sources})
        for column, source_key in effect.renames:
            if source_key in record:
                if (record[source_key] is None
                        and source_key in effect.null_is_absent):
                    continue
                if effect.from_payload and column in props:
                    continue
                if record_type == "OperatorAnnotated":
                    ok, normalized = _normalize_annotator_dim(record[source_key])
                    if not ok:
                        continue
                    props[column] = normalized
                else:
                    props[column] = record[source_key]
        col_values, tail = _split_properties(node.table, props, columns=columns,
                                            refused=refused,
                                            # The UPDATE door: `PointRevised` is
                                            # what `update_point` journals, and
                                            # its graph write binds the raw
                                            # props into `SET n += $props` — a
                                            # Mapping degrades to null there and
                                            # a null in a map-merge REMOVES the
                                            # property, so the column must
                                            # clear too (#11783, measured). `OperatorAnnotated` is allowlisted to the four canonical annotator dims.
                                            patch=True)
        _bind_derived_columns(node, col_values, derived, columns)
        if record_type == "PointRevised":
            _inject_kind_concept_columns(node.table, col_values, columns, record)
        stmts = [_patch_statement(org_id, graph_id, node, key, col_values, tail)]
        if record_type == "PointRevised":
            stmts.extend(_kind_concept_relation_statements(
                org_id, graph_id, node.table, node.label,
                col_values=col_values,
                src_key_select=(
                    f"SELECT node_key FROM public.{node.table} "
                    "WHERE org_id = %s AND graph_id = %s AND node_key = %s"
                ),
                src_params=(org_id, graph_id, key),
            ))
        return stmts
    if isinstance(effect, NodeDelete):
        node = effect.node
        key = _key_value(node, record, effect.key_from)
        statements = _delete_statements(org_id, graph_id, node, key,
                                        gate=session_gate if node.table == "session" else None)
        for companion, template, companion_match in effect.companion_deletes:
            statements += _delete_statements(
                org_id, graph_id, companion, template.format(key=key),
                match=companion_match,
                gate=session_gate if record_type == "SessionDeleted" else None,
            )
        return statements
    if isinstance(effect, NodesDelete):
        statements = []
        for key in _key_list(record, effect.keys_from):
            statements += _delete_statements(org_id, graph_id, effect.node, key,
                                             match=effect.match)
        return statements
    raise RecordProjectionError(
        f"{record_type!r} declares an effect this engine does not implement: "
        f"{type(effect).__name__}"
    )


# ════════════════════════════════════════════════════════════════════════════
# §9.1's narrative home (#9555, R7) — the SECONDARY projection
# ════════════════════════════════════════════════════════════════════════════
# The narrative is NOT a node (§9.1: "not in the graph, not a `Document` node,
# not a `Point`") so it has no `node_identity` row and no `NodeSnapshot` — that
# effect emits an identity row first, by design. It is keyed on the SESSION
# instead, and it is built by TWO different records: the narrative-carrying
# `:Source`/`:Event` record owns the text, and the capture's `SessionRecorded`
# owns the counts. The one rule that makes those two idempotent in either order
# is that each upsert names only ITS OWN columns in the `DO UPDATE SET`.

#: The record's narrative table (§9.1 / migration 20261023000001).
NARRATIVE_TABLE = "session_narrative"


#: The payload keys naming the session a narrative/count record belongs to.
#: Both spellings are live: `sessionId` on the hosted commit's `:Source`/`:Event`
#: records (hosted_api's §4.1 derived path), `session_id` on the capture's own.
_SESSION_COORDINATE_KEYS: tuple[str, ...] = ("sessionId", "session_id")

#: The payload key carrying §9.1's narrative — the commit's own name for the
#: "connected prose form of a captured session". ⛔ No node carries it (#10000):
#: the layer-1 commit used to write it onto the transcript `:Source`/`:Event` and
#: no longer does — this carrier is its only writer, into
#: `public.session_narrative`.
_NARRATIVE_KEY = "story_arc"

#: The INTEGER fields the narrative home reproduces beside the text.
_NARRATIVE_INT_KEYS: tuple[str, ...] = ("capture_redactions", "turn_count")

#: The largest value the record's `integer` columns accept. A count above it
#: fits the carrier's own `jsonb` column and would raise `integer out of range`
#: INSIDE the carrier's transaction — see the projection's guard.
_INT4_MAX = 2**31 - 1


def _session_coordinate(record: Mapping[str, Any]) -> str | None:
    """The session this record is a narrative/count carrier for, if any.

    Two spellings, because two producers name it differently: `sessionId` on
    the commit's `:Source`/`:Event` records, `session_id` on the capture's own.
    A record whose DECLARED node IS the Session (`SessionRecorded`) names it by
    `id` — read from the registry rather than guessed, so an ordinary Point
    (whose `id` is a point) can never be mistaken for a session.
    """
    for key in _SESSION_COORDINATE_KEYS:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value
    mutation = RECORD_MUTATIONS.get(record.get("type"))
    node = getattr(mutation.effect, "node", None) if mutation else None
    if isinstance(node, Node) and node.table == "session":
        value = record.get("id")
        if isinstance(value, str) and value.strip():
            return value
    return None


def _narrative_upsert_statement(
    org_id: str,
    graph_id: str,
    session_id: str,
    values: Mapping[str, Any],
    resets: Sequence[str] = (),
    gate: _SqlExpr | None = None,
) -> Statement:
    """Upsert the narrative row, touching ONLY the columns this record owns.

    THE SET LIST IS THE POINT. If either carrier wrote the whole column set
    (NULLs for the fields it does not carry), the second record to arrive
    would ERASE the first one's half — an order-dependent record, i.e. a
    replay that is not idempotent and a live/rebuild divergence.

    ``resets`` are columns THIS record carries but cannot represent (a count the
    INTEGER refuses). They are written NULL on conflict rather than left alone:
    the count is this carrier's own column, rebuilt by every capture, so
    "carried but unrepresentable" must read as *no count stated* — leaving the
    previous capture's number in place would serve a value the latest record
    contradicts, which is the same false claim as writing 0.

    ⛔ THAT RESET APPLIES ONLY WHEN THE SAME RECORD ALSO CARRIES A REPRESENTABLE
    VALUE. `_narrative_statements` returns `[]` when a record's whole payload
    falls outside this home, so a COUNTS-ONLY record (the shape
    `{"type": "SessionRecorded", "id": …, "capture_redactions": {"total": 7}}`)
    emits no statement at all and an existing row keeps the previous capture's
    number. That is a deliberate refusal, not the unconditional rule the rest of
    this paragraph would otherwise promise, and the reason is the row: emitting
    the reset without a value means an INSERT with no payload column, which on a
    FRESH session is exactly the all-NULL row this home refuses to invent — it
    reads as "session known, no text", a claim no record made. The cost is
    bounded and unreachable from today's producers: `turn_count` is
    `len(windowed)` and `capture_redactions` a summed span count (both far inside
    `[0, _INT4_MAX]`), `session.capture_redactions` has been `integer` since
    `20261022000001`, and a count is meaningful only beside the text whose
    carrier writes it — that carrier carries a representable value, so the reset
    fires there.
    """
    columns = ["org_id", "graph_id", "session_id", *values, "props"]
    params: list[Any] = [
        org_id, graph_id, session_id,
        *(_jsonb_or_scalar(c, v) for c, v in values.items()),
        json.dumps({}),
    ]
    placeholders = ", ".join(["%s"] * len(columns))
    updates = ", ".join(
        [f"{c} = EXCLUDED.{c}" for c in values] + [f"{c} = NULL" for c in resets]
    )
    if gate is not None:
        # Keep the VALUES shape parseable (the declared-type pin reads the
        # bound columns from it); the gate filters the single candidate row.
        # Explicit casts keep Postgres from folding a parameter to text inside
        # the subquery (`turn_count` is integer).
        def _cast(col: str) -> str:
            if col in _NARRATIVE_INT_KEYS:
                return "%s::integer"
            if col == "props":
                return "%s::jsonb"
            return "%s::text"

        gated_placeholders = ", ".join(_cast(col) for col in columns)
        values_sql = (
            f"SELECT * FROM (VALUES ({gated_placeholders})) AS _nv "
            f"WHERE {gate.sql}"
        )
        sql = (
            f"INSERT INTO public.{NARRATIVE_TABLE} ({', '.join(columns)}) "
            f"{values_sql} "
            f"ON CONFLICT (org_id, graph_id, session_id) DO UPDATE SET "
            f"{updates}, "
            f"props = public.{NARRATIVE_TABLE}.props || EXCLUDED.props"
        )
        return Statement(sql, tuple(params) + tuple(gate.params))
    sql = (
        f"INSERT INTO public.{NARRATIVE_TABLE} ({', '.join(columns)}) "
        f"VALUES ({placeholders}) "
        f"ON CONFLICT (org_id, graph_id, session_id) DO UPDATE SET "
        f"{updates}, "
        f"props = public.{NARRATIVE_TABLE}.props || EXCLUDED.props"
    )
    return Statement(sql, tuple(params))


def _narrative_statements(
    record: Mapping[str, Any],
    org_id: str,
    graph_id: str,
    gate: _SqlExpr | None = None,
) -> list[Statement]:
    """The §9.1 narrative-home upsert a record contributes, if it carries one.

    KEYED ON THE SHAPE, NOT ON THE RECORD TYPE. Several producers write a
    narrative onto a record (`SourceCreated`, `DocumentCreated`, the layer-1
    commit's `:Event` record) and a fourth would arrive from a producer nobody
    listed; a type whitelist misses exactly that one, and a missed narrative is
    the silent gap #9555 exists to close. So the carrier contract IS the shape:
    a record that names its session AND carries a field this table holds.

    Returns `[]` for the overwhelming majority of records (an ordinary Point, a
    relation, a session with no narrative yet), which is why appending it to
    every record's batch is free.

    THE ENVELOPE MAY NEST. `ConversationMiner` emits
    `{type: "EventRecorded", event: {…}}` and the declared mutation already
    accepts that shape (`_nested_node_carrier`), so the shape rule must read it
    too — a carrier this projection cannot see is the silent drop it exists to
    prevent.
    """
    carrier: Mapping[str, Any] = record
    if _session_coordinate(record) is None:
        nested = (
            _nested_node_carrier(record, "id")
            or _nested_node_carrier(record, "eventId")
        )
        if nested is None:
            return []
        carrier = nested
    session_id = _session_coordinate(carrier)
    if session_id is None:
        return []

    # A DELETED SESSION TAKES ITS NARRATIVE WITH IT. The record's own delete path
    # (`hosted_api._delete_session_sync`) emits, in one journal segment, one
    # `EntityMutated` (`op=delete`) per removed turn PLUS one `SessionDeleted`;
    # `SessionDeleted`'s declared mutation removes the session row and the
    # `session:` Source stub (the turns go with their own records,
    # `delete_ops={"delete"}`). This table is not a node table (no
    # `node_identity` parent), so it cannot ride `companion_deletes` and carries
    # its own statement — attached to `SessionDeleted` because that is the
    # record that means "this session no longer exists". Without it
    # §9.4's verbatim path would serve the text of a session the graph no longer
    # has, and a same-id re-capture would inherit the deleted incarnation's
    # narrative. Journal order still decides: a narrative record arriving AFTER
    # the delete re-creates the row, which is the graph fold's own semantics.
    #
    # ⚠️ THOSE PER-TURN DELETES ARE ENUMERATED FROM THE RECORD, NOT THE GRAPH
    # (#10297). This comment used to say "per removed turn Point", which was true
    # only while the turns were graph nodes: since #10000 an armed capture writes
    # no turn `:Point` (`sdk.py:4212`), so `_delete_session_sync`'s
    # `MATCH (s:Session)-[:CONTAINS]->(p:Point) DETACH DELETE p` walk finds none and
    # the arm that owned these rows emitted nothing. The delete path now asks
    # `record_read.turn_keys_at_or_above` for the session's turn keys and journals
    # `EntityMutated op=delete` for each record-held turn the graph walk did not
    # ALREADY name (the dedup: on a mixed lane a pre-#10000 turn is both a graph
    # node and a record row, and one removal gets one record) — so the sentence
    # above is true again, for the right reason. Nothing changes HERE: the
    # narrative row's removal was never the broken half.
    if record.get("type") == "SessionDeleted":
        gate_sql = f" AND ({gate.sql})" if gate is not None else ""
        return [Statement(
            f"DELETE FROM public.{NARRATIVE_TABLE} "
            "WHERE org_id = %s AND graph_id = %s AND session_id = %s" + gate_sql,
            (org_id, graph_id, session_id, *(() if gate is None else gate.params)),
        )]

    values: dict[str, Any] = {}
    # THE SAME RULE AS THE COUNTS BELOW: project what the column can hold, never
    # coerce, and never fail the carrier. ⚠️ The primary path does NOT refuse a
    # non-string `story_arc` — `_jsonb_or_scalar` serialises a list/dict into the
    # text column, so `public.source.story_arc` can itself hold a non-prose value
    # (a pre-existing defect of the carrier, filed separately). This home simply
    # refuses to propagate a non-string as §9.1 prose, and refuses to raise: a
    # value the column cannot hold faithfully is an ABSENCE here.
    narrative = carrier.get(_NARRATIVE_KEY)
    if isinstance(narrative, str) and narrative.strip():
        try:
            from tortoise.column_crypto import encrypt_column_text
        except ImportError:  # path-loaded drill without the package
            stored_narrative = narrative
        else:
            stored_narrative = encrypt_column_text(
                narrative,
                org_id=org_id,
                graph_id=graph_id,
                table=NARRATIVE_TABLE,
                row_key=session_id,
                column="narrative",
            )
        values["narrative"] = stored_narrative

    # ⛔ `summary` is projected ONLY from a record that ALSO carries the
    # narrative. The capture's own session `:Source` carries a descriptor built
    # from the session's TOPIC lexicon (`sdk._session_source_metadata`; it held
    # the transcript's first substantive utterance until #10000 removed the
    # prose route, §9.1/D1), which is NOT the S1 narrative — projecting it
    # unconditionally would let an order-independent row hold a transcript-derived
    # topic descriptor in the narrative's companion column, and would make
    # `SessionText.verbatim_available` true for a session whose narrative is
    # unknown. One carrier owns both columns, so they cannot mean different
    # things. (The noun matters: the value a post-#10000 row would bring here is a TOPIC DESCRIPTOR, not the S1
    # NARRATIVE, though a space-less (CJK) descriptor carries the turn's run verbatim (residual:
    # `sdk._session_source_metadata`) — which is why this guard is about the COLUMN, not about prose, and a reader who reads it as a prose guard will "tidy" it away, #10852 review P3.)
    if "narrative" in values:
        summary = carrier.get("summary")
        if isinstance(summary, str) and summary.strip():
            values["summary"] = summary

    resets: list[str] = []
    for key in _NARRATIVE_INT_KEYS:
        value = carrier.get(key)
        # PROJECTED ONLY WHEN THE VALUE FITS THE COLUMN — and never coerced.
        # The secondary home must not be able to FAIL the carrier's own write:
        # `session.capture_redactions` is jsonb and accepts shapes AND an
        # unbounded integer (`[2**31, inf)`), both of which this table's INTEGER
        # refuses (`#9264`/R4 is the shape half, one table over), so raising or
        # overflowing here would turn an additive projection into a NEW way for
        # a live capture to fail — the INSERT raises `integer out of range`
        # inside the carrier's own transaction, taking the row and the journal
        # position with it. A value the column cannot hold is therefore an
        # ABSENCE in this home — the column reads NULL and the reader returns
        # None — never a 0 (a false claim about the capture) and never a coerced
        # value (which would hide the disagreement). The field's authority
        # remains the carrier's own column.
        if (isinstance(value, int) and not isinstance(value, bool)
                and 0 <= value <= _INT4_MAX):
            values[key] = value
        elif value is not None:
            # CARRIED, BUT UNREPRESENTABLE. On a FRESH row an omitted column is
            # already NULL; on a RE-CAPTURE the previous value would survive in
            # the `DO UPDATE` branch's untouched column, so the reset is what
            # makes "no count stated" true in both orders.
            resets.append(key)

    # A record whose whole content this home cannot represent contributes NO row:
    # a carrier whose only payload is an unrepresentable count is not a narrative,
    # and inserting an all-NULL row would turn an honest absence into a row that
    # reads as "session known, no text". `turn_count`/`capture_redactions` are
    # only meaningful beside the text they belong to, and the carrier that
    # rebuilds them carries that text.
    if not values:
        return []
    if record.get("type") == NARRATIVE_RECORD_TYPE and record.get("recovery_terminal") is True:
        # A delete ordered before the recovery carrier must also win for the narrative.
        gate = _existing_session_sql(org_id, graph_id, session_id)
    return [_narrative_upsert_statement(org_id, graph_id, session_id, values,
                                        resets, gate)]


# ════════════════════════════════════════════════════════════════════════════
# The journal-position record, and the replay driver
# ════════════════════════════════════════════════════════════════════════════


#: The EXACT statement that writes a journal position, and the EXACT arity it
#: binds — `(org_id, graph_id, seq, event_type, payload, ts)`. Module constants
#: rather than an inline literal because
#: :func:`_refuse_a_journal_collision` must be able to tell *the statement it
#: knows how to read* from *a statement that was reshaped*: it unpacks these
#: parameters POSITIONALLY, so a statement that gains one re-binds silently
#: (`journal_id` read as `seq`, `seq` as `event_type`) and every ABSORBED
#: position then errors instead of replaying (#12904 P1-3). `#12894` adds journal
#: identity to this key — on that commit the guard is DELETED; until then a
#: reshape must BAIL here rather than be mis-read.
_JOURNAL_POSITION_INSERT_SQL = (
    "INSERT INTO public.journal_event "
    "(org_id, graph_id, seq, event_type, payload, recorded_at) "
    "VALUES (%s, %s, %s, %s, %s, COALESCE(%s::timestamptz, now())) "
    "ON CONFLICT (org_id, graph_id, seq) DO NOTHING"
)

#: …and how many parameters `_JOURNAL_POSITION_INSERT_SQL` binds.
_JOURNAL_POSITION_PARAM_COUNT = 6


def journal_payload(
    record: Mapping[str, Any],
    *,
    org_id: str | None = None,
    graph_id: str | None = None,
) -> str:
    """The `jsonb` text of a journal row's payload — the ONE definition.

    Two paths write `public.journal_event`: the REPLAY path (:func:`_journal_row`,
    which numbers by enumeration) and the ALLOCATED path
    (:mod:`tortoise.record_allocator`, which numbers from the counter). If each
    built its own payload they could disagree about what a consumed position
    carries — which is exactly the divergence the allocator exists to remove —
    so both call this.

    `ENVELOPE_KEYS` are the keys `_emit_event` owns and the row stores as
    COLUMNS (`type`→`event_type`, `ts`→`recorded_at`) or not at all
    (`event_id`, `initiated_by`, `projection_version`, and `seq`, which IS the
    key). Their absence from the payload is why a JSONL line cannot be
    re-rendered from a row alone (round-1 finding M15) — stated here, in the
    one place that decides it, rather than left to be rediscovered.

    When `org_id`/`graph_id` are supplied and per-org encryption is enabled, the
    prose leaves (`content`, `quote`, `story_arc`) move under a deterministic
    `_enc` sub-envelope; structural keys stay clear so every SQL predicate and
    index on the payload is unchanged (#17515).
    """
    payload: Mapping[str, Any] = {
        k: v for k, v in record.items() if k not in ENVELOPE_KEYS
    }
    if org_id is not None and graph_id is not None:
        try:
            from tortoise.column_crypto import encrypt_journal_payload
        except ImportError:  # path-loaded drill without the package
            pass
        else:
            payload = encrypt_journal_payload(
                payload, org_id=org_id, graph_id=graph_id
            )
    return json.dumps(payload)


def _journal_capture(record: Mapping[str, Any]) -> Any:
    """Store offset-free Source timestamps in the same UTC frame as their identity."""
    from tortoise.source_identity import _is_source_delivery

    capture = record.get("ts")
    if isinstance(capture, str) and capture and _is_source_delivery(record):
        from datetime import datetime

        try:
            instant = datetime.fromisoformat(capture)
        except ValueError:
            return capture  # Leave invalid inputs to the journal's normal validation.
        if instant.tzinfo is None:
            # Preserve sub-microsecond digits for PostgreSQL's own rounding.
            return (instant.isoformat() if len(capture) <= 10 else capture) + "+00:00"
    return capture


def _journal_row(record: Mapping[str, Any], seq: int, org_id: str,
                 graph_id: str) -> Statement:
    """The record of WHAT the record consumed — `public.journal_event`.

    Keyed on `(org_id, graph_id, seq)`, which the schema calls *"the
    idempotency key: applying a position twice is a no-op"*. `ON CONFLICT DO
    NOTHING` because the table is append-only by TRIGGER: an update would be
    refused, and correctly so — a consumed position is not revisable.

    ⛔ THE STATEMENT IS UNCHANGED BY #9318, and that is deliberate. The guard
    that tells a REPLAY from a COLLISION reads the cursor's affected-row count
    and, only when it is zero, asks the database whether the surviving row's
    content OR CAPTURE TIME differs — a content difference with the same type and
    the same instant is drift and stays silent, UNLESS the two payloads name
    contradicting identities, which refuses (#9318's gate on that arm —
    :func:`_refuse_a_journal_collision`). Rewriting this INSERT
    (a `RETURNING`, a `DO UPDATE`, a probe in the `VALUES` list) would change the
    plan every replay, seam and PGlite caller materializes — and the `#9187`
    snapshot pin (`tests/test_record_writer_seam.py`) exists to notice exactly
    that. The verdict belongs beside the statement, not inside it.

    ⛔ THE `DO NOTHING` IS CORRECT **HERE** AND IS REMOVED ON THE ALLOCATED
    PATH, and the difference is not stylistic. This builder is the REPLAY path,
    whose contract is idempotence (`#5285`: replay twice and compare the tables),
    so re-offering a consumed position must be a no-op. The allocated path
    (`record_allocator.ALLOCATION_SQL`) has no such excuse: its number is issued
    exactly once, so a duplicate can only mean the counter is behind the table —
    and absorbing THAT would advance the counter, drop the caller's payload
    without an error, and leave the layer rows with no idempotency key
    (round-1 finding B5).
    """
    return Statement(
        _JOURNAL_POSITION_INSERT_SQL,
        (
            org_id, graph_id, seq, record.get("type"),
            journal_payload(record, org_id=org_id, graph_id=graph_id),
            _journal_capture(record),
        ),
    )


#: The ONE question that separates an idempotent REPLAY from a COLLISION (#9318).
#:
#: It is asked only when the position row was ABSORBED (`ON CONFLICT DO NOTHING`
#: affected no row), and it is asked of the DATABASE rather than of Python for
#: one reason: `payload` is `jsonb` and `recorded_at` is `timestamptz`, and
#: Postgres's own structural/instant equality is the only comparison that cannot
#: disagree with the stored row. A Python re-normalisation (a `json.dumps` on each
#: side, a numeric coercion, a key-order guess, an offset read as a difference) is
#: a second opinion about the same bytes, and its failure mode is the one a guard
#: like this may never have: a RE-APPLIED SAME POSITION reported as a collision.
#: ⛔ THAT RULE GOVERNS THE CONTENT AND CAPTURE COMPARISON — NOT THE IDENTITY
#: READ (#9318). `_identity_evidence` compares the two payloads in PYTHON, after
#: this query returns them, and that comparison DECIDES refuse-vs-silent for a
#: same-type/same-capture pair. It is not a re-normalisation of the equality
#: above and cannot produce that failure mode: a genuine replay never reaches it
#: (this query selects no row). Its four answers split by `_SILENT_IDENTITY_STATES`:
#: the three IN that tuple (`agrees`, `one_sided`, `none`) keep the drift arm, so
#: a pair whose identities cannot be compared is not turned into a collision by a
#: comparison that never happened; `disagrees` — and any state a later edit adds
#: — refuses, because silence here is an allow-list.
#: `IS DISTINCT FROM` (not `<>`) because the row's columns are `NOT NULL` but the
#: CAST parameters are not, so a NULL-vs-something comparison must still answer
#: "different" instead of "unknown" (PostgreSQL §9.2.2: `1 IS DISTINCT FROM
#: NULL` is true, not unknown).
#:
#: BIND ORDER, and it is deliberate that the two PROJECTED booleans come first:
#: `(event_type, ts)` for the projection, `(org_id, graph_id, seq)` for the
#: position, `(event_type, payload)` for the content, `(ts, ts)` for the capture
#: arm. The projection is what makes the drift split (#12904 P0-1) answerable:
#: `same_type`/`same_capture` are computed by Postgres, never by this module.
_JOURNAL_CONFLICT_CONTENT_SQL = (
    "SELECT event_type, payload, "
    "       (event_type IS NOT DISTINCT FROM %s::text) AS same_type, "
    "       (recorded_at IS NOT DISTINCT FROM %s::timestamptz) AS same_capture "
    "FROM public.journal_event "
    "WHERE org_id = %s AND graph_id = %s AND seq = %s "
    "AND (event_type IS DISTINCT FROM %s::text "
    "     OR payload IS DISTINCT FROM %s::jsonb "
    # ⛔ THE CAPTURE TIME (#12904 P0-2), and the GUARD is load-bearing.
    # `_journal_row` binds `COALESCE(%s::timestamptz, now())`, so a write with no
    # `ts` still stores a REAL `recorded_at` — an UNGUARDED arm therefore reports
    # every replay of a `ts`-less record as different (measured in a real
    # database: `now() IS DISTINCT FROM NULL::timestamptz` is TRUE). The
    # `IS NOT NULL` test is what makes the arm conditional on THIS write having a
    # capture time to compare, which is the false-red the review's P0-2 warned
    # about. This is the reachable #9318 shape it closes: two durable journals
    # ingesting one document, apart only in capture time, are now REFUSED
    # instead of silently absorbed.
    "     OR (%s::timestamptz IS NOT NULL "
    "         AND recorded_at IS DISTINCT FROM %s::timestamptz))"
)


def _affected_rows(cursor: Any) -> int | None:
    """The cursor's affected-row count for the statement it just ran, or None.

    ``None`` means *this cursor cannot answer*; every value but a positive
    ``0`` skips the collision check (#9318). It is not a hypothetical: the DB-free
    halves of this suite drive `replay()` through recording fakes, and a fake
    that never sets ``rowcount`` must keep behaving exactly as before — a guard
    that invented a refusal from an unreadable cursor would be a new source of
    false alarms on every lane that does not have a database.

    ``bool`` is excluded because it is an ``int`` subclass: a cursor reporting
    ``True`` means nothing about row counts, and reading it as ``1`` would let a
    boolean coincidence silence the guard.
    """
    rowcount = getattr(cursor, "rowcount", None)
    if isinstance(rowcount, int) and not isinstance(rowcount, bool):
        return rowcount
    return None


def _payload_digest(payload: Any) -> tuple[str, int]:
    """``(sha256:<12 hex>, payload bytes)`` of a payload's CANONICAL json.

    The collision message names its two PAYLOADS by this instead of quoting
    them: the record's own failure lines withhold content (`_CONTENT_COLUMNS`), and a
    payload can carry the tenant's own words. Canonical form is
    ``sort_keys``/compact so the SAME content hashes the same whichever side of
    the comparison it came from — which is what lets a reader see at a glance
    that the two digests differ because the PAYLOADS differ, not because one side
    was re-serialised. ⛔ They may be two records, or ONE record's payload before
    and after a derivation change: the digest says which bytes differed, never
    which cause, so do not read it as naming two records.

    Unparseable/unserialisable input still yields a digest string rather than
    raising: this function only ever runs on a collision path, and turning a
    diagnostic into an exception there would replace one silent failure with a
    confusing one.
    """
    if isinstance(payload, (bytes, bytearray)):
        raw = bytes(payload)
    elif isinstance(payload, str):
        raw = payload.encode("utf-8")
    else:
        raw = b""
    if isinstance(payload, (str, bytes, bytearray)):
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return f"sha256:unparseable-{len(raw)}B", len(raw)
    try:
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                          default=str)
    except (TypeError, ValueError):
        return f"sha256:unserialisable-{type(payload).__name__}", 0
    encoded = body.encode("utf-8")
    return ("sha256:" + hashlib.sha256(encoded).hexdigest()[:12], len(encoded))


#: The payload keys that COORDINATE a record, ids only — and a deliberate
#: SUBSET of `record_writer._RECORD_IDENTITY_KEYS` (which that module applies to
#: the record it already holds). ⛔ `name` is EXCLUDED here on purpose: a source's
#: `name` is its document title, which the record's own failure lines withhold as
#: content, and it is mutable so it cannot identify a record across a
#: re-derivation anyway. `event_id` is excluded because `ENVELOPE_KEYS` strips it
#: from the durable payload — a key that cannot appear on EITHER side of the
#: comparison is a key that can never answer.
#: `tests/test_9318_journal_collision.py` pins both properties (subset of the
#: writer's list, disjoint from `_CONTENT_COLUMNS`), so a future addition here
#: cannot quietly start printing a title.
#: ORDERED FINEST FIRST, and the order is load-bearing twice: it is the order
#: `_identity_pairs` emits, and `_identity_evidence` labels a disagreement with
#: the finest key that disagreed.
_IDENTITY_KEYS: tuple[str, ...] = (
    "eventId", "id", "node_key", "session_id",
)

#: Rank of each identity key, for choosing WHICH key a verdict is labelled with.
_IDENTITY_KEY_RANK: dict[str, int] = {
    key: rank for rank, key in enumerate(_IDENTITY_KEYS)
}


def _payload_object(payload: Any) -> Any:
    """`payload` as parsed JSON when it arrived as text, else unchanged."""
    if isinstance(payload, (str, bytes, bytearray)):
        try:
            return json.loads(payload.decode("utf-8")
                              if isinstance(payload, (bytes, bytearray))
                              else payload)
        except (UnicodeDecodeError, ValueError):
            return None
    return payload


def _identity_value(value: Any) -> Any:
    """The value if it can be an id, else ``None`` (#9318 reviews 3 and 4).

    An identity key is caller-settable, so its VALUE is caller data: a mapping or
    a list under `id` would be rendered into the failure line as its repr, which
    is how a document title reaches a log line the class docstring promises is
    content-free. `record_writer._record_identity` accepts a NON-EMPTY `str` for
    the same reason, and the empty string is admitted by neither: a blank
    defaulted field is not a coordinate, and counting it as one made two blanks
    "agree" (`same`, from no evidence) and a blank against a real id "disagree"
    (`different`, i.e. the collision claim from a re-derivation signature).
    `int` is admitted because a jsonb round-trip preserves numeric ids, and
    `bool` is excluded because it is an `int` subclass. Anything else is not an
    id, so it answers nothing rather than printing itself.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value if value else None
    return value if isinstance(value, int) else None


#: The payload sections whose contents are a record SNAPSHOT, and therefore the
#: only ones whose nested keys may be read as coordinates. It is exactly the
#: fold's own entity-snapshot table (`_ENTITY_MATCH_COLUMNS`), NOT every mapping
#: in the payload: `props` is a WITHHELD column, and a walk that visited it
#: printed tenant text (`props.id` → "Q3 pricing memo — confidential") onto a log
#: line this class promises is content-free (review cycle 4). A section added
#: here must be one the fold itself resolves a node from.
_IDENTITY_SECTIONS: frozenset[str] = frozenset(_ENTITY_MATCH_COLUMNS)


def _identity_pairs(payload: Any) -> list[tuple[str, str, str, Any]]:
    """``(key, scope, label, value)`` identity pairs the payload carries (#9318).

    TWO LEVELS, because the dominant shape is NESTED and a top-level-only read
    is blind to it: `PointAdded` carries its whole snapshot under `point`
    (`sdk._rec_point_id` reads `rec["point"]["id"]`, and `consistency.py`
    normalises `{"type": …, "point": {…}}` for exactly this reason). Reading the
    top level only would report "no identity" for every `PointAdded` — i.e.
    exactly where the re-derivation residual lives — while both payloads carry
    `point.id`. `record_writer._record_identity` walks the sub-dicts for the same
    reason, so this is the record's existing convention, not a new one.

    Each pair is ``(key, scope, label, value)``. ``scope`` is what makes pairs
    COMPARABLE — `""` for the top level, the section name for a snapshot — so the
    same key at two levels is not silently compared against itself in the wrong
    scope. ``label`` is what the failure line prints (`id` on the top level,
    `point.id` when nested), so an operator can see WHERE the identity came from.
    Values that cannot be an id (:func:`_identity_value`) are omitted entirely.
    """
    obj = _payload_object(payload)
    if not isinstance(obj, Mapping):
        return []
    pairs: list[tuple[str, str, str, Any]] = []
    for key in _IDENTITY_KEYS:
        value = _identity_value(obj.get(key))
        if value is not None:
            pairs.append((key, "", key, value))
    for section, inner in obj.items():
        if section not in _IDENTITY_SECTIONS or not isinstance(inner, Mapping):
            continue
        for key in _IDENTITY_KEYS:
            value = _identity_value(inner.get(key))
            if value is not None:
                pairs.append((key, section, f"{section}.{key}", value))
    return pairs


#: The ONLY `_identity_evidence` states the drift arm may read as drift
#: (#9318). A tuple rather than a `!= "disagrees"` test on purpose: this guard's
#: polarity is "silence is EARNED, never defaulted", so a state nobody enumerated
#: must REFUSE rather than be absorbed by a comparison that happens to read false.
_SILENT_IDENTITY_STATES: tuple[str, ...] = ("agrees", "one_sided", "none")


def _identity_evidence(attempted: Any, stored: Any) -> tuple[str, str | None]:
    """``(state, detail)`` — a MECHANICAL reading of two payloads (#9318).

    This function is deliberately incapable of naming a cause, and that is the
    fix for a class of review findings rather than one finding (PR #12904 cycles
    1-4). Three earlier cuts returned a VERDICT — "the SAME record", "two
    DIFFERENT records", "two records about one node" — and each was falsified,
    because the durable payload carries no record id: `event_id` is stripped by
    `ENVELOPE_KEYS`, there is no journal column (`#12894`), and `id`/`node_key`/
    `session_id` are coordinates a record shares with its neighbours. No reading
    of coordinates identifies a record, so any sentence that claims one is
    unsupportable whichever way it is phrased.

    So the states are FACTS about the payload pair, and the caller's message
    names both possible causes unconditionally. ⛔ ONE of them ALSO decides:
    `disagrees` is the gate `_refuse_a_journal_collision` puts on its drift arm
    (#9318) — a pair whose payloads CONTRADICT cannot be the drift shape (one
    record, re-derived, its own identities intact), so it refuses instead of
    absorbing. That is a use of the FACT, not a verdict from it: the refusal's
    message still names both causes, because `disagrees` alone cannot tell a
    second journal from a record this tree re-keyed:

    * ``agrees`` — every identity both payloads carry agrees. A shared node id,
      i.e. the same node seen twice; whether that is one record re-derived or two
      records about one node is EXACTLY what cannot be decided here;
    * ``disagrees`` — a shared identity differs. Two different coordinates, so a
      different record or the same record re-keyed since; again undecidable;
    * ``one_sided`` — only one payload carries an identity, which is what a field
      added (or removed) by a derivation change looks like;
    * ``none`` — nothing comparable, said rather than guessed.

    Pairing is LIKE WITH LIKE: a key is compared within a scope first (`""` =
    top level, else the snapshot section), and across scopes only when each side
    carries exactly one pair for it — otherwise a payload naming `id` both at the
    top level and inside a snapshot would compare the wrong two values and print
    a counterpart it never compared. All shared pairs are evaluated, so an
    agreeing coarse key cannot suppress a disagreeing finer one.

    Values are BOUNDED (`_ATTRIBUTION_VALUE_LIMIT`): an `id` is caller-chosen
    (`add_object(..., id=…)`, a Source addressed by its URL lookup), and this
    detail lands on the same log line whose `_record_identity` half bounds the
    same datum.
    """
    ours, theirs = _identity_pairs(attempted), _identity_pairs(stored)
    if not ours and not theirs:
        return "none", None
    if ours and not theirs:
        _key, _scope, label, value = ours[0]
        return "one_sided", (
            f"only this write names {label}="
            f"{_bounded(str(value), _ATTRIBUTION_VALUE_LIMIT)}")
    if theirs and not ours:
        _key, _scope, label, value = theirs[0]
        return "one_sided", (
            f"only the surviving row names {label}="
            f"{_bounded(str(value), _ATTRIBUTION_VALUE_LIMIT)}")

    shared: list[tuple[str, str, Any, Any]] = []
    for key, scope, label, value in ours:
        same_scope = [candidate for candidate in theirs
                      if candidate[0] == key and candidate[1] == scope]
        if same_scope:
            candidates = same_scope
        else:
            our_count = sum(1 for pair in ours if pair[0] == key)
            their_count = sum(1 for pair in theirs if pair[0] == key)
            if our_count != 1 or their_count != 1:
                continue
            candidates = [candidate for candidate in theirs
                          if candidate[0] == key]
        for candidate in candidates:
            shared.append((key, label, value, candidate[3]))
    if not shared:
        return "none", None

    def _rank(entry: tuple[str, str, Any, Any]) -> int:
        return _IDENTITY_KEY_RANK.get(entry[0], len(_IDENTITY_KEYS))

    disagreements = [entry for entry in shared
                     if entry[2] != entry[3] or type(entry[2]) is not type(entry[3])]
    if disagreements:
        _key, label, value, other = min(disagreements, key=_rank)
        return "disagrees", (
            f"{label}: {_bounded(str(value), _ATTRIBUTION_VALUE_LIMIT)} vs "
            f"{_bounded(str(other), _ATTRIBUTION_VALUE_LIMIT)}")
    _key, label, value, _other = min(shared, key=_rank)
    return "agrees", f"{label}={_bounded(str(value), _ATTRIBUTION_VALUE_LIMIT)}"


def _refuse_a_journal_collision(cursor: Any, statement: Statement, index: int,
                                total: int) -> None:
    """Fail LOUDLY when an absorbed position holds a record this write does not CONTINUE (#9318).

    THE ONE CALL SITE is :func:`replay`'s statement loop, which every
    journal-position insert already passes through — the live door, a full
    replay, the reconciler, the backfill tools. Putting the verdict anywhere
    else (a caller, a second chokepoint) is how two writers come to disagree
    about what the record holds.

    FOUR OUTCOMES, and the distinction is the whole point of the change:

    * the INSERT affected a row ⇒ nothing to decide, return;
    * the conflict query returns NO row ⇒ nothing it compares differs (same type
      and payload, plus the same capture WHEN this write carries a `ts`; a
      `ts`-less write's capture disjunct is inert, so its instant went
      unexamined) ⇒ a genuine REPLAY. Return in SILENCE — no
      exception, no counter, no log line. The schema's *"applying a position
      twice is a no-op"* is preserved exactly. ⚠️ A content match at a DIFFERENT
      capture does NOT reach this arm: the `recorded_at` arm selects it and it is
      REFUSED (#12904 P0-2), which is the shape #9318 names;
    * it affected none, the `event_type` matches, `recorded_at` matches, and the
      identity reading is IN `_SILENT_IDENTITY_STATES` (`agrees` / `one_sided` /
      `none` — an allow-list, never "not `disagrees`") ⇒ READ AS DERIVATION
      DRIFT: the same record re-derived since that row was written. Also SILENT
      (#12904 P0-1) — refusing it made every position written before a
      payload-derivation change un-replayable, which inverts the rule this guard
      protects. ⚠️ This arm is a READING on two equal coordinates, GATED on
      `_identity_evidence` (#9318): where the identities DISAGREE it is not a
      re-derivation and the pair falls through to the refusal below;
    * anything else ⇒ a COLLISION. Raise :class:`JournalPositionCollision`.

    ⛔ SILENCE IS EARNED. It is returned on ONE piece of POSITIVE evidence that
    the position holds THIS record — the conflict query returning NO row:
    identical type AND payload, which for a `ts`-bearing write is also an
    identical capture, while a `ts`-less write's capture disjunct is INERT and the
    instant went unexamined — and on ONE GATED READING: identical type AND
    capture, which is the drift reading and
    NOT evidence of identity (an equal `recorded_at` says only that two writes
    named one instant), taken only where the identity evidence does not
    contradict (`agrees`/`one_sided`/`none`). A difference this function cannot
    attribute to drift (a `ts`-less write has no capture time to compare, or a
    payload pair whose identities DISAGREE) is refused, because defaulting to
    silence is exactly the silent absorption #9318 exists to end. A cursor that
    cannot report ``rowcount``, or a conflict query that returns no row, still
    returns silently: the guard may only fire on evidence it can read.

    ⛔ BAIL, DO NOT GUESS, WHEN THE STATEMENT IS RESHAPED (#12904 P1-3). The
    parameters below are read POSITIONALLY. `#12894` puts journal identity in
    this key, which changes the statement and its arity; unpacking it anyway
    would re-bind silently and then fail on `%s::jsonb` for EVERY absorbed
    position, i.e. turn the replay this guard protects into an error. So a
    statement that is not `_JOURNAL_POSITION_INSERT_SQL`, or that does not bind
    `_JOURNAL_POSITION_PARAM_COUNT` parameters, raises BEFORE the unpacking, with
    the remedy named. **Delete this guard with the key change; leaving it in
    place converts legitimate old-journal replays into refusals.**

    ⚠️ THE LAYER ROWS ARE NOT PREVENTED, THEY ARE DISCARDED (#12904 P2-8).
    `replay_plan` emits a record's `mutations_for` statements BEFORE its position
    row, so by the time this refusal fires they have already executed — in a
    transaction the caller never commits (`record_writer` rolls the borrow back).
    The committed state is correct, which is what the acceptance legs assert; the
    ordering is named here so a reader does not conclude that this guard stops
    the layer statements, and so a future caller that writes its own transaction
    knows it must roll back rather than commit on this exception.

    ⛔ THE READ IS TENANT-SCOPED. The conflict query runs after
    :func:`scope_connection` set the tenant GUC on this same connection, so RLS
    returns only this tenant's rows — a position occupied by ANOTHER tenant is
    not visible here, and could not collide anyway (it is part of the key).
    """
    if _affected_rows(cursor) != 0:
        return
    # ⛔ THE SHAPE BAIL (#12904 P1-3) — BEFORE any unpacking, because the
    # unpacking is what would go wrong silently.
    if (statement.sql != _JOURNAL_POSITION_INSERT_SQL
            or len(statement.params) != _JOURNAL_POSITION_PARAM_COUNT):
        raise RecordStatementError(_failure_line(
            _statement_attribution(statement, index, total),
            # ⚠️ BUDGETED: `_failure_line` bounds this half at
            # `_ATTRIBUTION_EXC_LIMIT` (200 chars), so the REMEDY has to survive
            # the cut — a bail that says "reshaped" and is then truncated is a
            # driver-shaped failure to the next reader, which is the failure
            # this bail exists to prevent.
            "the journal position statement was RESHAPED ("
            + ("the SQL moved, "
               if statement.sql != _JOURNAL_POSITION_INSERT_SQL else "")
            + str(len(statement.params)) + " binds, expected "
            + str(_JOURNAL_POSITION_PARAM_COUNT)
            + "), so this guard cannot read its positional binds — DELETE it "
            "with the key change (#12894), or it refuses every replay",
        ))
    # ⚠️ THIS PAIRING IS `_JOURNAL_POSITION_INSERT_SQL`'s PARAMETER ORDER, and it
    # is pinned by `tests/test_9318_journal_collision.py` for exactly that
    # reason: a reorder would make this SELECT name a position that does not
    # exist, which is a silent MISS — the one failure mode a guard may not have
    # unobserved. The bail above is what makes a RESHAPE a refusal rather than a
    # mis-read.
    org_id, graph_id, seq, event_type, payload, ts = statement.params
    try:
        cursor.execute(_JOURNAL_CONFLICT_CONTENT_SQL,
                       (event_type, ts, org_id, graph_id, seq, event_type,
                        payload, ts, ts))
        stored = cursor.fetchone()
    except Exception as exc:
        # Attributed like any other plan statement: a failure to ASK is a
        # failure to know, and it must name the position it could not check
        # rather than escaping as a bare driver error.
        raise RecordStatementError(
            _failure_line(
                _statement_attribution(statement, index, total),
                _driver_fault(exc),
            )
        ) from exc
    if stored is None:
        return
    if isinstance(stored, Mapping):
        stored_type, stored_payload = stored["event_type"], stored["payload"]
        same_type, same_capture = stored["same_type"], stored["same_capture"]
    else:
        stored_type, stored_payload = stored[0], stored[1]
        same_type, same_capture = stored[2], stored[3]
    # ⛔ THE IDENTITY READING COMES FIRST (#9318), because the drift arm below
    # needs it and used to run WITHOUT it. See the gate on that arm.
    identity_state, identity_detail = _identity_evidence(payload, stored_payload)
    # ⛔ DRIFT IS NOT A COLLISION (#12904 P0-1). Same record type AND the same
    # capture instant, only the payload differs ⇒ this is READ as the same
    # record, whose derivation moved since that row was written. Silent: the
    # position is already consumed and the row keeps the first derivation's
    # content, while the LAYER rows this write re-derives do land (the guard
    # returns without raising, so the write commits) — that is the repair
    # story (`replay` heals the record), and it must not be version-pinned to the
    # tree that wrote it.
    # ⛔ BUT THE READING IS A COORDINATE MATCH, NOT IDENTITY EVIDENCE — and it is
    # therefore GATED ON THE IDENTITY (#9318, the option B RECOMMENDED on that
    # issue — the recommendation is the one this lane took, and the issue carries
    # no ruling beyond it). Identical `recorded_at` says only that two writes named the same
    # instant, and `ts` is a per-record value the EMISSION path supplies
    # (`_journal_row` binds `record.get("ts")`; `_emit_event` accepts a
    # `recorded_ts`, minting `now_iso()` only when none is given), so nothing
    # ties an instant to a record's identity: two independent mints on one
    # microsecond, or a caller handing ONE clock reading to several records, both
    # land here with different content. ⚠️ NOT "two corpus roots mining one
    # document carry its frontmatter date as `ts`": a document's date rides the
    # PAYLOAD (`createdAt`, caller-owned) and is in NEITHER envelope set — so it
    # SURVIVES `journal_payload`'s `ENVELOPE_KEYS` filter instead of becoming a
    # `ts` — while the envelope `ts` is a clock mint on every producer. Where the two payloads
    # name DIFFERENT identities (`disagrees`) the drift reading is no longer
    # available: the identities this record would write are not the identities
    # the row holds, so either a second record claimed the position or this tree
    # RE-KEYED this one — and in both stories the LAYER rows would be committed
    # under a position row that names different identities. That is exactly the
    # silent mis-index #9318 exists to
    # stop. So `disagrees` FALLS THROUGH to the refusal below.
    # ⚠️ THE OTHER THREE STATES KEEP THE DRIFT ARM, deliberately: `agrees` is the
    # common re-derivation (same node id, moved payload); `one_sided` is a
    # derivation that ADDED or DROPPED an identity field (one side carries one,
    # so a comparison exists on that side only), and `none` is a pair with no
    # COMMON comparable identity at all — refusing those
    # would make every pre-derivation-change position un-replayable, which is
    # #12904 P0-1 over again. A CONTRADICTION refuses — and so does any state
    # this gate does not recognise (below), because silence is EARNED here.
    # ⚠️ `ts is not None` is written out even though a NULL bind can never read as
    # `same_capture` (`recorded_at` is NOT NULL, so `IS NOT DISTINCT FROM NULL`
    # is false): the two facts live in different places, and a reader must not
    # have to infer the second to trust the first.
    # ⛔ AN ALLOW-LIST, not `identity_state != "disagrees"` (#9318 review round
    # 9). A deny-list grants silence to any fifth state a later edit adds, to a
    # spelling drift, and to a `None` — the fail-open default the class forbids.
    # `_SILENT_IDENTITY_STATES` is the whole silent set, named.
    if (same_type and same_capture and ts is not None
            and identity_state in _SILENT_IDENTITY_STATES):
        return
    if ts is None:
        capture_state = "unknown"
    elif same_capture:
        capture_state = "matches"
    else:
        capture_state = "differs"
    digest, size = _payload_digest(payload)
    stored_digest, stored_size = _payload_digest(stored_payload)
    raise JournalPositionCollision(
        org_id=org_id, graph_id=graph_id, seq=seq,
        event_type=event_type, payload_digest=digest, payload_bytes=size,
        stored_event_type=stored_type, stored_payload_digest=stored_digest,
        stored_payload_bytes=stored_size,
        identity_state=identity_state, identity_detail=identity_detail,
        capture_state=capture_state,
    )


# ── the ordinal ALLOCATOR's statement (#12894) ──────────────────────────────
#
# ⛔ IT LIVES HERE, WITH EVERY OTHER PLAN STATEMENT, AND FOR A SECOND REASON: this
# module is loaded BY FILE PATH by `supabase/tests/pglite/validate.mjs`, which
# registers it as a package-less module — so any relative import inside
# `replay_plan` raises `ImportError` and breaks the schema drill. MEASURED: the
# first version of this change imported `tortoise.record_allocator` there and the
# PGlite drill died at `#7969 record projection`. The operator flows (seed, mode
# transitions, isolation guard, counters) live in `record_allocator`; the SQL and
# its builder live here, and `replay(allocate=True)` imports the allocator only on
# that arm.

#: The table holding one row per graph: the LAST position the record allocated
#: (the name itself is defined near TENANT_GUC so the combined prologue can
#: reference it before this section).

#: The allocator's states (`record_allocator` re-exports these).
MODE_SEEDED = "seeded"
MODE_ACTIVE = "active"
MODE_HALTED = "halted"

#: The graph's ISSUED position, or no row — and ⛔ THE SAME STATEMENT AS
#: `record_allocator.READ_SQL`, not a second spelling of it (an equality pin in
#: `tests/test_12894_record_cursor.py` holds the two together, for the reason
#: `test_the_allocation_sql_has_one_definition` holds the allocation's copies).
#:
#: ONE statement, read after :func:`scope_connection` set the tenant GUC, so
#: `record_cursor`'s RLS policy scopes it to the tenant this replay is about (a
#: counter row another tenant holds is not visible, and could not be this
#: graph's anyway — the pair is the key). It is ONE round trip on the live
#: write path, which is why there is no `to_regclass` pre-probe in front of it:
#: the derived door pays this on every record write (`#9558` is the cost
#: register), and the counter table is a precondition this tree already assumes
#: — `record_allocator.read_cursor` reads it with the same unguarded SELECT.
CURSOR_PRESENCE_SQL = (
    f"SELECT seq, mode FROM public.{RECORD_CURSOR_TABLE} "
    "WHERE org_id = %s AND graph_id = %s"
)

#: The allocation, and the batch's payloads, in ONE statement.
#:
#: ⛔ `unnest(...) WITH ORDINALITY`, NOT `generate_series`: a series joined to a
#: payload list emits THE SAME payload N times (round-2 finding). The ordinal is
#: what pairs row i of the payload arrays with position `base + i`.
#:
#: ⛔ NO `ON CONFLICT … DO NOTHING` on this insert. The allocated number is unique
#: by construction, so a duplicate is a DEFECT; absorbing it would advance the
#: counter, suppress the insert without an error, and drop the caller's payload
#: permanently (round-1 B5). A `23505` fails the transaction and the increment
#: rolls back with it. (The REPLAY path keeps its `DO NOTHING` — see
#: `_journal_row` — because a replay's contract is idempotence.)
#:
#: LOCK ORDER: this statement is appended LAST in a plan, after every layer
#: mutation, so the counter's row lock is the last CONTENDED lock taken. The
#: `journal_event` positions it then writes are not contended — each writer holds
#: its own freshly issued `seq`.
#:
#: ⛔ `%s` PLACEHOLDERS ONLY. `to_dollar_placeholders` renumbers by splitting on
#: `%s`, so a literal `$n` in the text would shift it.
ALLOCATION_SQL = """WITH payloads AS (
    SELECT p.event_type  AS event_type,
           p.payload     AS payload,
           p.recorded_at AS recorded_at,
           p.ord         AS ord
      FROM unnest(%s::text[], %s::jsonb[], %s::timestamptz[])
           WITH ORDINALITY AS p(event_type, payload, recorded_at, ord)
), allocated AS (
    UPDATE public.record_cursor
       SET seq = seq + %s::bigint,
           updated_at = now()
     WHERE org_id = %s AND graph_id = %s
       AND mode = 'active'
    RETURNING seq - %s::bigint AS base
)
INSERT INTO public.journal_event
       (org_id, graph_id, seq, event_type, payload, recorded_at)
SELECT %s, %s, allocated.base + payloads.ord, payloads.event_type,
       payloads.payload, COALESCE(payloads.recorded_at, now())
  FROM payloads CROSS JOIN allocated
 ORDER BY payloads.ord
RETURNING seq"""

#: How an executor finds the allocation statement inside a plan without a second
#: copy of its text. The constant IS the statement's first characters (a leading
#: newline in the literal silently made `startswith` false once, so the allocation
#: ran and its numbers were thrown away — measured before this shape).
ALLOCATION_STATEMENT_PREFIX = "WITH payloads AS"


def allocation_statement(*, org_id: str, graph_id: str,
                         records: Sequence[Mapping[str, Any]]) -> Statement:
    """The ONE statement that allocates `len(records)` positions and inserts the
    rows carrying them, in plan order.

    The payloads come from :func:`journal_payload` — the SAME function
    :func:`_journal_row` uses — so the allocated path and the replay path cannot
    disagree about what a journal row contains.
    """
    if not records:
        raise RecordProjectionError(
            "an allocation needs at least one record — an empty batch has no "
            "position to allocate and must not move the counter")
    event_types = [record.get("type") for record in records]
    payloads = [
        journal_payload(record, org_id=org_id, graph_id=graph_id)
        for record in records
    ]
    recorded_at = [_journal_capture(record) for record in records]
    n = len(records)
    return Statement(
        ALLOCATION_SQL,
        (event_types, payloads, recorded_at, n, org_id, graph_id, n,
         org_id, graph_id),
    )


@dataclass
class ReplayReport:
    """What a replay consumed. A report, never a substitute for the failure.

    `first_seq`/`last_seq` are the positions this call ALLOCATED, and are `0`
    for a replay that did not allocate (every caller before #12894, and every
    `position=False` replay). They exist because the allocated number must
    reach :class:`tortoise.record_writer.RecordWrite.last_seq` and the byte
    meter: before this, both were derived from the CALLER's `first_seq`, so a
    number the allocator produced could never reach them.
    """

    events: int = 0
    statements: int = 0
    no_effects: list[str] = field(default_factory=list)
    first_seq: int = 0
    last_seq: int = 0
    # The writer still holds the turn locks while measuring the journal.
    _turn_recovery_deadline: float | None = field(default=None, repr=False, compare=False)

    def __str__(self) -> str:  # pragma: no cover - cosmetic
        return (f"replayed {self.events} journal records → {self.statements} "
                f"record mutations ({len(self.no_effects)} declared no-op)")


_ROLE_POSTURE_MISSING = object()


#: Sentinel telling the prologue decoder that the combined row carried the
#: tenant but NOT the role posture — every unit-test DB-API double whose
#: `fetchone` returns the historical one-column `(tenant,)` row for an
#: unfamiliar statement. The caller completes the scope through the legacy
#: single-statement verify, so the doubles keep exercising the same
#: statements (`TENANT_SCOPE_SQL`, `CURSOR_PRESENCE_SQL`) they always did.
_POSTURE_NEEDS_LEGACY = object()


def _decode_scope_row(row: Any, *, warm: bool, with_cursor: bool = True
                      ) -> tuple[Any, Any, bool, Any] | None:
    """Decode the combined prologue row, or ``None`` to use the legacy verify.

    Returns ``(tenant, bypassing, cursor_checked, cursor_row)``. The COLD
    combined statement selects ``tenant, bypassing, cursor_seq, cursor_mode``;
    the WARM one selects ``tenant, cursor_seq, cursor_mode`` (the cached posture
    is supplied by the caller as ``_POSTURE_NEEDS_LEGACY``). ``cursor_checked``
    is True only when this row really carried the cursor columns — the legacy
    single-statement doubles return 1 or 2 columns and must fall through to
    the separate probe so every existing `#9190` cursor test still sees it.

    When ``with_cursor`` is False the statement was the scope-only prologue
    (no `record_cursor` join), so the row carries no cursor columns and
    ``cursor_checked`` is always False; the warm form selects only ``tenant``
    and the cold form selects ``tenant, bypassing``.
    """
    if row is None:
        return None
    try:
        if len(row) == 0:
            return None
    except TypeError:
        return None
    if isinstance(row, Mapping):
        tenant = row.get("tenant")
        if not with_cursor:
            if "bypassing" in row and isinstance(row.get("bypassing"), bool):
                return tenant, row["bypassing"], False, None
            if warm:
                return tenant, _POSTURE_NEEDS_LEGACY, False, None
            return None
        if "cursor_seq" in row or "cursor_mode" in row:
            bypassing = row.get("bypassing", _POSTURE_NEEDS_LEGACY)
            seq = row.get("cursor_seq")
            cursor_row = ((seq, row.get("cursor_mode"))
                          if seq is not None else None)
            return tenant, bypassing, True, cursor_row
        if "bypassing" in row and isinstance(row.get("bypassing"), bool):
            # A pre-#14524 scope row (tenant + bool posture, no cursor columns):
            # usable as-is; the presence probe still runs separately.
            return tenant, row["bypassing"], False, None
        return None
    values = list(row)
    if not with_cursor:
        if warm:
            return (values[0], _POSTURE_NEEDS_LEGACY, False, None)
        if len(values) >= 2 and isinstance(values[1], bool):
            return values[0], values[1], False, None
        return None
    if warm:
        if len(values) >= 3:
            seq = values[1]
            cursor_row = ((seq, values[2]) if seq is not None else None)
            return values[0], _POSTURE_NEEDS_LEGACY, True, cursor_row
        return None
    if len(values) >= 4:
        seq = values[2]
        cursor_row = ((seq, values[3]) if seq is not None else None)
        return values[0], values[1], True, cursor_row
    if len(values) == 2 and isinstance(values[1], bool):
        return values[0], values[1], False, None
    return None


def _apply_tenant_scope(cursor: Any, org_id: str, *, conn: Any = None,
                        graph_id: str | None = None) -> dict[str, Any]:
    """Set the tenant GUC transaction-locally, then VERIFY the whole scope.

    Two properties, one place, because a caller that had to remember either
    would eventually remember only one:

    - the connection IS scoped to ``org_id`` — the read-back (#9600 review
      cycle 1): a ``set_config(..., true)`` on an autocommit connection, a
      renamed GUC, or a pooler that dropped the context sets nothing, and on an
      `UPDATE`/`DELETE`-only plan that is a silent zero-row success;
    - the connection's ROLE cannot bypass the policies that read it (#9600
      review cycle 2): a bypassing DSN satisfies every other check and
      evaluated no tenancy predicate at all.

    Returns ``{tenant, bypassing, cursor_checked, cursor_row}``. On a REAL
    driver connection whose non-bypassing role posture was verified before, the
    role posture query is skipped (Fix 5.1) — but the GUC is STILL set and read
    back on every transaction, so an autocommit/pooler-dropped setting is
    refused exactly as before.

    ⛔ ONE ROUND TRIP ON PSYCOPG2 (#14524, #18007). On a connection positively
    identified as psycopg2 by inheritance (an application `connection_factory`
    subclass included), the set_config, the GUC read-back + role posture, and
    (when ``graph_id`` is given) the `record_cursor` presence row travel as two
    statements in ONE simple-query message: `set_config` first, the verifying
    SELECT second. The read-back is still a SEPARATE statement the server
    executes after the set, so the "the setting took effect" fact stays a
    server check; only the extra network round trip is removed. Every other
    driver — psycopg3's extended protocol, PGlite's single-statement RPC, any
    unknown driver — keeps the pre-#14524 two-statement prologue. Autocommit is
    refused up front because a multi-statement simple query runs in one implicit
    transaction, which would make that read-back pass while the next statement
    saw the GUC discarded.

    Raises :class:`RecordProjectionError` on either, BEFORE a single plan
    statement — or, on the read path, a single row — is touched. A failure here
    is a misconfiguration to refuse, not a degraded mode to continue in.
    """
    raw = _raw_connection(conn) if conn is not None else None
    cacheable = raw is not None and _posture_cache_eligible(raw)
    # ⛔ REFUSE AUTOCOMMIT ON THE SAME PREDICATE THAT CHOOSES THE PROLOGUE
    # (#18007, #18008). A real driver (inheritance check, so application
    # subclasses are caught) OR any handle that declares the combined
    # multi-statement capability would get a read-back that runs in ONE implicit
    # transaction — passing there while the next plan statement saw the GUC
    # discarded — and the legacy two-statement path would only discover the
    # loss after the first statement. Refuse the flag up front.
    if (raw is not None and bool(getattr(raw, "autocommit", False))
            and (_is_real_driver_connection(raw)
                 or _supports_combined_prologue(raw))):
        raise RecordProjectionError(
            f"the tenant GUC {TENANT_GUC!r} cannot be installed: this connection "
            "is in AUTOCOMMIT mode, where a transaction-local set_config is "
            "discarded when its statement ends, so the plan would run unscoped "
            "and an UPDATE/DELETE gated only by RLS USING would affect ZERO "
            "rows without raising. Refusing before any statement (#9600 review "
            "cycle 1, #14524)")
    cached: Any = _ROLE_POSTURE_MISSING
    if cacheable:
        with _ROLE_POSTURE_CACHE_LOCK:
            cached = _ROLE_POSTURE_CACHE.get(raw, _ROLE_POSTURE_MISSING)
    warm = cached is not _ROLE_POSTURE_MISSING
    with_cursor = graph_id is not None
    legacy_verify_ran = False
    if not _supports_combined_prologue(raw):
        # ⛔ POSITIVE CAPABILITY/INHERITANCE CHECK ONLY (#18007, #18008). An
        # explicit declaration wins; otherwise only a connection positively
        # identified as psycopg2 by inheritance takes the combined prologue.
        # Every other handle keeps the pre-#14524 two-statement prologue:
        # psycopg3 (and its application subclasses) uses the extended
        # protocol, which rejects multi-statement + binds;
        # `_PGliteRecordConnection` declares single-statement semantics; and
        # any unknown / non-psycopg2 driver executes one parameterized
        # statement per call. The separate verify still catches a lost GUC on
        # every such driver.
        cursor.execute(_TENANT_SET_SQL, (org_id,))
        if warm:
            cursor.execute(TENANT_SCOPE_VERIFY_SQL)
        else:
            cursor.execute(TENANT_SCOPE_SQL, (list(THE_RECORD_TABLES),))
        row = cursor.fetchone()
        legacy_verify_ran = True
        decoded = None
    else:
        if with_cursor:
            prologue_sql = TENANT_GUC_WARM_SQL if warm else TENANT_GUC_SQL
            prologue_params: tuple[Any, ...] = (org_id, graph_id)
        else:
            prologue_sql = (TENANT_GUC_SCOPE_WARM_SQL if warm
                            else TENANT_GUC_SCOPE_SQL)
            prologue_params = (org_id,)
        try:
            cursor.execute(prologue_sql, prologue_params)
        except Exception as exc:
            if (getattr(exc, "pgcode", None) == "42P01"
                    and RECORD_CURSOR_TABLE in str(exc)):
                raise RecordProjectionError(
                    f"the record scope could not be read: public.{RECORD_CURSOR_TABLE} "
                    f"is missing for org_id={org_id!r} graph_id={graph_id!r} "
                    f"({_driver_fault(exc)}). Apply the ordinal-allocator migration "
                    "(20261116000001_record_cursor_allocator.sql) to this database "
                    "(#9190, #14524)"
                ) from exc
            raise
        row = cursor.fetchone()
        decoded = _decode_scope_row(row, warm=warm, with_cursor=with_cursor)
    cursor_checked = False
    cursor_row: Any = None
    if decoded is None:
        # Legacy / test-double shape: complete the scope through the shipped
        # single-statement verify so the same statements and refusals hold.
        if warm:
            if not legacy_verify_ran:
                cursor.execute(TENANT_SCOPE_VERIFY_SQL)
                row = cursor.fetchone()
            if not row:
                raise RecordProjectionError(
                    "the record's scope could not be verified — the read-back returned "
                    "no row, so the tenant GUC could not be read. Refusing rather "
                    "than assuming the connection is scoped (RLS is the record's "
                    "tenancy boundary, R6 / epic #7879, #9600 review cycle 1)")
            if isinstance(row, Mapping):
                applied = row.get("tenant")
            else:
                applied = row[0] if len(row) > 0 else None
            bypassing = cached
        else:
            if not legacy_verify_ran:
                cursor.execute(TENANT_SCOPE_SQL, (list(THE_RECORD_TABLES),))
                row = cursor.fetchone()
            if not row:
                raise RecordProjectionError(
                    "the record's scope could not be verified — the read-back returned "
                    "no row, so neither the tenant GUC nor the connecting role's "
                    "posture could be read. An unverifiable role is not a verified "
                    "one: refusing rather than assuming the connection is "
                    "non-bypassing (RLS is the record's tenancy boundary, R6 / epic "
                    "#7879, and #9600 review cycle 2)")
            # The row is positional on a plain cursor and mapping-shaped on a
            # `RealDict` one — `read_record_view` advertises both shapes (its
            # `_rows()` handles `Mapping`), so unpacking this by index alone
            # would raise `KeyError: 0` on the read door before its first SELECT.
            # Both columns are aliased (`tenant`, `bypassing`) so the mapping
            # form is readable.
            if isinstance(row, Mapping):
                applied, bypassing = row["tenant"], row["bypassing"]
            else:
                applied = row[0]
                bypassing = row[1] if len(row) > 1 else None
    else:
        applied, bypassing, cursor_checked, cursor_row = decoded
        if bypassing is _POSTURE_NEEDS_LEGACY:
            bypassing = cached if warm else None
    if bypassing is False and cacheable and not warm:
        with _ROLE_POSTURE_CACHE_LOCK:
            _ROLE_POSTURE_CACHE[raw] = False
    if str(applied) != str(org_id):
        raise RecordProjectionError(
            f"the tenant GUC {TENANT_GUC!r} is {applied!r} after setting it to "
            f"{org_id!r} — refusing to apply the plan unscoped. A "
            "transaction-local set does nothing on a connection in autocommit "
            "mode, and an UPDATE/DELETE gated only by RLS USING would then "
            "affect ZERO rows without raising (#9600 review cycle 1)")
    if bypassing is None:
        raise RecordProjectionError(
            "the connecting role's posture could not be read (no pg_roles row "
            "for current_user) — refusing rather than assuming it is "
            "non-bypassing. RLS is the record's tenancy boundary (R6, epic "
            "#7879), and an unverifiable role is not a verified one (#9600 "
            "review cycle 2)")
    if bypassing is not False:
        raise RecordProjectionError(
            "the record's connection runs as a role that BYPASSES RLS — "
            "superuser, BYPASSRLS, a member of such a role, or the owner of a "
            "record table. RLS is this record's tenancy boundary (R6, epic "
            "#7879), so every read and write on that connection would cross "
            "tenants with the policies never evaluated. Arm "
            "TORTOISE_RECORD_DSN with tortoise_record_app "
            '(docs/infra-runbook.md -> "The record\'s connecting role"); '
            "refusing rather than applying a replay that cannot be scoped "
            "(#9600 review cycle 2)")
    return {"tenant": applied, "bypassing": bypassing,
            "cursor_checked": cursor_checked, "cursor_row": cursor_row}


def _scoped_cursor(conn: Any, org_id: str, *,
                   graph_id: str | None = None) -> tuple[Any, dict[str, Any]]:
    """The scoped cursor plus the scope facts (for the in-round-trip probe)."""
    cursor = conn.cursor()
    info = _apply_tenant_scope(cursor, org_id, conn=conn, graph_id=graph_id)
    return cursor, info


def scope_connection(conn: Any, org_id: str) -> Any:
    """The R6 tenant scope on ``conn`` — for the WRITE door and the READ door.

    ``replay()`` and ``cache_projection.read_record_view()`` are the record's two
    doors and they share ONE DSN (``TORTOISE_RECORD_DSN``). The prologue lived
    only on the write door, so an ARMED reconciler WOULD have read ZERO rows
    from every record table — the policies treat a missing GUC as "no rows",
    never as an error — landing every cache key ``extra_in_cache`` with
    ``missing_in_cache = 0`` — the chokepoint-violation / second-writer
    signature, not a lag — and WOULD have exited ``3`` ("divergence
    OBSERVED") on a coherent pair. That is the counterfactual, not an observed
    event: R1 has not armed the DSN. A wrong verdict from the one observer §17.2 relies on is
    worse than no verdict, so BOTH doors install the scope through this ONE
    function (#9600 review cycle 2, P1).

    Returns the cursor it used, so a caller continues on the same handle.
    """
    graph_id = getattr(_SCOPE_CALL_STATE, "graph_id", None)
    cursor, info = _scoped_cursor(conn, org_id, graph_id=graph_id)
    _SCOPE_CALL_STATE.info = info
    return cursor


#: How much of ONE parameter a failure line carries. Long enough to identify a
#: value (a node key, a space-joined search-key string, a small object), short
#: enough that a `content` or `props` parameter cannot fill the log line.
_ATTRIBUTION_VALUE_LIMIT = 80

#: Columns whose VALUE is the user's own content, withheld from a failure line.
#: The record's log is an application warning log; the DSN posture on the same
#: seam is "fingerprinted, never printed", and the same reasoning applies to a
#: conversation turn. The COLUMN NAME is still printed — that is what names the
#: subject of the failure — with its length instead of its text (#10620 review
#: P2: a failing point insert logged the first 80 characters of `content` and
#: the whole `props` JSON).
#: Every one of these is a REAL column of a record table (`table_columns()`),
#: asserted by `tests/test_record_searchkeys_10620.py::test_content_columns_are_
#: real_record_columns` so the next content column cannot be left out of it.
_CONTENT_COLUMNS: frozenset[str] = frozenset({
    "content", "quote", "props", "narrative", "summary", "story_arc",
    "embedding", "embedding_verbatim",
    # `source._search_text` — the derived summary of a captured session or a
    # document's title+summary+topics: the SAME datum as `summary`, which is
    # already withheld, so printing it here would leak the value through the
    # column next door (#10620 review cycle 3, P2).
    "_search_text",
    # …and the other two components of that same datum. Naming `summary` while
    # printing `title`/`topics` would withhold nothing: the source row's indexed
    # text is built from all three (#10620 review cycle 4, P2).
    "title", "topics",
    # `point.search_keys` is the SAME datum one table over, and it is the user's
    # own words: `commit_schema` declares it E3's "2-4 aliases + verbatim
    # tokens", and `point_identifier_aliases` derives it from `content`
    # ∪ `search_keys`. So the attribution withholding `content` while printing
    # this column leaks the turn through the column next door — the incident's
    # own line (`search_keys=err4032 release`) is extracted content tokens in an
    # operator log (#10620 review cycle 5, P2). The line still NAMES the column
    # and its length, which is what makes a refusal diagnosable.
    "search_keys",
    # ⛔ …and the IDENTITY-NAME columns, which the OTHER half of the same log line
    # ALREADY withheld — so the withhold read as true of each half and false of
    # the line (#10648 review P2). `record_writer._IDENTITY_CONTENT_KEYS` rules
    # that a `source`'s `name` is its document title — the same datum `title`
    # above is withheld as — and prints `name=<N chars withheld>`; the
    # attribution half then printed the SAME string as `name=Q3 pricing memo`, in
    # one warning line, for a `SourceCreated`/`SourceAdded` whose insert failed
    # (`test_the_same_document_title_is_withheld_by_BOTH_halves_of_the_line`).
    # `canonical_name` is that datum's home on `object`; `event.subject` /
    # `event.object` are an event's own text describing its participants, the
    # same class on `event`.
    # NOT hand-maintained prose: `record_writer._IDENTITY_CONTENT_KEYS` is now a
    # SUBSET of this set, asserted by
    # `tests/test_record_searchkeys_10620.py::test_the_identity_withhold_list_is_
    # a_subset_of_the_attribution_list`, so the two halves of one line cannot
    # disagree again.
    "name", "canonical_name", "subject", "object",
})

#: How much of the DRIVER's message a failure line carries. The driver names the
#: fault in the first clause and then quotes a LINE of our own SQL, which the
#: attribution already states far better than a truncated excerpt can.
_ATTRIBUTION_EXC_LIMIT = 200

#: The WHOLE failure line's budget in characters, and the number
#: ``record_writer._bounded_cause`` uses as its own default — ONE number, in one
#: place, because the two halves have to be budgeted TOGETHER (#10648 review P2).
#:
#: The wrap's limit used to be independent of what the projection composed, and
#: `_bounded_cause` keeps the HEAD of a message. With the driver's text at the
#: TAIL, a wide statement (a point upsert populates 21 columns — a measured
#: 488-char attribution) produced a line over the wrap's 400, and the first thing
#: truncated away was the FAULT: the wrap returned 400 chars in which `invalid
#: input syntax for type json` was absent, which is the one half this attribution
#: exists to deliver. The line is now COMPOSED to fit this budget — the driver
#: clause is bounded on its own, the statement/columns take what is left, and a
#: long column list is shortened (with an explicit `…` marker) rather than the
#: fault — so the wrap never truncates a line the projection composed.
ATTRIBUTION_LINE_LIMIT = 600

#: Between the two halves of a failure line.
_FAILURE_SEP = " — "


def _failure_line(attribution: str, driver: str) -> str:
    """``<subject> — <driver>``, composed to FIT the wrap's own budget.

    Both halves are bounded here, together, against
    :data:`ATTRIBUTION_LINE_LIMIT`: the driver clause on its own
    (:data:`_ATTRIBUTION_EXC_LIMIT`), then the statement/columns against what is
    left. Nothing downstream has to re-budget a line this function produced, and
    a column list longer than the room left for it is cut with a `…` marker
    instead of the fault clause disappearing (#10648 review P2).
    """
    driver = _bounded(driver, _ATTRIBUTION_EXC_LIMIT)
    budget = ATTRIBUTION_LINE_LIMIT - len(driver) - len(_FAILURE_SEP)
    if len(attribution) > budget:
        # One character of the budget is the truncation marker itself.
        attribution = f"{attribution[:max(budget - 1, 0)]}…"
    return f"{attribution}{_FAILURE_SEP}{driver}"

#: The three shapes the plan emits (`_upsert_statement`, `_patch_statement`,
#: `_delete_statement`). Anything else is named by index rather than
#: mis-attributed to a table it does not write.
_STATEMENT_HEAD_RE = re.compile(
    r"^(?P<verb>INSERT INTO|UPDATE|DELETE FROM)\s+public\.(?P<table>\w+)")
_INSERT_COLUMNS_RE = re.compile(
    r"^INSERT INTO\s+public\.\w+\s*\((?P<columns>[^)]*)\)")
#: The #14524 combined kind-edge shape: `WITH deleted AS (DELETE ...) INSERT
#: INTO public.relation (cols) ...`. Named here so a failure in that statement
#: keeps #10620's attribution (verb/table/columns) instead of falling into the
#: "unrecognised shape" arm.
_COMBINED_KIND_HEAD_RE = re.compile(
    r"^WITH deleted AS \(DELETE FROM public\.(?P<table>\w+).*?\) "
    r"INSERT INTO public\.\w+\s*\((?P<columns>[^)]*)\)", re.S)
_UPDATE_SETS_RE = re.compile(
    r"^UPDATE\s+public\.\w+\s+SET\s+(?P<sets>.*?)\s+WHERE\s", re.S)
#: One `column = <expression>` item of an UPDATE's SET list — the LHS only.
#: A value may be a quoted literal holding a comma, which splits into a part
#: that matches nothing and is dropped rather than mis-named.
_SET_ASSIGNMENT_RE = re.compile(r"\s*(?P<column>\w+)\s*=")


def _bounded(text: str, limit: int) -> str:
    """`text`, newline-escaped and truncated to `limit` characters."""
    flat = text.replace("\n", "\\n")
    if len(flat) <= limit:
        return flat
    return f"{flat[:limit]}…({len(text)} chars)"


def _primary_message(exc: BaseException) -> str:
    """The driver's TERSE message — the protocol's ``M`` field, never ``D``/``W``.

    ⛔ `str(exc)` ON A DRIVER ERROR IS NOT THE MESSAGE (#10648 review, P2). The
    protocol carries a primary human-readable message (``M``: *"accurate but
    terse (typically one line)"*) and two OPTIONAL fields that quote the DATA:
    ``DETAIL`` (for `22P02`, the refused token; for a `CHECK` violation, the whole
    row) and ``CONTEXT``/``W`` (the fragment being read). psycopg2 concatenates
    them into ``str(exc)``, so interpolating it re-emitted the very value this
    module's attribution half withholds — the line read
    ``search_keys=<15 chars withheld> … err4032 release``.

    The rule restored here is the one the sibling record module already records
    and enforces (`record_backup._connection_failure`, #9601 review cycle 9):
    carry the exception TYPE and the SQLSTATE, **never ``str(exc)``**, because a
    driver's text reaches the log stream — and `hosted_api` states the same rule
    twice for its own driver calls.

    ``diag.message_primary`` is preferred where the driver exposes it (psycopg2's
    `extensions.Diagnostics`, which also exposes the ``message_detail``/
    ``context`` fields this function refuses); the first line of ``str(exc)`` is
    the fallback, and is the same field for every driver that formats the
    protocol's fields as lines. PostgreSQL notes a field may contain newlines and
    should be read as paragraph breaks, so the head of the string is the close
    equivalent when no structured accessor exists.
    """
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None) if diag is not None else None
    if primary:
        return str(primary)
    text = str(exc)
    return text.splitlines()[0] if text else ""


def _driver_fault(exc: BaseException) -> str:
    """``<Type> [<SQLSTATE>]: <primary message>`` — the FAULT, never the row dump.

    The half of a failure line a class name alone never carried (the deployment
    logged ``(InvalidTextRepresentation)`` and nothing else while 302 point rows
    were dropped, without naming a column) — reduced to what is safe to log: the
    driver's type, its SQLSTATE and its terse message (:func:`_primary_message`).

    The attribution half of the same line withholds `content`, `props` and
    `search_keys` by name-and-length; carrying ``str(exc)`` here put those same
    values back through the driver's `DETAIL`/`CONTEXT` fields, so the withhold
    was true of each half and false of the line.
    """
    code = getattr(exc, "pgcode", None)
    primary = _primary_message(exc)
    name = type(exc).__name__ + (f" {code}" if code else "")
    return f"{name}: {primary}" if primary else name


def _column_pair(column: str, value: Any) -> str:
    """`column=value` for an identifying column, `column=<N chars>` for content.

    The VALUE is what makes a failure line diagnosable (a node key, a short
    search-key string, a boolean) — but a conversation turn is not this log's to
    print, and neither is the `props` tail. Those are named, never quoted.
    """
    if column in _CONTENT_COLUMNS:
        try:
            length = len(value) if hasattr(value, "__len__") else len(str(value))
        except Exception:  # pragma: no cover — a value whose len() raises
            return f"{column}=<withheld>"
        return f"{column}=<{length} chars withheld>"
    return f"{column}={_bounded(str(value), _ATTRIBUTION_VALUE_LIMIT)}"


def _statement_attribution(statement: Statement, index: int, total: int) -> str:
    """Name what a failed statement TARGETED: verb, table, columns, entity key.

    Derived from the statement that actually ran, never from the record that
    produced it — the two can differ (one record emits several statements, a
    patch emits a different column set than the upsert before it), and the
    question an operator is answering is "which statement refused the row".

    Columns are paired with their parameters ONLY when the BUILDER said the
    pairing is exact (`Statement.columns`, which the upsert declines to state
    when its key is a database-computed `_SqlExpr`). A count comparison is not
    enough: a scalar-subquery key adds its own placeholder inside the `VALUES`
    list, so the counts stay equal while every later value shifts by one — a
    mis-paired line would report the WRONG column's value, which is worse than
    reporting none (#10620).
    """
    combined = _COMBINED_KIND_HEAD_RE.match(statement.sql)
    if combined is not None:
        names = [c.strip().strip('"')
                 for c in combined.group("columns").split(",")]
        return (f"record statement {index}/{total}: WITH deleted "
                f"(DELETE + INSERT) public.{combined.group('table')} "
                f"columns({', '.join(names)}) params={len(statement.params)}")
    head = _STATEMENT_HEAD_RE.match(statement.sql)
    if head is None:
        return (f"record statement {index}/{total} (unrecognised shape; "
                f"{_bounded(statement.sql.strip().splitlines()[0] if statement.sql.strip() else '', 120)})")
    verb, table = head.group("verb"), head.group("table")
    parts = [f"record statement {index}/{total}: {verb} public.{table}"]
    params = statement.params
    if statement.columns is not None and len(statement.columns) <= len(params):
        parts.append("columns(" + ", ".join(
            _column_pair(column, params[offset])
            for offset, column in enumerate(statement.columns)) + ")")
    else:
        # A `_SqlExpr` (or a shape no builder declared): name the columns the SQL
        # itself spells, and the parameter count, and pair NOTHING.
        #
        # Both verbs are covered. `_UPDATE_SETS_RE` was added with the INSERT arm
        # and left UNREFERENCED, so an unattributed UPDATE fell through to a bare
        # `params=N` — no column names at all — which is exactly the case the
        # regex was written for (#10620 review, finding 3).
        #
        # ⛔ The UPDATE arm is REACHABLE, not speculative: `_tier_demote_statement`
        # (the record's half of a graph-tier removal) emits
        # `UPDATE public.point SET cache_tier = %s …` and states NO `columns`,
        # because that statement has no builder-declared pairing to state. So a
        # failed tier demotion in the delete path was the one shape that named
        # no column at all; `test_an_unattributed_update_names_its_set_column`
        # drives that real builder, not a hand-built statement.
        names: list[str] = []
        if verb == "INSERT INTO":
            inserted = _INSERT_COLUMNS_RE.match(statement.sql)
            if inserted is not None:
                names = [c.strip().strip('"')
                         for c in inserted.group("columns").split(",")]
        elif verb == "UPDATE":
            updated = _UPDATE_SETS_RE.match(statement.sql)
            if updated is not None:
                names = [assignment.group("column")
                         for part in updated.group("sets").split(",")
                         if (assignment := _SET_ASSIGNMENT_RE.match(part))]
        parts.append(f"columns({', '.join(names)}) params={len(params)}"
                     if names else f"params={len(params)}")
    return " ".join(parts)


def _refuse_an_enumerated_replay(cursor: Any, org_id: str,
                                 graph_id: str, *,
                                 presence_checked: bool = False,
                                 presence_row: Any = None) -> None:
    """Refuse an ENUMERATED replay on a graph whose positions are ISSUED (#9190).

    THE DEFECT THIS CLOSES. `replay()` numbers records by ENUMERATION —
    `enumerate(records, start=start_seq)`, where `start_seq` is the journal's own
    ordinal for `records[0]`. On a graph that has been cut over, the number is no
    longer the journal's to give: `#9190` was reopened by owner ruling (2026-11-15,
    comment 6902871297) — *"the record allocates the ordinal and the journal
    record CARRIES it; replay READS the number instead of computing it."* So an
    enumerated replay there is an answer to a question the record has already
    answered, and it is WRONG in the one direction nothing could see: the same
    journal event, replayed, lands its payload at a SECOND position. Neither
    guard fires — `ON CONFLICT (org_id, graph_id, seq) DO NOTHING` keys on `seq`
    and the enumerated `seq` is free, and :func:`_refuse_a_journal_collision`
    only runs on an INSERT that was ABSORBED (this one affects a row). No error,
    no counter, one record at two positions, and the door's own refusal text —
    *"a replay heals the record"* — pointed an operator straight at it.

    ⛔ IT IS A REFUSAL, NOT A HEAL. A cut-over graph's repair path is the
    ALLOCATOR (`allocate=True`, which issues the number and carries it) or a
    SEED, never a replay that renumbers from a coordinate the record no longer
    uses. `RecordProjectionError` is the channel :func:`replay` already refuses
    on (`start_seq`/`allocate` contradictions) — this is a fifth contradiction
    of the same kind, not a new exception class and not a crash.

    ⛔ NARROW BY CONSTRUCTION, and this is what keeps the whole existing suite
    green: the refusal fires ONLY when the graph has a `record_cursor` ROW, and
    the row — not the mode — is the fact. A graph with no row, which is every
    graph before the cutover, replays exactly as it does today. `position=False`
    never reaches here (it writes no position row, so there is no second position
    to create), and neither does `allocate=True` (the counter issues the number).

    ⛔ AND THE MODE MUST NOT BE PROMOTED OVER THE ROW: a `seeded` exemption was
    tried and MEASURED WRONG (cycle-2 review, P1). It looked right against
    §A7.5.5 step (0)'s *"a row in mode 'allocating' or 'halted' is cut over; a
    row in 'seeded' is NOT"* — but that sentence is about RE-SEEDABILITY, and
    §A7.7's `halted → seeded` ("abandoning the counter") is `REOPEN_SQL`:
    `SET mode='seeded'`, KEEPING `seq`. A reopened graph's ordinals were issued
    and consumed while its mode says `seeded`, and the exemption let the same
    payload land at a SECOND position silently: measured, positions 1-4 with the
    door's record at 4, then `halt()`+`reopen()` → `(4, 'seeded')`, then an
    enumerated replay at 9 WROTE, leaving `journal_event` holding that record at
    4 AND 9. `seq` does not separate the cases either: a first-cutover seed at
    floor N leaves the counter at N, so an enumerated write at N+1 makes every
    later allocation a `23505`. What IS true is the narrower claim cycle 1 made:
    the refusal used to name two verbs a `seeded` graph cannot execute. The mode
    therefore selects the REMEDY (see the arms below) and nothing else.

    ⚠️ AND A `seeded` GRAPH IS NOT A DEAD END — `arm` is its writer.
    `ALLOCATION_SQL`'s `AND mode = 'active'` refuses `allocate=True` while
    `seeded`, which is deliberate (no position may be issued before the cutover
    is armed), and the arming step (`seeded → active`) is what opens it. That
    transition has exactly one writer and it is the cutover's own 6.3 step, so
    the refusal names it.

    ⛔ AND AN ARM THAT CANNOT ASK MUST NOT GO QUIET. One statement — no `seq`
    row and no refusal; a read that FAILS is a refusal that names the migration
    it needs (see the `except` below), never a silent "no cursor". The one
    direction this guard may be quiet in is ABSENCE, because absence of a cursor
    row is exactly the pre-cutover state it exists to leave alone.
    """
    if presence_checked:
        # #14524: the combined tenant prologue already returned the cursor
        # presence columns in its own round trip, so the enumerated replay does
        # not pay a second one. Same row shape (`seq, mode`, or None for the
        # pre-cutover absence) the separate probe returns.
        row = presence_row
    else:
        try:
            cursor.execute(CURSOR_PRESENCE_SQL, (org_id, graph_id))
            row = cursor.fetchone()
        except Exception as exc:
            # ⛔ A FAILURE TO ASK IS NOT AN ANSWER — and it is not a crash either.
            # The one shape that reaches here on a real deployment is a database the
            # counter migration has not reached (`42P01`), and the remedy is a
            # MIGRATION, not a retry of the replay; so the refusal names it rather
            # than escaping as a bare driver error the caller would read as a lost
            # write. Catching-and-continuing is not an option: a failed statement
            # aborts the caller's transaction (`25P02`), so a "tolerated" miss would
            # poison every statement after it.
            raise RecordProjectionError(
                f"an ENUMERATED replay could not be classified: reading "
                f"public.{RECORD_CURSOR_TABLE} for org_id={org_id!r} "
                f"graph_id={graph_id!r} failed ({_driver_fault(exc)}). Apply the "
                f"ordinal-allocator migration (20261116000001_record_cursor_"
                f"allocator.sql) to this database — this replay cannot tell a "
                f"pre-cutover graph from an allocated one, and enumerating an "
                f"allocated one would store the same record at a second position "
                f"(#9190)"
            ) from exc
    if row is None:
        return
    seq, mode = ((row["seq"], row["mode"]) if isinstance(row, Mapping)
                 else (row[0], row[1]))
    # ⛔ A ROW IS THE FACT, NOT THE MODE (cycle-2 review, P1 — MEASURED). An
    # exemption for `seeded` looked right against the plan's "a row in 'seeded'
    # is NOT cut over" (§A7.5.5 step (0)), and that sentence is about
    # RE-SEEDABILITY, not about this guard. §A7.7's `halted → seeded`
    # ("abandoning the counter") is `REOPEN_SQL`: `SET mode='seeded'` and it KEEPS
    # `seq`. So a reopened graph's ordinals WERE issued and consumed while its
    # mode says `seeded`, and the exemption let the same payload land at a second
    # position silently — measured: positions 1-4 with the door's record at 4,
    # then `halt()`+`reopen()` → `(4,'seeded')`, then an enumerated replay at 9
    # WROTE, leaving `journal_event` holding that record at 4 AND 9. `seq` does
    # not separate the cases either: a first-cutover seed at floor N leaves the
    # counter at N, so an enumerated write at N+1 makes the next allocation a
    # `23505` on every subsequent write. The mode is therefore used for the
    # REMEDY only — the refusal itself stays keyed on the row.
    # The mode decides the REMEDY, never the verdict (see above). Each arm names
    # a step that actually RUNS from this state — cycle 1 was right that the old
    # single sentence named two verbs a `seeded` graph cannot execute, and the
    # answer is the correct verb, not an exemption.
    if mode == MODE_SEEDED:
        # ⛔ NOT "never armed": a graph reached through `reopen` (`halted →
        # seeded`) WAS armed and its `seq` is consumed, which is why the row
        # guards this replay at all (cycle-2 P1). What is common to both holes
        # here — a first-cutover seed and a reopened graph — is that the mode is
        # not `active`, so nothing may be issued until `arm` runs. Naming `arm`
        # is therefore correct for both, and the premise must not claim more.
        remedy = (
            f"this graph is SEEDED with the counter at {seq!r} and is not armed, "
            f"so re-seed it first (`seed`, the cutover's 6.2 step — monotone "
            f"`GREATEST`, so it is free when the counter is already right; a "
            f"graph that resumed writing before arming is exactly the case that "
            f"needs it) and then ARM it — the 6.3 arming step (`arm`, `seeded → "
            f"{MODE_ACTIVE}`) — after which the door writes through the "
            f"allocator (`allocate=True`), which refuses until then precisely "
            f"because no position may be issued before the cutover is armed; a "
            f"seed alone will not open this arm, and a replay never will"
        )
    elif mode == MODE_HALTED:
        remedy = (
            f"this graph is HALTED and its carried numbers were consumed, so the "
            f"re-cut is explicit: `reopen` (`halted → {MODE_SEEDED}`), re-seed, "
            f"arm — never a replay"
        )
    else:
        # ⛔ THE `active` ARM, AND IT MAY ONLY NAME VERBS THAT RUN **IN ORDER**
        # (fresh-context review, P2 ×2). Two defects were fixed here, and both
        # were the same class this change exists to remove — a remedy naming a
        # step that cannot execute:
        #   · the old sentence ended "or a seed", and `SEED_SQL`'s conflict path
        #     is `WHERE cursor_row.mode IN ('seeded','halted')`, so `seed` REFUSES
        #     from `active`;
        #   · the first correction named "`halt` … then re-seed and `arm`", and
        #     `seed` sets ONLY `seq`/`updated_at` — it does not change `mode` — so
        #     the graph is still `halted` afterwards and `ARM_SQL` (`AND mode =
        #     'seeded'`) refuses. The chain stopped one step short of the state it
        #     promised, and left the graph with no allocator at all.
        # `reopen` is the step that makes `seeded` reachable from `halted`, so the
        # chain is `halt → re-seed → reopen → arm` and every stage runs.
        # `allocate=True` does NOT belong in the refusal list: `ALLOCATION_SQL` is
        # scoped `AND mode = 'active'`, so it IS the write path here — it issues a
        # NEW number, which is why it cannot RE-BASE a counter that is behind.
        remedy = (
            f"this graph is {MODE_ACTIVE}: the allocator is issuing this graph's "
            f"positions, so `allocate=True` IS the write path (`ALLOCATION_SQL` "
            f"is scoped to '{MODE_ACTIVE}') and it issues a NEW number. A repair "
            f"`allocate=True` cannot express is a COUNTER repair, not a replay: "
            f"`halt` it FIRST (`{MODE_ACTIVE} → {MODE_HALTED}`) — `seed` and "
            f"`reopen` both REFUSE from '{MODE_ACTIVE}', so neither is the first "
            f"step — then re-seed (monotone `GREATEST`), `reopen` "
            f"(`{MODE_HALTED} → {MODE_SEEDED}`) and `arm` (`{MODE_SEEDED} → "
            f"{MODE_ACTIVE}`). Never a replay"
        )
    raise RecordProjectionError(
        f"an ENUMERATED replay is REFUSED for a graph whose positions are "
        f"ISSUED: public.{RECORD_CURSOR_TABLE} holds (seq={seq!r}, "
        f"mode={mode!r}) for org_id={org_id!r} graph_id={graph_id!r}, so this "
        f"graph's ordinals are ALLOCATED and CARRIED by the journal rather than "
        f"computed by this replay (#9190, owner ruling 2026-11-15: \"the record "
        f"allocates the ordinal and the journal record CARRIES it; replay READS "
        f"the number instead of computing it\"). Enumerating here would store "
        f"the same record at a SECOND position with no error: {remedy}"
    )


# ══════════════════════════════════════════════════════════════════════════
# #13331 — JOURNAL COVERAGE: naming the ONE disagreement the split can produce
# ══════════════════════════════════════════════════════════════════════════
#
# The live chokepoint (`tortoise/live_write.py`) appends the journal and then
# projects it. The append is a file write and the projection is Postgres, so the
# pair CANNOT share one transaction (#13210 §7: "it is a JSONL file — it
# cannot"), and the only direction that disagreement may take is JOURNAL AHEAD
# OF RECORD — the direction `derived = replay(journal)` heals. What makes that a
# guarantee rather than a hope, and lives here so every caller shares one
# reading:
#
#   * :func:`journal_coverage` — the record's own answer to "which journal
#     positions has this tenant consumed", so the disagreement has a NAME and one
#     reader (`record_reconcile`, `record_vector`) rather than a different count
#     in each tool. The cutover rule itself (#9190) is
#     `_refuse_an_enumerated_replay`'s and is asked by `replay()` at execute
#     time; the live path reports that refusal as its NAMED disagreement, never
#     as a silent renumbering.

#: One scan, four facts: the high-water mark, the row count, the LOW edge, and
#: how many of the positions the JOURNAL currently enumerates the record holds.
#: `unprojected` is therefore `enumerated - within_prefix`, which is exact for the
#: prefix the journal claims (a hole below `high` is still count(*)ed here; the
#: record's own contiguity is :func:`_first_gap`'s separate question).
_COVERAGE_SQL = """
SELECT coalesce(max(seq), 0) AS high_seq,
       count(*) AS present,
       coalesce(min(seq), 0) AS min_seq,
       count(*) FILTER (WHERE seq <= %s) AS within_prefix
FROM public.journal_event
WHERE org_id = %s AND graph_id = %s
"""

#: A hole BETWEEN two rows. It cannot see the prefix edge (`min(seq) > 1`), which
#: is why :class:`JournalCoverage` carries `min_seq` as its own fact.
_FIRST_GAP_SQL = """
WITH paged AS (
    SELECT seq, lead(seq) OVER (ORDER BY seq) AS nxt
    FROM public.journal_event
    WHERE org_id = %s AND graph_id = %s
)
SELECT min(seq) + 1 AS gap
FROM paged
WHERE nxt IS NOT NULL AND nxt <> seq + 1
"""


@dataclass(frozen=True)
class JournalCoverage:
    """How much of a journal the record holds — the ONE coverage reading.

    ``enumerated`` is the caller's fact (``EventLog.position()``): this module
    reads the RECORD, never the journal file, so a number it derived itself
    would be a second opinion about the journal rather than a reading of the
    record. ``None`` means "the caller did not say", and then
    :attr:`unprojected` is ``None`` too — unknown, never zero (#13331).
    """

    present: int = 0
    high_seq: int = 0
    min_seq: int = 0
    within_prefix: int = 0
    first_gap: int | None = None
    enumerated: int | None = None
    #: Did this reading MEASURE :attr:`first_gap`? ``JournalCoverage`` is also
    #: produced by `journal_coverage(..., want_gap=False)` for callers that ask
    #: only the aggregate question (the dense leg's readiness gate, #13331 review
    #: F3 — it must not spend the read's budget on a statement it never reads).
    #: An unmeasured gap must not be reported as a measured ABSENCE: an empty
    #: `first_gap` would otherwise make :attr:`contiguous` answer ``True`` for a
    #: record with a hole in the middle, which is the silent-green claim of
    #: coverage `#5090` Q2 forbids. APPENDED LAST for the positional-rebind
    #: reason `RecordReconcileResult.journal` is.
    gap_measured: bool = True
    #: Does the RECORD own the ordinal on this graph — so the journal is no longer
    #: an INPUT (#14002)? ⚠️ **THE NAME IS HISTORICAL AND THE FILE IS NOT AN
    #: EXPORT**: no DRAINER writes or renders it (§A7.8 item 6 / §A7.5.6 unbuilt),
    #: so it is a FROZEN PREFIX of the journal, not a rendered copy — see
    #: :func:`_journal_is_export`. ⚠️ "Frozen" is a claim about the DRAINER, not
    #: about every `active` row: the write path's own append stops when the box
    #: flag is rolled, not at `arm` (see below). The name and the ``as_dict()`` key
    #: are kept because that key is a payload surface a rename would break.
    #: ``True`` means the graph's `record_cursor` row is in mode `active` — the ROW
    #: ALONE decides (:func:`_journal_is_export`), never the reading process's
    #: ``TORTOISE_RECORD_ALLOCATE``. :func:`record_writer.record_owns_position`
    #: ADDITIONALLY requires the deployment to be armed, so on a row-`active` graph
    #: whose flag is not rolled yet the door STILL APPENDS and the file keeps
    #: growing (the documented cutover order arms rows first, then the flag). What
    #: this field buys is the reading's: on a row-`active` graph ``present >
    #: enumerated`` is the healthy state, not a contradiction.
    #: ⛔ THAT MAKES ``present > enumerated`` THE HEALTHY STATE, not the
    #: contradiction :attr:`unprojected_unknown_reason` was written to refuse —
    #: see its docstring. Default ``False`` keeps every pre-cutover reading (and
    #: every hand-built `JournalCoverage` in a test) byte-identical. APPENDED
    #: LAST for the same positional-rebind reason as the field above.
    journal_is_export: bool = False

    @property
    def unprojected_unknown_reason(self) -> str | None:
        """WHY :attr:`unprojected` is unknown, or ``None`` when it is measured.

        ONE definition of "this leg cannot answer", so every surface that has to
        explain a ``None`` (the reconcile line, `journal_ready`'s gate) quotes
        this instead of re-deriving the test — two copies of the condition would
        drift, and the copy that drifts is the one that reports a clean pass.

        Two shapes, and the second is a CONTRADICTION rather than an absence:
        a record that holds MORE positions than its journal ENUMERATES cannot be
        a fold of that journal, so ``max(enumerated - within_prefix, 0)`` would
        report a measured agreement between two stores that cannot be related —
        the detectable contradiction `#13371` names, read as green. The
        arithmetic predates #13331; what makes it dangerous here is that this PR
        is its second and third consumer (the reconcile verdict at
        `__main__._cmd_record_reconcile`, and the dense leg's readiness gate at
        `record_vector._measure_readiness`), so it is refused at the source.

        ⛔ ONE CONDITION, NOT TWO (#13345 review F2). The first cut of this guard
        refused only ``enumerated == 0 and present > 0`` — the shape where the
        journal is EMPTY. The same impossibility one shape over went unguarded:
        a rotated/replaced journal that has since received a few lines enumerates
        **5** while the record holds **100**, so ``within_prefix == 5``,
        ``unprojected == 0``, the verdict is ``clean``/exit 0 and the dense leg
        arms — a measured agreement with a file that is 95 positions SHORTER than
        the record. ``present > enumerated`` subsumes the empty-journal arm and
        is the invariant this module already states: a projection is consistent
        with a processed PREFIX of the log, so a replay of the journal reproduces
        exactly the log — never fewer rows than the record holds. Every healthy
        graph satisfies it (the documented cut-over order re-bases the allocator
        from the journal's own ``row_max``, so one record row is one journal
        line), so no correct deployment is refused by this.
        """
        if self.enumerated is None:
            return "the journal could NOT be counted"
        if self.journal_is_export:
            # ⛔ NOT A CONTRADICTION ON A CUT-OVER GRAPH (#14002). The arm below
            # is right about a journal that is still an INPUT — a record cannot
            # hold a position its journal never issued. But where the RECORD owns
            # the ordinal the append stops and `public.journal_event` keeps
            # growing, so `present > enumerated` is the NORMAL, healthy state and
            # the file is behind by construction. Reporting it as impossible
            # disarmed the dense leg (`record_vector._measure_readiness` reads
            # this `None` as "contradiction" and falls back to the graph for
            # ever) and made `record-reconcile --journal` unable to report clean
            # on a healthy cut-over pair — the arming step `journal_ready`'s own
            # docstring tells an operator to run.
            return None
        if int(self.present) > int(self.enumerated):
            if int(self.enumerated) == 0:
                return (f"the journal enumerates NO records while the record "
                        f"holds {int(self.present)} of its positions — that "
                        f"file cannot be the journal that fed this record")
            return (f"the record holds {int(self.present)} of the journal's "
                    f"positions while the journal enumerates only "
                    f"{int(self.enumerated)} records — a record cannot hold a "
                    f"position its journal never issued, so that file cannot "
                    f"be the journal that fed this record")
        return None

    @property
    def unprojected(self) -> int | None:
        """Journal positions the record does NOT hold, or ``None`` if unknown.

        The disagreement #13331 names. ``0`` is the healthy answer and is
        reachable only with a known ``enumerated``; a caller that cannot say how
        many records its journal holds must not be handed a zero it did not
        measure — and a file that CANNOT be the record's journal is one of those
        callers (:attr:`unprojected_unknown_reason`). Both sides genuinely
        holding nothing (``enumerated == 0``, ``present == 0``) is the one shape
        that still answers ``0``.
        """
        if self.unprojected_unknown_reason is not None:
            return None
        return max(int(self.enumerated) - int(self.within_prefix), 0)

    @property
    def contiguous(self) -> bool | None:
        """No hole below the high-water mark AND no missing prefix.

        Both edges, because they are different defects: a hole means a middle
        position was never consumed, a missing prefix means the record starts
        above position 1 (the ordinary shape for a graph armed after its journal
        already held lines — `record_runner.read_checkpoint` measures the same
        edge and refuses to call it contiguous either).

        ``None`` when the gap was NOT measured (:attr:`gap_measured`): the hole
        edge is then unknown, and a ``True`` derived from an empty `first_gap`
        nobody read would be a coverage claim no reading supports.
        """
        if not self.gap_measured:
            return None
        return self.first_gap is None and self.min_seq in (0, 1)

    def as_dict(self) -> dict[str, Any]:
        return {
            "present": self.present,
            "high_seq": self.high_seq,
            "min_seq": self.min_seq,
            "within_prefix": self.within_prefix,
            "first_gap": self.first_gap,
            "enumerated": self.enumerated,
            "unprojected": self.unprojected,
            "contiguous": self.contiguous,
            "gap_measured": self.gap_measured,
            "journal_is_export": self.journal_is_export,
        }


def journal_coverage(conn: Any, *, org_id: str, graph_id: str,
                     enumerated: int | None = None,
                     want_gap: bool = True) -> JournalCoverage:
    """Read the record's coverage of one tenant's journal (#13331).

    ``want_gap=False`` SKIPS the second statement (``_FIRST_GAP_SQL``) and
    reports the hole edge as NOT measured (:attr:`JournalCoverage.gap_measured`,
    whose :attr:`~JournalCoverage.contiguous` is then ``None``). Use it only
    where the hole edge is genuinely not asked: the dense leg's readiness gate
    reads ``unprojected``/``present`` alone, and every statement it issues costs
    the request's own budget (#13331 review F3). ``unprojected`` is unaffected —
    it is ``enumerated - within_prefix``.

    ⛔ ``want_gap`` SWITCHES OFF THE HOLE STATEMENT AND NOTHING ELSE (#14002
    review cycle 4, P3-3). Every call ALSO issues ``CURSOR_PRESENCE_SQL`` (one
    row, one statement) to classify the journal, and that statement is NOT
    optional — :attr:`JournalCoverage.unprojected` reads
    :attr:`~JournalCoverage.unprojected_unknown_reason`, which refuses
    ``present > enumerated`` UNLESS this is a cut-over graph, so the readiness
    gate consumes the classification indirectly on every request. Gating it on
    ``want_gap`` (as this docstring's earlier text invited a reader to assume)
    would restore exactly the FOR EVER-disarmed dense leg #14002 cycle 2's P1
    was about: on a cut-over graph ``present > enumerated`` is the healthy
    shape, so a reading that skipped the classification would report the
    contradiction and keep the graph branch. The budget therefore buys the gap
    statement plus the presence read's own savepoint bookkeeping
    (:func:`_journal_is_export`) — stated here so the cost map matches the code.

    SCOPES THE CONNECTION (§R6): `journal_event`'s policy filters on
    `app.current_org_id`, so an unscoped read returns ZERO rows and this would
    report a fully-consumed journal as fully unprojected — the silent zero-row
    shape `#9600` cycle 1 closed for UPDATE-only plans, reintroduced in a
    reader. `scope_connection` also verifies the GUC and the role, so a
    bypassing DSN is refused rather than read as "every tenant's rows are this
    tenant's".

    ⛔ IT RAISES ON A FAILED READ. A coverage reading that failed must not come
    back as ``present=0`` — that is the vacuous green this whole module refuses
    elsewhere (`_refuse_vacuous`), one surface over.
    """
    cursor = scope_connection(conn, org_id)
    try:
        cursor.execute(_COVERAGE_SQL, (0 if enumerated is None else int(enumerated),
                                       org_id, graph_id))
        row = cursor.fetchone()
        if not row:
            raise RecordProjectionError(
                "the record's coverage read returned no row — an aggregate over "
                "an empty set always returns one, so this is not 'empty', it is "
                "unreadable; refusing rather than reporting zero consumed "
                "(#13331)")
        if isinstance(row, Mapping):
            high, present, low, within = (row["high_seq"], row["present"],
                                          row["min_seq"], row["within_prefix"])
        else:
            high, present, low, within = row[0], row[1], row[2], row[3]
        high, present, low = int(high or 0), int(present or 0), int(low or 0)
        within = int(within or 0)
        gap = None
        if present and want_gap:
            cursor.execute(_FIRST_GAP_SQL, (org_id, graph_id))
            gap_row = cursor.fetchone()
            if gap_row:
                gap = gap_row["gap"] if isinstance(gap_row, Mapping) else gap_row[0]
                gap = None if gap is None else int(gap)
        export = _journal_is_export(cursor, org_id, graph_id, conn=conn)
    finally:
        cursor.close()
    return JournalCoverage(
        present=present, high_seq=high, min_seq=low, within_prefix=within,
        first_gap=gap,
        enumerated=None if enumerated is None else int(enumerated),
        gap_measured=bool(want_gap),
        journal_is_export=export,
    )


#: The savepoint that keeps a FAILED presence read from aborting the caller's
#: transaction (#14002 review cycle 4, P2). Same mechanism, and the same reason,
#: as `postgres_bytes._METER_SAVEPOINT`: in PostgreSQL a failed statement leaves
#: the enclosing transaction ABORTED (`25P02`) until a `ROLLBACK`, so a
#: "tolerated" miss inside a read helper poisons every statement the caller runs
#: after it. That module MEASURED the difference (#12781: without the savepoint
#: the caller's `commit()` silently became a ROLLBACK and the write was gone).
_EXPORT_READ_SAVEPOINT = "tortoise_journal_is_export"


def _export_statement(cursor: Any, statement: str, *, why: str) -> None:
    """Issue one savepoint statement, or SAY the transaction may now be dirty.

    ⛔ THE RECOVERY IS THE SAFETY PROPERTY, SO ITS OWN FAILURE MUST NOT LOOK LIKE
    THE HARMLESS ONE. :func:`_journal_is_export` is total — its documented answer
    on an unreadable record is ``False`` — and that is right for *reading* the
    cursor row. It is wrong for the savepoint bookkeeping: if ``ROLLBACK TO
    SAVEPOINT`` cannot be issued, the caller's transaction is left ABORTED, which
    is the state this savepoint exists to prevent. A DEBUG line beside the benign
    "the read answered no" case is how that hides, so this raises AFTER naming the
    consequence at WARNING — the same split `postgres_bytes._meter_statement`
    makes, for the same measured reason (`#12781`).

    ⛔ THE RESIDUAL ARM IS DISCLOSED, NOT REPAIRED: nothing inside this helper can
    rescue a transaction that was ALREADY unusable when the read ran (`25P02` on
    the `SAVEPOINT` itself, `25P01` outside a transaction block, a dead
    connection). The WARNING is the whole of the protection there, and it may
    never be downgraded to the DEBUG skip the benign arm gets.
    """
    try:
        cursor.execute(statement)
    except Exception:
        _LOGGER.warning(
            "journal_is_export: could not issue `%s` (%s) — the caller's "
            "transaction may now be ABORTED, so its next statement fails with "
            "25P02 and any `commit()` becomes a ROLLBACK (#14002). This is NOT "
            "the harmless 'the classification answered False' path: the "
            "presence read is fail-closed, the caller's transaction is not.",
            statement, why, exc_info=True,
        )
        raise


def _journal_is_export(cursor: Any, org_id: str, graph_id: str, *,
                       conn: Any | None = None) -> bool:
    """Does the RECORD own this graph's ordinal — so the file is NOT an input (#14002)?

    ⚠️ NOT "an export" — no DRAINER writes or renders the file (§A7.8 item 6 /
    §A7.5.6 unbuilt), so it is a FROZEN PREFIX of the journal, not a rendered one.
    "Frozen" is a claim about the drainer: the write path's append stops when the
    box flag is rolled, not at `arm`, so on a row-`active` graph whose flag is not
    rolled yet this reading is `True` and the door STILL APPENDS. The question this
    answers is the READING's: may `present > enumerated` be treated as the healthy
    shape rather than as an impossible journal?
    ⛔ ASKED OF THE RECORD, NEVER OF THE CALLER'S ENVIRONMENT (#14002 review
    cycle 3, P2). The first cut of this function also required
    ``record_writer.record_live_allocate()`` — a WRITER switch, read from the
    READING process. So `python -m tortoise record-reconcile --journal <path>`
    (the arming step `journal_ready` tells an operator to run) answered
    "unanswerable — that file cannot be the journal that fed this record" on a
    healthy cut-over pair whenever the operator's shell did not carry the flag,
    pointing them at destructive remedies for a contradiction that does not
    exist. The ROW is the fact `ALLOCATION_SQL` keys on, and it is the record's
    own statement about itself — so the row alone decides.

    ⚠️ AND ROW-ACTIVE + ``present > enumerated`` CANNOT mean a rotated journal:
    with the row `active` and the writers NOT armed, the enumerated arm is
    refused outright (`_refuse_an_enumerated_replay`), so the record cannot gain
    positions while the journal does. A record that holds more positions than its
    file enumerates, on an `active` row, is therefore one the allocator fed.

    ⚠️ A READ THAT FAILS ANSWERS ``False``, deliberately: the pre-#14002 reading
    then stands (a `present > enumerated` file is treated as the contradiction it
    always was), so a failed read keeps the dense leg on the graph branch for one
    request instead of quietly blessing a rotated journal on the one surface that
    exists to detect it. Read on the caller's ALREADY-SCOPED cursor, so this costs
    one SELECT on a connection the reading holds anyway and never a second
    `scope_connection`.

    ⛔ AND THE FAILED READ MUST NOT LEAVE THAT CONNECTION POISONED (#14002 review
    cycle 4, P2). Swallowing the exception was NOT enough: it is a statement on
    the CALLER's cursor, so in PostgreSQL the enclosing transaction is ABORTED
    (`25P02`) until a `ROLLBACK` — the module says so itself where its sibling
    guard refuses the same pattern
    (:func:`_refuse_an_enumerated_replay`) — and `journal_coverage` hands that
    connection back to a caller which may still use it (`record-reconcile` holds
    one handle for the whole verb, and a pooled handle outlives both). A
    "tolerated" miss would then poison every statement after it, which converts
    one unreadable row into a spurious failure somewhere else entirely.

    So the read runs under a SAVEPOINT and a failure rolls back TO it, which
    leaves the transaction USABLE with its tenant GUC intact — a plain
    `conn.rollback()` would also un-scope the handle (`set_config(…, true)` is
    transaction-local, §R6), re-opening the silent zero-row shape #9600 closed.
    The bookkeeping is skipped only when the connection is KNOWN to be in
    autocommit, where a failed statement aborts nothing the caller owns (the
    `postgres_bytes._in_caller_transaction` rule). Its own failure is raised and
    warned about, never hidden — see :func:`_export_statement`.
    """
    savepoints = conn is None or not bool(getattr(conn, "autocommit", False))
    if savepoints:
        _export_statement(cursor, f"SAVEPOINT {_EXPORT_READ_SAVEPOINT}",
                          why="opening the presence read's savepoint")
    try:
        cursor.execute(CURSOR_PRESENCE_SQL, (org_id, graph_id))
        row = cursor.fetchone()
    except Exception as exc:  # noqa: BLE001, RUF100 — see the docstring's fail-closed note
        if savepoints:
            _export_statement(cursor,
                              f"ROLLBACK TO SAVEPOINT {_EXPORT_READ_SAVEPOINT}",
                              why="recovering the caller's transaction")
            _export_statement(cursor,
                              f"RELEASE SAVEPOINT {_EXPORT_READ_SAVEPOINT}",
                              why="after the rollback")
        _LOGGER.debug(
            "journal_is_export: the presence read failed (%s) — answering "
            "False so the pre-#14002 reading stands (fail-closed)",
            type(exc).__name__)
        return False
    if savepoints:
        _export_statement(cursor, f"RELEASE SAVEPOINT {_EXPORT_READ_SAVEPOINT}",
                          why="after a successful presence read")
    if not row:
        return False
    mode = row["mode"] if isinstance(row, Mapping) else row[1]
    return str(mode) == MODE_ACTIVE


@dataclass
class _AdaptiveSplitState:
    """Per-replay memory for `_execute_adaptive_turn_statement` (#17162)."""

    learned_limit: int | None = None
    timeouts: int = 0
    recovery: _TurnRecovery | None = None


def _is_statement_timeout(exc: BaseException, depth: int = 4) -> bool:
    """Whether the failure chain carries PostgreSQL `57014`."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and depth > 0 and id(current) not in seen:
        seen.add(id(current))
        state = (getattr(current, "pgcode", None)
                 or getattr(current, "sqlstate", None))
        if state == "57014":
            return True
        current = current.__cause__ or current.__context__
        depth -= 1
    return False


def _statement_error(
    statement: Statement, exc: BaseException, index: int, total: int,
) -> RecordStatementError:
    return RecordStatementError(
        _failure_line(
            _statement_attribution(statement, index, total),
            _driver_fault(exc),
        )
    )


_TURN_LOCK_WAITER_SQL = """
SELECT 1 FROM pg_catalog.pg_locks
WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
LIMIT 1
"""


_TURN_PROBE_INTERVAL = 0.25
# Meter cleanup rolls back/releases its savepoint after the read; a tiny
# statement_timeout there could abort the caller's transaction (#12781).
_TURN_METER_MIN_TIMEOUT_MS = 100


def _tighten_turn_timeout(cursor: Any, remaining_ms: int) -> str:
    """Apply a transaction-local bound without lengthening a shorter timeout."""
    # Reading pg_settings could itself block before the probe is bounded.
    # current_setting needs no relation lock. Let PostgreSQL parse its units.
    cursor.execute(
        "SELECT setting, set_config('statement_timeout', "
        "LEAST(NULLIF(setting, 0), %s)::text, true) "
        "FROM (SELECT (EXTRACT(EPOCH FROM "
        "pg_catalog.current_setting('statement_timeout')::interval) * 1000)::int "
        "AS setting) AS timeout_ms",
        (remaining_ms,))
    row = cursor.fetchone()
    return str(row["setting"] if isinstance(row, Mapping) else row[0])


def _prepare_turn_meter(cursor: Any, deadline: float) -> bool:
    """Inside the meter savepoint, yield to waiters and cap the optional read."""
    def bound_step() -> bool:
        budget = int(min(_TURN_PROBE_INTERVAL, deadline - time.monotonic()) * 1000)
        if budget < _TURN_METER_MIN_TIMEOUT_MS:
            return False
        _tighten_turn_timeout(cursor, budget)
        return True

    # The probe itself can stall. Charge its elapsed time to the same deadline.
    if not bound_step():
        return False
    cursor.execute(_TURN_LOCK_WAITER_SQL)
    return cursor.fetchone() is None and bound_step()


@dataclass
class _TurnRecovery:
    """One lock-hold budget across the retry, remaining chunks and journal."""

    error: RecordStatementError
    cause: Exception
    # Leave headroom within the competing writer's 3 x 2.5s lock waits.
    deadline: float = field(default_factory=lambda: time.monotonic() + 6.0)
    next_probe: float = 0.0
    original_timeout: str | None = None

    def _probe(self, cursor: Any) -> bool:
        """Bound inspection itself, including both samples before the retry."""
        budget = int(min(_TURN_PROBE_INTERVAL, self.deadline - time.monotonic()) * 1000)
        if budget <= 0:
            return False
        previous = _tighten_turn_timeout(cursor, budget)
        if self.original_timeout is None:
            self.original_timeout = previous
        cursor.execute(_TURN_LOCK_WAITER_SQL)
        return cursor.fetchone() is None

    def check(self, cursor: Any) -> None:
        now = time.monotonic()
        if now >= self.deadline:
            raise self.error from self.cause
        if self.original_timeout is not None and now < self.next_probe:
            return
        try:
            # A writer can be between lock waits. Sample again beyond its
            # 100ms backoff before retaining locks for another statement.
            initial = self.original_timeout is None
            clear = self._probe(cursor)
            if initial and clear:
                time.sleep(0.15)
                clear = self._probe(cursor)
            # Charge both samples and the backoff to the same deadline. Leave
            # room for a statement starting just before the next sample.
            self.next_probe = time.monotonic() + _TURN_PROBE_INTERVAL
            remaining = int((self.deadline - self.next_probe) * 1000)
            if clear and remaining > 0 and self.original_timeout is not None:
                # The saved timeout is in milliseconds, with zero meaning unlimited.
                original_ms = int(self.original_timeout)
                cursor.execute("SELECT set_config('statement_timeout', %s, true)",
                               (str(min(original_ms or remaining, remaining)),))
                return
        except Exception:
            _LOGGER.warning("cannot bound turn recovery — retrying whole write")
        raise self.error from self.cause


def _execute_adaptive_turn_statement(
    cursor: Any,
    statement: Statement,
    *,
    index: int,
    total: int,
    state: _AdaptiveSplitState,
) -> None:
    """Execute a turn `public.point` batch, splitting it on `57014` (#17162).

    A fixed chunk cap bounds rows, not wall-clock: HNSW/GIN maintenance and
    cold-buffer IO still vary per statement. Wrapping each attempt in a
    savepoint lets one timed-out batch roll back alone and retry as two smaller
    batches, instead of aborting the whole carrier transaction (which the live
    writer can only retry identically, then lose to the per-turn fallback).
    """
    pending = [statement]
    while pending:
        current = pending.pop(0)
        spec = current.adaptive
        if (spec is not None and state.learned_limit is not None
                and len(spec.rows) > state.learned_limit):
            pending[0:0] = list(spec.statements(state.learned_limit))
            continue
        if state.recovery is not None:
            state.recovery.check(cursor)
        try:
            cursor.execute(f"SAVEPOINT {_ADAPTIVE_TURN_SAVEPOINT}")
        except Exception as exc:
            raise _statement_error(current, exc, index, total) from exc
        try:
            cursor.execute(current.sql, current.params)
        except Exception as exc:
            if (spec is not None
                    and (len(spec.rows) > 1 or state.recovery is None)
                    and _is_statement_timeout(exc)
                    and state.timeouts < _ADAPTIVE_TURN_SPLIT_MAX_TIMEOUTS):
                try:
                    cursor.execute(
                        f"ROLLBACK TO SAVEPOINT {_ADAPTIVE_TURN_SAVEPOINT}")
                    cursor.execute(
                        f"RELEASE SAVEPOINT {_ADAPTIVE_TURN_SAVEPOINT}")
                except Exception as cleanup_exc:
                    raise _statement_error(
                        current, cleanup_exc, index, total,
                    ) from cleanup_exc
                state.timeouts += 1
                rows = len(spec.rows)
                if rows == 1:
                    # A transient stall can outlast the last split. Retry in
                    # place without forcing unrelated later batches to singles.
                    state.recovery = _TurnRecovery(
                        _statement_error(current, exc, index, total), exc)
                    _LOGGER.warning(
                        "record turn insert timed out — retrying one row "
                        "in the same transaction (#17162)")
                    pending.insert(0, current)
                    continue
                half = (rows + 1) // 2
                state.learned_limit = (
                    half if state.learned_limit is None
                    else min(state.learned_limit, half))
                _LOGGER.warning(
                    "record turn batch of %d rows hit the statement timeout — "
                    "splitting into %d-row chunks and continuing this write "
                    "(#17162)", rows, state.learned_limit)
                pending[0:0] = list(spec.statements(state.learned_limit))
                continue
            with contextlib.suppress(Exception):
                cursor.execute(
                    f"ROLLBACK TO SAVEPOINT {_ADAPTIVE_TURN_SAVEPOINT}")
                cursor.execute(
                    f"RELEASE SAVEPOINT {_ADAPTIVE_TURN_SAVEPOINT}")
            if state.recovery is not None and _is_statement_timeout(exc):
                raise state.recovery.error from state.recovery.cause
            raise _statement_error(current, exc, index, total) from exc
        else:
            try:
                cursor.execute(
                    f"RELEASE SAVEPOINT {_ADAPTIVE_TURN_SAVEPOINT}")
            except Exception as exc:
                raise _statement_error(current, exc, index, total) from exc


def replay(records: Sequence[Mapping[str, Any]], conn: Any, *, org_id: str,
           graph_id: str, start_seq: int = 1,
           position: bool = True,
           allocate: bool = False,
           carried_positions: bool = False,
           live_write: bool = False,
           derived: Mapping[int, Mapping[str, Any]] | None = None,
           adaptive_turn_batches: bool = False,
           insert_only_event_key: tuple[str, str, str] | None = None,
           ) -> ReplayReport:
    """Replay a journal into the record, on the CALLER's transaction.

    `§3`: *"One transaction covers the journal and its projection — no dual
    write between them."* The transaction that invariant names spans the journal
    APPEND and this projection, and this module does not perform the append —
    the chokepoint (`#7951`, Interface C) does. Only the caller can therefore
    own the boundary: a `commit()` here would commit the projection ALONE and
    leave the append and the record in two transactions, which is the dual
    write §3 forbids. `replay()` executes the plan on `conn` and neither commits
    nor rolls back; the caller commits on success and rolls back on failure, and
    an exception propagates with the caller's transaction still open.

    It is the companion of :func:`replay_plan`, not an alternative to it: the
    chokepoint may use either, because the transaction boundary lives on the
    caller's side in both.

    IDEMPOTENCE. Every emitted mutation is absolute: an upsert writes the same
    values onto the same row, a patch writes the same values, a delete finds
    nothing, and the journal position is `DO NOTHING`. A second replay of the
    same journal therefore produces the same record — and the assertion the
    caller should make is exactly `#5285`'s, moved to the record: **replay
    twice and compare the tables, not the code paths.**

    TOTALITY. The whole journal is materialized into statements *before* the
    first one executes, so an undeclared record type fails the replay with the
    transaction untouched rather than leaving a half-applied record.

    THE POSITION WATERMARK. ``start_seq`` is the journal position of
    ``records[0]`` — the caller's fact, not this module's invention (see
    :func:`replay_plan`). It defaults to ``1``, which reproduces every call
    made before the parameter existed byte for byte.

    THE POSITION ROW IS OPTIONAL (#9190). ``position=False`` emits the LAYER
    mutations and no ``journal_event`` row. It is the shape for a caller with NO
    journal ordinal — an in-memory log, or a lane that is not a journal at all;
    for such a caller a row written here would have to invent a number, which is
    the silent collision #9190 exists to remove. The LIVE path is NOT that
    caller: `EventLog.append` reports the record's position and
    `EventLog.position()` exposes the count, so `write_live_record` passes
    ``position=seq is not None`` and layer 1 is populated by production traffic,
    not only by a replay. ``True`` (the default) keeps every caller that
    predates the parameter byte-identical.

    ⛔ WHO OWNS THE ORDINAL IS AN EXPLICIT INPUT, NEVER INFERRED FROM THE RECORD
    (#13043 review P1-3). ``carried_positions`` says which SHAPE this batch has:

    - ``False`` (the default) — a **JOURNAL-sourced** batch: the live append, a
      JSONL replay, the session backfill, the reconciler. The ordinal is the
      enumeration from the caller's ``start_seq``, and a top-level ``seq``
      property on a record is **IGNORED**. That property is residue, not a
      reading: the pre-reservation SDK let ``update_point(pid, seq=…)`` put one
      on the line, and a `:Session` copy carried one, so a pre-existing journal
      can hold a line asserting a number that has nothing to do with its
      position. Inferring the read from key PRESENCE made one such line refuse
      that record's live write **and** its only repair
      (`_refuse_an_enumerated_replay` refuses the enumerated arm once the graph
      is cut over), with no in-band fix — so the default must not read it.
    - ``True`` — a **RECORD-sourced** batch: rows read from
      ``public.journal_event``, whose ``seq`` IS a column. The number is READ
      (:func:`_carried_position`), a disagreement with the enumeration is a
      REFUSAL naming both numbers, and a value that is not an ``int`` is refused
      rather than coerced. A caller of this shape that forgets the flag gets
      enumeration — which is why this parameter is the one thing a
      record-sourced reader must state about itself.

    `write_live_record` passes ``False`` deliberately: its record IS the journal
    line, and the number that line must be written at is the append's — which the
    door already carries as ``start_seq``.

    ⛔ AND AN ENUMERATED REPLAY IS REFUSED ONCE THE GRAPH IS CUT OVER (#9190).
    Before a single plan statement, and only when ``position`` is on and
    ``allocate`` off, this asks whether the graph has a `public.record_cursor`
    row — i.e. whether its positions are ISSUED. If they are, the replay is
    refused by name: the ordinal is the allocator's to give and the journal's to
    CARRY, so enumerating would store the same record at a second position with
    no error (`ON CONFLICT … DO NOTHING` cannot see it, and the `#9318`
    collision guard only fires on an ABSORBED insert). A graph with no row —
    every graph before cutover — is unaffected; see
    :func:`_refuse_an_enumerated_replay`.

    THE TENANT GUC (R6). The FIRST statement executed is the tenant-scope
    prologue: :data:`TENANT_GUC_SQL` (or the warm form) on the psycopg2
    enumerated replay that consumes the `record_cursor` presence row,
    :data:`TENANT_GUC_SCOPE_SQL` (or its warm form) on every scope-only path —
    reads, ``position=False`` and an empty replay, which never reference the
    allocator table (#18007); ``allocate=True`` takes the scope-only prologue
    too, but its read-committed isolation guard runs one statement earlier, by
    design — and :data:`_TENANT_SET_SQL` first
    on every legacy driver (psycopg3, PGlite, unknown). Each carries
    ``set_config('app.current_org_id', $1, true)`` with the SAME ``org_id`` the
    plan is about to project. That is the whole
    mechanism by which RLS can be the record's tenancy boundary rather than a
    decoration, and it is placed HERE rather than in a caller for one reason:
    the org id the policies compare against and the org id written into the rows
    are then one value, so they cannot disagree in silence (test-design surface
    S2). Two properties follow, and both are pinned in
    ``tests/test_record_tenancy_guc.py``:

    - it is TRANSACTION-LOCAL (``is_local=true``), so it neither survives the
      transaction nor depends on a session surviving a pooler — a session ``SET``
      under transaction pooling reads as NULL, which the ``USING`` predicates
      turn into zero rows rather than an error;
    - it runs AFTER the plan is materialized, so the totality guarantee is
      untouched: an undeclared record type still raises having executed no
      statement at all.

    ⚠️ WRITE ON ``true``. A caller-supplied ``conn`` in autocommit mode makes
    ``set_config(..., true)`` set nothing, and the read-back below REFUSES it
    (`tenant GUC … is <not your org> after setting it to <org>`) before a
    single plan statement. The observed value is the empty string on an
    autocommit connection (the set is reported but does not persist) and NULL
    when the context was dropped entirely (a pooler) — so the `WITH CHECK` predicates are never reached
    on that shape. That is deliberate and it is the point of the read-back:
    a NULL GUC is loud on `INSERT` and SILENT on an `UPDATE`/`DELETE`-only
    plan, which would affect zero rows and report success (#9600 review cycle
    1). The seam's own connections are not in autocommit
    (``_default_connect`` never turns it on), so the live path is unaffected.

    ⛔ VERIFIED, NOT ASSUMED (#9600 review cycle 1, P2). Executing the prologue
    is not the same event as the GUC being in force, and the failure mode of
    the gap is SILENT in one shape: every plan statement's ``INSERT`` carries a
    ``WITH CHECK`` that raises under a NULL GUC, but an `UPDATE`/`DELETE` is
    gated by ``USING`` alone and simply affects 0 rows — so a patch- or
    delete-only record (reachable with ``position=False``, which has no
    ``journal_event`` insert left to fail) would be dropped while this function
    returned an APPLIED report. The prologue is therefore read back
    (``current_setting(..., true)``) and a mismatch RAISES: an autocommit
    connection, a renamed GUC, or a pooler that dropped the transaction-local
    set can never be mistaken for a successful replay.

    ⛔ AND THE ROLE IS VERIFIED, NOT ASSUMED (#9600 review cycle 2, P2). A
    correct GUC on a connection that BYPASSES the policies is the one shape in
    which every check passes and the boundary is not there: `postgres` (the
    table owner, and R1's documented pre-change DSN shape) or `service_role`
    reads and writes every tenant's rows while the report says APPLIED. The
    scope (:func:`scope_connection`) therefore refuses a connection whose
    ``current_user`` is superuser, ``BYPASSRLS``, a member of either, or the
    owner of a record table — see :data:`TENANT_SCOPE_SQL`. Arming the record
    with the wrong DSN now fails closed on the first write instead of silently
    turning RLS off.
    """
    # ⛔ THE ALLOCATOR IS IMPORTED ONLY ON THE ARM THAT USES IT. `replay_plan` is
    # loaded BY FILE PATH by the PGlite harness (`supabase/tests/pglite/
    # validate.mjs`), where a relative import raises; this function is not on that
    # path, but a package-less caller of `replay(position=…)` must not break
    # either. The derived path — every production write today — needs NOTHING
    # from the allocator, and neither does the harness.
    ra = None
    if allocate:
        from . import record_allocator as ra

    try:
        plan = replay_plan(records, org_id=org_id, graph_id=graph_id,
                           start_seq=start_seq, position=position,
                           allocate=allocate,
                           carried_positions=carried_positions,
                           live_write=live_write, derived=derived,
                           insert_only_event_key=insert_only_event_key)
    except Exception as exc:
        # ⛔ MARK THE PHASE, NOT THE TYPE (#11783). Everything `replay_plan`
        # raises is raised BEFORE a single statement runs — that is what the
        # call above IS — while the errors raised further down (`_apply_tenant_
        # scope`, `_refuse_an_enumerated_replay`) come from statements that DID
        # run, and the statement loop below raises `RecordStatementError` for the
        # same reason. `record_writer` needs that distinction to count a refusal
        # of the record apart from a store failure, and it must not derive it
        # from the exception's CLASS: `RecordProjectionError` is the base of
        # exactly those execution failures (`RecordStatementError`) AND of
        # store/config refusals raised after the connection is up (the
        # tenant-GUC read-back, a bypassing role, the cutover guard), so a class
        # test would fold a broken role into "check the producer".
        # ⚠️ A schema that is NOT ON DISK is the opposite case and is called out
        # ABOVE, in `PLAN_BUILD_PHASE_ATTR`'s own note: `table_columns()` runs
        # inside the plan build, so it is stamped like any other plan-build
        # refusal and its remedy is a REDEPLOY.
        #
        # The marker is an ATTRIBUTE rather than a re-raise, deliberately: the
        # concrete class carries meaning its own callers depend on
        # (`UnknownJournalRecordType` / `RefusedJournalOperation` are asserted by
        # type in `tests/` and by tools), and re-wrapping would erase it. It is
        # set at the ONE call site instead of on ~24 `raise` sites because a
        # phase boundary cannot be forgotten by a raise site added later — the
        # next refusal to be added inside `replay_plan` is classified correctly
        # with no edit at all.
        # ⛔ `Exception`, NOT `RecordProjectionError` (review round 2, measured):
        # the phase is not total over one class either. `_upsert_statement`/
        # `_patch_statement` call `json.dumps(tail)` INSIDE the plan build, so a
        # payload carrying an un-serializable value raises `TypeError` here —
        # before any statement — and narrowing to the projection's own base left
        # that one counted `write_failed`, i.e. told the operator a replay heals
        # a record that re-raises. `KeyboardInterrupt`/`SystemExit` are not
        # `Exception` and are never stamped.
        if not isinstance(exc, (RecordStatementError,
                                JournalPositionCollision)):
            setattr(exc, PLAN_BUILD_PHASE_ATTR, True)
        raise
    # ⛔ THE ISOLATION GUARD RUNS INSIDE THE CALLER'S TRANSACTION, BEFORE the
    # tenant scope (the order is pinned: an isolation refusal must not first
    # execute set_config/pg_roles), and before any PLAN statement: the
    # allocator's "allocation order = commit order" is a READ COMMITTED
    # property, and under REPEATABLE READ/SERIALIZABLE the counter's blocked
    # UPDATE raises 40001 with no retry on this path.
    if allocate:
        ra.require_read_committed(conn)
    # The tenant, before anything it scopes. NOT part of `plan`: the plan stays
    # the pure journal→record declaration, and this statement is the session
    # context the plan is applied in — plus the role gate that decides whether
    # the context can mean anything at all. Installed through the one public
    # `scope_connection` seam so both record doors share it (#9600).
    # ⛔ THE PUBLIC `scope_connection` SEAM, NOT A PRIVATE BYPASS (#9600): tests
    # and callers intercept this two-argument function to model or wrap the
    # scope. The graph id rides a transient thread-local so the combined
    # prologue can also return the cursor presence row in the same round trip;
    # a seam override that does not populate it simply reports no prefetched
    # presence, and the separate `CURSOR_PRESENCE_SQL` probe runs as before.
    needs_cursor_presence = bool(position and not allocate and records)
    _previous_graph_hint = getattr(_SCOPE_CALL_STATE, "graph_id", None)
    # Only an enumerated replay consumes the cursor presence row. Every other
    # caller (read doors, `position=False`/SKOS-seed writes, `allocate=True`)
    # gets the scope-only prologue, so the allocator table is never referenced
    # where it was not referenced before #14524.
    _SCOPE_CALL_STATE.graph_id = graph_id if needs_cursor_presence else None
    if hasattr(_SCOPE_CALL_STATE, "info"):
        del _SCOPE_CALL_STATE.info
    try:
        cursor = scope_connection(conn, org_id)
        scope = getattr(_SCOPE_CALL_STATE, "info", None) or {}
    finally:
        _SCOPE_CALL_STATE.graph_id = _previous_graph_hint
        if hasattr(_SCOPE_CALL_STATE, "info"):
            del _SCOPE_CALL_STATE.info
    # ⛔ AN ENUMERATED REPLAY ASKS FIRST WHETHER THE COUNTER HAS ALREADY ISSUED
    # THIS GRAPH'S POSITIONS (#9190). `position=False` writes no position row and
    # `allocate=True` IS the allocator's arm, so neither is asked; a graph with no
    # cursor row replays unchanged. A `seeded` row is asked too — see
    # :func:`_refuse_an_enumerated_replay` for why the mode is the REMEDY and the
    # row is the fact. #14524: a real driver connection's combined prologue
    # already returned the presence row (``cursor_checked``), so the probe does
    # not pay a second round trip there; the legacy doubles keep it.
    if needs_cursor_presence:
        _refuse_an_enumerated_replay(
            cursor, org_id, graph_id,
            presence_checked=bool(scope.get("cursor_checked")),
            presence_row=scope.get("cursor_row"))
    total = len(plan)
    allocated: list[int] = []
    decisions: list[tuple[int, str, str | None]] = []
    session_decisions: list[tuple[Any, ...]] = []
    adaptive_enabled = (
        bool(adaptive_turn_batches)
        and not bool(getattr(conn, "autocommit", False))
        and callable(getattr(conn, "cursor", None))
    )
    adaptive_state = _AdaptiveSplitState()
    for index, statement in enumerate(plan, start=1):
        is_allocation = statement.sql.startswith(ALLOCATION_STATEMENT_PREFIX)
        if adaptive_enabled and statement.adaptive is not None:
            _execute_adaptive_turn_statement(
                cursor, statement, index=index, total=total,
                state=adaptive_state)
            continue
        if adaptive_state.recovery is not None:
            adaptive_state.recovery.check(cursor)
        try:
            cursor.execute(statement.sql, statement.params)
            if is_allocation:
                allocated.extend(int(row[0]) for row in cursor.fetchall())
            elif isinstance(statement, _SourceDecision):
                decisions.append(cursor.fetchone())
            elif isinstance(statement, _SessionDecision):
                session_decisions.append(cursor.fetchone())
            elif isinstance(statement, _SourceAdoption):
                statement.finish(cursor, org_id, graph_id)
            elif isinstance(statement, _InsertOnlyEventStatement):
                if cursor.rowcount == 0:
                    raise OutcomeSinkCollisionError(
                        f"Event {statement.event_id!r} already exists in public.event "
                        f"for ({org_id!r}, {graph_id!r})"
                    )
            elif isinstance(statement, _RelationUpsertStatement):
                try:
                    rowcount = cursor.rowcount
                except Exception:  # noqa: BLE001, RUF100
                    rowcount = None
                if isinstance(rowcount, int) and rowcount == 0:
                    if (statement.src_label is None
                            or statement.tgt_label is None):
                        why = (
                            "an endpoint is absent, or an untyped legacy id "
                            "matched zero or multiple record tables (ambiguous "
                            "colliding ids) — refusing to guess the table")
                    else:
                        why = (
                            "an endpoint is absent from the record under its "
                            "declared label")
                    if statement.rel_type == "tests":
                        why += " or the resolved pair violates the tests layer or operator constraint"
                    _LOGGER.warning(
                        "record relation %s %s(%s)->%s(%s) produced NO row: %s "
                        "— the edge was not attached",
                        statement.rel_type,
                        statement.src_id, statement.src_label or "untyped",
                        statement.tgt_id, statement.tgt_label or "untyped",
                        why)
        except Exception as exc:
            if isinstance(exc, OutcomeSinkCollisionError):
                raise
            # A NAMED allocator failure keeps its own class (retryable /
            # collision) so the caller can act on it — 40001/40P01/57014 are the
            # caller's to retry, 23505 is a defect to investigate. Anything else
            # keeps this module's attribution.
            if is_allocation and ra is not None:
                ra.raise_named(exc, where="the position allocation")
            if adaptive_state.recovery is not None and _is_statement_timeout(exc):
                raise adaptive_state.recovery.error from adaptive_state.recovery.cause
            # ⛔ ATTRIBUTION, NOT A BARE RE-RAISE (#10620). The caller's wrap
            # (`RecordWriter.write`) used to name only the exception CLASS, so
            # the record's own log could not say which statement, table or
            # column refused a row. Raised here, where the failing statement is
            # still in hand, and chained so the driver's traceback survives.
            raise RecordStatementError(
                _failure_line(
                    _statement_attribution(statement, index, total),
                    _driver_fault(exc),
                )
            ) from exc
        if statement.sql.startswith(_JOURNAL_INSERT_PREFIX) and not is_allocation:
            # ⛔ THE ONE CALL SITE (#9318). Everything that writes layer 1 — the
            # live door, a full replay, the reconciler, the backfill tools —
            # executes its position row HERE, so the replay-vs-collision verdict
            # cannot be forgotten by a caller and cannot be spelled twice. It
            # costs one `rowcount` read on the insert path, and one extra
            # tenant-scoped SELECT only when the insert was ABSORBED.
            #
            # ⛔ `startswith`, NOT `in`, AND `not is_allocation` — MEASURED, and
            # it cost an armed write. `#9318` matched the journal insert by
            # SUBSTRING, and the ALLOCATION statement CONTAINS
            # `INSERT INTO public.journal_event` too (it is the statement that
            # writes the positions). The guard then unpacked
            # `statement.params[:5]` — which for the allocation are
            # `(event_types[], payloads[], recorded_at[], n, org_id)` — and its
            # conflict SELECT compared `org_id = <text[]>`:
            # `UndefinedFunction 42883: operator does not exist: text = text[]`,
            # raised as a `RecordStatementError` on statement 3/3 of EVERY armed
            # write. The allocation needs no guard anyway: its insert has no
            # `ON CONFLICT DO NOTHING`, so a duplicate is a `23505` that fails
            # the transaction and rolls the counter's increment back.
            _refuse_a_journal_collision(cursor, statement, index, total)
    recovery = adaptive_state.recovery
    report = ReplayReport(events=len(records), statements=0)
    if recovery is not None:
        report._turn_recovery_deadline = recovery.deadline
    for statement in plan:
        if _JOURNAL_INSERT_PREFIX in statement.sql:
            continue
        if statement.sql.startswith(ALLOCATION_STATEMENT_PREFIX):
            # The allocated statement WRITES the position rows, so it is not a
            # projection mutation — counting it would make `statements`
            # incomparable with every reader of this report (and with
            # `ReplayReport.statements`' own documented meaning).
            continue
        report.statements += 1
    if allocate and records:
        # ⛔ AN EMPTY BATCH IS A NO-OP, NOT A REFUSAL: `write([])` is APPLIED and
        # allocates nothing, so `replay([])` must not report `CursorNotActive` —
        # that would be a false diagnosis of a non-event.
        block = ra.allocation_from_seqs(allocated, org_id=org_id,
                                        graph_id=graph_id)
        # The allocator runs last. Associate only the block it actually
        # issued with the decisions made earlier in this transaction.
        _bind_allocated_sources(cursor, decisions, org_id, graph_id, block.first_seq)
        _bind_allocated_sessions(cursor, session_decisions, org_id, graph_id,
                                 block.first_seq)
        report.first_seq = block.first_seq
        report.last_seq = block.last_seq
    if len(records) == 1:
        from tortoise.source_identity import _session_delivery, _source_delivery

        delivery = _source_delivery.get()
        if (position and delivery is not None and delivery.projection is None
                and delivery.tenant in (None, (org_id, graph_id))):
            # The graph cannot derive a database-generated timestamp or
            # distinguish a real refusal from a gap in a legacy journal.
            # Read only the binding this transaction actually committed to.
            seq = report.first_seq if allocate else start_seq
            cursor.execute(
                "SELECT b.owner_id, j.recorded_at FROM public.source_edit_binding b "
                "JOIN public.journal_event j ON j.org_id=b.org_id AND j.graph_id=b.graph_id "
                "WHERE b.org_id=%s AND b.graph_id=%s AND j.seq=%s "
                "AND b.edit_key='seq:' || j.seq AND b.digest=%s",
                (org_id, graph_id, seq, delivery.digest),
            )
            row = cursor.fetchone()
            if row:
                delivery.position = seq - 1
                delivery.owner, delivery.capture = row[0], row[1].isoformat()
        session = _session_delivery.get()
        if (session is not None and session.projection is None
                and session.tenant in (None, (org_id, graph_id))):
            if position:
                seq = report.first_seq if allocate else start_seq
                cursor.execute(
                    "SELECT b.applied, "
                    "current_setting('app.session_apply', true) "
                    "FROM public.session_delivery_binding b "
                    "WHERE b.org_id=%s AND b.graph_id=%s "
                    "AND b.edit_key='seq:' || %s AND b.digest=%s",
                    (org_id, graph_id, seq, session.digest),
                )
                row = cursor.fetchone()
                if row:
                    session.position = seq - 1
                    # The transaction-local setting is THIS replay's effective
                    # decision; b.applied is the historical binding row.
                    effective = row[1] if len(row) > 1 else None
                    session.applied = (bool(row[0]) if effective is None
                                       else str(effective) == "1")
                    session.persisted = True
                # A ts-less delivery's journal-read-back spelling uses the
                # capture time in its alias digest; the graph needs that token
                # so a later journal-spelling retry matches the live marker.
                cursor.execute(
                    "SELECT DISTINCT a.digest FROM public.session_delivery_binding a "
                    "WHERE a.org_id = %s AND a.graph_id = %s AND a.seq = %s "
                    "AND a.session_id = %s AND a.digest <> %s "
                    "AND a.edit_key LIKE 'seq:' || %s || ':%%'",
                    (org_id, graph_id, seq, session.session_id,
                     session.digest, seq),
                )
                session.alias_digests = tuple(
                    str(r[0]) for r in cursor.fetchall() if r and r[0])
            else:
                # Unpositioned writes have no journal seq to read back; the
                # decision row this transaction computed carries the verdict.
                for row in session_decisions:
                    if (isinstance(row, (tuple, list)) and len(row) >= 5
                            and row[1] == session.digest
                            and (session.session_id in (None, row[2]))
                            and (session.kind in (None, "", row[3]))):
                        session.applied = str(row[4]) == "1"
                        session.persisted = True
                        break
    # The restore runs after the post-loop SQL too: those statements still hold
    # the recovered turn locks and must stay under the recovery budget (#17162).
    if recovery is not None and recovery.original_timeout is not None:
        cursor.execute("SELECT set_config('statement_timeout', %s, true)",
                       (recovery.original_timeout,))
    return report


def apply_skos_seed_events(
    events: Sequence[Mapping[str, Any]], conn: Any, *,
    org_id: str = "", graph_id: str = "",
) -> int:
    """Apply a SKOS seed event list, batched per table (#13722).

    The seed path emits hundreds of deterministic scheme/concept/link events in
    one transaction; replaying them as one statement per event cost ~500 round
    trips and held the write path's lock for ~29 s p50 under an RPC convoy. The
    three seed event types are instead emitted as per-table ``unnest(...)``
    ``INSERT ... ON CONFLICT DO UPDATE`` statements (:func:`skos_seed_statements`),
    which preserves the single-record semantics while collapsing the round trips.

    Any event list containing another type falls back to the per-event
    :func:`replay` unchanged, so arbitrary SKOS mutation streams keep their exact
    ordering and semantics. This function neither commits nor rolls back — the
    caller owns the transaction, exactly like :func:`replay`.
    """
    event_list = list(events)
    if not event_list:
        return 0
    statements = skos_seed_statements(
        event_list, org_id=org_id, graph_id=graph_id)
    if statements is None:
        replay(event_list, conn, org_id=org_id, graph_id=graph_id, position=False)
        return len(event_list)
    cursor = scope_connection(conn, org_id)
    try:
        total = len(statements)
        for index, statement in enumerate(statements, start=1):
            try:
                cursor.execute(statement.sql, statement.params)
            except Exception as exc:
                raise RecordStatementError(
                    _failure_line(
                        _statement_attribution(statement, index, total),
                        _driver_fault(exc),
                    )
                ) from exc
    finally:
        close = getattr(cursor, "close", None)
        if callable(close):
            close()
    return len(event_list)


#: Distinguishes the journal-position write from the record's own mutations,
#: so a report can count what the projection produced.
_JOURNAL_INSERT_PREFIX = "INSERT INTO public.journal_event"


def _resolve_fenced_write_aborts(records: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Replace records superseded by a later ``FencedWriteAborted`` marker in place."""
    max_abort_idx: dict[str, int] = {}
    for idx, rec in enumerate(records):
        if isinstance(rec, Mapping) and rec.get("type") == "FencedWriteAborted":
            aid = str(rec.get("aborted_event_id") or "")
            if aid:
                max_abort_idx[aid] = idx
    if not max_abort_idx:
        return list(records)
    resolved: list[Mapping[str, Any]] = []
    for idx, rec in enumerate(records):
        if isinstance(rec, Mapping) and rec.get("type") != "FencedWriteAborted":
            eid = str(rec.get("event_id") or "")
            if eid and idx < max_abort_idx.get(eid, -1):
                tombstone: dict[str, Any] = {
                    "type": "FencedWriteAborted",
                    "aborted_event_id": eid,
                }
                if "seq" in rec:
                    tombstone["seq"] = rec["seq"]
                resolved.append(tombstone)
                continue
        resolved.append(rec)
    return resolved


def replay_plan(records: Sequence[Mapping[str, Any]], *, org_id: str,
                graph_id: str, start_seq: int = 1,
                position: bool = True,
                allocate: bool = False,
                carried_positions: bool = False,
                live_write: bool = False,
                derived: Mapping[int, Mapping[str, Any]] | None = None,
                insert_only_event_key: tuple[str, str, str] | None = None,
                ) -> list[Statement]:
    """Every statement a full replay emits, in order, WITHOUT executing any.

    The totality gate lives here: an undeclared record type raises before a
    single statement has run, so a replay either materializes the whole journal
    or leaves the record exactly as it found it. It is also the seam the PGlite
    harness (`supabase/tests/pglite/validate.mjs`) and the tests use to look at
    the *whole* statement set rather than one record at a time.

    THE POSITION WATERMARK (#9187). `_journal_row` keys the consumed position on
    `(org_id, graph_id, seq)`, where `seq` is a record's index in the batch — so
    a batch is a *contiguous segment of the journal*, and its first position is
    a fact only the caller holds: the journal append is the chokepoint's, not
    this module's. `start_seq` therefore defaults to 1 (the whole journal, or a
    first segment) and a caller replaying a LATER segment passes the offset it
    read from the journal. Without it, replaying a tail segment would renumber
    every record to seq 1.. and `ON CONFLICT DO NOTHING` would silently absorb
    the position writes of records that were never numbered — the layer rows
    would land, but the record's own claim about what it consumed would be a
    lie. Since the journal is append-only, a re-run after a crash re-derives the
    SAME offset from the same durable facts, so a retry never renumbers.

    `position=False` omits the per-record row entirely (see :func:`replay`):
    the shape for a caller with NO journal ordinal. The LIVE path is not that
    caller — `EventLog.append` reports the record's position (#9190), and
    `record_writer.write_live_record` writes the row from it — so layer 1 is
    populated by production traffic, not only by a replay. The layer mutations
    are unaffected either way.

    ``carried_positions`` SELECTS THE ORDINAL'S SOURCE, and the default is the
    journal's enumeration (see :func:`replay`'s docstring for the two shapes, and
    for why key PRESENCE alone must not decide it — #13043 review P1-3). A record
    that carries ``seq`` while the flag is off does not disagree with anything:
    it is a journal line, and the enumeration is its position.

    ``derived`` (#13220) — ``{record index: {column: value}}`` for the values the
    RECORD computes and the JOURNAL does not carry, threaded straight into
    :func:`mutations_for`. Keyed by INDEX because a batch is a contiguous
    segment: the caller that built the values holds the same list it passes
    here, and a key/type-based join would be a second rule for identifying a
    record. It is defaulted and additive, so every existing caller (and every
    DB-free pin that reads this function's statement set) is unchanged.
    """
    if start_seq < 1:
        raise RecordProjectionError(
            f"start_seq is the journal position of records[0] and must be >= 1 "
            f"(got {start_seq!r})"
        )
    if allocate and start_seq != 1:
        # ⛔ NOT SILENTLY IGNORED. `allocate=True` means the RECORD issues the
        # number (`#9190`'s reopen), so a caller-supplied watermark has no
        # meaning — and a plan that quietly dropped one would leave the caller
        # believing it had positioned the batch.
        raise RecordProjectionError(
            f"allocate=True derives the position from the record's counter, so "
            f"start_seq must be left at 1 (got {start_seq!r})"
        )
    if allocate and not position:
        raise RecordProjectionError(
            "allocate=True writes the position rows (that is what the number "
            "is for), so position=False is contradictory"
        )
    records = _resolve_fenced_write_aborts(records)
    columns = table_columns()
    refused = refused_props_names()
    plan: list[Statement] = []
    if allocate:
        # LAYER MUTATIONS FIRST, the allocation LAST: the counter's row lock is
        # the last CONTENDED lock the transaction takes, which is what keeps two
        # writers from deadlocking on (layer rows, counter) vs (counter, layer
        # rows). The positions the allocation then writes are not contended —
        # each writer holds its own freshly issued seq.
        for index, record in enumerate(records):
            plan.extend(mutations_for(
                record, org_id=org_id, graph_id=graph_id,
                columns=columns, refused=refused, live_write=live_write,
                derived=(derived or {}).get(index), source_position=_SourceAllocation(index),
                insert_only_event_key=insert_only_event_key))
        if records:
            plan.append(allocation_statement(
                org_id=org_id, graph_id=graph_id, records=records))
        return plan
    for index, record in enumerate(records):
        # ⛔ THE CARRIED ORDINAL IS VALIDATED ONLY WHERE IT IS WRITTEN. It feeds
        # `_journal_row` and nothing else, so reading it on the `position=False`
        # arm refused a record-sourced batch over an ordinal the caller never
        # asked to write — a false refusal with nothing to repair, since no
        # position row is emitted at all (#12894 review cycle 9, P2). The sibling
        # guard above is scoped the same way and for the same reason
        # (`if position and not allocate and records:`).
        # ⚠️ THE ORDER IS LOAD-BEARING AND UNCHANGED: the record's own mutations
        # come first, then its position row (an identity row must precede the
        # node row it names — `tests/test_record_projection.py` pins four such
        # legs). Only the READ moved.
        #
        # ⛔ AND THE READ IS GATED ON WHICH SHAPE THIS BATCH IS (#13043 review
        # P1-3). `carried_positions` off means a JOURNAL-sourced batch: the
        # ordinal is this enumeration and a `seq` prop on the line is residue
        # that must not be able to refuse the write (see `replay`'s docstring).
        # On means a RECORD-sourced batch (rows from `public.journal_event`) and
        # the carried column is the reading.
        plan.extend(mutations_for(
            record, org_id=org_id, graph_id=graph_id,
            columns=columns, refused=refused, live_write=live_write,
            derived=(derived or {}).get(index),
            source_position=start_seq + index if position else None,
            insert_only_event_key=insert_only_event_key))
        if position:
            seq = (_carried_position(record, start_seq + index, index)
                   if carried_positions else start_seq + index)
            plan.append(_journal_row(record, seq, org_id, graph_id))
    return plan


def _carried_position(record: Mapping[str, Any], enumerated: int,
                      index: int) -> int:
    """The record's OWN position when it carries one, else the enumeration (#9190).

    ⛔ CALLED ONLY ON A RECORD-SOURCED BATCH (#13043 review P1-3). The caller
    selects this reading with ``carried_positions=True``; on the default
    (journal-sourced) path the enumeration stands and a top-level ``seq`` property
    is residue that is IGNORED. Nothing here may be inferred from presence again —
    the docstring below described that inference as the defect it is, and the
    implementation did it anyway.

    THE RULING'S SECOND HALF. `#9190` reopened this issue because replay DERIVED
    the number (`enumerate(records, start=1)`) instead of reading it: the record
    allocates the ordinal and the journal record CARRIES it, so a replay of that
    record must not renumber it. A record built from the record's own rows carries
    `seq` as a fact (`public.journal_event.seq` is a column); a record read off the
    JSONL journal carries no `seq` and keeps the enumeration, which is why this is
    a READ when present rather than a required field.

    ⛔ BUT "NO WRITER EMITS ONE" WAS FALSE, and this read was bitten by it (#12894
    review cycle 11, P1 — measured). ``seq`` was NOT a reserved prop on the SDK or
    `EventAPI` doors until this change, so `update_point(pid, seq=42)` could put one
    on a line; and `tools/backfill_copy_turns.py` copies EVERY graph property onto
    its event, so a `:Session` holding a ``seq`` prop reached here too and refused
    the whole session's copy. The doors now RESERVE the name (so no producer can
    mint one), and that tool's `_SESSION_ENVELOPE` strips it — but the shape test
    below is still the weak point: it cannot tell a CARRIED POSITION from a
    tenant property that merely shares the name. The sound fix is an explicit
    "this batch is record-sourced" flag on `replay`/`replay_plan` rather than
    inferring it from a key's presence; until then no producer may emit ``seq``
    at the event's **TOP LEVEL** (a nested snapshot such as ``point.seq`` is
    unaffected — this reads only the record's top-level key, which is why the
    turn producer's copy of a legitimate `:Point.seq` is safe), and the refusal
    below says so.

    ⛔ A DISAGREEMENT IS A REFUSAL, NEVER A RENUMBERING. Silently preferring either
    side is the `#9190` defect with a new spelling: one number would be overwritten
    and nobody would learn which was right. The refusal names both numbers and the
    record's index, so an operator can tell a reordered batch from a corrupted
    one.

    ⛔ AND "CARRIES A NUMBER" IS `int`, NOT "COERCES TO ONE". An earlier cut used
    `int(carried)` inside a try/except, which ACCEPTED `5.9` (truncated to 5) and
    `"5"` (parsed) — i.e. a value that DISAGREES with the enumeration was silently
    renumbered into agreement, which is precisely the failure the paragraph above
    says is impossible (#12894 review cycle 4, P2). The type is checked, not
    coerced: `True`/`False` are rejected too, because `bool` is an `int` subclass
    and `int(True) == 1` would smuggle a non-position past this check.

    ⚠️ SCOPE, stated because a reader will ask: `seq` is a journal POSITION here.
    `:GraphEvent.seq` (`event_store_meta.last_seq`) is a DIFFERENT coordinate with
    its own allocator (`record_allocator`'s docstring says so, and `§A7.7` step 4
    deletes D-07 from this sequence), and no producer hands a `:GraphEvent` to the
    record — every caller of this plan passes journal records. A future caller that
    did would be refused loudly by the check below rather than silently numbered,
    which is the direction this module wants to fail in.
    """
    carried = record.get("seq")
    if carried is None:
        return enumerated
    if isinstance(carried, bool) or not isinstance(carried, int):
        raise RecordProjectionError(
            f"record {index} carries seq={carried!r}, which is not an integer: a "
            f"record that CARRIES its position must carry an integer (or no "
            f"`seq` at all, which means 'enumerate me'). A value that only "
            f"COERCES to an integer is refused rather than truncated or parsed: "
            f"renumbering a disagreement into agreement is the #9190 defect"
        )
    carried_seq = carried
    if carried_seq != enumerated:
        raise RecordProjectionError(
            f"record {index} carries journal position {carried_seq} but the "
            f"enumeration puts it at {enumerated}. The record and the read "
            f"disagree about the ordinal, so NEITHER is renumbered here -- "
            f"repair the batch (or the caller's start_seq) and re-run. If these "
            f"records are JOURNAL lines (the append's number, a JSONL read, a "
            f"session backfill) and a leftover `seq` PROPERTY rode along, then "
            f"this batch is not record-sourced at all: call it with "
            f"`carried_positions=False` (the default) and the enumeration is the "
            f"position — that is the shape a pre-existing journal's legacy lines "
            f"need, and no journal-line migration is required. `carried_positions` "
            f"is a claim about where the batch CAME FROM, so do not set it to "
            f"describe what the records happen to contain."
        )
    return carried_seq


def to_dollar_placeholders(statement: Statement) -> tuple[str, list[Any]]:
    """Rewrite DB-API `%s` placeholders to Postgres `$n`.

    The engine emits DB-API (`%s`) parameters because that is what the Python
    driver on the write path takes. A harness that speaks the *native* protocol
    (PGlite, `psql`) needs `$n`, and this is the one converter for both — a
    second hand-written copy is how the two drift.
    """
    parts = statement.sql.split("%s")
    if len(parts) - 1 != len(statement.params):
        raise RecordProjectionError(
            f"statement has {len(parts) - 1} placeholders for "
            f"{len(statement.params)} parameters: {statement.sql}"
        )
    out = [parts[0]]
    for index, tail in enumerate(parts[1:], start=1):
        out.append(f"${index}")
        out.append(tail)
    return "".join(out), list(statement.params)
