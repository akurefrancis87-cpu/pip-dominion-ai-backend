-- Daily chart-analysis allowances for Pip Dominion AI subscriptions.
create table if not exists public.subscription_daily_usage (
    user_id uuid not null references auth.users(id) on delete cascade,
    usage_date date not null default (timezone('Africa/Kampala', now())::date),
    chart_uploads integer not null default 0 check (chart_uploads >= 0),
    updated_at timestamptz not null default now(),
    primary key (user_id, usage_date)
);

alter table public.subscription_daily_usage enable row level security;
grant select, insert, update on public.subscription_daily_usage to service_role;

create or replace function public.consume_subscription_chart_upload(
    p_user_id uuid,
    p_daily_limit integer
)
returns table (
    allowed boolean,
    used_today integer,
    remaining integer,
    usage_date date
)
language plpgsql
security definer
set search_path = public
as $$
declare
    v_date date := timezone('utc', now())::date;
    v_used integer;
begin
    if p_daily_limit < 1 or p_daily_limit > 1000 then
        raise exception 'Invalid daily chart limit';
    end if;

    insert into public.subscription_daily_usage as usage (user_id, usage_date, chart_uploads, updated_at)
    values (p_user_id, v_date, 1, now())
    on conflict (user_id, usage_date)
    do update set chart_uploads = usage.chart_uploads + 1, updated_at = now()
    where usage.chart_uploads < p_daily_limit
    returning chart_uploads into v_used;

    if v_used is not null then
        return query select true, v_used, greatest(0, p_daily_limit - v_used), v_date;
    else
        select usage.chart_uploads into v_used
        from public.subscription_daily_usage as usage
        where usage.user_id = p_user_id and usage.usage_date = v_date;

        return query select false, coalesce(v_used, p_daily_limit), 0, v_date;
    end if;
end;
$$;

revoke all on function public.consume_subscription_chart_upload(uuid, integer) from public, anon, authenticated;
grant execute on function public.consume_subscription_chart_upload(uuid, integer) to service_role;
