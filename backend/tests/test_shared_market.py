"""One MarketDataService per process, and single-flight on-demand computes."""
import asyncio

from app import api


def test_poll_loop_and_routes_share_one_market_service():
    import backend.main as main
    assert main.market is api.market
    assert main.daily_capture.market is api.market


def test_on_demand_compute_is_single_flight_and_cached(monkeypatch):
    calls = []

    async def slow_compute():
        calls.append(1)
        await asyncio.sleep(0.05)
        return {"status": "ok", "n": len(calls)}

    async def go():
        return await asyncio.gather(*[
            api._cached_or_compute("prediction:latest", slow_compute, "Prediction")
            for _ in range(5)])

    results = asyncio.run(go())
    assert calls == [1]                          # computed once, not five times
    assert all(r == {"status": "ok", "n": 1} for r in results)


def test_cached_payload_is_served_without_computing():
    async def go():
        await api.cache.set("rotation:latest", {"session": "live"}, expire=60)

        async def never():
            raise AssertionError("must not compute when the loop's payload is cached")
        return await api._cached_or_compute("rotation:latest", never, "Rotation")

    assert asyncio.run(go()) == {"session": "live"}
