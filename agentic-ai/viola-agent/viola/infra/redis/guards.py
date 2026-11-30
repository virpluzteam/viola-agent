"""Cross-process guards used by Viola API, webhook, and cron."""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from contextlib import asynccontextmanager, contextmanager
from typing import AsyncIterator, Iterator

from viola.infra.redis import DistLock, RateLimiter, SERVICE_CODE, get_redis, key_prefix

logger = logging.getLogger(__name__)


class SessionBusy(RuntimeError):
    pass


async def inbound_allowed(name: str, *, max_hits: int = 30, window_s: float = 60.0) -> bool:
    redis = get_redis()
    if redis is None:
        return True
    try:
        return await RateLimiter(redis, prefix=key_prefix(), svc=SERVICE_CODE).hit(
            name, max_hits=max_hits, window_s=window_s
        )
    except Exception:
        logger.exception("viola rate-limit redis error")
        return True


@asynccontextmanager
async def session_turn_lock(session_key: str, local: asyncio.Lock, *, ttl_s: int) -> AsyncIterator[None]:
    async with local:
        redis = get_redis()
        dist = DistLock(redis, prefix=key_prefix(), svc=SERVICE_CODE) if redis is not None else None
        token = None
        if dist is not None:
            token = await dist.acquire(f"session:{session_key}", ttl_s=max(ttl_s, 120))
            if token is None:
                raise SessionBusy("session_busy")
        try:
            yield
        finally:
            if dist is not None and token is not None:
                await dist.release(f"session:{session_key}", token)


@contextmanager
def cron_cross_lock(file_lock, *, ttl_s: int = 60) -> Iterator[None]:
    """FileLock plus optional Redis lock. Skip Redis on failure to acquire (caller decides)."""
    url = (os.environ.get("REDIS_URL") or "").strip()
    token = uuid.uuid4().hex
    key = f"{(os.environ.get('REDIS_KEY_PREFIX'))}:viola:lock:cron"
    sync_client = None
    have_redis = False
    if url:
        try:
            import redis as redis_sync

            sync_client = redis_sync.Redis.from_url(url, decode_responses=True)
            have_redis = bool(sync_client.set(key, token, nx=True, px=int(ttl_s * 1000)))
        except Exception:
            logger.exception("viola cron redis lock error")
            have_redis = True  # fail-open for cron writes if Redis errors
    try:
        with file_lock:
            yield
    finally:
        if sync_client is not None and have_redis:
            try:
                if sync_client.get(key) == token:
                    sync_client.delete(key)
            except Exception:
                logger.exception("viola cron redis unlock error")
