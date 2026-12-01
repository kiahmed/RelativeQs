"""Daily capture: row builders, health port, schedule windows, retry/skip rules."""
import asyncio
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from app import daily_capture as dc
from app.config import settings

ET = ZoneInfo("America/New_York")
TD = date(2026, 10, 13)  # a Tuesday


def et(h, m, d=TD):
    return datetime(d.year, d.month, d.day, h, m, tzinfo=ET).astimezone(timezone.utc)


BOARD = {
    "status": "ok", "asof": "2026-10-13T09:28:00-04:00", "phase": "premarket",
    "tape": {"nq": 0.004, "es": 0.002, "asia": 0.011, "europe": None,
             "breadth_up": 0.62, "cap_breadth_up": 0.7},
    "open_lean": {"dir": "up", "basis": "asia", "hist_hit": 0.6},
    "movers": [
        {"symbol": "arm", "gap": 0.06, "since_open": None, "dir": "up", "sector": "Semis",
         "weight": 0.3, "vs_tape": "counter_tape", "crowd": "lone", "sustain": "holding"},
        {"symbol": "MU", "gap": float("nan"), "dir": "down", "sector": "Semis"},
    ],
}

PRED = {
    "status": "ok", "target": "QQQ",
    "score": {"status": "ok", "probability_up": 0.62, "verdict": "continue",
              "components": {"leadership": 0.3, "broadening": 0.2, "fragility": 0.1},
              "momentum_30m": {"QQQ": 0.2, "XLK": 0.4, "SMH": 0.9, "XLE": -0.3}},
    "breadth": {"status": "ok", "breadth_state": "broad", "equal_weight_pct": 0.7,
                "cap_weight_pct": 0.65, "divergence": -0.05, "advancers": 70, "decliners": 30},
    "ai_dependency": {"status": "ok", "dependency_now": 0.55, "change": 0.04, "headline": "h",
                      "dependency_trend": [{"date": f"2026-09-{i:02d}", "value": i / 100}
                                           for i in range(1, 21)]},
    "confirmation": {"state": "confirmed", "message": "m"},
    "correlation_regime": {"regime": "coupled"},
    "lead_lag": {"leader": {"symbol": "SMH"}},
}
ROT = {"windows": {"30m": {"regime": "rotating", "subject_return": -0.002,
                           "summary": {"direction": "qqq_out", "text": "t"},
                           "rows": [{"symbol": "XLE", "rel": 0.01, "dvol_surge": 1.5, "tag": "in"}] * 5}}}


def test_mover_rows_shape_and_nan_scrubbed():
    rows = dc.build_mover_rows(BOARD, TD, et(9, 28))
    assert [r["symbol"] for r in rows] == ["ARM", "MU"]
    assert [r["rank"] for r in rows] == [1, 2]
    assert rows[0]["trade_date"] == "2026-10-13" and rows[0]["open_lean_basis"] == "asia"
    assert rows[1]["gap"] is None  # NaN would be invalid JSON


def test_mover_rows_empty_when_board_not_ok():
    assert dc.build_mover_rows({"status": "warming_up"}, TD, et(9, 28)) == []


def test_health_port_matches_dashboard_formula():
    # peers XLK+, SMH+, XLE- -> participation 2/3; raw = .45*.62 + .3*(2/3) + .25*.9
    score, regime = dc.derive_health(PRED)
    assert score == round((0.45 * 0.62 + 0.3 * (2 / 3) + 0.25 * 0.9) * 100)
    assert regime == "Broad Participation"
    assert dc.derive_health({"status": "warming_up"}) == (None, None)


def test_highlights_row():
    row = dc.build_highlights(PRED, ROT, {"price": 612.5}, TD, et(10, 5))
    assert row["strongest_sector"] == "SMH" and row["strongest_sector_mom"] == 0.9
    assert row["fragility_level"] == "Low" and row["direction"] == "bullish"
    assert row["breadth_state"] == "broad" and row["advancers"] == 70
    assert len(row["ai_dependency_2w"]) == dc.AI_TREND_POINTS
    assert row["ai_dependency_2w"][-1]["date"] == "2026-09-20"
    assert len(row["rotation"]["30m"]["top"]) == 3
    assert row["qqq_price"] == 612.5 and row["leader_symbol"] == "SMH"


def test_highlights_warming_up_has_nulls_not_fake_numbers():
    row = dc.build_highlights({"status": "warming_up"}, None, None, TD, et(10, 5))
    assert row["direction"] == "warming up" and row["health_score"] is None
    assert row["fragility_level"] == "Unknown" and row["rotation"] is None


