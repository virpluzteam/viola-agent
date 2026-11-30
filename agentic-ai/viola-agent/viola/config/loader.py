"""Configuration loading utilities."""

import json
import os
import re
from pathlib import Path
from typing import Any

import pydantic
from loguru import logger
from pydantic import BaseModel

from viola.config.schema import Config, MCPServerConfig
from viola.providers.registry import normalize_uniapi_api_base
from viola.providers.transcription import TRANSCRIPTION_PROVIDERS

# Global variable to store current config path (for multi-instance support)
_current_config_path: Path | None = None


def set_config_path(path: Path) -> None:
    """Set the current config path (used to derive data directory)."""
    global _current_config_path
    _current_config_path = path


def get_config_path() -> Path:
    """Get the configuration file path."""
    if _current_config_path:
        return _current_config_path
    return Path.home() / ".viola" / "config.json"


def _mcp_base_url() -> str:
    """Docker-internal backend URL for MCP stdio servers (not the public nginx URL)."""
    raw = os.environ.get("BUSINESS_SERVICE_INTERNAL_URL", "http://127.0.0.1:8080").strip().rstrip("/")
    if raw:
        return raw
    return "http://127.0.0.1:8080"


def _identity_mcp_base_url() -> str:
    """Docker-internal identity URL for MCP stdio servers."""
    raw = os.environ.get("IDENTITY_SERVICE_INTERNAL_URL", "http://127.0.0.1:8080").strip().rstrip("/")
    if raw:
        return raw
    return "http://127.0.0.1:8080"



def _load_mcp_fragment() -> dict[str, Any]:
    """Load MCP server definitions from installed fragment entry points.

    Returns an empty dict when no MCP packages are installed, so viola-agent
    works standalone.
    """
    from viola.mcp_fragments import load_mcp_fragments

    return load_mcp_fragments()


