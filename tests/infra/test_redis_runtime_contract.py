"""Contract tests for redis_runtime primitives."""

from __future__ import annotations

import pytest
import pytest_asyncio

from viola.infra.redis.runtime import Cache, DistLock, RateLimiter, SessionStore, redis_key


@pytest_asyncio.fixture
async def redis():
    fakeredis = pytest.importorskip("fakeredis")
    client = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield client
    await client.aclose()


@pytest.mark.asyncio
async def test_key_shape() -> None:
    assert redis_key("project", "id", "sess", "abc") == "project:id:sess:abc"


@pytest.mark.asyncio
async def test_session_create_get_rotate_revoke(redis) -> None:
    store = SessionStore(redis, prefix="project", svc="id")
    await store.create("sid-1", user_id="u1", jti="jti-a", tenant_id="t1")
    data = await store.get("sid-1")
    assert data is not None
    assert data["user_id"] == "u1"
    assert data["jti"] == "jti-a"

    assert await store.rotate_jti("sid-1", expected_jti="wrong", new_jti="jti-b") is False
    assert await store.rotate_jti("sid-1", expected_jti="jti-a", new_jti="jti-b") is True
    assert (await store.get("sid-1"))["jti"] == "jti-b"

    await store.revoke("sid-1")
    assert await store.get("sid-1") is None


@pytest.mark.asyncio
async def test_session_revoke_all(redis) -> None:
    store = SessionStore(redis, prefix="project", svc="id")
    await store.create("s1", user_id="u1", jti="a")
    await store.create("s2", user_id="u1", jti="b")
    await store.revoke_all("u1")
    assert await store.get("s1") is None
    assert await store.get("s2") is None


@pytest.mark.asyncio
async def test_lock_owner_mismatch(redis) -> None:
    lock = DistLock(redis, prefix="project", svc="id")
    token = await lock.acquire("job", ttl_s=5)
    assert token is not None
    assert await lock.acquire("job", ttl_s=5) is None
    assert await lock.release("job", "not-the-owner") is False
    assert await lock.release("job", token) is True
    assert await lock.acquire("job", ttl_s=5) is not None


@pytest.mark.asyncio
async def test_rate_limit_window(redis) -> None:
    limiter = RateLimiter(redis, prefix="project", svc="id")
    assert await limiter.hit("ip:login", max_hits=3, window_s=60) is True
    assert await limiter.hit("ip:login", max_hits=3, window_s=60) is True
    assert await limiter.hit("ip:login", max_hits=3, window_s=60) is True
    assert await limiter.hit("ip:login", max_hits=3, window_s=60) is False


@pytest.mark.asyncio
async def test_cache_ttl_set_get(redis) -> None:
    cache = Cache(redis, prefix="project", svc="id")
    await cache.set("jwks", "payload", ttl_s=60)
    assert await cache.get("jwks") == "payload"
    await cache.delete("jwks")
    assert await cache.get("jwks") is None


def test_redis_runtime_empty_url_returns_none() -> None:
    from viola.infra.redis.runtime import RedisRuntime

    runtime = RedisRuntime(
        svc="test",
        url_factory=lambda: "",
        prefix_factory=lambda: "project",
    )
    assert runtime.get() is None
    assert runtime.get() is None


@pytest.mark.asyncio
async def test_redis_runtime_set_test_hook(redis) -> None:
    from viola.infra.redis.runtime import RedisRuntime

    runtime = RedisRuntime(
        svc="test",
        url_factory=lambda: "redis://unused",
        prefix_factory=lambda: "project",
    )
    runtime.set(redis)
    assert runtime.get() is redis
    runtime.set(None)
    assert runtime.get() is None
