-- Exercise the #17903 acquisition row: restricted grants/RLS, the OAuth
-- trigger's pending marker, the email/link non-trigger cases, the one-time
-- X claim, and the auth.users cascade.
BEGIN;
DO $$
DECLARE
    oauth_uid uuid := gen_random_uuid();
    email_uid uuid := gen_random_uuid();
    linked_uid uuid := gen_random_uuid();
    claimed uuid;
BEGIN
    IF NOT EXISTS (SELECT FROM pg_class
                    WHERE oid = 'public.signup_acquisition'::regclass AND relrowsecurity) THEN
        RAISE EXCEPTION 'signup_acquisition RLS disabled';
    END IF;
    IF has_table_privilege('anon', 'public.signup_acquisition', 'SELECT, INSERT, UPDATE, DELETE')
       OR has_table_privilege('authenticated', 'public.signup_acquisition', 'SELECT, INSERT, UPDATE, DELETE')
       OR has_table_privilege('service_role', 'public.signup_acquisition', 'DELETE') THEN
        RAISE EXCEPTION 'signup_acquisition privileges too broad';
    END IF;

    INSERT INTO auth.users (id, email, raw_app_meta_data) VALUES
        (oauth_uid, 'oauth17903@example.org', '{"provider":"github"}'),
        (email_uid, 'email17903@example.org', '{"provider":"email"}'),
        (linked_uid, 'linked17903@example.org', '{"provider":"email"}');
    -- An email account that later links a provider is not an OAuth signup.
    UPDATE auth.users SET raw_app_meta_data = '{"provider":"github"}' WHERE id = linked_uid;

    IF NOT EXISTS (SELECT FROM public.signup_acquisition
                    WHERE user_id = oauth_uid AND provider = 'github'
                      AND x_conversion_pending AND x_conversion_claimed_at IS NULL) THEN
        RAISE EXCEPTION 'OAuth signup did not create a pending acquisition row';
    END IF;
    IF EXISTS (SELECT FROM public.signup_acquisition
                WHERE user_id IN (email_uid, linked_uid)) THEN
        RAISE EXCEPTION 'email or link counted as OAuth acquisition';
    END IF;

    -- Service-role claim: exactly one text-winner, then no second claim.
    SET LOCAL ROLE service_role;
    UPDATE public.signup_acquisition
       SET provider = 'github', utm_source = 'x', x_conversion_pending = false,
           x_conversion_claimed_at = now()
     WHERE user_id = oauth_uid AND x_conversion_pending AND x_conversion_claimed_at IS NULL
    RETURNING user_id INTO claimed;
    IF claimed IS DISTINCT FROM oauth_uid THEN
        RAISE EXCEPTION 'first X conversion claim lost';
    END IF;
    UPDATE public.signup_acquisition
       SET x_conversion_pending = false, x_conversion_claimed_at = now()
     WHERE user_id = oauth_uid AND x_conversion_pending AND x_conversion_claimed_at IS NULL
    RETURNING user_id INTO claimed;
    IF claimed IS NOT NULL THEN
        RAISE EXCEPTION 'second X conversion claim won';
    END IF;
    -- The trigger's ON CONFLICT (user_id) DO NOTHING clause preserves an
    -- existing row (the claimed marker and UTM above must survive a repeat
    -- insert of the same account).
    INSERT INTO public.signup_acquisition
        (user_id, provider, utm_source, x_conversion_pending)
    VALUES (oauth_uid, 'github', 'other', true)
    ON CONFLICT (user_id) DO NOTHING;
    IF NOT EXISTS (SELECT FROM public.signup_acquisition
                    WHERE user_id = oauth_uid AND utm_source = 'x'
                      AND x_conversion_pending = false) THEN
        RAISE EXCEPTION 'ON CONFLICT DO NOTHING clobbered existing acquisition row';
    END IF;
    RESET ROLE;

    -- The FK cascades with the auth user.
    DELETE FROM auth.users WHERE id = oauth_uid;
    IF EXISTS (SELECT FROM public.signup_acquisition WHERE user_id = oauth_uid) THEN
        RAISE EXCEPTION 'acquisition row survived account deletion';
    END IF;
END;
$$;
ROLLBACK;
