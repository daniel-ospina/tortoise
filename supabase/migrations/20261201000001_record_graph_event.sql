-- ============================================================================
-- Migration 20261201000001: the change feed's RECORD HOME — `public.graph_event`
-- ----------------------------------------------------------------------------
-- #13094, step 1 of the store re-home recorded on the issue (comment 7065026251)
-- and in `docs/evidence/13094-graphevent/README.md` §7.
--
-- WHAT THIS TABLE IS. A record home for the change feed (`:GraphEvent` nodes).
-- It mirrors the NODE's five properties — `seq`, `ts`, `type`, `event_id`,
-- `payload` — plus the two tenancy columns every record table carries.
--
-- ⛔ WHAT IT IS NOT, AND EACH `NOT` IS A REFUSAL THAT WAS MEASURED:
--
--   1. NOT `public.journal_event`. The cheap answer the issue body hoped for
--      ("the move may be a feed re-pointing") is refuted three ways, two of them
--      executed in `tests/test_13094_graphevent_home.py`: a payload-only emit
--      writes a `:GraphEvent` row and NO journal row at all (`_emit_event`
--      returns before the JSONL half when it carries no point/id/turns);
--      `journal_event.seq` is the REPLAY journal's ordinal while
--      `:GraphEvent.seq` is the change feed's own allocator — a conflation
--      `20261116000001_record_cursor_allocator.sql`'s header forbids in so many
--      words ("It does NOT authorise `:GraphEvent` to change coordinate");
--      and `journal_event` has no `event_id` at all.
--   2. NOT a projection table. It is deliberately ABSENT from
--      `record_projection.NODE_TABLES` and from `public.node_identity`'s label
--      `CHECK`. A record-sourced rebuild materialises `NODE_TABLES` labels INTO
--      the graph (`cache_projection.read_record_view` → `rebuild_from_record`),
--      so putting `:GraphEvent` there would make a rebuild RESURRECT the shape —
--      and `#4664` establishes the opposite invariant: a rebuild does not replay
--      `:GraphEvent` rows, it comes back EMPTY and carries only the watermark
--      (`event_store.capture_watermark` → `reestablish_watermark`).
--   3. NOT a `cache_tier` flip. `cache_tier` is a column on `public.point` and
--      `read_record_view` applies the tier predicate only for that table, so a
--      `record_only` row needs a record table to live in. This is that table;
--      the tier predicate is a separate mechanism and is not used for a store.
--
-- THE KEY CONTRACT IS THE STORE'S OWN, not the graph's RAM layout.
-- `PRIMARY KEY (org_id, graph_id, event_id)` — `event_id` is the node's identity
-- and the dedupe key every store reader already assumes (the unique constraint
-- `tortoise_ge_uid` in `event_store.ensure_event_schema`, the app-side pre-check
-- in `append_event`, and `read_after`'s page dedupe). `seq` gets a plain INDEX,
-- not a unique constraint, for the same reason the graph has an index and not a
-- constraint: `seq` is an ORDERING COORDINATE, and `read_after` dedupes a
-- repeated `(seq, event_id)` pair app-side. A unique `seq` here would make the
-- mirror refuse a row the graph accepted, i.e. invent a coverage hole in the
-- name of tidiness.
--
-- `ts` IS `timestamptz` ON PURPOSE. The graph stores it as an ISO-8601 string;
-- the record's retention/purge readers compare instants, and a text column
-- would push that comparison into application code. A `ts` that Postgres cannot
-- parse is REFUSED by the column (22P02), recorded as a named mirror deficit by
-- `tortoise/event_record.py`, and the graph stays the authority — no loss.
--
-- THE GRAPH REMAINS THE AUTHORITY AT THIS MIGRATION'S HEAD. Nothing reads this
-- table on the serving path yet: `event_store.read_after` still reads the graph,
-- and the cutover that flips it is steps 3–5 of the route, gated on
-- `event_record.compare()` proving the record covers the graph's whole range in
-- the same process. This file creates the home; it moves no bytes.
--
-- ⛔ OUT OF SCOPE AND UNTOUCHED: no cap and no retention change (#13084), no
-- bound on `journal_event` (#9025), no per-graph node-count rule (#11758), and
-- no MCP/SDK surface change.
--
-- Re-apply safe by construction: `CREATE TABLE/INDEX IF NOT EXISTS`, `DROP
-- POLICY IF EXISTS` before each `CREATE POLICY`, and the role guard below.
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.graph_event (
    org_id      text NOT NULL,
    graph_id    text NOT NULL,
    -- The change feed's own allocator coordinate (`event_store.next_seq`).
    -- `>= 0` rather than `> 0`: the store's own domain is `0 .. 2**53-1`
    -- (`event_store.MAX_SEQ`) and `next_seq` hands out its first value as `1`,
    -- but `reestablish_watermark` carries a value the allocator may report as
    -- `0` for a brand-new graph, and refusing an in-domain value here would make
    -- the mirror drop a row the graph holds.
    seq         bigint NOT NULL CHECK (seq >= 0),
    ts          timestamptz NOT NULL,
    type        text NOT NULL CHECK (type <> ''),
    event_id    text NOT NULL CHECK (event_id <> ''),
    payload     jsonb NOT NULL DEFAULT '{}'::jsonb,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, graph_id, event_id),
    FOREIGN KEY (org_id, graph_id) REFERENCES public.graphs (org_id, id) ON DELETE CASCADE
);
COMMENT ON TABLE public.graph_event IS
    'The change feed''s record home (#13094): one row per :GraphEvent node, mirroring its five properties (seq, ts, type, event_id, payload). NOT a projection — a rebuild must leave this shape EMPTY and carry only the watermark (#4664), which is why this table is absent from NODE_TABLES and from node_identity. PK is the STORE''s identity (event_id, the dedupe key every reader already assumes); seq is an ordering coordinate with a plain index, exactly as the graph has an index and not a constraint.';

-- Ordered range scan — the ONE serving shape the census found (16 reader sites,
-- 1 row-producing, and it is `seq > cursor ORDER BY seq LIMIT n`). The
-- `(org_id, graph_id, seq)` prefix is what the tenancy predicate leaves behind.
CREATE INDEX IF NOT EXISTS idx_graph_event_seq
    ON public.graph_event (org_id, graph_id, seq);
-- The type-filtered variant of the same page (`read_after(types=…)`), which the
-- graph serves from its `seq` index plus a filter; here the filter can be part
-- of the key without a second statement.
CREATE INDEX IF NOT EXISTS idx_graph_event_type_seq
    ON public.graph_event (org_id, graph_id, type, seq);
-- Retention (`purge_expired`) and the backup footprint reader order by `ts`.
CREATE INDEX IF NOT EXISTS idx_graph_event_ts
    ON public.graph_event (org_id, graph_id, ts);

-- ── The tenancy boundary, declared HERE so the table is never unpoliced ─────
-- Same two policies, same grants and the same asymmetry as
-- `20261025000001_record_tenancy_role_and_guc.sql` declares for the nine record
-- tables: the application role is scoped by the GUC, `authenticated` is
-- SELECT-only through the RLS predicate, and `service_role` is the bypass the
-- single write path uses. Declared in this file rather than by editing the
-- tenancy migration because migrations are append-only history (#1095).
ALTER TABLE public.graph_event ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS graph_event_read_org ON public.graph_event;
CREATE POLICY graph_event_read_org ON public.graph_event
    FOR SELECT TO authenticated
    USING (org_id = current_setting('app.current_org_id', true));

DROP POLICY IF EXISTS graph_event_service_role_all ON public.graph_event;
CREATE POLICY graph_event_service_role_all ON public.graph_event
    FOR ALL TO service_role
    USING (true) WITH CHECK (true);

-- ── The application role's policy, and the grants ────────────────────────
-- The MIRROR writes through `tortoise_record_app`, so this is the policy its
-- INSERT is checked against — and its absence is a REFUSAL, not a silent no-op:
-- measured on a real Postgres, an app-role insert against this table with the
-- grant but no policy raised `InsufficientPrivilege: new row violates row-level
-- security policy`. The predicate is `journal_event_app_tenant`'s, so the two
-- halves of the feed's tenancy cannot disagree.
--
-- `public.journal_event`'s grant is the model, and its reason applies verbatim:
-- the feed is append-only, so SELECT+INSERT and NO update/delete. The graph is
-- still the authority, so an erasure is the cascade's job, not this role's.
--
-- ⛔ THE MISSING ROLE IS A REFUSAL, NOT A SKIP (review round 6, P3-1). This file's
-- first cut guarded the whole block on the role's existence so it could apply on
-- a container whose tenancy migration had not run — and that is the wrong trade
-- here: a table with no app-role policy is a tenancy hole the census cannot see
-- (`test_record_tenancy_guc` reads migration TEXT, so it is green on both shapes),
-- and the feed would fail closed only later, one refused INSERT at a time, as a
-- deficit nobody traced back to a skipped grant. `20261116000001_record_cursor_
-- allocator.sql` — the sibling record table added in its own file, for the same
-- append-only-history reason — already chose the opposite and said why, and two
-- siblings taking opposite shapes is how the third gets decided by whoever reads it
-- last. So this file RAISEs, like that one.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tortoise_record_app') THEN
        RAISE EXCEPTION 'tortoise_record_app does not exist — apply '
            '20261025000001_record_tenancy_role_and_guc.sql before this file';
    END IF;
    DROP POLICY IF EXISTS graph_event_app_tenant ON public.graph_event;
    CREATE POLICY graph_event_app_tenant ON public.graph_event
        FOR ALL TO tortoise_record_app
        USING (org_id = current_setting('app.current_org_id', true))
        WITH CHECK (org_id = current_setting('app.current_org_id', true));
    EXECUTE 'GRANT SELECT, INSERT ON public.graph_event TO tortoise_record_app';
END $$;

-- `authenticated` is SELECT-only: every write goes through the single write path
-- (#7951, Interface C). RLS is the tenancy boundary; the grant is the second
-- lock on the same door.
-- ⚠️ THIS guard cannot SKIP: its `IF` arm is always TRUE when reached, so the block
-- runs on EVERY apply and only its FALSE branch is the dead half. The block is the
-- DOCUMENTATION of an unconditional REVOKE/GRANT, never a skip: `anon`/`authenticated`
-- belong to the PLATFORM (Supabase provisions them), while `tortoise_record_app` is
-- created by this record's own migration history — so a host without the Supabase roles
-- has no browser-facing door to lose, and one without the app role has a record nobody
-- can write. Those GRANTs are not what makes this file applyable: ⛔ the two
-- `CREATE POLICY … TO authenticated` / `… TO service_role` statements ABOVE are
-- unguarded, so a host without those roles fails there, before this block runs — which
-- is exactly why `IF EXISTS (… 'authenticated')` is always TRUE when reached, and why
-- the REVOKE/GRANT are in effect UNCONDITIONAL. (An earlier cut of this comment claimed
-- the guard was what kept the file applyable on a plain Postgres — it cannot be, and
-- measured Postgres answers `role "authenticated" does not exist` for an unguarded
-- `CREATE POLICY … TO` just as it does for the GRANT; round-29 review, P3. A later cut
-- turned that into "this guard IS a skip, deliberately", then into "this guard's `IF`
-- arm cannot FIRE / dead code, not a branch" — an always-TRUE `IF` FIRES on every
-- apply, so it is the FALSE branch that is dead, never the code; reviewed twice, P3
-- each time, on 919a666c6d and 32ed098e93.) Every in-tree applier
-- pre-creates the roles (`tests/test_9078…::_PREAMBLE`,
-- `supabase/tests/pglite/validate.mjs`), which is the actual requirement.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        EXECUTE 'REVOKE ALL ON public.graph_event FROM anon, authenticated, public';
        EXECUTE 'GRANT SELECT ON public.graph_event TO authenticated';
    END IF;
END $$;
