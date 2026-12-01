"""Cross-process guards used by the API, the Twilio webhook and cron.

Policy (PLAN.md, phase 2):

- **production** (``APP_ENV=production``): Redis is required. If a Redis call fails,
  the guard refuses (raises :class:`GuardUnavailableError`) instead of letting traffic through.
- **development** without ``REDIS_URL``: an in-memory implementation is used (fine for
  one process) and a warning is logged once. With ``REDIS_URL`` set but failing, guards
  log the error and let the request through so local work is not blocked.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from typing import AsyncIterator, Iterator

from viola.infra.redis import SERVICE_CODE, DistLock, RateLimiter, get_redis, key_prefix
from viola.infra.redis.runtime.keys import redis_key

logger = logging.getLogger(__name__)


class SessionBusyError(RuntimeError):
    pass


class GuardUnavailableError(RuntimeError):
    """Redis is required (production) but failed; the caller must refuse the request."""


def is_production() -> bool:
    return (os.environ.get("APP_ENV") or "").strip().lower() == "production"


_warned_memory = False


def _warn_memory_once() -> None:
    global _warned_memory
    if not _warned_memory:
        _warned_memory = True
        logger.warning(
            "REDIS_URL is not set: using in-memory dedup / rate limits (single process only). "
            "Set REDIS_URL for production."
        )


def _on_redis_error(what: str) -> None:
    logger.exception("viola %s redis error", what)
    if is_production():
        raise GuardUnavailableError(f"redis unavailable ({what})")


# ---------------------------------------------------------------------------
# In-memory fallbacks (development only)
# ---------------------------------------------------------------------------


class _MemoryStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, tuple[int, float]] = {}
        self._claims: dict[str, float] = {}
        self._values: dict[str, tuple[str, float]] = {}

    def hit(self, name: str, max_hits: int, window_s: float) -> bool:
        now = time.monotonic()
        with self._lock:
            count, expires = self._counters.get(name, (0, now + window_s))
            if now >= expires:
                count, expires = 0, now + window_s
            count += 1
            self._counters[name] = (count, expires)
            return count <= max_hits

    def claim(self, name: str, ttl_s: float) -> bool:
        now = time.monotonic()
        with self._lock:
            if len(self._claims) > 10_000:
                self._claims = {k: v for k, v in self._claims.items() if v > now}
            if self._claims.get(name, 0.0) > now:
                return False
            self._claims[name] = now + ttl_s
            return True

    def put(self, name: str, value: str, ttl_s: float) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._values) > 10_000:
                self._values = {k: v for k, v in self._values.items() if v[1] > now}
            self._values[name] = (value, now + ttl_s)

    def get(self, name: str) -> str | None:
        with self._lock:
            value, expires = self._values.get(name, (None, 0.0))
            return value if expires > time.monotonic() else None

    def clear(self) -> None:
        with self._lock:
            self._counters.clear()
            self._claims.clear()
            self._values.clear()


_memory = _MemoryStore()


def reset_memory_guards() -> None:
    """Clear the in-memory fallback (tests)."""
    _memory.clear()


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------


async def inbound_allowed(name: str, *, max_hits: int = 30, window_s: float = 60.0) -> bool:
    """Fixed-window rate limit. Raises :class:`GuardUnavailableError` on Redis errors in production."""
    redis = get_redis()
    if redis is None:
        _warn_memory_once()
        return _memory.hit(name, max_hits, window_s)
    try:
        return await RateLimiter(redis, prefix=key_prefix(), svc=SERVICE_CODE).hit(
            name, max_hits=max_hits, window_s=window_s
        )
    except Exception:
        _on_redis_error("rate-limit")
        return True


async def claim_once(name: str, *, ttl_s: int = 24 * 3600) -> bool:
    """Return True the first time *name* is seen within *ttl_s* (e.g. Twilio MessageSid).

    Raises :class:`GuardUnavailableError` on Redis errors in production.
    """
    redis = get_redis()
    if redis is None:
        _warn_memory_once()
        return _memory.claim(name, ttl_s)
    key = redis_key(key_prefix(), SERVICE_CODE, "once", name)
    try:
        return bool(await redis.set(key, "1", nx=True, ex=int(ttl_s)))
    except Exception:
        _on_redis_error("dedup")
        return True


async def remember(purpose: str, name: str, value: str, *, ttl_s: int) -> None:
    """Store *value* at ``<prefix>:viola:<purpose>:<name>`` for *ttl_s* seconds.

    Used for the 24-hour WhatsApp window (``last_inbound:<E.164>``).

    Raises :class:`GuardUnavailableError` on Redis errors in production.
    """
    redis = get_redis()
    if redis is None:
        _warn_memory_once()
        _memory.put(f"{purpose}:{name}", value, ttl_s)
        return
    key = redis_key(key_prefix(), SERVICE_CODE, purpose, name)
    try:
        await redis.set(key, value, ex=int(ttl_s))
    except Exception:
        _on_redis_error("remember")


async def recall(purpose: str, name: str) -> str | None:
    """Value stored by :func:`remember`, or ``None`` when missing or expired.

    Raises :class:`GuardUnavailableError` on Redis errors in production; in development
    a Redis error reads as ``None`` (the safe answer for the WhatsApp window: closed).
    """
    redis = get_redis()
    if redis is None:
        _warn_memory_once()
        return _memory.get(f"{purpose}:{name}")
    key = redis_key(key_prefix(), SERVICE_CODE, purpose, name)
    try:
        value = await redis.get(key)
    except Exception:
        _on_redis_error("recall")
        return None
    if isinstance(value, bytes):
        value = value.decode()
    return value


@asynccontextmanager
async def session_turn_lock(session_key: str, local: asyncio.Lock, *, ttl_s: int) -> AsyncIterator[None]:
    async with local:
        redis = get_redis()
        dist = DistLock(redis, prefix=key_prefix(), svc=SERVICE_CODE) if redis is not None else None
        token = None
        if dist is not None:
            try:
                token = await dist.acquire(f"session:{session_key}", ttl_s=max(ttl_s, 120))
            except Exception:
                _on_redis_error("session-lock")
                dist = None  # development: continue with the in-process lock only
            else:
                if token is None:
                    raise SessionBusyError("session_busy")
        try:
            yield
        finally:
            if dist is not None and token is not None:
                try:
                    await dist.release(f"session:{session_key}", token)
                except Exception:
                    logger.exception("viola session-lock release error (expires after TTL)")


@contextmanager
def cron_cross_lock(file_lock, *, ttl_s: int = 60, wait_s: float = 5.0) -> Iterator[None]:
    """File lock plus a Redis lock shared by every process that writes the cron store.

    Waits up to *wait_s* for the Redis lock. If it stays taken, or Redis fails in
    production, raises :class:`GuardUnavailableError` and the write is not made.
    """
    url = (os.environ.get("REDIS_URL") or "").strip()
    key = redis_key(key_prefix(), SERVICE_CODE, "lock", "cron")
    token = uuid.uuid4().hex
    sync_client = None
    held = False
    if url:
        try:
            import redis as redis_sync

            sync_client = redis_sync.Redis.from_url(url, decode_responses=True)
            deadline = time.monotonic() + wait_s
            while True:
                held = bool(sync_client.set(key, token, nx=True, px=int(ttl_s * 1000)))
                if held or time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        except Exception:
            sync_client = None
            _on_redis_error("cron-lock")
        else:
            if not held:
                raise GuardUnavailableError("cron store is locked by another process")
    try:
        with file_lock:
            yield
    finally:
        if sync_client is not None and held:
            try:
                if sync_client.get(key) == token:
                    sync_client.delete(key)
            except Exception:
                logger.exception("viola cron redis unlock error")
