"""Voice transcription providers (Groq, OpenAI Whisper, UniAPI STT)."""

import asyncio
import base64
import mimetypes
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

# Up to 3 retries (4 attempts total) with exponential backoff on transient
# failures. Whisper endpoints occasionally return 502/503 under load, and
# mobile-network transcription callers hit sporadic connect/read errors.
# Without this, a voice message silently becomes the empty string.
_MAX_RETRIES = 3
_BACKOFF_S = (1.0, 2.0, 4.0)
_RATE_LIMIT_BACKOFF_S = (3.0, 8.0, 15.0, 30.0)
_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}
_RETRYABLE_EXCEPTIONS = (
    httpx.TimeoutException,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
)

_UNIAPI_DEFAULT_AUDIO_API_BASE = "https://api.uniapi.io/v1"
_UNIAPI_WHISPER_MODELS = frozenset({"whisper-1", "gpt-4o-transcribe", "gpt-4o-mini-transcribe"})
# Gemini ``input_audio`` on UniAPI accepts wav/mp3 (see api-docs.uniapi.ai).
_CHAT_INPUT_AUDIO_FORMATS = frozenset({"wav", "mp3"})


def _retry_backoff_seconds(status_code: int, attempt: int) -> float:
    idx = min(attempt, len(_BACKOFF_S) - 1)
    if status_code == 429:
        return _RATE_LIMIT_BACKOFF_S[min(attempt, len(_RATE_LIMIT_BACKOFF_S) - 1)]
    return _BACKOFF_S[idx]


def _response_indicates_model_unavailable(response: httpx.Response) -> bool:
    """True when the gateway has no route for the requested STT/chat model."""
    if response.status_code not in {400, 404, 503}:
        return False
    try:
        body = response.json()
    except Exception:
        return False
    if not isinstance(body, dict):
        return False
    err = body.get("error")
    if not isinstance(err, dict):
        return False
    msg = str(err.get("message", ""))
    code = str(err.get("code", "")).lower()
    lowered = msg.lower()
    return (
        "无可用" in msg
        or "渠道" in msg
        or "no available" in lowered
        or "not available" in lowered
        or code == "model_not_found"
        or (code == "system_error" and ("model" in lowered or "渠道" in msg))
    )


def _is_transcribe_only_model(model: str) -> bool:
    m = model.strip().lower()
    return m in _UNIAPI_WHISPER_MODELS or "transcribe" in m or m.startswith("whisper")


def _uniapi_stt_model_chain(model: str | None) -> list[str]:
    """Ordered STT models: configured first, then whisper-1 fallback."""
    primary = _uniapi_whisper_model(model)
    chain = [primary]
    if primary != "whisper-1":
        chain.append("whisper-1")
    return chain


def _resolve_uniapi_audio_transcription_url(api_base: str | None) -> str:
    """OpenAI-compatible STT URL (distinct from the ``/claude`` LLM gateway)."""
    return _resolve_uniapi_audio_transcription_urls(api_base)[0]


def _resolve_uniapi_audio_transcription_urls(api_base: str | None = None) -> list[str]:
    """STT endpoint(s) on UniAPI OpenAI-compatible audio API."""
    audio_base = os.environ.get("UNI_API_AUDIO_BASE", "").strip()
    if audio_base:
        base = audio_base.rstrip("/")
        if base.endswith("/audio/transcriptions"):
            return [base]
        return [f"{base}/audio/transcriptions"]
    return [f"{_UNIAPI_DEFAULT_AUDIO_API_BASE}/audio/transcriptions"]


def _normalize_uniapi_gemini_model(model: str) -> str:
    """UniAPI Gemini chat-audio uses slugs like ``gemini-3.1-flash-lite``, not ``google/…``."""
    m = model.strip()
    if m.startswith("google/"):
        return m[len("google/") :]
    return m


def _uniapi_chat_audio_fallbacks(
    configured_model: str | None,
    default_chat: str,
) -> list[tuple[str, str]]:
    """``(api_base, model)`` pairs for Gemini chat-audio on ``api.uniapi.io/v1``."""
    base = _UNIAPI_DEFAULT_AUDIO_API_BASE
    raw_models: list[str] = []
    for src in (
        configured_model,
        os.environ.get("VIOLA_AGENTS__DEFAULTS__MODEL", ""),
        os.environ.get("CLAUDE_MODEL", ""),
        default_chat,
    ):
        m = (src or "").strip()
        if not m or _is_transcribe_only_model(m):
            continue
        normalized = _normalize_uniapi_gemini_model(m)
        if normalized not in raw_models:
            raw_models.append(normalized)

    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for model in raw_models:
        if model not in seen:
            seen.add(model)
            pairs.append((base, model))
    return pairs


