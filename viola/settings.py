"""Deployment settings read from the environment (and an optional ``.env`` file).

``.env`` holds secrets, deployment values and feature switches. Agent behaviour
(system prompt, languages, MCP servers, tool lists) lives in
``$VIOLA_DATA_DIR/config.json``. When both set the same thing, the environment wins.

Call :func:`load_env_file` once at process start so code that reads ``os.environ``
directly sees the same values, then use :func:`get_settings`.
"""

from __future__ import annotations

import os
import re
from collections.abc import MutableMapping
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LLMProviderName = Literal["openrouter", "uniapi"]

DEFAULT_API_BASES: dict[str, str] = {
    "openrouter": "https://openrouter.ai/api/v1",
    "uniapi": "https://hk.uniapi.io/v1",
}


def _alias(*names: str) -> AliasChoices:
    return AliasChoices(*names)


class Settings(BaseSettings):
    """Every deployment value the agent reads from the environment."""

    model_config = SettingsConfigDict(extra="ignore", populate_by_name=True, env_ignore_empty=True)

    app_env: Literal["production", "development"] = Field(
        default="development", validation_alias=_alias("APP_ENV")
    )

    # --- Twilio ---
    twilio_account_sid: str = Field(default="", validation_alias=_alias("TWILIO_ACCOUNT_SID"))
    twilio_auth_token: str = Field(default="", validation_alias=_alias("TWILIO_AUTH_TOKEN"))
    twilio_service_sid: str = Field(default="", validation_alias=_alias("TWILIO_SERVICE_SID"))
    twilio_whatsapp_number: str = Field(
        default="", validation_alias=_alias("TWILIO_WHATSAPP_NUMBER")
    )
    public_base_url: str = Field(default="", validation_alias=_alias("PUBLIC_BASE_URL"))

    # --- LLM ---
    llm_provider: LLMProviderName | None = Field(
        default=None, validation_alias=_alias("LLM_PROVIDER", "MODEL_PROVIDER_DEFAULT")
    )
    llm_api_key: str = Field(
        default="", validation_alias=_alias("LLM_API_KEY", "OPENROUTER_API_KEY", "UNI_API_KEY")
    )
    llm_api_key_id: str = Field(
        default="", validation_alias=_alias("LLM_API_KEY_ID", "OPENROUTER_API_KEY_ID")
    )
    llm_api_base: str = Field(
        default="",
        validation_alias=_alias("LLM_API_BASE", "OPENROUTER_API_BASE", "UNI_API_BASE"),
    )
    llm_model_default: str = Field(default="", validation_alias=_alias("LLM_MODEL_DEFAULT"))
    llm_model_transcription: str = Field(
        default="", validation_alias=_alias("LLM_MODEL_TRANSCRIPTION")
    )

    # --- Billing (optional) ---
    billing_service_url: str = Field(default="", validation_alias=_alias("BILLING_SERVICE_URL"))
    billing_service_token: str = Field(
        default="", validation_alias=_alias("BILLING_SERVICE_TOKEN")
    )
    billing_tenant_id: str = Field(default="", validation_alias=_alias("BILLING_TENANT_ID"))
    billing_consumer: str = Field(default="", validation_alias=_alias("BILLING_CONSUMER"))

    # --- Infrastructure ---
    redis_url: str = Field(default="", validation_alias=_alias("REDIS_URL"))
    viola_data_dir: str = Field(default="", validation_alias=_alias("VIOLA_DATA_DIR"))

    # --- Server-to-server ---
    viola_api_server_key: str = Field(
        default="", validation_alias=_alias("VIOLA_API_SERVER_KEY")
    )
    viola_api_server_key_previous: str = Field(
        default="", validation_alias=_alias("VIOLA_API_SERVER_KEY_PREVIOUS")
    )

    # --- Feature switches (wired up in phase 3) ---
    viola_dream_enabled: bool = Field(default=False, validation_alias=_alias("VIOLA_DREAM_ENABLED"))
    viola_heartbeat_enabled: bool = Field(
        default=False, validation_alias=_alias("VIOLA_HEARTBEAT_ENABLED")
    )

    @field_validator("*", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1].strip()
            if is_comment_value(value):
                value = ""
        return value

    @field_validator("llm_provider", mode="before")
    @classmethod
    def _provider_lower(cls, value: object) -> object:
        if isinstance(value, str):
            return value.lower() or None
        return value

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def provider(self) -> LLMProviderName:
        return self.llm_provider or "openrouter"

    @property
    def api_base(self) -> str:
        return self.llm_api_base or DEFAULT_API_BASES[self.provider]

    @property
    def billing_enabled(self) -> bool:
        return all(
            (
                self.billing_service_url,
                self.billing_service_token,
                self.billing_tenant_id,
                self.billing_consumer,
                self.llm_api_key_id,
            )
        )

    @property
    def twilio_enabled(self) -> bool:
        return bool(self.twilio_account_sid and self.twilio_auth_token)

    @property
    def server_keys(self) -> tuple[str, ...]:
        return tuple(
            k for k in (self.viola_api_server_key, self.viola_api_server_key_previous) if k
        )

    def serve_problems(self) -> list[str]:
        """Configuration problems that stop ``viola serve`` from starting."""
        problems: list[str] = []
        if not self.llm_model_default:
            problems.append("LLM_MODEL_DEFAULT is not set")
        if not self.llm_api_key:
            problems.append("LLM_API_KEY is not set (or OPENROUTER_API_KEY)")
        if self.is_production and not self.redis_url:
            problems.append("REDIS_URL is required when APP_ENV=production")
        if self.twilio_enabled:
            if not self.twilio_whatsapp_number and not self.twilio_service_sid:
                problems.append(
                    "Twilio is configured but neither TWILIO_WHATSAPP_NUMBER nor "
                    "TWILIO_SERVICE_SID is set"
                )
            if self.is_production and not self.public_base_url:
                problems.append(
                    "PUBLIC_BASE_URL is required when APP_ENV=production "
                    "(it is used to verify Twilio signatures)"
                )
        billing = (
            self.billing_service_url,
            self.billing_service_token,
            self.billing_tenant_id,
            self.billing_consumer,
        )
        if any(billing) and not self.billing_enabled:
            problems.append(
                "Billing is partly configured: set all of BILLING_SERVICE_URL, "
                "BILLING_SERVICE_TOKEN, BILLING_TENANT_ID, BILLING_CONSUMER and "
                "LLM_API_KEY_ID, or none of them"
            )
        return problems


