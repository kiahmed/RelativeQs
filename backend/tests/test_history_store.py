"""IntradayHistoryStore: the current trading day's 1m bars, in memory only."""
import pandas as pd
import pytest

from app.services.history_store import IntradayHistoryStore, et_dates


def _make_frame(timestamps, data, tz=None):
    idx = pd.to_datetime(timestamps)
    if tz:
        idx = idx.tz_localize(tz)
    return pd.DataFrame(data, index=idx)


@pytest.fixture
def store():
    return IntradayHistoryStore()


@pytest.mark.asyncio
async def test_append_and_roundtrip(store):
    bars = _make_frame(
        ["2026-06-02 09:30", "2026-06-02 09:31", "2026-06-02 09:32"],
        {"QQQ": [512.0, 512.5, 513.0], "SMH": [233.0, 233.4, 233.8]},
    )
    assert await store.append_bars(bars) == 3
    assert store.session_date == "2026-06-02"

    out = await store.get_session_bars()
    assert set(out.columns) == {"QQQ", "SMH"}
    assert len(out) == 3
    assert list(out.index) == sorted(out.index)
    assert out.loc[pd.Timestamp("2026-06-02 09:31"), "QQQ"] == 512.5


@pytest.mark.asyncio
async def test_append_dedup_new_wins(store):
    await store.append_bars(_make_frame(
        ["2026-06-02 09:30", "2026-06-02 09:31"], {"QQQ": [512.0, 512.5]}))
    total = await store.append_bars(_make_frame(
        ["2026-06-02 09:31", "2026-06-02 09:32"], {"QQQ": [999.0, 513.0]}))

    assert total == 3
    out = await store.get_session_bars()
    assert len(out) == 3
    assert out.loc[pd.Timestamp("2026-06-02 09:31"), "QQQ"] == 999.0


@pytest.mark.asyncio
async def test_keeps_pre_market_and_after_hours_of_the_day(store):
    bars = _make_frame(
        ["2026-06-02 04:00", "2026-06-02 09:30", "2026-06-02 16:30", "2026-06-02 19:59"],
        {"QQQ": [510.0, 512.0, 514.0, 515.0]},
    )
    assert await store.append_bars(bars) == 4


@pytest.mark.asyncio
async def test_multi_day_fetch_keeps_only_newest_day(store):
    """A 5-day extended-hours fetch must not pile earlier days into the store."""
    bars = _make_frame(
        ["2026-05-29 15:59", "2026-05-29 19:59", "2026-06-01 04:00", "2026-06-01 04:01"],
        {"QQQ": [500.0, 501.0, 502.0, 503.0]},
    )
    assert await store.append_bars(bars) == 2
    assert store.session_date == "2026-06-01"
    out = await store.get_session_bars()
    assert out.index.min() == pd.Timestamp("2026-06-01 04:00")


@pytest.mark.asyncio
async def test_new_day_replaces_old_day(store):
    await store.append_bars(_make_frame(["2026-06-01 19:59"], {"QQQ": [500.0]}))
    assert await store.append_bars(
        _make_frame(["2026-06-02 04:00", "2026-06-02 04:01"], {"QQQ": [501.0, 502.0]})) == 2
    assert store.session_date == "2026-06-02"
    assert await store.get_session_bars(session_date="2026-06-01") is None


@pytest.mark.asyncio
async def test_stale_fetch_from_an_earlier_day_is_ignored(store):
    await store.append_bars(_make_frame(["2026-06-02 04:00"], {"QQQ": [501.0]}))
    assert await store.append_bars(_make_frame(["2026-06-01 19:59"], {"QQQ": [500.0]})) == 1
    assert store.session_date == "2026-06-02"


@pytest.mark.asyncio
async def test_tz_aware_bars_are_dated_in_eastern_time(store):
    # 00:30 UTC on Jun 3 is 20:30 ET on Jun 2 -> still Jun 2's after-hours.
    bars = _make_frame(["2026-06-02 13:30", "2026-06-03 00:30"], {"QQQ": [512.0, 513.0]},
                       tz="UTC")
    assert await store.append_bars(bars) == 2
    assert store.session_date == "2026-06-02"


def test_et_dates_naive_is_taken_as_eastern():
    idx = pd.to_datetime(["2026-06-02 23:59", "2026-06-03 00:01"])
    assert et_dates(idx) == ["2026-06-02", "2026-06-03"]


@pytest.mark.asyncio
async def test_get_session_bars_empty_is_none(store):
    assert await store.get_session_bars() is None


@pytest.mark.asyncio
async def test_append_empty_frame_noop(store):
    assert await store.append_bars(pd.DataFrame()) == 0
    assert await store.append_bars(None) == 0
    assert await store.get_session_bars() is None


@pytest.mark.asyncio
async def test_clear(store):
    await store.append_bars(_make_frame(
        ["2026-06-02 09:30", "2026-06-02 09:31"], {"QQQ": [512.0, 512.5]}))
    await store.clear()
    assert await store.get_session_bars() is None
    assert store.session_date is None


@pytest.mark.asyncio
async def test_returned_frame_is_a_copy(store):
    await store.append_bars(_make_frame(["2026-06-02 09:30"], {"QQQ": [512.0]}))
    out = await store.get_session_bars()
    out.iloc[0, 0] = -1.0
    assert (await store.get_session_bars()).iloc[0, 0] == 512.0


@pytest.mark.asyncio
async def test_nan_values_kept_as_nan(store):
    bars = _make_frame(
        ["2026-06-02 09:30", "2026-06-02 09:31"],
        {"QQQ": [512.0, 512.5], "TLT": [float("nan"), 95.0]},
    )
    await store.append_bars(bars)
    out = await store.get_session_bars()
    assert pd.isna(out.loc[pd.Timestamp("2026-06-02 09:30"), "TLT"])
    assert out.loc[pd.Timestamp("2026-06-02 09:31"), "TLT"] == 95.0
