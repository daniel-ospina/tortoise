-- ============================================================================
-- Migration 20261228000001: Durable connector sync job queue (#2639, AD-1)
-- ----------------------------------------------------------------------------
-- Durable Postgres lease queue for the multi-source connector sync engine.
-- AD-1 chose Postgres SELECT ... FOR UPDATE SKIP LOCKED (no Temporal / Inngest /
-- Redis). PGMQ was compared and is not enabled: a dedicated table + RPCs gives
-- the same visibility-timeout/lease model without an extension dependency.
--
--   1. public.connector_sync_jobs — one row per sync work reference. It carries
--      SCOPED WORK REFERENCES ONLY (org_id, connector_id, trigger,
--      config_generation) — never credentials, raw payloads or transcripts.
--      The queue is a transport, not the authority for knowledge or completion.
--   2. RPCs (service_role only, SECURITY DEFINER, search_path pinned):
--        enqueue_connector_sync_job(...)   idempotent enqueue (one active job
--                                          per connector + optional idempotency
--                                          key for webhook delivery identity)
--        claim_connector_sync_job(...)     lease claim via FOR UPDATE SKIP
--                                          LOCKED; reaps expired leases first
--                                          (crash recovery); enforces
--                                          per-tenant running-job isolation;
--                                          cancels stale-generation jobs
--        complete_connector_sync_job(...)  atomic cursor advance + job done,
--                                          fenced on config_generation and the
--                                          claim's lock_token (idempotent retry)
--        fail_connector_sync_job(...)      retry with caller-computed
--                                          exponential+jittered backoff, or
--                                          dead-letter after max_attempts
--        connector_sync_queue_health(...)  structured health / lag / error
--                                          metrics (totals + per-org isolation)
--
-- Time is an explicit p_at parameter on every RPC so the lease, backoff and
-- lag semantics are testable without wall-clock sleeps; production callers
-- pass one clock read.
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.connector_sync_jobs (
    job_id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id             TEXT NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    connector_id       UUID NOT NULL REFERENCES public.connectors(id) ON DELETE CASCADE,
    trigger            TEXT NOT NULL DEFAULT 'schedule' CHECK (trigger IN (
                           'schedule', 'webhook', 'manual', 'backfill'
                       )),
    idempotency_key    TEXT,
    config_generation  INTEGER NOT NULL CHECK (config_generation >= 1),
    status             TEXT NOT NULL DEFAULT 'queued' CHECK (status IN (
                           'queued', 'running', 'done', 'dead_letter', 'cancelled'
                       )),
    attempt            INTEGER NOT NULL DEFAULT 0 CHECK (attempt >= 0),
    max_attempts       INTEGER NOT NULL DEFAULT 5 CHECK (max_attempts >= 1),
    available_at       timestamptz NOT NULL DEFAULT now(),
    locked_by          TEXT,
    lock_token         UUID,
    locked_until       timestamptz,
    started_at         timestamptz,
    finished_at        timestamptz,
    last_error         TEXT,
    result             JSONB,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    CHECK (idempotency_key IS NULL OR idempotency_key <> '')
);

-- Queued-job coalescing scan. Enqueue serializes on the connector row (FOR
-- UPDATE) and coalesces onto the oldest queued job; a running job may have
-- already polled, so a new enqueue may queue a follow-up behind it and the
-- claim query serializes per connector.
CREATE INDEX IF NOT EXISTS idx_connector_sync_jobs_active_connector
    ON public.connector_sync_jobs(connector_id)
    WHERE status = 'queued';

-- Webhook delivery identity: the same delivery never mints a second job.
CREATE UNIQUE INDEX IF NOT EXISTS idx_connector_sync_jobs_connector_idem
    ON public.connector_sync_jobs(connector_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

-- Claim scan: due queued jobs ordered by availability.
CREATE INDEX IF NOT EXISTS idx_connector_sync_jobs_due
    ON public.connector_sync_jobs(available_at, created_at)
    WHERE status = 'queued';

-- Lease-expiry reap scan.
CREATE INDEX IF NOT EXISTS idx_connector_sync_jobs_lease
    ON public.connector_sync_jobs(locked_until)
    WHERE status = 'running' AND locked_until IS NOT NULL;

-- Per-tenant health/lag aggregation and isolation queries.
CREATE INDEX IF NOT EXISTS idx_connector_sync_jobs_org_status
    ON public.connector_sync_jobs(org_id, status);

-- Dead-letter inspection.
CREATE INDEX IF NOT EXISTS idx_connector_sync_jobs_dead_letter
    ON public.connector_sync_jobs(finished_at DESC)
    WHERE status = 'dead_letter';

ALTER TABLE public.connector_sync_jobs ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS connector_sync_jobs_service_role_all ON public.connector_sync_jobs;
CREATE POLICY connector_sync_jobs_service_role_all ON public.connector_sync_jobs
    FOR ALL TO service_role USING (true) WITH CHECK (true);

REVOKE ALL ON public.connector_sync_jobs FROM anon, authenticated, public;
GRANT ALL ON public.connector_sync_jobs TO service_role;

-- Delivery identity keys outlive the job that absorbed them: a webhook
-- retry after its coalesced job completed still resolves to that job.
CREATE TABLE IF NOT EXISTS public.connector_sync_idempotency_keys (
    id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id             TEXT NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    connector_id       UUID NOT NULL REFERENCES public.connectors(id) ON DELETE CASCADE,
    idempotency_key    TEXT NOT NULL CHECK (btrim(idempotency_key) <> ''),
    job_id             UUID NOT NULL REFERENCES public.connector_sync_jobs(job_id) ON DELETE CASCADE,
    created_at         timestamptz NOT NULL DEFAULT now(),
    UNIQUE (connector_id, idempotency_key)
);

ALTER TABLE public.connector_sync_idempotency_keys ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS connector_sync_idempotency_keys_service_role_all
    ON public.connector_sync_idempotency_keys;
CREATE POLICY connector_sync_idempotency_keys_service_role_all
    ON public.connector_sync_idempotency_keys
    FOR ALL TO service_role USING (true) WITH CHECK (true);
REVOKE ALL ON public.connector_sync_idempotency_keys FROM anon, authenticated, public;
GRANT ALL ON public.connector_sync_idempotency_keys TO service_role;

-- Deliberately NO updated_at trigger: every RPC writes updated_at = p_at
-- explicitly, so the deterministic clock contract (p_at) is never overwritten
-- by wall-clock now().

-- ── 1. Idempotent enqueue ───────────────────────────────────────────────────

CREATE OR REPLACE FUNCTION public.enqueue_connector_sync_job(
    p_org_id TEXT,
    p_connector_id UUID,
    p_trigger TEXT DEFAULT 'schedule',
    p_idempotency_key TEXT DEFAULT NULL,
    p_max_attempts INTEGER DEFAULT 5,
    p_at timestamptz DEFAULT now()
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_conn public.connectors%ROWTYPE;
    v_existing public.connector_sync_jobs%ROWTYPE;
    v_inserted public.connector_sync_jobs%ROWTYPE;
    v_key TEXT;
BEGIN
    IF p_trigger IS NULL OR p_trigger NOT IN ('schedule', 'webhook', 'manual', 'backfill') THEN
        RETURN jsonb_build_object('enqueued', false, 'reason', 'invalid_trigger');
    END IF;
    IF p_max_attempts IS NULL OR p_max_attempts < 1 OR p_max_attempts > 50 THEN
        RETURN jsonb_build_object('enqueued', false, 'reason', 'invalid_max_attempts');
    END IF;

    v_key := NULLIF(btrim(COALESCE(p_idempotency_key, '')), '');

    SELECT * INTO v_conn
      FROM public.connectors
     WHERE id = p_connector_id
       AND org_id = p_org_id
       FOR UPDATE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('enqueued', false, 'reason', 'connector_not_found');
    END IF;

    IF v_key IS NOT NULL THEN
        SELECT j.* INTO v_existing
          FROM public.connector_sync_idempotency_keys k
          JOIN public.connector_sync_jobs j ON j.job_id = k.job_id
         WHERE k.connector_id = p_connector_id
           AND k.org_id = p_org_id
           AND k.idempotency_key = v_key;
        IF NOT FOUND THEN
            SELECT * INTO v_existing
              FROM public.connector_sync_jobs
             WHERE connector_id = p_connector_id
               AND org_id = p_org_id
               AND idempotency_key = v_key;
        END IF;
        IF FOUND THEN
            RETURN jsonb_build_object(
                'enqueued', false,
                'reason', 'duplicate_idempotency_key',
                'job_id', v_existing.job_id,
                'status', v_existing.status,
                'config_generation', v_existing.config_generation
            );
        END IF;
    END IF;

    -- A dead-lettered job is PARKED: the scheduled sweep must not resurrect it
    -- into an infinite retry loop. Rotation (generation bump) or an explicit
    -- manual/backfill replay creates a fresh job.
    IF p_trigger = 'schedule' THEN
        SELECT * INTO v_existing
          FROM public.connector_sync_jobs j
         WHERE j.connector_id = p_connector_id
           AND j.org_id = p_org_id
           AND j.status = 'dead_letter'
           AND j.config_generation = v_conn.config_generation
           AND NOT EXISTS (
               SELECT 1
                 FROM public.connector_sync_jobs d
                WHERE d.connector_id = j.connector_id
                  AND d.org_id = j.org_id
                  AND d.config_generation = j.config_generation
                  AND d.status = 'done'
                  AND COALESCE(d.finished_at, d.updated_at)
                      > COALESCE(j.finished_at, j.updated_at)
           )
         ORDER BY j.finished_at DESC NULLS LAST, j.created_at DESC
         LIMIT 1;
        IF FOUND THEN
            RETURN jsonb_build_object(
                'enqueued', false,
                'reason', 'dead_letter_parked',
                'job_id', v_existing.job_id,
                'status', v_existing.status,
                'config_generation', v_existing.config_generation
            );
        END IF;
    END IF;

    SELECT * INTO v_existing
      FROM public.connector_sync_jobs
     WHERE connector_id = p_connector_id
       AND org_id = p_org_id
       AND status = 'queued'
       AND config_generation = v_conn.config_generation
     ORDER BY created_at ASC, job_id ASC
     LIMIT 1;
    IF FOUND THEN
        IF v_key IS NOT NULL THEN
            INSERT INTO public.connector_sync_idempotency_keys (
                org_id, connector_id, idempotency_key, job_id, created_at
            ) VALUES (
                p_org_id, p_connector_id, v_key, v_existing.job_id, p_at
            ) ON CONFLICT DO NOTHING;
        END IF;
        RETURN jsonb_build_object(
            'enqueued', false,
            'reason', 'active_job_exists',
            'job_id', v_existing.job_id,
            'status', v_existing.status,
            'config_generation', v_existing.config_generation
        );
    END IF;

    INSERT INTO public.connector_sync_jobs (
        org_id, connector_id, trigger, idempotency_key, config_generation,
        max_attempts, available_at, created_at, updated_at
    ) VALUES (
        p_org_id, p_connector_id, p_trigger, v_key, v_conn.config_generation,
        p_max_attempts, p_at, p_at, p_at
    )
    ON CONFLICT DO NOTHING
    RETURNING * INTO v_inserted;

    IF NOT FOUND THEN
        -- Lost a concurrent enqueue race: return the row that won.
        SELECT * INTO v_existing
          FROM public.connector_sync_jobs
         WHERE connector_id = p_connector_id
           AND org_id = p_org_id
           AND (
               (v_key IS NOT NULL AND idempotency_key = v_key)
               OR status IN ('queued', 'running')
           )
         ORDER BY created_at ASC
         LIMIT 1;
        IF FOUND THEN
            IF v_key IS NOT NULL THEN
                INSERT INTO public.connector_sync_idempotency_keys (
                    org_id, connector_id, idempotency_key, job_id, created_at
                ) VALUES (
                    p_org_id, p_connector_id, v_key, v_existing.job_id, p_at
                ) ON CONFLICT DO NOTHING;
            END IF;
            RETURN jsonb_build_object(
                'enqueued', false,
                'reason', 'concurrent_enqueue',
                'job_id', v_existing.job_id,
                'status', v_existing.status,
                'config_generation', v_existing.config_generation
            );
        END IF;
        RETURN jsonb_build_object('enqueued', false, 'reason', 'concurrent_enqueue');
    END IF;

    IF v_key IS NOT NULL THEN
        INSERT INTO public.connector_sync_idempotency_keys (
            org_id, connector_id, idempotency_key, job_id, created_at
        ) VALUES (
            p_org_id, p_connector_id, v_key, v_inserted.job_id, p_at
        ) ON CONFLICT DO NOTHING;
    END IF;

    RETURN jsonb_build_object(
        'enqueued', true,
        'reason', 'enqueued',
        'job_id', v_inserted.job_id,
        'org_id', v_inserted.org_id,
        'connector_id', v_inserted.connector_id,
        'trigger', v_inserted.trigger,
        'status', v_inserted.status,
        'config_generation', v_inserted.config_generation,
        'max_attempts', v_inserted.max_attempts,
        'available_at', v_inserted.available_at
    );
END;
$$;

REVOKE ALL ON FUNCTION public.enqueue_connector_sync_job(TEXT, UUID, TEXT, TEXT, INTEGER, timestamptz)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.enqueue_connector_sync_job(TEXT, UUID, TEXT, TEXT, INTEGER, timestamptz)
    TO service_role;

-- ── 2. Lease claim via SELECT ... FOR UPDATE SKIP LOCKED ────────────────────

CREATE OR REPLACE FUNCTION public.claim_connector_sync_job(
    p_worker_id TEXT,
    p_lease_seconds INTEGER DEFAULT 120,
    p_at timestamptz DEFAULT now(),
    p_max_tenant_running INTEGER DEFAULT 1,
    p_source_types TEXT[] DEFAULT NULL,
    p_org_id TEXT DEFAULT NULL,
    p_graph_id TEXT DEFAULT NULL
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_reaped INTEGER := 0;
    v_cancelled INTEGER := 0;
    v_running INTEGER := 0;
    v_org RECORD;
    v_job_id UUID;
    v_conn_id UUID;
    v_job public.connector_sync_jobs%ROWTYPE;
    v_conn public.connectors%ROWTYPE;
    v_locked_connectors UUID[];
BEGIN
    IF p_worker_id IS NULL OR btrim(p_worker_id) = '' THEN
        RETURN jsonb_build_object('claimed', false, 'reason', 'missing_worker_id');
    END IF;
    IF p_lease_seconds IS NULL OR p_lease_seconds < 1 OR p_lease_seconds > 3600 THEN
        RETURN jsonb_build_object('claimed', false, 'reason', 'invalid_lease_seconds');
    END IF;
    IF p_max_tenant_running IS NULL OR p_max_tenant_running < 1 OR p_max_tenant_running > 100 THEN
        RETURN jsonb_build_object('claimed', false, 'reason', 'invalid_max_tenant_running');
    END IF;

    -- Reap expired leases (worker crash recovery). Lock connectors first
    -- (connector->job order shared with complete/fail/erasure scrub).
    SELECT array_agg(locked.id)
      INTO v_locked_connectors
      FROM (
          SELECT c.id
            FROM public.connectors c
           WHERE EXISTS (
               SELECT 1
                 FROM public.connector_sync_jobs j
                WHERE j.org_id = c.org_id
                  AND j.connector_id = c.id
                  AND j.status = 'running'
                  AND j.locked_until IS NOT NULL
                  AND j.locked_until <= p_at
                  AND (p_org_id IS NULL OR j.org_id = p_org_id)
                  AND (p_graph_id IS NULL OR c.graph_id::text = p_graph_id)
                  AND (p_source_types IS NULL OR c.source_type = ANY(p_source_types))
           )
           ORDER BY c.id
             FOR UPDATE SKIP LOCKED
      ) locked;
    WITH expired AS (
        UPDATE public.connector_sync_jobs j
           SET status = CASE WHEN j.attempt >= j.max_attempts THEN 'dead_letter' ELSE 'queued' END,
               finished_at = CASE WHEN j.attempt >= j.max_attempts THEN p_at ELSE NULL END,
               available_at = p_at,
               last_error = CASE WHEN j.attempt >= j.max_attempts
                                 THEN 'lease_expired_after_max_attempts'
                                 ELSE 'lease_expired' END,
               locked_by = NULL,
               lock_token = NULL,
               locked_until = NULL,
               updated_at = p_at
          FROM public.connectors c
         WHERE j.status = 'running'
           AND j.locked_until IS NOT NULL
           AND j.locked_until <= p_at
           AND c.id = j.connector_id
           AND c.org_id = j.org_id
           AND c.id = ANY(COALESCE(v_locked_connectors, ARRAY[]::UUID[]))
           AND (p_org_id IS NULL OR j.org_id = p_org_id)
           AND (p_graph_id IS NULL OR c.graph_id::text = p_graph_id)
           AND (p_source_types IS NULL OR c.source_type = ANY(p_source_types))
        RETURNING j.org_id, j.connector_id, j.config_generation, j.status
    ), dead_conns AS (
        SELECT DISTINCT org_id, connector_id, config_generation
          FROM expired
         WHERE status = 'dead_letter'
    ), upd_conns AS (
        UPDATE public.connectors c
           SET sync_status = 'error',
               last_error = 'lease_expired_after_max_attempts',
               updated_at = p_at
          FROM dead_conns d
         WHERE c.id = d.connector_id
           AND c.org_id = d.org_id
           AND c.config_generation = d.config_generation
        RETURNING 1
    )
    SELECT count(*) INTO v_reaped FROM expired;

    -- Fence: a job whose connector rotated configuration generation (or whose
    -- connector disappeared) is cancelled, never run against the new config.
    UPDATE public.connector_sync_jobs j
       SET status = 'cancelled',
           finished_at = p_at,
           last_error = 'stale_config_generation',
           locked_by = NULL,
           lock_token = NULL,
           locked_until = NULL,
           updated_at = p_at
     WHERE j.status IN ('queued', 'running')
       AND (p_org_id IS NULL OR j.org_id = p_org_id)
       AND (p_graph_id IS NULL OR EXISTS (
           SELECT 1 FROM public.connectors c
            WHERE c.id = j.connector_id
              AND c.org_id = j.org_id
              AND c.graph_id::text = p_graph_id
       ))
       AND (p_source_types IS NULL OR EXISTS (
           SELECT 1 FROM public.connectors c
            WHERE c.id = j.connector_id
              AND c.org_id = j.org_id
              AND c.source_type = ANY(p_source_types)
       ))
       AND NOT EXISTS (
           SELECT 1
             FROM public.connectors c
            WHERE c.id = j.connector_id
              AND c.org_id = j.org_id
              AND c.config_generation = j.config_generation
       );
    GET DIAGNOSTICS v_cancelled = ROW_COUNT;

    -- Per-tenant fairness + isolation: iterate due orgs oldest-first, take a
    -- SKIP LOCKED lock on the organization row (serializes concurrent claims
    -- for the same tenant without blocking other tenants), enforce the tenant
    -- running cap, then claim one due job with FOR UPDATE SKIP LOCKED.
    FOR v_org IN
        SELECT j.org_id,
               min(j.available_at) AS first_available,
               min(j.created_at) AS first_created
          FROM public.connector_sync_jobs j
         WHERE j.status = 'queued'
           AND j.available_at <= p_at
           AND EXISTS (
               SELECT 1
                 FROM public.connectors c
                WHERE c.id = j.connector_id
                  AND c.org_id = j.org_id
                  AND c.config_generation = j.config_generation
                  AND (p_source_types IS NULL OR c.source_type = ANY(p_source_types))
                  AND (p_org_id IS NULL OR j.org_id = p_org_id)
                  AND (p_graph_id IS NULL OR c.graph_id::text = p_graph_id)
           )
           AND j.status = 'queued'
           AND NOT EXISTS (
               SELECT 1
                 FROM public.connector_sync_jobs r
                WHERE r.connector_id = j.connector_id
                  AND r.org_id = j.org_id
                  AND r.status = 'running'
                  AND (r.locked_until IS NULL OR r.locked_until > p_at)
           )
           AND (
               SELECT count(*)
                 FROM public.connector_sync_jobs r
                WHERE r.org_id = j.org_id
                  AND r.status = 'running'
                  AND (r.locked_until IS NULL OR r.locked_until > p_at)
           ) < p_max_tenant_running
         GROUP BY j.org_id
         ORDER BY min(j.available_at) ASC, min(j.created_at) ASC, j.org_id ASC
    LOOP
        PERFORM 1
          FROM public.organizations o
         WHERE o.id = v_org.org_id
           FOR UPDATE SKIP LOCKED;
        IF NOT FOUND THEN
            CONTINUE;
        END IF;

        SELECT count(*) INTO v_running
          FROM public.connector_sync_jobs r
         WHERE r.org_id = v_org.org_id
           AND r.status = 'running'
           AND (r.locked_until IS NULL OR r.locked_until > p_at);
        IF v_running >= p_max_tenant_running THEN
            CONTINUE;
        END IF;

        SELECT j.job_id, j.connector_id INTO v_job_id, v_conn_id
          FROM public.connector_sync_jobs j
          JOIN public.connectors c
            ON c.id = j.connector_id
           AND c.org_id = j.org_id
         WHERE j.org_id = v_org.org_id
           AND j.status = 'queued'
           AND j.available_at <= p_at
           AND c.config_generation = j.config_generation
           AND (p_source_types IS NULL OR c.source_type = ANY(p_source_types))
           AND (p_org_id IS NULL OR j.org_id = p_org_id)
           AND (p_graph_id IS NULL OR c.graph_id::text = p_graph_id)
           AND NOT EXISTS (
               SELECT 1
                 FROM public.connector_sync_jobs r
                WHERE r.connector_id = j.connector_id
                  AND r.org_id = j.org_id
                  AND r.status = 'running'
                  AND (r.locked_until IS NULL OR r.locked_until > p_at)
           )
         ORDER BY j.available_at ASC, j.created_at ASC, j.job_id ASC
         LIMIT 1;
        IF v_job_id IS NULL THEN
            CONTINUE;
        END IF;
        PERFORM 1
          FROM public.connectors c
         WHERE c.id = v_conn_id
           AND c.org_id = v_org.org_id
           FOR UPDATE SKIP LOCKED;
        IF NOT FOUND THEN
            CONTINUE;
        END IF;
        SELECT * INTO v_conn
          FROM public.connectors c
         WHERE c.id = v_conn_id
           AND c.org_id = v_org.org_id;
        IF NOT FOUND THEN
            CONTINUE;
        END IF;
        IF (p_graph_id IS NOT NULL AND v_conn.graph_id::text <> p_graph_id)
           OR (p_source_types IS NOT NULL
               AND NOT (v_conn.source_type = ANY(p_source_types))) THEN
            CONTINUE;
        END IF;
        SELECT * INTO v_job
          FROM public.connector_sync_jobs j
         WHERE j.job_id = v_job_id
           AND j.status = 'queued'
           AND j.available_at <= p_at
           FOR UPDATE SKIP LOCKED;
        IF NOT FOUND THEN
            CONTINUE;
        END IF;
        IF v_job.config_generation IS DISTINCT FROM v_conn.config_generation THEN
            UPDATE public.connector_sync_jobs
               SET status = 'cancelled',
                   finished_at = p_at,
                   last_error = 'stale_config_generation',
                   locked_by = NULL,
                   lock_token = NULL,
                   locked_until = NULL,
                   updated_at = p_at
             WHERE job_id = v_job.job_id;
            v_cancelled := v_cancelled + 1;
            CONTINUE;
        END IF;

        UPDATE public.connector_sync_jobs
           SET status = 'running',
               attempt = attempt + 1,
               locked_by = p_worker_id,
               lock_token = gen_random_uuid(),
               locked_until = p_at + make_interval(secs => p_lease_seconds),
               started_at = COALESCE(started_at, p_at),
               updated_at = p_at
         WHERE job_id = v_job_id
         RETURNING * INTO v_job;

        RETURN jsonb_build_object(
            'claimed', true,
            'reaped', v_reaped,
            'cancelled_stale', v_cancelled,
            'job', to_jsonb(v_job)
        );
    END LOOP;

    RETURN jsonb_build_object(
        'claimed', false,
        'reaped', v_reaped,
        'cancelled_stale', v_cancelled,
        'job', NULL
    );
END;
$$;

REVOKE ALL ON FUNCTION public.claim_connector_sync_job(TEXT, INTEGER, timestamptz, INTEGER, TEXT[], TEXT, TEXT)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.claim_connector_sync_job(TEXT, INTEGER, timestamptz, INTEGER, TEXT[], TEXT, TEXT)
    TO service_role;

-- ── 2b. Lease renewal (heartbeat) ───────────────────────────────────────────

CREATE OR REPLACE FUNCTION public.renew_connector_sync_job(
    p_org_id TEXT,
    p_connector_id UUID,
    p_job_id UUID,
    p_lock_token UUID,
    p_lease_seconds INTEGER DEFAULT 120,
    p_at timestamptz DEFAULT now()
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_locked_until timestamptz;
BEGIN
    IF p_lease_seconds IS NULL OR p_lease_seconds < 1 OR p_lease_seconds > 3600 THEN
        RETURN jsonb_build_object('renewed', false, 'reason', 'invalid_lease_seconds');
    END IF;
    IF p_lock_token IS NULL THEN
        RETURN jsonb_build_object('renewed', false, 'reason', 'missing_lock_token');
    END IF;
    UPDATE public.connector_sync_jobs
       SET locked_until = p_at + make_interval(secs => p_lease_seconds),
           updated_at = p_at
     WHERE job_id = p_job_id
       AND org_id = p_org_id
       AND connector_id = p_connector_id
       AND status = 'running'
       AND lock_token = p_lock_token
    RETURNING locked_until INTO v_locked_until;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('renewed', false, 'reason', 'not_running_or_lock_lost');
    END IF;
    RETURN jsonb_build_object(
        'renewed', true,
        'job_id', p_job_id,
        'locked_until', v_locked_until
    );
END;
$$;

REVOKE ALL ON FUNCTION public.renew_connector_sync_job(TEXT, UUID, UUID, UUID, INTEGER, timestamptz)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.renew_connector_sync_job(TEXT, UUID, UUID, UUID, INTEGER, timestamptz)
    TO service_role;

-- ── 2c. Serialized erasure scrub for connector cursor + queue payloads ─────

CREATE OR REPLACE FUNCTION public.connector_sync_scrub_jsonb(
    p_val JSONB,
    p_tokens TEXT[]
)
RETURNS JSONB
LANGUAGE plpgsql
IMMUTABLE
AS $$
DECLARE
    v_txt TEXT;
    v_out_txt TEXT;
    v_tokens TEXT[];
    v_tok TEXT;
    v_pat TEXT;
    v_hit BOOLEAN;
    v_out JSONB;
    v_k TEXT;
BEGIN
    IF p_val IS NULL OR p_tokens IS NULL OR array_length(p_tokens, 1) IS NULL THEN
        RETURN p_val;
    END IF;
    SELECT COALESCE(array_agg(tok ORDER BY length(tok) DESC, tok), ARRAY[]::TEXT[])
      INTO v_tokens
      FROM unnest(p_tokens) tok
     WHERE tok IS NOT NULL AND tok <> '';
    IF array_length(v_tokens, 1) IS NULL THEN
        RETURN p_val;
    END IF;
    IF jsonb_typeof(p_val) = 'object' THEN
        v_out := '{}'::jsonb;
        FOR v_k IN SELECT jsonb_object_keys(p_val) LOOP
            v_out := v_out || jsonb_build_object(
                public.connector_sync_scrub_jsonb(to_jsonb(v_k), p_tokens) #>> '{}',
                public.connector_sync_scrub_jsonb(p_val -> v_k, p_tokens));
        END LOOP;
        RETURN v_out;
    END IF;
    IF jsonb_typeof(p_val) = 'array' THEN
        SELECT COALESCE(jsonb_agg(
                   public.connector_sync_scrub_jsonb(elem, p_tokens)
                   ORDER BY ord), '[]'::jsonb)
          INTO v_out
          FROM jsonb_array_elements(p_val) WITH ORDINALITY AS t(elem, ord);
        RETURN v_out;
    END IF;
    IF jsonb_typeof(p_val) NOT IN ('string', 'boolean', 'number') THEN
        RETURN p_val;
    END IF;
    v_txt := p_val #>> '{}';
    v_hit := false;
    IF jsonb_typeof(p_val) IN ('string', 'boolean') THEN
        v_out_txt := v_txt;
        FOREACH v_tok IN ARRAY v_tokens LOOP
            v_pat := '(?<![A-Za-z0-9_])'
                || regexp_replace(v_tok, '([.^$*+?(){}|\\[-]|\\])', '\\\1', 'g')
                || '(?![A-Za-z0-9_])';
            IF v_out_txt ~ v_pat THEN
                v_out_txt := regexp_replace(v_out_txt, v_pat, '[ERASED]', 'g');
                v_hit := true;
            END IF;
        END LOOP;
        IF v_hit THEN
            RETURN to_jsonb(v_out_txt);
        END IF;
        FOREACH v_tok IN ARRAY v_tokens LOOP
            IF length(v_tok) <= 200
               AND v_tok ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]{1,3})?$'
               AND length(v_txt) <= 200
               AND v_txt ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]{1,3})?$'
               AND v_txt::numeric = v_tok::numeric THEN
                RETURN to_jsonb('[ERASED]'::text);
            END IF;
        END LOOP;
        RETURN p_val;
    END IF;
    FOREACH v_tok IN ARRAY v_tokens LOOP
        IF length(v_tok) <= 200
           AND v_tok ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]{1,3})?$'
           AND length(v_txt) <= 200
           AND v_txt ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]{1,3})?$'
           AND v_txt::numeric = v_tok::numeric THEN
            v_hit := true;
            EXIT;
        END IF;
    END LOOP;
    IF v_hit THEN
        RETURN to_jsonb('[ERASED]'::text);
    END IF;
    RETURN p_val;
