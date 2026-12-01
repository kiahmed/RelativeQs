"""Tests for MarketDataService.fetch_prediction — fully offline.

Synthetic 1m bars are monkeypatched in via _fetch_history_from_provider so no
network call (yfinance, adapters) is ever made. Asserts the prediction payload
matches the design contract (doc/rebuild-design.md section 7).
"""
import pytest

from app.config import settings
from app.services.market_data import MarketDataService

try:
    from synthetic import make_synthetic_session
except ImportError:
    from _synthetic_fallback import make_synthetic_session


@pytest.fixture
def market(monkeypatch):
    svc = MarketDataService(mode="yahoo")

    # Patch the provider fetch so NOTHING hits the network. Return a planted
    # 240-bar session restricted to the configured universe columns.
    async def _fake_fetch(self, symbols, period="7d", interval="1m"):
        bars = make_synthetic_session(n_bars=240, symbols=list(symbols))
        cols = [s for s in symbols if s in bars.columns]
        return bars[cols]

    monkeypatch.setattr(
        MarketDataService, "_fetch_history_from_provider", _fake_fetch
    )

    # Breadth fetches a different symbol set (the ~100 constituents) over its own
    # network path; stub it so the prediction tests stay fully offline. The engine
    # and the real fetch are covered in test_breadth.py.
    async def _fake_breadth(self):
        return {
            "status": "ok", "target": "QQQ", "constituents_total": 100,
            "measured": 100, "advancers": 62, "decliners": 36, "unchanged": 2,
            "equal_weight_pct": 0.62, "cap_weight_pct": 0.71, "breadth_state": "broad",
            "divergence": 0.09, "message": "62/100 advancing.",
        }

    monkeypatch.setattr(MarketDataService, "fetch_breadth", _fake_breadth)
    return svc


def _assert_payload_shape(pred):
    # top-level
    for key in ("timestamp", "status", "bars_used", "universe", "target",
                "lead_lag", "score", "projection"):
        assert key in pred, f"missing top-level key {key}"
    assert isinstance(pred["timestamp"], int)
    assert pred["status"] in ("ok", "warming_up", "no_data")
    assert isinstance(pred["bars_used"], int)
    assert pred["universe"] == list(settings.ETF_UNIVERSE)
    assert pred["target"] == settings.PREDICTION_TARGET

    # lead_lag
    ll = pred["lead_lag"]
    for key in ("status", "bars_used", "target", "entries", "leader",
                "confirmers", "diverging"):
        assert key in ll, f"missing lead_lag key {key}"
    assert isinstance(ll["entries"], list)
    assert isinstance(ll["confirmers"], list)
    assert isinstance(ll["diverging"], list)

    # score
    sc = pred["score"]
    for key in ("status", "verdict", "score", "probability_up",
                "components", "momentum_30m"):
        assert key in sc, f"missing score key {key}"
    assert sc["verdict"] in ("continue", "stall", "fragile", "warming_up")
    for comp in ("leadership", "broadening", "fragility"):
        assert comp in sc["components"]

    # projection
    pj = pred["projection"]
    for key in ("status", "horizon_minutes", "current_price", "expected_return",
                "projected_price", "band_low", "band_high", "confidence",
                "direction", "basis"):
        assert key in pj, f"missing projection key {key}"
    assert pj["direction"] in ("up", "down", "flat")

    # breadth
    br = pred["breadth"]
    for key in ("status", "target", "constituents_total", "measured", "advancers",
                "decliners", "equal_weight_pct", "cap_weight_pct", "breadth_state",
                "divergence", "message"):
        assert key in br, f"missing breadth key {key}"


@pytest.mark.asyncio
async def test_fetch_prediction_shape_no_store(market):
    pred = await market.fetch_prediction()
    _assert_payload_shape(pred)
    # 240 synthetic bars >> LEAD_LAG_MIN_BARS, so the engine emits a verdict.
    assert pred["status"] == "ok"
    assert pred["bars_used"] == 240


@pytest.mark.asyncio
async def test_fetch_prediction_detects_planted_leader(market):
    pred = await market.fetch_prediction()
    leader = pred["lead_lag"]["leader"]
    assert leader is not None
    # synthetic.make_synthetic_session plants SMH leading QQQ by 3 minutes.
    assert leader["symbol"] == "SMH"
    assert abs(leader["lag_minutes"] - 3) <= 1
    assert leader["corr"] > 0.5
    # verdict should be real, not warming_up
    assert pred["score"]["verdict"] != "warming_up"


@pytest.mark.asyncio
async def test_fetch_prediction_with_history_store(market):
    from app.services.history_store import IntradayHistoryStore

    store = IntradayHistoryStore()

    pred = await market.fetch_prediction(history_store=store)
    _assert_payload_shape(pred)
    assert pred["status"] == "ok"

    # The store now holds the session's bars (in memory).
    stored = await store.get_session_bars()
    assert stored is not None
    assert len(stored) > 0


