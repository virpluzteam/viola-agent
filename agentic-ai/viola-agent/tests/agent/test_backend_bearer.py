"""Staff vs client WhatsApp bearer resolution."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from viola.agent.loop import (
    _MOBILE_TOKEN_CACHE,
    _fetch_bearer_for_mobile,
    _resolve_bearer_for_message,
)


@pytest.fixture(autouse=True)
def _clear_mobile_token_cache():
    _MOBILE_TOKEN_CACHE.clear()
    yield
    _MOBILE_TOKEN_CACHE.clear()


@pytest.mark.asyncio
async def test_identity_user_uses_embedded_backend_bearer_without_refetch():
    content = (
        "[Sender mobile_digits: 85264760285]\n"
        "[Backend-Bearer: eyJstaff.token.value]\n"
        "list my projects"
    )
    with patch(
        "viola.agent.loop._fetch_bearer_for_mobile",
        new=AsyncMock(side_effect=AssertionError("must not refetch identity JWT")),
    ):
        token = await _resolve_bearer_for_message(content)
    assert token == "eyJstaff.token.value"


@pytest.mark.asyncio
async def test_client_fetches_token_via_mobile_digits(monkeypatch):
    monkeypatch.setenv("BUSINESS_SERVICE_INTERNAL_URL", "http://business-service:8010")
    monkeypatch.setenv("INTERNAL_SECRET", "secret")

    captured: dict[str, object] = {}

    class _FakeResponse:
        status_code = 200

        def json(self):
            return {"access_token": "client-fresh-jwt", "expires_in_seconds": 3600}

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            return _FakeResponse()

    with patch("viola.agent.loop.httpx.AsyncClient", _FakeClient):
        token = await _resolve_bearer_for_message(
            "[Sender mobile_digits: 85266614896]\nupload site photo"
        )

    assert token == "client-fresh-jwt"
    assert captured["url"] == "http://business-service:8010/api/whatsapp-auth/client/token"
    assert captured["json"] == {"mobile_digits": "85266614896"}
    assert captured["headers"]["X-Backend-Secret"] == "secret"


@pytest.mark.asyncio
async def test_fetch_bearer_for_mobile_returns_none_on_http_error(monkeypatch):
    monkeypatch.setenv("BUSINESS_SERVICE_INTERNAL_URL", "http://business-service:8010")

    class _FakeResponse:
        status_code = 401

        def json(self):
            return {"detail": "Client not found or WhatsApp chat disabled."}

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            return _FakeResponse()

    with patch("viola.agent.loop.httpx.AsyncClient", _FakeClient):
        token = await _fetch_bearer_for_mobile("85200000000")
    assert token is None
