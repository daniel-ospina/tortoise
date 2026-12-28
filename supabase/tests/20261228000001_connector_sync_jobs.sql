-- ============================================================================
-- SQL-level verification for migration 20261228000001 (issue #2639, epic #17497)
-- Durable connector sync queue: enqueue -> SKIP LOCKED claim -> lease-expiry
-- recovery -> retry with backoff -> dead-letter -> atomic cursor completion,
-- per-tenant isolation, fencing, and health/lag metrics.
--
-- HOW TO RUN (no Docker — PGlite harness):
--   npm --prefix supabase/tests/pglite run validate
-- ============================================================================

CREATE SCHEMA IF NOT EXISTS tests;
CREATE OR REPLACE FUNCTION tests.assert(cond boolean, msg text)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
  IF cond IS DISTINCT FROM true THEN
    RAISE EXCEPTION 'ASSERTION FAILED: %', msg;
  END IF;
END $$;

-- ── 1. Schema + least-privilege posture ─────────────────────────────────────
SELECT tests.assert(
  EXISTS (SELECT 1 FROM information_schema.tables
          WHERE table_schema='public' AND table_name='connector_sync_jobs'),
  '2639: connector_sync_jobs table exists');

SELECT tests.assert(
  (SELECT count(*) FROM pg_indexes
    WHERE schemaname='public' AND tablename='connector_sync_jobs'
      AND indexname IN (
        'idx_connector_sync_jobs_active_connector',
        'idx_connector_sync_jobs_connector_idem'
      )) = 2,
  '2639: behavioral queue indexes exist');
SELECT tests.assert(
  EXISTS (SELECT 1 FROM information_schema.tables
          WHERE table_schema='public' AND table_name='connector_sync_idempotency_keys'),
  '2639: connector_sync_idempotency_keys table exists');

SELECT tests.assert(
  (SELECT relrowsecurity FROM pg_class WHERE relname='connector_sync_jobs') = true,
  '2639: RLS enabled on connector_sync_jobs');
SELECT tests.assert(
  EXISTS (SELECT 1 FROM information_schema.tables
          WHERE table_schema='public' AND table_name='connector_sync_admitted_points'),
  '2639: connector_sync_admitted_points table exists');
SELECT tests.assert(
  (SELECT relrowsecurity FROM pg_class WHERE relname='connector_sync_admitted_points') = true,
  '2639: RLS enabled on connector_sync_admitted_points');

DO $$ BEGIN
  PERFORM tests.assert(
    has_table_privilege('anon', 'public.connector_sync_jobs', 'SELECT') = false,
    '2639: anon has no access');
  PERFORM tests.assert(
    has_table_privilege('authenticated', 'public.connector_sync_jobs', 'SELECT') = false,
    '2639: authenticated has no access');
  PERFORM tests.assert(
    has_table_privilege('service_role', 'public.connector_sync_jobs', 'SELECT') = true,
    '2639: service_role can read');
  PERFORM tests.assert(
    has_table_privilege('service_role', 'public.connector_sync_jobs', 'INSERT') = true,
    '2639: service_role can insert');
  PERFORM tests.assert(
    has_table_privilege('anon', 'public.connector_sync_admitted_points', 'SELECT') = false,
    '2639: anon has no access to admission ledger');
  PERFORM tests.assert(
    has_table_privilege('authenticated', 'public.connector_sync_admitted_points', 'SELECT') = false,
    '2639: authenticated has no access to admission ledger');
  PERFORM tests.assert(
    has_function_privilege('anon', 'public.list_connector_sync_admitted_points(text, uuid, text)', 'EXECUTE') = false,
    '2639: anon cannot list admission ledger rows');
  PERFORM tests.assert(
    has_function_privilege('service_role', 'public.list_connector_sync_admitted_points(text, uuid, text)', 'EXECUTE') = true,
    '2639: service_role can list admission ledger rows');
  PERFORM tests.assert(
    has_function_privilege('anon', 'public.claim_connector_sync_job(text, integer, timestamptz, integer, text[], text, text)', 'EXECUTE') = false,
    '2639: anon cannot execute claim RPC');
  PERFORM tests.assert(
    has_function_privilege('authenticated', 'public.enqueue_connector_sync_job(text, uuid, text, text, integer, timestamptz)', 'EXECUTE') = false,
    '2639: authenticated cannot execute enqueue RPC');
  PERFORM tests.assert(
    has_function_privilege('service_role', 'public.claim_connector_sync_job(text, integer, timestamptz, integer, text[], text, text)', 'EXECUTE') = true,
    '2639: service_role can execute claim RPC');
END $$;

-- ── Fixtures ─────────────────────────────────────────────────────────────────
INSERT INTO public.organizations (id, name, graph_name)
VALUES ('org-a-2639', 'Queue Org A', 'org_a_2639'),
       ('org-b-2639', 'Queue Org B', 'org_b_2639')
ON CONFLICT (id) DO NOTHING;

INSERT INTO public.connectors (id, org_id, source_type, config, graph_id, config_generation)
VALUES
  ('aa000000-0000-0000-0000-000000000001'::uuid, 'org-a-2639', 'github', '{}'::jsonb, 'graph-a-2639', 1),
  ('aa000000-0000-0000-0000-000000000002'::uuid, 'org-a-2639', 'slack',  '{}'::jsonb, 'graph-a-2639', 1),
  ('bb000000-0000-0000-0000-000000000001'::uuid, 'org-b-2639', 'linear', '{}'::jsonb, 'graph-b-2639', 1)
ON CONFLICT (id) DO NOTHING;

-- ── 2. Enqueue: idempotent, coalescing, explicit failures ───────────────────
DO $$
DECLARE
  r JSONB;
  v_job UUID;
  v_count INTEGER;
BEGIN
  r := public.enqueue_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid,
    'schedule', NULL, 5, '2026-01-01T00:00:00Z'::timestamptz);
  PERFORM tests.assert((r->>'enqueued')::boolean = true, '2639: enqueue returns enqueued=true');
  PERFORM tests.assert((r->>'status') = 'queued', '2639: enqueued job starts queued');
  PERFORM tests.assert((r->>'config_generation')::int = 1, '2639: enqueue pins config_generation');
  v_job := (r->>'job_id')::uuid;

  -- A second enqueue while active coalesces onto the one active job.
  r := public.enqueue_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid,
    'webhook', 'delivery-1', 5, '2026-01-01T00:00:01Z'::timestamptz);
  PERFORM tests.assert((r->>'enqueued')::boolean = false, '2639: duplicate enqueue not enqueued');
  PERFORM tests.assert((r->>'reason') = 'active_job_exists', '2639: coalesces on active job');
  PERFORM tests.assert((r->>'job_id')::uuid = v_job, '2639: coalesced onto same job_id');

  -- The coalesced delivery key is retained so a later retry is still a duplicate.
  r := public.enqueue_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid,
    'webhook', 'delivery-1', 5, '2026-01-01T00:00:02Z'::timestamptz);
  PERFORM tests.assert((r->>'reason') = 'duplicate_idempotency_key',
    '2639: coalesced webhook key retained');
  PERFORM tests.assert((r->>'job_id')::uuid = v_job,
    '2639: retained webhook key resolves to coalesced job');

  SELECT count(*) INTO v_count FROM public.connector_sync_jobs
   WHERE connector_id = 'aa000000-0000-0000-0000-000000000001'::uuid;
  PERFORM tests.assert(v_count = 1, '2639: only one active job per connector exists');

  r := public.enqueue_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid,
    'bogus', NULL, 5, '2026-01-01T00:00:02Z'::timestamptz);
  PERFORM tests.assert((r->>'reason') = 'invalid_trigger', '2639: invalid trigger refused');

  r := public.enqueue_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid,
    'schedule', NULL, 0, '2026-01-01T00:00:02Z'::timestamptz);
  PERFORM tests.assert((r->>'reason') = 'invalid_max_attempts', '2639: invalid max_attempts refused');

  r := public.enqueue_connector_sync_job(
    'org-b-2639', 'aa000000-0000-0000-0000-000000000001'::uuid,
    'schedule', NULL, 5, '2026-01-01T00:00:02Z'::timestamptz);
  PERFORM tests.assert((r->>'reason') = 'connector_not_found', '2639: cross-org connector is invisible to enqueue');

  -- A second connector for the same org can hold its own job.
  r := public.enqueue_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000002'::uuid,
    'schedule', NULL, 5, '2026-01-01T00:00:02Z'::timestamptz);
  PERFORM tests.assert((r->>'enqueued')::boolean = true, '2639: second connector enqueues');
