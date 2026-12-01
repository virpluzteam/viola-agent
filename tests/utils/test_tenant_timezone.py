"""Tests for tenant timezone startup helper."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

from viola.config.schema import Config
from viola.utils.tenant_timezone import apply_tenant_timezone_from_identity


class _Handler(BaseHTTPRequestHandler):
    payload: dict = {"tenant_timezone": "America/New_York"}

    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(self.__class__.payload).encode("utf-8"))

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return


@pytest.fixture
def identity_server(monkeypatch: pytest.MonkeyPatch):
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    monkeypatch.setenv("IDENTITY_SERVICE_INTERNAL_URL", f"http://127.0.0.1:{port}")
    monkeypatch.delenv("INTERNAL_SECRET", raising=False)
    yield server
    server.shutdown()


def test_apply_tenant_timezone_from_identity_success(identity_server) -> None:
    config = Config(agents={"defaults": {"model": "test/model"}}, channels={"transcription_provider": "uniapi"})
    config.agents.defaults.timezone = "UTC"
    updated = apply_tenant_timezone_from_identity(config)
    assert updated.agents.defaults.timezone == "America/New_York"


def test_apply_tenant_timezone_from_identity_keeps_default_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IDENTITY_SERVICE_INTERNAL_URL", "http://127.0.0.1:1")
    config = Config(agents={"defaults": {"model": "test/model"}}, channels={"transcription_provider": "uniapi"})
    config.agents.defaults.timezone = "Asia/Hong_Kong"
    updated = apply_tenant_timezone_from_identity(config)
    assert updated.agents.defaults.timezone == "Asia/Hong_Kong"
