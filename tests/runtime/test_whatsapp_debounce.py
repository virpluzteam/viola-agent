"""Tests for WhatsApp inbound debounce buffering."""

from __future__ import annotations

import asyncio

import pytest

from viola.runtime.whatsapp_debounce import (
    InMemoryWhatsAppDebounceStore,
    merge_twilio_snapshots,
    schedule_debounced_flush,
)


def test_merge_twilio_snapshots_combines_bodies_and_media() -> None:
    merged = merge_twilio_snapshots(
        [
            {"Body": "hello", "From": "whatsapp:+85211112222", "MediaUrl0": "https://a/1"},
            {"Body": "world", "From": "whatsapp:+85211112222", "MediaUrl0": "https://a/2"},
        ]
    )
    assert merged["Body"] == "hello\nworld"
    assert merged["MediaUrl0"] == "https://a/1"
    assert merged["MediaUrl1"] == "https://a/2"
    assert merged["NumMedia"] == "2"


@pytest.mark.asyncio
async def test_in_memory_debounce_flushes_once_after_quiet_period() -> None:
    store = InMemoryWhatsAppDebounceStore()
    sender = "whatsapp:+85211112222"
    flushed: list[dict[str, str]] = []

    async def on_flush(snapshot: dict[str, str]) -> None:
        flushed.append(snapshot)

    enqueued1, token1 = await store.enqueue(
        sender,
        message_sid="SM001",
        snapshot={"Body": "one", "From": sender},
    )
    enqueued2, token2 = await store.enqueue(
        sender,
        message_sid="SM002",
        snapshot={"Body": "two", "From": sender},
    )
    assert enqueued1 and enqueued2
    assert token2 > token1

    await schedule_debounced_flush(
        sender=sender,
        flush_token=token1,
        debounce_seconds=0.05,
        store=store,
        flush_callback=on_flush,
    )
    assert flushed == []

    await schedule_debounced_flush(
        sender=sender,
        flush_token=token2,
        debounce_seconds=0.05,
        store=store,
        flush_callback=on_flush,
    )
    assert len(flushed) == 1
    assert flushed[0]["Body"] == "one\ntwo"


@pytest.mark.asyncio
async def test_in_memory_debounce_skips_duplicate_message_sid() -> None:
    store = InMemoryWhatsAppDebounceStore()
    sender = "whatsapp:+85211112222"

    first, token1 = await store.enqueue(
        sender,
        message_sid="SM001",
        snapshot={"Body": "one", "From": sender},
    )
    second, token2 = await store.enqueue(
        sender,
        message_sid="SM001",
        snapshot={"Body": "retry", "From": sender},
    )
    assert first is True
    assert second is False
    assert token1 == token2

    snapshots = await store.try_flush(sender, token2)
    assert snapshots is not None
    assert len(snapshots) == 1
    assert snapshots[0]["Body"] == "one"


@pytest.mark.asyncio
async def test_concurrent_messages_only_latest_flush_wins() -> None:
    store = InMemoryWhatsAppDebounceStore()
    sender = "whatsapp:+85211112222"
    flushed: list[str] = []

    async def on_flush(snapshot: dict[str, str]) -> None:
        flushed.append(snapshot["Body"])

    _, token1 = await store.enqueue(
        sender,
        message_sid="SM001",
        snapshot={"Body": "a", "From": sender},
    )
    task1 = asyncio.create_task(
        schedule_debounced_flush(
            sender=sender,
            flush_token=token1,
            debounce_seconds=0.08,
            store=store,
            flush_callback=on_flush,
        )
    )
    await asyncio.sleep(0.03)
    _, token2 = await store.enqueue(
        sender,
        message_sid="SM002",
        snapshot={"Body": "b", "From": sender},
    )
    task2 = asyncio.create_task(
        schedule_debounced_flush(
            sender=sender,
            flush_token=token2,
            debounce_seconds=0.08,
            store=store,
            flush_callback=on_flush,
        )
    )
    await asyncio.gather(task1, task2)
    assert flushed == ["a\nb"]


@pytest.mark.asyncio
async def test_redis_debounce_simulates_multiple_workers() -> None:
    """Two flush timers (as if handled by different uvicorn workers) → one combined reply."""
    import os
    import uuid

    from viola.runtime.whatsapp_debounce import RedisWhatsAppDebounceStore

    redis_url = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/0")
    store = RedisWhatsAppDebounceStore(redis_url)
    try:
        await store.ping()
    except Exception:
        pytest.skip(f"Redis not available at {redis_url}")

    sender = f"whatsapp:+8529{uuid.uuid4().hex[:8]}"
    flushed: list[str] = []

    async def on_flush(snapshot: dict[str, str]) -> None:
        flushed.append(snapshot["Body"])

    _, token1 = await store.enqueue(
        sender,
        message_sid=f"SM-{uuid.uuid4().hex}",
        snapshot={"Body": "msg1", "From": sender},
    )
    task1 = asyncio.create_task(
        schedule_debounced_flush(
            sender=sender,
            flush_token=token1,
            debounce_seconds=0.08,
            store=store,
            flush_callback=on_flush,
        )
    )
    await asyncio.sleep(0.03)
    _, token2 = await store.enqueue(
        sender,
        message_sid=f"SM-{uuid.uuid4().hex}",
        snapshot={"Body": "msg2", "From": sender},
    )
    task2 = asyncio.create_task(
        schedule_debounced_flush(
            sender=sender,
            flush_token=token2,
            debounce_seconds=0.08,
            store=store,
            flush_callback=on_flush,
        )
    )
    await asyncio.gather(task1, task2)
    assert flushed == ["msg1\nmsg2"]