END $$;

-- ── 3. Per-tenant isolation + SKIP LOCKED claim ─────────────────────────────
DO $$
DECLARE
  r JSONB;
  j JSONB;
  v_job1 UUID;
  v_token1 UUID;
  v_token2 UUID;
BEGIN
  -- Due jobs: org-a has 2 queued, org-b has none yet.
  r := public.claim_connector_sync_job('worker-1', 60, '2026-01-01T00:00:10Z'::timestamptz, 1);
  PERFORM tests.assert((r->>'claimed')::boolean = true, '2639: first claim succeeds');
  j := r->'job';
  v_job1 := (j->>'job_id')::uuid;
  v_token1 := (j->>'lock_token')::uuid;
  PERFORM tests.assert((j->>'status') = 'running', '2639: claimed job is running');
  PERFORM tests.assert((j->>'attempt')::int = 1, '2639: first claim increments attempt to 1');
  PERFORM tests.assert((j->>'locked_by') = 'worker-1', '2639: locked_by recorded');
  PERFORM tests.assert((j->>'locked_until')::timestamptz = '2026-01-01T00:01:10Z'::timestamptz,
    '2639: lease deadline = p_at + lease_seconds');
  PERFORM tests.assert((j->>'updated_at')::timestamptz = '2026-01-01T00:00:10Z'::timestamptz,
    '2639: updated_at honors explicit p_at (no wall-clock trigger overwrite)');

  -- Tenant cap 1: org-a's second queued job is NOT claimed while one is running.
  r := public.claim_connector_sync_job('worker-2', 60, '2026-01-01T00:00:11Z'::timestamptz, 1);
  PERFORM tests.assert((r->>'claimed')::boolean = false, '2639: tenant running cap blocks same-org claim');

  -- Enqueue org-b now; it is claimed immediately while org-a is busy (isolation).
  PERFORM public.enqueue_connector_sync_job(
    'org-b-2639', 'bb000000-0000-0000-0000-000000000001'::uuid,
    'schedule', NULL, 5, '2026-01-01T00:00:12Z'::timestamptz);
  -- Capability filter: a worker that only runs github does not claim org-b's linear job.
  r := public.claim_connector_sync_job('cap-worker', 60, '2026-01-01T00:00:12Z'::timestamptz, 1, ARRAY['github']);
  PERFORM tests.assert((r->>'claimed')::boolean = false, '2639: source-type filter skips unsupported job');
  r := public.claim_connector_sync_job('worker-2', 60, '2026-01-01T00:00:13Z'::timestamptz, 1);
  PERFORM tests.assert((r->>'claimed')::boolean = true, '2639: other tenant is not stalled by a busy tenant');
  j := r->'job';
  v_token2 := (j->>'lock_token')::uuid;
  PERFORM tests.assert((j->>'org_id') = 'org-b-2639', '2639: second claim serves org-b');

  -- Two workers claiming at the same instant cannot claim the same job: only
  -- one queued job (org-a slack) remains and its tenant is at cap.
  r := public.claim_connector_sync_job('worker-3', 60, '2026-01-01T00:00:14Z'::timestamptz, 1);
  PERFORM tests.assert((r->>'claimed')::boolean = false, '2639: no job double-claimed');

  -- Completing org-a's job frees its tenant slot for the second job.
  r := public.complete_connector_sync_job(
    'org-a-2639', (SELECT connector_id FROM public.connector_sync_jobs WHERE job_id = v_job1),
    v_job1, v_token1, '{"page": 1}'::jsonb, '{"items": 2}'::jsonb,
    '2026-01-01T00:00:20Z'::timestamptz);
  PERFORM tests.assert((r->>'completed')::boolean = true, '2639: complete succeeds');
  PERFORM tests.assert((r->>'cursor_advanced')::boolean = true, '2639: first cursor advance reported true');

  r := public.claim_connector_sync_job('worker-3', 60, '2026-01-01T00:00:21Z'::timestamptz, 1);
  PERFORM tests.assert((r->>'claimed')::boolean = true, '2639: freed tenant slot claims second job');
  PERFORM tests.assert((r->'job'->>'connector_id') = 'aa000000-0000-0000-0000-000000000002',
    '2639: second org-a job claimed after first completed');
  -- Leave org-b's job running for later lease-expiry checks; finish org-a's job.
  r := public.complete_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000002'::uuid,
    (r->'job'->>'job_id')::uuid, (r->'job'->>'lock_token')::uuid,
    '{"page": 1}'::jsonb, NULL, '2026-01-01T00:00:22Z'::timestamptz);
  PERFORM tests.assert((r->>'completed')::boolean = true, '2639: second org-a job completes');

  -- Org-b's still-running job proves further org-a work is claimable meanwhile.
  PERFORM public.enqueue_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid,
    'schedule', NULL, 5, '2026-01-01T00:00:23Z'::timestamptz);
  r := public.claim_connector_sync_job('worker-4', 60, '2026-01-01T00:00:24Z'::timestamptz, 1);
  PERFORM tests.assert((r->>'claimed')::boolean = true, '2639: org-a claimable while org-b running');
  -- cleanup this extra running job
  PERFORM public.complete_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid,
    (r->'job'->>'job_id')::uuid, (r->'job'->>'lock_token')::uuid,
    '{"page": 2}'::jsonb, NULL, '2026-01-01T00:00:25Z'::timestamptz);
END $$;

