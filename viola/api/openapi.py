"""OpenAPI 3.1 description of the HTTP API served by ``viola serve``.

This is the contract for callers (the portal backend, ops tooling). It is built from code:

- request and response bodies are the Pydantic models below; ``tests/api/test_openapi.py``
  checks them against what the handlers actually return (``NotifyResult``, the chat
  completion payload, ...)
- limits and status codes come from the modules that enforce them (``MAX_ID_LENGTH``,
  the portal and WhatsApp rate limits, ``viola.notify.service.HTTP_STATUS``, ...)
- every route registered by :func:`viola.api.server.create_app` must have an entry here,
  and nothing else may (also checked by the test)

``viola openapi`` prints the document; ``docs/openapi.json`` is the committed copy (the
test fails when it is out of date: regenerate it with
``viola openapi --output docs/openapi.json``).

The models document the wire format only. The handlers keep their own validation, so the
error messages and status codes stay exactly as they are.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import models_json_schema

from viola.api import server
from viola.api import twilio_webhook as twilio
from viola.notify import service as notify_service
from viola.notify.catalog import DEFAULT_LOCALE
from viola.utils.media_decode import MAX_FILE_SIZE

OPENAPI_VERSION = "3.1.0"
_REF = "#/components/schemas/{model}"
_ID_PATTERN = r"^[^\s:]+$"
_SESSION_PATTERN = r"^\S+$"


# ---------------------------------------------------------------------------
# Shared
# ---------------------------------------------------------------------------


class ErrorDetail(BaseModel):
    message: str
    type: str = Field(
        description="`invalid_request_error`, `authentication_error`, `not_found`, "
        "`rate_limit_error`, `server_error` or `service_unavailable`",
    )
    code: int = Field(description="Same as the HTTP status")


class ErrorResponse(BaseModel):
    """OpenAI-style error body used by every `/v1/*` route except `/v1/notify` results."""

    error: ErrorDetail


# ---------------------------------------------------------------------------
# /v1/chat/completions
# ---------------------------------------------------------------------------


class TextPart(BaseModel):
    type: Literal["text"]
    text: str


class ImageUrl(BaseModel):
    url: str = Field(
        description="A base64 `data:` URL. Remote URLs are rejected with 400; upload files "
        "with multipart/form-data instead.",
        examples=["data:image/png;base64,iVBORw0KGgo..."],
    )


class ImagePart(BaseModel):
    type: Literal["image_url"]
    image_url: ImageUrl


class UserMessage(BaseModel):
    role: Literal["user"]
    content: str | list[TextPart | ImagePart]


class ChatCompletionRequest(BaseModel):
    """JSON body. The agent keeps the conversation history, so send only the new message."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "user": "u_42",
                    "session_id": "support-7",
                    "messages": [{"role": "user", "content": "What are your opening hours?"}],
                }
            ]
        }
    )

    messages: list[UserMessage] = Field(
        min_length=1,
        max_length=1,
        description="Exactly one message with role `user`.",
    )
    user: str = Field(
        min_length=1,
        max_length=server.MAX_ID_LENGTH,
        pattern=_ID_PATTERN,
        description="The portal user, as authenticated by the portal backend. Billed as "
        "`portal:<user>`. No spaces, control characters or `:`.",
    )
    session_id: str | None = Field(
        default=None,
        max_length=server.MAX_ID_LENGTH,
        pattern=_SESSION_PATTERN,
        description="Conversation within this user's sessions. The session is "
        f"`portal:<user>:<session_id>`. Empty or missing means "
        f"`{server.DEFAULT_PORTAL_SESSION_ID}`.",
    )
    model: str | None = Field(
        default=None,
        description="Optional. Must equal the id returned by `GET /v1/models` if given.",
    )
    stream: bool = Field(
        default=False,
        description="`true` returns `text/event-stream` with `chat.completion.chunk` "
        "events, ending with `data: [DONE]`.",
    )


