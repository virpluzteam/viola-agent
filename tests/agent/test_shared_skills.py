"""Skills shared by every workspace: ``$VIOLA_DATA_DIR/skills``."""

from __future__ import annotations

from pathlib import Path

import pytest

from viola.agent.context import ContextBuilder
from viola.agent.memory import Dream, MemoryStore
from viola.agent.skills import SkillsLoader
from viola.agent.tools.workspace_paths import _FsTool


@pytest.fixture(autouse=True)
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("VIOLA_DATA_DIR", str(data))
    monkeypatch.setattr("viola.config.loader._current_config_path", None)
    return data


def _skill(root: Path, name: str, body: str, *, always: bool = True) -> Path:
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    meta = f"metadata:\n  viola:\n    always: {str(always).lower()}\n"
    path.write_text(f"---\nname: {name}\ndescription: {body} skill\n{meta}---\n\n{body}\n")
    return path


def _sources(loader: SkillsLoader) -> dict[str, str]:
    return {s["name"]: s["source"] for s in loader.list_skills(filter_unavailable=False)}


def test_precedence_workspace_then_shared_then_builtin(data_dir: Path, tmp_path: Path) -> None:
    workspace, builtin = tmp_path / "ws", tmp_path / "builtin"
    for name in ("a", "b", "c"):
        _skill(builtin, name, "BUILTIN")
    for name in ("a", "b"):
        _skill(data_dir / "skills", name, "SHARED")
    _skill(workspace / "skills", "a", "WORKSPACE")

    loader = SkillsLoader(workspace, builtin_skills_dir=builtin)
    assert _sources(loader) == {"a": "workspace", "b": "shared", "c": "builtin"}
    for name, body in (("a", "WORKSPACE"), ("b", "SHARED"), ("c", "BUILTIN")):
        assert body in loader.load_skill(name)


def test_missing_folder_changes_nothing_and_is_not_created(data_dir: Path, tmp_path: Path) -> None:
    loader = SkillsLoader(tmp_path / "ws")
    assert set(_sources(loader).values()) == {"builtin"}
    ContextBuilder(tmp_path / "ws")
    assert not (data_dir / "skills").exists()


def test_disabled_skills_apply_to_shared(data_dir: Path, tmp_path: Path) -> None:
    _skill(data_dir / "skills", "dn-al", "CHECK-CHOPS")
    loader = SkillsLoader(tmp_path / "ws", disabled_skills={"dn-al"})
    assert "dn-al" not in _sources(loader)
    assert "dn-al" not in loader.get_always_skills()


def test_every_user_workspace_gets_the_shared_skill(data_dir: Path, tmp_path: Path) -> None:
    _skill(data_dir / "skills", "dn-al", "CHECK-CHOPS")
    for user in ("wa_1", "wa_2"):
        assert "CHECK-CHOPS" in ContextBuilder(tmp_path / user).build_system_prompt(channel="api")


def test_folder_follows_the_config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = tmp_path / "other"
    _skill(other / "skills", "dn-al", "CHECK-CHOPS")
    monkeypatch.setattr("viola.config.loader._current_config_path", other / "config.json")
    assert _sources(SkillsLoader(tmp_path / "ws"))["dn-al"] == "shared"


async def test_dream_lists_and_reads_shared_skills(data_dir: Path, tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    path = _skill(data_dir / "skills", "dn-al", "CHECK-CHOPS")
    workspace = tmp_path / "ws"
    dream = Dream(store=MemoryStore(workspace), provider=MagicMock(), model="test/model")
    assert "dn-al — CHECK-CHOPS skill" in dream._list_existing_skills()
    result = await dream._tools.get("read_file").execute(path=str(path))
    assert "CHECK-CHOPS" in str(result)


def test_restricted_tools_may_read_shared_skills(data_dir: Path, tmp_path: Path) -> None:
    from types import SimpleNamespace

    path = _skill(data_dir / "skills", "dn-al", "CHECK-CHOPS")
    (data_dir / "config.json").write_text("{}")

    class Probe(_FsTool):
        name = "probe"
        description = "probe"
        parameters: dict = {}

        async def execute(self, **kwargs):
            return ""

    tool = Probe.create(SimpleNamespace(
        workspace=str(tmp_path / "ws"),
        config=SimpleNamespace(restrict_to_workspace=True, exec=SimpleNamespace(sandbox="")),
        file_state_store=None,
    ))
    assert tool._resolve(str(path)) == path.resolve()
    with pytest.raises(PermissionError):
        tool._resolve(str(data_dir / "config.json"))
