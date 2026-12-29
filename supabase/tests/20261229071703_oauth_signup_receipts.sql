-- Exercise the real triggers and the service-role DELETE RETURNING contract.
BEGIN;
DO $$
DECLARE
    uid uuid := gen_random_uuid();
    email_uid uuid := gen_random_uuid();
    missed_uid uuid := gen_random_uuid();
    sid uuid := gen_random_uuid();
    got text;
BEGIN
    IF NOT EXISTS (SELECT FROM pg_class
                    WHERE oid = 'public.oauth_signup_receipts'::regclass AND relrowsecurity) THEN
        RAISE EXCEPTION 'signup receipt RLS disabled';
    END IF;
    IF has_table_privilege('anon', 'public.oauth_signup_receipts', 'SELECT, INSERT, UPDATE, DELETE')
       OR has_table_privilege('authenticated', 'public.oauth_signup_receipts', 'SELECT, INSERT, UPDATE, DELETE')
       OR has_table_privilege('service_role', 'public.oauth_signup_receipts', 'INSERT, UPDATE') THEN
        RAISE EXCEPTION 'signup receipt privileges too broad';
    END IF;

    INSERT INTO auth.users (id, email, raw_app_meta_data) VALUES
        (uid, 'first17703@example.org', '{"provider":"github"}'),
        (email_uid, 'email17703@example.org', '{"provider":"email"}'),
        (missed_uid, 'missed17703@example.org', '{"provider":"google"}');
    -- Link after email creation and a missed first bind must both be inert.
    UPDATE auth.users SET raw_app_meta_data = '{"provider":"github"}' WHERE id = email_uid;
    UPDATE auth.users SET last_sign_in_at = now() WHERE id = missed_uid;
    INSERT INTO auth.sessions (id, user_id) VALUES
        (gen_random_uuid(), email_uid), (gen_random_uuid(), missed_uid), (sid, uid);
    INSERT INTO auth.sessions (id, user_id) VALUES (gen_random_uuid(), uid);
    IF EXISTS (SELECT FROM public.oauth_signup_receipts WHERE user_id = email_uid) THEN
        RAISE EXCEPTION 'email or link counted as OAuth signup';
    END IF;
    IF NOT EXISTS (SELECT FROM public.oauth_signup_receipts
                    WHERE user_id = missed_uid AND session_id IS NULL AND provider = 'google') THEN
        RAISE EXCEPTION 'returning login claimed missed Google signup';
    END IF;

    SET LOCAL ROLE service_role;
    DELETE FROM public.oauth_signup_receipts WHERE user_id = uid AND session_id = sid
        RETURNING provider INTO got;
    IF got IS DISTINCT FROM 'github' THEN
        RAISE EXCEPTION 'first session lost its signup';
    END IF;
    RESET ROLE;
    INSERT INTO auth.sessions (id, user_id) VALUES (gen_random_uuid(), uid);
    IF EXISTS (SELECT FROM public.oauth_signup_receipts WHERE user_id = uid) THEN
        RAISE EXCEPTION 'returning session recreated signup';
    END IF;
    DELETE FROM auth.users WHERE id = missed_uid;
    IF EXISTS (SELECT FROM public.oauth_signup_receipts WHERE user_id = missed_uid) THEN
        RAISE EXCEPTION 'receipt survived account deletion';
    END IF;
END;
$$;
ROLLBACK;
