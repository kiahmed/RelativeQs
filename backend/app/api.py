from fastapi import APIRouter, HTTPException, Depends, Response
import asyncio
import os
import logging
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo
from app.daily_capture import TRENDS
from app.services import trend_store
from app.services.market_data import MarketDataService
from app.services.cache import MemoryCache, SNAPSHOT_KEY, QQQ_SCORE_KEY, PREDICTION_KEY, ROTATION_KEY
from app.services.rotation_store import RotationStore
from app.core.score_engine import ScoreEngine
from app.config import settings
from app import auth, supabase_admin, alerts

router = APIRouter()
# Unauthenticated: container healthcheck + tunnel probe. Keep this tiny.
public_router = APIRouter()
logger = logging.getLogger(__name__)

provider_mode = settings.DATA_PROVIDER or os.getenv("DATA_PROVIDER", "mock")
# THE one MarketDataService of the process: backend.main's poll loop and daily
# capture import it, so the routes share the loop's caches (AI history, daily
# bars, premarket board, lead/lag streaks) instead of refetching on their own.
market = MarketDataService(mode=provider_mode)
engine = ScoreEngine()
cache = MemoryCache()
rotation_store = RotationStore()
# On-demand computes (a cache miss before the first poll cycle lands) run one
# at a time, so a burst of requests can't stampede the provider.
_ondemand_lock = asyncio.Lock()
_ONDEMAND_TTL = 60


async def _cached_or_compute(key: str, compute, label: str):
    """Serve the poll loop's payload; on a miss compute it once (single-flight)
    and cache it briefly so requests queued behind the lock reuse it."""
    hit = await cache.get(key)
    if hit:
        return hit
    async with _ondemand_lock:
        hit = await cache.get(key)   # filled by the loop or an earlier request
        if hit:
            return hit
        logger.info("[API] %s cache miss — computing on demand", label)
        result = await compute()
        if result:
            await cache.set(key, result, expire=_ONDEMAND_TTL)
        return result

@public_router.get("/health")
async def health():
    logger.info("[API] GET /health")
    response = {"status": "ok"}
    logger.debug("[API] Response: %s", response)
    return response

@router.get("/snapshot")
async def snapshot():
    logger.info("[API] GET /snapshot")
    # Served from the in-memory cache the background poll loop keeps fresh; only
    # computed on demand (single-flight) before the first cycle lands.
    return await _cached_or_compute(SNAPSHOT_KEY, market.fetch_snapshot, "Snapshot")

@router.get("/qqq-score")
async def qqq_score(interval: Optional[str] = "1d", period: Optional[str] = "2y"):
    # The trend-regime engine needs ~200 daily bars, so default to daily data.
    logger.info("[API] GET /qqq-score interval=%s period=%s", interval, period)
    # The cached payload is computed with the defaults; for non-default params
    # fall through to an on-demand compute.
    if (interval or "1d") == "1d" and (period or "2y") == "2y":
        cached = await cache.get(QQQ_SCORE_KEY)
        if cached:
            logger.info("[API] QQQ score served from cache")
            return cached
    score = await market.fetch_qqq_score(period=period or "2y", interval=interval or "1d")
    logger.debug("[API] QQQ score payload: %s", score)
    return score

@router.get("/prediction")
async def prediction():
    logger.info("[API] GET /prediction")
    # Served from the in-memory cache the background poll loop keeps fresh; only
    # computed on demand (single-flight) before the first cycle lands.
    return await _cached_or_compute(PREDICTION_KEY, market.fetch_prediction, "Prediction")


@router.get("/rotation")
async def rotation():
    """Cross-sector rotation flow (1m). Served from the in-memory cache the poll loop
    keeps fresh; computed on demand only when the cache is cold."""
    logger.info("[API] GET /rotation")
    return await _cached_or_compute(ROTATION_KEY, market.fetch_rotation, "Rotation")


@router.get("/rotation/history")
async def rotation_history(limit: Optional[int] = 30):
    """Persisted daily rotation backtests (intraday-final vs daily-read agreement)."""
    logger.info("[API] GET /rotation/history limit=%s", limit)
    return {"history": rotation_store.history(limit=limit or 30)}


@router.get("/trends/{metric}")
async def trend_history(metric: str, days: Optional[int] = 365):
    """Saved end-of-day readings for a daily trend (e.g. ``ai_dependency``),
    oldest first, from Supabase ``daily_trends``. Survives restarts and serves
    clients that join later; empty until the first 20:00 ET save."""
    known = {t["metric"] for t in TRENDS}
    if metric not in known:
        raise HTTPException(status_code=404, detail=f"unknown trend '{metric}'")
    days = max(1, min(365 if days is None else int(days), 3650))
    since = (datetime.now(ZoneInfo("America/New_York")).date() - timedelta(days=days))
    logger.info("[API] GET /trends/%s days=%s", metric, days)
    rows = await trend_store.load_trend(metric, since=since)
    return {"metric": metric, "points": [
        {"date": r["trade_date"], "value": r.get("value"), "detail": r.get("detail")}
        for r in rows]}


