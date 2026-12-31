-- #17703. Account creation and the PKCE exchange are separate transactions.
-- Only new OAuth accounts get a receipt. Never backfill existing accounts.
BEGIN;
SET LOCAL lock_timeout = '3s';

CREATE TABLE IF NOT EXISTS public.oauth_signup_receipts (
    user_id uuid PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
    provider text NOT NULL CHECK (provider IN ('google', 'github')),
    session_id uuid
);
ALTER TABLE public.oauth_signup_receipts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.oauth_signup_receipts FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, DELETE ON public.oauth_signup_receipts TO service_role;

CREATE SCHEMA IF NOT EXISTS private;

-- The migration's SET LOCAL expires at COMMIT. Bound each trigger's lock
-- waits at runtime so its exception handler can drop telemetry on 55P03
-- before the caller's statement timeout cancels the auth write.
CREATE OR REPLACE FUNCTION private.record_oauth_signup() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' SET lock_timeout = '50ms'
AS $$
BEGIN
    INSERT INTO public.oauth_signup_receipts (user_id, provider)
    VALUES (NEW.id, NEW.raw_app_meta_data->>'provider');
    RETURN NEW;
EXCEPTION WHEN OTHERS THEN
    -- Best-effort telemetry must never turn a signup into an auth error.
    RAISE WARNING 'OAuth signup receipt unavailable (%)', SQLSTATE;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION private.bind_oauth_signup_session() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' SET lock_timeout = '50ms'
AS $$
BEGIN
    -- GoTrue inserts the session before advancing last_sign_in_at. The null
    -- guard excludes later logins even if the first bind failed. Concurrent
    -- inserts serialize on the receipt and cannot replace its session.
    UPDATE public.oauth_signup_receipts
       SET session_id = NEW.id
     WHERE user_id = NEW.user_id AND session_id IS NULL
       AND EXISTS (SELECT 1 FROM auth.users
                    WHERE id = NEW.user_id AND last_sign_in_at IS NULL);
    RETURN NEW;
EXCEPTION WHEN OTHERS THEN
    RAISE WARNING 'OAuth signup session binding unavailable (%)', SQLSTATE;
    RETURN NEW;
END;
$$;

REVOKE ALL ON FUNCTION private.record_oauth_signup() FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON FUNCTION private.bind_oauth_signup_session() FROM PUBLIC, anon, authenticated, service_role;

CREATE OR REPLACE TRIGGER record_oauth_signup AFTER INSERT ON auth.users
    FOR EACH ROW WHEN (NEW.raw_app_meta_data->>'provider' IN ('google', 'github'))
    EXECUTE FUNCTION private.record_oauth_signup();

CREATE OR REPLACE TRIGGER bind_oauth_signup_session AFTER INSERT ON auth.sessions
    FOR EACH ROW EXECUTE FUNCTION private.bind_oauth_signup_session();
COMMIT;