def _assert_phase2_shape(pred):
    """The 5 Phase-2 sections and their contract keys (design section 8)."""
    for key in ("attribution", "confirmation", "correlation_regime",
                "stability", "hit_rate"):
        assert key in pred, f"missing phase-2 key {key}"

    attr = pred["attribution"]
    for key in ("status", "target", "window_minutes", "target_return",
                "contributors", "explained_share", "residual_share", "headline"):
        assert key in attr, f"missing attribution key {key}"
    assert isinstance(attr["contributors"], list)

    conf = pred["confirmation"]
    for key in ("status", "state", "target_direction", "participation",
                "participating_count", "universe_count", "leaders_agree",
                "fragility", "message"):
        assert key in conf, f"missing confirmation key {key}"
    assert conf["state"] in ("confirmed", "unconfirmed", "fragile")

    cr = pred["correlation_regime"]
    for key in ("status", "regime", "avg_pairwise_corr", "dispersion",
                "signals_reliable", "message"):
        assert key in cr, f"missing correlation_regime key {key}"
    assert cr["regime"] in ("coupled", "transitional", "fragmented")

    st = pred["stability"]
    for key in ("status", "leader", "sessions_analyzed", "lead_persistence",
                "intraday_consistency", "median_lag", "tradeable", "verdict",
                "message"):
        assert key in st, f"missing stability key {key}"
    assert st["verdict"] in ("tradeable", "unstable", "gathering", "no_leader")

    hr = pred["hit_rate"]
    for key in ("status", "leader", "horizon_minutes", "horizon_mode",
                "sample_size", "sessions", "hit_rate", "baseline", "edge",
                "by_horizon", "message"):
        assert key in hr, f"missing hit_rate key {key}"
    assert isinstance(hr["by_horizon"], dict)


@pytest.mark.asyncio
async def test_fetch_prediction_includes_phase2_sections(market):
    """Without a history store the 5 sections are still present and populated:
    stability and hit-rate run on the fetched day's bars alone."""
    pred = await market.fetch_prediction()
    _assert_payload_shape(pred)
    _assert_phase2_shape(pred)
    # 240 bars = 2 two-hour windows with the planted SMH leader
    assert pred["stability"]["status"] == "ok"
    assert pred["stability"]["leader"] == "SMH"
    assert pred["hit_rate"]["status"] in ("ok", "gathering", "no_leader")


@pytest.mark.asyncio
async def test_fetch_prediction_phase2_reaches_ok_within_one_day(market, monkeypatch):
    """One full extended day (04:00 pre-market -> 20:00 after-hours, the same
    planted SMH leader throughout) is enough for stability and hit_rate to reach
    'ok': both are measured within the day, no past sessions needed. NO network."""
    from app.services.history_store import IntradayHistoryStore

    day = make_synthetic_session(n_bars=960, symbols=list(settings.ETF_UNIVERSE),
                                 seed=7, start="2026-06-02 04:00")

    async def _full_day(self, symbols, period="7d", interval="1m"):
        return day[[s for s in symbols if s in day.columns]]

    monkeypatch.setattr(MarketDataService, "_fetch_history_from_provider", _full_day)
    store = IntradayHistoryStore()

    pred = await market.fetch_prediction(history_store=store)
    _assert_payload_shape(pred)
    _assert_phase2_shape(pred)
    assert pred["bars_used"] == 960

    # 8 two-hour windows, persistent leader -> stability reaches ok.
    assert pred["stability"]["status"] == "ok"
    assert pred["stability"]["sessions_analyzed"] >= settings.STABILITY_MIN_SESSIONS
    assert pred["stability"]["leader"] == "SMH"
    assert "window" in pred["stability"]["message"] or pred["stability"]["verdict"] == "unstable"

    # A full day of samples -> hit_rate reaches ok.
    assert pred["hit_rate"]["status"] == "ok"
    assert pred["hit_rate"]["leader"] == "SMH"
    assert pred["hit_rate"]["sample_size"] >= settings.HITRATE_MIN_SAMPLE
    # auto horizon equals the measured lead (SMH @ ~3min).
    assert pred["hit_rate"]["horizon_mode"] == "auto"
    assert pred["hit_rate"]["horizon_minutes"] == pred["lead_lag"]["leader"]["lag_minutes"]


@pytest.mark.asyncio
async def test_fetch_prediction_no_data(market, monkeypatch):
    async def _empty(self, symbols, period="7d", interval="1m"):
        return None

    monkeypatch.setattr(MarketDataService, "_fetch_history_from_provider", _empty)
    pred = await market.fetch_prediction()
    _assert_payload_shape(pred)
    assert pred["status"] == "no_data"
    assert pred["bars_used"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("use_store", [True, False])
async def test_multi_day_fetch_is_cut_to_the_newest_day(market, monkeypatch, use_store):
    """Overnight / weekends the fetch spans several days (period=5d). The engines
    must only ever see the newest ET day — never earlier sessions."""
    import pandas as pd
    from app.services.history_store import IntradayHistoryStore

    frames = [
        make_synthetic_session(n_bars=n, symbols=list(settings.ETF_UNIVERSE),
                               seed=i, start=f"{d} 04:00")
        for i, (d, n) in enumerate((("2026-05-28", 300), ("2026-05-29", 300),
                                    ("2026-06-01", 180)))
    ]
    multi = pd.concat(frames).sort_index()

    async def _multi(self, symbols, period="7d", interval="1m"):
        return multi[[s for s in symbols if s in multi.columns]]

    monkeypatch.setattr(MarketDataService, "_fetch_history_from_provider", _multi)
    store = IntradayHistoryStore() if use_store else None

    pred = await market.fetch_prediction(history_store=store)
    assert pred["bars_used"] == 180
    if store is not None:
        assert store.session_date == "2026-06-01"
        assert len(await store.get_session_bars()) == 180