-- ── 4. Lease expiry recovery (simulated crash) ──────────────────────────────
DO $$
DECLARE
  r JSONB;
  j JSONB;
  v_job UUID;
  v_old_token UUID;
  v_new_token UUID;
BEGIN
  -- org-b's job is still running from §3 with lease until 00:01:13.
  -- Wait past expiry: a new claim reaps it and re-claims it.
  r := public.claim_connector_sync_job('worker-2', 60, '2026-01-01T00:01:14Z'::timestamptz, 1);
  PERFORM tests.assert((r->>'reaped')::int = 1, '2639: expired lease reaped');
  PERFORM tests.assert((r->>'claimed')::boolean = true, '2639: reaped job immediately re-claimable');
  j := r->'job';
  v_job := (j->>'job_id')::uuid;
  v_new_token := (j->>'lock_token')::uuid;
  PERFORM tests.assert((j->>'org_id') = 'org-b-2639', '2639: re-claimed job is org-b');
  PERFORM tests.assert((j->>'attempt')::int = 2, '2639: crash recovery incremented attempt to 2');

  -- The crashed worker's old token can neither complete nor fail the job.
  v_old_token := '00000000-0000-0000-0000-0000000000ff'::uuid;
  r := public.complete_connector_sync_job(
    'org-b-2639', 'bb000000-0000-0000-0000-000000000001'::uuid, v_job,
    v_old_token, '{"page": 99}'::jsonb, NULL, '2026-01-01T00:01:15Z'::timestamptz);
  PERFORM tests.assert((r->>'reason') = 'lock_token_mismatch', '2639: stale token cannot complete');
  r := public.fail_connector_sync_job(
    'org-b-2639', 'bb000000-0000-0000-0000-000000000001'::uuid, v_job,
    v_old_token, 'crashed', true, 30, '2026-01-01T00:01:15Z'::timestamptz);
  PERFORM tests.assert((r->>'reason') = 'lock_token_mismatch', '2639: stale token cannot fail');

  -- The live token completes; cursor advanced to {"page": 99}.
  r := public.complete_connector_sync_job(
    'org-b-2639', 'bb000000-0000-0000-0000-000000000001'::uuid, v_job,
    v_new_token, '{"page": 99}'::jsonb, NULL, '2026-01-01T00:01:16Z'::timestamptz);
  PERFORM tests.assert((r->>'completed')::boolean = true, '2639: live token completes');
  PERFORM tests.assert((r->>'cursor_advanced')::boolean = true, '2639: cursor advanced after recovery');
  PERFORM tests.assert(
    (SELECT sync_cursor FROM public.connectors WHERE id='bb000000-0000-0000-0000-000000000001'::uuid)
      = '{"page": 99}'::jsonb,
    '2639: cursor persisted from completed job');

  -- Idempotent completion replay: same token returns the receipt, no second advance.
  r := public.complete_connector_sync_job(
    'org-b-2639', 'bb000000-0000-0000-0000-000000000001'::uuid, v_job,
    v_new_token, '{"page": 100}'::jsonb, NULL, '2026-01-01T00:01:17Z'::timestamptz);
  PERFORM tests.assert((r->>'completed')::boolean = true, '2639: replay complete returns completed');
  PERFORM tests.assert((r->>'already_completed')::boolean = true, '2639: replay marked already_completed');
  PERFORM tests.assert((r->>'cursor_advanced')::boolean = false, '2639: replay does not re-advance cursor');
  PERFORM tests.assert(
    (SELECT sync_cursor FROM public.connectors WHERE id='bb000000-0000-0000-0000-000000000001'::uuid)
      = '{"page": 99}'::jsonb,
    '2639: replay did not overwrite cursor');
END $$;

-- ── 5. Retry with backoff, dead-letter, and max-attempt exhaustion ──────────
DO $$
DECLARE
  r JSONB;
  j JSONB;
  v_job UUID;
  v_token UUID;
BEGIN
  -- max_attempts = 2 for this job.
  r := public.enqueue_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid,
    'manual', 'retry-test', 2, '2026-01-02T00:00:00Z'::timestamptz);
  PERFORM tests.assert((r->>'enqueued')::boolean = true, '2639: retry-test job enqueued');

  r := public.claim_connector_sync_job('worker-1', 60, '2026-01-02T00:00:01Z'::timestamptz, 1);
  j := r->'job';
  v_job := (j->>'job_id')::uuid;
  v_token := (j->>'lock_token')::uuid;
  PERFORM tests.assert((j->>'max_attempts')::int = 2, '2639: max_attempts pinned at enqueue');

  -- Retryable failure schedules available_at = p_at + 30s and marks connector error.
  r := public.fail_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid, v_job,
    v_token, 'upstream 429', true, 30, '2026-01-02T00:00:02Z'::timestamptz);
  PERFORM tests.assert((r->>'failed')::boolean = true, '2639: fail succeeds');
  PERFORM tests.assert((r->>'status') = 'queued', '2639: retryable failure requeues');
  PERFORM tests.assert((r->>'available_at')::timestamptz = '2026-01-02T00:00:32Z'::timestamptz,
    '2639: backoff delay applied to available_at');
  PERFORM tests.assert(
    (SELECT sync_status FROM public.connectors WHERE id='aa000000-0000-0000-0000-000000000001'::uuid) = 'error',
    '2639: connector marked error on failure');
  PERFORM tests.assert(
    (SELECT last_error FROM public.connectors WHERE id='aa000000-0000-0000-0000-000000000001'::uuid) = 'upstream 429',
    '2639: last_error recorded');

  -- Before available_at, the job is invisible to claim.
  r := public.claim_connector_sync_job('worker-1', 60, '2026-01-02T00:00:10Z'::timestamptz, 1);
  PERFORM tests.assert((r->>'claimed')::boolean = false, '2639: backoff window blocks claim');

  -- At/after available_at it is claimed again (attempt 2 of 2).
  r := public.claim_connector_sync_job('worker-1', 60, '2026-01-02T00:00:33Z'::timestamptz, 1);
  PERFORM tests.assert((r->>'claimed')::boolean = true, '2639: job claimable after backoff');
  j := r->'job';
  PERFORM tests.assert((j->>'attempt')::int = 2, '2639: retry attempt is 2');
  v_token := (j->>'lock_token')::uuid;

  -- Second retryable failure exhausts max_attempts -> dead_letter.
  r := public.fail_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid, v_job,
    v_token, 'upstream 503', true, 60, '2026-01-02T00:00:34Z'::timestamptz);
  PERFORM tests.assert((r->>'status') = 'dead_letter', '2639: attempt exhaustion dead-letters');
  PERFORM tests.assert(
    (SELECT status FROM public.connector_sync_jobs WHERE job_id = v_job) = 'dead_letter',
    '2639: dead_letter persisted');
  PERFORM tests.assert(
    (SELECT finished_at FROM public.connector_sync_jobs WHERE job_id = v_job)
      = '2026-01-02T00:00:34Z'::timestamptz,
    '2639: dead letter finished_at recorded');

  -- Permanent failure dead-letters on attempt 1 (no requeue).
  r := public.enqueue_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid,
    'manual', 'perm-test', 5, '2026-01-02T00:01:00Z'::timestamptz);
  PERFORM tests.assert((r->>'enqueued')::boolean = true, '2639: permanent-test job enqueued');
  r := public.claim_connector_sync_job('worker-1', 60, '2026-01-02T00:01:01Z'::timestamptz, 1);
  j := r->'job';
  v_job := (j->>'job_id')::uuid;
  v_token := (j->>'lock_token')::uuid;
  r := public.fail_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid, v_job,
    v_token, 'bad scope', false, 0, '2026-01-02T00:01:02Z'::timestamptz);
  PERFORM tests.assert((r->>'status') = 'dead_letter', '2639: permanent failure dead-letters');

  -- A dead-lettered connector is PARKED: the scheduled sweep cannot resurrect it.
  r := public.enqueue_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid,
    'schedule', NULL, 5, '2026-01-02T00:01:30Z'::timestamptz);
  PERFORM tests.assert((r->>'enqueued')::boolean = false, '2639: schedule enqueue refused while parked');
  PERFORM tests.assert((r->>'reason') = 'dead_letter_parked', '2639: dead-letter parked reason');

  -- Invalid retry delay refused without mutating.
  r := public.enqueue_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid,
    'manual', 'delay-test', 5, '2026-01-02T00:02:00Z'::timestamptz);
  r := public.claim_connector_sync_job('worker-1', 60, '2026-01-02T00:02:01Z'::timestamptz, 1);
  j := r->'job';
  v_job := (j->>'job_id')::uuid;
  v_token := (j->>'lock_token')::uuid;
  r := public.fail_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid, v_job,
    v_token, 'x', true, 90000, '2026-01-02T00:02:02Z'::timestamptz);
  PERFORM tests.assert((r->>'failed')::boolean = false, '2639: invalid retry delay refused');
  PERFORM tests.assert((r->>'reason') = 'invalid_retry_delay', '2639: invalid delay reason');
  PERFORM tests.assert(
    (SELECT status FROM public.connector_sync_jobs WHERE job_id = v_job) = 'running',
    '2639: refused fail leaves job running');
