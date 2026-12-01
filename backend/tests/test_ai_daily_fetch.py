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
        if period == "5d":
            return getattr(self, "recent", None) if hasattr(self, "recent") else frame.tail(5)
        return frame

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


def test_saved_lookup_is_throttled_while_provider_down(market, monkeypatch):
    market.fail = True
    looked = []

    async def none(metric, since=None):
        looked.append(metric)
        return []
    monkeypatch.setattr(trend_store, "load_trend", none)
    for _ in range(3):                                  # three poll cycles
        asyncio.run(market.fetch_ai_dependency(force=True))
    assert looked == ["ai_dependency"]


# --- fresh_only (the 20:00 ET end-of-day save) ---------------------------------
def test_fresh_only_returns_a_fresh_complete_compute(market):
    out = asyncio.run(market.fetch_ai_dependency(force=True, fresh_only=True))
    assert out["status"] == "ok" and out["asof"] == _today().isoformat()


def test_fresh_only_is_none_when_only_the_cache_is_available(market):
    asyncio.run(market.fetch_ai_dependency(force=True))   # intraday value cached
    market.fail = True
    assert asyncio.run(market.fetch_ai_dependency(force=True, fresh_only=True)) is None
    assert market.cached_ai_dependency()["status"] == "ok"  # normal callers still served


def test_fresh_only_is_none_when_only_saved_readings_exist(market, monkeypatch):
    market.fail = True

    async def saved(metric, since=None):
        return [{"trade_date": "2026-11-27", "value": 0.4, "detail": {}}]
    monkeypatch.setattr(trend_store, "load_trend", saved)
    assert asyncio.run(market.fetch_ai_dependency(force=True, fresh_only=True)) is None
    assert market.cached_ai_dependency()["source"] == "saved"


def test_history_pull_missing_the_target_is_not_kept(market, monkeypatch):
    # seen live: a concurrent pull came back without QQQ; it must not become
    # the day's cached history
    good = _closes(AIDependencyEngine().all_symbols())
    bad = good.drop(columns=["QQQ"])
    frames = [bad, good]

    def flaky(self, syms, period="7d", interval="1m", prepost=None):
        self.calls.append((period, interval))
        return frames.pop(0) if period != "5d" else good.tail(5)
    monkeypatch.setattr(MarketDataService, "_download_intraday_history", flaky)

    first = asyncio.run(market.fetch_ai_dependency(force=True))
    assert first["status"] == "warming_up" and market._ai_hist is None
    second = asyncio.run(market.fetch_ai_dependency(force=True))
    assert second["status"] == "ok"
    assert market.calls == [("2y", "1d"), ("2y", "1d")]   # retried the full pull


def test_history_pull_missing_a_basket_member_is_not_kept(market, monkeypatch):
    # reviewer repro: a non-target member (AIPO) dropped from the 2y pull while
    # the 5d pull is complete must not be cached or saved at 20:00
    good = _closes(AIDependencyEngine().all_symbols())
    bad = good.drop(columns=["AIPO"])

    def dropped(self, syms, period="7d", interval="1m", prepost=None):
        self.calls.append((period, interval))
        return bad if period != "5d" else good.tail(5)
    monkeypatch.setattr(MarketDataService, "_download_intraday_history", dropped)

    assert asyncio.run(market.fetch_ai_dependency(force=True, fresh_only=True)) is None
    assert market._ai_hist is None


def test_failed_pulls_back_off_for_the_poll_but_not_for_the_eod_save(market, monkeypatch):
    from app.services import market_data as md
    clock = [1000.0]
    monkeypatch.setattr(md.time, "monotonic", lambda: clock[0])
    market.fail = True

    async def none(metric, since=None):
        return []
    monkeypatch.setattr(trend_store, "load_trend", none)

    asyncio.run(market.fetch_ai_dependency())            # fails -> back off 300 s
    clock[0] += 30
    asyncio.run(market.fetch_ai_dependency())            # poll inside back-off: no pull
    assert len(market.calls) == 1
    asyncio.run(market.fetch_ai_dependency(force=True, fresh_only=True))  # EOD ignores it
    assert len(market.calls) == 2
    clock[0] += 300                                        # 2nd fail backed off 600 s
    asyncio.run(market.fetch_ai_dependency())
    assert len(market.calls) == 2
    clock[0] += 301
    market.fail = False
    out = asyncio.run(market.fetch_ai_dependency())       # back-off over: pull, success
    assert len(market.calls) == 3 and out["status"] == "ok"
    assert market._ai_fails == 0 and market._ai_retry_after == 0.0


