"""Fixed-window limiter: INCR + EXPIRE on first hit."""

from __future__ import annotations

from viola.infra.redis.runtime.keys import redis_key


class RateLimiter:
    def __init__(self, redis, *, prefix: str, svc: str) -> None:
        self._redis = redis
        self._prefix = prefix
        self._svc = svc

    def _key(self, name: str) -> str:
        return redis_key(self._prefix, self._svc, "rl", name)

    async def hit(self, name: str, *, max_hits: int, window_s: float) -> bool:
        """Return True when the request is allowed."""
        key = self._key(name)
        count = int(await self._redis.incr(key))
        if count == 1:
            await self._redis.expire(key, int(window_s))
        return count <= max_hits