END $$;

-- ── 6. Fencing: stale config_generation cancels, never advances a cursor ────
DO $$
DECLARE
  r JSONB;
  j JSONB;
  v_job UUID;
  v_token UUID;
BEGIN
  -- Finish the running delay-test job cleanly first.
  j := (SELECT to_jsonb(x) FROM public.connector_sync_jobs x
         WHERE org_id='org-a-2639' AND status='running' LIMIT 1);
  v_job := (j->>'job_id')::uuid;
  v_token := (j->>'lock_token')::uuid;
  PERFORM public.complete_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid, v_job,
    v_token, '{"page": 5}'::jsonb, NULL, '2026-01-02T00:03:00Z'::timestamptz);

  -- Queue a job under generation 1.
  r := public.enqueue_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid,
    'manual', 'fence-queued', 5, '2026-01-02T00:04:00Z'::timestamptz);
  PERFORM tests.assert((r->>'enqueued')::boolean = true, '2639: fence job enqueued');

  -- Rotate connector generation before claim -> claim cancels the stale job.
  UPDATE public.connectors SET config_generation = 2
   WHERE id='aa000000-0000-0000-0000-000000000001'::uuid;
  r := public.claim_connector_sync_job('worker-1', 60, '2026-01-02T00:04:01Z'::timestamptz, 1);
  PERFORM tests.assert((r->>'cancelled_stale')::int = 1, '2639: stale-generation job cancelled at claim');
  PERFORM tests.assert((r->>'claimed')::boolean = false, '2639: stale job not claimed');
  PERFORM tests.assert(
    (SELECT status FROM public.connector_sync_jobs WHERE idempotency_key = 'fence-queued') = 'cancelled',
    '2639: stale queued job status cancelled');

  -- Running job whose generation rotates mid-flight: complete refuses and cancels.
  r := public.enqueue_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid,
    'manual', 'fence-running', 5, '2026-01-02T00:05:00Z'::timestamptz);
  PERFORM tests.assert((r->>'config_generation')::int = 2, '2639: new job pins generation 2');
  r := public.claim_connector_sync_job('worker-1', 60, '2026-01-02T00:05:01Z'::timestamptz, 1);
  j := r->'job';
  v_job := (j->>'job_id')::uuid;
  v_token := (j->>'lock_token')::uuid;
  UPDATE public.connectors SET config_generation = 3
   WHERE id='aa000000-0000-0000-0000-000000000001'::uuid;
  r := public.complete_connector_sync_job(
    'org-a-2639', 'aa000000-0000-0000-0000-000000000001'::uuid, v_job,
    v_token, '{"page": 6}'::jsonb, NULL, '2026-01-02T00:05:02Z'::timestamptz);
  PERFORM tests.assert((r->>'completed')::boolean = false, '2639: stale worker completion refused');
  PERFORM tests.assert((r->>'reason') = 'stale_config_generation', '2639: stale completion reason');
  PERFORM tests.assert(
    (SELECT sync_cursor FROM public.connectors WHERE id='aa000000-0000-0000-0000-000000000001'::uuid)
      = '{"page": 5}'::jsonb,
    '2639: stale worker did not advance cursor');
  PERFORM tests.assert(
    (SELECT status FROM public.connector_sync_jobs WHERE job_id = v_job) = 'cancelled',
    '2639: stale running job cancelled');
END $$;

-- ── 7. Health / lag metrics and per-org isolation ───────────────────────────
DO $$
DECLARE
  h JSONB;
  org_a JSONB;
BEGIN
  -- Add one fresh queued job for org-b at t=00:06:00 to measure lag.
  PERFORM public.enqueue_connector_sync_job(
    'org-b-2639', 'bb000000-0000-0000-0000-000000000001'::uuid,
    'schedule', NULL, 5, '2026-01-02T00:06:00Z'::timestamptz);

  h := public.connector_sync_queue_health(NULL, '2026-01-02T00:06:30Z'::timestamptz);
  PERFORM tests.assert((h->'totals'->>'queued')::int = 1, '2639: health reports queued total');
  PERFORM tests.assert((h->'totals'->>'dead_letter')::int = 2, '2639: health reports dead-letter total');
  PERFORM tests.assert((h->'totals'->>'cancelled')::int = 2, '2639: health reports cancelled total');
  PERFORM tests.assert((h->'totals'->>'oldest_queued_age_seconds')::int = 30,
    '2639: health reports oldest queued lag seconds');
  PERFORM tests.assert(jsonb_array_length(h->'by_org') = 2, '2639: per-org breakdown present');

  SELECT elem INTO org_a FROM jsonb_array_elements(h->'by_org') elem
   WHERE elem->>'org_id' = 'org-a-2639';
  PERFORM tests.assert(org_a IS NOT NULL, '2639: org-a present in health');
  PERFORM tests.assert((org_a->>'queued')::int = 0, '2639: org-a queued count isolated');
  PERFORM tests.assert((org_a->>'dead_letter')::int = 2, '2639: org-a dead-letter count');
  PERFORM tests.assert((org_a->>'last_dead_letter_error') = 'bad scope',
    '2639: health reports the most recent dead-letter error, not alphabetical max');

  h := public.connector_sync_queue_health('org-b-2639', '2026-01-02T00:06:30Z'::timestamptz);
  PERFORM tests.assert((h->'totals'->>'queued')::int = 1, '2639: filtered health scoped to org-b');
  PERFORM tests.assert(jsonb_array_length(h->'by_org') = 1, '2639: filtered health returns one org');
  PERFORM tests.assert((h->'by_org'->0->>'org_id') = 'org-b-2639', '2639: filtered org is org-b');
