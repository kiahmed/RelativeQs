"""Supabase access for the saved daily data (PostgREST, service_role key).

Tables (see supabase/migrations/):
  * ``daily_trends``            one settled reading per metric per trading day,
                                written at the end-of-day capture (20:00 ET)
  * ``overnight_movers_stats``  the 09:28 ET movers board
  * ``daily_highlights``        the 10:05 ET highlights row

Every table is kept to a rolling retention window (``prune``). The backend is
the only reader and writer; RLS has no policies, so browser keys see nothing.
"""

import logging
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from app.config import settings

logger = logging.getLogger(__name__)

TRENDS_TABLE = "daily_trends"
_TIMEOUT = aiohttp.ClientTimeout(total=20)


def _configured() -> bool:
    return bool(settings.SUPABASE_URL and settings.SUPABASE_SERVICE_KEY)


def _url(table: str) -> str:
    return settings.SUPABASE_URL.rstrip("/") + f"/rest/v1/{table}"


def _headers(**extra: str) -> Dict[str, str]:
    return {
        "apikey": settings.SUPABASE_SERVICE_KEY,
        "Authorization": f"Bearer {settings.SUPABASE_SERVICE_KEY}",
        **extra,
    }


async def prune(table: str, before: date,
                filters: Optional[Dict[str, str]] = None) -> Tuple[bool, str]:
    """Delete rows of ``table`` whose trade_date is before ``before``.
    ``filters`` adds PostgREST equality filters, e.g. {"metric": "ai_dependency"}.
    Returns (ok, error_text)."""
    if not _configured():
        return False, "SUPABASE_URL / SUPABASE_SERVICE_KEY not configured"
    params = {"trade_date": f"lt.{before.isoformat()}"}
    for col, val in (filters or {}).items():
        params[col] = f"eq.{val}"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.delete(_url(table), headers=_headers(Prefer="return=minimal"),
                                      params=params, timeout=_TIMEOUT) as resp:
                if resp.status in (200, 204):
                    return True, ""
                return False, f"HTTP {resp.status}: {(await resp.text())[:300]}"
    except Exception as exc:  # network / timeout
        return False, type(exc).__name__


MAX_TREND_ROWS = 1000   # PostgREST's default max-rows; we ask for the NEWEST rows


async def load_trend(metric: str, since: Optional[date] = None) -> List[Dict[str, Any]]:
    """Saved readings for ``metric``, oldest first:
    [{"trade_date": "YYYY-MM-DD", "value": float|None, "detail": {...}|None}, ...].
    At most the newest MAX_TREND_ROWS (fetched newest-first, then reversed, so
    the server's row cap can never hide the latest reading). Empty on any
    error (callers treat saved history as best-effort)."""
    if not _configured():
        return []
    params = {"select": "trade_date,value,detail", "metric": f"eq.{metric}",
              "order": "trade_date.desc", "limit": str(MAX_TREND_ROWS)}
    if since is not None:
        params["trade_date"] = f"gte.{since.isoformat()}"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(_url(TRENDS_TABLE), headers=_headers(),
                                   params=params, timeout=_TIMEOUT) as resp:
                if resp.status != 200:
                    logger.warning("[TRENDS] load %s failed: HTTP %s", metric, resp.status)
                    return []
                rows = await resp.json()
                return list(reversed(rows)) if isinstance(rows, list) else []
    except Exception as exc:
        logger.warning("[TRENDS] load %s failed: %s", metric, type(exc).__name__)
        return []
