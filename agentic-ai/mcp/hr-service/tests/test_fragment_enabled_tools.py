from __future__ import annotations

import re
from pathlib import Path

import pytest

from hr_mcp import load_fragment

_SERVER_MODULES: dict[str, tuple[str, ...]] = {
    "backend-hr-worksite": ("crud_worksite",),
    "backend-hr-attendance": ("crud_attendance_punch",),
    "backend-hr-check-in-link": ("crud_check_in_link",),
    "backend-hr-leave": ("crud_leave_application",),
}


def _tools_in_server_module(module_name: str) -> set[str]:
    root = Path(__file__).resolve().parent.parent
    module_path = root / f"{module_name}.py"
    text = module_path.read_text(encoding="utf-8")
    return set(re.findall(r"@mcp\.tool\(\)\s*\nasync def (\w+)", text))


@pytest.mark.parametrize("server_key,module_names", list(_SERVER_MODULES.items()))
def test_fragment_enabled_tools_exist_in_server(server_key: str, module_names: tuple[str, ...]) -> None:
    fragment = load_fragment()
    server = fragment[server_key]
    enabled = server["enabledTools"]
    declared: set[str] = set()
    for module_name in module_names:
        declared.update(_tools_in_server_module(module_name))
    missing = [tool for tool in enabled if tool not in declared]
    assert missing == [], f"{server_key}: enabled tools not declared in {module_names}: {missing}"


def test_fragment_has_worksite_attendance_and_leave_servers() -> None:
    fragment = load_fragment()
    assert set(fragment.keys()) == set(_SERVER_MODULES.keys())
