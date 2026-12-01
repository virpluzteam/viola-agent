"""Phase 5: ``/v1/*`` trust path for the portal backend (server key + ``user``)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from viola import billing
from viola.api import server
from viola.api.server import create_app, portal_identity
from viola.infra.redis import guards, reset_redis, set_redis

KEY = "current-key"
OLD_KEY = "old-key"
AUTH = {"Authorization": f"Bearer {KEY}"}


class _Agent:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.billed: list[billing.BillingContext | None] = []

    async def process_direct(self, **kwargs):
        self.calls.append(kwargs)
        self.billed.append(billing.billing_context.get())
        return SimpleNamespace(content="ok", media=[], metadata={})


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("TWILIO_ACCOUNT_SID", raising=False)
    monkeypatch.delenv("TWILIO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("VIOLA_API_SERVER_KEY", KEY)
    monkeypatch.setenv("VIOLA_API_SERVER_KEY_PREVIOUS", OLD_KEY)
    set_redis(None)
    guards.reset_memory_guards()
    yield
    reset_redis()


@pytest_asyncio.fixture
async def client_for():
    clients: list[TestClient] = []

    async def _make(agent: _Agent) -> TestClient:
        client = TestClient(TestServer(create_app(agent)))
        await client.start_server()
        clients.append(client)
        return client

    yield _make
    for client in clients:
        await client.close()


def _chat(**extra) -> dict:
    return {"messages": [{"role": "user", "content": "hi"}], **extra}


# --- authentication ----------------------------------------------------------


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": KEY}])
async def test_chat_without_valid_key_is_401_and_body_is_ignored(client_for, headers) -> None:
    agent = _Agent()
    client = await client_for(agent)
    resp = await client.post(
        "/v1/chat/completions", json=_chat(user="alice", session_id="s1"), headers=headers
    )
    assert resp.status == 401
    assert agent.calls == []


@pytest.mark.parametrize("path", ["/v1/models", "/v1/diag"])
async def test_other_v1_routes_need_the_key(client_for, path: str) -> None:
    client = await client_for(_Agent())
    assert (await client.get(path)).status == 401


async def test_notify_needs_the_key(client_for) -> None:
    client = await client_for(_Agent())
    assert (await client.post("/v1/notify", json={})).status == 401


@pytest.mark.parametrize("key", [KEY, OLD_KEY])
async def test_current_and_previous_key_both_work(client_for, key: str) -> None:
    client = await client_for(_Agent())
    resp = await client.post(
        "/v1/chat/completions", json=_chat(user="alice"), headers={"Authorization": f"Bearer {key}"}
    )
    assert resp.status == 200


async def test_previous_key_stops_working_once_removed(
    client_for, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VIOLA_API_SERVER_KEY_PREVIOUS")
    client = await client_for(_Agent())
    resp = await client.post(
        "/v1/chat/completions",
        json=_chat(user="alice"),
        headers={"Authorization": f"Bearer {OLD_KEY}"},
    )
    assert resp.status == 401


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/v1/chat/completions"),
        ("GET", "/v1/models"),
        ("GET", "/v1/diag"),
        ("POST", "/v1/notify"),
        ("GET", "/v1/media/anything"),
    ],
)
async def test_every_v1_route_is_404_without_a_configured_key(
    client_for, monkeypatch: pytest.MonkeyPatch, method: str, path: str
) -> None:
    monkeypatch.setenv("VIOLA_API_SERVER_KEY", "")
    monkeypatch.setenv("VIOLA_API_SERVER_KEY_PREVIOUS", "")
    client = await client_for(_Agent())
    resp = await client.request(method, path, headers=AUTH)
    assert resp.status == 404


async def test_media_uses_its_signed_token_not_the_bearer_key(client_for) -> None:
    client = await client_for(_Agent())
    # No bearer header: a bad token is "not found", not "unauthenticated".
    assert (await client.get("/v1/media/not-a-token")).status == 404


async def test_health_stays_open(client_for, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIOLA_API_SERVER_KEY", "")
    client = await client_for(_Agent())
    assert (await client.get("/health")).status == 200


# --- portal identity ---------------------------------------------------------


@pytest.mark.parametrize("body", [_chat(), _chat(user=""), _chat(user="   "), _chat(user=42)])
async def test_missing_user_is_400(client_for, body: dict) -> None:
    agent = _Agent()
    client = await client_for(agent)
    resp = await client.post("/v1/chat/completions", json=body, headers=AUTH)
    assert resp.status == 400
    assert agent.calls == []


@pytest.mark.parametrize("user", ["a:b", "a b", "x" * 129, "tab\there"])
async def test_unsafe_user_is_400(client_for, user: str) -> None:
    client = await client_for(_Agent())
    resp = await client.post("/v1/chat/completions", json=_chat(user=user), headers=AUTH)
    assert resp.status == 400


async def test_session_and_billing_are_scoped_to_the_user(client_for) -> None:
    agent = _Agent()
    client = await client_for(agent)
    for user in ("alice", "bob"):
        resp = await client.post(
            "/v1/chat/completions", json=_chat(user=user, session_id="s1"), headers=AUTH
        )
        assert resp.status == 200
    keys = [call["session_key"] for call in agent.calls]
    assert keys == ["portal:alice:s1", "portal:bob:s1"]
    assert [ctx.user_id for ctx in agent.billed] == ["portal:alice", "portal:bob"]
    assert [ctx.conversation_id for ctx in agent.billed] == keys


async def test_session_id_defaults_to_default(client_for) -> None:
    agent = _Agent()
    client = await client_for(agent)
    await client.post("/v1/chat/completions", json=_chat(user="alice"), headers=AUTH)
    assert agent.calls[0]["session_key"] == "portal:alice:default"
    assert agent.calls[0]["chat_id"] == "default"


async def test_multipart_takes_user_too(client_for) -> None:
    agent = _Agent()
    client = await client_for(agent)
    form = FormData()
    form.add_field("message", "hi")
    form.add_field("user", "carol")
    form.add_field("session_id", "s9")
    form.add_field("files", b"hello", filename="note.txt", content_type="text/plain")
    resp = await client.post("/v1/chat/completions", data=form, headers=AUTH)
    assert resp.status == 200
    assert agent.calls[0]["session_key"] == "portal:carol:s9"


async def test_per_user_rate_limit_backstop(client_for, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "PORTAL_RATE_LIMIT_MAX", 2)
    client = await client_for(_Agent())
    statuses = [
        (await client.post("/v1/chat/completions", json=_chat(user="dave"), headers=AUTH)).status
        for _ in range(3)
    ]
    assert statuses == [200, 200, 429]
    # Another user is not affected.
    resp = await client.post("/v1/chat/completions", json=_chat(user="erin"), headers=AUTH)
    assert resp.status == 200


def test_portal_identity_cannot_collide() -> None:
    # "a" + "b:c" and "a:b" + "c" would both be portal:a:b:c, so ':' is refused in user.
    assert portal_identity("a", "b:c")[0] == "portal:a:b:c"
    with pytest.raises(ValueError):
        portal_identity("a:b", "c")