class ChatCompletionMultipartRequest(BaseModel):
    """multipart/form-data body, for file uploads."""

    user: str = Field(
        min_length=1,
        max_length=server.MAX_ID_LENGTH,
        pattern=_ID_PATTERN,
        description="Same as in the JSON body.",
    )
    message: str | None = Field(
        default=None, description="The user's text. Defaults to a request to analyse the files."
    )
    session_id: str | None = Field(default=None, description="Same as in the JSON body.")
    model: str | None = Field(default=None, description="Same as in the JSON body.")
    files: list[bytes] = Field(
        default_factory=list,
        description=f"Files to attach (field name `files` or `file`), at most "
        f"{MAX_FILE_SIZE // (1024 * 1024)} MB each.",
        json_schema_extra={"items": {"type": "string", "format": "binary"}},
    )


class MediaAttachment(BaseModel):
    token: str = Field(description="Download it with `GET /v1/media/{token}` within 1 hour.")
    filename: str
    content_type: str


class AssistantMessage(BaseModel):
    role: Literal["assistant"]
    content: str
    media: list[MediaAttachment] | None = Field(
        default=None, description="Files the agent produced, if any."
    )
    metadata: dict[str, Any] | None = None


class Choice(BaseModel):
    index: int
    message: AssistantMessage
    finish_reason: Literal["stop"]


class Usage(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class ChatCompletionResponse(BaseModel):
    id: str
    object: Literal["chat.completion"]
    created: int
    model: str
    choices: list[Choice]
    usage: Usage


class ChunkDelta(BaseModel):
    content: str | None = None


class ChunkChoice(BaseModel):
    index: int
    delta: ChunkDelta
    finish_reason: Literal["stop"] | None


class ChatCompletionChunk(BaseModel):
    """One `data:` event of a streamed response."""

    id: str
    object: Literal["chat.completion.chunk"]
    created: int
    model: str
    choices: list[ChunkChoice]


# ---------------------------------------------------------------------------
# /v1/notify
# ---------------------------------------------------------------------------

NotifyStatus = Literal[
    "sent",
    "template_required",
    "twilio_error",
    "idempotency_conflict",
    "in_progress",
    "invalid_request",
]


class NotifyRequest(BaseModel):
    """Send one proactive WhatsApp message under the 24-hour rule.

    Inside the 24-hour window with `fallback_text`: the text is sent. Otherwise the
    approved `template_id` is sent. With neither possible nothing is sent (422).
    """

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "to": "+85212345678",
                    "template_id": "reminder",
                    "variables": {"reminder_text": "your appointment is tomorrow at 10:00"},
                    "fallback_text": "Hi! Your appointment is tomorrow at 10:00.",
                    "idempotency_key": "appt-123-reminder",
                }
            ]
        }
    )

    to: str = Field(description="WhatsApp number in E.164 form.", examples=["+85212345678"])
    template_id: str | None = Field(
        default=None,
        description="A template from the deployment's catalogue (`templates.yaml`).",
    )
    variables: dict[str, str | int | float] | None = Field(
        default=None,
        description='Template variables by position (`"1"`) or by name.',
    )
    locale: str | None = Field(
        default=None,
        description=f"Template locale. Missing or without an approved template: "
        f"`{DEFAULT_LOCALE}`.",
    )
    fallback_text: str | None = Field(
        default=None, description="Free text, used only while the 24-hour window is open."
    )
    idempotency_key: str = Field(
        min_length=1,
        max_length=255,
        description="Required. A repeated key never sends twice: the first result is "
        "returned for 7 days. A key whose send failed may be retried with the same body.",
    )


class NotifyResponse(BaseModel):
    """The outcome. The HTTP status follows `status`."""

    status: NotifyStatus
    idempotency_key: str = ""
    mode: Literal["text", "template"] | None = None
    to: str | None = None
    template_id: str | None = None
    locale: str | None = None
    content_sid: str | None = None
    message_sids: list[str] = Field(default_factory=list)
    reason: str | None = Field(default=None, description="Why it was not sent, when it wasn't.")
    replayed: bool = Field(
        default=False, description="`true` when this is the stored result of an earlier call."
    )


# ---------------------------------------------------------------------------
# Other routes
# ---------------------------------------------------------------------------


class ModelInfo(BaseModel):
    id: str
    object: Literal["model"]
    created: int
    owned_by: str


