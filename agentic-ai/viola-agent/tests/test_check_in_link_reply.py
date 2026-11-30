"""WhatsApp check-in replies must include a clickable public origin."""

from __future__ import annotations

from main import _absolute_public_url, _format_check_in_link_reply, _settings


def test_relative_check_in_link_gets_public_origin(monkeypatch):
    monkeypatch.setenv("PUBLIC_URL", "https://dev-egg.virpluz.io")
    monkeypatch.setenv("FRONTEND_PUBLIC_URL", "https://other.example.com")
    _settings.cache_clear()
    try:
        reply = _format_check_in_link_reply("/attendance/out?token=abc", 300)
    finally:
        _settings.cache_clear()
    assert "https://dev-egg.virpluz.io/attendance/out?token=abc" in reply


def test_relative_check_in_link_falls_back_to_frontend_public_url(monkeypatch):
    monkeypatch.setenv("PUBLIC_URL", "")
    monkeypatch.setenv("FRONTEND_PUBLIC_URL", "https://dev-egg.virpluz.io/")
    _settings.cache_clear()
    try:
        url = _absolute_public_url("/attendance/in?token=abc")
    finally:
        _settings.cache_clear()
    assert url == "https://dev-egg.virpluz.io/attendance/in?token=abc"


def test_absolute_check_in_link_is_unchanged(monkeypatch):
    monkeypatch.setenv("PUBLIC_URL", "https://dev-egg.virpluz.io")
    _settings.cache_clear()
    try:
        url = _absolute_public_url("https://already.example.com/attendance/out?token=abc")
    finally:
        _settings.cache_clear()
    assert url == "https://already.example.com/attendance/out?token=abc"
