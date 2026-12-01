"""Shared fixtures: isolated data dir, in-memory guards, and a fake Twilio (never real)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from viola.infra.redis import guards, reset_redis, set_redis
from viola.notify.catalog import save_sid_map


@pytest.fixture(autouse=True)
def notify_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("VIOLA_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("VIOLA_DB_PATH", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    set_redis(None)
    guards.reset_memory_guards()
    yield tmp_path
    reset_redis()


@dataclass
class FakeTwilio:
    texts: list[tuple[str, str]] = field(default_factory=list)
    templates: list[tuple[str, dict, str]] = field(default_factory=list)
    fail: bool = False

    @property
    def calls(self) -> int:
        return len(self.texts) + len(self.templates)


@pytest.fixture
def twilio(monkeypatch: pytest.MonkeyPatch) -> FakeTwilio:
    from viola.api import whatsapp_response_template as tpl

    fake = FakeTwilio()

    async def _text(body, recipient, **_kw):
        if fake.fail:
            return tpl.TwilioHttpResult({"status": "error", "message": "boom"}, 500)
        fake.texts.append((recipient, body))
        return tpl.TwilioHttpResult({"status": "success", "sids": [f"SM{fake.calls}"]}, 200)

    async def _template(content_sid, variables, recipient):
        if fake.fail:
            return tpl.TwilioHttpResult({"status": "error", "message": "boom"}, 500)
        fake.templates.append((content_sid, dict(variables or {}), recipient))
        return tpl.TwilioHttpResult({"status": "success", "sids": [f"SM{fake.calls}"]}, 200)

    monkeypatch.setattr(tpl, "send_whatsapp_message_back", _text)
    monkeypatch.setattr(tpl, "send_whatsapp_template_message_back", _template)
    return fake


@pytest.fixture
def approved_templates() -> dict:
    data = {
        "reminder:en": {"sid": "HX" + "a" * 32, "status": "approved"},
        "reminder:zh_HK": {"sid": "HX" + "b" * 32, "status": "pending"},
        "welcome_message:en": {"sid": "HX" + "c" * 32, "status": "approved"},
        "follow_up:en": {"sid": "HX" + "d" * 32, "status": "rejected"},
    }
    save_sid_map(data)
    return data
