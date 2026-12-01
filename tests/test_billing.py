"""Billing: per-call usage goes to a SQLite outbox, then to the billing service."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import httpx
import pytest

from viola import billing

_REAL_ASYNC_CLIENT = httpx.AsyncClient
_BILLING_ENV = {
    "BILLING_SERVICE_URL": "https://billing.test",
    "BILLING_SERVICE_TOKEN": "svc-token",
    "BILLING_TENANT_ID": "tenant-1",
    "BILLING_CONSUMER": "My Agent",
    "LLM_API_KEY_ID": "key-1",
}


@pytest.fixture
def billing_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    for name in (
        *_BILLING_ENV,
        "OPENROUTER_API_KEY_ID",
        "LLM_PROVIDER",
        "MODEL_PROVIDER_DEFAULT",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in _BILLING_ENV.items():
        monkeypatch.setenv(name, value)
    outbox = tmp_path / "outbox.db"
    monkeypatch.setenv("BILLING_OUTBOX_PATH", str(outbox))
    monkeypatch.setattr(billing, "_flush_lock", None)
    monkeypatch.setattr(billing, "_ensure_flusher", lambda: None)
    billing.billing_context.set(None)
    return outbox


def _mock_service(monkeypatch: pytest.MonkeyPatch, status: int) -> list[httpx.Request]:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, text="nope" if status >= 400 else "ok")

    monkeypatch.setattr(
        billing.httpx,
        "AsyncClient",
        lambda *a, **kw: _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler)),
    )
    return sent


def _rows(outbox: Path) -> list[tuple[str, str, int]]:
    with sqlite3.connect(outbox) as db:
        return db.execute("SELECT key, body, rejected FROM outbox").fetchall()


async def _record(**kwargs) -> None:
    await billing.record_llm_usage(**kwargs)
    await asyncio.gather(*list(billing._background))


def test_enabled_needs_every_value(billing_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert billing.enabled()
    monkeypatch.delenv("LLM_API_KEY_ID")
    assert not billing.enabled()


def test_enabled_accepts_legacy_key_id(billing_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_API_KEY_ID")
    monkeypatch.setenv("OPENROUTER_API_KEY_ID", "legacy-key")
    assert billing.enabled()


async def test_disabled_records_nothing(billing_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BILLING_SERVICE_URL")
    await _record(usage={"total_tokens": 10}, model="m")
    assert not billing_env.exists() or _rows(billing_env) == []


async def test_successful_call_is_sent_and_removed(
    billing_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _mock_service(monkeypatch, 200)
    monkeypatch.setenv("LLM_PROVIDER", "uniapi")
    billing.set_billing_context("wa:+85212345678", "wa:+85212345678")

    await _record(
        usage={"prompt_tokens": 7, "completion_tokens": 5}, model="gpt-x", response_id="gen-1"
    )

    assert len(sent) == 1
    request = sent[0]
    assert str(request.url) == "https://billing.test/api/v1/billing/usage"
    assert request.headers["X-Service-Token"] == "svc-token"
    body = json.loads(request.content)
    assert body == {
        "tenant_id": "tenant-1",
        "consumer": "my-agent",
        "key_id": "key-1",
        "idempotency_key": "gen-1",
        "user_id": "wa:+85212345678",
        "provider": "uniapi",
        "model": "gpt-x",
        "resource_type": "chat",
        "resource_id": "wa:+85212345678",
        "external_usage": {"total": 12},
    }
    assert _rows(billing_env) == []


async def test_calls_outside_a_request_bill_system(
    billing_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _mock_service(monkeypatch, 200)
    await _record(usage={"total_tokens": 3}, model="m")
    body = json.loads(sent[0].content)
    assert body["user_id"] == "system"
    assert body["provider"] == "openrouter"


async def test_service_down_keeps_record_for_retry(
    billing_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mock_service(monkeypatch, 503)
    await _record(usage={"total_tokens": 3}, model="m", response_id="gen-2")
    rows = _rows(billing_env)
    assert [(key, rejected) for key, _body, rejected in rows] == [("gen-2", 0)]

    sent = _mock_service(monkeypatch, 200)
    await billing.flush()
    assert json.loads(sent[0].content)["idempotency_key"] == "gen-2"
    assert _rows(billing_env) == []


async def test_rejected_record_is_kept_and_not_retried(
    billing_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mock_service(monkeypatch, 422)
    await _record(usage={"total_tokens": 3}, model="m", response_id="gen-3")
    assert [(key, rejected) for key, _body, rejected in _rows(billing_env)] == [("gen-3", 1)]

    sent = _mock_service(monkeypatch, 200)
    await billing.flush()
    assert sent == []


async def test_same_call_is_saved_once(billing_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_service(monkeypatch, 503)
    await _record(usage={"total_tokens": 3}, model="m", response_id="gen-4")
    await _record(usage={"total_tokens": 3}, model="m", response_id="gen-4")
    assert len(_rows(billing_env)) == 1


async def test_zero_usage_or_no_model_is_skipped(
    billing_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _mock_service(monkeypatch, 200)
    await _record(usage={"total_tokens": 0}, model="m")
    await _record(usage={"total_tokens": 5}, model=None)
    assert sent == []


def test_usage_totals_falls_back_to_prompt_plus_completion() -> None:
    assert billing.usage_totals({"prompt_tokens": 2, "completion_tokens": 3}) == (2, 3, 0, 5)
    assert billing.usage_totals({"total_tokens": 9}) == (0, 0, 0, 9)
    assert billing.usage_totals(None) == (0, 0, 0, 0)


async def test_provider_reports_each_successful_call(
    billing_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from viola.providers.base import LLMProvider, LLMResponse

    class _Fake(LLMProvider):
        async def chat(self, **kwargs):
            return LLMResponse(
                content="hi", usage={"total_tokens": 4}, response_id="gen-5", model="up/model"
            )

        def get_default_model(self) -> str:
            return "default/model"

    sent = _mock_service(monkeypatch, 200)
    response = await _Fake()._safe_chat(messages=[])
    await asyncio.gather(*list(billing._background))
    assert response.content == "hi"
    body = json.loads(sent[0].content)
    assert (body["idempotency_key"], body["model"]) == ("gen-5", "up/model")


async def test_provider_does_not_bill_errors(
    billing_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from viola.providers.base import LLMProvider, LLMResponse

    class _Failing(LLMProvider):
        async def chat(self, **kwargs):
            return LLMResponse(content="boom", finish_reason="error", usage={"total_tokens": 4})

        def get_default_model(self) -> str:
            return "default/model"

    sent = _mock_service(monkeypatch, 200)
    await _Failing()._safe_chat(messages=[])
    assert sent == []
