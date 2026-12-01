"""The current trading day's 1-minute bars, held in memory.

The intraday engines (lead/lag, score, projection, attribution, stability,
hit-rate, decoupling) read ONE trading day: pre-market from 04:00 ET, the
regular session, and after-hours to 20:00 ET. No intraday bars are carried
from one day to the next. The only cross-day reads (the AI-dependency index and
the daily lead/lag frame) come from daily bars fetched from the provider. Their
once-a-day snapshots are saved to Supabase by ``app.daily_capture``.

"The day" is the ET date of the newest bar seen, not the wall-clock date. So
overnight and over a weekend the store keeps the last session (including its
after-hours) until the next pre-market prints its first bar, which starts a new
day and drops the old one.

Storage is process memory. The backend is a single always-on process, and after
a restart the next intraday fetch (which covers the whole day) rebuilds it.
Nothing is written to Redis.
"""

import logging
from typing import List, Optional
from zoneinfo import ZoneInfo

import pandas as pd

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")


def et_dates(index: pd.Index) -> List[str]:
    """ET calendar date (YYYY-MM-DD) of each timestamp. A tz-aware index is
    converted to ET. A naive index is taken to already be exchange-local (ET),
    which is what the providers that return naive stamps (TwelveData,
    AlphaVantage) give."""
    idx = pd.DatetimeIndex(index)
    if idx.tz is not None:
        idx = idx.tz_convert(ET)
    return [ts.strftime("%Y-%m-%d") for ts in idx]


class IntradayHistoryStore:
    """Accumulates 1m close bars across poll cycles for the current trading day,
    so the engines see the whole day even when a fetch returns only recent bars.
    """

    def __init__(self):
        self._day: Optional[str] = None
        self._frame: Optional[pd.DataFrame] = None

    @property
    def session_date(self) -> Optional[str]:
        """ET date of the day being held, or None before the first bar."""
        return self._day

    async def append_bars(self, bars: Optional[pd.DataFrame]) -> int:
        """Merge new bars into the day. Only bars from the newest ET date in
        ``bars`` are kept. A newer date replaces the stored day, an older one is
        ignored, and on a timestamp collision the new bar wins. Returns the
        number of bars now held."""
        if bars is None or getattr(bars, "empty", True):
            return self._count()
        try:
            frame = bars.sort_index()
            labels = et_dates(frame.index)
        except Exception as exc:
            logger.warning("[HISTORY] could not read bar timestamps: %s", exc)
            return self._count()

        newest = max(labels)
        if self._day is not None and newest < self._day:
            return self._count()  # stale fetch from an earlier day

        day_rows = frame.loc[[label == newest for label in labels]]
        if self._day != newest or self._frame is None:
            if self._day is not None:
                logger.info("[HISTORY] new trading day %s (dropping %s)", newest, self._day)
            self._day = newest
            self._frame = day_rows.copy()
        else:
            merged = pd.concat([self._frame, day_rows])
            self._frame = merged[~merged.index.duplicated(keep="last")].sort_index()
        return self._count()

    async def get_session_bars(self, session_date: str = None) -> Optional[pd.DataFrame]:
        """The day's bars (DatetimeIndex ascending, columns = symbols), or None.
        ``session_date``, if given, must match the day held."""
        if self._frame is None or self._frame.empty:
            return None
        if session_date is not None and session_date != self._day:
            return None
        return self._frame.copy()

    async def clear(self) -> None:
        self._day = None
        self._frame = None

    def _count(self) -> int:
        return 0 if self._frame is None else len(self._frame)
