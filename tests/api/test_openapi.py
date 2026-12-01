"""The OpenAPI document (``viola.api.openapi``) must match the code that serves the API."""

from __future__ import annotations

import json
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from viola.api import openapi, server
from viola.api.server import create_app
from viola.infra.redis import guards, reset_redis, set_redis
from viola.notify import service as notify_service

KEY = "openapi-test-key"
AUTH = {"Authorization": f"Bearer {KEY}"}
DOC = Path(__file__).resolve().parents[2] / "docs" / "openapi.json"
METHODS = {"get", "post", "put", "patch", "delete"}


class _Agent:
    async def process_direct(self, **kwargs):
        return SimpleNamespace(content="hello", media=[], metadata={})


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC123")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "token")
    monkeypatch.setenv("VIOLA_API_SERVER_KEY", KEY)
    monkeypatch.delenv("APP_ENV", raising=False)
    set_redis(None)
    guards.reset_memory_guards()
    yield
    reset_redis()


@pytest_asyncio.fixture
async def client():
    c = TestClient(TestServer(create_app(_Agent(), model_name="test-model")))
    await c.start_server()
    yield c
    await c.close()


def _operations(spec: dict) -> set[tuple[str, str]]:
    return {
        (method.upper(), path)
        for path, item in spec["paths"].items()
        for method in item
        if method in METHODS
    }


# --- the document itself ------------------------------------------------------


def test_document_is_valid_openapi_31() -> None:
    validator = pytest.importorskip("openapi_spec_validator")
    validator.validate(openapi.build_openapi())


def test_committed_document_is_up_to_date() -> None:
    assert DOC.read_text(encoding="utf-8") == openapi.render_openapi(), (
        "docs/openapi.json is out of date: run `viola openapi --output docs/openapi.json`"
    )


def test_cli_prints_the_document() -> None:
    from typer.testing import CliRunner

    from viola.cli.commands import app

    result = CliRunner().invoke(app, ["openapi"])
    assert result.exit_code == 0
    assert json.loads(result.output) == openapi.build_openapi()


# --- routes -------------------------------------------------------------------


def test_every_served_route_is_documented_and_nothing_else() -> None:
    app = create_app(_Agent())
    served = {
        (route.method, route.resource.canonical)
        for route in app.router.routes()
        if route.method != "HEAD"  # aiohttp adds HEAD for every GET
    }
    assert served == _operations(openapi.build_openapi())


def test_v1_operations_need_the_server_key_except_media() -> None:
    spec = openapi.build_openapi()
    for method, path in _operations(spec):
        security = spec["paths"][path][method.lower()]["security"]
        if path.startswith("/v1/") and path != "/v1/media/{token}":
            assert security == [{"serverKey": []}], (method, path)
        else:
            assert security != [{"serverKey": []}], (method, path)


# --- /v1/notify follows viola.notify.service -----------------------------------


def test_notify_statuses_match_the_service() -> None:
    assert set(get_args(openapi.NotifyStatus)) == set(notify_service.HTTP_STATUS)
    responses = openapi.build_openapi()["paths"]["/v1/notify"]["post"]["responses"]
    for result, http in notify_service.HTTP_STATUS.items():
        assert str(http) in responses
        assert result in responses[str(http)]["description"]


def test_notify_response_has_exactly_the_returned_fields() -> None:
    returned = {f.name for f in fields(notify_service.NotifyResult)} - {"rendered"}
    assert set(openapi.NotifyResponse.model_fields) == returned
    sample = notify_service.NotifyResult(status=notify_service.SENT, idempotency_key="k")
    openapi.NotifyResponse.model_validate(sample.to_dict())


def test_limits_come_from_the_code() -> None:
    request = openapi.ChatCompletionRequest.model_json_schema()
    assert request["properties"]["user"]["maxLength"] == server.MAX_ID_LENGTH
    text = openapi.render_openapi()
    assert f"may make {server.PORTAL_RATE_LIMIT_MAX} requests" in text


# --- real responses match the response models ---------------------------------


async def test_chat_completion_matches_the_model(client: TestClient) -> None:
    body = {"user": "u1", "messages": [{"role": "user", "content": "hi"}]}
    openapi.ChatCompletionRequest.model_validate(body)
    resp = await client.post("/v1/chat/completions", json=body, headers=AUTH)
    assert resp.status == 200
    payload = await resp.json()
    openapi.ChatCompletionResponse.model_validate(payload)


def test_chat_completion_with_media_matches_the_model(tmp_path: Path) -> None:
    attachment = tmp_path / "report.pdf"
    attachment.write_bytes(b"%PDF-1.4")
    payload = server._chat_completion_response(
        "here", "m", [str(attachment)], metadata={"k": "v"}, usage={"prompt_tokens": 3}
    )
    parsed = openapi.ChatCompletionResponse.model_validate(payload)
    assert parsed.choices[0].message.media[0].filename == "report.pdf"


def test_stream_chunks_match_the_model() -> None:
    for chunk in (server._sse_chunk("hi", "m", "c1"), server._sse_chunk("", "m", "c1", "stop")):
        data = chunk.decode().removeprefix("data: ").strip()
        openapi.ChatCompletionChunk.model_validate_json(data)


async def test_models_health_and_errors_match_the_models(client: TestClient) -> None:
    resp = await client.get("/v1/models", headers=AUTH)
    openapi.ModelList.model_validate(await resp.json())
    resp = await client.get("/health")
    openapi.HealthResponse.model_validate(await resp.json())
    resp = await client.get("/v1/models")
    assert resp.status == 401
    openapi.ErrorResponse.model_validate(await resp.json())
