-- ============================================================================
-- SQL-level verification for the four-layer record schema (#7968, epic #7879).
--
-- Covers test-design #7967 surfaces:
--   S1 (journal -> Postgres): the event-stream tables + the append-only journal;
--   S6 (identity):            the (label, key) contract — generated key_property,
--                             node_key pinned to that label's key column, and the
--                             relation table's COMPOSITE foreign keys;
--   S7 (tenancy):             RLS enabled + policies on every new table, and a
--                             cross-tenant read returning nothing;
-- plus the EP-scalar carve-out's enforcement (the CHECKs, not just comments).
--
-- HOW TO RUN (no Docker — PGlite harness):
--   npm --prefix supabase/tests/pglite run validate
-- (the harness applies ALL migrations, then runs this suite with ON_ERROR_STOP:
-- every assertion RAISEs on failure)
--
-- ⛔ NO MIGRATION-SAFETY ASSERTIONS. Owner scope ruling 2026-10-10 — there are
-- no existing customers. A dual-write / backfill / cutover / rollback test here
-- would be a defect in this file.
-- ============================================================================

-- ── Assertion helper (matches the harness convention; idempotent) ──────────
CREATE SCHEMA IF NOT EXISTS tests;
CREATE OR REPLACE FUNCTION tests.assert(cond boolean, msg text)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
  IF cond IS DISTINCT FROM true THEN
    RAISE EXCEPTION 'ASSERTION FAILED: %', msg;
  END IF;
END $$;
GRANT USAGE ON SCHEMA tests TO anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION tests.assert(boolean, text) TO anon, authenticated, service_role;

-- ── 0. Seed one org + graph (the tenancy substrate) ────────────────────────
INSERT INTO public.organizations (id, name, graph_name)
VALUES ('org_7968', 'record-schema-test', 'record-schema-test')
ON CONFLICT (id) DO NOTHING;
INSERT INTO public.graphs (id, org_id, name, namespace)
VALUES ('g_7968', 'org_7968', 'record-schema-test', 'org_org_7968_g_7968')
ON CONFLICT (id) DO NOTHING;

-- ── 1. The four layers have their tables (S1) ──────────────────────────────
SELECT tests.assert(
  (SELECT count(*) FROM information_schema.tables
   WHERE table_schema = 'public'
     AND table_name IN ('node_identity','journal_event','source','event','session',
                        'object','subject','point','relation')) = 9,
  '7968: the event-stream, semantic and epistemic tables all exist');

SELECT tests.assert(
  NOT EXISTS (SELECT 1 FROM information_schema.tables
              WHERE table_schema = 'public' AND table_name IN ('procedural','ep','belief')),
  '7968: the procedural layer is a VIEW, never a table (02-identity-and-placement.md §2.6)');

SELECT tests.assert(
  (SELECT count(*) FROM pg_views
   WHERE schemaname = 'public'
     AND viewname IN ('record_event_stream','object_current_status','subject_current_status')) = 3,
  '7968: the procedural views exist');

SELECT tests.assert(
  (SELECT count(*) FROM pg_class
   WHERE relname IN ('record_event_stream','object_current_status','subject_current_status')
     AND 'security_invoker=true' = ANY(coalesce(reloptions, ARRAY[]::text[]))) = 3,
  '7968: every procedural view is security_invoker (a view must not be a tenancy hole)');

-- ── 2. The EP-scalar carve-out: the names are ABSENT as columns (S5) ───────
SELECT tests.assert(
  NOT EXISTS (SELECT 1 FROM information_schema.columns
              WHERE table_schema = 'public'
                AND ((table_name = 'point' AND column_name IN
                        ('confidence','ep_alpha','ep_beta','ep_dirty','ep_dirty_at',
                         'posterior_alpha','posterior_beta','baseline_set','c_cal',
                         'last_dreamed_at','content_hash','inherited_at','version',
                         '_nid','_graph_id','reason'))
                  OR (table_name = 'event' AND column_name = 'confidence')
                  -- ⛔ `embedding` LEFT THIS BAN FOR `object`/`subject` (#13220,
                  -- owner ruling 2026-11-17) and `status` did NOT: the owner
                  -- requires those two fingerprints INDEXED IN POSTGRES, which
                  -- is impossible without storing them, while `status` stays a
                  -- projection-owned cache with no column. The carve-out this
                  -- assertion encodes is "a RECOMPUTED value never becomes
                  -- record AUTHORITY"; `20261117000001_record_object_subject_
                  -- embedding.sql` keeps that purpose (the column is derivable
                  -- from the carried `name` through the ONE seam, the props
                  -- refusal is untouched, `embedding_vec` stays GENERATED) and
                  -- states the override in full. Pinned below.
                  OR (table_name = 'object' AND column_name IN ('status'))
                  OR (table_name = 'subject' AND column_name IN ('status'))
                  OR (table_name = 'source' AND column_name IN
                        ('reliability','reliability_components','reliability_derived_at',
                         'previous_content_hash','__run_id'))
                  OR (table_name = 'relation' AND column_name IN
                        ('msg_alpha','msg_beta','back_msg_alpha','back_msg_beta')))),
  '7968: no DERIVED/VOLATILE property has a column (§17.5 carve-out)');

-- ── 2b. #13220: the two fingerprints ARE columns, and only the fingerprints ──
-- The positive half of the override above: it is not enough that the ban was
-- narrowed, the columns the ruling requires have to EXIST and be INDEXABLE.
--
-- ⛔ GUARDED ON THE CONVERTER, because this suite has exactly ONE runner and it
-- cannot provide pgvector: `supabase/tests/pglite/validate.mjs` (the only place
-- this file is executed — `grep -rn 20261012000001_record_schema` confirms it)
-- SKIPS `20261109000001_record_embedding_vector.sql`, which is what creates
-- `public.vector` and `public.record_embedding_vector(jsonb)`; `20261117000001`
-- declares the same dependency so it is skipped too. ⚠️ TWO of 2b's three
-- assertions need pgvector (the column/index existence pair) and are the two
-- inside the guard; the third — the props-CHECK refusal — needs none and is
-- deliberately OUTSIDE it, which is why it is green in this drill regardless.
-- WITHOUT the guard those two are RED here and absent everywhere else — a false
-- RED, and no coverage gained anywhere. (WITH it they do not execute on this
-- harness at all: the `DO` block returns at the `to_regprocedure` test below.
-- Neither state is a pass — which is why the coverage statement two paragraphs
-- down names where the real proof lives.)
--
-- ⛔ THE GUARD IS SILENT ON PGlite, AND SAYING OTHERWISE WOULD BE FALSE. An
-- earlier cut of this comment claimed the `NOTICE` below makes the absence
-- "DISCLOSED … the same shape as the drill's own `⊘ … SKIPPED` line". It does
-- not: PGlite's `db.exec` DISCARDS `RAISE NOTICE` (measured on
-- `@electric-sql/pglite` 0.5.4 — a minimal `DO $$ BEGIN RAISE NOTICE 'x'; END $$`
-- prints nothing around the call), whereas the drill's `⊘ migration … SKIPPED`
-- IS visible because `validate.mjs` writes it with `console.log`. So the two are
-- NOT the same shape, and the ONE real disclosure is the drill's own two lines
-- (`⊘ 20261117000001_… SKIPPED` and the `⚠ 2 migration(s) NOT applied` summary),
-- which is where a reader learns this harness did not apply the file. The
-- `NOTICE` is kept because it costs nothing and announces the skip on a runner
-- that DOES surface notices — it is not the disclosure.
--
-- The guard keeps the assertions live on any pgvector-capable runner. Their real
-- coverage today is the probe-backed evidence, not this file:
-- `tests/test_13220_record_label_embeddings.py` pins the DECLARED schema through
-- `record_projection.table_columns()`/`column_types()` — which PARSE
-- `supabase/migrations/` rather than reading a database (that is their own
-- docstring's contract) — and the applied side is carried by the separate fact
-- that the migration was applied for real (all 20 `RECORD_MIGRATIONS`,
-- `applied=20 rc=0`) against a `pgvector/pgvector:pg16` container as recorded on
-- #13265 — see also `test-record-postgres` (`tests/test_11642_vector_move_live.py`),
-- the job that owns pgvector coverage. Those two guarded assertions were
-- additionally executed green against a real `pgvector/pgvector:pg16` in review
-- (stubbing `tests.assert`), so the block is live wherever the objects exist.
DO $$
BEGIN
  IF to_regprocedure('public.record_embedding_vector(jsonb)') IS NULL THEN
    RAISE NOTICE '13220: SKIPPED — public.record_embedding_vector(jsonb) is absent on this harness (PGlite cannot provide pgvector; the migration that creates it is skipped here). Coverage of these columns is test-record-postgres plus #13265''s applied-migration evidence.';
    RETURN;
  END IF;

  PERFORM tests.assert(
    (SELECT count(*) FROM information_schema.columns
     WHERE table_schema = 'public'
       AND ((table_name = 'object' AND column_name IN ('embedding','embedding_vec'))
         OR (table_name = 'subject' AND column_name IN ('embedding','embedding_vec')))) = 4,
    '13220: object/subject carry `embedding` + `embedding_vec` (owner ruling 2026-11-17)');

  PERFORM tests.assert(
    (SELECT count(*) FROM pg_indexes
     WHERE schemaname = 'public'
       AND indexname IN ('idx_object_embedding_vec_halfvec_hnsw','idx_subject_embedding_vec_halfvec_hnsw')) = 2,
    '13220/#17475: both labels carry their halfvec HNSW index — an unindexed column is the §14.3 V3 defect again');

  PERFORM tests.assert(
    (SELECT count(*) FROM pg_indexes
     WHERE schemaname = 'public'
       AND indexname IN (
         'idx_point_embedding_vec_hnsw',
         'idx_event_embedding_vec_hnsw',
         'idx_object_embedding_vec_hnsw',
         'idx_source_embedding_vec_hnsw',
         'idx_subject_embedding_vec_hnsw')) = 0,
    '17475: all five legacy float32 HNSW indexes are retired after contract');
END $$;

-- ⛔ The `props` refusal is NOT relaxed by the column: the fingerprint's home is
-- the COLUMN, and a payload still cannot smuggle the name into the open tail.
SELECT tests.assert(
  EXISTS (SELECT 1 FROM pg_constraint
          WHERE conname = 'chk_object_props_no_derived'
            AND pg_get_constraintdef(oid) LIKE '%embedding%')
  AND EXISTS (SELECT 1 FROM pg_constraint
              WHERE conname = 'chk_subject_props_no_derived'
                AND pg_get_constraintdef(oid) LIKE '%embedding%'),
  '13220: `props` still refuses `embedding` on object/subject — splitting the home from the tail');

SELECT tests.assert(
  EXISTS (SELECT 1 FROM information_schema.columns
          WHERE table_schema='public' AND table_name='point'
            AND column_name IN ('baseline_source','baseline_alpha','baseline_beta')),
  '7968: the AUTHOR-SET baseline is PRIMARY (#7955 correction to §17.5)');

-- ── 3. Identity: the (label, key) contract (S6) ────────────────────────────
SELECT tests.assert(
  EXISTS (SELECT 1 FROM pg_attrdef d
          JOIN pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum
          WHERE d.adrelid = 'public.node_identity'::regclass AND a.attname = 'key_property'),
  '7968: node_identity.key_property is generated (the contract cannot be written around)');

SELECT tests.assert(
  (SELECT count(*) FROM pg_constraint con
   JOIN pg_class rel ON rel.oid = con.conrelid
   JOIN pg_class ref ON ref.oid = con.confrelid
   WHERE con.contype = 'f' AND ref.relname = 'node_identity'
     AND rel.relname IN ('source','event','session','object','subject','point')) = 6,
  '7968: every layer table carries a real FK into node_identity (a foreign key is (label, key))');

SELECT tests.assert(
  (SELECT count(*) FROM pg_constraint con
   JOIN pg_class rel ON rel.oid = con.conrelid
   JOIN pg_class ref ON ref.oid = con.confrelid
   WHERE con.contype = 'f' AND rel.relname = 'relation' AND ref.relname = 'node_identity') = 2,
  '7968: relation.src and relation.tgt are BOTH (label, key) composite FKs');

SELECT tests.assert(
  (SELECT string_agg(kcu.column_name, ',' ORDER BY kcu.column_name)
     FROM information_schema.table_constraints tc
     JOIN information_schema.key_column_usage kcu
       ON kcu.constraint_name = tc.constraint_name AND kcu.table_schema = tc.table_schema
   WHERE tc.table_schema = 'public' AND tc.table_name = 'point'
     AND tc.constraint_type = 'PRIMARY KEY') = 'graph_id,node_key,org_id',
  '7968: public.point is keyed by (org_id, graph_id, node_key)');

-- #15702 slice 2 (`20261212000001_record_source_id_key.sql`) re-declared this
-- pin: `:Source` keys on its immutable `id` and `url` is the lookup property.
-- The assert drops its `url` half deliberately — the `NOT NULL` half is still
-- asserted below, and `node_key = id` is what the 20261212 file adds.
SELECT tests.assert(
  (SELECT count(*) FROM pg_constraint con
   JOIN pg_class rel ON rel.oid = con.conrelid
   WHERE con.contype = 'c' AND rel.relname = 'source'
     AND pg_get_constraintdef(con.oid) LIKE '%node_key = id%') = 1,
  '7968: source.node_key is pinned to the (Source -> id) contract key (#15735)');

SELECT tests.assert(
  (SELECT count(*) FROM pg_constraint con
   JOIN pg_class rel ON rel.oid = con.conrelid
   WHERE con.contype = 'c' AND rel.relname = 'point'
     AND pg_get_constraintdef(con.oid) LIKE '%node_key = id%') = 1,
  '7968: point.node_key is pinned to id (W1: :Point -> id)');

-- ── 3b. #9881: the SEMANTIC layer's key is the stable id, not the name ─────
-- Under #3590 a `name` is a mutable natural key two live entities may share, so
-- it cannot be a key — and while it WAS the key a rename was unrepresentable
-- (the projection refused `EntityMutated op=rename`). These pins are what make
-- a rename an ordinary column patch: the key never moves.
SELECT tests.assert(
  (SELECT count(*) FROM pg_constraint con
   JOIN pg_class rel ON rel.oid = con.conrelid
   WHERE con.contype = 'c' AND rel.relname = 'object'
     AND pg_get_constraintdef(con.oid) LIKE '%node_key = id%') = 1,
  '9881: object.node_key is pinned to id (a rename is a patch, not a key move)');

SELECT tests.assert(
  (SELECT count(*) FROM pg_constraint con
   JOIN pg_class rel ON rel.oid = con.conrelid
   WHERE con.contype = 'c' AND rel.relname = 'subject'
     AND pg_get_constraintdef(con.oid) LIKE '%node_key = id%') = 1,
  '9881: subject.node_key is pinned to id');

-- `node_identity`'s generated CASE is the contract every composite FK endpoint
-- is filed by, and it is declared TWICE on disk (the CREATE TABLE, then the
-- forward re-declaration 20261027000001). The LIVE one must say `id`.
INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
VALUES ('org_7968','g_7968','Object','obj-9881-a'),
       ('org_7968','g_7968','Object','obj-9881-b'),
       ('org_7968','g_7968','Subject','subj-9881')
ON CONFLICT DO NOTHING;

SELECT tests.assert(
  (SELECT count(*) FROM public.node_identity
    WHERE org_id = 'org_7968' AND graph_id = 'g_7968'
      AND node_label = 'Object' AND key_property = 'id') = 2,
  '9881: node_identity declares Object''s contract key as id');

SELECT tests.assert(
  (SELECT count(*) FROM public.node_identity
    WHERE org_id = 'org_7968' AND graph_id = 'g_7968'
      AND node_label = 'Subject' AND key_property = 'id') = 1,
  '9881: node_identity declares Subject''s contract key as id');

-- TWO incarnations, ONE name — the whole reason the key is the id. Under the
-- name-keyed schema the second row could not exist at all, and under a key-MOVE
-- rename it would collide with the first on the primary key.
INSERT INTO public.object (org_id, graph_id, node_key, id, name)
VALUES ('org_7968','g_7968','obj-9881-a','obj-9881-a','twin'),
       ('org_7968','g_7968','obj-9881-b','obj-9881-b','twin')
ON CONFLICT DO NOTHING;

SELECT tests.assert(
  (SELECT count(*) FROM public.object
    WHERE org_id = 'org_7968' AND graph_id = 'g_7968' AND name = 'twin') = 2,
  '9881: two same-name Objects both persist (a name is not an identity)');

-- ...and the `name` column is MUTABLE under a fixed key: this is the statement
-- the record projection emits for `EntityMutated op=rename`, and it must be
-- accepted by the schema without touching `node_key`.
UPDATE public.object SET name = 'twin-renamed'
 WHERE org_id = 'org_7968' AND graph_id = 'g_7968' AND id = 'obj-9881-a';

SELECT tests.assert(
  (SELECT count(*) FROM public.object
    WHERE org_id = 'org_7968' AND graph_id = 'g_7968'
      AND node_key = 'obj-9881-a' AND name = 'twin-renamed') = 1,
  '9881: a rename moves the name column and keeps the node_key');

-- ── 4. The carve-out CHECKS actually refuse a derived value ────────────────
INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
VALUES ('org_7968','g_7968','Point','01HX0000000000000000000001'),
       ('org_7968','g_7968','Source','https://example.test/7968'),
       ('org_7968','g_7968','Object','rec-schema-object'),
       ('org_7968','g_7968','Subject','rec-schema-subject'),
       ('org_7968','g_7968','Event','evt_7968')
ON CONFLICT DO NOTHING;

DO $$
BEGIN
  BEGIN
    INSERT INTO public.point (org_id, graph_id, node_key, id, content, props)
    VALUES ('org_7968','g_7968','01HX0000000000000000000001',
            '01HX0000000000000000000001','a claim', '{"confidence": 0.81}'::jsonb);
    RAISE EXCEPTION '7968: chk_point_props_no_derived did NOT fire';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;

-- 4a. The projection-owned lifecycle cache (`status`) is refused on BOTH
-- semantic tables. `Object` refused it from PR #8179; `Subject` did NOT until
-- the forward migration 20261014000001 (#8263) — §2.6 classifies the two
-- identically, so the asymmetry was an oversight. Each block's node_identity
-- row is seeded above, so the ONLY constraint that can reject the INSERT is the
-- props CHECK; if the CHECK does not fire, the P0002 sentinel escapes the
-- `check_violation` handler and this suite fails on the SPECIFIC assertion.
DO $$
BEGIN
  BEGIN
    INSERT INTO public.subject (org_id, graph_id, node_key, id, name, props)
    VALUES ('org_7968','g_7968','rec-schema-subject','rec-schema-subject',
            'rec-schema-subject','{"status":"superseded"}'::jsonb);
    RAISE EXCEPTION '8263: chk_subject_props_no_derived accepted `status`' USING ERRCODE = 'P0002';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;

-- 4a(ii). The forward migration REPLACES the constraint wholesale, so the OTHER
-- name it refuses must be pinned on the LIVE constraint (not just via the Python
-- union parse, which cannot see a shrinking re-declaration). ⚠️ `embedding` IS a
-- column on `subject` since `#13220` (`20261117000001`), so this asserts the
-- props-TAIL refusal specifically: the column exists AND a payload naming the
-- name in the open `props` bag is still refused (`chk_subject_props_no_derived`'s
-- `?|` test), which is what keeps the projection the only writer.
DO $$
BEGIN
  BEGIN
    INSERT INTO public.subject (org_id, graph_id, node_key, id, name, props)
    VALUES ('org_7968','g_7968','rec-schema-subject','rec-schema-subject',
            'rec-schema-subject','{"embedding":[0.1]}'::jsonb);
    RAISE EXCEPTION '8263: the forward ALTER re-opened `embedding` on subject.props' USING ERRCODE = 'P0002';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;

DO $$
BEGIN
  BEGIN
    INSERT INTO public.object (org_id, graph_id, node_key, id, name, props)
    VALUES ('org_7968','g_7968','rec-schema-object','rec-schema-object',
            'rec-schema-object','{"status":"live"}'::jsonb);
    RAISE EXCEPTION '8263: chk_object_props_no_derived accepted `status`' USING ERRCODE = 'P0002';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;

DO $$
BEGIN
  BEGIN
    INSERT INTO public.point (org_id, graph_id, node_key, id, content, baseline_source)
    VALUES ('org_7968','g_7968','01HX0000000000000000000002',
            '01HX0000000000000000000002','a claim','system-default');
    RAISE EXCEPTION '7968: chk_point_baseline_author_set did NOT fire';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;

DO $$
BEGIN
  BEGIN
    -- #15702 slice 2: the pin is `node_key = id` now, so a row whose `id`
    -- disagrees with its key is what this arm must catch.
    INSERT INTO public.source (org_id, graph_id, node_key, id, url)
    VALUES ('org_7968','g_7968','https://example.test/7968','src_elsewhere',
            'https://elsewhere.test/x');
    RAISE EXCEPTION '7968: chk_source_node_key_is_contract_key did NOT fire';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;

-- ── 4b. The (label, key) CHECKs refuse a NULL key column (the fail-open hole) ─
-- A bare `CHECK (node_key = <keycol>)` is SQL NULL — not FALSE — when the key
-- column is NULL, so the row was ACCEPTED and node_key resolved to nothing in
-- silence (review of PR #8179 P1). Each block seeds the matching node_identity
-- row first, so the ONLY constraint that can reject the row is the key pin —
-- if the CHECK is still fail-open the INSERT succeeds and the P0002 sentinel
-- escapes the `check_violation` handler, failing the suite.
INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
VALUES ('org_7968','g_7968','Source','s-null-url'),
       ('org_7968','g_7968','Event','e-null-eventid'),
       ('org_7968','g_7968','Session','sess-null-id'),
       ('org_7968','g_7968','Object','obj-null-name'),
       ('org_7968','g_7968','Subject','subj-null-name'),
       ('org_7968','g_7968','Point','p-null-id')
ON CONFLICT DO NOTHING;

DO $$
BEGIN
  BEGIN
    INSERT INTO public.source (org_id, graph_id, node_key, id, url)
    VALUES ('org_7968','g_7968','s-null-url','s-null-url', NULL);
    RAISE EXCEPTION '7968: source accepted a NULL url (fail-open key pin)' USING ERRCODE = 'P0002';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;

DO $$
BEGIN
  BEGIN
    INSERT INTO public.event (org_id, graph_id, node_key, event_id)
    VALUES ('org_7968','g_7968','e-null-eventid', NULL);
    RAISE EXCEPTION '7968: event accepted a NULL event_id (fail-open key pin)' USING ERRCODE = 'P0002';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;

DO $$
BEGIN
  BEGIN
    INSERT INTO public.session (org_id, graph_id, node_key, id)
    VALUES ('org_7968','g_7968','sess-null-id', NULL);
    RAISE EXCEPTION '7968: session accepted a NULL id (fail-open key pin)' USING ERRCODE = 'P0002';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;

-- ── `session.capture_redactions` is an INTEGER (#9264, #9602 review P2-1) ──
-- The narrowing is an `ALTER COLUMN … TYPE` inside a `DO` guard, and no schema
-- reader parses that form (`record_projection.table_columns()` and
-- `tests/test_record_schema_placement.parse_sql_columns()` both read
-- `CREATE TABLE` / `ADD COLUMN` only), so this assertion is the ONE automated
-- instrument that can see it: drop the ALTER, typo its guard predicate, or
-- widen the column back to `jsonb`, and every other pin stays green while every
-- `SessionRecorded` row is refused with `DatatypeMismatch` — the session row and
-- its redaction count silently absent, the receipt still reporting `ok: True`.
-- Precedent for a type pin: `20260906000001_graphs_deleted_at.sql:34-41`.
SELECT tests.assert(
  (SELECT data_type FROM information_schema.columns
    WHERE table_schema = 'public' AND table_name = 'session'
      AND column_name = 'capture_redactions') = 'integer',
  '9264: session.capture_redactions is integer, not jsonb');

-- #9881: the pin MOVED. `Object`/`Subject` are keyed by the stable `id`, and
-- `name` is an ordinary mutable column — so the fail-open shape to refuse is now
-- a NULL `id` (a bare `node_key = id` is SQL NULL, not FALSE, and would be
-- silently satisfied: the same hole #8179 P1 closed for `name`).
DO $$
BEGIN
  BEGIN
    INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
    VALUES ('org_7968','g_7968','Object','obj-null-id')
    ON CONFLICT DO NOTHING;
    INSERT INTO public.object (org_id, graph_id, node_key, id, name)
    VALUES ('org_7968','g_7968','obj-null-id', NULL, 'a name cannot save it');
    RAISE EXCEPTION '9881: object accepted a NULL id (fail-open key pin)' USING ERRCODE = 'P0002';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;

DO $$
BEGIN
  BEGIN
    INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
    VALUES ('org_7968','g_7968','Subject','subj-null-id')
    ON CONFLICT DO NOTHING;
    INSERT INTO public.subject (org_id, graph_id, node_key, id, name)
    VALUES ('org_7968','g_7968','subj-null-id', NULL, 'a name cannot save it');
    RAISE EXCEPTION '9881: subject accepted a NULL id (fail-open key pin)' USING ERRCODE = 'P0002';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;

-- #9881 KEPT this pin from #8179 P1: the key moved, the name did not become
-- optional. `name IS NOT NULL` still holds in the new CHECK, and a schema that
-- dropped it would let a rename blank the only human-readable handle a record
-- has — an Object you can no longer name.
DO $$
BEGIN
  BEGIN
    INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
    VALUES ('org_7968','g_7968','Object','obj-null-name')
    ON CONFLICT DO NOTHING;
    INSERT INTO public.object (org_id, graph_id, node_key, id, name)
    VALUES ('org_7968','g_7968','obj-null-name','obj-null-name', NULL);
    RAISE EXCEPTION '9881: object accepted a NULL name (a record with no handle)' USING ERRCODE = 'P0002';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;

DO $$
BEGIN
  BEGIN
    INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
    VALUES ('org_7968','g_7968','Subject','subj-null-name')
    ON CONFLICT DO NOTHING;
    INSERT INTO public.subject (org_id, graph_id, node_key, id, name)
    VALUES ('org_7968','g_7968','subj-null-name','subj-null-name', NULL);
    RAISE EXCEPTION '9881: subject accepted a NULL name (a record with no handle)' USING ERRCODE = 'P0002';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;

-- ...and a NAME-KEYED row is refused outright: `node_key = name` is the shape
-- this migration removes, and a schema that still accepted it would let a rename
-- move the key behind the projection's back.
DO $$
BEGIN
  BEGIN
    INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
    VALUES ('org_7968','g_7968','Object','a-name-not-an-id')
    ON CONFLICT DO NOTHING;
    INSERT INTO public.object (org_id, graph_id, node_key, id, name)
    VALUES ('org_7968','g_7968','a-name-not-an-id','obj-real-id','a-name-not-an-id');
    RAISE EXCEPTION '9881: object accepted node_key = name while its id was something else'
      USING ERRCODE = 'P0002';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;

DO $$
BEGIN
  BEGIN
    INSERT INTO public.point (org_id, graph_id, node_key, id, content)
    VALUES ('org_7968','g_7968','p-null-id', NULL, 'a claim');
    RAISE EXCEPTION '7968: point accepted a NULL id (fail-open key pin)' USING ERRCODE = 'P0002';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;

-- The valid rows the rest of the suite needs (as service_role: the write path).
SET ROLE service_role;
INSERT INTO public.point (org_id, graph_id, node_key, id, content)
VALUES ('org_7968','g_7968','01HX0000000000000000000001',
        '01HX0000000000000000000001','a claim')
ON CONFLICT DO NOTHING;
INSERT INTO public.source (org_id, graph_id, node_key, id, url)
VALUES ('org_7968','g_7968','https://example.test/7968','https://example.test/7968',
        'https://example.test/7968')
ON CONFLICT DO NOTHING;
INSERT INTO public.object (org_id, graph_id, node_key, id, name, object_kind)
VALUES ('org_7968','g_7968','rec-schema-object','rec-schema-object',
        'rec-schema-object','other')
ON CONFLICT DO NOTHING;
-- ⛔ #15734: `node_key` is the row's `id` now, so the fixture names it — the
-- CHECK is `id IS NOT NULL AND event_id IS NOT NULL AND node_key = id`, and a
-- row that sets only the (mirrored) `event_id` is no longer a legal row.
INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_kind, content)
VALUES ('org_7968','g_7968','evt_7968','evt_7968','evt_7968','decision','an occurrence')
ON CONFLICT DO NOTHING;
RESET ROLE;

-- A relation whose target does not exist must be refused by the composite FK.
DO $$
BEGIN
  BEGIN
    INSERT INTO public.relation (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key)
    VALUES ('org_7968','g_7968','aboutObject','Point','01HX0000000000000000000001',
            'Object','no-such-object');
    RAISE EXCEPTION '7968: the relation composite FK did NOT fire';
  EXCEPTION WHEN foreign_key_violation THEN NULL;
  END;
END $$;

-- A relation whose endpoints exist is accepted, and is idempotent by key.
SET ROLE service_role;
INSERT INTO public.relation (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, confidence)
VALUES ('org_7968','g_7968','IMPL','Point','01HX0000000000000000000001',
        'Object','rec-schema-object', 0.85);
RESET ROLE;
SELECT tests.assert(
  (SELECT count(*) FROM public.relation WHERE org_id='org_7968') = 1,
  '7968: a (label, key)-endpointed relation with existing endpoints is accepted');

-- ── 5. The journal is append-only (S1) ─────────────────────────────────────
SET ROLE service_role;
INSERT INTO public.journal_event (org_id, graph_id, seq, event_type, node_label, node_key, payload)
VALUES ('org_7968','g_7968', 1, 'PointAdded', 'Point',
        '01HX0000000000000000000001', '{"type":"PointAdded","ts":"2026-10-12T00:00:00Z"}'::jsonb);
RESET ROLE;

DO $$
BEGIN
  BEGIN
    UPDATE public.journal_event SET event_type = 'Tampered' WHERE org_id = 'org_7968';
    -- The sentinel MUST carry a DIFFERENT errcode from the trigger's bare
    -- RAISE EXCEPTION (SQLSTATE P0001 = raise_exception). Catching
    -- `raise_exception` while the sentinel also raises P0001 swallowed BOTH
    -- paths and made this assertion vacuous (review of PR #8179 P1). The
    -- sentinel is P0002 (the repo convention), so it escapes the handler and
    -- the block fails when the trigger does NOT fire.
    RAISE EXCEPTION '7968: the journal_event append-only trigger did NOT fire on UPDATE' USING ERRCODE = 'P0002';
  EXCEPTION WHEN raise_exception THEN NULL;
  END;
END $$;

DO $$
BEGIN
  BEGIN
    DELETE FROM public.journal_event WHERE org_id = 'org_7968';
    RAISE EXCEPTION '7968: the journal_event append-only trigger did NOT fire on DELETE' USING ERRCODE = 'P0002';
  EXCEPTION WHEN raise_exception THEN NULL;
  END;
END $$;

SELECT tests.assert(
  (SELECT count(*) FROM public.record_event_stream WHERE org_id = 'org_7968') = 1,
  '7968: the record event stream exposes the journal relationally');

-- ── 6. Tenancy / RLS (S7) ──────────────────────────────────────────────────
SELECT tests.assert(
  (SELECT count(*) FROM pg_class
   WHERE relname IN ('node_identity','journal_event','source','event','session',
                     'object','subject','point','relation')
     AND relkind = 'r' AND relrowsecurity) = 9,
  '7968: every new data-plane table has RLS ENABLED');

SELECT tests.assert(
  (SELECT count(*) FROM pg_policies
   WHERE schemaname='public'
     AND tablename IN ('node_identity','journal_event','source','event','session',
                       'object','subject','point','relation')) = 27,
  '7968: every new table carries the org-read policy, the service_role policy and (R6) the app role''s tenant policy');

-- auth.rsuperuser-only: SET ROLE then read with a DIFFERENT org GUC -> nothing.
SET ROLE service_role;
INSERT INTO public.organizations (id, name, graph_name)
VALUES ('org_7968_other', 'record-schema-test-other', 'other') ON CONFLICT (id) DO NOTHING;
RESET ROLE;

SET ROLE authenticated;
SET app.current_org_id = 'org_7968_other';
SELECT tests.assert(
  (SELECT count(*) FROM public.point) = 0,
  '7968: a cross-tenant read returns nothing (RLS is the boundary)');
SET app.current_org_id = 'org_7968';
SELECT tests.assert(
  (SELECT count(*) FROM public.point) = 1,
  '7968: the owning tenant reads its own row');
-- (the writes are refused for `authenticated`: SELECT-only grant + no write policy)
DO $$
BEGIN
  BEGIN
    INSERT INTO public.point (org_id, graph_id, node_key, id, content)
    VALUES ('org_7968','g_7968','01HX0000000000000000000009',
            '01HX0000000000000000000009','sneaky');
    RAISE EXCEPTION '7968: authenticated was able to write the record directly';
  EXCEPTION WHEN insufficient_privilege THEN NULL;
  END;
END $$;
RESET ROLE;

-- ── 6b. The §9.1 narrative home (#9555, R7) ───────────────────────────────
-- The narrative is TEXT in Postgres, not a node (§9.1). This block pins that
-- the home exists, is a tenancy surface like the other nine, and that the two
-- things a narrative must not be able to do — dangle off no TENANT GRAPH, or be
-- read across a tenant boundary — are refused by the DATABASE rather than by a
-- convention in Python. (It deliberately does NOT require a `public.session` row:
-- the FK anchors on the graph, and §9.4's own delete path removes the session
-- row before the narrative, so a session-scoped FK would abort the batch — the
-- assertion further down pins the survival.)
SELECT tests.assert(
  (SELECT count(*) FROM pg_class
   WHERE relname = 'session_narrative' AND relkind = 'r' AND relrowsecurity) = 1,
  '9555: the narrative home exists with RLS ENABLED');

SELECT tests.assert(
  (SELECT count(*) FROM pg_policies
   WHERE schemaname = 'public' AND tablename = 'session_narrative'
     AND policyname IN ('session_narrative_read_org',
                        'session_narrative_service_role_all')) = 2,
  '9555: the narrative home carries the org-read and service_role policies');

-- R6 (#9554) creates `tortoise_record_app`, and that migration IS in this tree:
-- the harness applies ALL migrations in order, so the role exists and both sides
-- of this equality are 1. It stays an equality rather than a hardcoded 1 on
-- purpose — it reds if the policy appears without the role, or the role without
-- the policy, which a literal would not.
SELECT tests.assert(
  (SELECT count(*) FROM pg_policies
   WHERE schemaname = 'public' AND tablename = 'session_narrative'
     AND policyname = 'session_narrative_app_tenant')
  = (SELECT count(*) FROM pg_roles WHERE rolname = 'tortoise_record_app'),
  '9555: the app-role policy exists iff the role R6 creates exists');

SET ROLE service_role;
INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
VALUES ('org_7968','g_7968','Session','s_9555') ON CONFLICT DO NOTHING;
INSERT INTO public.session (org_id, graph_id, node_key, id)
VALUES ('org_7968','g_7968','s_9555','s_9555') ON CONFLICT DO NOTHING;
INSERT INTO public.session_narrative
  (org_id, graph_id, session_id, narrative, summary, capture_redactions, turn_count)
VALUES ('org_7968','g_7968','s_9555','the arc','a capture', 3, 2);
RESET ROLE;

-- ⛔ The narrative row does NOT depend on the session row: the `public.session`
-- row is deleted and the narrative survives. This is the regression pin — a
-- foreign key into `public.session` made the WHOLE record batch abort on a
-- capture whose transcript Source names a session row that is not written yet,
-- so the FK anchors on the GRAPH instead.
SET ROLE service_role;
DELETE FROM public.session WHERE org_id = 'org_7968' AND graph_id = 'g_7968'
   AND node_key = 's_9555';
SELECT tests.assert(
  (SELECT count(*) FROM public.session_narrative WHERE session_id = 's_9555') = 1,
  '9555: the narrative survives its session row going away (the FK anchors on the graph)');
RESET ROLE;

-- A narrative for a GRAPH the record does not hold is refused (the FK, not a
-- convention): the tenancy anchor is real, so a row cannot exist outside a
-- tenant graph.
SET ROLE service_role;
DO $$
BEGIN
  BEGIN
    INSERT INTO public.session_narrative (org_id, graph_id, session_id, narrative)
    VALUES ('org_7968','g_missing','s_x','orphan');
    RAISE EXCEPTION '9555: a narrative was accepted for a graph the record does not hold';
  EXCEPTION WHEN foreign_key_violation THEN NULL;
  END;
END $$;
RESET ROLE;

-- The redaction count is a COUNT: the schema refuses a negative one.
SET ROLE service_role;
DO $$
BEGIN
  BEGIN
    UPDATE public.session_narrative SET capture_redactions = -1
     WHERE org_id = 'org_7968' AND graph_id = 'g_7968' AND session_id = 's_9555';
    RAISE EXCEPTION '9555: a negative redaction count was accepted';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
END $$;
RESET ROLE;

-- Tenancy: the narrative is readable by its own tenant and invisible across the
-- boundary — the same pair #7968 asserts for `point`.
SET ROLE authenticated;
SET app.current_org_id = 'org_7968';
SELECT tests.assert(
  (SELECT count(*) FROM public.session_narrative WHERE session_id = 's_9555') = 1,
  '9555: the owning tenant reads its own narrative');
SET app.current_org_id = 'org_7968_other';
SELECT tests.assert(
  (SELECT count(*) FROM public.session_narrative) = 0,
  '9555: a cross-tenant read of the narrative returns nothing');
RESET ROLE;

-- `authenticated` is SELECT-only, like every other record table: the write path
-- is #7951. A direct write must be refused by privilege, not by convention.
SET ROLE authenticated;
SET app.current_org_id = 'org_7968';
DO $$
BEGIN
  BEGIN
    INSERT INTO public.session_narrative (org_id, graph_id, session_id, narrative)
    VALUES ('org_7968','g_7968','s_sneaky','sneaky');
    RAISE EXCEPTION '9555: authenticated was able to write the narrative directly';
  EXCEPTION WHEN insufficient_privilege THEN NULL;
  END;
END $$;
RESET ROLE;

-- ── 7. Clean up (the harness spot-checks for leftovers afterwards) ─────────
-- The journal is append-only; the ONE production path that erases a tenant
-- is the SECURITY DEFINER RPC `purge_org_record` (migration 20261012000005)
-- — exactly what `purge_org_control_plane` calls. It sets
-- app.record_journal_purge transaction-locally, so this exercises the real
-- erasure path end to end rather than hand-setting the GUC.
SET ROLE service_role;
SELECT public.purge_org_record('org_7968');
SELECT public.purge_org_record('org_7968_other');
RESET ROLE;
SELECT tests.assert(
  (SELECT count(*) FROM public.point WHERE org_id = 'org_7968') = 0,
  '7968: purge_org_record cascaded the tenant from organizations');
SELECT tests.assert(
  (SELECT count(*) FROM public.journal_event WHERE org_id = 'org_7968') = 0,
  '7968: purge_org_record cascaded the append-only journal');
SELECT tests.assert(
  (SELECT count(*) FROM public.session_narrative WHERE org_id = 'org_7968') = 0,
  '9555: purge_org_record cascaded the tenant out of session_narrative');

-- The RPC is the ONLY caller allowed to set the purge flag: an
-- authenticated session must not be able to execute it (nor, therefore, to
-- erase a tenant).
SET ROLE authenticated;
DO $$
BEGIN
  BEGIN
    PERFORM public.purge_org_record('org_7968_other');
    RAISE EXCEPTION '7968: authenticated could execute purge_org_record' USING ERRCODE = 'P0002';
  EXCEPTION WHEN insufficient_privilege THEN NULL;
  END;
END $$;
RESET ROLE;
