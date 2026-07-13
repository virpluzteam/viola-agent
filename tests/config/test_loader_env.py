"""Tests for config loader environment overrides."""

from __future__ import annotations

from pathlib import Path

import pytest

from viola.config.loader import load_config
from viola.config.schema import Config

_MISSING_CONFIG = Path("/tmp/viola-test-missing-config.json")


@pytest.fixture
def clean_agent_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "VIOLA_AGENTS__DEFAULTS__MODEL",
        "VIOLA_AGENTS__DEFAULTS__PROVIDER",
        "VIOLA_AGENTS__DEFAULTS__TIMEZONE",
        "VIOLA_AGENTS__DEFAULTS__PER_USER_WORKSPACES",
        "VIOLA_AGENTS__DEFAULTS__PER_USER_WORKSPACE_ROOT",
    ):
        monkeypatch.delenv(key, raising=False)


def test_timezone_env_override(clean_agent_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIOLA_AGENTS__DEFAULTS__TIMEZONE", "Asia/Hong_Kong")
    config = load_config(_MISSING_CONFIG)
    assert config.agents.defaults.timezone == "Asia/Hong_Kong"


def test_timezone_env_strips_quotes(clean_agent_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIOLA_AGENTS__DEFAULTS__TIMEZONE", '"Asia/Hong_Kong"')
    config = load_config(_MISSING_CONFIG)
    assert config.agents.defaults.timezone == "Asia/Hong_Kong"


def test_invalid_timezone_env_is_ignored(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIOLA_AGENTS__DEFAULTS__TIMEZONE", "Not/A/Timezone")
    config = load_config(_MISSING_CONFIG)
    assert config.agents.defaults.timezone == Config().agents.defaults.timezone


def test_per_user_workspaces_env_override(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text('{"agents": {"defaults": {"perUserWorkspaces": false}}}', encoding="utf-8")
    monkeypatch.setenv("VIOLA_AGENTS__DEFAULTS__PER_USER_WORKSPACES", "true")
    config = load_config(config_path)
    assert config.agents.defaults.per_user_workspaces is True


def test_per_user_workspace_root_env_override(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIOLA_AGENTS__DEFAULTS__PER_USER_WORKSPACE_ROOT", "/data/users")
    config = load_config(_MISSING_CONFIG)
    assert config.agents.defaults.per_user_workspace_root == "/data/users"
