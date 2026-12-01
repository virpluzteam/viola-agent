import asyncio
from types import SimpleNamespace

import httpx
import pytest

from viola import billing
from viola.api import server


@pytest.fixture
def billing_env(monkeypatch):
    monkeypatch.setenv("BILLING_SERVICE_URL", "https://billing.test:9443/")
    monkeypatch.setenv("SERVICE_TOKEN_BILLING", "tok")
    monkeypatch.setenv("TENANT_INSTANCE_ID", "ecogreengroup")
    monkeypatch.setenv("OPENROUTER_API_KEY_ID", "key-1")
    monkeypatch.setenv("MODEL_PROVIDER_DEFAULT", "uniapi")
    monkeypatch.delenv("BILLING_CONSUMER", raising=False)


def test_build_payload_sums_prompt_and_completion(billing_env):
    payload = billing.build_payload(
        user_id="u-1",
        session_id="api:85291234567",
        turn_id="chatcmpl-abc",
        model="gpt-4.1",
        usage={"prompt_tokens": 120, "completion_tokens": 30, "cached_tokens": 100},
    )
    assert payload["tenant_id"] == "ecogreengroup"
    assert payload["user_id"] == "u-1"
    assert payload["consumer"] == "egg-viola"
    assert payload["provider"] == "uniapi"
    assert "transcription_provider" not in payload
    assert payload["key_id"] == "key-1"
    assert payload["idempotency_key"] == "api:85291234567:chatcmpl-abc"
    assert payload["external_usage"] == {"input": 120, "output": 30, "cached": 100, "total": 150}
    assert payload["resource_type"] == "chat_session"


def test_build_payload_skips_zero_usage_and_missing_user(billing_env):
    kwargs = dict(session_id="api:x", turn_id="t", model="m")
    assert billing.build_payload(user_id="u", usage={}, **kwargs) is None
    assert billing.build_payload(user_id="", usage={"total_tokens": 5}, **kwargs) is None


def test_record_turn_usage_disabled_without_url(monkeypatch):
    monkeypatch.delenv("BILLING_SERVICE_URL", raising=False)
    monkeypatch.setattr(asyncio, "create_task", lambda *_a, **_k: pytest.fail("posted"))
    billing.record_turn_usage(
        user_id="u", session_id="s", turn_id="t", model="m", usage={"total_tokens": 5}
    )


async def test_post_usage_sends_service_token(billing_env, monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["token"] = request.headers["X-Service-Token"]
        return httpx.Response(200, json={"usage_id": "x", "replayed": False})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        billing.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    payload = billing.build_payload(
        user_id="u", session_id="s", turn_id="t", model="m", usage={"total_tokens": 5}
    )
    body = await billing.post_usage(payload)
    assert body == {"usage_id": "x", "replayed": False}
    assert seen == {"url": "https://billing.test:9443/api/v1/billing/usage", "token": "tok"}


async def test_post_usage_fails_open(billing_env, monkeypatch):
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        billing.httpx,
        "AsyncClient",
        lambda **kw: real_client(
            transport=httpx.MockTransport(lambda _r: httpx.Response(422, text="nope")), **kw
        ),
    )
    payload = billing.build_payload(
        user_id="u", session_id="s", turn_id="t", model="m", usage={"total_tokens": 5}
    )
    assert await billing.post_usage(payload) is None


def test_server_pops_internal_usage_and_reports_openai_usage():
    response = SimpleNamespace(metadata={"_usage": {"prompt_tokens": 3, "completion_tokens": 4}})
    usage = server._pop_turn_usage(response)
    assert "_usage" not in response.metadata
    assert server._openai_usage(usage) == {
        "prompt_tokens": 3,
        "completion_tokens": 4,
        "total_tokens": 7,
    }


def test_pop_and_merge_stt_usage():
    response = SimpleNamespace(
        metadata={"_stt_usage": {"google/gemini-4-hydrogen": {"total_tokens": 10}}, "x": 1}
    )
    first = server._pop_stt_usage(response)
    assert first == {"google/gemini-4-hydrogen": {"total_tokens": 10}}
    assert "_stt_usage" not in response.metadata
    assert server._pop_stt_usage(SimpleNamespace(metadata={})) == {}
    merged = server._merge_stt_usage(
        first, {"google/gemini-4-hydrogen": {"total_tokens": 5}, "whisper-1": {"total_tokens": 1}}
    )
    assert merged == {
        "google/gemini-4-hydrogen": {"total_tokens": 15},
        "whisper-1": {"total_tokens": 1},
    }


def test_stt_usage_builds_its_own_billing_row(billing_env):
    payload = billing.build_payload(
        user_id="u-1",
        session_id="api:85291234567",
        turn_id="chatcmpl-abc:stt:google/gemini-4-hydrogen",
        model="google/gemini-4-hydrogen",
        usage={"prompt_tokens": 300, "completion_tokens": 12, "total_tokens": 312},
        provider="groq",
    )
    assert payload["model"] == "google/gemini-4-hydrogen"
    assert payload["provider"] == "groq"
    assert "transcription_provider" not in payload
    assert payload["idempotency_key"] == "api:85291234567:chatcmpl-abc:stt:google/gemini-4-hydrogen"
    assert payload["external_usage"]["total"] == 312
