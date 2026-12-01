"""AI-dependency daily fetch: the 2y history is pulled once per ET day, only
today's bar intraday; saved end-of-day readings are the fallback when the
provider is down. Offline: the Yahoo download is monkeypatched."""
import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from app.core.ai_dependency import AIDependencyEngine
from app.services import trend_store
from app.services.market_data import MarketDataService

ET = ZoneInfo("America/New_York")


def _today():
    return datetime.now(ET).date()


def _closes(symbols, n_days=480, seed=0):
    """Daily closes whose last row is TODAY (ET), so the split is exercised."""
    today = pd.Timestamp(_today())
    past = pd.bdate_range(end=today - timedelta(days=1), periods=n_days - 1)
    idx = past.append(pd.DatetimeIndex([today]))
    rng = np.random.default_rng(seed)
    data = {s: 100 * np.exp(np.cumsum(rng.normal(0, 0.01, len(idx)))) for s in symbols}
    return pd.DataFrame(data, index=idx)


@pytest.fixture
def market(monkeypatch):
    svc = MarketDataService(mode="yahoo")
    symbols = AIDependencyEngine().all_symbols()
    frame = _closes(symbols)
    svc.calls = []

    def fake_download(self, syms, period="7d", interval="1m", prepost=None):
        self.calls.append((period, interval))
        if getattr(self, "fail", False):
            raise RuntimeError("yahoo down")
        return frame if period != "5d" else frame.tail(5)

    monkeypatch.setattr(MarketDataService, "_download_intraday_history", fake_download)
    return svc


def test_history_once_per_day_then_only_todays_bar(market):
    first = asyncio.run(market.fetch_ai_dependency(force=True))
    second = asyncio.run(market.fetch_ai_dependency(force=True))
    assert first["status"] == "ok" and first["asof"] == _today().isoformat()
    assert second["asof"] == _today().isoformat()
    assert market.calls == [("2y", "1d"), ("5d", "1d")]
    # the stored history stops before today; today comes from the small pull
    assert market._ai_hist.index.max() < pd.Timestamp(_today())


def test_new_et_day_pulls_full_history_again(market):
    asyncio.run(market.fetch_ai_dependency(force=True))
    market._ai_hist_day = "2000-01-01"          # pretend the date rolled over
    asyncio.run(market.fetch_ai_dependency(force=True))
    assert market.calls == [("2y", "1d"), ("2y", "1d")]


def test_cached_value_served_when_provider_fails(market, monkeypatch):
    good = asyncio.run(market.fetch_ai_dependency(force=True))
    market.fail = True

    async def boom(*a, **k):
        raise AssertionError("saved readings must not be read while a cache exists")
    monkeypatch.setattr(trend_store, "load_trend", boom)
    assert asyncio.run(market.fetch_ai_dependency(force=True)) is good


def test_saved_readings_served_when_provider_down_and_no_cache(market, monkeypatch):
    market.fail = True

    async def saved(metric, since=None):
        assert metric == "ai_dependency"
        return [{"trade_date": "2026-11-26", "value": 0.4, "detail": {}},
                {"trade_date": "2026-11-27", "value": None, "detail": None},
                {"trade_date": "2026-11-30", "value": 0.45,
                 "detail": {"change": 0.05, "headline": "h", "themes": [{"key": "power"}]}}]
    monkeypatch.setattr(trend_store, "load_trend", saved)

    out = asyncio.run(market.fetch_ai_dependency(force=True))
    assert out["status"] == "ok" and out["source"] == "saved"
    assert out["dependency_now"] == 0.45 and out["asof"] == "2026-11-30"
    assert [p["date"] for p in out["dependency_trend"]] == ["2026-11-26", "2026-11-30"]
    assert out["change"] == 0.05 and out["themes"] == [{"key": "power"}]


def test_warming_up_when_provider_down_and_nothing_saved(market, monkeypatch):
    market.fail = True

    async def none(metric, since=None):
        return []
    monkeypatch.setattr(trend_store, "load_trend", none)
    assert asyncio.run(market.fetch_ai_dependency(force=True))["status"] == "warming_up"