class ModelList(BaseModel):
    object: Literal["list"]
    data: list[ModelInfo]


class DiagResponse(BaseModel):
    mcp_servers_configured: list[str]
    mcp_servers_connected: list[str]
    mcp_servers_failed: list[str]
    mcp_tools: list[str]
    tools_total: int


class HealthResponse(BaseModel):
    status: Literal["ok"]


class TwilioInboundForm(BaseModel):
    """The form Twilio posts (abridged; Twilio sends more fields)."""

    model_config = ConfigDict(extra="allow")

    From: str = Field(examples=["whatsapp:+85212345678"])
    To: str = Field(examples=["whatsapp:+14155238886"])
    Body: str | None = None
    MessageSid: str | None = None
    NumMedia: str | None = None


_MODELS: list[tuple[type[BaseModel], Literal["validation", "serialization"]]] = [
    (ErrorResponse, "serialization"),
    (ChatCompletionRequest, "validation"),
    (ChatCompletionMultipartRequest, "validation"),
    (ChatCompletionResponse, "serialization"),
    (ChatCompletionChunk, "serialization"),
    (NotifyRequest, "validation"),
    (NotifyResponse, "serialization"),
    (ModelList, "serialization"),
    (DiagResponse, "serialization"),
    (HealthResponse, "serialization"),
    (TwilioInboundForm, "validation"),
]


# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------


def _ref(model: type[BaseModel]) -> dict[str, str]:
    return {"$ref": _REF.format(model=model.__name__)}


def _json(model: type[BaseModel], description: str) -> dict[str, Any]:
    return {"description": description, "content": {"application/json": {"schema": _ref(model)}}}


def _error(description: str) -> dict[str, Any]:
    return _json(ErrorResponse, description)


def _plain(description: str) -> dict[str, Any]:
    return {"description": description}


_V1_ERRORS = {
    "401": _error("Missing or wrong server key."),
    "404": _error("No server key is configured on this deployment: the API is off."),
}

_NOTIFY_DESCRIPTIONS = {
    notify_service.SENT: "Sent (`mode` is `text` or `template`), or the stored result of "
    "an earlier send with the same `idempotency_key` (`replayed: true`).",
    notify_service.TEMPLATE_REQUIRED: "Not sent: the 24-hour window is closed and there is "
    "no approved template. A rule, not a failure; `reason` says what is missing.",
    notify_service.TWILIO_ERROR: "Twilio refused or failed the send. Safe to retry with "
    "the same key.",
    notify_service.CONFLICT: "`idempotency_conflict`: the key was used with a different "
    "body. `in_progress`: the first request with this key is still sending.",
    notify_service.INVALID: "Bad request: missing `idempotency_key`, bad number, unknown "
    "template, missing variables, or neither `template_id` nor `fallback_text`.",
}


def _notify_responses() -> dict[str, Any]:
    """One response per HTTP status in ``viola.notify.service.HTTP_STATUS``."""
    by_status: dict[int, list[str]] = {}
    for result, http in notify_service.HTTP_STATUS.items():
        by_status.setdefault(http, []).append(result)
    responses: dict[str, Any] = {}
    for http in sorted(by_status):
        results = by_status[http]
        text = " ".join(
            dict.fromkeys(_NOTIFY_DESCRIPTIONS.get(r, f"`{r}`") for r in results)
        )
        responses[str(http)] = _json(NotifyResponse, f"`status`: {', '.join(results)}. {text}")
    responses.update(_V1_ERRORS)
    responses["503"] = _error("Redis is unavailable (production): the window can't be checked.")
    return dict(sorted(responses.items()))