END $$;

-- ── 8. Dead-letter parking clears after a successful replay ────────────────
DO $$
DECLARE
  r JSONB;
  j JSONB;
  v_job UUID;
  v_token UUID;
  v_conn UUID := 'aa000000-0000-0000-0000-000000000003'::uuid;
BEGIN
  -- Close the health-check queued job from §7 so this scenario only sees v_conn.
  UPDATE public.connector_sync_jobs
     SET status = 'done', finished_at = '2026-01-02T00:06:31Z'
   WHERE org_id = 'org-b-2639' AND status = 'queued';

  INSERT INTO public.connectors (id, org_id, source_type, config, graph_id, config_generation)
  VALUES (v_conn, 'org-a-2639', 'notion', '{}'::jsonb, 'graph-a-2639', 1)
  ON CONFLICT (id) DO NOTHING;

  r := public.enqueue_connector_sync_job('org-a-2639', v_conn, 'manual', 'park-1', 1, '2026-01-03T00:00:00Z'::timestamptz);
  PERFORM tests.assert((r->>'enqueued')::boolean = true, '2639: park-test job enqueued');
  r := public.claim_connector_sync_job('worker-1', 60, '2026-01-03T00:00:01Z'::timestamptz, 1);
  j := r->'job';
  v_job := (j->>'job_id')::uuid;
  v_token := (j->>'lock_token')::uuid;
  r := public.fail_connector_sync_job('org-a-2639', v_conn, v_job, v_token, 'permanent', false, 0, '2026-01-03T00:00:02Z'::timestamptz);
  PERFORM tests.assert((r->>'status') = 'dead_letter', '2639: park-test dead-lettered');

  r := public.enqueue_connector_sync_job('org-a-2639', v_conn, 'schedule', NULL, 2, '2026-01-03T00:00:03Z'::timestamptz);
  PERFORM tests.assert((r->>'reason') = 'dead_letter_parked', '2639: parked before replay');

  r := public.enqueue_connector_sync_job('org-a-2639', v_conn, 'manual', 'park-replay', 2, '2026-01-03T00:00:04Z'::timestamptz);
  PERFORM tests.assert((r->>'enqueued')::boolean = true, '2639: manual replay after dead-letter enqueues');
  r := public.claim_connector_sync_job('worker-1', 60, '2026-01-03T00:00:05Z'::timestamptz, 1);
  j := r->'job';
  v_job := (j->>'job_id')::uuid;
  v_token := (j->>'lock_token')::uuid;
  r := public.complete_connector_sync_job('org-a-2639', v_conn, v_job, v_token, '{"page": 7}'::jsonb, NULL, '2026-01-03T00:00:06Z'::timestamptz);
  PERFORM tests.assert((r->>'completed')::boolean = true, '2639: replay completes');

  r := public.enqueue_connector_sync_job('org-a-2639', v_conn, 'schedule', NULL, 2, '2026-01-03T00:00:07Z'::timestamptz);
  PERFORM tests.assert((r->>'enqueued')::boolean = true, '2639: schedule unparks after successful replay');
END $$;

-- ── 9. Cancelled stale job reports stale generation on old-token calls ──────
DO $$
DECLARE
  r JSONB;
  j JSONB;
  v_job UUID;
  v_token UUID;
  v_conn UUID := 'aa000000-0000-0000-0000-000000000003'::uuid;
BEGIN
  -- Complete the schedule job from §8 first so the connecting state is clean.
  r := public.claim_connector_sync_job('worker-1', 60, '2026-01-03T00:00:08Z'::timestamptz, 1);
  PERFORM tests.assert((r->>'claimed')::boolean = true, '2639: §8 schedule job claimable');
  j := r->'job';
  r := public.complete_connector_sync_job('org-a-2639', v_conn, (j->>'job_id')::uuid, (j->>'lock_token')::uuid, '{"page": 8}'::jsonb, NULL, '2026-01-03T00:00:09Z'::timestamptz);
  PERFORM tests.assert((r->>'completed')::boolean = true, '2639: §8 schedule job completes');

  r := public.enqueue_connector_sync_job('org-a-2639', v_conn, 'manual', 'stale-cancel', 5, '2026-01-03T00:00:10Z'::timestamptz);
  r := public.claim_connector_sync_job('worker-1', 60, '2026-01-03T00:00:11Z'::timestamptz, 1);
  j := r->'job';
  v_job := (j->>'job_id')::uuid;
  v_token := (j->>'lock_token')::uuid;

  UPDATE public.connectors SET config_generation = 2 WHERE id = v_conn;
  -- Another worker's claim observes the rotation and cancels the stale job.
  r := public.claim_connector_sync_job('worker-2', 60, '2026-01-03T00:00:12Z'::timestamptz, 1);
  PERFORM tests.assert((r->>'cancelled_stale')::int = 1, '2639: stale running job cancelled by claim');

  r := public.complete_connector_sync_job('org-a-2639', v_conn, v_job, v_token, '{"page": 99}'::jsonb, NULL, '2026-01-03T00:00:13Z'::timestamptz);
  PERFORM tests.assert((r->>'completed')::boolean = false, '2639: old token cannot complete cancelled job');
  PERFORM tests.assert((r->>'reason') = 'stale_config_generation', '2639: cancelled stale completes as stale reason');
  r := public.fail_connector_sync_job('org-a-2639', v_conn, v_job, v_token, 'stale', false, 0, '2026-01-03T00:00:14Z'::timestamptz);
  PERFORM tests.assert((r->>'failed')::boolean = true, '2639: old token fail reports failure');
  PERFORM tests.assert((r->>'status') = 'cancelled', '2639: old token fail reports cancelled');
  PERFORM tests.assert((r->>'reason') = 'stale_config_generation', '2639: old token fail reports stale reason');
  PERFORM tests.assert(
    (SELECT sync_cursor FROM public.connectors WHERE id = v_conn) = '{"page": 8}'::jsonb,
    '2639: stale cancelled job did not advance cursor');
END $$;

-- ── 10. Admission ledger: record, take-by-coordinate, clear-by-job ──────────
DO $$
DECLARE
  r JSONB;
  j JSONB;
  v_job UUID;
  v_conn UUID := 'aa000000-0000-0000-0000-000000000004'::uuid;
