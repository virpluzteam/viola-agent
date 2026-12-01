"""Twilio webhook inside ``viola serve``: signature, dedup, rate limit, 202 + background reply."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from viola import billing
from viola.api import twilio_webhook
from viola.api.server import create_app
from viola.api.twilio_webhook import (
    FALLBACK_REPLY,
    _twilio_signature,
    verify_twilio_signature,
)
from viola.infra.redis import guards, reset_redis, set_redis

AUTH_TOKEN = "test-auth-token"
PUBLIC = "https://agent.example.com"


class _Agent:
    def __init__(self, reply: str = "Hello back") -> None:
        self.calls: list[dict] = []
        self.reply = reply
        self.billed: list[billing.BillingContext | None] = []

    async def process_direct(self, **kwargs):
        self.calls.append(kwargs)
        self.billed.append(billing.billing_context.get())
        return SimpleNamespace(content=self.reply, media=[], metadata={})


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC123")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", AUTH_TOKEN)
    monkeypatch.setenv("PUBLIC_BASE_URL", PUBLIC)
    monkeypatch.delenv("APP_ENV", raising=False)
    set_redis(None)
    guards.reset_memory_guards()
    yield
    reset_redis()


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    from viola.api import whatsapp_response_template as tpl

    out: list[tuple[str, str]] = []

    async def _send(body, recipient, **_kw):
        out.append((recipient, body))
        return tpl.TwilioHttpResult(content={}, status_code=201)

    monkeypatch.setattr(tpl, "send_whatsapp_message_back", _send)
    monkeypatch.setattr(tpl, "send_typing_indicator", AsyncMock(return_value=True))
    monkeypatch.setattr(
        twilio_webhook, "ingest_twilio_media_lines", AsyncMock(side_effect=lambda t, _d: (t, []))
    )
    return out


@pytest_asyncio.fixture
async def make_client():
    clients: list[TestClient] = []

    async def _make(agent: _Agent) -> TestClient:
        client = TestClient(TestServer(create_app(agent)))
        await client.start_server()
        clients.append(client)
        return client

    yield _make
    for client in clients:
        await client.close()


def _form(**overrides: str) -> dict[str, str]:
    form = {
        "MessageSid": "SM0001",
        "From": "whatsapp:+85212345678",
        "To": "whatsapp:+14155550000",
        "Body": "hi there",
        "ProfileName": "Ada",
    }
    form.update(overrides)
    return form


def _signed(form: dict[str, str], path: str = "/twilio/webhook") -> dict[str, str]:
    return {"X-Twilio-Signature": _twilio_signature(AUTH_TOKEN, PUBLIC + path, form)}


async def _drain(client: TestClient) -> None:
    """Wait for the webhook's background reply tasks."""
    tasks = list(client.app[twilio_webhook._TASKS_KEY])
    if tasks:
        await asyncio.wait(tasks, timeout=5)


# --- signature algorithm -----------------------------------------------------


def test_signature_matches_official_twilio_sdk() -> None:
    validator = pytest.importorskip("twilio.request_validator").RequestValidator("12345")
    params = {"From": "whatsapp:+12349013030", "Body": "hi", "MessageSid": "SM1"}
    url = "https://mycompany.com/twilio/webhook?foo=1&bar=2"
    assert _twilio_signature("12345", url, params) == validator.compute_signature(url, params)


def test_signature_accepts_default_port_variant() -> None:
    form = _form()
    sig = _twilio_signature(AUTH_TOKEN, "https://agent.example.com:443/twilio/webhook", form)
    assert verify_twilio_signature(AUTH_TOKEN, PUBLIC + "/twilio/webhook", form, sig)


def test_signature_rejects_tampered_body() -> None:
    form = _form()
    sig = _twilio_signature(AUTH_TOKEN, PUBLIC + "/twilio/webhook", form)
    assert not verify_twilio_signature(
        AUTH_TOKEN, PUBLIC + "/twilio/webhook", {**form, "Body": "changed"}, sig
    )


# --- HTTP behaviour ----------------------------------------------------------