def _uniapi_whisper_model(model: str | None) -> str:
    m = (model or "").strip()
    if m in _UNIAPI_WHISPER_MODELS:
        return m
    return "whisper-1"


def _uniapi_chat_audio_model(model: str | None, *, default: str) -> str:
    m = (model or "").strip()
    if not m or _is_transcribe_only_model(m):
        return _normalize_uniapi_gemini_model(default)
    return _normalize_uniapi_gemini_model(m)


def _prepare_input_audio_for_chat(path: Path) -> tuple[bytes, str]:
    """Return audio bytes + format for UniAPI Gemini ``input_audio`` (wav/mp3)."""
    raw = path.read_bytes()
    fmt = _input_audio_format(path)
    if fmt in _CHAT_INPUT_AUDIO_FORMATS:
        return raw, fmt

    try:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / f"input.{fmt}"
            dst = Path(tmp) / "output.wav"
            src.write_bytes(raw)
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(src),
                    "-ar",
                    "16000",
                    "-ac",
                    "1",
                    str(dst),
                ],
                capture_output=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and dst.exists():
                logger.debug("Converted {} to wav for Gemini input_audio", path.name)
                return dst.read_bytes(), "wav"
            stderr = (proc.stderr or b"").decode("utf-8", errors="replace")[:400]
            logger.warning("ffmpeg conversion failed for {}: {}", path.name, stderr)
    except FileNotFoundError:
        logger.warning(
            "ffmpeg not installed; sending {} as format={} for Gemini input_audio",
            path.name,
            fmt,
        )
    except Exception as e:
        logger.warning("audio conversion failed for {}: {}", path.name, e)
    return raw, fmt


def _log_non_json_response(provider_label: str, response: httpx.Response, exc: Exception) -> None:
    """Log API bodies that look like HTML/error pages instead of JSON."""
    content_type = (response.headers.get("content-type") or "").lower()
    snippet = (response.text or "")[:400]
    if "html" in content_type or snippet.lstrip().startswith("<!"):
        logger.error(
            "{} transcription error: expected JSON from {} but got {} — {!r}",
            provider_label,
            response.request.url,
            content_type or "unknown content-type",
            snippet,
        )
        return
    logger.exception(
        "{} transcription error: malformed response body: {}",
        provider_label,
        exc,
    )


async def _post_transcription_with_retry(
    url: str,
    *,
    api_key: str | None,
    path: Path,
    model: str,
    provider_label: str,
    language: str | None = None,
) -> str:
    """POST an audio file for transcription, retrying on transient errors.

    Retries on connect/read/timeout failures and on 408/429/5xx responses.
    Other errors (including 4xx such as 401/403) return "" immediately — the
    caller's config is wrong and retrying only wastes quota.

    When ``language`` is provided, it is forwarded as the ``language``
    multipart field on every attempt (the dict is rebuilt per attempt so the
    same field is present on retries).
    """
    try:
        data = path.read_bytes()
    except OSError as e:
        logger.exception("{} transcription error: cannot read audio file: {}", provider_label, e)
        return ""
    headers = {"Authorization": f"Bearer {api_key}"}

    async with httpx.AsyncClient() as client:
        for attempt in range(_MAX_RETRIES + 1):
            files = {
                "file": (path.name, data),
                "model": (None, model),
            }
            if language:
                files["language"] = (None, language)
            try:
                response = await client.post(url, headers=headers, files=files, timeout=60.0)
            except _RETRYABLE_EXCEPTIONS as e:
                if attempt < _MAX_RETRIES:
                    logger.warning(
                        "{} transcription transient error (attempt {}/{}): {}",
                        provider_label,
                        attempt + 1,
                        _MAX_RETRIES + 1,
                        e,
                    )
                    await asyncio.sleep(_retry_backoff_seconds(0, attempt))
                    continue
                logger.exception(
                    "{} transcription error after {} attempts: {}",
                    provider_label,
                    _MAX_RETRIES + 1,
                    e,
                )
                return ""
            except Exception as e:
                logger.exception("{} transcription error: {}", provider_label, e)
                return ""

            if response.status_code in _RETRYABLE_STATUS and attempt < _MAX_RETRIES:
                if _response_indicates_model_unavailable(response):
                    logger.warning(
                        "{} transcription model unavailable (HTTP {}) — {!r}",
                        provider_label,
                        response.status_code,
                        (response.text or "")[:800],
                    )
                    return ""
                logger.warning(
                    "{} transcription transient HTTP {} (attempt {}/{})",
                    provider_label,
                    response.status_code,
                    attempt + 1,
                    _MAX_RETRIES + 1,
                )
                await asyncio.sleep(_retry_backoff_seconds(response.status_code, attempt))
                continue

            if not response.is_success:
                if _response_indicates_model_unavailable(response):
                    logger.warning(
                        "{} transcription model unavailable (HTTP {}) — {!r}",
                        provider_label,
                        response.status_code,
                        (response.text or "")[:800],
                    )
                else:
                    logger.warning(
                        "{} transcription HTTP {} — {!r}",
                        provider_label,
                        response.status_code,
                        (response.text or "")[:800],
                    )
                return ""

            try:
                payload = response.json()
            except Exception as e:
                _log_non_json_response(provider_label, response, e)
                return ""
            if not isinstance(payload, dict):
                logger.error(
                    "{} transcription error: unexpected response shape: {!r}",
                    provider_label,
                    type(payload).__name__,
                )
                return ""
            return payload.get("text", "")