BEGIN
  INSERT INTO public.connectors (id, org_id, source_type, config, graph_id, config_generation)
  VALUES (v_conn, 'org-a-2639', 'asana', '{}'::jsonb, 'graph-a-2639', 1)
  ON CONFLICT (id) DO NOTHING;
  r := public.enqueue_connector_sync_job('org-a-2639', v_conn, 'manual', 'ledger-1', 5, '2026-01-04T00:00:00Z'::timestamptz);
  v_job := (r->>'job_id')::uuid;

  r := public.record_connector_sync_admitted_points(
    v_job, 'org-a-2639', v_conn,
    '[{"coordinate":"coord-a","point_id":"pt-1"},{"coordinate":"coord-a","point_id":"pt-2"},{"coordinate":"coord-b","point_id":"pt-3"}]'::jsonb,
    '2026-01-04T00:00:01Z'::timestamptz);
  PERFORM tests.assert((r->>'recorded')::int = 3, '2639: ledger records three points');
  PERFORM tests.assert(
    (SELECT external_coordinate FROM public.connector_sync_admitted_points
      WHERE job_id = v_job LIMIT 1) <> 'coord-a',
    '2639: ledger stores coordinate hash, not raw coordinate');

  r := public.list_connector_sync_admitted_points('org-a-2639', v_conn, 'coord-a');
  PERFORM tests.assert(jsonb_array_length(r->'point_ids') = 2, '2639: list returns matching coordinate ids');
  PERFORM tests.assert((r->'point_ids') ? 'pt-1' AND (r->'point_ids') ? 'pt-2', '2639: list returns both ids');
  r := public.delete_connector_sync_admitted_point('org-a-2639', v_conn, 'coord-a', 'pt-1');
  PERFORM tests.assert((r->>'deleted')::int = 1, '2639: delete removes one ledger row');
  r := public.list_connector_sync_admitted_points('org-a-2639', v_conn, 'coord-a');
  PERFORM tests.assert(jsonb_array_length(r->'point_ids') = 1, '2639: list reflects deletion');
  r := public.delete_connector_sync_admitted_point('org-a-2639', v_conn, 'coord-a', 'pt-2');
  PERFORM tests.assert((r->>'deleted')::int = 1, '2639: delete removes second ledger row');
  r := public.delete_connector_sync_admitted_point('org-a-2639', v_conn, 'coord-a', 'pt-2');
  PERFORM tests.assert((r->>'deleted')::int = 0, '2639: delete is idempotent');

  r := public.clear_connector_sync_job_admissions(v_job);
  PERFORM tests.assert((r->>'cleared')::int = 1, '2639: clear removes remaining job admissions');
  PERFORM tests.assert(
    (SELECT count(*) FROM public.connector_sync_admitted_points WHERE job_id = v_job) = 0,
    '2639: ledger empty after clear');
END $$;

-- ── 11. Running job webhook follow-up, retry, and lease serialization ──
DO $$
DECLARE
  r JSONB;
  j JSONB;
  v_conn UUID := 'cc000000-0000-0000-0000-000000000001'::uuid;
  v_first UUID;
  v_second UUID;
  v_token UUID;
BEGIN
  INSERT INTO public.organizations (id, name, graph_name)
  VALUES ('org-c-2639', 'Queue Org C', 'org_c_2639')
  ON CONFLICT (id) DO NOTHING;
  INSERT INTO public.connectors (id, org_id, source_type, config, graph_id, config_generation)
  VALUES (v_conn, 'org-c-2639', 'webhook_follow_up_test', '{}'::jsonb,
          'graph-c-2639', 1)
  ON CONFLICT (id) DO NOTHING;

  r := public.enqueue_connector_sync_job(
    'org-c-2639', v_conn, 'schedule', NULL, 3, '2026-01-05T00:00:00Z'::timestamptz);
  v_first := (r->>'job_id')::uuid;
  r := public.claim_connector_sync_job(
    'worker-c', 60, '2026-01-05T00:00:01Z'::timestamptz, 2,
    ARRAY['webhook_follow_up_test']);
  j := r->'job';
  PERFORM tests.assert((r->>'claimed')::boolean = true, '2639: org-c first job claimed');
  PERFORM tests.assert((j->>'job_id')::uuid = v_first, '2639: claimed the org-c job');
  v_token := (j->>'lock_token')::uuid;

  -- Lease heartbeat renews locked_until while the worker is executing.
  r := public.renew_connector_sync_job(
    'org-c-2639', v_conn, v_first, v_token, 120,
    '2026-01-05T00:00:02Z'::timestamptz);
  PERFORM tests.assert((r->>'renewed')::boolean = true,
    '2639: lease renew succeeds for live claim');
  PERFORM tests.assert(
    (SELECT locked_until FROM public.connector_sync_jobs WHERE job_id = v_first)
      = '2026-01-05T00:02:02Z'::timestamptz,
    '2639: lease renewal extends locked_until');
  r := public.renew_connector_sync_job(
    'org-c-2639', v_conn, v_first, '00000000-0000-0000-0000-000000000099'::uuid,
    120, '2026-01-05T00:00:02Z'::timestamptz);
  PERFORM tests.assert((r->>'renewed')::boolean = false,
    '2639: lease renew refuses wrong lock token');

  -- A webhook while the job is running creates a queued follow-up (not a
  -- coalesce onto the already-polled running job) and keeps its delivery key.
  r := public.enqueue_connector_sync_job(
    'org-c-2639', v_conn, 'webhook', 'delivery-c', 3,
    '2026-01-05T00:00:02Z'::timestamptz);
  PERFORM tests.assert((r->>'enqueued')::boolean = true,
    '2639: webhook during running enqueues follow-up');
  v_second := (r->>'job_id')::uuid;
  PERFORM tests.assert(v_second <> v_first, '2639: follow-up has a new job_id');
  r := public.enqueue_connector_sync_job(
    'org-c-2639', v_conn, 'webhook', 'delivery-c', 3,
    '2026-01-05T00:00:03Z'::timestamptz);
  PERFORM tests.assert((r->>'reason') = 'duplicate_idempotency_key',
    '2639: follow-up delivery key deduplicates');
  PERFORM tests.assert((r->>'job_id')::uuid = v_second,
    '2639: delivery key resolves to follow-up');

  -- Claim serializes per connector even when tenant cap allows another slot.
  r := public.claim_connector_sync_job(
    'worker-c2', 60, '2026-01-05T00:00:04Z'::timestamptz, 2,
    ARRAY['webhook_follow_up_test']);
  PERFORM tests.assert((r->>'claimed')::boolean = false,
    '2639: queued follow-up not claimed while connector running');

  -- Retryable failure requeues even while the follow-up is already queued.
  r := public.fail_connector_sync_job(
    'org-c-2639', v_conn, v_first, v_token, 'upstream 503', true, 0,
    '2026-01-05T00:00:05Z'::timestamptz);
  PERFORM tests.assert((r->>'failed')::boolean = true,
    '2639: retryable fail with queued follow-up succeeds');
  PERFORM tests.assert((r->>'status') = 'queued',
    '2639: failed running job requeues beside follow-up');

  r := public.claim_connector_sync_job(
    'worker-c3', 60, '2026-01-05T00:00:06Z'::timestamptz, 2,
    ARRAY['webhook_follow_up_test']);
  PERFORM tests.assert((r->>'claimed')::boolean = true,
    '2639: one of the two queued jobs claimed');
  r := public.claim_connector_sync_job(
    'worker-c4', 60, '2026-01-05T00:00:07Z'::timestamptz, 2,
    ARRAY['webhook_follow_up_test']);
  PERFORM tests.assert((r->>'claimed')::boolean = false,
    '2639: second queued job not claimed while first running');

  -- Lease expiry requeues the running job beside the other queued job.
  r := public.claim_connector_sync_job(
    'worker-c5', 60, '2026-01-05T00:01:10Z'::timestamptz, 2,
    ARRAY['webhook_follow_up_test']);
  PERFORM tests.assert((r->>'claimed')::boolean = true,
    '2639: expired lease requeued beside queued follow-up and reclaimed');
