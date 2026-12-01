"""Phase 3 feature switches: Dream, Heartbeat and the WhatsApp bridge default off."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from viola.bus.queue import MessageBus
from viola.channels.manager import ChannelManager
from viola.config.loader import load_config, whatsapp_bridge_enabled
from viola.config.schema import Config, DreamConfig, HeartbeatConfig
from viola.cron.service import CronService
from viola.cron.types import CronJob, CronPayload, CronSchedule
from viola.runtime.background_tasks import configure_dream, install_api_background_tasks

_SWITCH_ENV = (
    "VIOLA_DREAM_ENABLED",
    "VIOLA_HEARTBEAT_ENABLED",
    "VIOLA_WHATSAPP_BRIDGE_ENABLED",
    "VIOLA_API_BACKGROUND_TASKS",
    "AGENT_BACKGROUND_TASK",
)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _SWITCH_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LLM_MODEL_DEFAULT", "test/model")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")


def _write_config(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _switches(config: Config) -> tuple[bool, bool, bool]:
    return (
        config.agents.defaults.dream.enabled,
        config.gateway.heartbeat.enabled,
        whatsapp_bridge_enabled(config),
    )


# --- defaults ----------------------------------------------------------------


def test_schema_defaults_are_off() -> None:
    assert DreamConfig().enabled is False
    assert HeartbeatConfig().enabled is False


def test_loaded_defaults_all_off(clean_env: None, tmp_path: Path) -> None:
    config = load_config(tmp_path / "missing.json")
    assert _switches(config) == (False, False, False)
    assert config.api.background_tasks is False


# --- env overrides -----------------------------------------------------------


@pytest.mark.parametrize("value", ["true", "1", "yes", "on", "TRUE", '"true"'])
def test_env_true_turns_switches_on(
    clean_env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    for key in _SWITCH_ENV[:3]:
        monkeypatch.setenv(key, value)
    config = load_config(tmp_path / "missing.json")
    assert _switches(config) == (True, True, True)


def test_env_false_beats_config_json(
    clean_env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_config(tmp_path, {
        "agents": {"defaults": {"dream": {"enabled": True}}},
        "gateway": {"heartbeat": {"enabled": True}},
        "channels": {"whatsapp": {"enabled": True, "allowFrom": ["*"]}},
    })
    for key in _SWITCH_ENV[:3]:
        monkeypatch.setenv(key, "false")
    config = load_config(path)
    assert _switches(config) == (False, False, False)
    # Other keys of the bridge section are kept.
    assert config.channels.whatsapp["allowFrom"] == ["*"]


def test_env_true_beats_config_json(
    clean_env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_config(tmp_path, {
        "agents": {"defaults": {"dream": {"enabled": False}}},
        "gateway": {"heartbeat": {"enabled": False}},
        "channels": {"whatsapp": {"enabled": False}},
    })
    for key in _SWITCH_ENV[:3]:
        monkeypatch.setenv(key, "true")
    config = load_config(path)
    assert _switches(config) == (True, True, True)


@pytest.mark.parametrize("value", [None, "", "  "])
def test_unset_env_keeps_config_json(
    clean_env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    path = _write_config(tmp_path, {
        "agents": {"defaults": {"dream": {"enabled": True}}},
        "gateway": {"heartbeat": {"enabled": True}},
        "channels": {"whatsapp": {"enabled": True}},
    })
    if value is not None:
        for key in _SWITCH_ENV[:3]:
            monkeypatch.setenv(key, value)
    config = load_config(path)
    assert _switches(config) == (True, True, True)


def test_invalid_env_value_is_ignored(
    clean_env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIOLA_DREAM_ENABLED", "maybe")
    config = load_config(tmp_path / "missing.json")
    assert config.agents.defaults.dream.enabled is False


# --- Dream registration on the serve path ------------------------------------


def _serve_setup(tmp_path: Path, *, dream: bool, heartbeat: bool = False):
    config = Config.model_validate({
        "agents": {"defaults": {
            "model": "test/model",
            "workspace": str(tmp_path / "ws"),
            "dream": {"enabled": dream},
        }},
        "channels": {"transcriptionProvider": "openrouter"},
        "gateway": {"heartbeat": {"enabled": heartbeat}},
        "api": {"backgroundTasks": True},
    })
    cron = CronService(tmp_path / "cron" / "jobs.json")
    agent = MagicMock()
    agent.cron_service = cron
    agent._workspace_runtimes = {}
    return config, agent, cron


def _job_ids(cron: CronService) -> set[str]:
    return {job.id for job in cron.list_jobs(include_disabled=True)}


def test_serve_does_not_register_dream_when_disabled(tmp_path: Path) -> None:
    config, agent, cron = _serve_setup(tmp_path, dream=False)
    handles = install_api_background_tasks(config, agent, MagicMock())
    assert handles is not None
    assert "dream" not in _job_ids(cron)
    assert handles.heartbeat.enabled is False


def test_serve_registers_dream_when_enabled(tmp_path: Path) -> None:
    config, agent, cron = _serve_setup(tmp_path, dream=True, heartbeat=True)
    handles = install_api_background_tasks(config, agent, MagicMock())
    assert handles is not None
    assert "dream" in _job_ids(cron)
    assert handles.heartbeat.enabled is True


def test_serve_without_background_tasks_installs_nothing(tmp_path: Path) -> None:
    config, agent, cron = _serve_setup(tmp_path, dream=True, heartbeat=True)
    config.api.background_tasks = False
    assert install_api_background_tasks(config, agent, MagicMock()) is None
    assert "dream" not in _job_ids(cron)


def test_disabling_dream_removes_job_left_by_earlier_run(tmp_path: Path) -> None:
    config, agent, cron = _serve_setup(tmp_path, dream=False)
    cron.register_system_job(CronJob(
        id="dream",
        name="dream",
        schedule=CronSchedule(kind="every", every_ms=3_600_000),
        payload=CronPayload(kind="system_event"),
    ))
    assert "dream" in _job_ids(cron)
    assert configure_dream(config, agent, cron) is False
    assert "dream" not in _job_ids(CronService(tmp_path / "cron" / "jobs.json"))


async def test_dream_cron_callback_skips_when_disabled(tmp_path: Path) -> None:
    config, agent, cron = _serve_setup(tmp_path, dream=False)
    runtime = MagicMock()
    agent._workspace_runtimes = {"root": runtime}
    install_api_background_tasks(config, agent, MagicMock())
    await cron.on_job(CronJob(id="dream", name="dream", payload=CronPayload(kind="system_event")))
    runtime.dream.run.assert_not_called()


# --- WhatsApp bridge channel -------------------------------------------------


def _channel_config(enabled: bool) -> Config:
    return Config.model_validate({
        "agents": {"defaults": {"model": "test/model"}},
        "channels": {
            "transcriptionProvider": "openrouter",
            "whatsapp": {"enabled": enabled, "allowFrom": ["*"]},
        },
    })


def test_bridge_channel_module_not_loaded_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, "viola.channels.whatsapp", raising=False)
    manager = ChannelManager(_channel_config(False), MessageBus())
    assert manager.channels == {}
    assert "viola.channels.whatsapp" not in sys.modules


def test_bridge_channel_loaded_when_enabled() -> None:
    manager = ChannelManager(_channel_config(True), MessageBus())
    assert "whatsapp" in manager.channels


# --- serve startup summary ---------------------------------------------------


def test_serve_summary_lists_every_switch() -> None:
    from viola.cli.commands import _serve_switch_lines

    config = _channel_config(False)
    rows = dict(_serve_switch_lines(config))
    assert rows == {"Bg tasks": "off", "Dream": "off", "Heartbeat": "off", "WA bridge": "off"}

    config.agents.defaults.dream.enabled = True
    rows = dict(_serve_switch_lines(config))
    assert "not running" in rows["Dream"]  # switch on, but background tasks off

    config.api.background_tasks = True
    rows = dict(_serve_switch_lines(config))
    assert rows["Bg tasks"].startswith("on")
    assert rows["Dream"].startswith("on (every")
