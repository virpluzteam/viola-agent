"""Template catalogue (``templates.yaml``) and the ContentSid map.

- The catalogue is ``$VIOLA_DATA_DIR/templates.yaml`` when that file exists, otherwise the
  copy shipped in this package.
- The ContentSid map is ``$VIOLA_DATA_DIR/content_sid_map.json``: one entry per
  ``<template_id>:<locale>`` with the Twilio ContentSid and the WhatsApp approval status.
  It is written by ``viola templates sync`` / ``viola templates status`` and read by
  :func:`viola.notify.send`.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from viola.config.paths import default_data_dir

PACKAGED_CATALOGUE = Path(__file__).with_name("templates.yaml")
DEFAULT_LOCALE = "en"
APPROVED = "approved"

_PLACEHOLDER = re.compile(r"\{\{\s*(\d+)\s*\}\}")


@dataclass(frozen=True)
class TemplateLocale:
    locale: str
    friendly_name: str
    body: str
    actions: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class TemplateDef:
    template_id: str
    category: str = "UTILITY"
    content_type: str = "twilio/text"
    description: str = ""
    variables: tuple[dict[str, Any], ...] = ()
    locales: dict[str, TemplateLocale] = field(default_factory=dict)

    def variable_indexes(self) -> list[str]:
        return [str(v["index"]) for v in self.variables]

    def resolve_variables(self, given: dict[str, Any] | None) -> tuple[dict[str, str], list[str]]:
        """Map names or indexes to ``{"1": ..., "2": ...}``; also return missing indexes."""
        given = {str(k): v for k, v in (given or {}).items()}
        out: dict[str, str] = {}
        for var in self.variables:
            index, name = str(var["index"]), str(var.get("name") or "")
            value = given.get(index, given.get(name) if name else None)
            if value is not None and str(value).strip():
                out[index] = _clean_variable(str(value))
        missing = [i for i in self.variable_indexes() if i not in out]
        return out, missing

    def render(self, locale: str, variables: dict[str, str]) -> str:
        body = self.locales[locale].body
        return _PLACEHOLDER.sub(lambda m: variables.get(m.group(1), m.group(0)), body)


def _clean_variable(value: str) -> str:
    """WhatsApp rejects template variables with newlines, tabs or 4+ consecutive spaces."""
    return re.sub(r"\s+", " ", value).strip()


def catalogue_path() -> Path:
    override = default_data_dir() / "templates.yaml"
    return override if override.is_file() else PACKAGED_CATALOGUE


def load_catalogue(path: Path | None = None) -> dict[str, TemplateDef]:
    raw = yaml.safe_load((path or catalogue_path()).read_text(encoding="utf-8")) or {}
    out: dict[str, TemplateDef] = {}
    for item in raw.get("templates") or []:
        template_id = str(item["template_id"])
        locales = {
            str(lang): TemplateLocale(
                locale=str(lang),
                friendly_name=str(data.get("friendly_name") or f"{template_id}_{lang}".lower()),
                body=" ".join(str(data.get("body") or "").split()),
                actions=tuple(data.get("actions") or ()),
            )
            for lang, data in (item.get("locales") or {}).items()
        }
        out[template_id] = TemplateDef(
            template_id=template_id,
            category=str(item.get("category") or "UTILITY"),
            content_type=str(item.get("content_type") or "twilio/text"),
            description=str(item.get("description") or ""),
            variables=tuple(item.get("variables") or ()),
            locales=locales,
        )
    return out


def map_key(template_id: str, locale: str) -> str:
    return f"{template_id}:{locale}"


def sid_map_path() -> Path:
    return default_data_dir() / "content_sid_map.json"


def load_sid_map(path: Path | None = None) -> dict[str, dict[str, Any]]:
    path = path or sid_map_path()
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8") or "{}")
    out: dict[str, dict[str, Any]] = {}
    for key, value in data.items():
        # The old notification-service map stored a bare ContentSid string.
        out[key] = {"sid": value, "status": "unknown"} if isinstance(value, str) else dict(value)
    return out


def save_sid_map(data: dict[str, dict[str, Any]], path: Path | None = None) -> Path:
    """Write atomically so a crash never leaves a half-written map on the volume."""
    path = path or sid_map_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return path


def update_entry(data: dict[str, dict[str, Any]], key: str, **fields: Any) -> dict[str, Any]:
    entry = data.setdefault(key, {})
    entry.update({k: v for k, v in fields.items() if v is not None})
    entry["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return entry
