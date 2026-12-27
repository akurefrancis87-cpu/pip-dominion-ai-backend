-- Pip Dominion AI subscriptions and manual crypto payment foundation
-- Run this migration in the Supabase SQL Editor before enabling checkout.

create extension if not exists pgcrypto;

create table if not exists public.subscription_plans (
  code text primary key,
  name text not null,
  monthly_price_usd numeric(10,2),
  annual_price_usd numeric(10,2),
  trial_days integer not null default 0 check (trial_days >= 0),
  is_contact_sales boolean not null default false,
  is_active boolean not null default true,
  created_at timestamptz not null default now()
);

insert into public.subscription_plans
  (code, name, monthly_price_usd, annual_price_usd, trial_days, is_contact_sales)
values
  ('starter', 'Pip Dominion Starter', 25, 250, 3, false),
  ('advanced', 'Pip Dominion Advanced', 35, 350, 0, false),
  ('professional', 'Pip Dominion Professional', 55, 550, 0, false),
  ('elite', 'Pip Dominion Elite', 120, 1200, 0, false),
  ('enterprise', 'Pip Dominion Enterprise', 300, 3000, 0, false)
on conflict (code) do update set
  name = excluded.name,
  monthly_price_usd = excluded.monthly_price_usd,
  annual_price_usd = excluded.annual_price_usd,
  trial_days = excluded.trial_days,
  is_contact_sales = excluded.is_contact_sales,
  is_active = true;

create table if not exists public.customer_subscriptions (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  plan_code text not null references public.subscription_plans(code),
  billing_period text not null check (billing_period in ('monthly','annual')),
  status text not null default 'pending'
    check (status in ('pending','trialing','active','expired','restricted','cancelled')),
  trial_started_at timestamptz,
  trial_ends_at timestamptz,
  current_period_start timestamptz,
  current_period_end timestamptz,
  payment_method text check (payment_method in ('flutterwave','usdt_bep20')),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create index if not exists customer_subscriptions_user_idx
  on public.customer_subscriptions(user_id, created_at desc);

create table if not exists public.subscription_payments (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  subscription_id uuid references public.customer_subscriptions(id) on delete set null,
  plan_code text not null references public.subscription_plans(code),
  billing_period text not null check (billing_period in ('monthly','annual')),
  amount_usd numeric(10,2) not null check (amount_usd > 0),
  payment_method text not null check (payment_method in ('flutterwave','usdt_bep20')),
  status text not null default 'pending'
    check (status in ('pending','approved','rejected','failed')),
  transaction_reference text,
  sender_wallet text,
  customer_note text,
  admin_note text,
  reviewed_by text,
  reviewed_at timestamptz,
  created_at timestamptz not null default now()
);

create index if not exists subscription_payments_user_idx
  on public.subscription_payments(user_id, created_at desc);
create index if not exists subscription_payments_status_idx
  on public.subscription_payments(status, created_at asc);

alter table public.subscription_plans enable row level security;
alter table public.customer_subscriptions enable row level security;
alter table public.subscription_payments enable row level security;

drop policy if exists "Plans are readable by everyone" on public.subscription_plans;
create policy "Plans are readable by everyone"
  on public.subscription_plans for select using (is_active = true);

drop policy if exists "Customers read their own subscriptions" on public.customer_subscriptions;
create policy "Customers read their own subscriptions"
  on public.customer_subscriptions for select
  using (auth.uid() = user_id);

drop policy if exists "Customers read their own payments" on public.subscription_payments;
create policy "Customers read their own payments"
  on public.subscription_payments for select
  using (auth.uid() = user_id);

-- Intentionally no client-side insert/update/delete policies on subscriptions or payments.
-- Authenticated customers submit payment requests through the backend; only the backend
-- admin workflow may approve/reject payments and activate subscriptions.
