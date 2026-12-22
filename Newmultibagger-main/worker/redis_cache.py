"""
Redis Cache layer for Sovereign workers with in-memory fallback.
"""

from __future__ import annotations

import json
import hashlib
import os
import threading
import time
from collections import OrderedDict
from typing import Any

from core.observability.logger import get_logger

logger = get_logger("sovereign.worker.cache")


class RedisCache:
    """Redis cache with local memory fallback."""

    def __init__(self, redis_url: str | None = None, *, use_redis: bool = True) -> None:
        self.redis_url = redis_url or os.getenv("REDIS_URL", "redis://localhost:6379/0")
        self._client: Any = None
        self._memory_store: OrderedDict[str, tuple[str, float | None]] = OrderedDict()
        self._lock = threading.Lock()
        self._max_entries = max(1, int(os.getenv("SCORE_CACHE_MAX_ENTRIES", "4096")))
        if use_redis:
            self._init_client()

    def _init_client(self) -> None:
        try:
            import redis
            self._client = redis.Redis.from_url(
                self.redis_url, decode_responses=True,
                socket_connect_timeout=2, socket_timeout=2,
            )
            self._client.ping()
        except Exception as e:
            logger.warning("redis.unavailable_using_memory_fallback", error=str(e))
            self._client = None

    def get(self, key: str) -> Any:
        if self._client is not None:
            try:
                val = self._client.get(key)
                if val is not None:
                    return json.loads(val)
                return None
            except Exception as e:
                logger.warning("redis.get_failed", key=key, error=str(e))

        # Memory fallback
        with self._lock:
            if key in self._memory_store:
                val, expiry = self._memory_store[key]
                if expiry is None or time.monotonic() < expiry:
                    self._memory_store.move_to_end(key)
                    return json.loads(val)
                del self._memory_store[key]
        return None

    def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        serialized = json.dumps(value, allow_nan=False, sort_keys=True)
        if self._client is not None:
            try:
                if ttl:
                    self._client.setex(key, ttl, serialized)
                else:
                    self._client.set(key, serialized)
                return
            except Exception as e:
                logger.warning("redis.set_failed", key=key, error=str(e))

        expiry = time.monotonic() + ttl if ttl else None
        with self._lock:
            self._memory_store[key] = (serialized, expiry)
            self._memory_store.move_to_end(key)
            while len(self._memory_store) > self._max_entries:
                self._memory_store.popitem(last=False)

    def delete(self, key: str) -> None:
        if self._client is not None:
            try:
                self._client.delete(key)
            except Exception:
                pass
        with self._lock:
            self._memory_store.pop(key, None)

    @staticmethod
    def _score_key(symbol: str, regime: str, snapshot_id: str, scoring_version: str) -> str:
        from modules.symbol_utils import canonical_symbol

        dimensions = [canonical_symbol(symbol), regime.strip().upper(), snapshot_id, scoring_version]
        digest = hashlib.sha256(json.dumps(dimensions).encode()).hexdigest()
        return f"stock_score:v2:{digest}"

    def get_stock_score(self, symbol: str, *, regime: str, snapshot_id: str, scoring_version: str) -> dict | None:
        return self.get(self._score_key(symbol, regime, snapshot_id, scoring_version))

    def cache_stock_score(self, symbol: str, data: dict, *, regime: str, snapshot_id: str,
                          scoring_version: str, ttl: int = 3600) -> None:
        self.set(self._score_key(symbol, regime, snapshot_id, scoring_version), data, ttl=ttl)

    def get_regime(self) -> dict | None:
        return self.get("market_regime")

    def cache_regime(self, data: dict, ttl: int = 3600) -> None:
        self.set("market_regime", data, ttl=ttl)


cache = RedisCache(use_redis=os.getenv("TASK_BUS_MODE", "asyncio").strip().lower() == "celery")
