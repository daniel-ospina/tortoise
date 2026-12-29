-- USD only. A posting is a transfer between the org and its implicit
-- funding/usage counteraccount. Corrections are new entries, never rewrites.
create table if not exists public.org_credit_ledger (
    id uuid primary key default gen_random_uuid(),
    org_id text not null references public.organizations(id) on delete cascade,
    entry_kind text not null check (entry_kind in
        ('stripe_topup','stripe_overage_sub','comped_internal','overage_debit','adjustment')),
    amount_microusd bigint not null check (amount_microusd <> 0),
    dimension text check (dimension in ('capture_extraction','postgres_storage','graph_storage')),
    idempotency_key text not null unique check (btrim(idempotency_key) <> ''),
    period_key text,
    reference_id text not null check (btrim(reference_id) <> ''),
    metadata jsonb not null default '{}',
    created_at timestamptz not null default now(),
    check (case when entry_kind = 'overage_debit' then
        amount_microusd < 0 and dimension is not null and nullif(btrim(period_key),'') is not null
        else dimension is null and (amount_microusd > 0 or entry_kind = 'adjustment') end)
);
create index if not exists org_credit_period on public.org_credit_ledger(org_id, period_key, dimension);
create table if not exists public.org_credit_caps (
    org_id text references public.organizations(id) on delete cascade,
    dimension text check (dimension in ('capture_extraction','postgres_storage','graph_storage')),
    cap_microusd bigint not null check (cap_microusd >= 0),
    primary key (org_id, dimension)
);
alter table public.org_credit_caps enable row level security;
alter table public.org_credit_ledger enable row level security;
-- Operator references and Stripe metadata are service-only.
revoke all on public.org_credit_ledger, public.org_credit_caps from public, anon, authenticated, service_role;
grant select, insert on public.org_credit_ledger to service_role;
grant select, insert, update, delete on public.org_credit_caps to service_role;

-- Claim a measured provider attempt before incrementing, even within allowance.
create table if not exists public.credit_capture_receipts (
    org_id text references public.organizations(id) on delete cascade,
    attempt uuid not null,
    allowance_start timestamptz not null,
    tokens_in bigint not null,
    tokens_out bigint not null,
    calls integer not null,
    cost_usd double precision not null,
    primary key(org_id,attempt)
);
create index if not exists credit_capture_month on public.credit_capture_receipts(org_id, allowance_start);
alter table public.credit_capture_receipts enable row level security;
revoke all on public.credit_capture_receipts from public, anon, authenticated, service_role;
grant select, insert on public.credit_capture_receipts to service_role;