def _input_audio_format(path: Path) -> str:
    """Map file to OpenAI-compatible ``input_audio.format`` (wav, mp3, ogg, …)."""
    ext = path.suffix.lower()
    by_ext = {
        ".wav": "wav",
        ".wave": "wav",
        ".mp3": "mp3",
        ".mpeg": "mp3",
        ".mpga": "mp3",
        ".ogg": "ogg",
        ".opus": "ogg",
        ".oga": "ogg",
        ".m4a": "m4a",
        ".mp4": "m4a",
        ".webm": "webm",
        ".aac": "aac",
        ".flac": "flac",
    }
    if ext in by_ext:
        return by_ext[ext]
    mime = mimetypes.guess_type(str(path))[0] or ""
    if "wav" in mime:
        return "wav"
    if "mpeg" in mime or "mp3" in mime:
        return "mp3"
    if "ogg" in mime:
        return "ogg"
    if "mp4" in mime or "m4a" in mime:
        return "m4a"
    if "webm" in mime:
        return "webm"
    if "aac" in mime:
        return "aac"
    if "flac" in mime:
        return "flac"
    return "mp3"


async def _post_gateway_stt_with_retry(
    *,
    api_url: str,
    api_key: str,
    path: Path,
    model: str,
    language: str | None,
    provider_label: str,
    extra_headers: dict[str, str] | None = None,
) -> str:
    try:
        raw = path.read_bytes()
    except OSError as e:
        logger.exception("{} transcription error: cannot read audio file: {}", provider_label, e)
        return ""
    fmt = _input_audio_format(path)
    payload: dict[str, object] = {
        "model": model,
        "input_audio": {
            "data": base64.b64encode(raw).decode("ascii"),
            "format": fmt,
        },
    }
    if language:
        payload["language"] = language

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)

    async with httpx.AsyncClient() as client:
        for attempt in range(_MAX_RETRIES + 1):
            try:
                response = await client.post(api_url, headers=headers, json=payload, timeout=120.0)
            except _RETRYABLE_EXCEPTIONS as e:
                if attempt < _MAX_RETRIES:
                    logger.warning(
                        "{} transcription transient error (attempt {}/{}): {}",
                        provider_label,
                        attempt + 1,
                        _MAX_RETRIES + 1,
                        e,
                    )
                    await asyncio.sleep(_retry_backoff_seconds(0, attempt))
                    continue
                logger.exception(
                    "{} transcription error after {} attempts: {}",
                    provider_label,
                    _MAX_RETRIES + 1,
                    e,
                )
                return ""
            except Exception as e:
                logger.exception("{} transcription error: {}", provider_label, e)
                return ""

            if response.status_code in _RETRYABLE_STATUS and attempt < _MAX_RETRIES:
                if _response_indicates_model_unavailable(response):
                    logger.warning(
                        "{} STT model unavailable (HTTP {}) — {!r}",
                        provider_label,
                        response.status_code,
                        (response.text or "")[:800],
                    )
                    return ""
                logger.warning(
                    "{} transcription transient HTTP {} (attempt {}/{})",
                    provider_label,
                    response.status_code,
                    attempt + 1,
                    _MAX_RETRIES + 1,
                )
                await asyncio.sleep(_retry_backoff_seconds(response.status_code, attempt))
                continue

            if not response.is_success:
                if _response_indicates_model_unavailable(response):
                    logger.warning(
                        "{} STT model unavailable (HTTP {}) — {!r}",
                        provider_label,
                        response.status_code,
                        (response.text or "")[:800],
                    )
                else:
                    logger.warning(
                        "{} STT HTTP {} — {!r}",
                        provider_label,
                        response.status_code,
                        (response.text or "")[:800],
                    )
                return ""

            try:
                body = response.json()
            except Exception as e:
                _log_non_json_response(provider_label, response, e)
                return ""
            if not isinstance(body, dict):
                logger.error(
                    "{} transcription error: unexpected response shape: {!r}",
                    provider_label,
                    type(body).__name__,
                )
                return ""
            err = body.get("error")
            if err:
                logger.warning("{} STT API error in body: {!r}", provider_label, err)
                return ""
            return str(body.get("text", "") or "").strip()