END;
$$;

REVOKE ALL ON FUNCTION public.connector_sync_scrub_jsonb(JSONB, TEXT[])
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.connector_sync_scrub_jsonb(JSONB, TEXT[])
    TO service_role;

CREATE OR REPLACE FUNCTION public.scrub_connector_sync_erasure(
    p_org_id TEXT,
    p_connector_id UUID,
    p_tokens TEXT[]
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_conn public.connectors%ROWTYPE;
    v_job public.connector_sync_jobs%ROWTYPE;
    v_new JSONB;
    v_scrubbed INTEGER := 0;
    v_cursor_scrubbed BOOLEAN := false;
    v_error_scrubbed BOOLEAN := false;
BEGIN
    SELECT * INTO v_conn
      FROM public.connectors
     WHERE id = p_connector_id
       AND org_id = p_org_id
       FOR UPDATE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('scrubbed', 0);
    END IF;
    PERFORM 1
      FROM public.connector_sync_jobs j
     WHERE j.org_id = p_org_id
       AND j.connector_id = p_connector_id
     ORDER BY j.job_id
       FOR UPDATE;
    v_new := public.connector_sync_scrub_jsonb(
        COALESCE(v_conn.sync_cursor, 'null'::jsonb), p_tokens);
    IF v_new IS DISTINCT FROM COALESCE(v_conn.sync_cursor, 'null'::jsonb) THEN
        UPDATE public.connectors
           SET sync_cursor = CASE WHEN v_new = 'null'::jsonb THEN NULL ELSE v_new END
         WHERE id = p_connector_id AND org_id = p_org_id;
        v_scrubbed := v_scrubbed + 1;
        v_cursor_scrubbed := true;
    END IF;
    IF v_conn.last_error IS NOT NULL THEN
        v_new := public.connector_sync_scrub_jsonb(
            to_jsonb(v_conn.last_error), p_tokens);
        IF (v_new #>> '{}') IS DISTINCT FROM v_conn.last_error THEN
            UPDATE public.connectors
               SET last_error = v_new #>> '{}'
             WHERE id = p_connector_id AND org_id = p_org_id;
            v_scrubbed := v_scrubbed + 1;
            v_error_scrubbed := true;
        END IF;
    END IF;
    FOR v_job IN
        SELECT * FROM public.connector_sync_jobs
         WHERE org_id = p_org_id AND connector_id = p_connector_id
         ORDER BY job_id
    LOOP
        IF v_job.last_error IS NOT NULL THEN
            v_new := public.connector_sync_scrub_jsonb(
                to_jsonb(v_job.last_error), p_tokens);
            IF (v_new #>> '{}') IS DISTINCT FROM v_job.last_error THEN
                UPDATE public.connector_sync_jobs
                   SET last_error = v_new #>> '{}'
                 WHERE job_id = v_job.job_id;
                v_scrubbed := v_scrubbed + 1;
            END IF;
        END IF;
        IF v_job.result IS NOT NULL THEN
            v_new := public.connector_sync_scrub_jsonb(v_job.result, p_tokens);
            IF v_new IS DISTINCT FROM v_job.result THEN
                UPDATE public.connector_sync_jobs
                   SET result = v_new
                 WHERE job_id = v_job.job_id;
                v_scrubbed := v_scrubbed + 1;
            END IF;
        END IF;
        IF v_job.idempotency_key IS NOT NULL THEN
            v_new := public.connector_sync_scrub_jsonb(
                to_jsonb(v_job.idempotency_key), p_tokens);
            IF (v_new #>> '{}') IS DISTINCT FROM v_job.idempotency_key THEN
                UPDATE public.connector_sync_jobs
                   SET idempotency_key = NULL
                 WHERE job_id = v_job.job_id;
                v_scrubbed := v_scrubbed + 1;
            END IF;
        END IF;
    END LOOP;
    DELETE FROM public.connector_sync_idempotency_keys k
     WHERE k.org_id = p_org_id
       AND k.connector_id = p_connector_id
       AND (public.connector_sync_scrub_jsonb(
               to_jsonb(k.idempotency_key), p_tokens) #>> '{}')
           IS DISTINCT FROM k.idempotency_key;
    IF FOUND THEN
        v_scrubbed := v_scrubbed + 1;
    END IF;
    RETURN jsonb_build_object(
        'scrubbed', v_scrubbed,
        'cursor_scrubbed', v_cursor_scrubbed,
        'error_scrubbed', v_error_scrubbed);
END;
$$;

REVOKE ALL ON FUNCTION public.scrub_connector_sync_erasure(TEXT, UUID, TEXT[])
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.scrub_connector_sync_erasure(TEXT, UUID, TEXT[])
    TO service_role;

-- ── 3. Atomic completion: cursor advance + job done ─────────────────────────

CREATE OR REPLACE FUNCTION public.complete_connector_sync_job(
    p_org_id TEXT,
    p_connector_id UUID,
    p_job_id UUID,
    p_lock_token UUID,
    p_new_cursor JSONB DEFAULT NULL,
    p_result JSONB DEFAULT NULL,
    p_at timestamptz DEFAULT now()
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_job public.connector_sync_jobs%ROWTYPE;
    v_conn public.connectors%ROWTYPE;
    v_cursor_advanced BOOLEAN := false;
    v_logical_key TEXT;
    v_cursor_tombstoned BOOLEAN := false;
BEGIN
    IF p_new_cursor IS NOT NULL AND jsonb_typeof(p_new_cursor) <> 'object' THEN
        RETURN jsonb_build_object(
            'completed', false,
            'cursor_advanced', false,
            'reason', 'invalid_cursor_shape'
        );
    END IF;
    SELECT * INTO v_conn
      FROM public.connectors
     WHERE id = p_connector_id
       AND org_id = p_org_id
       FOR UPDATE;
    IF FOUND THEN
        v_logical_key := COALESCE(
            NULLIF(btrim(v_conn.logical_source_key), ''),
            v_conn.source_type || ':' || v_conn.id::text);
    END IF;
    IF p_new_cursor IS NOT NULL THEN
        WITH RECURSIVE nodes(val) AS (
            SELECT p_new_cursor
            UNION ALL
            SELECT c.child
              FROM nodes n
              CROSS JOIN LATERAL (
                  SELECT value AS child
                    FROM jsonb_each(
                        CASE WHEN jsonb_typeof(n.val) = 'object'
                             THEN n.val ELSE '{}'::jsonb END)
                  UNION ALL
                  SELECT elem
                    FROM jsonb_array_elements(
                        CASE WHEN jsonb_typeof(n.val) = 'array'
                             THEN n.val ELSE '[]'::jsonb END) AS e(elem)
              ) c
        ), texts(txt) AS (
            SELECT CASE jsonb_typeof(val)
                     WHEN 'string' THEN val #>> '{}'
                     WHEN 'boolean' THEN val #>> '{}'
                     ELSE '' END
              FROM nodes
            UNION ALL
            SELECT k
              FROM nodes n,
                   LATERAL jsonb_object_keys(
                       CASE WHEN jsonb_typeof(n.val) = 'object'
                            THEN n.val ELSE '{}'::jsonb END) k
        )
        SELECT EXISTS (
            SELECT 1
              FROM public.connector_erasure_tombstones t
             WHERE t.org_id = p_org_id
               AND (
                   t.connector_id = p_connector_id
                   OR (v_logical_key IS NOT NULL
                       AND t.logical_source_key = v_logical_key)
               )
               AND t.external_coordinate <> ''
               AND (
                   EXISTS (
                       SELECT 1
                         FROM texts x
                        WHERE x.txt <> ''
                          AND (
                              x.txt ~ (
                                  '(^|[^A-Za-z0-9_])'
                                  || regexp_replace(
                                      t.external_coordinate,
                                      '([.^$*+?(){}|\\[-]|\\])', '\\\1', 'g'
                                  )
                                  || '($|[^A-Za-z0-9_])'
                              )
                              OR (
                                  position(':' in t.external_coordinate) > 0
                                  AND length(reverse(split_part(reverse(t.external_coordinate), ':', 1))) >= 4
                                  AND x.txt ~ (
                                      '(^|[^A-Za-z0-9_])'
                                      || regexp_replace(
                                          reverse(split_part(reverse(t.external_coordinate), ':', 1)),
                                          '([.^$*+?(){}|\\[-]|\\])', '\\\1', 'g'
                                      )
                                      || '($|[^A-Za-z0-9_])'
                                  )
                              )
                          )
                   )
                   OR EXISTS (
                       SELECT 1
                         FROM nodes n
                         CROSS JOIN LATERAL (
                             SELECT CASE
                                 WHEN jsonb_typeof(n.val) IN ('number', 'string')
                                     THEN n.val #>> '{}'
                                 ELSE NULL END AS txt
                         ) nv
                        WHERE nv.txt IS NOT NULL
                          AND length(nv.txt) <= 200
                          AND (
                              CASE
                                  WHEN t.external_coordinate ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]{1,3})?$'
                                   AND length(t.external_coordinate) <= 200
                                      THEN t.external_coordinate::numeric
                                  ELSE NULL END
                              = CASE
                                  WHEN nv.txt ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]{1,3})?$'
                                      THEN nv.txt::numeric
                                  ELSE NULL END
                              OR (
                                  position(':' in t.external_coordinate) > 0
                                  AND length(reverse(split_part(reverse(t.external_coordinate), ':', 1))) >= 4
                                  AND length(reverse(split_part(reverse(t.external_coordinate), ':', 1))) <= 200
                                  AND CASE
                                      WHEN reverse(split_part(reverse(t.external_coordinate), ':', 1))
                                           ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]{1,3})?$'
                                          THEN reverse(split_part(reverse(t.external_coordinate), ':', 1))::numeric
                                      ELSE NULL END
                                      = CASE
                                          WHEN nv.txt ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]{1,3})?$'
                                              THEN nv.txt::numeric
                                          ELSE NULL END
                              )
                          )
                   )
               )
        ) INTO v_cursor_tombstoned;
        IF v_cursor_tombstoned THEN
            RETURN jsonb_build_object(
                'completed', false,
                'cursor_advanced', false,
                'reason', 'erased_cursor_tombstoned'
            );
        END IF;
    END IF;

    SELECT * INTO v_job
      FROM public.connector_sync_jobs
     WHERE job_id = p_job_id
       AND org_id = p_org_id
       AND connector_id = p_connector_id
       FOR UPDATE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('completed', false, 'cursor_advanced', false, 'reason', 'job_not_found');
    END IF;

    IF v_job.status = 'cancelled' AND v_job.last_error = 'stale_config_generation' THEN
        -- Another worker's claim already cancelled this stale job and cleared
        -- its lock_token; report the rotation as stale, not invalid status.
        RETURN jsonb_build_object(
            'completed', false,
            'cursor_advanced', false,
            'reason', 'stale_config_generation'
        );
    END IF;

    -- Idempotent retry of the SAME completion (network retry after the commit
    -- landed): return the receipt without advancing anything a second time.
    IF v_job.status = 'done' THEN
        IF p_lock_token IS NOT NULL AND v_job.lock_token = p_lock_token THEN
            RETURN jsonb_build_object(
                'completed', true,
                'already_completed', true,
                'reason', 'already_completed',
                'cursor_advanced', false,
                'job_id', v_job.job_id,
                'config_generation', v_job.config_generation
            );
        END IF;
        RETURN jsonb_build_object(
            'completed', false,
            'cursor_advanced', false,
            'reason', 'already_completed'
        );
    END IF;

    IF v_job.status <> 'running' THEN
        RETURN jsonb_build_object(
            'completed', false,
            'cursor_advanced', false,
            'reason', 'invalid_job_status',
            'job_status', v_job.status
        );
    END IF;
    IF p_lock_token IS NULL OR v_job.lock_token IS DISTINCT FROM p_lock_token THEN
        RETURN jsonb_build_object('completed', false, 'cursor_advanced', false, 'reason', 'lock_token_mismatch');
    END IF;

    SELECT * INTO v_conn
      FROM public.connectors
     WHERE id = p_connector_id
       AND org_id = p_org_id
       FOR UPDATE;
    IF NOT FOUND OR v_conn.config_generation IS DISTINCT FROM v_job.config_generation THEN
        UPDATE public.connector_sync_jobs
           SET status = 'cancelled',
               finished_at = p_at,
               last_error = 'stale_config_generation',
               locked_by = NULL,
               lock_token = NULL,
               locked_until = NULL,
               updated_at = p_at
         WHERE job_id = p_job_id;
        RETURN jsonb_build_object(
            'completed', false,
            'cursor_advanced', false,
            'reason', 'stale_config_generation',
            'actual_config_generation', CASE WHEN FOUND THEN v_conn.config_generation ELSE NULL END
        );
    END IF;

    v_cursor_advanced := (
        p_new_cursor IS NOT NULL
        AND p_new_cursor IS DISTINCT FROM v_conn.sync_cursor
    );

    UPDATE public.connectors
       SET sync_cursor = COALESCE(p_new_cursor, sync_cursor),
           sync_status = 'idle',
           last_error = NULL,
           last_sync_at = p_at,
           updated_at = p_at
     WHERE id = p_connector_id
       AND org_id = p_org_id
       AND config_generation = v_job.config_generation;

    UPDATE public.connector_sync_jobs
       SET status = 'done',
           finished_at = p_at,
           locked_until = NULL,
           last_error = NULL,
           result = COALESCE(p_result, '{}'::jsonb),
           updated_at = p_at
     WHERE job_id = p_job_id;

    RETURN jsonb_build_object(
        'completed', true,
        'already_completed', false,
        'cursor_advanced', v_cursor_advanced,
        'job_id', v_job.job_id,
        'config_generation', v_job.config_generation,
        'attempt', v_job.attempt
    );
