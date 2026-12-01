"""Distributed lock: SET NX PX + Lua compare-and-del. Owner token required to release."""

from __future__ import annotations

import uuid

from viola.infra.redis.runtime.keys import redis_key

_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


class DistLock:
    def __init__(self, redis, *, prefix: str, svc: str) -> None:
        self._redis = redis
        self._prefix = prefix
        self._svc = svc

    def _key(self, name: str) -> str:
        return redis_key(self._prefix, self._svc, "lock", name)

    async def acquire(self, name: str, *, ttl_s: int) -> str | None:
        token = uuid.uuid4().hex
        ok = await self._redis.set(self._key(name), token, nx=True, px=int(ttl_s * 1000))
        return token if ok else None

    async def release(self, name: str, token: str) -> bool:
        key = self._key(name)
        try:
            result = await self._redis.eval(_RELEASE, 1, key, token)
            return bool(int(result or 0))
        except Exception:
            current = await self._redis.get(key)
            if current != token:
                return False
            await self._redis.delete(key)
            return True