async def _gateway_chat_input_audio_transcribe(
    *,
    api_base: str,
    api_key: str,
    path: Path,
    model: str,
    language: str | None,
    provider_label: str,
) -> str:
    """Transcribe via ``/chat/completions`` with ``input_audio`` (Gemini, etc.)."""
    try:
        raw, fmt = _prepare_input_audio_for_chat(path)
    except OSError as e:
        logger.exception("{} chat-audio error: cannot read file: {}", provider_label, e)
        return ""
    b64 = base64.b64encode(raw).decode("ascii")
    lang_hint = f" The audio is likely in {language!r}." if language else ""
    prompt = (
        "Transcribe the speech in this audio verbatim. Output only the spoken words; "
        "use the same language as the audio (e.g. English, Mandarin Chinese, Cantonese, or mixed). "
        "No preamble, labels, or explanation."
        + lang_hint
    )
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "input_audio",
                        "input_audio": {"data": b64, "format": fmt},
                    },
                ],
            }
        ],
        "stream": False,
    }
    url = f"{api_base.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers, json=payload, timeout=120.0)
        except Exception as e:
            logger.exception("{} chat-audio request failed: {}", provider_label, e)
            return ""

        if not response.is_success:
            if _response_indicates_model_unavailable(response):
                logger.warning(
                    "{} chat-audio model unavailable (HTTP {}) — {!r}",
                    provider_label,
                    response.status_code,
                    (response.text or "")[:800],
                )
            else:
                logger.warning(
                    "{} chat-audio HTTP {} — {!r}",
                    provider_label,
                    response.status_code,
                    (response.text or "")[:800],
                )
            return ""
        try:
            body = response.json()
        except Exception as e:
            _log_non_json_response(provider_label, response, e)
            return ""

    if not isinstance(body, dict):
        return ""
    err = body.get("error")
    if err:
        logger.warning("{} chat-audio API error: {!r}", provider_label, err)
        return ""

    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "\n".join(parts).strip()
    return ""


class OpenAITranscriptionProvider:
    """Voice transcription provider using OpenAI's Whisper API."""

    def __init__(
        self,
        api_key: str | None = None,
        api_base: str | None = None,
        language: str | None = None,
    ):
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY")
        self.api_url = (
            api_base
            or os.environ.get("OPENAI_TRANSCRIPTION_BASE_URL")
            or "https://api.openai.com/v1/audio/transcriptions"
        )
        self.language = language or None

    async def transcribe(self, file_path: str | Path) -> str:
        if not self.api_key:
            logger.warning("OpenAI API key not configured for transcription")
            return ""
        path = Path(file_path)
        if not path.exists():
            logger.error("Audio file not found: {}", file_path)
            return ""
        return await _post_transcription_with_retry(
            self.api_url,
            api_key=self.api_key,
            path=path,
            model="whisper-1",
            provider_label="OpenAI",
            language=self.language,
        )


class GroqTranscriptionProvider:
    """
    Voice transcription provider using Groq's Whisper API.

    Groq offers extremely fast transcription with a generous free tier.
    """

    def __init__(
        self,
        api_key: str | None = None,
        api_base: str | None = None,
        language: str | None = None,
    ):
        self.api_key = api_key or os.environ.get("GROQ_API_KEY")
        self.api_url = (
            api_base
            or os.environ.get("GROQ_BASE_URL")
            or "https://api.groq.com/openai/v1/audio/transcriptions"
        )
        self.language = language or None

    async def transcribe(self, file_path: str | Path) -> str:
        """
        Transcribe an audio file using Groq.

        Args:
            file_path: Path to the audio file.

        Returns:
            Transcribed text.
        """
        if not self.api_key:
            logger.warning("Groq API key not configured for transcription")
            return ""

        path = Path(file_path)
        if not path.exists():
            logger.error("Audio file not found: {}", file_path)
            return ""

        return await _post_transcription_with_retry(
            self.api_url,
            api_key=self.api_key,
            path=path,
            model="whisper-large-v3",
            provider_label="Groq",
            language=self.language,
        )