END;
$$;

REVOKE ALL ON FUNCTION public.complete_connector_sync_job(TEXT, UUID, UUID, UUID, JSONB, JSONB, timestamptz)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.complete_connector_sync_job(TEXT, UUID, UUID, UUID, JSONB, JSONB, timestamptz)
    TO service_role;

-- ── 4. Failure: retry with caller-computed backoff, or dead-letter ──────────

CREATE OR REPLACE FUNCTION public.fail_connector_sync_job(
    p_org_id TEXT,
    p_connector_id UUID,
    p_job_id UUID,
    p_lock_token UUID,
    p_error TEXT,
    p_retryable BOOLEAN DEFAULT true,
    p_retry_delay_seconds DOUBLE PRECISION DEFAULT 0,
    p_at timestamptz DEFAULT now()
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_job public.connector_sync_jobs%ROWTYPE;
    v_conn public.connectors%ROWTYPE;
    v_error TEXT;
    v_delay DOUBLE PRECISION;
    v_status TEXT;
    v_available_at timestamptz;
BEGIN
    v_error := LEFT(COALESCE(NULLIF(btrim(p_error), ''), 'unknown_error'), 2000);
    v_delay := COALESCE(p_retry_delay_seconds, 0);
    IF v_delay <> v_delay OR v_delay < 0 OR v_delay > 86400 THEN
        RETURN jsonb_build_object('failed', false, 'reason', 'invalid_retry_delay');
    END IF;

    PERFORM 1
      FROM public.connectors
     WHERE id = p_connector_id
       AND org_id = p_org_id
       FOR UPDATE;

    SELECT * INTO v_job
      FROM public.connector_sync_jobs
     WHERE job_id = p_job_id
       AND org_id = p_org_id
       AND connector_id = p_connector_id
       FOR UPDATE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('failed', false, 'reason', 'job_not_found');
    END IF;
    IF v_job.status = 'cancelled' AND v_job.last_error = 'stale_config_generation' THEN
        RETURN jsonb_build_object(
            'failed', true,
            'status', 'cancelled',
            'reason', 'stale_config_generation'
        );
    END IF;
    IF v_job.status = 'done' THEN
        RETURN jsonb_build_object('failed', false, 'reason', 'already_completed');
    END IF;
    IF v_job.status <> 'running' THEN
        RETURN jsonb_build_object(
            'failed', false,
            'reason', 'invalid_job_status',
            'job_status', v_job.status
        );
    END IF;
    IF p_lock_token IS NULL OR v_job.lock_token IS DISTINCT FROM p_lock_token THEN
        RETURN jsonb_build_object('failed', false, 'reason', 'lock_token_mismatch');
    END IF;

    SELECT * INTO v_conn
      FROM public.connectors
     WHERE id = p_connector_id
       AND org_id = p_org_id
       FOR UPDATE;
    IF NOT FOUND OR v_conn.config_generation IS DISTINCT FROM v_job.config_generation THEN
        UPDATE public.connector_sync_jobs
           SET status = 'cancelled',
               finished_at = p_at,
               last_error = 'stale_config_generation',
               locked_by = NULL,
               lock_token = NULL,
               locked_until = NULL,
               updated_at = p_at
         WHERE job_id = p_job_id;
        RETURN jsonb_build_object(
            'failed', true,
            'status', 'cancelled',
            'reason', 'stale_config_generation',
            'actual_config_generation', CASE WHEN FOUND THEN v_conn.config_generation ELSE NULL END
        );
    END IF;

    IF COALESCE(p_retryable, true) AND v_job.attempt < v_job.max_attempts THEN
        v_status := 'queued';
        v_available_at := p_at + make_interval(secs => v_delay);
        UPDATE public.connector_sync_jobs
           SET status = 'queued',
               available_at = v_available_at,
               locked_by = NULL,
               lock_token = NULL,
               locked_until = NULL,
               last_error = v_error,
               updated_at = p_at
         WHERE job_id = p_job_id;
    ELSE
        v_status := 'dead_letter';
        v_available_at := p_at;
        UPDATE public.connector_sync_jobs
           SET status = 'dead_letter',
               finished_at = p_at,
               locked_by = NULL,
               lock_token = NULL,
               locked_until = NULL,
               last_error = v_error,
               updated_at = p_at
         WHERE job_id = p_job_id;
    END IF;

    UPDATE public.connectors
       SET sync_status = 'error',
           last_error = v_error,
           updated_at = p_at
     WHERE id = p_connector_id
       AND org_id = p_org_id
       AND config_generation = v_job.config_generation;

    RETURN jsonb_build_object(
        'failed', true,
        'status', v_status,
        'attempt', v_job.attempt,
        'max_attempts', v_job.max_attempts,
        'available_at', v_available_at,
        'retry_delay_seconds', v_delay
    );
END;
$$;

REVOKE ALL ON FUNCTION public.fail_connector_sync_job(TEXT, UUID, UUID, UUID, TEXT, BOOLEAN, DOUBLE PRECISION, timestamptz)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.fail_connector_sync_job(TEXT, UUID, UUID, UUID, TEXT, BOOLEAN, DOUBLE PRECISION, timestamptz)
    TO service_role;

-- ── 4b. Admission ledger for retried erasure cleanup ────────────────────────
-- Records the graph point ids a sync job CREATED (never dedup hits) so a later
-- tombstone/retry can delete only worker-created residue and never pre-existing
-- or sibling-coordinate knowledge. Service-role only.

CREATE TABLE IF NOT EXISTS public.connector_sync_admitted_points (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    job_id              UUID NOT NULL REFERENCES public.connector_sync_jobs(job_id) ON DELETE CASCADE,
    org_id              TEXT NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    connector_id        UUID NOT NULL REFERENCES public.connectors(id) ON DELETE CASCADE,
    external_coordinate TEXT NOT NULL,
    point_id            TEXT NOT NULL,
    created_at          timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_connector_sync_admitted_points_lookup
    ON public.connector_sync_admitted_points(org_id, connector_id, external_coordinate);

ALTER TABLE public.connector_sync_admitted_points ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS connector_sync_admitted_points_service_role_all
    ON public.connector_sync_admitted_points;
CREATE POLICY connector_sync_admitted_points_service_role_all
    ON public.connector_sync_admitted_points
    FOR ALL TO service_role USING (true) WITH CHECK (true);
REVOKE ALL ON public.connector_sync_admitted_points FROM anon, authenticated, public;
GRANT ALL ON public.connector_sync_admitted_points TO service_role;

CREATE OR REPLACE FUNCTION public.record_connector_sync_admitted_points(
    p_job_id UUID,
    p_org_id TEXT,
    p_connector_id UUID,
    p_points JSONB,
    p_at timestamptz DEFAULT now()
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_count INTEGER := 0;
BEGIN
    IF p_points IS NULL OR jsonb_typeof(p_points) <> 'array' THEN
        RETURN jsonb_build_object('recorded', 0, 'reason', 'invalid_points');
    END IF;
    INSERT INTO public.connector_sync_admitted_points (
        job_id, org_id, connector_id, external_coordinate, point_id, created_at
    )
    SELECT p_job_id, p_org_id, p_connector_id,
           encode(sha256(convert_to(e->>'coordinate', 'UTF8')), 'hex'),
           e->>'point_id', p_at
      FROM jsonb_array_elements(p_points) e
     WHERE COALESCE(e->>'coordinate', '') <> ''
       AND COALESCE(e->>'point_id', '') <> '';
    GET DIAGNOSTICS v_count = ROW_COUNT;
    RETURN jsonb_build_object('recorded', v_count);
END;
$$;

REVOKE ALL ON FUNCTION public.record_connector_sync_admitted_points(UUID, TEXT, UUID, JSONB, timestamptz)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_connector_sync_admitted_points(UUID, TEXT, UUID, JSONB, timestamptz)
    TO service_role;

CREATE OR REPLACE FUNCTION public.list_connector_sync_admitted_points(
    p_org_id TEXT,
    p_connector_id UUID,
    p_coordinate TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_ids JSONB;
BEGIN
    SELECT COALESCE(jsonb_agg(point_id), '[]'::jsonb) INTO v_ids
      FROM public.connector_sync_admitted_points
     WHERE org_id = p_org_id
       AND connector_id = p_connector_id
       AND external_coordinate =
           encode(sha256(convert_to(p_coordinate, 'UTF8')), 'hex');
    RETURN jsonb_build_object('point_ids', v_ids);
END;
$$;

REVOKE ALL ON FUNCTION public.list_connector_sync_admitted_points(TEXT, UUID, TEXT)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.list_connector_sync_admitted_points(TEXT, UUID, TEXT)
    TO service_role;

CREATE OR REPLACE FUNCTION public.delete_connector_sync_admitted_point(
    p_org_id TEXT,
    p_connector_id UUID,
    p_coordinate TEXT,
    p_point_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_count INTEGER := 0;
BEGIN
    DELETE FROM public.connector_sync_admitted_points
     WHERE org_id = p_org_id
       AND connector_id = p_connector_id
       AND external_coordinate =
           encode(sha256(convert_to(p_coordinate, 'UTF8')), 'hex')
       AND point_id = p_point_id;
    GET DIAGNOSTICS v_count = ROW_COUNT;
    RETURN jsonb_build_object('deleted', v_count);
END;
$$;

REVOKE ALL ON FUNCTION public.delete_connector_sync_admitted_point(TEXT, UUID, TEXT, TEXT)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.delete_connector_sync_admitted_point(TEXT, UUID, TEXT, TEXT)
    TO service_role;

CREATE OR REPLACE FUNCTION public.clear_connector_sync_job_admissions(
    p_job_id UUID
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_count INTEGER := 0;
BEGIN
    DELETE FROM public.connector_sync_admitted_points WHERE job_id = p_job_id;
    GET DIAGNOSTICS v_count = ROW_COUNT;
    RETURN jsonb_build_object('cleared', v_count);
END;
$$;

REVOKE ALL ON FUNCTION public.clear_connector_sync_job_admissions(UUID)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.clear_connector_sync_job_admissions(UUID)
    TO service_role;

-- ── 5. Structured health / lag / error metrics ──────────────────────────────

CREATE OR REPLACE FUNCTION public.prune_connector_sync_jobs(
    p_before timestamptz DEFAULT now(),
    p_org_id TEXT DEFAULT NULL
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_deleted INTEGER := 0;
    v_count INTEGER := 0;
BEGIN
    DELETE FROM public.connector_sync_jobs d
     WHERE d.status = 'dead_letter'
       AND COALESCE(d.finished_at, d.updated_at) < p_before
       AND (p_org_id IS NULL OR d.org_id = p_org_id)
       AND EXISTS (
           SELECT 1
             FROM public.connector_sync_jobs w
            WHERE w.org_id = d.org_id
              AND w.connector_id = d.connector_id
              AND w.config_generation >= d.config_generation
              AND w.status = 'done'
              AND COALESCE(w.finished_at, w.updated_at)
                  > COALESCE(d.finished_at, d.updated_at)
       );
    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    DELETE FROM public.connector_sync_jobs
     WHERE status IN ('done', 'cancelled')
       AND COALESCE(finished_at, updated_at) < p_before
       AND (p_org_id IS NULL OR org_id = p_org_id);
    GET DIAGNOSTICS v_count = ROW_COUNT;
    v_deleted := v_deleted + v_count;
    RETURN jsonb_build_object('deleted', v_deleted);
END;
$$;

REVOKE ALL ON FUNCTION public.prune_connector_sync_jobs(timestamptz, TEXT)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.prune_connector_sync_jobs(timestamptz, TEXT)
    TO service_role;

CREATE OR REPLACE FUNCTION public.connector_sync_queue_health(
    p_org_id TEXT DEFAULT NULL,
    p_at timestamptz DEFAULT now()
)
RETURNS JSONB
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
WITH scoped AS (
    SELECT j.*
      FROM public.connector_sync_jobs j
     WHERE p_org_id IS NULL OR j.org_id = p_org_id
),
per_org AS (
    SELECT org_id,
           count(*) FILTER (WHERE status = 'queued') AS queued,
           count(*) FILTER (WHERE status = 'running') AS running,
           count(*) FILTER (WHERE status = 'done') AS done,
           count(*) FILTER (WHERE status = 'dead_letter') AS dead_letter,
           count(*) FILTER (WHERE status = 'cancelled') AS cancelled,
           count(*) FILTER (
               WHERE status = 'running'
                 AND locked_until IS NOT NULL
                 AND locked_until <= p_at
           ) AS expired_leases,
           min(created_at) FILTER (WHERE status = 'queued') AS oldest_queued_at,
           max(finished_at) FILTER (WHERE status = 'done') AS last_success_at,
           (array_agg(last_error
                      ORDER BY COALESCE(finished_at, updated_at) DESC,
                               created_at DESC)
                FILTER (WHERE status = 'dead_letter'))[1] AS last_dead_letter_error
      FROM scoped
     GROUP BY org_id
),
org_rows AS (
    SELECT org_id,
           queued, running, done, dead_letter, cancelled, expired_leases,
           oldest_queued_at, last_success_at, last_dead_letter_error,
           CASE WHEN oldest_queued_at IS NULL THEN 0
                ELSE GREATEST(0, EXTRACT(EPOCH FROM (p_at - oldest_queued_at)))::bigint
           END AS oldest_queued_age_seconds
      FROM per_org
),
totals AS (
    SELECT COALESCE(sum(queued), 0)::bigint AS queued,
           COALESCE(sum(running), 0)::bigint AS running,
           COALESCE(sum(done), 0)::bigint AS done,
           COALESCE(sum(dead_letter), 0)::bigint AS dead_letter,
           COALESCE(sum(cancelled), 0)::bigint AS cancelled,
           COALESCE(sum(expired_leases), 0)::bigint AS expired_leases,
           COALESCE(max(oldest_queued_age_seconds), 0) AS oldest_queued_age_seconds
      FROM org_rows
)
SELECT jsonb_build_object(
    'generated_at', p_at,
    'org_id', p_org_id,
    'totals', jsonb_build_object(
        'queued', t.queued,
        'running', t.running,
        'done', t.done,
        'dead_letter', t.dead_letter,
        'cancelled', t.cancelled,
        'expired_leases', t.expired_leases,
        'oldest_queued_age_seconds', t.oldest_queued_age_seconds
    ),
    'by_org', COALESCE((
        SELECT jsonb_agg(
            jsonb_build_object(
                'org_id', o.org_id,
                'queued', o.queued,
                'running', o.running,
                'done', o.done,
                'dead_letter', o.dead_letter,
                'cancelled', o.cancelled,
                'expired_leases', o.expired_leases,
                'oldest_queued_age_seconds', o.oldest_queued_age_seconds,
                'last_success_at', o.last_success_at,
                'last_dead_letter_error', o.last_dead_letter_error
            ) ORDER BY o.org_id
        )
        FROM org_rows o
    ), '[]'::jsonb)
)
  FROM totals t;
$$;

REVOKE ALL ON FUNCTION public.connector_sync_queue_health(TEXT, timestamptz)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.connector_sync_queue_health(TEXT, timestamptz)
    TO service_role;