async def test_valid_message_returns_202_and_replies_in_background(make_client, sent) -> None:
    agent = _Agent()
    client = await make_client(agent)
    form = _form()

    resp = await client.post("/twilio/webhook", data=form, headers=_signed(form))
    assert resp.status == 202
    await _drain(client)

    assert sent == [("whatsapp:+85212345678", "Hello back")]
    call = agent.calls[0]
    assert call["session_key"] == "wa:+85212345678"
    assert "hi there" in call["content"]
    assert "[Sender mobile_digits: 85212345678]" in call["content"]
    assert agent.billed[0] == billing.BillingContext("wa:+85212345678", "wa:+85212345678")


async def test_missing_or_bad_signature_is_rejected(make_client, sent) -> None:
    agent = _Agent()
    client = await make_client(agent)
    form = _form()

    assert (await client.post("/twilio/webhook", data=form)).status == 403
    bad = {"X-Twilio-Signature": "AAAA"}
    assert (await client.post("/twilio/webhook", data=form, headers=bad)).status == 403
    await _drain(client)
    assert agent.calls == [] and sent == []


async def test_signature_uses_public_base_url_not_local_host(
    make_client, sent, monkeypatch
) -> None:
    client = await make_client(_Agent())
    form = _form()
    local_sig = {
        "X-Twilio-Signature": _twilio_signature(
            AUTH_TOKEN, str(client.make_url("/twilio/webhook")), form
        )
    }
    assert (await client.post("/twilio/webhook", data=form, headers=local_sig)).status == 403


async def test_duplicate_message_sid_is_processed_once(make_client, sent) -> None:
    agent = _Agent()
    client = await make_client(agent)
    form = _form()

    first = await client.post("/twilio/webhook", data=form, headers=_signed(form))
    second = await client.post("/twilio/webhook", data=form, headers=_signed(form))
    assert (first.status, second.status) == (202, 200)
    await _drain(client)
    assert len(agent.calls) == 1
    assert len(sent) == 1


async def test_rate_limit_per_sender(make_client, sent, monkeypatch) -> None:
    monkeypatch.setattr(twilio_webhook, "RATE_LIMIT_MAX", 1)
    client = await make_client(_Agent())
    one, two = _form(MessageSid="SM1"), _form(MessageSid="SM2")

    assert (await client.post("/twilio/webhook", data=one, headers=_signed(one))).status == 202
    assert (await client.post("/twilio/webhook", data=two, headers=_signed(two))).status == 429
    await _drain(client)


async def test_redis_failure_in_production_returns_503(make_client, sent, monkeypatch) -> None:
    class _Broken:
        async def set(self, *_a, **_kw):
            raise ConnectionError("down")

    monkeypatch.setenv("APP_ENV", "production")
    client = await make_client(_Agent())
    set_redis(_Broken())
    form = _form()
    assert (await client.post("/twilio/webhook", data=form, headers=_signed(form))).status == 503


async def test_agent_error_sends_fallback(make_client, sent) -> None:
    client = await make_client(_Agent(reply="Error calling LLM: boom"))
    form = _form()
    await client.post("/twilio/webhook", data=form, headers=_signed(form))
    await _drain(client)
    assert sent == [("whatsapp:+85212345678", FALLBACK_REPLY)]


async def test_new_session_command_is_sent_without_headers(make_client, sent) -> None:
    agent = _Agent(reply="New session started.")
    client = await make_client(agent)
    form = _form(Body="/new")
    await client.post("/twilio/webhook", data=form, headers=_signed(form))
    await _drain(client)
    assert agent.calls[0]["content"] == "/new"


async def test_status_callback_and_probe(make_client) -> None:
    client = await make_client(_Agent())
    assert (await client.post("/twilio/status", data={"MessageStatus": "sent"})).status == 204
    probe = await client.get("/twilio/webhook")
    assert probe.status == 200 and await probe.text() == "ok"


async def test_routes_absent_without_twilio_credentials(make_client, monkeypatch) -> None:
    monkeypatch.delenv("TWILIO_AUTH_TOKEN")
    client = await make_client(_Agent())
    assert (await client.post("/twilio/webhook", data=_form())).status in (404, 405)
