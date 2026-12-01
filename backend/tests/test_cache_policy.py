"""MemoryCache: a process-wide, in-memory TTL cache (no external store)."""
import asyncio

import numpy as np

from app.services import cache as cache_mod
from app.services.cache import MemoryCache


def run(coro):
    return asyncio.run(coro)


def test_set_then_get():
    async def go():
        c = MemoryCache()
        for k in ("snapshot:latest", "prediction:latest", "history:yahoo:1m:x"):
            await c.set(k, {"a": 1}, expire=60)
            assert await c.get(k) == {"a": 1}
        assert await c.get("never-set") is None
    run(go())


def test_shared_between_instances():
    async def go():
        await MemoryCache().set("prediction:latest", {"x": 2}, expire=60)   # the poll loop
        return await MemoryCache().get("prediction:latest")                 # the API
    assert run(go()) == {"x": 2}


def test_get_returns_a_fresh_copy():
    async def go():
        c = MemoryCache()
        await c.set("snapshot:latest", {"a": [1]}, expire=60)
        first = await c.get("snapshot:latest"); first["a"].append(2)
        return await c.get("snapshot:latest")
    assert run(go()) == {"a": [1]}


def test_expired_entry_is_a_miss(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(cache_mod.time, "monotonic", lambda: now[0])

    async def go():
        c = MemoryCache()
        await c.set("snapshot:latest", {"a": 1}, expire=90)
        now[0] += 89
        assert await c.get("snapshot:latest") == {"a": 1}
        now[0] += 2
        assert await c.get("snapshot:latest") is None
        assert "snapshot:latest" not in MemoryCache._local
    run(go())


def test_numpy_values_serialize():
    async def go():
        c = MemoryCache()
        await c.set("k", {"f": np.float64(1.5), "i": np.int64(3)}, expire=60)
        return await c.get("k")
    assert run(go()) == {"f": 1.5, "i": 3}


def test_unserializable_value_does_not_raise():
    class Bad:
        def __str__(self):
            raise RuntimeError("no")

    async def go():
        c = MemoryCache()
        await c.set("k", {"x": Bad()}, expire=60)   # logged, not raised
        return await c.get("k")
    assert run(go()) is None
