DO $$
BEGIN
    ASSERT (SELECT relrowsecurity AND relforcerowsecurity FROM pg_class
            WHERE oid = 'public.extraction_checkpoints'::regclass);
    ASSERT NOT has_table_privilege('authenticated', 'public.extraction_checkpoints', 'SELECT');
    ASSERT NOT has_table_privilege('anon', 'public.extraction_checkpoints', 'SELECT');
    ASSERT has_table_privilege('service_role', 'public.extraction_checkpoints', 'SELECT');
    ASSERT has_table_privilege('service_role', 'public.extraction_checkpoints', 'INSERT');
    ASSERT has_table_privilege('service_role', 'public.extraction_checkpoints', 'UPDATE');
    ASSERT has_table_privilege('service_role', 'public.extraction_checkpoints', 'DELETE');
    ASSERT has_table_privilege('tortoise_record_app', 'public.extraction_checkpoints', 'UPDATE');
    ASSERT EXISTS (SELECT FROM pg_policies WHERE tablename = 'extraction_checkpoints'
                   AND qual LIKE '%app.current_org_id%' AND with_check LIKE '%app.current_org_id%');
END $$;
