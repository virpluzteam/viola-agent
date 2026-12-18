"""``viola doctor``: check that a deployment's settings and credentials actually work.

Every check is read-only: nothing is created in Twilio, no usage is sent to billing and no
file under ``$VIOLA_DATA_DIR`` is changed. Each check reports one of :data:`OK`,
:data:`WARN`, :data:`FAIL` or :data:`SKIP`; ``viola doctor`` exits non-zero when any check
fails.

For each service, "credentials" says whether the keys are accepted; the other rows say
whether the feature will work with them (number, model, templates, ...).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from viola.settings import Settings

OK = "ok"
WARN = "warn"
FAIL = "fail"
SKIP = "skip"

TWILIO_API = "https://api.twilio.com/2010-04-01"
MESSAGING_API = "https://messaging.twilio.com/v1"
TWILIO_SANDBOX_NUMBER = "+14155238886"


@dataclass(frozen=True)
class Check:
    section: str
    name: str
    status: str
    detail: str = ""

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def _short(text: str, limit: int = 200) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _error_message(resp: httpx.Response) -> str:
    """The provider's error message, or the start of the body."""
    try:
        data = resp.json()
    except ValueError:
        return _short(resp.text)
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict) and err.get("message"):
            return _short(str(err["message"]))
        if isinstance(err, str):
            return _short(err)
        if data.get("message"):
            return _short(str(data["message"]))
    return _short(resp.text)


def _load_config() -> Any:
    from viola.config.loader import get_config_path, load_config, resolve_config_env_vars

    return resolve_config_env_vars(load_config(get_config_path()))


def _ping_redis(url: str) -> None:
    import redis

    client = redis.Redis.from_url(url, socket_connect_timeout=3, socket_timeout=3)
    try:
        client.ping()
    finally:
        client.close()


