"""Debounce consecutive Twilio WhatsApp inbound messages per sender.

Twilio posts one HTTP webhook per message. When users send several messages in
quick succession we buffer them in external storage (Redis when configured) and
flush once after a quiet period, so the agent replies a single time.

Without ``REDIS_URL``, an in-process store is used (fine for a single uvicorn
worker; use Redis when running multiple webhook replicas).
"""

from __future__ import annotations

import asyncio
import json
import time
from abc import ABC, abstractmethod
from collections import defaultdict
from typing import Any

from loguru import logger

_FLUSH_LUA = """
local tok = redis.call('GET', KEYS[2])
if not tok or tonumber(tok) ~= tonumber(ARGV[1]) then
  return {}
end
local msgs = redis.call('LRANGE', KEYS[1], 0, -1)
if #msgs == 0 then
  return {}
end
redis.call('DEL', KEYS[1])
return msgs
"""


def merge_twilio_snapshots(snapshots: list[dict[str, str]]) -> dict[str, str]:
    """Merge buffered Twilio form snapshots into one pipeline input."""
    if not snapshots:
        return {}
    if len(snapshots) == 1:
        return dict(snapshots[0])

    merged = dict(snapshots[-1])
    bodies = [str(s.get("Body") or "").strip() for s in snapshots]
    bodies = [b for b in bodies if b]
    merged["Body"] = "\n".join(bodies)

    media_urls: list[str] = []
    media_types: list[str | None] = []
    for snap in snapshots:
        i = 0
        while True:
            url = snap.get(f"MediaUrl{i}")
            if not url:
                break
            media_urls.append(str(url))
            ct_raw = snap.get(f"MediaContentType{i}")
            media_types.append(str(ct_raw) if ct_raw else None)
            i += 1

    for key in list(merged):
        if key.startswith("MediaUrl") or key.startswith("MediaContentType") or key == "NumMedia":
            merged.pop(key, None)

    for i, url in enumerate(media_urls):
        merged[f"MediaUrl{i}"] = url
        ct = media_types[i] if i < len(media_types) else None
        if ct:
            merged[f"MediaContentType{i}"] = ct
    if media_urls:
        merged["NumMedia"] = str(len(media_urls))

    return merged


class WhatsAppDebounceStore(ABC):
    @abstractmethod
    async def enqueue(
        self,
        sender: str,
        *,
        message_sid: str,
        snapshot: dict[str, str],
    ) -> tuple[bool, int]:
        """Buffer *snapshot*. Returns ``(enqueued, flush_token)``.

        *enqueued* is False when *message_sid* was already processed (Twilio retry).
        """

    @abstractmethod
    async def try_flush(self, sender: str, flush_token: int) -> list[dict[str, str]] | None:
        """Atomically drain the buffer when *flush_token* is still current."""


class InMemoryWhatsAppDebounceStore(WhatsAppDebounceStore):
    """Per-process debounce store (single uvicorn worker only)."""

    def __init__(self, *, ttl_s: float = 120.0) -> None:
        self._ttl_s = ttl_s
        self._lock = asyncio.Lock()
        self._seen: dict[str, dict[str, float]] = defaultdict(dict)
        self._buffers: dict[str, list[dict[str, str]]] = defaultdict(list)
        self._tokens: dict[str, int] = defaultdict(int)

    def _prune_seen(self, sender: str, now: float) -> None:
        bucket = self._seen[sender]
        expired = [sid for sid, ts in bucket.items() if now - ts > self._ttl_s]
        for sid in expired:
            bucket.pop(sid, None)

    async def enqueue(
        self,
        sender: str,
        *,
        message_sid: str,
        snapshot: dict[str, str],
    ) -> tuple[bool, int]:
        now = time.monotonic()
        async with self._lock:
            self._prune_seen(sender, now)
            if message_sid and message_sid in self._seen[sender]:
                return False, self._tokens[sender]
            if message_sid:
                self._seen[sender][message_sid] = now
            self._buffers[sender].append(dict(snapshot))
            self._tokens[sender] += 1
            return True, self._tokens[sender]

    async def try_flush(self, sender: str, flush_token: int) -> list[dict[str, str]] | None:
        async with self._lock:
            if self._tokens.get(sender, 0) != flush_token:
                return None
            snapshots = self._buffers.pop(sender, [])
            if not snapshots:
                return None
            return snapshots


class RedisWhatsAppDebounceStore(WhatsAppDebounceStore):
    """Shared debounce store for multi-instance webhook deployments."""

    def __init__(self, redis_url: str, *, ttl_s: int = 120) -> None:
        import redis.asyncio as redis

        self._redis = redis.from_url(redis_url, decode_responses=True)
        self._ttl_s = ttl_s
        self._flush_script = self._redis.register_script(_FLUSH_LUA)

    def _buf_key(self, sender: str) -> str:
        return f"wa:buf:{sender}"

    def _tok_key(self, sender: str) -> str:
        return f"wa:tok:{sender}"

    def _seen_key(self, sender: str) -> str:
        return f"wa:seen:{sender}"

    async def enqueue(
        self,
        sender: str,
        *,
        message_sid: str,
        snapshot: dict[str, str],
    ) -> tuple[bool, int]:
        seen_key = self._seen_key(sender)
        if message_sid:
            added = await self._redis.sadd(seen_key, message_sid)
            await self._redis.expire(seen_key, self._ttl_s)
            if added == 0:
                tok_raw = await self._redis.get(self._tok_key(sender))
                return False, int(tok_raw or 0)

        buf_key = self._buf_key(sender)
        tok_key = self._tok_key(sender)
        pipe = self._redis.pipeline()
        pipe.rpush(buf_key, json.dumps(snapshot, ensure_ascii=False))
        pipe.expire(buf_key, self._ttl_s)
        pipe.incr(tok_key)
        pipe.expire(tok_key, self._ttl_s)
        _, _, token, _ = await pipe.execute()
        return True, int(token)

    async def try_flush(self, sender: str, flush_token: int) -> list[dict[str, str]] | None:
        raw_items = await self._flush_script(
            keys=[self._buf_key(sender), self._tok_key(sender)],
            args=[str(flush_token)],
        )
        if not raw_items:
            return None
        snapshots: list[dict[str, str]] = []
        for raw in raw_items:
            data = json.loads(raw)
            if isinstance(data, dict):
                snapshots.append({str(k): str(v) for k, v in data.items()})
        return snapshots or None

    async def ping(self) -> None:
        await self._redis.ping()


_store: WhatsAppDebounceStore | None = None


def get_whatsapp_debounce_store(*, redis_url: str | None) -> WhatsAppDebounceStore:
    global _store
    if _store is not None:
        return _store
    if redis_url:
        logger.info("WhatsApp debounce using Redis at {}", redis_url.split("@")[-1])
        _store = RedisWhatsAppDebounceStore(redis_url)
    else:
        logger.warning(
            "WhatsApp debounce using in-process memory (set REDIS_URL for multi-instance webhooks)"
        )
        _store = InMemoryWhatsAppDebounceStore()
    return _store


async def schedule_debounced_flush(
    *,
    sender: str,
    flush_token: int,
    debounce_seconds: float,
    store: WhatsAppDebounceStore,
    flush_callback,
) -> None:
    """Sleep then flush buffered snapshots when no newer message reset the token."""
    if debounce_seconds > 0:
        await asyncio.sleep(debounce_seconds)
    snapshots = await store.try_flush(sender, flush_token)
    if not snapshots:
        return
    merged = merge_twilio_snapshots(snapshots)
    await flush_callback(merged)
