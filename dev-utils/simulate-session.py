#!/usr/bin/env python3
"""Standalone incremental session simulation for the QQQ prediction engine.

Runs the SAME pipeline as tests/test_simulation_phase2.py but outside pytest: it
feeds ONE synthetic extended day (default 960 bars = 04:00 pre-market -> 20:00
after-hours) in 30-bar chunks (simulated poll cycles) through the in-memory
IntradayHistoryStore and all the engines, printing a per-chunk table. Like the
live backend, nothing from earlier days is used.

NO network calls. NO Redis. Purely offline / synthetic.

Usage:
    python3 dev-utils/simulate-session.py
    python3 dev-utils/simulate-session.py --bars 960 --chunk 30 --seed 1

Run from the repo root (it adds backend/ to sys.path automatically).
"""
import argparse
import asyncio
import os
import sys

# Make `app` and `tests` importable regardless of CWD.
_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND = os.path.join(os.path.dirname(_HERE), "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

from app.services.history_store import IntradayHistoryStore  # noqa: E402
from app.core.lead_lag import LeadLagEngine  # noqa: E402
from app.core.intraday_score import IntradayScoreEngine  # noqa: E402
from app.core.projection import ProjectionEngine  # noqa: E402
from app.core.attribution import DriverAttributionEngine  # noqa: E402
from app.core.confirmation import ConfirmationGate  # noqa: E402
from app.core.correlation_regime import CorrelationRegimeEngine  # noqa: E402
from app.core.stability import StabilityEngine  # noqa: E402
from app.core.hit_rate import HitRateEngine  # noqa: E402

from tests.test_simulation_phase2 import (  # noqa: E402
    make_broad_rally_session, DAY_START,
)


async def run(args) -> int:
    store = IntradayHistoryStore()

    # One extended day, broad-rally generator (planted SMH leader all day) so the
    # Phase-2 sections demonstrate their "good" states; fed in chunks.
    session = make_broad_rally_session(
        n_bars=args.bars, seed=args.seed, start=DAY_START)

    lead_lag_engine = LeadLagEngine()
    score_engine = IntradayScoreEngine()
    projection_engine = ProjectionEngine()
    attr_engine = DriverAttributionEngine()
    conf_engine = ConfirmationGate()
    corr_engine = CorrelationRegimeEngine()
    stab_engine = StabilityEngine()
    hr_engine = HitRateEngine()

    print(f"Planted (broad rally): leader=SMH lag=3m bars={args.bars} "
          f"chunk={args.chunk} day={DAY_START[:10]} from {DAY_START[11:]} ET")
    header = (f"{'chunk':>5} {'bars':>4} {'status':>10} {'leader':>7} "
              f"{'lag':>3} {'verdict':>10} {'dir':>5} {'cur_price':>10} "
              f"{'proj_price':>11}")
    print(header)
    print("-" * len(header))

    statuses = []
    final = None
    for i, start in enumerate(range(0, args.bars, args.chunk), start=1):
        chunk_df = session.iloc[start:start + args.chunk]
        await store.append_bars(chunk_df)
        bars = await store.get_session_bars()

        lead_lag = lead_lag_engine.compute(bars)
        score = score_engine.compute(bars, lead_lag)
        projection = projection_engine.compute(bars, lead_lag, score)
        statuses.append(lead_lag["status"])

        leader = lead_lag["leader"]["symbol"] if lead_lag["leader"] else None
        lag = lead_lag["leader"]["lag_minutes"] if lead_lag["leader"] else None
        print(f"{i:>5} {lead_lag['bars_used']:>4} {lead_lag['status']:>10} "
              f"{str(leader):>7} {str(lag):>3} {score['verdict']:>10} "
              f"{projection['direction']:>5} "
              f"{projection['current_price']:>10.4f} "
              f"{projection['projected_price']:>11.4f}")

        # ---- the 5 Phase-2 sections, per chunk ------------------------- #
        attribution = attr_engine.compute(bars)
        confirmation = conf_engine.compute(bars, lead_lag, score)
        correlation = corr_engine.compute(bars)
        stability = stab_engine.compute_intraday(bars, lead_lag)
        hit_rate = hr_engine.compute(bars, lead_lag)

        _top = attribution["contributors"][0] if attribution["contributors"] else None
        _top_sym = _top["symbol"] if _top else None
        _top_share = f"{_top['share']:+.2f}" if _top else "n/a"
        print(f"        #1 attribution  : {attribution['status']:>10} "
              f"top={_top_sym} share={_top_share} "
              f"explained={attribution['explained_share']:.2f}")
        print(f"        #3 confirmation : {confirmation['status']:>10} "
              f"state={confirmation['state']} "
              f"part={confirmation['participating_count']}/{confirmation['universe_count']} "
              f"agree={confirmation['leaders_agree']}")
        print(f"        #5 correlation  : {correlation['status']:>10} "
              f"regime={correlation['regime']} "
              f"avg_corr={correlation['avg_pairwise_corr']:.2f} "
              f"reliable={correlation['signals_reliable']}")
        print(f"        #2 stability    : {stability['status']:>10} "
              f"verdict={stability['verdict']} "
              f"windows={stability['sessions_analyzed']} "
              f"persistence={stability['lead_persistence']:.2f} "
              f"median_lag={stability['median_lag']}")
        print(f"        #4 hit_rate     : {hit_rate['status']:>10} "
              f"hit={hit_rate['hit_rate']:.3f} base={hit_rate['baseline']:.3f} "
              f"edge={hit_rate['edge']:+.3f} n={hit_rate['sample_size']} "
              f"H={hit_rate['horizon_minutes']}m({hit_rate['horizon_mode']})")

        final = (lead_lag, score, projection, attribution, confirmation,
                 correlation, stability, hit_rate)

    print("-" * len(header))
    ll, sc, pj, attribution, confirmation, correlation, stability, hit_rate = final
    print(f"transitions : {' -> '.join(statuses)}")
    if ll["leader"]:
        print(f"detected    : leader={ll['leader']['symbol']} "
              f"lag={ll['leader']['lag_minutes']}m corr={ll['leader']['corr']:.3f}")
    print(f"verdict     : {sc['verdict']} "
          f"(score={sc['score']:+.3f}, p_up={sc['probability_up']:.3f})")
    print(f"projection  : {pj['direction']} "
          f"({pj['current_price']:.2f} -> {pj['projected_price']:.2f}, "
          f"band [{pj['band_low']:.2f}, {pj['band_high']:.2f}], "
          f"conf={pj['confidence']:.2f}, basis={pj['basis']})")
    print(f"#1 driver   : {attribution['headline']}")
    print(f"#3 confirm  : {confirmation['message']}")
    print(f"#5 corr     : {correlation['message']}")
    print(f"#2 stability: {stability['message']}")
    print(f"#4 hit-rate : {hit_rate['message']}  "
          f"(auto horizon == planted lead: "
          f"{hit_rate['horizon_minutes'] == (ll['leader']['lag_minutes'] if ll['leader'] else None)})")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--bars", type=int, default=960)
    p.add_argument("--chunk", type=int, default=30)
    p.add_argument("--seed", type=int, default=1)
    args = p.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