@router.get("/premarket")
async def premarket():
    """Overnight / pre-market board — the day's biggest Nasdaq-100 movers, the
    overnight tape (US futures, Asia semis, Europe), and how each mover sits
    vs the tape and the crowd. Descriptive pre-open context; never feeds scoring.
    Served from the service's own ~15-min in-process cache."""
    logger.info("[API] GET /premarket")
    return await market.fetch_premarket_board()


@public_router.get("/ai-dependency")
async def ai_dependency(response: Response):
    """OPEN to everyone (no token): the AI-capex dependency index is the public
    teaser shown on the landing page to visitors who haven't signed up.

    It NEVER triggers an upstream fetch. Anonymous traffic must not be able to
    make the origin download two years of daily bars for every basket symbol
    (that gets the IP throttled by Yahoo, ties up the thread pool and breaks the
    paid product's data). It serves only what the poll loop has already computed:
    the cached prediction's copy, else the service's in-process daily cache, else
    a "warming up" placeholder the landing page simply hides. Keep this the only
    open data route besides /health."""
    logger.info("[API] GET /ai-dependency")
    cached = await cache.get(PREDICTION_KEY)
    result = (cached or {}).get("ai_dependency") or market.cached_ai_dependency()
    if result and result.get("status") == "ok":
        response.headers["Cache-Control"] = "public, max-age=300"   # let the CDN absorb repeats
        return result
    response.headers["Cache-Control"] = "no-store"
    return result or market.empty_ai_dependency()


# --------------------------------------------------------------------------
# Authentication
# --------------------------------------------------------------------------
# Signup / login / sessions are handled by Supabase Auth directly from the
# frontend. The backend only verifies the resulting access token.
@router.get("/auth/me")
def auth_me(user: dict = Depends(auth.get_current_user)):
    """Verify the Supabase Bearer token and return the current user."""
    return {"user": user}


# --------------------------------------------------------------------------
# Pro-only endpoints (gated by require_pro -> 403 for free users)
# --------------------------------------------------------------------------
@router.get("/export/history.csv")
async def export_history_csv(user: dict = Depends(auth.require_pro)):
    """Pro feature: download recent QQQ vs sector history as CSV."""
    logger.info("[API] GET /export/history.csv user=%s", user.get("id"))
    snap = await market.fetch_snapshot()
    rows = snap.get("qqqComparison") or []
    lines = ["date,qqq,xlk,smh"]
    for r in rows:
        lines.append(
            f"{r.get('name', '')},{r.get('qqq', '')},{r.get('xlk', '')},{r.get('smh', '')}"
        )
    return Response(
        content="\n".join(lines),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="price-flow-history.csv"'},
    )


@router.get("/alerts/preferences")
async def get_alert_preferences(user: dict = Depends(auth.require_pro)):
    """Pro: read the current regime-alert email preference."""
    enabled = await supabase_admin.get_alerts_enabled(user["id"])
    return {"alerts_enabled": bool(enabled)}


@router.post("/alerts/preferences")
async def set_alert_preferences(payload: dict, user: dict = Depends(auth.require_pro)):
    """Pro: enable or disable regime-alert emails."""
    enabled = bool(payload.get("alerts_enabled", True))
    ok = await supabase_admin.update_profile(user["id"], {"alerts_enabled": enabled})
    if not ok:
        raise HTTPException(status_code=500, detail="Could not update alert preference")
    logger.info("[API] alerts_enabled=%s for user %s", enabled, user["id"])
    return {"alerts_enabled": enabled}


@router.post("/alerts/test")
async def send_test_alert(user: dict = Depends(auth.require_pro)):
    """Pro: send a sample alert email to the user's own address — verifies
    the email path end to end, on demand."""
    email = user.get("email")
    if not email:
        raise HTTPException(status_code=400, detail="No email address on this account.")
    if not settings.RESEND_API_KEY:
        raise HTTPException(
            status_code=503,
            detail="Email is not configured on the server (RESEND_API_KEY is not set).",
        )
    ok = await alerts.send_email(
        email, "Test alert — RelativeQs", alerts.test_email_html()
    )
    if not ok:
        raise HTTPException(
            status_code=502, detail="Email send failed — check the server logs."
        )
    logger.info("[API] test alert email sent to %s", email)
    return {"sent": True, "to": email}


@router.post("/score")
async def score(payload: dict, normalize: Optional[bool] = None):
    logger.info("[API] POST /score - normalize=%s", normalize)
    logger.debug("[API] Request payload signals: %s", list(payload.get("signals", {}).keys()))
    # expect payload.signals dict
    signals = payload.get("signals")
    if not signals:
        logger.warning("[API] Missing signals in payload")
        raise HTTPException(status_code=400, detail="signals required")
    # determine normalize behavior: explicit param takes precedence, otherwise config
    if normalize is None:
        normalize = settings.NORMALIZE_SIGNALS
    logger.debug("[API] Using normalize=%s", normalize)
    result = engine.compute_score(signals, normalize=bool(normalize))
    logger.info("[API] Score computed: raw_score=%.4f, probability=%.4f, fragility=%.4f", 
                result.get("raw_score", 0), result.get("probability", 0), result.get("fragility", 0))
    logger.debug("[API] Score result: %s", result)
    return result