class Doctor:
    """Runs every check. HTTP, config loading and Redis are injectable for tests."""

    def __init__(
        self,
        settings: Settings,
        http: httpx.Client,
        *,
        check_public: bool = False,
        load_config: Callable[[], Any] = _load_config,
        ping_redis: Callable[[str], None] = _ping_redis,
    ) -> None:
        self.settings = settings
        self.http = http
        self.check_public = check_public
        self._load_config = load_config
        self._ping_redis = ping_redis
        self.results: list[Check] = []

    # -- helpers -------------------------------------------------------------

    def _add(self, section: str, name: str, status: str, detail: str = "") -> str:
        self.results.append(Check(section, name, status, detail))
        return status

    def run(self) -> list[Check]:
        for section, check in (
            ("Settings", self.check_settings),
            ("Config", self.check_config),
            ("Twilio", self.check_twilio),
            ("LLM", self.check_llm),
            ("Billing", self.check_billing),
            ("Redis", self.check_redis),
            ("Public URL", self.check_public_url),
        ):
            try:
                check()
            except Exception as exc:  # noqa: BLE001 - one broken check must not hide the others
                self._add(section, "check", FAIL, f"unexpected error: {_short(str(exc))}")
        return self.results

    # -- settings (.env) -----------------------------------------------------

    def check_settings(self) -> None:
        s = self.settings
        problems = s.serve_problems()
        if problems:
            for problem in problems:
                self._add("Settings", ".env", FAIL, problem)
        else:
            self._add("Settings", ".env", OK, f"required values set (APP_ENV={s.app_env})")

        from viola.config.paths import default_data_dir

        data_dir = default_data_dir()
        if data_dir.is_dir():
            if os.access(data_dir, os.W_OK):
                self._add("Settings", "data dir", OK, f"{data_dir} is writable")
            else:
                self._add("Settings", "data dir", FAIL, f"{data_dir} is not writable")
        else:
            self._add("Settings", "data dir", WARN, f"{data_dir} does not exist yet (created on start)")

        url = s.public_base_url
        if not url:
            if s.twilio_enabled:
                self._add("Settings", "PUBLIC_BASE_URL", WARN,
                          "not set: Twilio signatures cannot be verified")
            return
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            self._add("Settings", "PUBLIC_BASE_URL", FAIL, f"{url!r} is not a URL")
        elif parts.path not in ("", "/") or parts.query:
            self._add("Settings", "PUBLIC_BASE_URL", WARN,
                      f"{url!r} has a path; use only scheme and host, e.g. https://agent.example.com")
        elif url.endswith("/"):
            self._add("Settings", "PUBLIC_BASE_URL", WARN, "remove the trailing slash")
        elif parts.scheme != "https":
            self._add("Settings", "PUBLIC_BASE_URL", WARN, "Twilio requires https in production")
        else:
            self._add("Settings", "PUBLIC_BASE_URL", OK, url)

    # -- config.json ---------------------------------------------------------

    def check_config(self) -> None:
        from viola.config.loader import get_config_path

        path = get_config_path()
        try:
            config = self._load_config()
        except Exception as exc:  # noqa: BLE001
            self._add("Config", "config.json", FAIL, _short(str(exc), 400))
            return
        if path.is_file():
            self._add("Config", "config.json", OK, f"loaded {path}")
        else:
            self._add("Config", "config.json", OK, "not present: using defaults")

        from viola.agent.profiles import build_policies

        policies = build_policies(config.profiles, config.tools.mcp_servers)
        for name, policy in policies.items():
            tools = ", ".join(policy.entries) if policy.entries else "none (chat only)"
            risky = policy.high_risk_entries()
            if risky:
                self._add("Config", f"{name} tools", WARN,
                          f"{tools}; high-risk: {', '.join(risky)}")
            else:
                self._add("Config", f"{name} tools", OK, tools)

        servers = sorted(config.tools.mcp_servers)
        if servers:
            self._add("Config", "MCP servers", OK,
                      f"{', '.join(servers)} (configured; connected on start)")

        auth = config.tools.backend_auth
        if auth.servers:
            if auth.token_url:
                detail = f"{', '.join(auth.servers)}; new tokens from {auth.token_url}"
                self._add("Config", "backend sign-in", OK, detail)
            else:
                self._add("Config", "backend sign-in", WARN,
                          f"{', '.join(auth.servers)}; no tokenUrl: refused tokens are not "
                          "renewed and WhatsApp users cannot sign in")

        self._check_shared_skills(config)

    def _check_shared_skills(self, config: Any) -> None:
        from viola.agent.skills import SkillsLoader

        defaults = config.agents.defaults
        loader = SkillsLoader(
            config.workspace_path, disabled_skills=set(defaults.disabled_skills or [])
        )
        folder = loader.shared_skills
        if not folder.exists():
            self._add("Config", "shared skills", OK, f"none ({folder} not present)")
            return
        try:
            names = sorted(
                s["name"] for s in loader.list_skills(filter_unavailable=False)
                if s["source"] == "shared"
            )
            always = set(loader.get_always_skills())
        except (OSError, UnicodeDecodeError) as exc:
            self._add("Config", "shared skills", FAIL, f"cannot read {folder}: {_short(str(exc))}")
            return
        if not names:
            self._add("Config", "shared skills", WARN,
                      f"no skill in use from {folder} (expected <name>/SKILL.md)")
            return
        inactive = [name for name in names if name not in always]
        detail = f"{', '.join(names)} (from {folder})"
        if inactive:
            self._add("Config", "shared skills", WARN,
                      f"{detail}; not given to the agent in full: {', '.join(inactive)} "
                      "(needs `always: true` and its requirements met)")
        else:
            self._add("Config", "shared skills", OK, detail)

    # -- Twilio --------------------------------------------------------------

    def check_twilio(self) -> None:
        s = self.settings
        if not s.twilio_enabled:
            self._add("Twilio", "credentials", SKIP,
                      "off: TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN not set")
            return
        auth = (s.twilio_account_sid, s.twilio_auth_token)
        try:
            resp = self.http.get(f"{TWILIO_API}/Accounts/{s.twilio_account_sid}.json", auth=auth)
        except httpx.HTTPError as exc:
            self._add("Twilio", "credentials", FAIL, f"cannot reach Twilio: {_short(str(exc))}")
            return
        if resp.status_code in (401, 403, 404):
            self._add("Twilio", "credentials", FAIL,
                      "rejected: check TWILIO_ACCOUNT_SID (AC...) and TWILIO_AUTH_TOKEN")
            return
        if resp.status_code >= 400:
            self._add("Twilio", "credentials", FAIL, f"HTTP {resp.status_code}: {_error_message(resp)}")
            return
        status = str(resp.json().get("status") or "").lower()
        if status and status != "active":
            self._add("Twilio", "credentials", FAIL, f"accepted, but the account is {status}")
            return
        self._add("Twilio", "credentials", OK, "accepted")

        # One unreachable endpoint must not hide the remaining Twilio checks.
        for name, check in (
            ("number", lambda: self._check_twilio_number(auth)),
            ("messaging service", lambda: self._check_twilio_service(auth)),
            ("templates", self._check_templates),
        ):
            try:
                check()
            except httpx.HTTPError as exc:
                self._add("Twilio", name, FAIL, f"cannot reach Twilio: {_short(str(exc))}")

    def _check_twilio_number(self, auth: tuple[str, str]) -> None:
        s = self.settings
        raw = s.twilio_whatsapp_number
        if not raw:
            return
        number = raw.removeprefix("whatsapp:").strip()
        if not number.startswith("+"):
            self._add("Twilio", "number", FAIL,
                      f"{raw!r}: write it as whatsapp:+<country code><number>")
            return
        if number == TWILIO_SANDBOX_NUMBER:
            self._add("Twilio", "number", WARN, f"{number} is the Twilio sandbox (testing only)")
            return
        resp = self.http.get(
            f"{TWILIO_API}/Accounts/{s.twilio_account_sid}/IncomingPhoneNumbers.json",
            params={"PhoneNumber": number}, auth=auth,
        )
        if resp.status_code >= 400:
            self._add("Twilio", "number", WARN,
                      f"could not list phone numbers: HTTP {resp.status_code}")
        elif resp.json().get("incoming_phone_numbers"):
            self._add("Twilio", "number", OK, f"{number} belongs to this account")
        else:
            self._add("Twilio", "number", WARN,
                      f"{number} is not one of this account's phone numbers; fine only if it "
                      "is a WhatsApp sender registered another way")

    def _check_twilio_service(self, auth: tuple[str, str]) -> None:
        sid = self.settings.twilio_service_sid
        if not sid:
            return
        resp = self.http.get(f"{MESSAGING_API}/Services/{sid}", auth=auth)
        if resp.status_code == 200:
            name = resp.json().get("friendly_name") or sid
            self._add("Twilio", "messaging service", OK, f"{sid} ({name})")
        elif resp.status_code == 404:
            self._add("Twilio", "messaging service", FAIL, f"{sid} not found in this account")
        else:
            self._add("Twilio", "messaging service", FAIL, f"HTTP {resp.status_code}")

    def _check_templates(self) -> None:
        from viola.notify.twilio_content import ContentClient, approval_statuses, summary_status

        s = self.settings
        client = ContentClient(self.http, s.twilio_account_sid, s.twilio_auth_token)
        reports = approval_statuses(client)
        if not reports:
            self._add("Twilio", "templates", WARN, "the template catalogue is empty")
            return
        groups: dict[str, list[str]] = {}
        for report in reports:
            groups.setdefault(summary_status(report.status), []).append(report.key)
        approved = len(groups.get("approved", []))
        total = len(reports)
        parts = [f"{approved}/{total} approved"]
        for label in ("pending", "rejected", "not submitted", "not created"):
            if groups.get(label):
                parts.append(f"{label}: {', '.join(groups[label])}")
        detail = "; ".join(parts)
        if approved == 0:
            hint = " (run `viola templates sync`)" if groups.get("not created") else ""
            self._add("Twilio", "templates", WARN,
                      f"{detail}{hint}: messages outside the 24-hour window cannot be sent")
        elif approved < total:
            self._add("Twilio", "templates", WARN, detail)
        else:
            self._add("Twilio", "templates", OK, detail)

    # -- LLM -----------------------------------------------------------------

    def check_llm(self) -> None:
        s = self.settings
        if not s.llm_api_key:
            self._add("LLM", "credentials", FAIL, "LLM_API_KEY is not set")
            return
        if not s.llm_model_default:
            self._add("LLM", "credentials", SKIP, "LLM_MODEL_DEFAULT is not set")
        else:
            self._check_llm_request()
        if s.llm_model_transcription:
            self._add("LLM", "transcription model", OK,
                      f"{s.llm_model_transcription} (set; not called, it needs audio)")
        else:
            self._add("LLM", "transcription model", WARN,
                      "LLM_MODEL_TRANSCRIPTION not set: voice notes are not transcribed")

    def _check_llm_request(self) -> None:
        s = self.settings
        url = s.api_base.rstrip("/") + "/chat/completions"
        try:
            resp = self.http.post(
                url,
                headers={"Authorization": f"Bearer {s.llm_api_key}"},
                json={
                    "model": s.llm_model_default,
                    "messages": [{"role": "user", "content": "Reply with: ok"}],
                    "max_tokens": 16,
                },
                timeout=30.0,
            )
        except httpx.HTTPError as exc:
            self._add("LLM", "credentials", FAIL, f"cannot reach {s.api_base}: {_short(str(exc))}")
            return
        code = resp.status_code
        if code in (401, 403):
            self._add("LLM", "credentials", FAIL,
                      f"{s.provider} rejected LLM_API_KEY: {_error_message(resp)}")
            self._add("LLM", "chat model", SKIP, "needs working credentials")
            return
        if code == 402:
            self._add("LLM", "credentials", FAIL, f"out of credits: {_error_message(resp)}")
            self._add("LLM", "chat model", SKIP, "needs credits")
            return
        self._add("LLM", "credentials", OK, f"accepted by {s.provider}")
        if code == 200:
            self._add("LLM", "chat model", OK, f"{s.llm_model_default} replied")
        elif code == 429:
            self._add("LLM", "chat model", WARN, f"rate-limited, try again: {_error_message(resp)}")
        elif code in (400, 404, 422):
            self._add("LLM", "chat model", FAIL,
                      f"{s.llm_model_default} was refused (check LLM_MODEL_DEFAULT): "
                      f"{_error_message(resp)}")
        else:
            self._add("LLM", "chat model", FAIL, f"HTTP {code}: {_error_message(resp)}")

    # -- Billing -------------------------------------------------------------

    def check_billing(self) -> None:
        s = self.settings
        if not s.billing_enabled:
            if not any((s.billing_service_url, s.billing_service_token,
                        s.billing_tenant_id, s.billing_consumer)):
                self._add("Billing", "service", SKIP, "off (no billing values set)")
            # A partly configured billing is already a Settings failure.
            return
        base = s.billing_service_url.rstrip("/")
        try:
            resp = self.http.get(f"{base}/health", timeout=10.0)
        except httpx.HTTPError as exc:
            self._add("Billing", "service", FAIL, f"cannot reach {base}: {_short(str(exc))}")
        else:
            if resp.status_code < 400:
                self._add("Billing", "service", OK, f"{base} is healthy")
            elif resp.status_code == 404:
                self._add("Billing", "service", OK, f"{base} is reachable (no /health endpoint)")
            else:
                self._add("Billing", "service", FAIL, f"{base}/health returned HTTP {resp.status_code}")

        from viola.billing import outbox_counts

        waiting, rejected = outbox_counts()
        if rejected:
            self._add("Billing", "records", WARN,
                      f"{rejected} rejected by the billing service: check BILLING_SERVICE_TOKEN, "
                      "BILLING_TENANT_ID, BILLING_CONSUMER and LLM_API_KEY_ID")
        elif waiting:
            self._add("Billing", "records", WARN, f"{waiting} waiting to be sent (retried every minute)")
        else:
            self._add("Billing", "records", OK,
                      "none rejected (the token is only proven by the first usage record)")

    # -- Redis ---------------------------------------------------------------

    def check_redis(self) -> None:
        s = self.settings
        if not s.redis_url:
            if s.is_production:
                return  # already a Settings failure
            self._add("Redis", "connection", WARN, "REDIS_URL not set: in-memory (development only)")
            return
        try:
            self._ping_redis(s.redis_url)
        except Exception as exc:  # noqa: BLE001
            self._add("Redis", "connection", FAIL, f"cannot reach Redis: {_short(str(exc))}")
            return
        self._add("Redis", "connection", OK, "PING ok")

    # -- Public URL ----------------------------------------------------------

    def check_public_url(self) -> None:
        url = self.settings.public_base_url.rstrip("/")
        if not url:
            return
        if not self.check_public:
            self._add("Public URL", "webhook", SKIP, "pass --public to call it over the internet")
            return
        target = f"{url}/twilio/webhook"
        try:
            resp = self.http.get(target, timeout=10.0)
        except httpx.HTTPError as exc:
            self._add("Public URL", "webhook", FAIL, f"cannot reach {target}: {_short(str(exc))}")
            return
        if resp.status_code == 200:
            self._add("Public URL", "webhook", OK, f"{target} answers")
        else:
            self._add("Public URL", "webhook", FAIL, f"{target} returned HTTP {resp.status_code}")


def run_doctor(settings: Settings, *, check_public: bool = False, timeout: float = 15.0) -> list[Check]:
    with httpx.Client(timeout=timeout, follow_redirects=False) as http:
        return Doctor(settings, http, check_public=check_public).run()


def has_failures(results: list[Check]) -> bool:
    return any(r.status == FAIL for r in results)


__all__ = ["FAIL", "OK", "SKIP", "WARN", "Check", "Doctor", "has_failures", "run_doctor"]
