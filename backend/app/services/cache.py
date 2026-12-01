"""
In-process TTL cache.

The backend is ONE process (the poll loop and the API share it), so the latest
snapshot / score / prediction / rotation payloads and the price cache live in
memory. There is no external store. The intraday bar history is not a cache key
at all: ``IntradayHistoryStore`` holds the current trading day in memory.

Values are stored as JSON text, so every ``get`` returns a fresh copy that
callers may mutate freely. The store is process-wide: every ``MemoryCache()``
instance (the API, the poll loop, the market-data service) shares it.
"""

import json
import logging
import time
from typing import Dict, Tuple

logger = logging.getLogger(__name__)

# Keys the background poll loop writes the freshest payloads to and that the
# API reads back, so requests are served from memory without refetching.
SNAPSHOT_KEY = "snapshot:latest"
QQQ_SCORE_KEY = "qqq_score:latest"
PREDICTION_KEY = "prediction:latest"
ROTATION_KEY = "rotation:latest"


def _json_encoder(obj):
    try:
        if hasattr(obj, "item"):
            return obj.item()
    except Exception:
        pass
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="ignore")
    return str(obj)


class MemoryCache:
    _local: Dict[str, Tuple[float, str]] = {}   # key -> (expires_at monotonic, json)

    @staticmethod
    def _decode(v):
        try:
            return json.loads(v)
        except Exception:
            return v

    async def get(self, key: str):
        entry = self._local.get(key)
        if entry is None:
            return None
        if entry[0] <= time.monotonic():
            self._local.pop(key, None)
            return None
        return self._decode(entry[1])

    async def set(self, key: str, value, expire: int = 60):
        # best-effort: a value that can't be serialized must never turn a
        # working request into a 500.
        try:
            val = json.dumps(value, default=_json_encoder)
        except Exception as exc:
            logger.warning("[CACHE] set failed for key %s: %s", key, exc.__class__.__name__)
            return
        self._local[key] = (time.monotonic() + max(float(expire), 1.0), val)
