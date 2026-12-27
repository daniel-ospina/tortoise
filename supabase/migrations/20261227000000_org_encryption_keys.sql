-- ============================================================================
-- Migration 20261227000000: org_encryption_keys — per-org envelope DEKs (#17515)
-- ----------------------------------------------------------------------------
-- Enc-M1 (#17515): each organization gets a per-org Data Encryption Key (DEK)
-- whose plaintext is wrapped by a pooled Master Key (env / GCP Cloud KMS / AWS
-- KMS — see tortoise.secret_store). The wrapped DEK lives here; the key table is
-- service_role-only so the record's application role (tortoise_record_app,
-- NOBYPASSRLS) cannot read it, and destroying it renders every ciphertext for
-- the org undecryptable immediately (crypto-shredding).
--
-- Two RPCs are the write seam:
--   * create_org_encryption_key — atomic get-or-create of the org's ACTIVE key
--     (advisory lock + partial unique index; a concurrent creator gets the
--     winner's row, never a duplicate active key or a reused key_version).
--   * destroy_org_encryption_keys — revoke the active/retired keys in place
--     (status='destroyed', wrapped_dek=''::bytea, destroyed_at=now()). The row
--     is kept so key_version stays monotonic and the destruction is auditable;
--     the FK cascade removes the rows when the organization itself is purged.
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.org_encryption_keys (
    org_id          text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    key_version     integer NOT NULL CHECK (key_version BETWEEN 1 AND 65535),
    status          text NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'retired', 'destroyed')),
    kms_provider    text NOT NULL,
    kms_key_uri     text NOT NULL,
    wrapped_dek     bytea NOT NULL,
    dek_fingerprint text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    rotated_at      timestamptz,
    destroyed_at    timestamptz,
    PRIMARY KEY (org_id, key_version)
);

COMMENT ON TABLE public.org_encryption_keys IS
    'Per-organization DEKs for Enc-M1 envelope encryption (#17515). wrapped_dek is the DEK sealed by the pooled KEK identified by (kms_provider, kms_key_uri); status=destroyed with an empty wrapped_dek is an irreversible crypto-shred. Service-role-only: the record app role must never read this table.';

CREATE UNIQUE INDEX IF NOT EXISTS org_encryption_keys_one_active
    ON public.org_encryption_keys (org_id)
    WHERE status = 'active';

ALTER TABLE public.org_encryption_keys ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS org_encryption_keys_service_role_all ON public.org_encryption_keys;
CREATE POLICY org_encryption_keys_service_role_all ON public.org_encryption_keys
    FOR ALL TO service_role USING (true) WITH CHECK (true);

REVOKE ALL ON public.org_encryption_keys FROM PUBLIC, anon, authenticated;
GRANT ALL ON public.org_encryption_keys TO service_role;

CREATE OR REPLACE FUNCTION public.create_org_encryption_key(
    p_org_id text,
    p_wrapped_dek text,
    p_kms_provider text,
    p_kms_key_uri text,
    p_dek_fingerprint text
) RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_existing public.org_encryption_keys%ROWTYPE;
    v_row      public.org_encryption_keys%ROWTYPE;
    v_next     integer;
BEGIN
    IF p_org_id IS NULL OR p_org_id = '' THEN
        RAISE EXCEPTION 'create_org_encryption_key: p_org_id is required';
    END IF;

    PERFORM pg_advisory_xact_lock(hashtext('org_encryption_keys:' || p_org_id)::bigint);

    SELECT * INTO v_existing
      FROM public.org_encryption_keys
     WHERE org_id = p_org_id AND status = 'active'
     LIMIT 1;
    IF FOUND THEN
        RETURN jsonb_build_object(
            'org_id', v_existing.org_id,
            'key_version', v_existing.key_version,
            'status', v_existing.status,
            'kms_provider', v_existing.kms_provider,
            'kms_key_uri', v_existing.kms_key_uri,
            'wrapped_dek', encode(v_existing.wrapped_dek, 'hex'),
            'dek_fingerprint', v_existing.dek_fingerprint
        );
    END IF;

    SELECT COALESCE(MAX(key_version), 0) + 1 INTO v_next
      FROM public.org_encryption_keys
     WHERE org_id = p_org_id;
    IF v_next > 65535 THEN
        RAISE EXCEPTION 'create_org_encryption_key: org % exhausted key versions', p_org_id;
    END IF;

    INSERT INTO public.org_encryption_keys
        (org_id, key_version, status, kms_provider, kms_key_uri,
         wrapped_dek, dek_fingerprint)
    VALUES
        (p_org_id, v_next, 'active', p_kms_provider, p_kms_key_uri,
         decode(p_wrapped_dek, 'hex'), p_dek_fingerprint)
    RETURNING * INTO v_row;

    RETURN jsonb_build_object(
        'org_id', v_row.org_id,
        'key_version', v_row.key_version,
        'status', v_row.status,
        'kms_provider', v_row.kms_provider,
        'kms_key_uri', v_row.kms_key_uri,
        'wrapped_dek', encode(v_row.wrapped_dek, 'hex'),
        'dek_fingerprint', v_row.dek_fingerprint
    );
END $$;

COMMENT ON FUNCTION public.create_org_encryption_key(text, text, text, text, text) IS
    'Atomic get-or-create of the active per-org DEK row (#17515). service_role-only; returns the row as jsonb with wrapped_dek hex-encoded.';

REVOKE ALL ON FUNCTION public.create_org_encryption_key(text, text, text, text, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.create_org_encryption_key(text, text, text, text, text)
    TO service_role;

CREATE OR REPLACE FUNCTION public.destroy_org_encryption_keys(p_org_id text)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_count integer;
BEGIN
    WITH revoked AS (
        UPDATE public.org_encryption_keys
           SET status = 'destroyed',
               wrapped_dek = ''::bytea,
               destroyed_at = now()
         WHERE org_id = p_org_id
           AND status <> 'destroyed'
        RETURNING 1
    )
    SELECT count(*)::integer INTO v_count FROM revoked;
    RETURN v_count;
END $$;

COMMENT ON FUNCTION public.destroy_org_encryption_keys(text) IS
    'Crypto-shred one organization''s DEKs in place: status=destroyed, wrapped_dek cleared, destroyed_at stamped (#17515). service_role-only.';

REVOKE ALL ON FUNCTION public.destroy_org_encryption_keys(text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.destroy_org_encryption_keys(text) TO service_role;