AI_OK = {"status": "ok", "asof": "2026-10-13", "dependency_now": 0.42, "change": 0.03,
         "change_lookback_days": 21, "window_days": 21, "themes": [{"key": "memory"}],
         "windows": [], "headline": "h"}


class FakeMarket:
    def __init__(self, board, ai="default"):
        self.board = board
        self.ai = AI_OK if ai == "default" else ai
        self.ai_calls = []

    async def fetch_premarket_board(self, force=False):
        return self.board

    async def fetch_ai_dependency(self, force=False, fresh_only=False):
        self.ai_calls.append((force, fresh_only))
        return self.ai


@pytest.fixture(autouse=True)
def _supabase(monkeypatch):
    monkeypatch.setattr(settings, "SUPABASE_URL", "https://x.supabase.co")
    monkeypatch.setattr(settings, "SUPABASE_SERVICE_KEY", "k")
    monkeypatch.setattr(settings, "DAILY_CAPTURE_ENABLED", True)


def make(board=BOARD, ok=True, now=None, ai="default", prune_ok=True):
    calls, pruned, written = [], [], []

    async def writer(table, rows, conflict):
        calls.append((table, len(rows), conflict))
        written.extend(rows)
        return (ok, "" if ok else "boom")

    async def pruner(table, before, filters=None):
        pruned.append((table, before, filters))
        return (prune_ok, "" if prune_ok else "nope")

    cap = dc.DailyCapture(FakeMarket(board, ai), writer=writer, pruner=pruner,
                          clock=lambda: now or et(9, 28))
    cap.pruned, cap.written = pruned, written
    return cap, calls


def run_ticks(cap, *args, times=1):
    async def go():
        for _ in range(times):
            await cap.tick(*args)
            while cap._tasks:
                await asyncio.gather(*list(cap._tasks))
    asyncio.run(go())


def test_windows_and_weekend():
    cap, _ = make()
    assert cap.due_jobs(et(9, 27)) == []
    assert cap.due_jobs(et(9, 28)) == ["movers"]
    assert cap.due_jobs(et(9, 42)) == ["movers"]
    assert cap.due_jobs(et(9, 50)) == []
    assert cap.due_jobs(et(10, 5)) == ["highlights"]
    assert cap.due_jobs(et(10, 36)) == []
    assert cap.due_jobs(et(19, 59)) == []
    assert cap.due_jobs(et(20, 0)) == ["eod"]
    assert cap.due_jobs(et(21, 0)) == ["eod"]
    assert cap.due_jobs(et(21, 1)) == []
    assert cap.due_jobs(et(9, 28, date(2026, 10, 17))) == []  # Saturday
    assert cap.due_jobs(et(20, 0, date(2026, 10, 17))) == []  # Saturday


def test_movers_written_once_per_day():
    cap, calls = make()
    run_ticks(cap, PRED, ROT, {}, times=2)  # second cycle: already done
    assert calls == [("overnight_movers_stats", 2, "trade_date,symbol")]


def test_stale_board_is_skipped_not_filed_under_today():
    cap, calls = make(board=dict(BOARD, asof="2026-10-12T09:28:00-04:00"))
    run_ticks(cap, PRED, ROT, {})
    assert calls == [] and cap._state[f"{TD}:movers"] == "skipped"


def test_failed_write_backs_off_instead_of_retrying_every_cycle():
    cap, calls = make(ok=False)
    run_ticks(cap, PRED, ROT, {}, times=2)  # second cycle is inside the 60 s back-off
    assert len(calls) == 1 and f"{TD}:movers" not in cap._state


def test_highlights_waits_for_ready_prediction():
    cap, calls = make(now=et(10, 5))
    run_ticks(cap, {"status": "warming_up"}, None, {})
    assert calls == [] and f"{TD}:highlights" not in cap._state


def test_highlights_saved_when_ready():
    cap, calls = make(now=et(10, 5))
    run_ticks(cap, PRED, ROT, {"price": 1.0})
    assert calls == [("daily_highlights", 1, "trade_date")]


def test_disabled_without_supabase(monkeypatch):
    monkeypatch.setattr(settings, "SUPABASE_URL", "")
    cap, calls = make()
    run_ticks(cap, PRED, ROT, {})
    assert calls == []


# --- retention ---------------------------------------------------------------
def test_movers_pruned_to_retention_after_write(monkeypatch):
    monkeypatch.setattr(settings, "MOVERS_RETENTION_DAYS", 30)
    cap, _ = make()
    run_ticks(cap, PRED, ROT, {})
    assert cap.pruned == [("overnight_movers_stats", date(2026, 9, 13), None)]


