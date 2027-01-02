-- ============================================================================
-- Migration 20261231240000: shared cross-machine coordination for hosted Fly
-- machines (#17954)
-- ----------------------------------------------------------------------------
-- The hosted API runs more than one Fly machine (and may run more than one
-- uvicorn worker). Two pieces of coordination state cannot stay process-local:
--
--   1. `public.hosted_coordination_kv` — short-lived single-use state such as
--      the GitHub OAuth CSRF `state` register. Previously `_GITHUB_STATES`, an
--      in-memory dict: a callback landing on another machine answered 404
--      because that machine never saw the state.
--   2. `public.hosted_coordination_locks` — mutual exclusion and periodic-task
--      leases (`pg_advisory_lock` cannot be used through PostgREST because a
--      session-level lock would be bound to a pooled HTTP connection that is
--      not kept for the whole request). A row with an expiry implements both a
--      mutex and a lease: the winner is decided by the table's PRIMARY KEY and
--      a single atomic UPSERT, never by a read-then-write.
--
-- Both are deliberately narrow and bounded:
--   * values carry no secrets beyond what the caller already stores in the
--     control plane (the OAuth `state` payload is org id + login + created_at);
--   * expired rows are pruned in bounded batches (LIMIT) inside the write RPCs,
--     so a steady stream cannot grow either table without limit;
--   * every RPC is service_role-only (SECURITY DEFINER + pinned search_path),
--     matching the connector-sync-queue migration's posture.
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.hosted_coordination_kv (
    scope       text NOT NULL CHECK (btrim(scope) <> ''),
    kv_key      text NOT NULL CHECK (btrim(kv_key) <> ''),
    value       jsonb NOT NULL,
    expires_at  timestamptz NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, kv_key)
);

CREATE INDEX IF NOT EXISTS idx_hosted_coordination_kv_expires
    ON public.hosted_coordination_kv (expires_at);

