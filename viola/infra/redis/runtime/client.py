from __future__ import annotations

from collections.abc import Callable
from typing import Any


class RedisRuntime:
    """Cached asyncio Redis client holder shared by service shims."""

    def __init__(
        self,
        *,
        svc: str,
        url_factory: Callable[[], str],
        prefix_factory: Callable[[], str],
    ) -> None:
        self.svc = svc
        self._url_factory = url_factory
        self._prefix_factory = prefix_factory
        self._client: Any = None
        self._disabled = False

    def get(self) -> Any:
        """Return a cached asyncio Redis client, or None when URL is unset."""
        if self._disabled:
            return None
        if self._client is not None:
            return self._client
        url = (self._url_factory() or "").strip()
        if not url:
            self._disabled = True
            return None
        import redis.asyncio as redis

        self._client = redis.from_url(url, decode_responses=True)
        return self._client

    def set(self, client: Any) -> None:
        """Test hook: inject fakeredis (or None to disable)."""
        self._client = client
        self._disabled = client is None

    def reset(self) -> None:
        self._client = None
        self._disabled = False

    def key_prefix(self) -> str:
        return (self._prefix_factory() or "").strip()

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
        self._client = None
        self._disabled = False


def create_client_holder(
    *,
    svc: str,
    url_factory: Callable[[], str],
    prefix_factory: Callable[[], str],
) -> RedisRuntime:
    return RedisRuntime(svc=svc, url_factory=url_factory, prefix_factory=prefix_factory)