def test_member_missing_every_pull_is_dropped_after_tolerance(market, monkeypatch):
    # a thin ETF with no close on the last day must not stall the index forever
    from app.services.market_data import AI_LOST_MEMBER_TOLERANCE
    good = _closes(AIDependencyEngine().all_symbols())
    thin = good.copy()
    thin.iloc[-2, thin.columns.get_loc("AIPO")] = np.nan   # no close on the last history day

    def no_aipo(self, syms, period="7d", interval="1m", prepost=None):
        self.calls.append((period, interval))
        return thin if period != "5d" else thin.tail(5)
    monkeypatch.setattr(MarketDataService, "_download_intraday_history", no_aipo)

    for _ in range(AI_LOST_MEMBER_TOLERANCE - 1):
        assert asyncio.run(market.fetch_ai_dependency(force=True))["status"] == "warming_up"
    out = asyncio.run(market.fetch_ai_dependency(force=True))
    assert out["status"] == "ok" and "AIPO" not in market._ai_hist.columns
    assert market._ai_hist_degraded is True
    assert out["dropped_members"] == ["AIPO"]          # surfaced, not hidden
    # computed for the dashboard, but never filed at the end-of-day save
    assert asyncio.run(market.fetch_ai_dependency(force=True, fresh_only=True)) is None


def test_target_missing_is_never_tolerated(market, monkeypatch):
    from app.services.market_data import AI_LOST_MEMBER_TOLERANCE
    good = _closes(AIDependencyEngine().all_symbols())
    no_qqq = good.copy()
    no_qqq.iloc[-2, no_qqq.columns.get_loc("QQQ")] = np.nan

    def gap(self, syms, period="7d", interval="1m", prepost=None):
        self.calls.append((period, interval))
        return no_qqq if period != "5d" else no_qqq.tail(5)
    monkeypatch.setattr(MarketDataService, "_download_intraday_history", gap)
    for _ in range(AI_LOST_MEMBER_TOLERANCE + 2):
        asyncio.run(market.fetch_ai_dependency(force=True))
    assert market._ai_hist is None


def test_young_member_with_short_history_is_accepted(market, monkeypatch):
    # a recently listed member: NaN early on, but it closed on the last day
    good = _closes(AIDependencyEngine().all_symbols())
    young = good.copy()
    young.iloc[:300, young.columns.get_loc("AIPO")] = np.nan

    def short(self, syms, period="7d", interval="1m", prepost=None):
        self.calls.append((period, interval))
        return young if period != "5d" else young.tail(5)
    monkeypatch.setattr(MarketDataService, "_download_intraday_history", short)

    out = asyncio.run(market.fetch_ai_dependency(force=True, fresh_only=True))
    assert out is not None and out["status"] == "ok" and market._ai_hist is not None


def test_degraded_compute_never_replaces_a_good_value(market, monkeypatch):
    good = asyncio.run(market.fetch_ai_dependency(force=True))
    from app.core import ai_dependency as aid
    monkeypatch.setattr(aid.AIDependencyEngine, "compute",
                        lambda self, closes: self._empty("warming_up"))
    assert asyncio.run(market.fetch_ai_dependency(force=True)) is good
    assert asyncio.run(market.fetch_ai_dependency(force=True, fresh_only=True)) is None


def test_incomplete_today_bar_is_dropped_not_read_as_a_flat_move(market):
    asyncio.run(market.fetch_ai_dependency(force=True))   # history pulled
    recent = market._ai_hist.tail(4)
    today_row = pd.DataFrame([market._ai_hist.iloc[-1] * 1.01],
                             index=pd.DatetimeIndex([pd.Timestamp(_today())]))
    today_row.iloc[0, 0] = np.nan                          # one symbol missing today
    market.recent = pd.concat([recent, today_row])
    out = asyncio.run(market.fetch_ai_dependency(force=True))
    assert out["asof"] < _today().isoformat()              # today excluded
    assert asyncio.run(market.fetch_ai_dependency(force=True, fresh_only=True)) is None