def _chat_completions() -> dict[str, Any]:
    return {
        "post": {
            "tags": ["portal"],
            "operationId": "createChatCompletion",
            "summary": "Talk to the agent as a portal user",
            "description": (
                "OpenAI-compatible chat completion, for the portal **backend** (never put the "
                "server key in a browser). The backend authenticates its user and passes it "
                "as `user`; the agent keeps the history per `portal:<user>:<session_id>` and "
                "bills `portal:<user>`. Tools follow the `portal` profile in `config.json`.\n\n"
                f"Each `portal:<user>` may make {server.PORTAL_RATE_LIMIT_MAX} requests per "
                f"{int(server.PORTAL_RATE_LIMIT_WINDOW_S)} s (a backstop; the backend should "
                "rate-limit its users first). One turn runs per session at a time."
            ),
            "security": [{"serverKey": []}],
            "parameters": [
                {
                    "name": server.BACKEND_TOKEN_HEADER,
                    "in": "header",
                    "required": False,
                    "schema": {"type": "string"},
                    "description": "The user's token for the project's backend, given to the "
                    "tools in `tools.backendAuth`. The model never sees it. Ignored when that "
                    "setting is off.",
                },
                {
                    "name": server.BACKEND_MOBILE_HEADER,
                    "in": "header",
                    "required": False,
                    "schema": {"type": "string", "pattern": r"^\+?[0-9]{6,15}$"},
                    "description": "The user's verified phone number, used to get a new token "
                    "from `tokenUrl` when the backend refuses the current one.",
                },
            ],
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": _ref(ChatCompletionRequest)},
                    "multipart/form-data": {"schema": _ref(ChatCompletionMultipartRequest)},
                },
            },
            "responses": {
                "200": {
                    "description": "The reply. With `stream: true`, a `text/event-stream` of "
                    "`ChatCompletionChunk` events ending with `data: [DONE]`.",
                    "content": {
                        "application/json": {"schema": _ref(ChatCompletionResponse)},
                        "text/event-stream": {
                            "schema": {
                                "type": "string",
                                "description": "Server-sent events. Each `data:` line is a "
                                "`ChatCompletionChunk` (see `x-event-schema`); the last is "
                                "`data: [DONE]`.",
                            },
                            "x-event-schema": _ref(ChatCompletionChunk),
                        },
                    },
                },
                "400": _error("Bad body: not exactly one user message, missing or bad `user` "
                              "or `session_id`, remote image URL, or an unknown `model`."),
                **_V1_ERRORS,
                "413": _error(f"An uploaded file is over "
                              f"{MAX_FILE_SIZE // (1024 * 1024)} MB."),
                "429": _error("Rate limit for this user exceeded, or this session is already "
                              "answering another request."),
                "500": _error("The agent failed."),
                "503": _error("Redis is unavailable (production)."),
                "504": _error("The agent did not answer within the request timeout."),
            },
        }
    }


