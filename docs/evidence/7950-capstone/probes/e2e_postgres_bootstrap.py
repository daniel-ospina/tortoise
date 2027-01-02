#!/usr/bin/env python3
"""Stand up a throwaway Postgres carrying the RECORD migrations, for the
capstone end-to-end chain probe.

Creates only what the record migrations depend on:
  * the three Supabase roles the policies GRANT to (anon / authenticated /
    service_role);
  * `public.organizations(id, name, graph_name)` and
    `public.graphs(id, org_id, name, namespace)` — the tenancy substrate;
  * then applies the record migrations in the order this file's `MIGRATIONS`
    list names them. That is the registry order
    (`record_projection.RECORD_MIGRATIONS`), which is deliberately NOT filename
    order — the list is pinned to that tuple in EQUALITY (#9550), so a forward
    retirement such as `#11827`'s sits where the registry puts it, not where
    its filename date would sort.

Run:  uv run --with psycopg2-binary python .../e2e_postgres_bootstrap.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import psycopg2

ROOT = Path(__file__).resolve().parents[4]
MIG_DIR = ROOT / "supabase/migrations"
MIGRATIONS = [
    "20261012000001_record_event_stream.sql",
    "20261012000002_record_semantic.sql",
    "20261012000003_record_epistemic.sql",
    "20261012000004_record_procedural.sql",
    # The erasure RPC (#7968): a FUNCTION, so this Postgres gains a function and
    # no column. Applied anyway — the list is pinned to
    # `record_projection.RECORD_MIGRATIONS` in EQUALITY (#9550).
    "20261012000005_record_org_purge_rpc.sql",
    "20261014000001_record_subject_props_no_derived.sql",
    # FORWARD `ALTER TABLE public.point ADD COLUMN` (#2782's money value). The
    # probe drives the SHIPPED projection, whose schema read comes from
    # `record_projection.RECORD_MIGRATIONS` on DISK — omit a forward migration
    # here and this Postgres is one migration behind the projection that writes
    # to it (`UndefinedColumn` on the point INSERT). `tests/
    # test_7950_capstone_probe.py` pins this list to `RECORD_MIGRATIONS`.
    "20261018000001_record_point_money_value_2782.sql",
    # #11827's retirement: `ALTER TABLE public.point DROP COLUMN IF EXISTS
    # as_of`. It contributes no column and no refusal, so nothing here READS it
    # — it is listed for the registry reason `RECORD_MIGRATIONS` states, and
    # because this list is pinned to that tuple in EQUALITY (#9550): an entry's
    # POSITION is part of the pin, so this one sits where the registry puts it
    # (index 7, before the `capture_redactions` entry — registry order, not
    # chronology).
    #
    # ⛔ This entry has been missing since #11827, which reddened the pin on
    # `main` (#12155) — the list stood one migration short of the registry, so
    # the probe would have stood up a schema in which the retirement had not
    # been applied. `IF EXISTS` keeps the statement idempotent on re-apply.
    "20261110000001_record_point_retire_as_of_11827.sql",
    # FORWARD `ALTER TABLE public.session ALTER COLUMN capture_redactions TYPE
    # integer` (#9264). Same reason as the entry above: the probe drives the
    # SHIPPED projection, so a schema still declaring `jsonb` keeps refusing the
    # producer's integer count with `DatatypeMismatch` here too.
    "20261022000001_record_session_capture_redactions_integer.sql",
    # FORWARD `CREATE TABLE public.session_narrative` (§9.1 / R7, #9555). The
    # shipped projection's `SessionRecorded` replay now emits an INSERT into it,
    # so a list without this migration stands up a database that raises
    # `UndefinedTable` the moment the probe runs the shipped code.
    "20261023000001_record_session_narrative.sql",
    # #9555/R7's carrier migration (`COMMENT ON` only). Applied so this list stays
    # EQUAL to `record_projection.RECORD_MIGRATIONS` (#9550) — the probe stands up
    # the SHIPPED schema, comments included.
    "20261024000001_record_session_narrative_carrier.sql",
    # The TENANCY POSTURE (#9554, epic #7879): the app role, its grants (and
    # `relation_id_seq`'s USAGE), and the `*_app_tenant` policies — one per record
    # table, ten since #9555's `session_narrative`. It adds
    # no column and is applied anyway — the list is pinned to
    # `RECORD_MIGRATIONS` in EQUALITY, and a probe whose Postgres lacks the
    # policies is not the Postgres the shipped read runs against.
    "20261025000001_record_tenancy_role_and_guc.sql",
    # #9967's `idx_source_canonical_scope` — the index behind the `canonical_url`
    # arm of the ONE `:Source` resolver. This probe drives the SHIPPED projection,
    # so without it the probe's Postgres answers every source write with the
    # sequential scan the file exists to remove (#9956 review cycle 2). Applied
    # anyway for the same reason as the tenancy file: the list is pinned to
    # `RECORD_MIGRATIONS` in EQUALITY, and a probe measuring the resolver's cost
    # on an unindexed tenant measures a schema the shipped read does not run on.
    "20261025000002_record_source_canonical_index.sql",
    # #9881's key move. It RE-DECLARES `node_identity.key_property` (Object/
    # Subject → `id`) and rewrites the two `node_key` CHECKs, and the read
    # projects a node by the contract key it parses from these FILES — so a
    # probe Postgres without it keys Object/Subject by `name` while the shipped
    # read binds `id`. Applied here for the same reason as the tenancy file.
    "20261027000001_record_semantic_id_key.sql",
    # #10017's cache tier: `ALTER TABLE public.point ADD COLUMN cache_tier` plus
    # a forward re-declaration of the `props_no_derived` refusal.
    #
    # ⛔ Omitted, this probe does not fail at a diff — it fails INSIDE the shipped
    # reader, which is what makes the entry load-bearing rather than cosmetic:
    # `read_record_view` emits `AND cache_tier = 'graph'` for `point`
    # unconditionally (`cache_projection.py`), so a probe Postgres without the
    # column answers the shipped read with `UndefinedColumn` (42703).
    #
    # ⚠️ NOT via `_props_from_row`: its `refused`/`projected` sets come from
    # `refused_props_names()`/`table_columns()`, which parse these FILES and never
    # the connection, so no Postgres state can change the reader's classification
    # of a column. What the file's re-declaration buys is that the tier is a
    # DECLARED column (dropped by name on the way out) rather than an unknown one.
    "20261029000001_record_point_cache_tier.sql",
    # #10620: `public.point.search_keys` narrows `jsonb` → `text`, the form its
    # only producer emits (`flatten_search_keys_prop`'s space-joined string).
    #
    # ⛔ Omitted, this probe does not merely stand up a narrower schema — it
    # REPRODUCES the drop it exists to disprove. The shipped write path binds the
    # flat STRING (`_record_column_value`), and a `jsonb` column answers that with
    # `InvalidTextRepresentation` (22P02): every point row carrying search keys is
    # refused and DROPPED, which is the 302-row incident. A probe that measured
    # that schema would certify a record the shipped writes cannot fill.
    "20261102000002_record_point_search_keys_text.sql",
    # #11642 / #4051 V1 — the vector move: `CREATE EXTENSION vector`, the
    # `record_embedding_vector(jsonb)` converter, three GENERATED
    # `embedding_vec public.vector(384)` columns and their HNSW indexes.
    #
    # ⚠️ Applied for the reason every forward entry above gives — the probe stands
    # up the SHIPPED schema — and the consequence of omitting it is SILENT, not
    # loud: the write path DROPS `embedding_vec` (it is GENERATED,
    # `record_projection.GENERATED_COLUMNS`) and `read_record_view` is
    # `SELECT * FROM public.<table>`, so a probe Postgres without this file simply
    # answers the columns it has and the probe measures a pre-vector schema —
    # nothing raises `42703` here. What reds is the `#9550` EQUALITY pin in
    # `tests/test_7950_capstone_probe.py`: silently measuring the old schema is
    # precisely the defect the pin exists for.
    # #12894 stage C — `public.record_cursor`, the ordinal ALLOCATOR. ⛔ MISSING
    # until this head: the entry above landed in `record_projection`'s registry
    # without being carried into these three copies, so
    # `tests/test_7950_capstone_probe.py`'s EQUALITY pin was RED (#12155 is the
    # same defect one migration earlier). The probe's Postgres must carry the
    # counter the armed write increments.
    "20261116000001_record_cursor_allocator.sql",
    # #12894 stage C — the byte meter's EXECUTE grant for `tortoise_record_app`,
    # split out of the allocator file so a RE-APPLY can reach it (that file is
    # `creates`-conditional in the record-suite re-apply and is therefore skipped
    # forever once `record_cursor` exists). Listed here for the same reason every
    # entry is: this list is `record_projection.RECORD_MIGRATIONS` in EQUALITY.
    "20261116000002_record_cursor_meter_grant.sql",
    # #13220 — `object`/`subject` gain `embedding` + a GENERATED `embedding_vec`
    # + an HNSW index each (owner ruling 2026-11-17). Listed for the reason every
    # entry here is: this list is `record_projection.RECORD_MIGRATIONS` in
    # EQUALITY. ⚠️ The probe's own replay is unaffected by the columns being new —
    # it applies the schema and then a synthetic journal — but OMITTING the file
    # would leave the probe's Postgres without a column the reader in
    # `record_vector`/`record_writer` names, i.e. the exact divergence ("the probe
    # applies a different record schema than the projection writes against") the
    # equality pin exists to catch. ⛔ POSITION IS PART OF THE PIN: it follows
    # `20261109000001_record_embedding_vector.sql` here and in
    # `RECORD_MIGRATIONS`, so a mis-ordered edit reds rather than reordering the
    # applied schema — this entry was first placed ABOVE that file and the pin
    # caught it ("At index 18 diff").
    "20261109000001_record_embedding_vector.sql",
    "20261117000001_record_object_subject_embedding.sql",
    # #13094 — the change feed's RECORD HOME (`public.graph_event`, the mirror's
    # destination). Listed for the reason this file's header states: the list is
    # pinned to `record_projection.RECORD_MIGRATIONS` in EQUALITY (#9550), so a
    # probe that omits it would apply a schema one migration behind the projection
    # it drives — and the capstone probe reds on exactly that (`#13094`'s own
    # `test_every_probe_applies_the_record_migrations_the_shipped_read_uses`).
    "20261201000001_record_graph_event.sql",
    # #13103 — the RECORD-SERVED LEXICAL SET read's expression indexes: two per table,
    # no column, no refusal, no policy. Listed for the reason every entry above is —
    # this list is `record_projection.RECORD_MIGRATIONS` in EQUALITY (#9550) — and
    # because the file is what decides whether the fault-in read's tail is a GIN scan
    # or a sequential scan over the tenant's whole population. The graph's
    # `db.idx.fulltext` leg stays primary either way; this index is Postgres-side only.
    "20261206000001_record_text_search_index.sql",
    # #15597 — the two fulltext GIN indexes the TEXT MOVE needed (`:Event`,
    # `:Source`). Listed because this list is `record_projection.RECORD_MIGRATIONS`
    # in EQUALITY (#9550): the probe must stand up the SHIPPED schema, and since
    # #15597 this index IS the primary lexical surface — the graph answers only
    # when the record could not.
    "20261209000001_record_text_search_all_labels.sql",
    # #15597 review P1's follow-up — `:Point`'s GIN expression RE-DECLARED to carry
    # `quote`. Same reason as the entry above, and the same failure shape: this list
    # is `record_projection.RECORD_MIGRATIONS` in EQUALITY (#9550), so leaving it off
    # stands up a Postgres whose `:Point` index is the PRE-#15597 expression — written
    # against a graph index that still carried `quote`, and therefore silently unable
    # to answer a point findable only by its own source text. The probe drives the
    # SHIPPED read, so that is a real capability loss here, not a schema diff.
    #
    # ⛔ This entry was missing when #15597 merged, which reddened
    # `test_every_probe_applies_the_record_migrations_the_shipped_read_uses` on
    # `main` (#15644) — the list stood one migration short of the registry.
    "20261209000002_record_point_text_includes_quote.sql",
    # #15734 — `Event` keys on `id`, not `event_id` (parent #15702 slice 1). It
    # RE-DECLARES `node_identity.key_property` (`Event -> 'id'`) and back-fills
    # the column, and the shipped read parses the contract key from these FILES —
    # so a probe Postgres without it would key `:Event` by `eventId` while the
    # projection writes and reads by `id`. Listed for the reason every entry above
    # is: this list is `record_projection.RECORD_MIGRATIONS` in EQUALITY (#9550).
    "20261210000005_record_event_id_key.sql",
    # #15708 — the alias MIRROR's record-side GIN index over `props->>'_aliasText'`.
    # Since #15597 `record_lexical.LABEL_SERVED` names that expression as the
    # record's answering surface, so a probe one migration short stands up a
    # record whose text leg has NO index at all. Listed for the registry reason
    # every entry above is: the list is `RECORD_MIGRATIONS` in EQUALITY (#9550).
    "20261211000001_record_text_aliases.sql",
    # #15735 (parent #15702 slice 2) — `Source` keys on the immutable `id`.
    "20261212000001_record_source_id_key.sql",
    # SKOS foundation and the transactional type upgrade (#16191).
    "20261212000010_record_skos_concept_foundation.sql",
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
    "20261216020000_record_source_edit_binding.sql",
    "20261216030000_record_journal_lifecycle_id_index.sql",
    "20261216030001_record_journal_recorded_indexes.sql",
    "20261216235959_record_skos_topics_backfill.sql",
    "20261217000000_record_session_delivery_binding.sql",
    "20261217010000_record_lexical_rls_search_rpc.sql",
    "20261217030000_record_lifecycle_events_rls_rpc.sql",
    "20261218000000_record_source_stub_completion.sql",
    "20261218000100_record_capture_intake.sql",
    "20261219000000_record_journal_session_lifecycle_index.sql",
    "20261219010000_record_skos_legacy_kind_map_16871.sql",
    "20261223010000_record_vector_coverage_indexes.sql",
    "20261223020000_record_lexical_twophase_point_rpc.sql",
    "20261223030000_record_point_search_tsv_and_autovacuum.sql",
    "20261224000000_record_lexical_point_bounded_phase1.sql",
    "20261224010000_record_vector_coverage.sql",
    "20261225030000_record_entity_name_lookup_indexes.sql",
    "20261225040000_record_point_dedup_indexes.sql",
    # #17224 — Phase 1 memory-injection feedback loop: the two feedback tables
    # and the 180-day retention purge helper. Listed because this list is
    # `record_projection.RECORD_MIGRATIONS` in EQUALITY (#9550).
    "20261225070000_record_memory_feedback.sql",
    # #17224 — bounded md5 parent-session correlation indexes + hardened
    # SECURITY DEFINER `record_child_sessions_by_parent` RPC.
    "20261225080000_record_session_parent_correlation.sql",
    # #17402 — Bounded lexical search RPCs for point/object/event.
    "20261225090000_record_lexical_bounded_all.sql",
    # #17475 — additive halfvec HNSW indexes alongside the float32 indexes.
    "20261226010000_record_embedding_halfvec_hnsw.sql",
    # #17475 contract — drop the five legacy float32 HNSW indexes.
    "20261227015000_record_drop_legacy_float32_hnsw.sql",
    "20261228020000_record_lexical_space_prefilter.sql",
    "20261229070000_record_extraction_checkpoints.sql",
    "20261230183000_record_memory_feedback_scores.sql",
    "20261231010000_record_outcome_sink_receipts.sql",
    "20261231165437_record_entity_trgm.sql",
    "20270102010000_record_skos_legacy_kind_map_notion_18082.sql",
    "20270102010001_record_skos_legacy_kind_map_trello_18052.sql",
    "20270102043000_record_talking_points_index.sql",
]
DSN = "postgresql://postgres:cap@127.0.0.1:15499/capstone"

BOOTSTRAP = """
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
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT ALL ON TABLES TO anon, authenticated, service_role;
CREATE TABLE IF NOT EXISTS public.organizations (
  id text PRIMARY KEY, name text NOT NULL, graph_name text);
CREATE TABLE IF NOT EXISTS public.graphs (
  id text PRIMARY KEY, org_id text NOT NULL REFERENCES public.organizations(id),
  name text NOT NULL, namespace text);
INSERT INTO public.organizations (id, name, graph_name)
  VALUES ('cap7950-org', 'cap7950', 'cap7950')
  ON CONFLICT (id) DO NOTHING;
INSERT INTO public.graphs (id, org_id, name, namespace)
  VALUES ('cap7950-graph', 'cap7950-org', 'cap7950', 'cap7950')
  ON CONFLICT (id) DO NOTHING;
"""


def main() -> int:
    conn = psycopg2.connect(DSN)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute(BOOTSTRAP)
    print("bootstrap: roles + organizations + graphs OK")
    for name in MIGRATIONS:
        sql = (MIG_DIR / name).read_text()
        try:
            cur.execute(sql)
        except Exception as exc:
            print(f"FAILED applying {name}: {exc}")
            return 1
        print(f"applied {name}")
    conn.close()
    print("record migrations applied OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
