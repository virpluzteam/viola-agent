"""Tests for config loader environment overrides."""

from __future__ import annotations

from pathlib import Path

import pytest

from viola.config.loader import (
    InvalidTranscriptionProviderError,
    MissingRequiredConfigError,
    load_config,
)
from viola.config.schema import AgentDefaults, Config

_MISSING_CONFIG = Path("/tmp/viola-test-missing-config.json")


@pytest.fixture
def clean_agent_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "LLM_MODEL_DEFAULT",
        "MODEL_PROVIDER_DEFAULT",
        "AGENT_TIMEZONE_DEFAULT",
        "PER_USER_PER_WORKSPACE",
        "OPENROUTER_API_KEY",
        "OPENROUTER_API_BASE",
        "LLM_MODEL_TRANSCRIPTION",
        "TRANSCRIPTION_LANGUAGE",
    ):
        monkeypatch.delenv(key, raising=False)
    # ``agents.defaults.model`` and ``channels.transcription_provider`` are required;
    # the transcription provider follows MODEL_PROVIDER_DEFAULT.
    monkeypatch.setenv("LLM_MODEL_DEFAULT", "test/model")
    monkeypatch.setenv("MODEL_PROVIDER_DEFAULT", "uniapi")


def test_timezone_env_override(clean_agent_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_TIMEZONE_DEFAULT", "Asia/Hong_Kong")
    config = load_config(_MISSING_CONFIG)
    assert config.agents.defaults.timezone == "Asia/Hong_Kong"


def test_timezone_env_strips_quotes(clean_agent_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_TIMEZONE_DEFAULT", '"Asia/Hong_Kong"')
    config = load_config(_MISSING_CONFIG)
    assert config.agents.defaults.timezone == "Asia/Hong_Kong"


def test_invalid_timezone_env_is_ignored(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_TIMEZONE_DEFAULT", "Not/A/Timezone")
    config = load_config(_MISSING_CONFIG)
    assert config.agents.defaults.timezone == AgentDefaults.model_construct().timezone


def test_per_user_workspaces_env_override(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text('{"agents": {"defaults": {"perUserWorkspaces": false}}}', encoding="utf-8")
    monkeypatch.setenv("PER_USER_PER_WORKSPACE", "true")
    config = load_config(config_path)
    assert config.agents.defaults.per_user_workspaces is True


def test_uniapi_base_env_fallback_from_uni_api_base(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENROUTER_API_BASE", "https://openrouter.ai/api/v1")
    config = load_config(_MISSING_CONFIG)
    assert config.providers.uniapi.api_base == "https://openrouter.ai/api/v1"


def test_uniapi_base_env_normalizes_claude_path(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENROUTER_API_BASE", "https://hk.uniapi.io/claude")
    config = load_config(_MISSING_CONFIG)
    assert config.providers.uniapi.api_base == "https://openrouter.ai/api/v1"


def test_uniapi_base_env_normalizes_portal_url(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENROUTER_API_BASE", "https://uniapi.ai")
    config = load_config(_MISSING_CONFIG)
    assert config.providers.uniapi.api_base == "https://openrouter.ai/api/v1"


def test_get_api_base_uniapi_claude_model_uses_v1() -> None:
    config = Config(agents={"defaults": {"model": "test/model"}}, channels={"transcription_provider": "uniapi"})
    config.providers.uniapi.api_base = "https://hk.uniapi.io/claude"
    config.agents.defaults.model = "claude-sonnet-4-6"
    config.agents.defaults.provider = "uniapi"
    assert config.get_api_base("claude-sonnet-4-6") == "https://openrouter.ai/api/v1"


def test_openrouter_env_sets_chat_and_transcription_provider(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setenv("OPENROUTER_API_BASE", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("MODEL_PROVIDER_DEFAULT", "openrouter")
    monkeypatch.setenv("LLM_MODEL_DEFAULT", "z-ai/glm-5.3-flash")
    config_path = tmp_path / "config.json"
    config_path.write_text('{"channels": {"transcriptionProvider": "uniapi"}}', encoding="utf-8")
    config = load_config(config_path)
    assert config.agents.defaults.provider == "openrouter"
    assert config.agents.defaults.model == "z-ai/glm-5.3-flash"
    assert config.providers.openrouter.api_key == "sk-or-test"
    assert config.providers.openrouter.api_base == "https://openrouter.ai/api/v1"
    assert config.get_provider_name() == "openrouter"
    assert config.get_api_key() == "sk-or-test"
    assert config.get_api_base() == "https://openrouter.ai/api/v1"
    # MODEL_PROVIDER_DEFAULT wins over the file's transcriptionProvider.
    assert config.channels.transcription_provider == "openrouter"


def test_transcription_model_does_not_read_transcription_language(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRANSCRIPTION_LANGUAGE", "yue")
    monkeypatch.setenv("LLM_MODEL_TRANSCRIPTION", "whisper-1")
    config = load_config(_MISSING_CONFIG)
    assert config.channels.transcription_model == "whisper-1"
    assert config.channels.transcription_language == "yue"


def test_missing_model_raises_with_env_hint(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LLM_MODEL_DEFAULT")
    with pytest.raises(MissingRequiredConfigError) as exc:
        load_config(_MISSING_CONFIG)
    assert exc.value.fields == [("agents", "defaults", "model")]
    assert "LLM_MODEL_DEFAULT" in str(exc.value)


def test_missing_model_in_config_file_raises_instead_of_falling_back(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("LLM_MODEL_DEFAULT")
    config_path = tmp_path / "config.json"
    config_path.write_text('{"agents": {"defaults": {"timezone": "UTC"}}}', encoding="utf-8")
    with pytest.raises(MissingRequiredConfigError) as exc:
        load_config(config_path)
    assert str(config_path) in str(exc.value)


def test_missing_model_provider_default_raises(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MODEL_PROVIDER_DEFAULT")
    with pytest.raises(MissingRequiredConfigError) as exc:
        load_config(_MISSING_CONFIG)
    assert exc.value.fields == [("channels", "transcription_provider")]
    assert "MODEL_PROVIDER_DEFAULT" in str(exc.value)


def test_config_file_transcription_provider_used_without_env(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("MODEL_PROVIDER_DEFAULT")
    config_path = tmp_path / "config.json"
    config_path.write_text('{"channels": {"transcriptionProvider": "groq"}}', encoding="utf-8")
    assert load_config(config_path).channels.transcription_provider == "groq"


@pytest.mark.parametrize("provider", ["auto", "anthropic"])
def test_non_stt_model_provider_default_raises(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    monkeypatch.setenv("MODEL_PROVIDER_DEFAULT", provider)
    with pytest.raises(InvalidTranscriptionProviderError) as exc:
        load_config(_MISSING_CONFIG)
    assert exc.value.provider == provider
    assert "openrouter" in str(exc.value)


def test_model_provider_default_is_lowercased_for_transcription(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MODEL_PROVIDER_DEFAULT", "OpenRouter")
    assert load_config(_MISSING_CONFIG).channels.transcription_provider == "openrouter"


def test_env_model_fills_and_overrides_config_file(
    clean_agent_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(
        '{"agents": {"defaults": {"model": "file/model", "timezone": "UTC"}}}', encoding="utf-8"
    )
    config = load_config(config_path)
    assert config.agents.defaults.model == "test/model"
    assert config.agents.defaults.timezone == "UTC"

    monkeypatch.delenv("LLM_MODEL_DEFAULT")
    assert load_config(config_path).agents.defaults.model == "file/model"