-- Idempotent CHECK addition (a re-run of an earlier revision of this version
-- would have created the table without it; CREATE TABLE IF NOT EXISTS is a
-- no-op for an existing table).
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint c
          JOIN pg_class t ON t.oid = c.conrelid
          JOIN pg_namespace n ON n.oid = t.relnamespace
         WHERE n.nspname = 'public'
           AND t.relname = 'hosted_coordination_kv'
           AND c.conname = 'hosted_coordination_kv_value_not_json_null'
    ) THEN
        ALTER TABLE public.hosted_coordination_kv
            ADD CONSTRAINT hosted_coordination_kv_value_not_json_null
            CHECK (value <> 'null'::jsonb);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS public.hosted_coordination_locks (
    lock_key    text PRIMARY KEY CHECK (btrim(lock_key) <> ''),
    owner       text NOT NULL CHECK (btrim(owner) <> ''),
    acquired_at timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_hosted_coordination_locks_expires
    ON public.hosted_coordination_locks (expires_at);

ALTER TABLE public.hosted_coordination_kv ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS hosted_coordination_kv_service_role_all
    ON public.hosted_coordination_kv;
CREATE POLICY hosted_coordination_kv_service_role_all
    ON public.hosted_coordination_kv
    FOR ALL TO service_role USING (true) WITH CHECK (true);

ALTER TABLE public.hosted_coordination_locks ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS hosted_coordination_locks_service_role_all
    ON public.hosted_coordination_locks;
CREATE POLICY hosted_coordination_locks_service_role_all
    ON public.hosted_coordination_locks
    FOR ALL TO service_role USING (true) WITH CHECK (true);

REVOKE ALL ON TABLE public.hosted_coordination_kv FROM public, anon, authenticated;
GRANT ALL ON TABLE public.hosted_coordination_kv TO service_role;
REVOKE ALL ON TABLE public.hosted_coordination_locks FROM public, anon, authenticated;
GRANT ALL ON TABLE public.hosted_coordination_locks TO service_role;

-- Write/refresh a short-lived value. Bounded prune first so the table stays
-- proportional to the live window, not to total writes.
CREATE OR REPLACE FUNCTION public.hosted_kv_put(
    p_scope text,
    p_key text,
    p_value jsonb,
    p_ttl_s integer
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_now timestamptz := now();
BEGIN
    IF p_scope IS NULL OR btrim(p_scope) = '' THEN
        RAISE EXCEPTION 'hosted_kv_put: scope is required';
    END IF;
    IF p_key IS NULL OR btrim(p_key) = '' THEN
        RAISE EXCEPTION 'hosted_kv_put: key is required';
    END IF;
    IF p_value IS NULL THEN
        RAISE EXCEPTION 'hosted_kv_put: value is required';
    END IF;
    IF p_ttl_s IS NULL OR p_ttl_s <= 0 THEN
        RAISE EXCEPTION 'hosted_kv_put: ttl must be positive';
    END IF;
    DELETE FROM public.hosted_coordination_kv
     WHERE (scope, kv_key) IN (
        SELECT scope, kv_key
          FROM public.hosted_coordination_kv
         WHERE expires_at <= v_now
         ORDER BY expires_at
         LIMIT 200
         FOR UPDATE SKIP LOCKED
     );
    INSERT INTO public.hosted_coordination_kv AS kv
        (scope, kv_key, value, expires_at, created_at)
    VALUES
        (p_scope, p_key, p_value,
         v_now + make_interval(secs => p_ttl_s), v_now)
    ON CONFLICT (scope, kv_key) DO UPDATE
       SET value = EXCLUDED.value,
           expires_at = EXCLUDED.expires_at,
           created_at = EXCLUDED.created_at;
END;
$$;

-- Atomically take and delete a value. One DELETE ... RETURNING decides the
-- single-use winner across machines; a concurrent consumer gets NULL.
CREATE OR REPLACE FUNCTION public.hosted_kv_consume(
    p_scope text,
    p_key text
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_value jsonb;
BEGIN
    IF p_scope IS NULL OR p_key IS NULL THEN
        RETURN NULL;
    END IF;
    DELETE FROM public.hosted_coordination_kv
     WHERE scope = p_scope
       AND kv_key = p_key
       AND expires_at > now()
    RETURNING value INTO v_value;
    RETURN v_value;
END;
$$;

CREATE OR REPLACE FUNCTION public.hosted_kv_get(
    p_scope text,
    p_key text
)
RETURNS jsonb
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
    SELECT kv.value
      FROM public.hosted_coordination_kv kv
     WHERE kv.scope = p_scope
       AND kv.kv_key = p_key
       AND kv.expires_at > now();
$$;

-- Acquire or renew a lease. `ON CONFLICT ... DO UPDATE ... WHERE` is the whole
-- mutual-exclusion mechanism: a live row held by another owner is left
-- untouched, so the statement affects zero rows and the function answers FALSE.
CREATE OR REPLACE FUNCTION public.hosted_lock_acquire(
    p_key text,
    p_owner text,
    p_ttl_s integer
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_now timestamptz := now();
    v_expires timestamptz;
    applied boolean;
BEGIN
    IF p_key IS NULL OR btrim(p_key) = '' THEN
        RETURN false;
    END IF;
    IF p_owner IS NULL OR btrim(p_owner) = '' THEN
        RETURN false;
    END IF;
    IF p_ttl_s IS NULL OR p_ttl_s <= 0 THEN
        RETURN false;
    END IF;
    v_expires := v_now + make_interval(secs => p_ttl_s);
    DELETE FROM public.hosted_coordination_locks
     WHERE lock_key IN (
        SELECT lock_key
          FROM public.hosted_coordination_locks
         WHERE expires_at <= v_now
         ORDER BY expires_at
         LIMIT 200
         FOR UPDATE SKIP LOCKED
     );
    INSERT INTO public.hosted_coordination_locks AS l
        (lock_key, owner, acquired_at, expires_at)
    VALUES
        (p_key, p_owner, v_now, v_expires)
    ON CONFLICT (lock_key) DO UPDATE
       SET owner = EXCLUDED.owner,
           acquired_at = EXCLUDED.acquired_at,
           expires_at = EXCLUDED.expires_at
     WHERE l.expires_at <= v_now OR l.owner = EXCLUDED.owner
    RETURNING true INTO applied;
    RETURN COALESCE(applied, false);
END;
$$;

-- Renew a lease this owner still holds (heartbeat for a long critical section
-- or a long-running daemon pass). A lost lease answers FALSE so the caller can
-- stop assuming mutual exclusion.
CREATE OR REPLACE FUNCTION public.hosted_lock_renew(
    p_key text,
    p_owner text,
    p_ttl_s integer
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_now timestamptz := now();
    v_applied boolean;
BEGIN
    IF p_key IS NULL OR btrim(p_key) = '' THEN
        RETURN false;
    END IF;
    IF p_owner IS NULL OR btrim(p_owner) = '' THEN
        RETURN false;
    END IF;
    IF p_ttl_s IS NULL OR p_ttl_s <= 0 THEN
        RETURN false;
    END IF;
    UPDATE public.hosted_coordination_locks
       SET expires_at = v_now + make_interval(secs => p_ttl_s)
     WHERE lock_key = p_key
       AND owner = p_owner
       AND expires_at > v_now
    RETURNING true INTO v_applied;
    RETURN COALESCE(v_applied, false);
END;
$$;

-- Release only a lease this owner still holds; a stale holder cannot release
-- a newer owner's lease.
CREATE OR REPLACE FUNCTION public.hosted_lock_release(
    p_key text,
    p_owner text
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_deleted boolean;
BEGIN
    IF p_key IS NULL OR p_owner IS NULL THEN
        RETURN false;
    END IF;
    DELETE FROM public.hosted_coordination_locks
     WHERE lock_key = p_key
       AND owner = p_owner
    RETURNING true INTO v_deleted;
    RETURN COALESCE(v_deleted, false);
END;
$$;

COMMENT ON TABLE public.hosted_coordination_kv IS
    'Short-lived shared coordination values for hosted multi-machine/multi-worker (#17954): OAuth CSRF state, etc. service_role only.';
COMMENT ON TABLE public.hosted_coordination_locks IS
    'Lease-backed shared locks for hosted multi-machine/multi-worker (#17954). Atomic acquire via PK upsert; expires at TTL. service_role only.';

REVOKE ALL ON FUNCTION public.hosted_kv_put(text, text, jsonb, integer)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.hosted_kv_put(text, text, jsonb, integer)
    TO service_role;

REVOKE ALL ON FUNCTION public.hosted_kv_consume(text, text)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.hosted_kv_consume(text, text)
    TO service_role;

REVOKE ALL ON FUNCTION public.hosted_kv_get(text, text)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.hosted_kv_get(text, text)
    TO service_role;

REVOKE ALL ON FUNCTION public.hosted_lock_acquire(text, text, integer)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.hosted_lock_acquire(text, text, integer)
    TO service_role;

REVOKE ALL ON FUNCTION public.hosted_lock_renew(text, text, integer)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.hosted_lock_renew(text, text, integer)
    TO service_role;

REVOKE ALL ON FUNCTION public.hosted_lock_release(text, text)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.hosted_lock_release(text, text)
    TO service_role;

-- PostgREST sets request.headers per transaction, including inside provisioning
-- and membership RPCs. A row lock keeps takeover/release behind an admitted
-- write until commit. Statement triggers also cover conditional updates.
CREATE OR REPLACE FUNCTION public.hosted_check_write_lease()
RETURNS trigger
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog
AS $$
DECLARE
    fence jsonb;
    deadline timestamptz;
BEGIN
    fence := (nullif(current_setting('request.headers', true), '')::jsonb
              ->> 'x-hosted-lease')::jsonb;
    IF fence IS NULL THEN
        RETURN NULL;
    END IF;
    SELECT expires_at INTO deadline
      FROM public.hosted_coordination_locks
     WHERE lock_key = fence ->> 0 AND owner = fence ->> 1
       FOR SHARE;
    IF NOT FOUND OR deadline <= clock_timestamp() THEN
        RAISE EXCEPTION 'hosted coordination lease lost' USING ERRCODE = 'PT503';
    END IF;
    RETURN NULL;
END;
$$;

REVOKE ALL ON FUNCTION public.hosted_check_write_lease() FROM public, anon, authenticated;

DO $$
DECLARE
    target text;
BEGIN
    -- Bound trigger DDL even when this DO statement runs in autocommit.
    SET LOCAL lock_timeout = '2s';
    FOREACH target IN ARRAY ARRAY['organizations', 'org_memberships', 'invitations', 'graphs', 'api_keys']
    LOOP
        EXECUTE format(
            'CREATE OR REPLACE TRIGGER hosted_write_lease
             BEFORE INSERT OR UPDATE OR DELETE ON public.%I
             FOR EACH STATEMENT EXECUTE FUNCTION public.hosted_check_write_lease()',
            target);
    END LOOP;
END;
$$;
