-- ============================================================================
-- Migration 0004 — daily_trends: one settled reading per metric per day
-- ----------------------------------------------------------------------------
-- The backend's end-of-day job (EOD_CAPTURE_TIME, default 20:00 ET, after all
-- US trading stops) saves the day's settled value of every registered daily
-- trend. The first metric is 'ai_dependency' (AI build-out dependency index);
-- later trends add rows under their own metric name — no schema change needed.
--
-- Rows older than the metric's retention (e.g. AI_TREND_RETENTION_DAYS) are
-- deleted by the backend after each save. Written and read only by the backend
-- with the service_role key; RLS is on with no policies.
--
-- HOW TO APPLY:
--   Supabase dashboard -> SQL Editor -> New query -> paste this file -> Run.
--   Idempotent: safe to run more than once.
-- ============================================================================

create table if not exists public.daily_trends (
    metric       text             not null,   -- e.g. 'ai_dependency'
    trade_date   date             not null,   -- US/Eastern session date
    value        double precision,            -- the headline reading
    detail       jsonb,                       -- metric-specific extras
    captured_at  timestamptz      not null,
    created_at   timestamptz      not null default now(),
    primary key (metric, trade_date)
);

alter table public.daily_trends enable row level security;

comment on table public.daily_trends is
    'One settled reading per metric per trading day, saved at the end-of-day capture (~20:00 ET).';