END $$;

-- ── 12. Cursor tombstone fence with raw coordinate ─────────────────────────
DO $$
DECLARE
  r JSONB;
  j JSONB;
  v_conn UUID := 'dd000000-0000-0000-0000-000000000001'::uuid;
  v_job UUID;
  v_token UUID;
BEGIN
  INSERT INTO public.organizations (id, name, graph_name)
  VALUES ('org-d-2639', 'Queue Org D', 'org_d_2639')
  ON CONFLICT (id) DO NOTHING;
  INSERT INTO public.connectors (id, org_id, source_type, config, graph_id, config_generation)
  VALUES (v_conn, 'org-d-2639', 'cursor_fence_test', '{}'::jsonb,
          'graph-d-2639', 1)
  ON CONFLICT (id) DO NOTHING;
  INSERT INTO public.connector_erasure_tombstones
    (org_id, connector_id, logical_source_key, external_coordinate, erased_at)
  VALUES ('org-d-2639', v_conn, 'cursor_fence_test:' || v_conn::text,
          'acct:item:2', '2026-01-06T00:00:00Z'::timestamptz),
         ('org-d-2639', v_conn, 'cursor_fence_test:' || v_conn::text,
          'doc:1234', '2026-01-06T00:00:00Z'::timestamptz),
         ('org-d-2639', v_conn, 'cursor_fence_test:' || v_conn::text,
          'acct:item:1234', '2026-01-06T00:00:00Z'::timestamptz),
         ('org-d-2639', v_conn, 'cursor_fence_test:' || v_conn::text,
          'a"b', '2026-01-06T00:00:00Z'::timestamptz),
         ('org-d-2639', v_conn, 'cursor_fence_test:' || v_conn::text,
          '客户:用户id', '2026-01-06T00:00:00Z'::timestamptz),
         ('org-d-2639', v_conn, 'cursor_fence_test:' || v_conn::text,
          'acct:item:1e+20', '2026-01-06T00:00:00Z'::timestamptz),
         ('org-d-2639', v_conn, 'cursor_fence_test:' || v_conn::text,
          'acct:item:0.0000005', '2026-01-06T00:00:00Z'::timestamptz),
         ('org-d-2639', v_conn, 'cursor_fence_test:' || v_conn::text,
          'acct:item:100000000000000000000', '2026-01-06T00:00:00Z'::timestamptz),
         ('org-d-2639', v_conn, 'cursor_fence_test:' || v_conn::text,
          'acct:item:1e999999', '2026-01-06T00:00:00Z'::timestamptz),
         ('org-d-2639', v_conn, 'cursor_fence_test:' || v_conn::text,
          'acct:2', '2026-01-06T00:00:00Z'::timestamptz)
  ON CONFLICT DO NOTHING;
  r := public.enqueue_connector_sync_job(
    'org-d-2639', v_conn, 'manual', NULL, 5, '2026-01-06T00:00:00Z'::timestamptz);
  v_job := (r->>'job_id')::uuid;
  r := public.claim_connector_sync_job(
    'worker-d', 60, '2026-01-06T00:00:01Z'::timestamptz, 1,
    ARRAY['cursor_fence_test']);
  v_token := ((r->'job')->>'lock_token')::uuid;
  r := public.complete_connector_sync_job(
    'org-d-2639', v_conn, v_job, v_token,
    '{"page":1,"last":"acct:item:2"}'::jsonb, '{"ok":true}'::jsonb,
    '2026-01-06T00:00:02Z'::timestamptz);
  PERFORM tests.assert((r->>'completed')::boolean = false,
    '2639: cursor with erased coordinate refused');
  PERFORM tests.assert((r->>'reason') = 'erased_cursor_tombstoned',
    '2639: cursor fence reasons erased_cursor_tombstoned');
  PERFORM tests.assert(
    (SELECT sync_cursor FROM public.connectors WHERE id = v_conn) IS NULL,
    '2639: refused cursor did not advance connector');
  r := public.complete_connector_sync_job(
    'org-d-2639', v_conn, v_job, v_token,
    '{"since_id":1234}'::jsonb, '{"ok":true}'::jsonb,
    '2026-01-06T00:00:03Z'::timestamptz);
  PERFORM tests.assert((r->>'reason') = 'erased_cursor_tombstoned',
    '2639: cursor numeric suffix tombstone refused');
  r := public.complete_connector_sync_job(
    'org-d-2639', v_conn, v_job, v_token,
    '{"last":"a\"b"}'::jsonb, '{"ok":true}'::jsonb,
    '2026-01-06T00:00:04Z'::timestamptz);
  PERFORM tests.assert((r->>'reason') = 'erased_cursor_tombstoned',
    '2639: cursor JSON-escaped coordinate refused');
  r := public.complete_connector_sync_job(
    'org-d-2639', v_conn, v_job, v_token,
    '{"last":"客户:用户id"}'::jsonb, '{"ok":true}'::jsonb,
    '2026-01-06T00:00:05Z'::timestamptz);
  PERFORM tests.assert((r->>'reason') = 'erased_cursor_tombstoned',
    '2639: cursor unicode coordinate refused');
  r := public.complete_connector_sync_job(
    'org-d-2639', v_conn, v_job, v_token,
    '{"since_id":1e20}'::jsonb, '{"ok":true}'::jsonb,
    '2026-01-06T00:00:06Z'::timestamptz);
  PERFORM tests.assert((r->>'reason') = 'erased_cursor_tombstoned',
    '2639: scientific cursor refuses 1e+20 tombstone');
  r := public.complete_connector_sync_job(
    'org-d-2639', v_conn, v_job, v_token,
    '{"since_id":5e-7}'::jsonb, '{"ok":true}'::jsonb,
    '2026-01-06T00:00:07Z'::timestamptz);
  PERFORM tests.assert((r->>'reason') = 'erased_cursor_tombstoned',
    '2639: scientific cursor matches decimal tombstone');
  r := public.complete_connector_sync_job(
    'org-d-2639', v_conn, v_job, v_token,
    '{"since_id":"100000000000000000000"}'::jsonb, '{"ok":true}'::jsonb,
    '2026-01-06T00:00:07Z'::timestamptz);
  PERFORM tests.assert((r->>'reason') = 'erased_cursor_tombstoned',
    '2639: numeric string cursor matches scientific tombstone');
  r := public.complete_connector_sync_job(
    'org-d-2639', v_conn, v_job, v_token,
    '{"since_id":"1e+20"}'::jsonb, '{"ok":true}'::jsonb,
    '2026-01-06T00:00:07Z'::timestamptz);
  PERFORM tests.assert((r->>'reason') = 'erased_cursor_tombstoned',
    '2639: scientific string cursor matches decimal tombstone');
  r := public.complete_connector_sync_job(
    'org-d-2639', v_conn, v_job, v_token,
    '{"page_token":"cursor-acct:2"}'::jsonb, '{"ok":true}'::jsonb,
    '2026-01-06T00:00:07Z'::timestamptz);
  PERFORM tests.assert((r->>'reason') = 'erased_cursor_tombstoned',
    '2639: hyphen-adjacent erased coordinate refused');
  r := public.complete_connector_sync_job(
    'org-d-2639', v_conn, v_job, v_token,
    '{"last":"doc:12345"}'::jsonb, '{"ok":true}'::jsonb,
    '2026-01-06T00:00:08Z'::timestamptz);
  PERFORM tests.assert((r->>'completed')::boolean = true,
    '2639: boundary-negative cursor doc:12345 not refused by doc:1234');
  -- Adjacent large integer ID must not match 1e+20 numerically.
  r := public.enqueue_connector_sync_job(
    'org-d-2639', v_conn, 'manual', NULL, 5, '2026-01-06T00:00:09Z'::timestamptz);
  v_job := (r->>'job_id')::uuid;
  r := public.claim_connector_sync_job(
    'worker-d2', 60, '2026-01-06T00:00:10Z'::timestamptz, 1,
    ARRAY['cursor_fence_test']);
  v_token := ((r->'job')->>'lock_token')::uuid;
  r := public.complete_connector_sync_job(
    'org-d-2639', v_conn, v_job, v_token,
    '{"since_id":100000000000000000001}'::jsonb, '{"ok":true}'::jsonb,
    '2026-01-06T00:00:11Z'::timestamptz);
  PERFORM tests.assert((r->>'completed')::boolean = true,
    '2639: adjacent large integer cursor not refused by 1e+20 tombstone');
  PERFORM tests.assert(
    (SELECT sync_cursor FROM public.connectors WHERE id = v_conn)
      = '{"since_id":100000000000000000001}'::jsonb,
    '2639: huge-exponent tombstone did not overflow numeric fence');
