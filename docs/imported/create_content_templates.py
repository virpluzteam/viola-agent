"""Create Twilio Content templates from YAML and optionally submit for WhatsApp approval.

Usage:
  # credentials from services/notification-service/.env or infra/deployment/.env
  poetry run python -m scripts.create_content_templates [--submit-whatsapp] [--dry-run]
  poetry run python -m scripts.create_content_templates --only leave_ --submit-whatsapp
  poetry run python -m scripts.create_content_templates --status

Docs:
  https://www.twilio.com/docs/content/create-templates-with-the-content-template-builder
  https://www.twilio.com/docs/content/content-api-resources
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parents[1]
CONTENT_API = "https://content.twilio.com/v1/Content"
_REEXEC_MARK = "_EGG_NTF_POETRY_REEXEC"
_INSTALL_HINT = (
    "Missing notification-service dependencies (httpx).\n"
    "The repo-root venv is not the Poetry env for this service.\n"
    "From services/notification-service run:\n"
    "  deactivate 2>/dev/null || true\n"
    "  poetry install\n"
    "  poetry run python -m scripts.create_content_templates --status"
)


def _strip_hijacked_venv(env: dict[str, str]) -> dict[str, str]:
    """Drop repo-root ``venv`` from VIRTUAL_ENV and PATH so Poetry can see its own env."""
    venv = env.get("VIRTUAL_ENV", "")
    if not venv:
        return env
    venv_bin = str((Path(venv) / "bin").resolve())
    env["PATH"] = os.pathsep.join(
        p for p in env.get("PATH", "").split(os.pathsep) if p and str(Path(p).resolve()) != venv_bin
    )
    env.pop("VIRTUAL_ENV", None)
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    return env


def _poetry_env_python(poetry: str, env: dict[str, str]) -> Path | None:
    info = subprocess.run(
        [poetry, "env", "info", "-p"],
        capture_output=True,
        text=True,
        cwd=SERVICE_ROOT,
        env=env,
    )
    root = info.stdout.strip()
    if not root:
        return None
    python = Path(root) / "bin" / "python"
    return python if python.is_file() else None


def _python_has_httpx(python: Path) -> bool:
    probe = subprocess.run([str(python), "-c", "import httpx"], capture_output=True, cwd=SERVICE_ROOT)
    return probe.returncode == 0


def _reexec(python_or_poetry: str, args: list[str], env: dict[str, str]) -> None:
    os.chdir(SERVICE_ROOT)
    os.execve(python_or_poetry, args, env)


def _ensure_poetry_env() -> None:
    """Repo-root ``venv`` makes ``poetry run`` use the wrong interpreter (no httpx)."""
    try:
        import httpx  # noqa: F401
        return
    except ImportError:
        pass
    if os.environ.get(_REEXEC_MARK) == "1":
        raise SystemExit(_INSTALL_HINT)
    poetry = shutil.which("poetry")
    if not poetry:
        raise SystemExit("poetry not found on PATH")
    env = _strip_hijacked_venv(os.environ.copy())
    env[_REEXEC_MARK] = "1"
    module_args = ["-m", "scripts.create_content_templates", *sys.argv[1:]]
    existing = _poetry_env_python(poetry, env)
    if existing and _python_has_httpx(existing):
        _reexec(str(existing), [str(existing), *module_args], env)
    install = subprocess.run([poetry, "install", "--no-interaction"], cwd=SERVICE_ROOT, env=env)
    if install.returncode != 0:
        raise SystemExit(_INSTALL_HINT)
    _reexec(poetry, [poetry, "run", "python", *module_args], env)


_ensure_poetry_env()

import httpx  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

for env_path in (
    SERVICE_ROOT / ".env",
    SERVICE_ROOT / "deployment" / ".env",
):
    load_dotenv(env_path)

sys.path.insert(0, str(SERVICE_ROOT))

from src.domain.templates import (  # noqa: E402
    load_content_sid_map,
    load_template_defs,
    map_key,
    prune_content_sid_map,
    save_content_sid_map,
)
from src.infrastructure.paths import (  # noqa: E402
    default_catalog_path,
    default_sid_map_path,
    env_file_candidates,
)

for env_path in env_file_candidates():
    load_dotenv(env_path)

TEMPLATES_YAML = default_catalog_path()
SID_MAP_PATH = default_sid_map_path()

_PLACEHOLDER_RE_PREFIX = "HX" + "0" * 30


def _is_placeholder_sid(sid: str) -> bool:
    return sid.startswith(_PLACEHOLDER_RE_PREFIX)


def _samples_for(locale: str, variables: list[dict]) -> dict[str, str]:
    sample_key = "sample_zh_HK" if locale == "zh_HK" else "sample_en"
    return {str(v["index"]): str(v.get(sample_key) or v.get("sample_en") or "sample") for v in variables}


def _auth() -> tuple[str, str]:
    account_sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
    auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    if not account_sid or not auth_token:
        raise SystemExit("TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN are required")
    return account_sid, auth_token


def _build_types(content_type: str, body: str, locale_data: dict) -> dict:
    """Build the ``types`` payload for the Twilio Content API."""
    if content_type == "twilio/quick-reply":
        actions_raw = locale_data.get("actions") or []
        actions = [{"title": a["title"], "id": a["id"]} for a in actions_raw]
        return {
            "twilio/quick-reply": {"body": body, "actions": actions},
            "twilio/text": {"body": body},
        }
    if content_type == "whatsapp/authentication":
        # Meta writes the message text itself for AUTHENTICATION templates; {{1}} is the code.
        return {
            "whatsapp/authentication": {
                "add_security_recommendation": True,
                "code_expiration_minutes": int(locale_data.get("code_expiration_minutes", 5)),
                "actions": [{"type": "COPY_CODE", "copy_code_text": locale_data.get("copy_code_text", "Copy code")}],
            }
        }
    return {"twilio/text": {"body": body}}


def _approval_name(template_id: str, language: str, friendly_name: str | None = None) -> str:
    """WhatsApp approval ``name`` — lowercase, underscores, unique per locale.

    Prefer ``friendly_name`` so a Meta rejection can be retried by bumping it to ``_v2``.
    """
    raw = friendly_name or f"{template_id}_{language}"
    return raw.lower().replace("-", "_")


_ALREADY_SUBMITTED = frozenset({"approved", "pending", "received", "submitted"})


def _submit_whatsapp(
    http: httpx.Client,
    auth: tuple[str, str],
    content_sid: str,
    template_id: str,
    language: str,
    category: str,
    friendly_name: str | None = None,
) -> None:
    name = _approval_name(template_id, language, friendly_name)
    status_resp = http.get(f"{CONTENT_API}/{content_sid}/ApprovalRequests", auth=auth)
    if status_resp.status_code == 200:
        wa = (status_resp.json().get("whatsapp") or {})
        status = str(wa.get("status") or "").lower()
        if status in _ALREADY_SUBMITTED:
            extra = f" rejection_reason={wa.get('rejection_reason')}" if wa.get("rejection_reason") else ""
            print(f"  WhatsApp approval already {status} name={name}{extra}")
            return
        if status == "rejected":
            print(
                f"  WhatsApp approval rejected name={name} "
                f"reason={wa.get('rejection_reason') or wa} — bump friendly_name/_v2, do not reuse"
            )
            return

    approval = http.post(
        f"{CONTENT_API}/{content_sid}/ApprovalRequests/whatsapp",
        auth=auth,
        json={"name": name, "category": category},
    )
    if approval.status_code >= 400:
        raise SystemExit(
            f"WhatsApp approval submit failed for {template_id}:{language} ({content_sid}): "
            f"HTTP {approval.status_code} {approval.text}"
        )
    status = approval.json().get("status", approval.json())
    print(f"  WhatsApp approval name={name} status={status}")


def create_templates(
    *,
    submit_whatsapp: bool,
    dry_run: bool,
    only_prefix: str | None = None,
) -> dict[str, str]:
    auth = None if dry_run else _auth()
    defs = load_template_defs(TEMPLATES_YAML)
    existing = prune_content_sid_map(load_content_sid_map(SID_MAP_PATH), defs)
    created = dict(existing)

    with httpx.Client(timeout=60.0) as http:
        if not dry_run:
            assert auth is not None
            probe = http.get("https://api.twilio.com/2010-04-01/Accounts.json", auth=auth, params={"PageSize": 1})
            if probe.status_code == 401:
                raise SystemExit(
                    "Twilio auth failed (HTTP 401 / error 20003 Authenticate).\n"
                    "The .env vars ARE loaded, but Account SID + Auth Token are rejected by Twilio.\n"
                    "Fix:\n"
                    "  1. Open https://console.twilio.com/ → Account → API keys & tokens\n"
                    "  2. Copy Account SID into TWILIO_ACCOUNT_SID (must start with AC)\n"
                    "  3. Click 'Create new Auth Token' (or copy the LIVE Auth Token, not Test)\n"
                    "  4. Paste into TWILIO_AUTH_TOKEN in BOTH:\n"
                    "       services/notification-service/.env\n"
                    "       services/notification-service/deployment/.env\n"
                    "  5. Do not use API Key Secret (SK…) here — only the Account Auth Token\n"
                    "Then re-run this command.")

            probe.raise_for_status()

        for item in defs:
            template_id = item["template_id"]
            if only_prefix and not template_id.startswith(only_prefix):
                continue
            category = item.get("category", "UTILITY")
            content_type = item.get("content_type", "twilio/text")
            variables = item.get("variables") or []
            for language, locale in (item.get("locales") or {}).items():
                key = map_key(template_id, language)
                friendly_name = locale["friendly_name"]
                existing_sid = created.get(key, "")
                if existing_sid and existing_sid.startswith("HX") and not _is_placeholder_sid(existing_sid):
                    print(f"skip existing {key} -> {existing_sid}")
                    if submit_whatsapp and not dry_run:
                        assert auth is not None
                        _submit_whatsapp(
                            http, auth, existing_sid, template_id, language, category, friendly_name
                        )
                    continue

                body = " ".join(locale["body"].split())
                types_payload = _build_types(content_type, body, locale)
                payload = {
                    "friendly_name": friendly_name,
                    "language": language,
                    "variables": _samples_for(language, variables),
                    "types": types_payload,
                }
                print(f"create {key} friendly_name={friendly_name} content_type={content_type}")
                if dry_run:
                    print("  [dry-run] would create Content template")
                    if submit_whatsapp:
                        print(
                            "  [dry-run] would submit WhatsApp approval "
                            f"name={_approval_name(template_id, language, friendly_name)}"
                        )
                    continue

                assert auth is not None
                resp = http.post(CONTENT_API, auth=auth, json=payload)
                if resp.status_code >= 400:
                    raise SystemExit(f"Create failed for {key}: HTTP {resp.status_code} {resp.text}")
                content_sid = resp.json()["sid"]
                created[key] = content_sid
                save_content_sid_map(SID_MAP_PATH, created)
                print(f"  ContentSid={content_sid}")

                if submit_whatsapp:
                    _submit_whatsapp(
                        http, auth, content_sid, template_id, language, category, friendly_name
                    )

    if not dry_run:
        save_content_sid_map(SID_MAP_PATH, created)
        print(f"wrote {SID_MAP_PATH}")
    return created


def poll_status(*, only_prefix: str | None = None) -> None:
    """Poll WhatsApp approval status for all templates with real SIDs."""
    auth = _auth()
    defs = load_template_defs(TEMPLATES_YAML)
    sid_map = load_content_sid_map(SID_MAP_PATH)

    with httpx.Client(timeout=30.0) as http:
        for item in defs:
            template_id = item["template_id"]
            if only_prefix and not template_id.startswith(only_prefix):
                continue
            for language in (item.get("locales") or {}):
                key = map_key(template_id, language)
                sid = sid_map.get(key, "")
                if not sid or _is_placeholder_sid(sid):
                    continue
                url = f"{CONTENT_API}/{sid}/ApprovalRequests"
                resp = http.get(url, auth=auth)
                if resp.status_code == 200:
                    data = resp.json()
                    wa = data.get("whatsapp", {})
                    status = wa.get("status", "unknown")
                    rejection = wa.get("rejection_reason", "")
                    extra = f" rejection_reason={rejection}" if rejection else ""
                    print(f"{key} ({sid}): {status}{extra}")
                else:
                    print(f"{key} ({sid}): HTTP {resp.status_code}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Create Twilio Content templates for alerts")
    parser.add_argument(
        "--submit-whatsapp",
        action="store_true",
        help="Submit each new template for Meta WhatsApp approval (UTILITY)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print actions without calling Twilio")
    parser.add_argument(
        "--only",
        default=None,
        metavar="PREFIX",
        help="Only process templates whose template_id starts with PREFIX (e.g. leave_)",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Poll WhatsApp approval status for templates with real SIDs",
    )
    args = parser.parse_args()

    if args.status:
        poll_status(only_prefix=args.only)
        return

    create_templates(
        submit_whatsapp=args.submit_whatsapp,
        dry_run=args.dry_run,
        only_prefix=args.only,
    )


if __name__ == "__main__":
    main()