def test_highlights_pruned_to_retention_after_write(monkeypatch):
    monkeypatch.setattr(settings, "HIGHLIGHTS_RETENTION_DAYS", 365)
    cap, _ = make(now=et(10, 5))
    run_ticks(cap, PRED, ROT, {"price": 1.0})
    assert cap.pruned == [("daily_highlights", date(2025, 10, 13), None)]


def test_retention_zero_keeps_everything(monkeypatch):
    monkeypatch.setattr(settings, "MOVERS_RETENTION_DAYS", 0)
    cap, _ = make()
    run_ticks(cap, PRED, ROT, {})
    assert cap.pruned == [] and cap._state[f"{TD}:movers"] == "done"


def test_no_prune_when_write_fails():
    cap, _ = make(ok=False)
    run_ticks(cap, PRED, ROT, {})
    assert cap.pruned == []


def test_failed_prune_does_not_fail_the_capture():
    cap, calls = make(prune_ok=False)
    run_ticks(cap, PRED, ROT, {})
    assert calls and cap._state[f"{TD}:movers"] == "done"


# --- end-of-day trends ---------------------------------------------------------
def test_eod_saves_settled_ai_reading_and_prunes_that_metric(monkeypatch):
    monkeypatch.setattr(settings, "AI_TREND_RETENTION_DAYS", 365)
    cap, calls = make(now=et(20, 0))
    run_ticks(cap, PRED, ROT, {}, times=2)  # second cycle: already done
    assert calls == [("daily_trends", 1, "metric,trade_date")]
    row = cap.written[0]
    assert row["metric"] == "ai_dependency" and row["trade_date"] == "2026-10-13"
    assert row["value"] == 0.42 and row["detail"]["change"] == 0.03
    assert row["detail"]["themes"] == [{"key": "memory"}]
    assert cap.market.ai_calls == [(True, True)]   # forced, fresh-only read at 20:00
    assert cap.pruned == [("daily_trends", date(2025, 10, 13), {"metric": "ai_dependency"})]
    assert cap._state[f"{TD}:eod"] == "done"


def test_eod_missing_todays_bar_keeps_trying_inside_the_window():
    # Yahoo late publishing today's bar (or a holiday): never filed under today,
    # and not a final skip while the 20:00-21:00 window is still open
    cap, calls = make(now=et(20, 0), ai=dict(AI_OK, asof="2026-10-12"))
    run_ticks(cap, PRED, ROT, {})
    assert calls == [] and f"{TD}:eod" not in cap._state


def test_eod_missing_todays_bar_is_skipped_at_window_close():
    cap, calls = make(now=et(21, 0), ai=dict(AI_OK, asof="2026-10-12"))
    run_ticks(cap, PRED, ROT, {})
    assert calls == [] and cap._state[f"{TD}:eod"] == "skipped"


def test_eod_provider_down_at_window_close_is_an_error_not_a_skip():
    cap, calls = make(now=et(21, 0), ai=None)
    run_ticks(cap, PRED, ROT, {})
    assert calls == [] and cap._state[f"{TD}:eod"] == "gave_up"


def test_eod_provider_down_retries_instead_of_saving_a_stale_value():
    # (a) fetch_ai_dependency(fresh_only=True) returns None when it could only
    # serve the cached intraday value -> retry, nothing written
    cap, calls = make(now=et(20, 0), ai=None)
    run_ticks(cap, PRED, ROT, {})
    assert calls == [] and f"{TD}:eod" not in cap._state


def test_eod_saved_fallback_is_retried_not_skipped():
    # (b) a saved-readings payload (yesterday's asof) must not end the day as "skip"
    cap, calls = make(now=et(20, 0), ai=dict(AI_OK, asof="2026-10-12", source="saved"))
    run_ticks(cap, PRED, ROT, {})
    assert calls == [] and f"{TD}:eod" not in cap._state


def test_eod_retries_until_the_trend_is_ready():
    cap, calls = make(now=et(20, 0), ai={"status": "warming_up"})
    run_ticks(cap, PRED, ROT, {})
    assert calls == [] and f"{TD}:eod" not in cap._state


def test_eod_writes_every_registered_trend():
    async def other(market, trade_date):
        return 1.5, {"k": "v"}

    cap, calls = make(now=et(20, 0))
    cap.trends = dc.TRENDS + [{"metric": "other", "build": other,
                               "retention": "AI_TREND_RETENTION_DAYS"}]
    run_ticks(cap, PRED, ROT, {})
    assert calls == [("daily_trends", 2, "metric,trade_date")]
    assert {r["metric"] for r in cap.written} == {"ai_dependency", "other"}
    assert {f["metric"] for _, _, f in cap.pruned} == {"ai_dependency", "other"}
