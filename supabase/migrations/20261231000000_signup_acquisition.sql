-- #17903. Acquisition attribution record for ad-funnel signups.
--
-- public.signup_acquisition is one row per auth.users account created from the
-- dashboard signup surface:
--   * google/github accounts get the row from the record_oauth_signup trigger
--     (pending X conversion marker) and the callback's UTM set is attached by
--     the single-use #17703 receipt claim in POST /v1/onboarding/oauth-signup;
--   * email accounts get the row from POST /v1/signup/email with the bounded
--     UTM body the signup page forwarded.
-- The stored UTMs feed Stripe Checkout metadata and the X conversion marker
-- is consumed once by the post-OAuth landing page.
--
-- Bounds and allowlist live in tortoise/acquisition.py and the dashboard's
-- _shared/auth/utm.ts; the CHECKs below are the last-resort guard on stored
-- length. Service-role only (RLS + revoked grants): no browser surface reads
-- this table directly. The grant is SELECT/INSERT/UPDATE only — the API never
-- deletes rows (account deletion cascades from auth.users).
BEGIN;
SET LOCAL lock_timeout = '3s';

CREATE TABLE IF NOT EXISTS public.signup_acquisition (
    user_id                 uuid PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
    provider                text NOT NULL DEFAULT '' CHECK (provider IN ('', 'email', 'google', 'github')),
    utm_source              text CHECK (utm_source IS NULL OR char_length(utm_source) <= 256),
    utm_medium              text CHECK (utm_medium IS NULL OR char_length(utm_medium) <= 256),
    utm_campaign            text CHECK (utm_campaign IS NULL OR char_length(utm_campaign) <= 256),
    utm_content             text CHECK (utm_content IS NULL OR char_length(utm_content) <= 256),
    utm_term                text CHECK (utm_term IS NULL OR char_length(utm_term) <= 256),
    x_conversion_pending    boolean NOT NULL DEFAULT false,
    x_conversion_claimed_at timestamptz,
    created_at              timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE public.signup_acquisition ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.signup_acquisition FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE ON public.signup_acquisition TO service_role;
DROP POLICY IF EXISTS signup_acquisition_service_role_all ON public.signup_acquisition;
CREATE POLICY signup_acquisition_service_role_all ON public.signup_acquisition
    FOR ALL TO service_role USING (true) WITH CHECK (true);

CREATE SCHEMA IF NOT EXISTS private;

-- Replace the #17703 receipt trigger function with its #17903 twin: the same
-- fail-soft receipt insert, plus the one-time X conversion marker row for a
-- new Google/GitHub account. The acquisition insert has its OWN exception
-- block so a locked / unavailable signup_acquisition table cannot drop the
-- receipt (and vice versa). Both failures are warnings, never auth errors.
CREATE OR REPLACE FUNCTION private.record_oauth_signup() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' SET lock_timeout = '50ms'
AS $$
BEGIN
    INSERT INTO public.oauth_signup_receipts (user_id, provider)
    VALUES (NEW.id, NEW.raw_app_meta_data->>'provider');
    BEGIN
        INSERT INTO public.signup_acquisition (user_id, provider, x_conversion_pending)
        VALUES (NEW.id, NEW.raw_app_meta_data->>'provider', true)
        ON CONFLICT (user_id) DO NOTHING;
    EXCEPTION WHEN OTHERS THEN
        RAISE WARNING 'OAuth signup acquisition unavailable (%)', SQLSTATE;
    END;
    RETURN NEW;
EXCEPTION WHEN OTHERS THEN
    RAISE WARNING 'OAuth signup receipt unavailable (%)', SQLSTATE;
    RETURN NEW;
END;
$$;

REVOKE ALL ON FUNCTION private.record_oauth_signup() FROM PUBLIC, anon, authenticated, service_role;
COMMIT;