class OpenRouterTranscriptionProvider:
    """Speech-to-text via OpenRouter ``/audio/transcriptions`` (Whisper, etc.)."""

    DEFAULT_MODEL = "openai/whisper-large-v3"

    def __init__(
        self,
        api_key: str | None = None,
        api_base: str | None = None,
        language: str | None = None,
        model: str | None = None,
    ):
        self.api_key = api_key or os.environ.get("OPENROUTER_API_KEY")
        base = (
            api_base
            or os.environ.get("OPENROUTER_URL")
            or _OPENROUTER_DEFAULT_API_BASE
        ).rstrip("/")
        self.api_url = f"{base}/audio/transcriptions"
        self.language = language or None
        self.model = (model or "").strip() or self.DEFAULT_MODEL

    async def transcribe(self, file_path: str | Path) -> str:
        if not self.api_key:
            logger.warning("OpenRouter API key not configured for transcription")
            return ""
        path = Path(file_path)
        if not path.exists():
            logger.error("Audio file not found: {}", file_path)
            return ""
        return await _post_gateway_stt_with_retry(
            api_url=self.api_url,
            api_key=self.api_key,
            path=path,
            model=self.model,
            language=self.language,
            provider_label="OpenRouter",
            extra_headers=_OPENROUTER_ATTRIBUTION_HEADERS,
        )


async def _try_openrouter_transcription_fallback(
    path: Path,
    *,
    language: str | None,
    model: str | None = None,
) -> str:
    or_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not or_key:
        return ""
    stt_model = (model or "").strip() or OpenRouterTranscriptionProvider.DEFAULT_MODEL
    if _is_transcribe_only_model(stt_model) and not stt_model.startswith("openai/"):
        stt_model = OpenRouterTranscriptionProvider.DEFAULT_MODEL
    logger.info("Trying OpenRouter STT fallback model={}", stt_model)
    return await OpenRouterTranscriptionProvider(
        api_key=or_key,
        language=language,
        model=stt_model,
    ).transcribe(path)


class UniAPITranscriptionProvider:
    """Speech-to-text via UniAPI OpenAI-compatible ``/v1/audio/transcriptions``."""

    DEFAULT_MODEL = "whisper-1"
    DEFAULT_CHAT_MODEL = "gemini-3.1-flash-lite"

    def __init__(
        self,
        api_key: str | None = None,
        api_base: str | None = None,
        language: str | None = None,
        model: str | None = None,
    ):
        self.api_key = api_key or os.environ.get("UNI_API_KEY")
        self._audio_urls = _resolve_uniapi_audio_transcription_urls(api_base)
        self.api_url = self._audio_urls[0]
        self.language = language or None
        configured = (model or "").strip() or self.DEFAULT_MODEL
        self._configured_model = configured
        self._stt_models = _uniapi_stt_model_chain(configured)
        self.model = self._stt_models[0]

    async def transcribe(self, file_path: str | Path) -> str:
        if not self.api_key:
            logger.warning("UniAPI API key not configured for transcription")
            return ""
        path = Path(file_path)
        if not path.exists():
            logger.error("Audio file not found: {}", file_path)
            return ""

        for audio_url in self._audio_urls:
            for idx, model in enumerate(self._stt_models):
                via_stt = await _post_transcription_with_retry(
                    audio_url,
                    api_key=self.api_key,
                    path=path,
                    model=model,
                    provider_label="UniAPI",
                    language=self.language,
                )
                if via_stt.strip():
                    if idx > 0 or audio_url != self._audio_urls[0]:
                        logger.info(
                            "UniAPI STT succeeded url={} model={}",
                            audio_url,
                            model,
                        )
                    return via_stt
                if idx < len(self._stt_models) - 1:
                    logger.info(
                        "UniAPI STT model={} unavailable or empty at {}; trying {}",
                        model,
                        audio_url,
                        self._stt_models[idx + 1],
                    )

        chat_fallbacks = _uniapi_chat_audio_fallbacks(
            self._configured_model,
            self.DEFAULT_CHAT_MODEL,
        )
        for base, chat_model in chat_fallbacks:
            logger.info(
                "UniAPI audio STT exhausted; trying chat/completions base={} model={}",
                base,
                chat_model,
            )
            via_chat = await _gateway_chat_input_audio_transcribe(
                api_base=base,
                api_key=self.api_key,
                path=path,
                model=chat_model,
                language=self.language,
                provider_label="UniAPI",
            )
            if via_chat.strip():
                return via_chat

        return ""