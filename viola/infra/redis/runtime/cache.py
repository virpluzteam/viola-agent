"""TTL cache. Fail-open is the caller's job."""

from __future__ import annotations

from viola.infra.redis.runtime.keys import redis_key


class Cache:
    def __init__(self, redis, *, prefix: str, svc: str) -> None:
        self._redis = redis
        self._prefix = prefix
        self._svc = svc

    def _key(self, name: str) -> str:
        return redis_key(self._prefix, self._svc, "cache", name)

    async def get(self, name: str) -> str | None:
        return await self._redis.get(self._key(name))

    async def set(self, name: str, value: str, *, ttl_s: int) -> None:
        await self._redis.set(self._key(name), value, ex=int(ttl_s))

    async def delete(self, name: str) -> None:
        await self._redis.delete(self._key(name))
