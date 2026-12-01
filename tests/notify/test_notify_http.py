"""POST /v1/notify, webhook → window, cron → notify.send, templates sync/status."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from viola.api import twilio_webhook
from viola.api.server import create_app
from viola.api.twilio_webhook import _twilio_signature
from viola.notify import store, window
from viola.notify.catalog import load_sid_map, save_sid_map
from viola.notify.twilio_content import ContentClient, refresh_status, sync_templates

NUMBER = "+85212345678"
KEY = "server-key-1"
OLD_KEY = "server-key-0"


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("VIOLA_API_SERVER_KEY", KEY)
    monkeypatch.setenv("VIOLA_API_SERVER_KEY_PREVIOUS", OLD_KEY)
    for name in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "PUBLIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


@pytest_asyncio.fixture
async def client():
    agent = SimpleNamespace(process_direct=AsyncMock(return_value=SimpleNamespace(content="ok")))
    c = TestClient(TestServer(create_app(agent)))
    await c.start_server()
    yield c
    await c.close()


def _auth(key: str = KEY) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


# --- /v1/notify --------------------------------------------------------------


async def test_notify_404_without_server_key_configured(client, monkeypatch) -> None:
    monkeypatch.delenv("VIOLA_API_SERVER_KEY")
    monkeypatch.delenv("VIOLA_API_SERVER_KEY_PREVIOUS")
    resp = await client.post("/v1/notify", json={"to": NUMBER}, headers=_auth())
    assert resp.status == 404


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"X-Key": KEY}])
async def test_notify_401_bad_or_missing_key(client, twilio, headers) -> None:
    resp = await client.post(
        "/v1/notify", json={"to": NUMBER, "fallback_text": "hi", "idempotency_key": "k"},
        headers=headers,
    )
    assert resp.status == 401
    assert twilio.calls == 0


async def test_notify_400_missing_idempotency_key(client, twilio) -> None:
    resp = await client.post("/v1/notify", json={"to": NUMBER, "fallback_text": "hi"},
                             headers=_auth())
    assert resp.status == 400
    assert "idempotency_key" in (await resp.json())["reason"]


async def test_notify_400_bad_json(client) -> None:
    resp = await client.post("/v1/notify", data="not json", headers=_auth())
    assert resp.status == 400


async def test_notify_200_text_in_window_previous_key_works(client, twilio) -> None:
    await window.record_inbound(NUMBER)
    resp = await client.post(
        "/v1/notify", json={"to": NUMBER, "fallback_text": "hi", "idempotency_key": "k"},
        headers=_auth(OLD_KEY),
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "sent" and data["mode"] == "text"
    assert data["message_sids"] == ["SM1"]


async def test_notify_200_template_outside_window(client, twilio, approved_templates) -> None:
    resp = await client.post(
        "/v1/notify",
        json={"to": NUMBER, "template_id": "welcome_message", "idempotency_key": "k",
              "variables": {"customer_name": "Ada", "company_name": "Acme"}},
        headers=_auth(),
    )
    assert resp.status == 200
    assert (await resp.json())["mode"] == "template"
    assert twilio.templates[0][1] == {"1": "Ada", "2": "Acme"}


async def test_notify_422_template_required(client, twilio) -> None:
    resp = await client.post(
        "/v1/notify", json={"to": NUMBER, "fallback_text": "hi", "idempotency_key": "k"},
        headers=_auth(),
    )
    assert resp.status == 422
    data = await resp.json()
    assert data["status"] == "template_required" and data["reason"]
    assert twilio.calls == 0


async def test_notify_502_twilio_error(client, twilio) -> None:
    await window.record_inbound(NUMBER)
    twilio.fail = True
    resp = await client.post(
        "/v1/notify", json={"to": NUMBER, "fallback_text": "hi", "idempotency_key": "k"},
        headers=_auth(),
    )
    assert resp.status == 502
    assert (await resp.json())["status"] == "twilio_error"


async def test_notify_409_and_replay(client, twilio) -> None:
    await window.record_inbound(NUMBER)
    body = {"to": NUMBER, "fallback_text": "hi", "idempotency_key": "k"}
    first = await client.post("/v1/notify", json=body, headers=_auth())
    again = await client.post("/v1/notify", json=body, headers=_auth())
    changed = await client.post("/v1/notify", json={**body, "fallback_text": "other"},
                                headers=_auth())
    assert first.status == again.status == 200
    assert (await again.json())["replayed"] is True
    assert changed.status == 409
    assert twilio.calls == 1


async def test_notify_503_when_redis_unavailable_in_production(client, twilio, monkeypatch):
    from viola.infra.redis import set_redis

    class _Broken:
        async def get(self, *_a, **_kw):
            raise ConnectionError("down")

    monkeypatch.setenv("APP_ENV", "production")
    set_redis(_Broken())
    resp = await client.post(
        "/v1/notify", json={"to": NUMBER, "fallback_text": "hi", "idempotency_key": "k"},
        headers=_auth(),
    )
    assert resp.status == 503
    assert store.get("k").status == store.FAILED  # can be retried later
    assert twilio.calls == 0


# --- inbound webhook records the window ------------------------------------


async def test_inbound_webhook_opens_window(monkeypatch, twilio) -> None:
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC123")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "tok")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://agent.example.com")
    monkeypatch.setattr(
        twilio_webhook, "ingest_twilio_media_lines", AsyncMock(side_effect=lambda t, _d: (t, []))
    )
    from viola.api import whatsapp_response_template as tpl

    monkeypatch.setattr(tpl, "send_typing_indicator", AsyncMock(return_value=True))
    agent = SimpleNamespace(process_direct=AsyncMock(return_value=SimpleNamespace(content="ok")))
    c = TestClient(TestServer(create_app(agent)))
    await c.start_server()
    try:
        form = {"MessageSid": "SM9", "From": f"whatsapp:{NUMBER}", "Body": "hi"}
        bad = await c.post("/twilio/webhook", data=form, headers={"X-Twilio-Signature": "x"})
        assert bad.status == 403
        assert await window.window_open(NUMBER) is False  # unsigned requests do not count

        sig = _twilio_signature("tok", "https://agent.example.com/twilio/webhook", form)
        resp = await c.post("/twilio/webhook", data=form, headers={"X-Twilio-Signature": sig})
        assert resp.status == 202
        assert await window.window_open(NUMBER) is True
        for task in list(c.app[twilio_webhook._TASKS_KEY]):
            await task
    finally:
        await c.close()


# --- cron and heartbeat go through notify.send ------------------------------


def _serve(tmp_path: Path):
    from viola.config.schema import Config
    from viola.cron.service import CronService

    config = Config.model_validate({
        "agents": {"defaults": {"model": "test/model", "workspace": str(tmp_path / "ws")}},
        "channels": {"transcriptionProvider": "openrouter"},
        "api": {"backgroundTasks": True},
    })
    cron = CronService(tmp_path / "cron" / "jobs.json")
    agent = MagicMock()
    agent.cron_service = cron
    agent._workspace_runtimes = {}
    agent.process_direct = AsyncMock(return_value=SimpleNamespace(content="Time for your call!"))
    return config, agent, cron


async def _run_cron(tmp_path, monkeypatch, session_manager):
    from viola.cron.types import CronJob, CronJobState, CronPayload, CronSchedule
    from viola.runtime.background_tasks import install_api_background_tasks

    monkeypatch.setattr("viola.utils.evaluator.evaluate_response", AsyncMock(return_value=True))
    config, agent, cron = _serve(tmp_path)
    install_api_background_tasks(config, agent, session_manager)
    job = CronJob(
        id="job1",
        name="call",
        schedule=CronSchedule(kind="every", every_ms=60_000),
        payload=CronPayload(message="call the dentist", deliver=True, channel="api",
                            to="85212345678", session_key=f"wa:{NUMBER}"),
        state=CronJobState(next_run_at_ms=1_700_000_000_000),
    )
    await cron.on_job(job)
    await cron.on_job(job)  # the same scheduled run again (e.g. a retry or second process)
    return job


async def test_cron_in_window_sends_text_once(tmp_path, monkeypatch, twilio) -> None:
    await window.record_inbound(NUMBER)
    sessions = MagicMock()
    await _run_cron(tmp_path, monkeypatch, sessions)
    assert twilio.texts == [(f"whatsapp:{NUMBER}", "Time for your call!")]
    record = store.get("cron:job1:1700000000000")
    assert record is not None and record.status == store.SENT
    sessions.get_or_create.return_value.add_message.assert_called_once()


async def test_cron_outside_window_uses_reminder_template(
    tmp_path, monkeypatch, twilio, approved_templates
) -> None:
    await _run_cron(tmp_path, monkeypatch, MagicMock())
    assert twilio.texts == []
    assert twilio.templates == [
        (approved_templates["reminder:en"]["sid"], {"1": "call the dentist"}, f"whatsapp:{NUMBER}")
    ]


async def test_cron_outside_window_without_template_sends_nothing(
    tmp_path, monkeypatch, twilio
) -> None:
    await _run_cron(tmp_path, monkeypatch, MagicMock())
    assert twilio.calls == 0
    assert store.get("cron:job1:1700000000000").status == store.FAILED


async def test_heartbeat_uses_notify_send(monkeypatch, twilio) -> None:
    from viola.runtime import whatsapp_outbound
    from viola.runtime.background_tasks import heartbeat_idempotency_key

    await window.record_inbound(NUMBER)
    key = heartbeat_idempotency_key(f"wa:{NUMBER}", 1800, now=3600.0)
    assert key == f"heartbeat:wa:{NUMBER}:2"
    for _ in range(2):
        assert await whatsapp_outbound.deliver_whatsapp_text(
            "All good", session_key=f"wa:{NUMBER}", idempotency_key=key
        )
    assert twilio.texts == [(f"whatsapp:{NUMBER}", "All good")]


def test_recipient_from_wa_session_key() -> None:
    from viola.runtime.whatsapp_outbound import (
        whatsapp_recipient_for_job,
        whatsapp_recipient_from_session_key,
    )

    assert whatsapp_recipient_from_session_key(f"wa:{NUMBER}") == f"whatsapp:{NUMBER}"
    assert whatsapp_recipient_from_session_key("portal:u:1") is None
    assert whatsapp_recipient_for_job(
        session_key=None, channel_meta={"whatsapp_recipient": "+85211112222"}
    ) == "whatsapp:+85211112222"


# --- viola templates sync / status -----------------------------------------


class _FakeContentApi:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.submitted: list[tuple[str, dict]] = []
        self.status: dict[str, str] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "api.twilio.com":
            return httpx.Response(200, json={"accounts": []})
        if request.method == "POST" and path == "/v1/Content":
            body = json.loads(request.content)
            sid = "HXa" + f"{len(self.created):031x}"
            self.created.append(body)
            self.status[sid] = "unsubmitted"
            return httpx.Response(201, json={"sid": sid})
        if path.endswith("/ApprovalRequests/whatsapp"):
            sid = path.split("/")[3]
            self.submitted.append((sid, json.loads(request.content)))
            self.status[sid] = "received"
            return httpx.Response(201, json={"status": "received"})
        if path.endswith("/ApprovalRequests"):
            sid = path.split("/")[3]
            return httpx.Response(200, json={"whatsapp": {"status": self.status.get(sid)}})
        return httpx.Response(404)


def _content(api: _FakeContentApi) -> ContentClient:
    return ContentClient(httpx.Client(transport=httpx.MockTransport(api)), "AC1", "tok")


def test_templates_sync_creates_submits_and_records_status(notify_env) -> None:
    api = _FakeContentApi()
    reports = sync_templates(_content(api), echo=lambda _m: None)
    assert len(api.created) == 8 and len(api.submitted) == 8
    assert {r.status for r in reports} == {"received"}
    sid_map = load_sid_map()
    assert (notify_env / "content_sid_map.json").is_file()
    entry = sid_map["reminder:en"]
    assert entry["sid"].startswith("HX") and entry["status"] == "received"
    assert entry["friendly_name"] == "reminder_en"
    assert api.submitted[0][1]["category"] == "UTILITY"

    # Second run: nothing new to create or submit.
    sync_templates(_content(api), echo=lambda _m: None)
    assert len(api.created) == 8 and len(api.submitted) == 8


def test_templates_sync_dry_run_calls_nothing() -> None:
    reports = sync_templates(None, dry_run=True, echo=lambda _m: None)
    assert all(r.action == "would create" for r in reports)
    assert load_sid_map() == {}


def test_templates_status_refreshes_map() -> None:
    api = _FakeContentApi()
    sync_templates(_content(api), echo=lambda _m: None, only="reminder")
    sid = load_sid_map()["reminder:en"]["sid"]
    api.status[sid] = "approved"
    reports = {r.key: r for r in refresh_status(_content(api))}
    assert reports["reminder:en"].status == "approved"
    assert reports["welcome_message:en"].status == "not created"
    assert load_sid_map()["reminder:en"]["status"] == "approved"


def test_legacy_string_sid_map_is_read() -> None:
    save_sid_map({"reminder:en": "HX" + "e" * 32})  # type: ignore[dict-item]
    assert load_sid_map()["reminder:en"] == {"sid": "HX" + "e" * 32, "status": "unknown"}


def test_templates_cli_registered() -> None:
    from typer.testing import CliRunner

    from viola.cli.commands import app

    result = CliRunner().invoke(app, ["templates", "sync", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "would create" in result.output