create or replace function public.credit_summary(p_org text, p_period text, p_dimension text)
returns jsonb language sql stable security invoker set search_path = '' as $$
    select jsonb_build_object(
        'balance', coalesce(sum(amount_microusd),0),
        'spent', coalesce(-sum(amount_microusd) filter (
            where period_key=(case when p_dimension='capture_extraction'
                then to_char(p_period::timestamptz at time zone 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"')
                else p_period end) and dimension=p_dimension and entry_kind='overage_debit'),0),
        'cap', (select cap_microusd from public.org_credit_caps
                where org_id=p_org and dimension=p_dimension))
    from public.org_credit_ledger where org_id=p_org
$$;

create or replace function public.credit_post(p_org text, p_kind text, p_amount bigint, p_key text,
    p_reference text, p_period text default null, p_dimension text default null,
    p_allowance bigint default 0, p_metadata jsonb default '{}')
returns boolean language plpgsql security invoker set search_path = '' as $$
declare
    prior public.org_credit_ledger;
    s jsonb;
    cap bigint;
    funds numeric;
begin
    -- Serialize ALL dimensions of the same wallet, including the first post.
    perform pg_advisory_xact_lock(hashtextextended(p_org,14245));
    if p_dimension='capture_extraction' then
        p_period := to_char(p_period::timestamptz at time zone 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"');
    end if;
    select * into prior from public.org_credit_ledger where idempotency_key=p_key;
    if found then
        if (prior.org_id, prior.entry_kind, prior.amount_microusd, prior.reference_id,
            prior.period_key, prior.dimension, prior.metadata) is distinct from
            (p_org,p_kind,p_amount,p_reference,p_period,p_dimension,p_metadata) then
            raise exception 'conflicting credit idempotency key';
        end if;
        return true;
    end if;
    if p_kind='overage_debit' then
        if p_allowance is null or p_allowance < 0 then raise exception 'invalid allowance'; end if;
        select cap_microusd into cap from public.org_credit_caps
            where org_id=p_org and dimension=p_dimension for share;
        s := public.credit_summary(p_org,p_period,p_dimension);
        funds := (s->>'balance')::numeric;
        if cap is not null then
            funds := least(cap-(s->>'spent')::numeric, funds+floor((p_allowance::numeric+cap)/5));
        end if;
        if -p_amount > funds then return false; end if;
    end if;
    insert into public.org_credit_ledger(org_id,entry_kind,amount_microusd,idempotency_key,
        reference_id,period_key,dimension,metadata)
    values (p_org,p_kind,p_amount,p_key,p_reference,p_period,p_dimension,p_metadata);
    return true;
end $$;

-- Annual plan invoices still own the full cost row. The customer allowance
-- renews on each monthly anniversary within that invoice interval.
create or replace function public.credit_month_usage(p_org text, p_start timestamptz)
returns jsonb language sql stable security invoker set search_path = '' as $$
    select jsonb_build_object(
        'measured', count(*) > 0,
        'unmeasured_reason', case when count(*)=0 then 'absent' end,
        'capture_tokens_in', coalesce(sum(tokens_in),0),
        'capture_tokens_out', coalesce(sum(tokens_out),0),
        'capture_calls', coalesce(sum(calls),0),
        'capture_cost_usd', coalesce(sum(cost_usd),0))
    from public.credit_capture_receipts where org_id=p_org and allowance_start=p_start
$$;

-- Workload and settlement share a transaction. Bill only the marginal excess
-- of THIS increment, never back-bill usage from before arming or a prior stop.
-- Floor cumulative 3/2 microdollars per token, carrying halves within a period.
create or replace function public.credit_meter_capture(p_org text, p_period timestamptz, p_end timestamptz,
    p_calls integer, p_input bigint, p_output bigint, p_cost double precision, p_included bigint, p_attempt uuid,
    p_month timestamptz default null)
returns bigint language plpgsql security invoker set search_path = '' as $$
declare
    window_key text := to_char(coalesce(p_month,p_period) at time zone 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"');
    total bigint;
    charge bigint;
    s jsonb;
    cap bigint;
    available bigint;
begin
    if least(p_input,p_output,p_included)<0 or p_included is null then
        raise exception 'invalid token count';
    end if;
    perform pg_advisory_xact_lock(hashtextextended(p_org,14245));
    if p_month is not null and (p_month < p_period or p_month >= p_end) then
        raise exception 'allowance window outside subscription';
    end if;
    insert into public.credit_capture_receipts
        values(p_org,p_attempt,coalesce(p_month,p_period),p_input,p_output,p_calls,p_cost)
        on conflict do nothing;
    if not found then
        if not exists (
            select 1 from public.credit_capture_receipts
            where org_id=p_org and attempt=p_attempt
              and (allowance_start,tokens_in,tokens_out,calls,cost_usd)
                  is not distinct from
                  (coalesce(p_month,p_period),p_input,p_output,p_calls,p_cost)
        ) then
            raise exception 'conflicting capture receipt';
        end if;
        return 0;
    end if;
    perform public.metering_increment_capture_cost(p_org,p_period::timestamptz,p_end,
        p_calls,p_input,p_output,p_cost);
    if p_month is null then
        select capture_tokens_in+capture_tokens_out into strict total from public.metering_records
            where org_id=p_org and period_start=p_period;
    else
        select sum(tokens_in+tokens_out) into total from public.credit_capture_receipts
            where org_id=p_org and allowance_start=p_month;
    end if;
    charge := greatest(0,total-p_included)*3/2 - greatest(0,total-p_input-p_output-p_included)*3/2;
    if charge=0 then return 0; end if;
    s := public.credit_summary(p_org,window_key,'capture_extraction');
    cap := (s->>'cap')::bigint;
    available := (s->>'balance')::bigint;
    if cap is not null then
        available := least(cap-(s->>'spent')::bigint,available+(p_included*3/2+cap)/5);
    end if;
    -- The provider reports actuals after completion. Absorb any in-flight
    -- excess on our side. Never overdraw the authorized amount.
    charge := least(charge,greatest(0,available));
    if charge>0 and not public.credit_post(p_org,'overage_debit',-charge,
        jsonb_build_array('capture',p_org,p_attempt)::text,p_attempt::text,
        window_key,'capture_extraction',p_included*3/2,
        jsonb_build_object('tokens',p_input+p_output)) then
        raise exception 'credit authorization changed';
    end if;
    return charge;
end $$;

revoke all on function public.credit_summary(text,text,text),
    public.credit_post(text,text,bigint,text,text,text,text,bigint,jsonb),
    public.credit_month_usage(text,timestamptz),
    public.credit_meter_capture(text,timestamptz,timestamptz,integer,bigint,bigint,double precision,bigint,uuid,timestamptz)
    from public, anon, authenticated;
grant execute on function public.credit_summary(text,text,text),
    public.credit_post(text,text,bigint,text,text,text,text,bigint,jsonb),
    public.credit_month_usage(text,timestamptz),
    public.credit_meter_capture(text,timestamptz,timestamptz,integer,bigint,bigint,double precision,bigint,uuid,timestamptz)
    to service_role;
