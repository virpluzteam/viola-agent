from __future__ import annotations

import re
from pathlib import Path

import pytest

from identity_mcp import load_fragment

_SERVER_MODULES: dict[str, str] = {
    "backend-inbox": "crud_inbox.server",
    "backend-identity": "crud_identity",
}


def _tools_in_server_module(module_name: str) -> set[str]:
    root = Path(__file__).resolve().parent.parent
    module_path = root / module_name.replace(".", "/")
    module_path = module_path.with_suffix(".py")
    text = module_path.read_text(encoding="utf-8")
    return set(re.findall(r"@mcp\.tool\(\)\s*\nasync def (\w+)", text))


@pytest.mark.parametrize("server_key,module_name", list(_SERVER_MODULES.items()))
def test_fragment_enabled_tools_exist_in_server(server_key: str, module_name: str) -> None:
    fragment = load_fragment()
    server = fragment[server_key]
    enabled = server["enabledTools"]
    declared = _tools_in_server_module(module_name)
    missing = [tool for tool in enabled if tool not in declared]
    assert missing == [], f"{server_key}: enabled tools not declared in {module_name}: {missing}"


def test_fragment_has_identity_and_inbox_servers() -> None:
    fragment = load_fragment()
    assert set(fragment.keys()) == set(_SERVER_MODULES.keys())
