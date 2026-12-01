# RelativeQs — Implementation Spec

How the RelativeQs engine is designed and built, what it exposes to other
tools, and what is planned. Written from the code on `cloud-deploy`
(2026-10-12). Where this spec and the code disagree, the code wins — fix the
spec.

> RelativeQs is Nasdaq-100 internals analytics and education — not investment
> advice. Everything below is descriptive or probabilistic context.

**Contents**

1. [Purpose and scope](#1-purpose-and-scope)
2. [Functional requirements](#2-functional-requirements)
3. [Architecture](#3-architecture)
4. [Engines](#4-engines)
5. [API reference](#5-api-reference)
6. [Access control](#6-access-control)
7. [Integrations](#7-integrations)
8. [Future features](#8-future-features)

---

## 1. Purpose and scope

RelativeQs answers one question for QQQ (the Nasdaq-100 ETF): *what is happening
underneath it right now, and how much should I trust the move?* It does that by
measuring, from live market data:

- which tracked ETFs **lead or lag** QQQ, and how persistently;
- how **broad** participation is across the ~100 constituents;
- where money appears to be **rotating** (inferred, not observed);
- how **dependent** QQQ has become on the AI build-out complex (daily, structural);
- what the **overnight tape and biggest pre-market movers** look like before the open.

**Design rules that shape the code**

- *Nothing fabricated.* Roles, weights and scores are measured from data. When
  history is too short the engine reports `warming_up`/`limited_history`, never a
  made-up number.
- *Descriptive metrics are walled off from the prediction.* The AI-dependency
  index and the pre-market board never feed the intraday score or projection.
- *Honest about what can't be seen.* Rotation is an inference from relative
  return and dollar-volume (real fund flows settle end-of-day), and says
  "unaccounted" when nothing in the universe explains a move.
- *Singleton poller.* One backend instance holds the day's state in memory (see §3.3).

**Out of scope:** order execution, personalised advice, anything that needs
account data, a hosted multi-tenant backend (the backend runs on one local
machine behind a Cloudflare tunnel; see `DEPLOYMENT.md`).

---

## 2. Functional requirements

| ID | Requirement | Where it lives | Status |
|---|---|---|---|
| FR-1 | Poll market data every `POLL_INTERVAL_SECONDS` (default 30 s) and publish the freshest payloads to a cache | `backend/backend/main.py` `_poll_and_broadcast` | Implemented |
| FR-2 | Stream each cycle's `snapshot`, `qqq_score`, `prediction`, `rotation` to websocket clients | `backend/app/ws_manager.py`, `/ws/market` | Implemented |
| FR-3 | Measure lead/lag of every tracked ETF vs QQQ from 1-minute bars (cross-correlation, up to `LEAD_LAG_MAX_LAG` = 15 min), streak-confirmed, multi-timeframe, with a decoupling watch | `core/lead_lag.py` | Implemented |
| FR-4 | Composite intraday score + probability-up, and a short-horizon projection (default 15 min) | `core/intraday_score.py`, `core/projection.py` | Implemented |
| FR-5 | Confirmation gate: do enough non-leader names agree with the leader's direction | `core/confirmation.py` | Implemented |
| FR-6 | Driver attribution: which tracked engines are carrying QQQ's move | `core/attribution.py` | Implemented |
| FR-7 | Intraday stability / tradeability verdict for the current leader (2-hour windows of today's session) | `core/stability.py` | Implemented |
| FR-8 | Leader hit-rate: when the leader moves, how often QQQ follows over 5/15/30 min | `core/hit_rate.py` | Implemented |
| FR-9 | Correlation regime: coupled vs fragmenting over a short trailing window | `core/correlation_regime.py` | Implemented |
| FR-10 | Nasdaq-100 breadth, equal-weight and cap-weight, with divergence | `core/breadth.py`, `services/holdings.py` | Implemented |
| FR-11 | Breadth-shift email alerts to Pro users (Resend) on a broad/mixed/narrow state flip | `app/alerts.py` | Implemented |
| FR-12 | Rotation flow: where money appears to move relative to QQQ over 15/30/60 min, plus a settled after-close daily backtest | `core/rotation.py`, `services/rotation_store.py` | Implemented |
| FR-13 | AI-capex dependency index (daily bars, theme-balanced composite, trend over all history) | `core/ai_dependency.py` | Implemented |
| FR-14 | Overnight / pre-market board: futures, Asia, Europe tape; top Nasdaq-100 movers with `vs_tape`, `crowd`, `sustain`; faint validated pre-open lean | `core/premarket.py` | Implemented |
| FR-15 | Long-horizon QQQ score from daily bars (`/qqq-score`) | `core/qqq_score.py` | Implemented |
| FR-16 | Accounts, sessions, Pro plan: Supabase Auth, Stripe checkout + webhook | `app/auth.py`, `app/billing.py` | Implemented |
| FR-17 | Pro CSV export of history, alert preferences | `app/api.py` | Implemented |
| FR-18 | Whole-backend access control (service token or Supabase JWT), except `/api/health` and the public `/api/ai-dependency` teaser | `app/auth.py` | Implemented 2026-10-12 |
| FR-19 | Tokens never appear in logs | `app/logging_config.py` | Implemented 2026-10-12 |
| FR-21 | Persist the overnight movers once a day at 09:28 ET (one row per mover) to `overnight_movers_stats` | `app/daily_capture.py` | Implemented 2026-10-13 — needs migration 0003 applied |
| FR-22 | Persist a daily highlights row at 10:05 ET (breadth, rotation, AI dependency last ~2 weeks, internal health, strongest sector, fragility) to `daily_highlights`, joined to the movers on `trade_date` | `app/daily_capture.py` | Implemented 2026-10-13 — needs migration 0003 applied |
| FR-20 | Per-caller inbound rate limiting | — | **Not implemented** (see §5.3, §8) |

Frontend (Vite/React SPA, `src/`): Landing, Login/Register, Pricing, About,
Contact, `/dashboard` and `/account` (login-gated), `/billing/success`.

---

## 3. Architecture

### 3.1 Topology

```
 browser ──▶ <frontend>.vercel.app  (static SPA)
                  │  HTTPS + WSS, Supabase bearer
                  ▼
        https://<api-host>   (Cloudflare edge, named tunnel)
                  │
        relqs-cloudflared  ──▶  relativeq-backend (FastAPI + poll loop)
                                   │  127.0.0.1:8001 -> 8000 (debug only)
                                   ├──▶ Yahoo Finance   (market data; other providers pluggable)
                                   ├──▶ Supabase        (JWT verify, profiles/plan)
                                   └──▶ Stripe / Resend (optional)
```

Deployment details, tunnel creation and the singleton rule are in
`DEPLOYMENT.md`; day-two operations are in `docs/operating_manual.md` §15.

### 3.2 The poll loop

`_poll_and_broadcast` runs forever inside the backend process. Each cycle it:

1. fetches a fresh **snapshot** (`signals`, `flow_series`),
2. computes the **QQQ score** and overrides its price with the freshest
   intraday price,
3. runs the **prediction** pipeline over the accumulated 1-minute bars
   (lead/lag → score → projection → confirmation → attribution → stability →
   hit-rate → correlation regime → breadth → AI dependency),
4. computes **rotation** (live session),
5. kicks off a de-duplicated background **pre-market board** refresh,
6. caches the four payloads in memory and **broadcasts** them to websocket clients,
7. after 16:00 ET on weekdays, settles that day's **rotation backtest** once,
8. checks for a **breadth-shift alert**.

One failed cycle is logged and skipped; it does not stop the loop.

### 3.3 State and caching

The backend is one process, so `MemoryCache` (`app/services/cache.py`) is a
plain in-process TTL cache shared by the poll loop and the API. There is no
external cache: earlier designs kept payloads, and later a 7-day bar history,
in Upstash Redis and used up its free plan; Redis was removed on 2026-11-30.

**Only the AI-dependency read carries across days.** All intraday state (1m
bars, lead/lag, stability, hit-rate, decoupling) covers the current trading
day only, from 04:00 ET pre-market through the regular session to 20:00 ET
after-hours. "The day" is the ET date of the newest bar, so overnight and over
a weekend the last session (with its after-hours) is still shown until the
next pre-market starts.

| Store | Holds | Where | Lifetime |
|---|---|---|---|
| `snapshot:latest`, `qqq_score:latest`, `prediction:latest`, `rotation:latest` | Latest payload per endpoint | **memory only** | TTL = `max(3 × POLL_INTERVAL, 60 s)` (90 s) |
| `history:yahoo:1m:…` | 5-day 1-minute price pull | **memory only** | `CACHE_TTL_SECONDS` (300 s) |
| `IntradayHistoryStore` | The current trading day's accumulated 1-minute bars (pre-market → after-hours) | **memory only** | until the next day's first bar; rebuilt by the next fetch after a restart |
| In-process pre-market cache | Overnight board | memory | `PREMARKET_REFRESH_SECONDS` (900 s) |
| In-process AI-dependency cache | Daily-bar index | memory | `AI_DEPENDENCY_REFRESH_SECONDS` (3600 s) |
| SQLite `rotation.db` | One settled rotation backtest per date | container disk (lost on rebuild) | until rebuild |
| Supabase `overnight_movers_stats`, `daily_highlights` (view `daily_picture`) | The morning's movers and the day's key takeaways (§3.5) | Postgres | 30 d / 365 d (`*_RETENTION_DAYS`) |
| Supabase `daily_trends` | Settled end-of-day reading per daily trend (first: AI dependency) (§3.5) | Postgres | 365 d per metric (`AI_TREND_RETENTION_DAYS`) |
| In-process AI daily history | 2 y of daily closes before today | memory | pulled once per ET day |

**Singleton rule:** run exactly one backend. The poll loop and the API share
the process memory that holds the day's bars and the latest payloads.

API handlers read the in-memory payloads; only on a **miss** (just after a
restart, before the first poll cycle completes) do they compute on demand
(slow — 20–30 s cold for `/snapshot` and `/premarket`).

### 3.4 Data providers

Selected by `DATA_PROVIDER` (`mock`, `yahoo`, `alphavantage`, `twelvedata`,
`polygon`, `alpaca`; `finnhub` has an adapter). Yahoo (via `yfinance`) is what
production uses; the others are adapters under `services/adapters/` guarded by a
sliding-window outbound limiter (`services/rate_limiter.py`, per-provider calls
per 60 s: Twelve Data 8, Alpha Vantage 5, Polygon 5, Finnhub 30, Alpaca 5).
Extended-hours bars are fetched outside the regular session
(`FETCH_PRE_POST_MARKET`).

Default tracked universe (`ETF_UNIVERSE`): `QQQ, XLK, SMH, MAGS, IGV, XLY, XLF,
XLI, IWM, XLE, XLP, TLT`. Constituents come from a committed snapshot
(`app/data/qqq_holdings.json`), refreshed with
`dev-utils/refresh-qqq-holdings.py` when the index reconstitutes.

### 3.5 Daily persistence

Three captures run inside the poll loop (`DailyCapture.tick`, once per cycle),
weekdays only, in US/Eastern time. Tables live in Supabase Postgres
(`supabase/migrations/0003_daily_picture.sql`, applied by hand in the SQL
editor like the earlier migrations) and are written with the service-role key.
Nothing is stored on the container, which has no volumes.

| | `overnight_movers_stats` | `daily_highlights` |
|---|---|---|
| When | **09:28 ET** (before the 09:30 open; window closes 09:43) | **10:05 ET** (window closes 10:35) |
| Grain | one row per mover — key `(trade_date, symbol)` | one row per day — key `trade_date` |
| Source | a forced-fresh `fetch_premarket_board` | the prediction, rotation and QQQ-score payloads the loop already holds |
| Holds | `rank`, `gap`, `since_open`, `dir`, `sector`, `weight`, `vs_tape`, `crowd`, `sustain`, plus the board context on every row (`board_phase`, open lean, tape NQ/ES/Asia/Europe, breadth up) and `captured_at` | direction + `probability_up`, `verdict`, internal **health** score/regime, **fragility** value/level, confirmation state, correlation regime, leader, **strongest sector** (30 m momentum), **breadth** (state, equal/cap %, divergence, advancers/decliners), **AI-capex dependency** now/change and the last ~10 trading days as `ai_dependency_2w`, **rotation** per window (regime, summary, top 3 rows), and a `detail` JSON for the rest |

The join key is **`trade_date`**, the Eastern calendar date. The view
`daily_picture` returns each highlights row with that morning's movers attached
as a JSON list (`overnight_movers`), so "what was the picture on 2026-10-13" is
`select * from daily_picture where trade_date = '2026-10-13'`. A day with no
movers still has its highlights row.

Behaviour worth knowing:

- Health, fragility level and strongest sector use the same formulas as the
  dashboard (`deriveQQQHealth`, the fragility thresholds 0.25 / 0.5, top 30 m
  momentum excluding QQQ), computed server-side so history matches what users saw.
- **Idempotent:** both writes are upserts on the primary key, so a restart inside
  the window rewrites the same rows. `captured_at` shows when the read really
  happened.
- **Retries:** a failed write is retried every 60 s until the window closes, then
  logged as an error and abandoned for the day.
- **Holidays / stale data:** the movers capture is skipped if the board's `asof`
  date is not today; the highlights capture waits for a ready prediction, which a
  market holiday never produces. No weekday calendar is hard-coded.
- **Warming up:** if the engines aren't ready, columns are `null` (and
  `direction = 'warming up'`) — never filled with made-up numbers.
- Configuration: `DAILY_CAPTURE_ENABLED`, `OVERNIGHT_CAPTURE_TIME`,
  `HIGHLIGHTS_CAPTURE_TIME`, `EOD_CAPTURE_TIME` (see `backend/.env.example`). Needs
  `SUPABASE_URL` and `SUPABASE_SERVICE_KEY`; without them the captures are
  disabled with one warning.
- RLS is on with no policies: only the backend (service role) can read or write.

**End-of-day trends (`daily_trends`, migration 0004).** At **20:00 ET**
(`EOD_CAPTURE_TIME`, window 60 min, weekdays), after all US trading stops, the
settled reading of every registered daily trend is saved: one row per
`(metric, trade_date)` with `value` and a `detail` JSON. Trends register in
`daily_capture.TRENDS`; the first is `ai_dependency` (value = dependency now;
detail = change, windows, themes, headline). Only a value computed fresh at
save time counts; a provider outage is retried and, if the window closes,
logged as an error. A trend with no bar for today (holiday, or the provider
late publishing it) keeps retrying until the window closes, then is skipped. Served by `GET /api/trends/{metric}?days=N`, and used
as the AI-dependency fallback when Yahoo is down and nothing is cached.

The AI-dependency inputs stay in memory: the 2-year daily history (every day
before today, ET) is pulled once per ET day, and only today's bar is refetched
every `AI_DEPENDENCY_REFRESH_SECONDS`.

**Retention.** After each successful write the table is pruned to its window
(calendar days; 0 = keep forever): `MOVERS_RETENTION_DAYS` (30),
`HIGHLIGHTS_RETENTION_DAYS` (365), and per metric in `daily_trends`
`AI_TREND_RETENTION_DAYS` (365). A failed delete is logged and never fails the
capture.
  Add a read policy before letting the dashboard query history.

---

## 4. Engines

All live under `backend/app/core/`. They are pure compute over DataFrames of
bars — no I/O — which is why the backend suite (150 tests) runs offline against
synthetic sessions.

| Engine | Input | Output (key fields) |
|---|---|---|
| `LeadLagEngine` | 1 m bars, all universe symbols | per-symbol role (leader / confirmer / diverging / weak), lag minutes, correlation; `status` (`ok`/`warming_up`); streak + multi-timeframe views; decoupling flag |
| `IntradayScoreEngine` | bars + lead/lag | `score`, `probability_up`, `verdict` (`continue` / `stall` / `fragile` / `warming_up`) |
| `ProjectionEngine` | bars + lead/lag + score | `horizon_minutes`, `expected_return`, `projected_price`, `band_low` / `band_high`, `confidence`, `direction`, `basis` |
| `ConfirmationGate` | bars + lead/lag | `state` (`confirmed` / `unconfirmed` / `fragile`), participating count, message |
| `DriverAttributionEngine` | bars | contributors with share and trend, headline |
| `StabilityEngine` | stored session frames | persistence of the leader across days, `verdict` (e.g. `tradeable` / `unstable`) and a `tradeable` flag |
| `HitRateEngine` | bars + current leader | hit rate and sample size per horizon |
| `CorrelationRegimeEngine` | bars | `regime` (`coupled` / `transitional` / `fragmented`), dispersion |
| `breadth` | per-stock open + last price | `equal_weight_pct`, `cap_weight_pct`, divergence, `state` (`broad` / `mixed` / `narrow`) |
| `rotation` | 1 m bars (and daily for backtest) | direction (`qqq_out` / `qqq_in` / `broad` / `flat`), `into` / `from`, `unaccounted`, text; windows 15/30/60 |
| `ai_dependency` | daily bars | `dependency_now`, `change`, per-theme correlation, history, headline |
| `PremarketBoard` | pre-market quotes, tape, constituents | `tape`, `open_lean`, `movers[]`, `phase` |
| `QQQScoreEngine` | daily bars | `direction`, `probability`, `fragility`, momentum groups |
| `ScoreEngine` | caller-supplied signals | weighted `raw_score`, `probability`, `fragility` (`POST /api/score`) |

Engines return a `status` rather than raising when data is thin. Consumers must
check it (§7.3).

---

## 5. API reference

Base URL: `https://<api-host>` (production, via the tunnel) or
`http://127.0.0.1:8001` (the host machine only). All paths are under `/api`
unless noted. Responses are JSON.

### 5.1 Endpoints

| Method + path | Returns | Source / freshness | Access |
|---|---|---|---|
| `GET /api/health` | `{"status":"ok"}` | live | **Open** |
| `GET /api/snapshot` | `timestamp`, `signals{}`, `flow_series[]` | memory, ≤ one poll old | Token |
| `GET /api/qqq-score?interval=1d&period=2y` | long-horizon score: `direction`, `probability`, `fragility`, momentum groups, `lead_lag`, `recent_qqq` | memory for the default params; computed on demand otherwise | Token |
| `GET /api/prediction` | full intraday payload: `status`, `bars_used`, `universe`, `target`, `lead_lag`, `lead_lag_tf`, `score`, `projection`, `attribution`, `confirmation`, `correlation_regime`, `stability`, `hit_rate`, `breadth`, `ai_dependency` | memory, ≤ one poll old | Token |
| `GET /api/rotation` | rotation flow payload (`session`, `windows`, `asof`, per-window verdicts) | memory, ≤ one poll old | Token |
| `GET /api/rotation/history?limit=30` | `{"history":[…]}` settled daily backtests | SQLite | Token |
| `GET /api/trends/{metric}?days=365` | `{"metric", "points":[{date, value, detail}]}` saved end-of-day readings, oldest first (404 for an unregistered metric) | Supabase `daily_trends` | Token |
| `GET /api/premarket` | `status`, `asof`, `phase`, `minutes_to_open`, `tape{nq,es,asia,europe,breadth_up,cap_breadth_up}`, `open_lean{dir,hist_hit,basis}`, `movers[]` | in-process cache, ≤ 15 min | Token |
| `GET /api/ai-dependency` | `status`, `dependency_now`, `change`, `change_lookback_days`, `themes[]`, `headline`, history | memory only — the poll loop's copy; never fetches upstream (a cold cache returns `status: warming_up`) | **Open** (landing-page teaser; `Cache-Control: public, max-age=300` when ready) |
| `POST /api/score` | body `{"signals":{…}}` → `raw_score`, `probability`, `fragility` | computed per call | Token |
| `GET /api/auth/me` | the verified user | — | Supabase JWT |
| `GET /api/export/history.csv` | CSV of history | computed | Supabase JWT + Pro |
| `GET/POST /api/alerts/preferences`, `POST /api/alerts/test` | alert settings | Supabase | Supabase JWT + Pro |
| `POST /api/billing/create-checkout-session`, `/billing/portal` | Stripe URLs | Stripe | Supabase JWT |
| `POST /api/billing/webhook` | — | Stripe | Stripe signature only |
| `WS /ws/market?token=<token>` | stream of `{type, payload}` where `type` ∈ `snapshot`, `qqq_score`, `prediction`, `rotation` | pushed each poll | Token |

`movers[]` item (premarket): `symbol`, `gap` (signed fraction, `-0.06` = −6%),
`since_open`, `dir` (`up`/`down`), `sector`, `weight`, `vs_tape`
(`with_tape`/`counter_tape`), `crowd` (`sector_wide`/`lone`/`mixed`, or
`with_market`/`against_market`/`mixed` when the sector is unknown), `sustain`
(`holding`/`fading`).

Unauthenticated calls get `401`; a websocket without a valid token is closed
with code `1008` (HTTP `403` on upgrade).

### 5.2 Payload stability

Payloads are consumed by the dashboard and by sibling tools, and are additive by
convention: new fields may appear, existing fields are not repurposed. Treat
unknown fields as ignorable and every field as possibly `null`.

### 5.3 Rate limits (read this before integrating)

**There is no inbound rate limiting today** (FR-20). The only limiter in the
code (`SimpleRateLimiter`) throttles *outbound* calls to market-data providers.
What actually bounds a caller is data freshness and the single-machine origin:

| Endpoint | Data changes | Poll no faster than |
|---|---|---|
| `/snapshot`, `/prediction`, `/rotation`, `/qqq-score` | every poll (30 s) | **1 per 30 s** each |
| `/premarket` | every 15 min | **1 per 15 min**; one call shortly before the open is typical |
| `/ai-dependency` | hourly (daily-bar metric) | **1 per hour** |
| `/rotation/history` | once per day after the close | **1 per day** |
| `/ws/market` | pushed every poll | one connection, no polling |

Guidance for integrators:

- Prefer the **websocket** for continuous consumption; one connection receives
  every cycle. Reconnect with a delay (≥ 1 s, with backoff), not in a tight loop.
- Do not call `POST /score` in a loop; it computes per call.
- After a backend restart, the first `/snapshot` or `/premarket` can take
  20–30 s (cold cache). Use a timeout of ≥ 60 s for the first call and retry
  on failure rather than hammering.
- Cloudflare sits in front of the tunnel, but the origin is one local container;
  a burst can starve the poll loop. Expect the operator to block abusive callers
  by revoking their token (§6) until a real limiter exists.

---

## 6. Access control

Three tiers:

- **Open** (no token): `GET /api/health` (container healthcheck) and
  `GET /api/ai-dependency` (the AI-stack teaser the landing page shows to visitors
  who haven't signed up). Nothing else is open; adding to this set is a deliberate
  decision, enforced by `test_routes_are_gated_except_the_open_ones`.
- **Signed in or service token:** every other `/api` route (bar the Stripe webhook,
  which is signature-verified) and the websocket require **one of**:

1. **A Supabase session token** (`Authorization: Bearer <JWT>`) — what the SPA
   sends after login. Verified as HS256 (`SUPABASE_JWT_SECRET`) or ES256/RS256
   (project JWKS). Any logged-in user passes the gate.
2. **The service token** `RELQ_API_TOKEN` — a static shared secret for
   server-to-server callers. Compared in constant time. Unset means service
   access is disabled (JWT only).

The open `/api/ai-dependency` route can **never trigger an upstream fetch**: it serves
only what the poll loop already computed (cached prediction, then the in-process daily
cache, else a `warming_up` placeholder), so anonymous traffic cannot make the origin
download market data or get it throttled by the data provider. Tests fire 20 concurrent
cold calls and assert zero downloads. It still has no inbound rate limit (F-6), and its
ready response is CDN-cacheable for 5 minutes.

The interactive API docs (`/docs`, `/redoc`, `/openapi.json`) are **off** unless
`ENABLE_API_DOCS=true`, because they publish a map of every gated route.

Pro-only routes (`export/history.csv`, `alerts/*`) additionally check the user's
`plan` in the Supabase `profiles` table. The prediction payload itself is served
in full to any authenticated caller; the dashboard hides Pro panels in the UI,
not on the server (see §8 item F-9).

Websocket: browsers cannot set headers on a WebSocket, so the token travels as
`?token=`. The backend redacts `token=` from its own logs
(`RedactTokenFilter`); callers must not log the URL themselves.

Rules for the service token: it lives only in `backend/.env` and in the calling
tool's server-side secret store. **Never** put it in a `VITE_*` variable or any
browser-delivered code. Rotate it by editing `backend/.env` and running
`make be-up` (the container must be recreated to re-read `env_file`).

---

## 7. Integrations

### 7.1 Today: EdgeLane / Simmer

EdgeLane is the sibling repo (`../EdgeLane`, Simmer options tool). It is the
only external consumer of RelativeQs.

| | |
|---|---|
| Data it reads | `GET /api/premarket` → `movers[]`: `symbol`, `gap`, `dir`, `sector`, `crowd`, `vs_tape`, `sustain` |
| Why | Import the overnight's biggest Nasdaq-100 movers into each opted-in user's watchlist before the open, then decide *sell this credit side / wait / skip* per name. EdgeLane reuses RelativeQs's `crowd` tag as its peer-confirmation signal instead of recomputing peers. |
| Schedule | One fetch at **09:25 ET** on trading days (fixed in EdgeLane's code) |
| Client | `EdgeLane/market/backend/app/simmer_relativeqs.py` — 10 s timeout, ≤ 100 movers, symbols must match `^[A-Z]{1,6}$`, finite `gap`, 1 MB body cap; any failure logs and returns an empty list (no import that session) |
| Config | Base URL in EdgeLane's `app_config` row `relativeqs_api_base`; optional bearer; kill-switch `relativeqs_overnight_enabled` |
| Contract doc | `EdgeLane/docs/simmer.md` → "Overnight movers — RelativeQs import + premium-decision analyzer" |
| Status | **Planned on the EdgeLane side** (brief approved 2026-10-11, not built when this was written) |

What RelativeQs has done for it: `/api/premarket` is now token-gated
(2026-10-12). **Action needed on the EdgeLane side:** its docs still describe
the endpoint as unauthenticated and its bearer as "optional". It must now send
`Authorization: Bearer <RELQ_API_TOKEN>`, and the same value must be in
RelativeQs's `backend/.env`. Without it EdgeLane receives `401` and imports
nothing (it fails safe).

Fit with the rate limits in §5.3: one call at 09:25 ET is well inside the
15-minute cache; the board is warm by then because the poll loop pre-warms it.

### 7.2 How another tool integrates

1. **Get access.** Ask the RelativeQs operator for the service token (or, for an
   end-user-facing tool, use the user's own Supabase session token). Store it
   server-side only.
2. **Pick the endpoint for the data you need:**

   | You want | Use | Cadence |
   |---|---|---|
   | Is QQQ's move trustworthy, and who's leading it | `/api/prediction` (`lead_lag`, `score`, `projection`, `confirmation`) | ≤ 1/30 s, or websocket |
   | How broad the participation is | `/api/prediction` → `breadth` | same |
   | Where money is rotating | `/api/rotation` | ≤ 1/30 s |
   | Pre-open movers and overnight tape | `/api/premarket` | ≤ 1/15 min |
   | AI-capex dependency (structural) | `/api/ai-dependency` | ≤ 1/hour |
   | Long-horizon QQQ posture | `/api/qqq-score` | ≤ 1/30 s |
   | Live stream of all of the above | `WS /ws/market?token=…` | persistent |

3. **Send** `Authorization: Bearer <token>` on HTTP calls, `?token=` on the
   websocket.
4. **Call from a server**, not a browser (CORS only allows the configured
   origins in `CORS_ORIGINS`).
5. **Respect §5.3**, set a ≥ 60 s timeout for the first call after a restart, and
   fail safe (skip the cycle) on `401`, `5xx` or timeout.

### 7.3 Consumer checklist

- Check `status` before trusting a payload; `warming_up` and
  `limited_history` mean "not enough data yet", not "flat".
- Treat every numeric field as nullable; guard against `NaN`/non-finite values
  and cap list lengths (EdgeLane's client is a good reference).
- Validate symbols and ranges yourself — do not assume the board is clean.
- The pre-market `open_lean` is a faint, labelled lean (~60% historically), not
  a call; do not present it as a signal to trade.
- Everything here is descriptive context. Do not wire it straight to order
  placement.

---

## 8. Future features

Convention: every item has an ID, a source (this repo, or the other repo/tool
that asked for it, with a reference), and a status. **When an item ships it is
struck through with `~~…~~` and the done date is added in the Status column.**
New asks from other tools go in the "Requested by other tools" table with a
link back to their request.

### 8.1 From this repo

| ID | Feature | Source / reference | Status |
|---|---|---|---|
| F-1 | ~~Run the backend locally against the shared Upstash, behind a Cloudflare named tunnel; retire Fly~~ | This repo — `DEPLOYMENT.md` | Done 2026-09-02 (tunnel hardening 2026-09-03) |
| F-2 | ~~Overnight / pre-market board~~ | This repo — commit `2856910`, `docs/operating_manual.md` §1a | Done 2026-06-13 |
| F-3 | ~~Drop the backend's host bind mount (fixes `docker restart` on WSL2)~~ | This repo — commit `1fffb51` | Done 2026-09-05 (on `cloud-deploy` 2026-10-12) |
| F-4 | ~~Authentication for the backend~~ (token gate: `RELQ_API_TOKEN` or Supabase JWT) | `backend/README.md` ("Add authentication and rate-limiting for production") | Done 2026-10-12 |
| F-5 | ~~Keep websocket tokens out of logs~~ | Security review, 2026-10-12 | Done 2026-10-12 |
| F-16 | ~~Persist the 09:28 ET overnight movers and a 10:05 ET daily highlights row to Supabase, joined on `trade_date`~~ | Owner request, 2026-10-13 — §3.5, `supabase/migrations/0003_daily_picture.sql` | Done 2026-10-13 (apply migration 0003, then `make be-up`) |
| F-6 | **Inbound rate limiting** per token / per IP (the other half of the `backend/README.md` item) | `backend/README.md`; needed by §5.3 | Open |
| F-7 | **Per-caller service tokens** (one per tool, individually revocable) instead of one shared `RELQ_API_TOKEN` | This spec §6 | Open — proposed |
| F-8 | ~~Fix the `/rotation` fetch path~~ (the frontend called `/rotation`; the route is `/api/rotation`, so the rotation panel got 404) | `src/services/marketApi.ts` (`fetchRotation`) | Done 2026-10-28 (needs `make deploy-fe`) |
| F-9 | **Server-side Pro filtering** of `/api/prediction` (today Pro panels are hidden in the UI only) | This spec §6 | Open — needs a product decision |
| F-10 | ~~Public teaser: serve the AI-dependency data to logged-out Landing visitors~~ — decided 2026-10-28: only `/api/ai-dependency` is open; every other data route stays gated | `src/pages/Landing.tsx`, `app/api.py` (`public_router`) | Done 2026-10-28 (rate limiting for the open route is F-6) |
| F-11 | **Redeploy the frontend with the correct tunnel host.** `deploy/.env.production` had a stale hostname, so the deployed site cannot reach the backend until `make deploy-fe` is rerun from the corrected file | `DEPLOYMENT.md`, `deploy/.env.production` | Open — operational |
| F-12 | ~~Retire the remaining Fly tooling (`deploy_to_cloud.sh` backend path, `fly-*` Make targets, `deploy/fly.toml`, `DEPLOYMENT.md` §10)~~ | `Makefile`, `deploy_to_cloud.sh` | Done 2026-11-30 |
| F-13 | **Scrub old history.** Early commits still contain real hostnames, a personal email address and session links; removing them needs a history rewrite + force-push, which requires the owner's explicit approval | Security review, 2026-10-12 | Open — needs approval |
| F-19 | ~~Stay inside the Upstash free tier: keep payload caches in memory, throttle Redis writes to the bar history~~ | Redis plan limit hit, 2026-10-28 — §3.3 | Done 2026-10-28 |
| F-23 | ~~End-of-day trend save: `daily_trends` (one settled reading per metric per day at 20:00 ET; AI dependency first), `GET /api/trends/{metric}`, AI history pulled once per day with a saved-readings fallback, and retention for every Supabase table (movers 30 d, highlights 365 d, AI trend 365 d)~~ | Owner request, 2026-11-30 — §3.5 | Done 2026-11-30 (apply migration 0004, then `make be-up`) |
| F-22 | ~~Intraday state for the current day only (pre-market → after-hours), held in memory; no Redis/Upstash. Stability/hit-rate/decoupling measured within the day; only the AI-dependency read carries across days~~ | Upstash bandwidth notice (7 of 10 GB), 2026-11-30 — §3.3 | Done 2026-11-30 (needs `make be-up`) |
| F-20 | ~~Retry transient frontend API failures: 5 s wait, at most 2 retries, token re-read each time, then log to the console~~ (a 401 burst right after a page load with a stale/refreshing login token) | `src/services/apiRetry.ts`; observed 2026-10-28 | Done 2026-10-28 (needs `make deploy-fe`) |
| F-21 | ~~Housekeeping from the security review: stop tracking compiled `__pycache__/*.pyc` (they embed local paths) and ignore them; turn off the public API docs by default~~ | Security review, 2026-10-28 | Done 2026-10-28 (old history still contains the .pyc files — see F-13) |
| F-17 | **Read access to history**: a read-only API endpoint and/or RLS policy so the dashboard (or sibling tools) can query `daily_picture` | Follow-on to F-16 | Open — proposed |
| F-18 | **Persist the SQLite rotation backtest in Supabase too** — `rotation.db` lives inside the container (no volume), so it is lost on every rebuild | `services/rotation_store.py`; observed 2026-10-13 | Open — proposed |
| F-14 | **Real social handles** in the footer | `src/components/Footer.tsx:5` (TODO) | Open |
| F-15 | **Make `/api/premarket` and other cached endpoints cold-start faster** (20–30 s after a restart) — e.g. warm the caches before accepting traffic | Observed 2026-10-12 | Open — proposed |

### 8.2 Requested by other tools / repos

| ID | Feature | Requested by | Reference | Status |
|---|---|---|---|---|
| X-1 | ~~Lock down `GET /api/premarket` with a token or allow-listed service caller before EdgeLane uses it in production~~ | EdgeLane / Simmer | `EdgeLane/docs/simmer.md` → "Overnight movers — RelativeQs import…" (RelativeQs-repo checklist) | Done 2026-10-12 (whole backend gated; see F-4) |
| X-2 | **EdgeLane to send the bearer** (`RELQ_API_TOKEN`) and update its docs, which still say the endpoint is open | EdgeLane / Simmer | same section; client `simmer_relativeqs.py` | Open — EdgeLane side |
| X-3 | **Overnight movers import** (09:25 ET fetch, per-user watchlist import, premium-decision analyzer) | EdgeLane / Simmer | `EdgeLane/docs/simmer.md`; brief approved 2026-10-11 | Planned — EdgeLane side; RelativeQs only serves the data |

*Adding a request:* append a row with the next `X-n`, name the tool, link its
doc or issue, and say what RelativeQs must provide. Strike it through and add the
date when it ships.

### 8.3 Maintenance of this spec

- Update §2 (requirements) and §5 (endpoints) in the same change that alters
  them.
- Keep real hostnames, tokens and keys out of this file — use `<api-host>`,
  `<frontend>`, and describe secrets by variable name only.
