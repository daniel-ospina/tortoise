begin;
do $$
declare
    tenant text := gen_random_uuid()::text;
    period text := '2026-12-01T00:00:00.000000+00:00';
    attempt uuid := gen_random_uuid();
    dim text := 'capture_extraction';
begin
    if has_table_privilege('authenticated','public.org_credit_ledger','SELECT')
       or has_table_privilege('service_role','public.org_credit_ledger','UPDATE,DELETE,TRUNCATE')
       or has_function_privilege('anon','public.credit_summary(text,text,text)','EXECUTE')
       or has_function_privilege('authenticated','public.credit_post(text,text,bigint,text,text,text,text,bigint,jsonb)','EXECUTE')
       or not (select relrowsecurity from pg_class where oid='public.org_credit_ledger'::regclass)
    then raise exception 'credit permissions'; end if;
    insert into public.organizations(id,name,graph_name) values(tenant,tenant,tenant);
    set local role service_role;
    for i in 1..2 loop
        assert public.credit_post(tenant,'comped_internal',10,'grant','test');
        assert public.credit_post(tenant,'overage_debit',-2,'storage','test',period,'postgres_storage');
    end loop;
    assert not public.credit_post(tenant,'overage_debit',-9,'large','test',period,dim);
    assert public.credit_summary(tenant,period,dim)='{"balance":8,"spent":0,"cap":null}'::jsonb;
    begin
        perform public.credit_post(tenant,'comped_internal',20,'grant','test');
        raise exception 'duplicate accepted';
    exception when raise_exception then
        if sqlerrm <> 'conflicting credit idempotency key' then raise; end if;
    end;
    assert public.credit_meter_capture(tenant,period::timestamptz,'2027-01-01',1,2,1,0,2,attempt)=1;
    assert public.credit_meter_capture(tenant,period::timestamptz,'2027-01-01',1,2,1,0,2,attempt)=0;
    begin
        perform public.credit_meter_capture(tenant,period::timestamptz,'2027-01-01',1,75,0,0,2,attempt);
        raise exception 'conflicting receipt accepted';
    exception when raise_exception then
        if sqlerrm <> 'conflicting capture receipt' then raise; end if;
    end;
    assert public.credit_meter_capture(tenant,period::timestamptz,'2027-01-01',1,1,0,0,2,gen_random_uuid())=2;
    insert into public.org_credit_caps values(tenant,dim,10);
    assert public.credit_meter_capture(tenant,period::timestamptz,'2027-01-01',1,20,0,0,2,gen_random_uuid())=7;
    assert public.credit_meter_capture(tenant,replace(period,'+00:00','Z')::timestamptz,'2027-01-01',1,2,0,0,2,gen_random_uuid())=0;
    assert public.credit_summary(tenant,period,dim)='{"balance":-2,"spent":10,"cap":10}'::jsonb;
    assert not public.credit_post(tenant,'overage_debit',-1,'next','test','2027-01-01',dim,3);
    assert public.credit_post(tenant,'stripe_topup',12,'topup','test');
    assert not public.credit_post(tenant,'overage_debit',-1,'more','test',period,dim,3);
    assert public.credit_summary(tenant,'2027-01-01',dim)='{"balance":10,"spent":0,"cap":10}'::jsonb;
    -- With fresh funds, a spent cap still leaves zero room for a late capture.
    assert public.credit_meter_capture(tenant,period::timestamptz,'2027-01-01',1,2,0,0,2,gen_random_uuid())=0;
    -- Direct callers can spell the same UTC window differently on retry.
    assert public.credit_post(tenant,'overage_debit',-1,'direct','test','2027-01-01T00:00:00Z',dim,3);
    assert public.credit_post(tenant,'overage_debit',-1,'direct','test','2027-01-01T00:00:00+00:00',dim,3);
    assert public.credit_summary(tenant,'2027-01-01',dim)='{"balance":9,"spent":1,"cap":10}'::jsonb;
    -- Annual invoice, monthly allowance. No spend in month two until
    -- its own included tokens have been consumed. The annual meter stays whole.
    assert public.credit_meter_capture(tenant,'2027-01-31','2028-01-31',1,2,0,0,2,
        gen_random_uuid(),'2027-01-31')=0;
    assert public.credit_meter_capture(tenant,'2027-01-31','2028-01-31',1,2,0,0,2,
        gen_random_uuid(),'2027-02-28')=0;
    assert public.credit_meter_capture(tenant,'2027-01-31','2028-01-31',1,1,0,0,2,
        gen_random_uuid(),'2027-02-28')=1;
    assert (public.credit_month_usage(tenant,'2027-02-28')->>'capture_tokens_in')::bigint=3;
    assert (select capture_tokens_in from public.metering_records
        where org_id=tenant and period_start='2027-01-31')=5;
end $$;
rollback;
