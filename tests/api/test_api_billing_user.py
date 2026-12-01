"""``/v1/chat/completions`` bills ``portal:<user>`` only when the server key is valid."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from viola import billing
from viola.api.server import create_app


class _Agent:
    def __init__(self) -> None:
        self.billed: list[billing.BillingContext | None] = []

    async def process_direct(self, **kwargs):
        self.billed.append(billing.billing_context.get())
        return SimpleNamespace(content="ok", media=[], metadata={})


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TWILIO_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("VIOLA_API_SERVER_KEY", "current-key")
    monkeypatch.setenv("VIOLA_API_SERVER_KEY_PREVIOUS", "old-key")


async def _billed_user(headers: dict[str, str]) -> str:
    agent = _Agent()
    async with TestClient(TestServer(create_app(agent))) as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}], "user": "alice"},
            headers=headers,
        )
        assert resp.status == 200
    ctx = agent.billed[0]
    assert ctx is not None
    return ctx.user_id


@pytest.mark.parametrize("key", ["current-key", "old-key"])
async def test_valid_server_key_bills_portal_user(key: str) -> None:
    assert await _billed_user({"Authorization": f"Bearer {key}"}) == "portal:alice"


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}])
async def test_user_field_is_ignored_without_valid_key(headers: dict[str, str]) -> None:
    assert await _billed_user(headers) == "api:anonymous"
