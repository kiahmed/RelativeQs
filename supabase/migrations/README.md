# Supabase migrations

Versioned SQL migrations for the Supabase Postgres database. Keeping them in
the repo means the schema is reproducible — not just clicked into existence.

## Applying a migration

This project applies migrations manually through the dashboard:

1. Open the Supabase project → **SQL Editor** → **New query**.
2. Paste the contents of the next un-applied `NNNN_*.sql` file.
3. Click **Run**.

Apply files in numeric order. Each file is written to be idempotent — safe to
re-run if you're unsure whether it was applied.

## Files

| File | What it does |
|------|--------------|
| `0001_profiles.sql` | `public.profiles` table (1:1 with `auth.users`), `updated_at` trigger, auto-create-on-signup trigger, row-level security, and a backfill for existing users. |
| `0002_alerts.sql` | Adds `profiles.alerts_enabled` (per-user regime-alert toggle). |
| `0003_daily_picture.sql` | `overnight_movers_stats` (one row per overnight mover, 09:28 ET), `daily_highlights` (one row per day, 10:05 ET) and the `daily_picture` view joining them on `trade_date`. RLS on, service-role only. |
| `0004_daily_trends.sql` | `daily_trends` — one settled reading per metric per trading day (first metric: `ai_dependency`), saved at the end-of-day capture (~20:00 ET). RLS on, service-role only. |

Retention: the backend deletes rows older than `MOVERS_RETENTION_DAYS` (30),
`HIGHLIGHTS_RETENTION_DAYS` (365) and, per metric, `AI_TREND_RETENTION_DAYS`
(365) after each successful save. Because movers are kept for a shorter time
than highlights, `daily_picture` rows older than 30 days show
`overnight_movers = []` (it is a left join); that is intended.
