"""JWT-backed refresh sessions. Identity owns `{prefix}:id:sess:*` keys."""

from __future__ import annotations

from typing import Any

from viola.infra.redis.runtime.keys import redis_key

_ROTATE_JTI = """
if redis.call('EXISTS', KEYS[1]) == 0 then
  return 0
end
local current = redis.call('HGET', KEYS[1], 'jti')
if current ~= ARGV[1] then
  return 0
end
redis.call('HSET', KEYS[1], 'jti', ARGV[2])
return 1
"""

REFRESH_TTL_SECONDS = 7 * 24 * 60 * 60


class SessionStore:
    def __init__(self, redis, *, prefix: str, svc: str = "id") -> None:
        self._redis = redis
        self._prefix = prefix
        self._svc = svc

    def _sess(self, sid: str) -> str:
        return redis_key(self._prefix, self._svc, "sess", sid)

    def _user(self, user_id: str) -> str:
        return redis_key(self._prefix, self._svc, "sess", "user", user_id)

    async def create(
        self,
        sid: str,
        *,
        user_id: str,
        jti: str,
        ttl_s: int = REFRESH_TTL_SECONDS,
        tenant_id: str = "",
    ) -> None:
        key = self._sess(sid)
        mapping = {"user_id": user_id, "jti": jti, "tenant_id": tenant_id}
        await self._redis.hset(key, mapping=mapping)
        await self._redis.expire(key, int(ttl_s))
        index = self._user(user_id)
        await self._redis.sadd(index, sid)
        await self._redis.expire(index, int(ttl_s))

    async def get(self, sid: str) -> dict[str, Any] | None:
        data = await self._redis.hgetall(self._sess(sid))
        return data or None

    async def rotate_jti(self, sid: str, *, expected_jti: str, new_jti: str) -> bool:
        key = self._sess(sid)
        try:
            result = await self._redis.eval(_ROTATE_JTI, 1, key, expected_jti, new_jti)
            return bool(int(result or 0))
        except Exception:
            current = await self._redis.hget(key, "jti")
            if current != expected_jti:
                return False
            await self._redis.hset(key, "jti", new_jti)
            return True

    async def revoke(self, sid: str) -> None:
        data = await self.get(sid)
        await self._redis.delete(self._sess(sid))
        if data and data.get("user_id"):
            await self._redis.srem(self._user(str(data["user_id"])), sid)

    async def revoke_all(self, user_id: str) -> None:
        index = self._user(user_id)
        sids = await self._redis.smembers(index)
        if sids:
            await self._redis.delete(*[self._sess(str(sid)) for sid in sids])
        await self._redis.delete(index)