_COMMENT_VALUE = re.compile(r"^#(\s|$)")


def is_comment_value(value: str) -> bool:
    """True for a value that is really a comment, e.g. Compose reading ``KEY=   # note``.

    Docker Compose and systemd do not strip a comment that follows an empty value, so
    the comment text becomes the value. A real secret never starts with ``# ``.
    """
    return bool(_COMMENT_VALUE.match(value.strip()))


def setting_env_names() -> set[str]:
    """Every environment variable name :class:`Settings` reads (aliases included)."""
    names: set[str] = set()
    for field in Settings.model_fields.values():
        alias = field.validation_alias
        if isinstance(alias, AliasChoices):
            names.update(str(choice) for choice in alias.choices)
        elif isinstance(alias, str):
            names.add(alias)
    return names


def scrub_comment_values(environ: MutableMapping[str, str] | None = None) -> list[str]:
    """Blank out settings whose value is a leftover comment. Returns the names changed.

    Runs at CLI start, before anything reads ``os.environ`` directly (billing, Redis
    guards, Twilio sender), so every reader sees the same empty value.
    """
    env = os.environ if environ is None else environ
    changed = sorted(
        name for name in setting_env_names() if name in env and is_comment_value(env[name])
    )
    for name in changed:
        env[name] = ""
    return changed


def get_settings() -> Settings:
    """Read settings from the current environment (cheap; not cached so tests can patch env)."""
    return Settings()


def load_env_file(path: str | Path | None = None) -> Path | None:
    """Load ``.env`` into ``os.environ`` without overriding values already set.

    Looks at *path*, then ``$VIOLA_ENV_FILE``, then ``./.env``. Returns the file loaded.
    """
    from dotenv import load_dotenv

    candidates = [path, os.environ.get("VIOLA_ENV_FILE"), Path.cwd() / ".env"]
    for candidate in candidates:
        if not candidate:
            continue
        env_path = Path(candidate).expanduser()
        if env_path.is_file():
            load_dotenv(env_path, override=False)
            return env_path
    return None