def _resolve_fragment_env(raw_env: dict[str, str]) -> dict[str, str]:
    """Resolve ``${VAR}`` placeholders in a fragment env dict.

    ``BUSINESS_SERVICE_INTERNAL_URL`` uses ``_mcp_base_url()`` for its default fallback.
    Other vars are taken directly from the process environment; absent vars are skipped
    so unset optional secrets (e.g. ``INTERNAL_SECRET``) are not passed as empty strings.
    ``PUBLIC_URL`` is appended when set, regardless of whether it appears in the fragment.
    """
    resolved: dict[str, str] = {}
    for key, value in raw_env.items():
        m = re.fullmatch(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", value)
        if m:
            var_name = m.group(1)
            if var_name == "BUSINESS_SERVICE_INTERNAL_URL":
                resolved[key] = _mcp_base_url()
            elif var_name == "IDENTITY_SERVICE_INTERNAL_URL":
                resolved[key] = _identity_mcp_base_url()
            else:
                v = os.environ.get(var_name, "").strip()
                if v:
                    resolved[key] = v
        else:
            resolved[key] = value
    public = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
    if public and "PUBLIC_URL" not in resolved:
        resolved["PUBLIC_URL"] = public
    return resolved


def _apply_backend_mcp_from_fragment(config: Config) -> None:

    fragment = _load_mcp_fragment()
    for server_name, server_cfg in fragment.items():
        opt_out_var = f"VIOLA_TOOLS_{server_name.upper().replace('-', '_')}_MCP"
        if os.environ.get(opt_out_var, "").strip().lower() in ("0", "false", "no", "off"):
            continue

        env = _resolve_fragment_env(server_cfg.get("env", {}))
        base = env.get("BUSINESS_SERVICE_INTERNAL_URL", _mcp_base_url())
        logger.info("Registering {} MCP (stdio) → {!r}", server_name, base)

        config.tools.mcp_servers[server_name] = MCPServerConfig(
            type=server_cfg.get("type", "stdio"),
            command=server_cfg.get("command", "python3"),
            args=server_cfg.get("args", []),
            env=env,
            tool_timeout=server_cfg.get("toolTimeout", 120),
            enabled_tools=server_cfg.get("enabledTools", []),
        )


# Required config fields (no schema default) and the env vars that can supply them.
_REQUIRED_FIELD_ENV_HINTS: dict[tuple[str, ...], str] = {
    ("agents", "defaults", "model"): "LLM_MODEL_DEFAULT",
    ("channels", "transcription_provider"): "MODEL_PROVIDER_DEFAULT",
}


class MissingRequiredConfigError(ValueError):
    """A required config field is set neither in ``config.json`` nor in env."""

    def __init__(self, fields: list[tuple[str, ...]], path: Path | None = None) -> None:
        self.fields = fields
        where = f" or in {path}" if path else ""
        lines = [
            f"  - {'.'.join(f)}: set {_REQUIRED_FIELD_ENV_HINTS.get(f, 'it')}{where}"
            for f in fields
        ]
        super().__init__("Missing required viola config:\n" + "\n".join(lines))


class InvalidTranscriptionProviderError(ValueError):
    """``channels.transcription_provider`` names a backend that cannot transcribe."""

    def __init__(self, provider: str) -> None:
        self.provider = provider
        super().__init__(
            f"Unsupported transcription provider {provider!r} "
            f"(from MODEL_PROVIDER_DEFAULT or channels.transcriptionProvider). "
            f"Use one of: {', '.join(sorted(TRANSCRIPTION_PROVIDERS))}."
        )


def _missing_required_fields(error: pydantic.ValidationError) -> list[tuple[str, ...]]:
    from pydantic.alias_generators import to_snake

    missing: list[tuple[str, ...]] = []
    for err in error.errors():
        if err.get("type") != "missing":
            continue
        loc = tuple(to_snake(str(part)) for part in err.get("loc", ()))
        full = next(
            (p for p in _REQUIRED_FIELD_ENV_HINTS if loc and p[-len(loc):] == loc),
            loc,
        )
        missing.append(full)
    return missing


def _set_nested(data: dict[str, Any], path: tuple[str, ...], value: str) -> None:
    """Set ``data[path]`` using camelCase keys, dropping any snake_case duplicate."""
    from pydantic.alias_generators import to_camel

    node = data
    for key in path[:-1]:
        camel = to_camel(key)
        child = node.get(camel, node.pop(key, None)) if camel != key else node.get(key)
        if not isinstance(child, dict):
            child = {}
        node[camel] = child
        node = child
    leaf = path[-1]
    node.pop(leaf, None)
    node[to_camel(leaf)] = value


def _required_env_values() -> dict[tuple[str, ...], str]:
    """Env values for the required fields. Env wins over ``config.json``."""
    values: dict[tuple[str, ...], str] = {}
    model = _first_nonempty_env("LLM_MODEL_DEFAULT")
    if model:
        values[("agents", "defaults", "model")] = model
    stt = _transcription_provider_from_env()
    if stt:
        values[("channels", "transcription_provider")] = stt
    return values


def _merge_required_env(data: dict[str, Any]) -> None:
    for path, value in _required_env_values().items():
        _set_nested(data, path, value)


def default_config(path: Path | None = None) -> Config:

    data: dict[str, Any] = {}
    _merge_required_env(data)
    try:
        return Config(**data)
    except pydantic.ValidationError as e:
        missing = _missing_required_fields(e)
        if missing:
            raise MissingRequiredConfigError(missing, path) from e
        raise


def load_config(config_path: Path | None = None) -> Config:
    """
    Load configuration from file or create default.

    Args:
        config_path: Optional path to config file. Uses default if not provided.

    Returns:
        Loaded configuration object.
    """
    path = config_path or get_config_path()

    config: Config | None = None
    if path.exists():
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            data = _migrate_config(data)
            _merge_required_env(data)
            config = Config.model_validate(data)
        except pydantic.ValidationError as e:
            if _missing_required_fields(e):
                raise MissingRequiredConfigError(_missing_required_fields(e), path) from e
            logger.warning("Failed to load config from {}: {}", path, e)
            logger.warning("Using default configuration.")
        except (json.JSONDecodeError, ValueError) as e:
            logger.warning("Failed to load config from {}: {}", path, e)
            logger.warning("Using default configuration.")
    if config is None:
        config = default_config(path)

    _apply_channels_env_overrides(config)
    _validate_transcription_provider(config)
    _apply_providers_env_overrides(config)
    _apply_agent_defaults_env_overrides(config)
    _apply_backend_mcp_from_fragment(config)
    _apply_tools_env_overrides(config)
    _apply_api_env_overrides(config)
    _apply_ssrf_whitelist(config)
    return config


def _apply_api_env_overrides(config: Config) -> None:
    """Overlay ``VIOLA_API__*`` env for serve-mode options."""
    v = _first_nonempty_env(
        "VIOLA_API_BACKGROUND_TASKS",
        "AGENT_BACKGROUND_TASK",
    ).strip().lower()
    if v in ("1", "true", "yes", "on"):
        config.api.background_tasks = True
    elif v in ("0", "false", "no", "off"):
        config.api.background_tasks = False


def _apply_tools_env_overrides(config: Config) -> None:
    """Overlay ``VIOLA_TOOLS__*`` env for fields not merged from JSON file validation."""
    v = _first_nonempty_env(
        "VIOLA_TOOLS_PERSISTENCE_VIA_MCP_ONLY",
        "TOOL_PERSISTENCE_VIA_MCP_ONLY",
    ).strip().lower()
    if v in ("1", "true", "yes", "on"):
        config.tools.persistence_via_mcp_only = True
    elif v in ("0", "false", "no", "off"):
        config.tools.persistence_via_mcp_only = False
    sched = _first_nonempty_env(
        "VIOLA_TOOLS_ALLOW_SCHEDULED_TASKS_ON_API",
        "TOOL_ALLOW_SCHEDULED_TASKS_ON_API",
    ).strip().lower()
    if sched in ("1", "true", "yes", "on"):
        config.tools.allow_scheduled_tasks_on_api = True
    elif sched in ("0", "false", "no", "off"):
        config.tools.allow_scheduled_tasks_on_api = False
    elif config.tools.mcp_servers:
        # Any MCP server present implies a backend is wired up. Default to MCP-only
        # persistence so the model cannot bypass it via exec or workspace writes.
        config.tools.persistence_via_mcp_only = True
    if config.tools.persistence_via_mcp_only:
        logger.info(
            "tools.persistenceViaMcpOnly: exec, workspace write tools, and Dream file edits are off; "
            "persist via MCP (e.g. Arteland projects MCP)."
        )


def _apply_providers_env_overrides(config: Config) -> None:
    """Overlay provider credentials from env when set (Docker / secrets).

    Values loaded from ``config.json`` via ``model_validate`` do not pick up
    nested ``BaseSettings`` env sources; inject keys here so compose ``environment``
    overrides the file.
    """
    openrouter_key = _first_nonempty_env("OPENROUTER_API_KEY")
    if openrouter_key:
        config.providers.openrouter.api_key = openrouter_key

    openrouter_base = _first_nonempty_env("OPENROUTER_API_BASE")
    if openrouter_base:
        config.providers.openrouter.api_base = openrouter_base

    uni_key = _first_nonempty_env(
        "UNI_API_KEY"
    )
    if uni_key:
        config.providers.uniapi.api_key = uni_key

    uni_base = _first_nonempty_env(
        "UNI_API_BASE"
    )
    if uni_base:
        config.providers.uniapi.api_base = uni_base

    if config.providers.uniapi.api_base:
        config.providers.uniapi.api_base = normalize_uniapi_api_base(
            config.providers.uniapi.api_base
        )
     

def _normalize_env_value(raw: str) -> str:
    """Strip whitespace and optional surrounding quotes from env_file values."""
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value


def _first_nonempty_env(*keys: str) -> str:
    """Return the first non-empty env value from *keys* (after normalization)."""
    for key in keys:
        value = _normalize_env_value(os.environ.get(key, ""))
        if value:
            return value
    return ""


def _apply_agent_defaults_env_overrides(config: Config) -> None:
    """Overlay agent defaults from env so Docker can set model/provider/timezone."""
    model = _first_nonempty_env(
        "LLM_MODEL_DEFAULT",
    )
    if model:
        config.agents.defaults.model = model
    provider = _first_nonempty_env(
        "MODEL_PROVIDER_DEFAULT",
    )
    if provider:
        config.agents.defaults.provider = provider
    tz = _first_nonempty_env(
        "AGENT_TIMEZONE_DEFAULT",
    )
    if tz:
        from zoneinfo import ZoneInfo

        try:
            ZoneInfo(tz)
        except Exception:
            logger.warning(
                "Ignoring invalid AGENT_TIMEZONE_DEFAULT={!r} (unknown IANA timezone)",
                tz,
            )
        else:
            config.agents.defaults.timezone = tz
    per_user = (
        _first_nonempty_env(
            "PER_USER_PER_WORKSPACE",
        )
        .strip()
        .lower()
    )
    if per_user in ("1", "true", "yes", "on"):
        config.agents.defaults.per_user_workspaces = True
    elif per_user in ("0", "false", "no", "off"):
        config.agents.defaults.per_user_workspaces = False


def _transcription_provider_from_env() -> str:
    return _first_nonempty_env("MODEL_PROVIDER_DEFAULT").lower()


def _validate_transcription_provider(config: Config) -> None:
    provider = (config.channels.transcription_provider or "").strip().lower()
    if provider not in TRANSCRIPTION_PROVIDERS:
        raise InvalidTranscriptionProviderError(config.channels.transcription_provider)
    config.channels.transcription_provider = provider


def _apply_channels_env_overrides(config: Config) -> None:
    """Overlay transcription env vars (e.g. Docker / .env) onto ``channels``."""
    p = _transcription_provider_from_env()
    if p:
        config.channels.transcription_provider = p
    m = _first_nonempty_env(
        "LLM_MODEL_TRANSCRIPTION",
    )
    if m and m.strip():
        config.channels.transcription_model = m.strip()
    lang = _first_nonempty_env(
        "TRANSCRIPTION_LANGUAGE",
    )
    if lang and lang.strip():
        config.channels.transcription_language = lang.strip()


def _apply_ssrf_whitelist(config: Config) -> None:
    """Apply SSRF whitelist from config to the network security module."""
    from viola.security.network import configure_ssrf_whitelist

    configure_ssrf_whitelist(config.tools.ssrf_whitelist)


def save_config(config: Config, config_path: Path | None = None) -> None:
    """
    Save configuration to file.

    Args:
        config: Configuration to save.
        config_path: Optional path to save to. Uses default if not provided.
    """
    path = config_path or get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    data = config.model_dump(mode="json", by_alias=True)

    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


_ENV_REF_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def resolve_config_env_vars(config: Config) -> Config:
    """Return *config* with ``${VAR}`` env-var references resolved.

    Walks in place so fields declared with ``exclude=True`` (e.g.
    ``DreamConfig.cron``) survive; returns the same instance when no
    references are present. Raises ``ValueError`` if a referenced
    variable is not set.
    """
    return _resolve_in_place(config)


def _resolve_in_place(obj: Any) -> Any:
    if isinstance(obj, str):
        new = _ENV_REF_PATTERN.sub(_env_replace, obj)
        return new if new != obj else obj
    if isinstance(obj, BaseModel):
        updates: dict[str, Any] = {}
        for name in type(obj).model_fields:
            old = getattr(obj, name)
            new = _resolve_in_place(old)
            if new is not old:
                updates[name] = new
        extras = obj.__pydantic_extra__
        new_extras: dict[str, Any] | None = None
        if extras:
            resolved = {k: _resolve_in_place(v) for k, v in extras.items()}
            if any(resolved[k] is not extras[k] for k in extras):
                new_extras = resolved
        if not updates and new_extras is None:
            return obj
        copy = obj.model_copy(update=updates) if updates else obj.model_copy()
        if new_extras is not None:
            copy.__pydantic_extra__ = new_extras
        return copy
    if isinstance(obj, dict):
        resolved = {k: _resolve_in_place(v) for k, v in obj.items()}
        return resolved if any(resolved[k] is not obj[k] for k in obj) else obj
    if isinstance(obj, list):
        resolved = [_resolve_in_place(v) for v in obj]
        return resolved if any(nv is not ov for nv, ov in zip(resolved, obj)) else obj
    return obj


def _resolve_env_vars(obj: object) -> object:
    """Recursively resolve ``${VAR}`` patterns in plain strings/dicts/lists."""
    if isinstance(obj, str):
        return _ENV_REF_PATTERN.sub(_env_replace, obj)
    if isinstance(obj, dict):
        return {k: _resolve_env_vars(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_env_vars(v) for v in obj]
    return obj


def _env_replace(match: re.Match[str]) -> str:
    name = match.group(1)
    value = os.environ.get(name)
    if value is None:
        raise ValueError(
            f"Environment variable '{name}' referenced in config is not set"
        )
    return value


def _migrate_config(data: dict) -> dict:
    """Migrate old config formats to current."""
    # Move tools.exec.restrictToWorkspace → tools.restrictToWorkspace
    tools = data.get("tools", {})
    exec_cfg = tools.get("exec", {})
    if "restrictToWorkspace" in exec_cfg and "restrictToWorkspace" not in tools:
        tools["restrictToWorkspace"] = exec_cfg.pop("restrictToWorkspace")

    # Move tools.myEnabled / tools.mySet → tools.my.{enable, allowSet}.
    # The old flat keys shipped in the initial MyTool landing; wrapping them in a
    # sub-config keeps `web` / `exec` / `my` symmetric and gives room to grow.
    if "myEnabled" in tools or "mySet" in tools:
        my_cfg = tools.setdefault("my", {})
        if "myEnabled" in tools and "enable" not in my_cfg:
            my_cfg["enable"] = tools.pop("myEnabled")
        else:
            tools.pop("myEnabled", None)
        if "mySet" in tools and "allowSet" not in my_cfg:
            my_cfg["allowSet"] = tools.pop("mySet")
        else:
            tools.pop("mySet", None)

    return data
