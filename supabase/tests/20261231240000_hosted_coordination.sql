-- ============================================================================
-- SQL-level verification for migration 20261231240000 (#17954)
-- Shared cross-machine coordination: KV single-use store + lease locks.
--
-- WHAT THIS SUITE IS FOR. The migration's whole value is that single-use and
-- mutual exclusion are decided by the CONSTRAINT / atomic statement, not by a
-- read-then-write, and that neither table nor any RPC is anon/authenticated
-- reachable. PGlite is single-connection, so atomicity in concurrent sessions
-- is pinned STRUCTURALLY from pg_get_functiondef (like the #3524 suite) as well
-- as functionally here.
--
-- Run: npm --prefix supabase/tests/pglite run validate
-- Test rows use the '17954-' prefix for safe cleanup.
-- ============================================================================

CREATE SCHEMA IF NOT EXISTS tests;
CREATE OR REPLACE FUNCTION tests.assert(cond boolean, msg text)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
  IF cond IS DISTINCT FROM true THEN
    RAISE EXCEPTION 'ASSERTION FAILED: %', msg;
  END IF;
END $$;

DELETE FROM public.hosted_coordination_kv WHERE scope LIKE '17954-%';
DELETE FROM public.hosted_coordination_locks WHERE lock_key LIKE '17954-%';

-- ============================================================================
-- SECTION 1 — privilege hygiene: service_role ONLY, RLS actually ON
-- ============================================================================
DO $$
DECLARE
  fn text;
  tbl text;
  priv text;
BEGIN
  FOREACH fn IN ARRAY ARRAY[
    'public.hosted_kv_put(text,text,jsonb,integer)',
    'public.hosted_kv_consume(text,text)',
    'public.hosted_kv_get(text,text)',
    'public.hosted_lock_acquire(text,text,integer)',
    'public.hosted_lock_renew(text,text,integer)',
    'public.hosted_lock_release(text,text)'
  ] LOOP
    PERFORM tests.assert(
      NOT has_function_privilege('anon', fn, 'EXECUTE'),
      'anon must NOT EXECUTE ' || fn);
    PERFORM tests.assert(
      NOT has_function_privilege('authenticated', fn, 'EXECUTE'),
      'authenticated must NOT EXECUTE ' || fn);
    PERFORM tests.assert(
      has_function_privilege('service_role', fn, 'EXECUTE'),
      'service_role must EXECUTE ' || fn);
  END LOOP;

  FOREACH tbl IN ARRAY ARRAY[
    'public.hosted_coordination_kv',
    'public.hosted_coordination_locks'
  ] LOOP
    FOREACH priv IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE'] LOOP
      PERFORM tests.assert(
        NOT has_table_privilege('anon', tbl, priv),
        'anon must NOT have ' || priv || ' on ' || tbl);
      PERFORM tests.assert(
        NOT has_table_privilege('authenticated', tbl, priv),
        'authenticated must NOT have ' || priv || ' on ' || tbl);
      PERFORM tests.assert(
        has_table_privilege('service_role', tbl, priv),
        'service_role must have ' || priv || ' on ' || tbl);
    END LOOP;
  END LOOP;

  PERFORM tests.assert(
    (SELECT relrowsecurity FROM pg_class
      WHERE relname = 'hosted_coordination_kv'
        AND relnamespace = 'public'::regnamespace),
    'RLS must be ENABLED on hosted_coordination_kv');
  PERFORM tests.assert(
    (SELECT relrowsecurity FROM pg_class
      WHERE relname = 'hosted_coordination_locks'
        AND relnamespace = 'public'::regnamespace),
    'RLS must be ENABLED on hosted_coordination_locks');
  PERFORM tests.assert(
    EXISTS (SELECT 1 FROM pg_policies
             WHERE schemaname = 'public'
               AND tablename = 'hosted_coordination_kv'
               AND 'service_role' = ANY (roles)),
    'a service_role policy must exist on hosted_coordination_kv');
  PERFORM tests.assert(
    EXISTS (SELECT 1 FROM pg_policies
             WHERE schemaname = 'public'
               AND tablename = 'hosted_coordination_locks'
               AND 'service_role' = ANY (roles)),
    'a service_role policy must exist on hosted_coordination_locks');
END $$;

DO $$
DECLARE
  refused boolean := false;
BEGIN
  PERFORM public.hosted_kv_put('17954-anon', 'k', '{"x":1}'::jsonb, 60);
  BEGIN
    SET LOCAL ROLE anon;
    DELETE FROM public.hosted_coordination_kv WHERE scope = '17954-anon';
  EXCEPTION WHEN insufficient_privilege THEN
    refused := true;
  END;
  PERFORM tests.assert(refused, 'anon DELETE was NOT refused');
END $$;

-- ============================================================================
-- SECTION 2 — KV: put/get/update, single-use consume, expiry, validation
-- ============================================================================
DO $$
DECLARE
  v jsonb;
BEGIN
  PERFORM public.hosted_kv_put('17954-s', 'k1', '{"v":1}'::jsonb, 60);
  PERFORM tests.assert(
    public.hosted_kv_get('17954-s', 'k1') = '{"v":1}'::jsonb,
    'hosted_kv_get must return the stored value');
  -- Overwrite updates in place.
  PERFORM public.hosted_kv_put('17954-s', 'k1', '{"v":2}'::jsonb, 60);
  PERFORM tests.assert(
    public.hosted_kv_get('17954-s', 'k1') = '{"v":2}'::jsonb,
    'hosted_kv_put must update an existing key');
  -- Consume is single-use.
  v := public.hosted_kv_consume('17954-s', 'k1');
  PERFORM tests.assert(v = '{"v":2}'::jsonb, 'first consume must return the value');
  PERFORM tests.assert(
    public.hosted_kv_consume('17954-s', 'k1') IS NULL,
    'second consume must return NULL (single-use)');
  PERFORM tests.assert(
    public.hosted_kv_get('17954-s', 'k1') IS NULL,
    'consumed key must be absent');

  -- Expired rows are invisible to both get and consume.
  PERFORM public.hosted_kv_put('17954-s', 'exp', '{"v":3}'::jsonb, 60);
  UPDATE public.hosted_coordination_kv
     SET expires_at = now() - interval '1 second'
   WHERE scope = '17954-s' AND kv_key = 'exp';
  PERFORM tests.assert(
    public.hosted_kv_get('17954-s', 'exp') IS NULL,
    'an expired row must be invisible to get');
  PERFORM tests.assert(
    public.hosted_kv_consume('17954-s', 'exp') IS NULL,
    'an expired row must be invisible to consume');

  -- Write RPCs prune expired rows in bounded batches, keeping live rows.
  PERFORM tests.assert(
    EXISTS (SELECT 1 FROM public.hosted_coordination_kv
             WHERE scope = '17954-s' AND kv_key = 'exp'),
    'precondition: expired KV row must exist before the prune trigger');
  PERFORM public.hosted_kv_put('17954-s', 'keep', '{"v":4}'::jsonb, 60);
  PERFORM tests.assert(
    NOT EXISTS (SELECT 1 FROM public.hosted_coordination_kv
                 WHERE scope = '17954-s' AND kv_key = 'exp'),
    'hosted_kv_put must prune expired rows');
  PERFORM tests.assert(
    EXISTS (SELECT 1 FROM public.hosted_coordination_kv
             WHERE scope = '17954-s' AND kv_key = 'keep'),
    'hosted_kv_put must not prune a live row');
END $$;

DO $$
DECLARE
  raised boolean;
BEGIN
  raised := false;
  BEGIN
    PERFORM public.hosted_kv_put('', 'k', '{"v":1}'::jsonb, 60);
  EXCEPTION WHEN others THEN raised := true;
  END;
  PERFORM tests.assert(raised, 'blank scope must be refused');
  raised := false;
  BEGIN
    PERFORM public.hosted_kv_put('17954-s', 'k', '{"v":1}'::jsonb, 0);
  EXCEPTION WHEN others THEN raised := true;
  END;
  PERFORM tests.assert(raised, 'non-positive ttl must be refused');
  -- jsonb 'null' is rejected by the table CHECK (not just SQL NULL).
  raised := false;
  BEGIN
    PERFORM public.hosted_kv_put('17954-s', 'nullv', 'null'::jsonb, 60);
  EXCEPTION WHEN check_violation THEN raised := true;
  END;
  PERFORM tests.assert(raised, 'jsonb null value must be refused by the CHECK');
END $$;

-- ============================================================================
-- SECTION 3 — Locks: exclusion, same-owner renew, release fence, takeover
-- ============================================================================
DO $$
DECLARE
  r boolean;
BEGIN
  r := public.hosted_lock_acquire('17954-l', 'owner-a', 60);
  PERFORM tests.assert(r, 'first acquire must win');
  r := public.hosted_lock_acquire('17954-l', 'owner-b', 60);
  PERFORM tests.assert(NOT r, 'a live foreign owner must exclude a second acquirer');
  r := public.hosted_lock_acquire('17954-l', 'owner-a', 60);
  PERFORM tests.assert(r, 'the same owner may renew/reacquire');
  r := public.hosted_lock_renew('17954-l', 'owner-b', 60);
  PERFORM tests.assert(NOT r, 'renew by a foreign owner must fail');
  r := public.hosted_lock_renew('17954-l', 'owner-a', 60);
  PERFORM tests.assert(r, 'renew by the owner must succeed');
  -- Release is fenced on the owner.
  r := public.hosted_lock_release('17954-l', 'owner-b');
  PERFORM tests.assert(NOT r, 'foreign release must fail');
  r := public.hosted_lock_release('17954-l', 'owner-a');
  PERFORM tests.assert(r, 'owner release must succeed');
  r := public.hosted_lock_acquire('17954-l', 'owner-b', 60);
  PERFORM tests.assert(r, 'after release another owner may acquire');
END $$;

DO $$
DECLARE
  r boolean;
BEGIN
  PERFORM public.hosted_lock_acquire('17954-exp', 'owner-a', 60);
  UPDATE public.hosted_coordination_locks
     SET expires_at = now() - interval '1 second'
   WHERE lock_key = '17954-exp';
  r := public.hosted_lock_renew('17954-exp', 'owner-a', 60);
  PERFORM tests.assert(NOT r, 'an expired lease cannot be renewed');
  r := public.hosted_lock_acquire('17954-exp', 'owner-b', 60);
  PERFORM tests.assert(r, 'an expired lease can be taken over by another owner');
  r := public.hosted_lock_release('17954-exp', 'owner-a');
  PERFORM tests.assert(NOT r, 'a stale owner cannot release the new owner''s lease');
  r := public.hosted_lock_acquire('', 'owner-a', 60);
  PERFORM tests.assert(NOT r, 'blank key must be refused');
  r := public.hosted_lock_acquire('17954-invalid', 'owner-a', 0);
  PERFORM tests.assert(NOT r, 'non-positive ttl must be refused');
  r := public.hosted_lock_acquire('17954-invalid', '', 60);
  PERFORM tests.assert(NOT r, 'blank owner must be refused');

  -- Acquire prunes expired rows, keeping the live lease.
  PERFORM public.hosted_lock_acquire('17954-old', 'owner-old', 60);
  UPDATE public.hosted_coordination_locks
     SET expires_at = now() - interval '1 second'
   WHERE lock_key = '17954-old';
  PERFORM tests.assert(
    EXISTS (SELECT 1 FROM public.hosted_coordination_locks
             WHERE lock_key = '17954-old'),
    'precondition: expired lock row must exist before the prune trigger');
  PERFORM public.hosted_lock_acquire('17954-live', 'owner-live', 60);
  PERFORM tests.assert(
    NOT EXISTS (SELECT 1 FROM public.hosted_coordination_locks
                 WHERE lock_key = '17954-old'),
    'hosted_lock_acquire must prune expired lock rows');
  PERFORM tests.assert(
    EXISTS (SELECT 1 FROM public.hosted_coordination_locks
             WHERE lock_key = '17954-live' AND owner = 'owner-live'),
    'hosted_lock_acquire must not prune a live lock row');
END $$;

-- ============================================================================
-- SECTION 4 — structural atomicity (PGlite is single-connection)
-- ============================================================================
DO $$
DECLARE
  acquire_def text := pg_get_functiondef(
    'public.hosted_lock_acquire(text,text,integer)'::regprocedure);
  put_def text := pg_get_functiondef(
    'public.hosted_kv_put(text,text,jsonb,integer)'::regprocedure);
  consume_def text := pg_get_functiondef(
    'public.hosted_kv_consume(text,text)'::regprocedure);
BEGIN
  PERFORM tests.assert(
    acquire_def ~* 'INSERT INTO public\.hosted_coordination_locks',
    'hosted_lock_acquire must decide by INSERT, not a read-then-write');
  PERFORM tests.assert(
    acquire_def ~* 'ON CONFLICT',
    'hosted_lock_acquire must use ON CONFLICT so the PK decides the winner');
  PERFORM tests.assert(
    acquire_def ~* 'DO UPDATE',
    'hosted_lock_acquire must use DO UPDATE ... WHERE for same-owner renewal');
  PERFORM tests.assert(
    acquire_def ~* 'LIMIT 200',
    'hosted_lock_acquire prune must stay bounded (LIMIT 200)');
  PERFORM tests.assert(
    put_def ~* 'DELETE FROM public\.hosted_coordination_kv',
    'hosted_kv_put must prune expired KV rows');
  PERFORM tests.assert(
    put_def ~* 'LIMIT 200',
    'hosted_kv_put prune must stay bounded (LIMIT 200)');
  PERFORM tests.assert(
    consume_def ~* 'DELETE FROM public\.hosted_coordination_kv',
    'hosted_kv_consume must delete the row');
  PERFORM tests.assert(
    consume_def ~* 'RETURNING value',
    'hosted_kv_consume must return the deleted value atomically');
END $$;

DELETE FROM public.hosted_coordination_kv WHERE scope LIKE '17954-%';
DELETE FROM public.hosted_coordination_locks WHERE lock_key LIKE '17954-%';

-- Run the real statement triggers without needing tenant fixtures.
DO $$
DECLARE
    target text;
BEGIN
    PERFORM tests.assert(public.hosted_lock_acquire('17954-write', 'A', 60), 'first holder');
    PERFORM set_config('request.headers',
        jsonb_build_object('x-hosted-lease', '["17954-write","A"]')::text, true);
    DELETE FROM public.invitations WHERE false;
    UPDATE public.hosted_coordination_locks SET expires_at = now() - interval '1 second'
     WHERE lock_key = '17954-write';
    BEGIN
        DELETE FROM public.invitations WHERE false;
        RAISE EXCEPTION 'expired owner admitted';
    EXCEPTION WHEN SQLSTATE 'PT503' THEN NULL;
    END;
    PERFORM tests.assert(public.hosted_lock_acquire('17954-write', 'B', 60), 'takeover');
    FOREACH target IN ARRAY ARRAY['organizations', 'org_memberships', 'invitations', 'graphs', 'api_keys']
    LOOP
        BEGIN
            EXECUTE format('DELETE FROM public.%I WHERE false', target);
            RAISE EXCEPTION 'stale owner admitted on %', target;
        EXCEPTION WHEN SQLSTATE 'PT503' THEN NULL;
        END;
    END LOOP;
    PERFORM set_config('request.headers', '{}', true);
    DELETE FROM public.invitations WHERE false;
    PERFORM tests.assert(public.hosted_lock_release('17954-write', 'B'), 'successor intact');
END $$;