def _paths() -> dict[str, Any]:
    return {
        "/v1/chat/completions": _chat_completions(),
        "/v1/notify": {
            "post": {
                "tags": ["portal"],
                "operationId": "sendNotification",
                "summary": "Send a proactive WhatsApp message",
                "description": (
                    "Server-to-server only. Applies WhatsApp's 24-hour rule: free text inside "
                    "the window, an approved template outside it, otherwise nothing (422)."
                ),
                "security": [{"serverKey": []}],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": _ref(NotifyRequest)}},
                },
                "responses": _notify_responses(),
            }
        },
        "/v1/models": {
            "get": {
                "tags": ["portal"],
                "operationId": "listModels",
                "summary": "The one model this deployment answers as",
                "security": [{"serverKey": []}],
                "responses": {"200": _json(ModelList, "The configured model."), **_V1_ERRORS},
            }
        },
        "/v1/media/{token}": {
            "get": {
                "tags": ["portal"],
                "operationId": "getMedia",
                "summary": "Download a file the agent produced",
                "description": "The signed token from `message.media[].token` is the "
                "credential; no server key is needed. Tokens expire after 1 hour.",
                "security": [],
                "parameters": [
                    {"name": "token", "in": "path", "required": True, "schema": {"type": "string"}}
                ],
                "responses": {
                    "200": {
                        "description": "The file, as an attachment.",
                        "content": {"application/octet-stream": {
                            "schema": {"type": "string", "format": "binary"}
                        }},
                    },
                    "404": _error("Unknown or expired token, or the API is off."),
                },
            }
        },
        "/v1/diag": {
            "get": {
                "tags": ["ops"],
                "operationId": "getDiagnostics",
                "summary": "MCP servers and tool count",
                "security": [{"serverKey": []}],
                "responses": {
                    "200": _json(DiagResponse, "Configured and connected MCP servers."),
                    **_V1_ERRORS,
                },
            }
        },
        "/health": {
            "get": {
                "tags": ["ops"],
                "operationId": "getHealth",
                "summary": "Liveness",
                "security": [],
                "responses": {"200": _json(HealthResponse, "The process is up.")},
            }
        },
        twilio.WEBHOOK_PATH: {
            "post": {
                "tags": ["twilio"],
                "operationId": "twilioInbound",
                "summary": "Twilio inbound WhatsApp message",
                "description": (
                    "Set this as \"A message comes in\" in Twilio. Registered only when "
                    "`TWILIO_ACCOUNT_SID` and `TWILIO_AUTH_TOKEN` are set. The signature is "
                    "checked against `PUBLIC_BASE_URL` + path. The reply is generated in the "
                    "background and sent through Twilio, not in this response.\n\n"
                    f"Each sender may send {twilio.RATE_LIMIT_MAX} messages per "
                    f"{int(twilio.RATE_LIMIT_WINDOW_S)} s; a repeated `MessageSid` within "
                    f"{twilio.DEDUP_TTL_S // 3600} h is ignored."
                ),
                "security": [{"twilioSignature": []}],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/x-www-form-urlencoded": {"schema": _ref(TwilioInboundForm)}
                    },
                },
                "responses": {
                    "200": _plain("Ignored: duplicate `MessageSid`, or no sender."),
                    "202": _plain("Accepted; the reply follows asynchronously."),
                    "403": _plain("Bad or missing `X-Twilio-Signature`."),
                    "429": _plain("This sender's rate limit is exceeded."),
                    "503": _plain("Redis is unavailable (production)."),
                },
            },
            "get": {
                "tags": ["twilio"],
                "operationId": "twilioProbe",
                "summary": "Plain-text probe",
                "security": [],
                "responses": {"200": {"description": "`ok`", "content": {
                    "text/plain": {"schema": {"type": "string"}}
                }}},
            },
        },
        twilio.STATUS_PATH: {
            "post": {
                "tags": ["twilio"],
                "operationId": "twilioStatusCallback",
                "summary": "Twilio status callback (acknowledged, ignored)",
                "security": [],
                "responses": {"204": _plain("Acknowledged.")},
            }
        },
    }


def build_openapi(version: str | None = None) -> dict[str, Any]:
    """The OpenAPI document as a dict."""
    if version is None:
        from viola import __version__ as version

    _, schemas = models_json_schema(_MODELS, ref_template=_REF)
    return {
        "openapi": OPENAPI_VERSION,
        "info": {
            "title": "viola-agent API",
            "version": version,
            "summary": "Self-hosted WhatsApp AI agent: portal API, notifications and the "
            "Twilio webhook",
            "description": (
                "Served by `viola serve` on one port. `/v1/*` is for the portal backend and "
                "other servers: every route needs `Authorization: Bearer "
                "<VIOLA_API_SERVER_KEY>` (or `VIOLA_API_SERVER_KEY_PREVIOUS` during rotation), "
                "except `/v1/media/{token}`. Without a configured key every `/v1/*` route "
                "returns 404."
            ),
            "license": {"name": "MIT", "identifier": "MIT"},
        },
        "servers": [{"url": "https://agent.example.com", "description": "Your deployment"}],
        "tags": [
            {"name": "portal", "description": "Server-to-server API (server key)"},
            {"name": "twilio", "description": "Called by Twilio"},
            {"name": "ops", "description": "Health and diagnostics"},
        ],
        "paths": _paths(),
        "components": {
            "schemas": schemas.get("$defs", {}),
            "securitySchemes": {
                "serverKey": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "`VIOLA_API_SERVER_KEY`. Server-side only.",
                },
                "twilioSignature": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "X-Twilio-Signature",
                    "description": "HMAC-SHA1 of the URL and form, keyed with "
                    "`TWILIO_AUTH_TOKEN`.",
                },
            },
        },
    }


def render_openapi(version: str | None = None) -> str:
    """The document as JSON text, as committed in ``docs/openapi.json``."""
    return json.dumps(build_openapi(version), indent=2, ensure_ascii=False) + "\n"
