"""Deployment settings: .env names, legacy aliases and startup checks."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from viola.settings import Settings, load_env_file

_ALL = (
    "APP_ENV", "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_SERVICE_SID",
    "TWILIO_WHATSAPP_NUMBER", "PUBLIC_BASE_URL", "LLM_PROVIDER", "MODEL_PROVIDER_DEFAULT",
    "LLM_API_KEY", "OPENROUTER_API_KEY", "UNI_API_KEY", "LLM_API_KEY_ID",
    "OPENROUTER_API_KEY_ID", "LLM_API_BASE", "OPENROUTER_API_BASE", "UNI_API_BASE",
    "LLM_MODEL_DEFAULT", "BILLING_SERVICE_URL", "BILLING_SERVICE_TOKEN", "BILLING_TENANT_ID",
    "BILLING_CONSUMER", "REDIS_URL", "VIOLA_ENV_FILE",
)


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ALL:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def minimal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_MODEL_DEFAULT", "z-ai/glm-5.3-flash")
    monkeypatch.setenv("LLM_API_KEY", "sk-test")


def test_defaults() -> None:
    s = Settings()
    assert s.app_env == "development"
    assert s.provider == "openrouter"
    assert s.api_base == "https://openrouter.ai/api/v1"
    assert not s.billing_enabled
    assert not s.twilio_enabled


def test_uniapi_default_base(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "UniAPI")
    s = Settings()
    assert s.provider == "uniapi"
    assert s.api_base == "https://hk.uniapi.io/v1"


def test_legacy_openrouter_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or")
    monkeypatch.setenv("OPENROUTER_API_KEY_ID", "kid")
    monkeypatch.setenv("OPENROUTER_API_BASE", "https://openrouter.ai/api/v1")
    s = Settings()
    assert (s.llm_api_key, s.llm_api_key_id, s.llm_api_base) == (
        "sk-or", "kid", "https://openrouter.ai/api/v1",
    )


def test_new_names_win_over_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "old")
    monkeypatch.setenv("LLM_API_KEY", "new")
    assert Settings().llm_api_key == "new"


def test_quotes_are_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", '"sk-quoted"')
    assert Settings().llm_api_key == "sk-quoted"


def test_minimal_development_config_is_valid(minimal: None) -> None:
    assert Settings().serve_problems() == []


def test_missing_llm_values_are_reported() -> None:
    problems = Settings().serve_problems()
    assert any("LLM_MODEL_DEFAULT" in p for p in problems)
    assert any("LLM_API_KEY" in p for p in problems)


def test_production_requires_redis_and_public_url(
    minimal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC1")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "tok")
    monkeypatch.setenv("TWILIO_WHATSAPP_NUMBER", "whatsapp:+14155550000")
    problems = Settings().serve_problems()
    assert any("REDIS_URL" in p for p in problems)
    assert any("PUBLIC_BASE_URL" in p for p in problems)

    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://agent.example.com")
    assert Settings().serve_problems() == []


def test_twilio_needs_a_sender(minimal: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC1")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "tok")
    assert any("TWILIO_WHATSAPP_NUMBER" in p for p in Settings().serve_problems())


def test_partial_billing_is_reported(minimal: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BILLING_SERVICE_URL", "https://billing.test")
    assert any("Billing is partly configured" in p for p in Settings().serve_problems())


def test_server_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIOLA_API_SERVER_KEY", "k1")
    monkeypatch.setenv("VIOLA_API_SERVER_KEY_PREVIOUS", "k0")
    assert Settings().server_keys == ("k1", "k0")


def test_load_env_file_does_not_override_real_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / ".env"
    env.write_text("LLM_API_KEY=from-file\nLLM_MODEL_DEFAULT=file/model\n", encoding="utf-8")
    monkeypatch.setenv("LLM_API_KEY", "from-env")
    monkeypatch.setenv("VIOLA_ENV_FILE", str(env))
    monkeypatch.delenv("LLM_MODEL_DEFAULT", raising=False)

    assert load_env_file() == env
    s = Settings()
    assert s.llm_api_key == "from-env"
    assert s.llm_model_default == "file/model"  # monkeypatch restores the env on teardown


# --- values that are really comments (Docker Compose / systemd parsing) ------------


@pytest.mark.parametrize("raw", ["# for the portal backend", "#", "  # note  ", "#\tnote"])
def test_comment_values_are_empty(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("VIOLA_API_SERVER_KEY", raw)
    assert Settings().viola_api_server_key == ""
    assert Settings().server_keys == ()


def test_hash_inside_a_secret_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIOLA_API_SERVER_KEY", "#abc123")
    assert Settings().viola_api_server_key == "#abc123"


def test_scrub_blanks_comment_values_in_environ() -> None:
    from viola.settings import scrub_comment_values

    env = {
        "VIOLA_API_SERVER_KEY": "# for the portal backend",
        "REDIS_URL": "# required in production",
        "OPENROUTER_API_KEY_ID": "# legacy alias",
        "LLM_API_KEY": "sk-real",
        "UNRELATED": "# not ours",
    }
    assert scrub_comment_values(env) == [
        "OPENROUTER_API_KEY_ID", "REDIS_URL", "VIOLA_API_SERVER_KEY",
    ]
    assert env["VIOLA_API_SERVER_KEY"] == "" and env["REDIS_URL"] == ""
    assert env["LLM_API_KEY"] == "sk-real"
    assert env["UNRELATED"] == "# not ours"


def test_empty_switch_uses_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIOLA_DREAM_ENABLED", "")
    monkeypatch.setenv("VIOLA_HEARTBEAT_ENABLED", "")
    s = Settings()
    assert s.viola_dream_enabled is False and s.viola_heartbeat_enabled is False


def test_empty_new_name_falls_back_to_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-legacy")
    assert Settings().llm_api_key == "sk-or-legacy"


_REPO = Path(__file__).resolve().parent.parent
_INLINE_COMMENT_AFTER_EMPTY = re.compile(r"^[ \t]*[A-Z][A-Z0-9_]*=[ \t]+#", re.M)


@pytest.mark.parametrize(
    "path", [".env.example", "docs/getting-started.md", "README.md"],
)
def test_env_examples_keep_comments_on_their_own_line(path: str) -> None:
    text = (_REPO / path).read_text(encoding="utf-8")
    bad = _INLINE_COMMENT_AFTER_EMPTY.findall(text)
    assert not bad, f"{path}: Compose reads these comments as values: {bad}"


def test_env_example_parses_to_empty_values_everywhere() -> None:
    from dotenv import dotenv_values

    values = dotenv_values(_REPO / ".env.example")
    assert values["APP_ENV"] == "production"
    for name, value in values.items():
        assert not (value or "").lstrip().startswith("#"), name