END $$;

-- ── 13. Terminal job retention prune ───────────────────────────────────────
DO $$
DECLARE
  r JSONB;
  v_conn UUID := 'dd000000-0000-0000-0000-000000000001'::uuid;
  v_job UUID;
  v_token UUID;
BEGIN
  r := public.enqueue_connector_sync_job(
    'org-d-2639', v_conn, 'manual', NULL, 5, '2026-01-06T01:00:00Z'::timestamptz);
  v_job := (r->>'job_id')::uuid;
  r := public.claim_connector_sync_job(
    'worker-d3', 60, '2026-01-06T01:00:01Z'::timestamptz, 1,
    ARRAY['cursor_fence_test']);
  v_token := ((r->'job')->>'lock_token')::uuid;
  r := public.complete_connector_sync_job(
    'org-d-2639', v_conn, v_job, v_token,
    '{"page":1}'::jsonb, '{"ok":true}'::jsonb,
    '2026-01-06T01:00:02Z'::timestamptz);
  PERFORM tests.assert((r->>'completed')::boolean = true,
    '2639: retention job completed');
  r := public.prune_connector_sync_jobs(
    '2026-01-07T00:00:00Z'::timestamptz, 'org-d-2639');
  PERFORM tests.assert((r->>'deleted')::int >= 1,
    '2639: prune removes old terminal jobs');
  PERFORM tests.assert(
    (SELECT count(*) FROM public.connector_sync_jobs WHERE job_id = v_job) = 0,
    '2639: pruned job row removed');
END $$;

-- ── 14. Serialized erasure scrub RPC (keys + values) ───────────────────────
DO $$
DECLARE
  r JSONB;
  v_conn UUID := 'dd000000-0000-0000-0000-000000000001'::uuid;
BEGIN
  UPDATE public.connectors
     SET sync_cursor = '{"coord-pii":"v","other":"coord-pii"}'::jsonb,
         last_error = 'err coord-pii,coord-pii'
   WHERE id = v_conn AND org_id = 'org-d-2639';
  r := public.scrub_connector_sync_erasure(
    'org-d-2639', v_conn, ARRAY['coord-pii']);
  PERFORM tests.assert((r->>'cursor_scrubbed')::boolean = true,
    '2639: scrub RPC scrubs connector cursor');
  PERFORM tests.assert((r->>'error_scrubbed')::boolean = true,
    '2639: scrub RPC scrubs connector last_error');
  PERFORM tests.assert(
    (SELECT sync_cursor FROM public.connectors WHERE id = v_conn)
      = '{"[ERASED]":"v","other":"[ERASED]"}'::jsonb,
    '2639: scrub RPC scrubs cursor keys and values');
  PERFORM tests.assert(
    (SELECT last_error FROM public.connectors WHERE id = v_conn)
      = 'err [ERASED],[ERASED]',
    '2639: scrub RPC scrubs last_error occurrences');
  UPDATE public.connectors
     SET sync_cursor = '{"note":"acct:item:1234","num":"1e3"}'::jsonb
   WHERE id = v_conn AND org_id = 'org-d-2639';
  r := public.scrub_connector_sync_erasure(
    'org-d-2639', v_conn, ARRAY['1234', 'acct:item:1234', '1000']);
  PERFORM tests.assert(
    (SELECT sync_cursor FROM public.connectors WHERE id = v_conn)
      = '{"note":"[ERASED]","num":"[ERASED]"}'::jsonb,
    '2639: scrub RPC longest-token and numeric-string equivalence');
END $$;

-- ── Cleanup ─────────────────────────────────────────────────────────────────
DELETE FROM public.connector_sync_jobs
 WHERE org_id IN ('org-a-2639', 'org-b-2639', 'org-c-2639', 'org-d-2639');
DELETE FROM public.connectors
 WHERE id IN (
   'aa000000-0000-0000-0000-000000000001'::uuid,
   'aa000000-0000-0000-0000-000000000002'::uuid,
   'aa000000-0000-0000-0000-000000000003'::uuid,
   'aa000000-0000-0000-0000-000000000004'::uuid,
   'bb000000-0000-0000-0000-000000000001'::uuid,
   'cc000000-0000-0000-0000-000000000001'::uuid,
   'dd000000-0000-0000-0000-000000000001'::uuid
 );
DELETE FROM public.organizations
 WHERE id IN ('org-a-2639', 'org-b-2639', 'org-c-2639', 'org-d-2639');
