"""Redis guards: in-memory fallback in development, fail-closed in production."""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio

from viola.infra.redis import guards, reset_redis, set_redis
from viola.infra.redis.guards import (
    GuardUnavailableError,
    SessionBusyError,
    claim_once,
    inbound_allowed,
    session_turn_lock,
)


class _BrokenRedis:
    async def incr(self, *_a, **_kw):
        raise ConnectionError("redis down")

    async def set(self, *_a, **_kw):
        raise ConnectionError("redis down")


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("REDIS_KEY_PREFIX", raising=False)
    guards.reset_memory_guards()
    yield
    reset_redis()


@pytest_asyncio.fixture
async def fake_redis():
    fakeredis = pytest.importorskip("fakeredis")
    client = fakeredis.FakeAsyncRedis(decode_responses=True)
    set_redis(client)
    yield client
    await client.aclose()


async def test_memory_rate_limit_without_redis() -> None:
    set_redis(None)
    results = [await inbound_allowed("wa:+1", max_hits=2, window_s=60) for _ in range(3)]
    assert results == [True, True, False]


async def test_memory_claim_once_without_redis() -> None:
    set_redis(None)
    assert await claim_once("SM1") is True
    assert await claim_once("SM1") is False
    assert await claim_once("SM2") is True


async def test_claim_once_with_redis(fake_redis) -> None:
    assert await claim_once("SM1", ttl_s=60) is True
    assert await claim_once("SM1", ttl_s=60) is False
    ttl = await fake_redis.ttl(":viola:once:SM1")
    assert 0 < ttl <= 60


async def test_rate_limit_with_redis(fake_redis) -> None:
    results = [await inbound_allowed("wa:+1", max_hits=1, window_s=60) for _ in range(2)]
    assert results == [True, False]


@pytest.mark.parametrize("call", [
    lambda: inbound_allowed("x"),
    lambda: claim_once("x"),
])
async def test_production_refuses_when_redis_fails(monkeypatch, call) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    set_redis(_BrokenRedis())
    with pytest.raises(GuardUnavailableError):
        await call()


async def test_development_lets_requests_through_when_redis_fails() -> None:
    set_redis(_BrokenRedis())
    assert await inbound_allowed("x") is True
    assert await claim_once("x") is True


async def test_production_session_lock_refuses_when_redis_fails(monkeypatch) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    set_redis(_BrokenRedis())
    with pytest.raises(GuardUnavailableError):
        async with session_turn_lock("s", asyncio.Lock(), ttl_s=10):
            pass


async def test_session_lock_busy_across_processes(fake_redis) -> None:
    async with session_turn_lock("s", asyncio.Lock(), ttl_s=10):
        with pytest.raises(SessionBusyError):
            # A second process has its own in-process lock.
            async with session_turn_lock("s", asyncio.Lock(), ttl_s=10):
                pass
    async with session_turn_lock("s", asyncio.Lock(), ttl_s=10):
        pass
