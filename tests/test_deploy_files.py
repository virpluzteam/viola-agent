"""Deployment files stay consistent with the code (compose, Caddyfile)."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from viola.api import twilio_webhook

_REPO = Path(__file__).resolve().parent.parent


def _compose() -> dict:
    return yaml.safe_load((_REPO / "docker-compose.yml").read_text(encoding="utf-8"))


def test_agent_port_is_local_only_by_default() -> None:
    ports = _compose()["services"]["viola"]["ports"]
    assert ports == ["${VIOLA_BIND:-127.0.0.1}:${VIOLA_PORT:-8900}:8900"]


def test_caddy_is_opt_in() -> None:
    caddy = _compose()["services"]["caddy"]
    assert caddy["profiles"] == ["caddy"]
    assert caddy["cap_drop"] == ["ALL"] and caddy["cap_add"] == ["NET_BIND_SERVICE"]


def test_caddy_publishes_the_twilio_routes_and_nothing_else_by_default() -> None:
    caddyfile = (_REPO / "infra" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    public = re.search(r"@twilio path (.+)", caddyfile).group(1).split()
    assert public == ["/twilio/*", "/health"]
    for route in (twilio_webhook.WEBHOOK_PATH, twilio_webhook.STATUS_PATH):
        assert route.startswith("/twilio/")
    # /v1/* only behind the explicit switch; everything else is a 404.
    assert 'expression {env.VIOLA_PUBLIC_API} == "true"' in caddyfile
    assert re.search(r"handle \{\s*respond 404\s*\}", caddyfile)


def test_caddy_never_gets_an_empty_domain() -> None:
    # Caddy ignores {$VIOLA_DOMAIN:default} when the variable is set but empty, and an empty
    # site address turns the whole block into (invalid) global options.
    domain = _compose()["services"]["caddy"]["environment"]["VIOLA_DOMAIN"]
    match = re.fullmatch(r"\$\{VIOLA_DOMAIN:-(.+)\}", domain)
    assert match and match.group(1).strip()
