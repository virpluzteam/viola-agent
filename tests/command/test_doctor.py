"""``viola doctor``: every check is read-only and reports ok / warn / fail / skip."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from viola.cli.doctor import FAIL, OK, SKIP, WARN, Check, Doctor, has_failures
from viola.config.schema import BackendAuthConfig, MCPServerConfig, ProfilesConfig
from viola.notify.catalog import load_catalogue, map_key
from viola.settings import Settings

SID = "AC" + "1" * 32
NUMBER = "+85212345678"


@pytest.fixture(autouse=True)
def _data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("VIOLA_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("BILLING_OUTBOX_PATH", raising=False)
    monkeypatch.setattr("viola.config.loader._current_config_path", None)
    return tmp_path


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_env": "production",
        "twilio_account_sid": SID,
        "twilio_auth_token": "token",
        "twilio_whatsapp_number": f"whatsapp:{NUMBER}",
        "public_base_url": "https://agent.example.com",
        "llm_provider": "openrouter",
        "llm_api_key": "sk-test",
        "llm_model_default": "openai/gpt-4o-mini",
        "llm_model_transcription": "openai/gpt-4o-audio-preview",
        "redis_url": "redis://redis:6379/0",
    }
    values.update(overrides)
    return Settings.model_construct(**values)


def _config(
    profiles: dict[str, Any] | None = None,
    mcp: dict[str, Any] | None = None,
    backend_auth: dict[str, Any] | None = None,
) -> Any:
    return SimpleNamespace(
        workspace_path=Path(os.environ["VIOLA_DATA_DIR"]) / "workspace",
        agents=SimpleNamespace(defaults=SimpleNamespace(disabled_skills=[])),
        profiles=ProfilesConfig.model_validate(profiles or {}),
        tools=SimpleNamespace(
            mcp_servers={k: MCPServerConfig.model_validate(v) for k, v in (mcp or {}).items()},
            backend_auth=BackendAuthConfig.model_validate(backend_auth or {}),
        ),
    )


class FakeServices:
    """Answers the URLs doctor calls; override attributes to simulate failures."""

    def __init__(self) -> None:
        self.account = (200, {"status": "active"})
        self.numbers: list[dict[str, Any]] = [{"phone_number": NUMBER}]
        self.service = (200, {"friendly_name": "Support"})
        self.approval: dict[str, str] = {}
        self.llm = (200, {"choices": [{"message": {"content": "ok"}}]})
        self.billing_health = 200
        self.public = 200
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        url = str(request.url)
        host = request.url.host
        if host == "api.twilio.com" and url.endswith(f"/Accounts/{SID}.json"):
            return httpx.Response(self.account[0], json=self.account[1])
        if host == "api.twilio.com" and "/IncomingPhoneNumbers.json" in url:
            return httpx.Response(200, json={"incoming_phone_numbers": self.numbers})
        if host == "messaging.twilio.com":
            return httpx.Response(self.service[0], json=self.service[1])
        if host == "content.twilio.com" and url.endswith("/ApprovalRequests"):
            sid = request.url.path.split("/")[3]
            status = self.approval.get(sid)
            if status is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"whatsapp": {"status": status}})
        if url.endswith("/chat/completions"):
            return httpx.Response(self.llm[0], json=self.llm[1])
        if host == "billing.test":
            return httpx.Response(self.billing_health)
        if host == "agent.example.com":
            return httpx.Response(self.public, text="ok")
        raise AssertionError(f"unexpected request {request.method} {url}")


def _run(
    services: FakeServices,
    settings: Settings | None = None,
    *,
    config: Any = None,
    redis_error: Exception | None = None,
    check_public: bool = False,
) -> list[Check]:
    def ping(_url: str) -> None:
        if redis_error is not None:
            raise redis_error

    with httpx.Client(transport=httpx.MockTransport(services)) as http:
        return Doctor(
            settings or _settings(),
            http,
            check_public=check_public,
            load_config=lambda: config if config is not None else _config(),
            ping_redis=ping,
        ).run()


def _find(results: list[Check], section: str, name: str) -> Check:
    for r in results:
        if r.section == section and r.name == name:
            return r
    raise AssertionError(f"no {section}/{name} in {results}")


def _approve_all(data_dir: Path, services: FakeServices, status: str = "approved") -> None:
    sid_map = {}
    for n, (template_id, template) in enumerate(load_catalogue().items()):
        for m, locale in enumerate(template.locales):
            sid = f"HX{n + 1:015d}{m + 1:015d}"
            sid_map[map_key(template_id, locale)] = {"sid": sid, "status": "unknown"}
            services.approval[sid] = status
    (data_dir / "content_sid_map.json").write_text(json.dumps(sid_map))


# -- happy path ----------------------------------------------------------------


def test_everything_working(_data_dir: Path) -> None:
    services = FakeServices()
    _approve_all(_data_dir, services)
    results = _run(services)

    assert not has_failures(results)
    assert not [r for r in results if r.status == WARN], results
    assert _find(results, "Twilio", "credentials").status == OK
    assert _find(results, "Twilio", "number").status == OK
    assert _find(results, "Twilio", "templates").status == OK
    assert _find(results, "LLM", "credentials").status == OK
    assert _find(results, "LLM", "chat model").status == OK
    assert _find(results, "Redis", "connection").status == OK
    assert _find(results, "Billing", "service").status == SKIP
    assert _find(results, "Public URL", "webhook").status == SKIP
    assert _find(results, "Config", "whatsapp tools").detail == "none (chat only)"


def test_doctor_is_read_only(_data_dir: Path) -> None:
    services = FakeServices()
    _approve_all(_data_dir, services, status="pending")
    before = (_data_dir / "content_sid_map.json").read_text()
    _run(services)
    assert (_data_dir / "content_sid_map.json").read_text() == before
    assert all(req.method == "GET" or req.url.path.endswith("/chat/completions")
               for req in services.calls)


def test_llm_request_is_tiny_and_authenticated() -> None:
    services = FakeServices()
    _run(services)
    (req,) = [r for r in services.calls if r.url.path.endswith("/chat/completions")]
    assert str(req.url) == "https://openrouter.ai/api/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer sk-test"
    body = json.loads(req.content)
    assert body["model"] == "openai/gpt-4o-mini"
    assert body["max_tokens"] == 16


# -- settings -------------------------------------------------------------------


def test_missing_required_settings_fail() -> None:
    results = _run(FakeServices(), _settings(llm_model_default="", redis_url=""))
    problems = [r.detail for r in results if r.section == "Settings" and r.status == FAIL]
    assert any("LLM_MODEL_DEFAULT" in p for p in problems)
    assert any("REDIS_URL" in p for p in problems)
    assert has_failures(results)


@pytest.mark.parametrize(
    ("url", "status"),
    [
        ("https://agent.example.com", OK),
        ("https://agent.example.com/", WARN),
        ("https://agent.example.com/twilio/webhook", WARN),
        ("http://agent.example.com", WARN),
        ("agent.example.com", FAIL),
    ],
)
def test_public_base_url_format(url: str, status: str) -> None:
    results = _run(FakeServices(), _settings(public_base_url=url))
    assert _find(results, "Settings", "PUBLIC_BASE_URL").status == status


# -- Twilio ---------------------------------------------------------------------


def test_twilio_off_is_skipped() -> None:
    services = FakeServices()
    results = _run(services, _settings(twilio_account_sid="", twilio_auth_token=""))
    assert _find(results, "Twilio", "credentials").status == SKIP
    assert not [r for r in services.calls if "twilio.com" in r.url.host]


def test_twilio_bad_credentials_stop_further_twilio_checks() -> None:
    services = FakeServices()
    services.account = (401, {"message": "Authenticate"})
    results = _run(services)
    assert _find(results, "Twilio", "credentials").status == FAIL
    assert [r.name for r in results if r.section == "Twilio"] == ["credentials"]


def test_twilio_suspended_account_fails() -> None:
    services = FakeServices()
    services.account = (200, {"status": "suspended"})
    assert "suspended" in _find(_run(services), "Twilio", "credentials").detail


def test_number_not_on_account_warns() -> None:
    services = FakeServices()
    services.numbers = []
    assert _find(_run(services), "Twilio", "number").status == WARN


def test_sandbox_number_warns_without_lookup() -> None:
    services = FakeServices()
    results = _run(services, _settings(twilio_whatsapp_number="whatsapp:+14155238886"))
    assert "sandbox" in _find(results, "Twilio", "number").detail
    assert not [r for r in services.calls if "IncomingPhoneNumbers" in str(r.url)]


def test_missing_messaging_service_fails() -> None:
    services = FakeServices()
    services.service = (404, {})
    results = _run(services, _settings(twilio_service_sid="MG" + "2" * 32))
    assert _find(results, "Twilio", "messaging service").status == FAIL


def test_unreachable_number_lookup_does_not_hide_other_twilio_checks() -> None:
    services = FakeServices()
    real = services.__call__

    def flaky(request: httpx.Request) -> httpx.Response:
        if "IncomingPhoneNumbers" in str(request.url):
            raise httpx.ConnectTimeout("timed out", request=request)
        return real(request)

    results = _run(flaky, _settings(twilio_service_sid="MG" + "2" * 32))
    assert _find(results, "Twilio", "number").status == FAIL
    assert "cannot reach Twilio" in _find(results, "Twilio", "number").detail
    assert _find(results, "Twilio", "messaging service").status == OK
    assert _find(results, "Twilio", "templates").status == WARN


def test_templates_not_created_warn() -> None:
    check = _find(_run(FakeServices()), "Twilio", "templates")
    assert check.status == WARN
    assert "0/" in check.detail and "viola templates sync" in check.detail


# -- LLM --------------------------------------------------------------------------


def test_llm_key_rejected() -> None:
    services = FakeServices()
    services.llm = (401, {"error": {"message": "No auth credentials found"}})
    results = _run(services)
    assert _find(results, "LLM", "credentials").status == FAIL
    assert "No auth credentials" in _find(results, "LLM", "credentials").detail
    assert _find(results, "LLM", "chat model").status == SKIP


def test_llm_bad_model_keeps_credentials_ok() -> None:
    services = FakeServices()
    services.llm = (400, {"error": {"message": "not a valid model ID"}})
    results = _run(services)
    assert _find(results, "LLM", "credentials").status == OK
    model = _find(results, "LLM", "chat model")
    assert model.status == FAIL and "LLM_MODEL_DEFAULT" in model.detail


def test_llm_secret_never_in_output() -> None:
    services = FakeServices()
    services.llm = (401, {"error": {"message": "bad key"}})
    results = _run(services, _settings(llm_api_key="sk-super-secret"))
    assert "sk-super-secret" not in json.dumps([r.to_dict() for r in results])


def test_missing_transcription_model_warns() -> None:
    results = _run(FakeServices(), _settings(llm_model_transcription=""))
    assert _find(results, "LLM", "transcription model").status == WARN


# -- Billing ----------------------------------------------------------------------


def _billing(**overrides: Any) -> Settings:
    return _settings(
        billing_service_url="https://billing.test",
        billing_service_token="t",
        billing_tenant_id="tenant",
        billing_consumer="viola",
        llm_api_key_id="key-1",
        **overrides,
    )


def test_billing_reachable_and_outbox_clean() -> None:
    results = _run(FakeServices(), _billing())
    assert _find(results, "Billing", "service").status == OK
    assert _find(results, "Billing", "records").status == OK


def test_billing_without_health_endpoint_is_reachable() -> None:
    services = FakeServices()
    services.billing_health = 404
    assert _find(_run(services, _billing()), "Billing", "service").status == OK


def test_billing_down_fails() -> None:
    services = FakeServices()
    services.billing_health = 503
    assert _find(_run(services, _billing()), "Billing", "service").status == FAIL


def test_billing_rejected_records_warn(_data_dir: Path) -> None:
    db = sqlite3.connect(_data_dir / "billing_outbox.db")
    db.execute("CREATE TABLE outbox (key TEXT PRIMARY KEY, body TEXT NOT NULL, "
               "error TEXT, rejected INTEGER DEFAULT 0)")
    db.execute("INSERT INTO outbox VALUES ('a', '{}', 'bad token', 1)")
    db.execute("INSERT INTO outbox VALUES ('b', '{}', NULL, 0)")
    db.commit()
    db.close()
    check = _find(_run(FakeServices(), _billing()), "Billing", "records")
    assert check.status == WARN and "1 rejected" in check.detail


def test_partial_billing_is_a_settings_failure_only() -> None:
    results = _run(FakeServices(), _settings(billing_service_url="https://billing.test"))
    assert any("Billing is partly configured" in r.detail for r in results if r.status == FAIL)
    assert not [r for r in results if r.section == "Billing"]


# -- Redis / public URL / config ----------------------------------------------------


def test_redis_unreachable_fails() -> None:
    results = _run(FakeServices(), redis_error=ConnectionError("Connection refused"))
    check = _find(results, "Redis", "connection")
    assert check.status == FAIL and "Connection refused" in check.detail


def test_redis_optional_in_development() -> None:
    results = _run(FakeServices(), _settings(app_env="development", redis_url=""))
    assert _find(results, "Redis", "connection").status == WARN


def test_public_url_checked_only_when_asked() -> None:
    services = FakeServices()
    assert _find(_run(services, check_public=True), "Public URL", "webhook").status == OK
    services.public = 502
    assert _find(_run(services, check_public=True), "Public URL", "webhook").status == FAIL


def test_high_risk_tools_listed() -> None:
    config = _config(
        profiles={"whatsapp": {"tools": ["web_search", "exec"]}, "portal": {"tools": ["mcp:crm:*"]}},
        mcp={"crm": {"command": "crm-mcp"}},
    )
    results = _run(FakeServices(), config=config)
    wa = _find(results, "Config", "whatsapp tools")
    assert wa.status == WARN and "high-risk: exec" in wa.detail
    assert _find(results, "Config", "portal tools").status == WARN
    assert "crm" in _find(results, "Config", "MCP servers").detail


def _shared_skill(data_dir: Path, name: str, *, always: bool) -> None:
    path = data_dir / "skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"---\nname: {name}\nalways: {str(always).lower()}\n---\nBody")


def test_shared_skills_listed(_data_dir: Path) -> None:
    check = _find(_run(FakeServices()), "Config", "shared skills")
    assert check.status == OK and "not present" in check.detail

    (_data_dir / "skills").mkdir()
    assert _find(_run(FakeServices()), "Config", "shared skills").status == WARN  # wrong mount

    _shared_skill(_data_dir, "dn-al", always=True)
    check = _find(_run(FakeServices()), "Config", "shared skills")
    assert check.status == OK and "dn-al" in check.detail

    _shared_skill(_data_dir, "on-demand", always=False)
    check = _find(_run(FakeServices()), "Config", "shared skills")
    assert check.status == WARN and "in full: on-demand" in check.detail


def test_backend_sign_in_listed() -> None:
    for auth, status in (({"tokenUrl": "http://backend/token"}, OK), ({}, WARN)):
        config = _config(backend_auth={"servers": ["bookings"], "secret": "s3cret", **auth})
        with httpx.Client(transport=httpx.MockTransport(FakeServices())) as http:
            results = Doctor(
                _settings(), http, load_config=lambda c=config: c, ping_redis=lambda _u: None
            ).run()
        check = _find(results, "Config", "backend sign-in")
        assert check.status == status and "bookings" in check.detail
        assert "s3cret" not in str(results)


def test_broken_config_fails() -> None:
    def boom() -> Any:
        raise ValueError("Invalid JSON")

    with httpx.Client(transport=httpx.MockTransport(FakeServices())) as http:
        results = Doctor(_settings(), http, load_config=boom, ping_redis=lambda _u: None).run()
    assert _find(results, "Config", "config.json").status == FAIL


def test_one_crashing_check_does_not_hide_the_others() -> None:
    def crash(_req: httpx.Request) -> httpx.Response:
        raise RuntimeError("boom")

    with httpx.Client(transport=httpx.MockTransport(crash)) as http:
        results = Doctor(_settings(), http, load_config=_config, ping_redis=lambda _u: None).run()
    assert _find(results, "Twilio", "check").status == FAIL
    assert _find(results, "Redis", "connection").status == OK
