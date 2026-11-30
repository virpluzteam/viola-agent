"""Voice transcription providers (Groq, OpenAI Whisper, OpenRouter/UniAPI STT)."""

import asyncio
import base64
import mimetypes
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

from viola.utils.helpers import detect_audio_mime

# Up to 3 retries (4 attempts total) with exponential backoff on transient
# failures. Whisper endpoints occasionally return 502/503 under load, and
# mobile-network transcription callers hit sporadic connect/read errors.
# Without this, a voice message silently becomes the empty string.
_MAX_RETRIES = 3
_BACKOFF_S = (1.0, 2.0, 4.0)
_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}
_RETRYABLE_EXCEPTIONS = (
    httpx.TimeoutException,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
)

# UniAPI / OpenAI gemini-3.5-flash-lite / whisper-1 accept ISO-639-1 only
# (e.g. ``zh``, ``en``). ``yue`` is ISO-639-3 and is rejected with HTTP 400.
# Voice notes in this deployment may be Mandarin, Cantonese, or English, so the
# ``yue`` config is a hint to omit the language lock rather than force Cantonese.
_CANTONESE_LANGUAGE_CODES = frozenset({"yue", "zh-hk", "zh-yue"})
_CANTONESE_PROMPT = (
    "語音可能係普通話、粵語或英文。請按實際講嘅語言逐字轉錄，唔好互譯。"
    "普通話用簡體，粵語用繁體口語，英文保持英文。"
)
# Chat audio models such as Qwen Omni accept wav/mp3/aac/amr, not WhatsApp Opus-in-Ogg.
_CHAT_FORMATS_NEEDING_WAV = frozenset({"ogg", "webm"})
# Bare legacy ids that only work on multipart ``/audio/transcriptions``.
_MULTIPART_MODELS = frozenset({"whisper-1", "gpt-4o-transcribe", "gemini-3.5-flash-lite"})
_ISO6391_RE = re.compile(r"^[a-z]{2}$")
_AUDIO_SUFFIX_CONTENT_TYPE = {
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".oga": "audio/ogg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".mpeg": "audio/mpeg",
    ".mpga": "audio/mpeg",
    ".wav": "audio/wav",
    ".wave": "audio/wav",
    ".webm": "audio/webm",
    ".amr": "audio/amr",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
}
_CONTENT_TYPE_UPLOAD_EXT = {
    "audio/ogg": ".ogg",
    "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/webm": ".webm",
    "audio/amr": ".amr",
    "audio/aac": ".m4a",
    "audio/flac": ".flac",
}


def _multipart_language_and_prompt(language: str | None) -> tuple[str | None, str | None]:
    """Map config language to OpenAI-compatible STT ``language`` / ``prompt``.

    Sending ``yue`` as ``language`` makes UniAPI return 400 ("not ISO-639-1"),
    so WhatsApp voice notes look like a processing failure.
    """
    if not language:
        return None, None
    lang = language.strip().lower().replace("_", "-")
    if lang in _CANTONESE_LANGUAGE_CODES:
        logger.info(
            "STT language {!r} mapped to a Mandarin/Cantonese/English prompt "
            "(ISO-639-3 yue is not a valid language lock)",
            language,
        )
        return None, _CANTONESE_PROMPT
    if _ISO6391_RE.fullmatch(lang):
        return lang, None
    logger.warning(
        "STT language {!r} is not ISO-639-1; omitting the language field",
        language,
    )
    return None, None


def _multipart_upload_name(path: Path, content_type: str) -> str:
    """STT backends often sniff format from the filename, not only Content-Type."""
    if path.suffix.lower() in _AUDIO_SUFFIX_CONTENT_TYPE:
        return path.name
    ext = _CONTENT_TYPE_UPLOAD_EXT.get(content_type, ".ogg")
    return f"{path.stem}{ext}"


def _multipart_audio_content_type(path: Path, data: bytes) -> str:
    """Content-Type for OpenAI-compatible multipart STT."""
    suffix = path.suffix.lower()
    if suffix in _AUDIO_SUFFIX_CONTENT_TYPE:
        return _AUDIO_SUFFIX_CONTENT_TYPE[suffix]
    sniffed = detect_audio_mime(data)
    if sniffed:
        return sniffed
    guessed = mimetypes.guess_type(str(path))[0] or ""
    if guessed in {"application/ogg", "video/ogg"}:
        return "audio/ogg"
    if guessed.startswith("audio/"):
        return guessed
    return "application/octet-stream"


def _usage_from_body(body: Any) -> dict[str, int]:
    """Token usage from an STT / chat response, in billing's ``*_tokens`` keys.

    Accepts chat-completions usage (``prompt_tokens`` / ``completion_tokens`` /
    ``prompt_tokens_details.cached_tokens``) and OpenAI transcription usage
    (``input_tokens`` / ``output_tokens``). Duration-only usage (``seconds``)
    has no tokens to bill and yields ``{}``.
    """
    usage = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(usage, dict):
        return {}

    def _int(*values: Any) -> int:
        for value in values:
            try:
                n = int(value or 0)
            except (TypeError, ValueError):
                continue
            if n > 0:
                return n
        return 0

    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    if not isinstance(details, dict):
        details = {}
    prompt = _int(usage.get("prompt_tokens"), usage.get("input_tokens"))
    completion = _int(usage.get("completion_tokens"), usage.get("output_tokens"))
    cached = _int(details.get("cached_tokens"), usage.get("cached_tokens"))
    total = _int(usage.get("total_tokens")) or prompt + completion
    if total <= 0:
        return {}
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cached_tokens": cached,
        "total_tokens": total,
    }


async def _post_transcription_with_retry(
    url: str,
    *,
    api_key: str | None,
    path: Path,
    model: str,
    provider_label: str,
    language: str | None = None,
) -> tuple[str, dict[str, int]]:
    """POST an audio file for transcription, retrying on transient errors.

    Retries on connect/read/timeout failures and on 408/429/5xx responses.
    Other errors (including 4xx such as 401/403) return "", {} immediately — the
    caller's config is wrong and retrying only wastes quota.

    ``language`` is mapped to ISO-639-1 before it is sent. Cantonese ``yue``
    becomes a ``prompt`` hint instead of the ``language`` field.
    """
    try:
        data = path.read_bytes()
    except OSError as e:
        logger.exception("{} transcription error: cannot read audio file: {}", provider_label, e)
        return "", {}
    headers = {"Authorization": f"Bearer {api_key}"}
    content_type = _multipart_audio_content_type(path, data)
    upload_name = _multipart_upload_name(path, content_type)
    stt_lang, stt_prompt = _multipart_language_and_prompt(language)
    dropped_language = False

    async with httpx.AsyncClient() as client:
        for attempt in range(_MAX_RETRIES + 1):
            files = {
                "file": (upload_name, data, content_type),
                "model": (None, model),
            }
            if stt_lang:
                files["language"] = (None, stt_lang)
            if stt_prompt:
                files["prompt"] = (None, stt_prompt)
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
                    await asyncio.sleep(_BACKOFF_S[attempt])
                    continue
                logger.exception(
                    "{} transcription error after {} attempts: {}",
                    provider_label,
                    _MAX_RETRIES + 1,
                    e,
                )
                return "", {}
            except Exception as e:
                logger.exception("{} transcription error: {}", provider_label, e)
                return "", {}

            if response.status_code in _RETRYABLE_STATUS and attempt < _MAX_RETRIES:
                logger.warning(
                    "{} transcription transient HTTP {} (attempt {}/{})",
                    provider_label,
                    response.status_code,
                    attempt + 1,
                    _MAX_RETRIES + 1,
                )
                await asyncio.sleep(_BACKOFF_S[attempt])
                continue

            if not response.is_success:
                if response.status_code == 400 and stt_lang and not dropped_language:
                    logger.warning(
                        "{} transcription HTTP 400 with language={!r}; retrying without it: {}",
                        provider_label,
                        stt_lang,
                        (response.text or "")[:800],
                    )
                    stt_lang = None
                    dropped_language = True
                    continue
                logger.warning(
                    "{} transcription HTTP {} model={} file={} ct={} body={!r}",
                    provider_label,
                    response.status_code,
                    model,
                    upload_name,
                    content_type,
                    (response.text or "")[:800],
                )
                return "", {}

            try:
                payload = response.json()
            except Exception as e:
                logger.exception(
                    "{} transcription error: malformed response body: {}",
                    provider_label,
                    e,
                )
                return "", {}
            if not isinstance(payload, dict):
                logger.error(
                    "{} transcription error: unexpected response shape: {!r}",
                    provider_label,
                    type(payload).__name__,
                )
                return "", {}
            text = str(payload.get("text", "") or "").strip()
            if not text:
                logger.warning(
                    "{} transcription empty text model={} file={} keys={}",
                    provider_label,
                    model,
                    path.name,
                    list(payload.keys()),
                )
            return text, _usage_from_body(payload)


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


def _is_dedicated_stt_model(model: str) -> bool:
    """True for OpenRouter speech-to-text ids, not omni chat models.

    ``x-ai/grok-stt-2.0`` and ``openai/whisper-large-v3`` only exist on
    ``POST /audio/transcriptions``. ``qwen/qwen3.8-omni-flash`` does not.
    Bare legacy ids stay on the multipart path.
    """
    name = model.strip().lower()
    if not name or name in _MULTIPART_MODELS:
        return False
    return any(token in name for token in ("whisper", "transcribe", "-stt", "/stt", "-asr", "/asr"))


async def _transcode_audio_to_wav(data: bytes, suffix: str) -> bytes | None:
    """Convert Opus/Ogg or WebM to 16 kHz mono WAV. Returns None if ffmpeg cannot."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        logger.warning("ffmpeg is not installed; cannot convert {} audio to wav", suffix or "voice")
        return None
    ext = suffix if suffix.startswith(".") else f".{suffix or 'ogg'}"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / f"in{ext}"
            dst = Path(tmp) / "out.wav"
            src.write_bytes(data)
            proc = await asyncio.create_subprocess_exec(
                ffmpeg,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(src),
                "-ar",
                "16000",
                "-ac",
                "1",
                "-f",
                "wav",
                str(dst),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, err = await asyncio.wait_for(proc.communicate(), timeout=30)
            except TimeoutError:
                proc.kill()
                await proc.communicate()
                logger.warning("ffmpeg timed out converting {} to wav", ext)
                return None
            if proc.returncode != 0 or not dst.is_file() or dst.stat().st_size == 0:
                logger.warning(
                    "ffmpeg convert {} -> wav failed: {}",
                    ext,
                    (err or b"")[:400].decode("utf-8", errors="replace"),
                )
                return None
            return dst.read_bytes()
    except OSError as e:
        logger.warning("ffmpeg convert {} -> wav failed: {}", ext, e)
        return None


async def _chat_audio_bytes(path: Path, data: bytes, fmt: str) -> tuple[bytes, str]:
    """WhatsApp voice notes are Ogg/Opus. Qwen Omni rejects that container."""
    if fmt not in _CHAT_FORMATS_NEEDING_WAV:
        return data, fmt
    wav = await _transcode_audio_to_wav(data, path.suffix.lower() or f".{fmt}")
    if not wav:
        return data, fmt
    logger.info(
        "Converted {} audio to wav for chat transcription ({} -> {} bytes)",
        fmt,
        len(data),
        len(wav),
    )
    return wav, "wav"


async def _post_gateway_stt_with_retry(
    *,
    api_url: str,
    api_key: str,
    path: Path,
    model: str,
    language: str | None,
    provider_label: str,
    prompt: str | None = None,
) -> tuple[str, dict[str, int]]:
    try:
        raw = path.read_bytes()
    except OSError as e:
        logger.exception("{} transcription error: cannot read audio file: {}", provider_label, e)
        return "", {}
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
    if prompt:
        payload["prompt"] = prompt

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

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
                    await asyncio.sleep(_BACKOFF_S[attempt])
                    continue
                logger.exception(
                    "{} transcription error after {} attempts: {}",
                    provider_label,
                    _MAX_RETRIES + 1,
                    e,
                )
                return "", {}
            except Exception as e:
                logger.exception("{} transcription error: {}", provider_label, e)
                return "", {}

            if response.status_code in _RETRYABLE_STATUS and attempt < _MAX_RETRIES:
                logger.warning(
                    "{} transcription transient HTTP {} (attempt {}/{})",
                    provider_label,
                    response.status_code,
                    attempt + 1,
                    _MAX_RETRIES + 1,
                )
                await asyncio.sleep(_BACKOFF_S[attempt])
                continue

            if not response.is_success:
                logger.warning(
                    "{} STT HTTP {} — {!r}",
                    provider_label,
                    response.status_code,
                    (response.text or "")[:800],
                )
                return "", {}

            try:
                body = response.json()
            except Exception as e:
                logger.exception(
                    "{} transcription error: malformed response body: {}",
                    provider_label,
                    e,
                )
                return "", {}
            if not isinstance(body, dict):
                logger.error(
                    "{} transcription error: unexpected response shape: {!r}",
                    provider_label,
                    type(body).__name__,
                )
                return "", {}
            err = body.get("error")
            if err:
                logger.warning("{} STT API error in body: {!r}", provider_label, err)
                return "", {}
            return str(body.get("text", "") or "").strip(), _usage_from_body(body)


async def _gateway_chat_input_audio_transcribe(
    *,
    api_base: str,
    api_key: str,
    path: Path,
    model: str,
    language: str | None,
    provider_label: str,
) -> tuple[str, dict[str, int]]:
    """Transcribe via ``/chat/completions`` with ``input_audio`` (Gemini, etc.)."""
    try:
        raw = path.read_bytes()
    except OSError as e:
        logger.exception("{} chat-audio error: cannot read file: {}", provider_label, e)
        return "", {}
    fmt = _input_audio_format(path)
    raw, fmt = await _chat_audio_bytes(path, raw, fmt)
    b64 = base64.b64encode(raw).decode("ascii")
    lang = (language or "").strip().lower().replace("_", "-")
    if lang in _CANTONESE_LANGUAGE_CODES:
        lang_hint = " " + _CANTONESE_PROMPT
    elif lang:
        lang_hint = f" The audio is likely in {language!r}."
    else:
        lang_hint = ""
    prompt = (
        "Transcribe the speech in this audio verbatim. Output only the spoken words; "
        "use the same language as the audio. No preamble, labels, or explanation."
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
    if "qwen" in model.lower() or "omni" in model.lower():
        payload["modalities"] = ["text"]
    url = f"{api_base.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient() as client:
        for attempt in range(_MAX_RETRIES + 1):
            try:
                response = await client.post(url, headers=headers, json=payload, timeout=120.0)
            except _RETRYABLE_EXCEPTIONS as e:
                if attempt < _MAX_RETRIES:
                    logger.warning(
                        "{} chat-audio transient error (attempt {}/{}): {}",
                        provider_label,
                        attempt + 1,
                        _MAX_RETRIES + 1,
                        e,
                    )
                    await asyncio.sleep(_BACKOFF_S[attempt])
                    continue
                logger.exception(
                    "{} chat-audio error after {} attempts: {}",
                    provider_label,
                    _MAX_RETRIES + 1,
                    e,
                )
                return "", {}
            except Exception as e:
                logger.exception("{} chat-audio request failed: {}", provider_label, e)
                return "", {}

            if response.status_code in _RETRYABLE_STATUS and attempt < _MAX_RETRIES:
                logger.warning(
                    "{} chat-audio transient HTTP {} (attempt {}/{})",
                    provider_label,
                    response.status_code,
                    attempt + 1,
                    _MAX_RETRIES + 1,
                )
                await asyncio.sleep(_BACKOFF_S[attempt])
                continue
            break

        if not response.is_success:
            logger.warning(
                "{} chat-audio HTTP {} model={} — {!r}",
                provider_label,
                response.status_code,
                model,
                (response.text or "")[:800],
            )
            return "", {}
        try:
            body = response.json()
        except Exception as e:
            logger.exception("{} chat-audio bad JSON: {}", provider_label, e)
            return "", {}

    if not isinstance(body, dict):
        return "", {}
    usage = _usage_from_body(body)
    err = body.get("error")
    if err:
        logger.warning("{} chat-audio API error: {!r}", provider_label, err)
        return "", usage

    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        return "", usage
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    if not isinstance(message, dict):
        return "", usage
    content = message.get("content")
    if isinstance(content, str):
        return content.strip(), usage
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "\n".join(parts).strip(), usage
    return "", usage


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
        self.model = "whisper-1"
        self.last_usage: dict[str, int] = {}

    async def transcribe(self, file_path: str | Path) -> str:
        self.last_usage = {}
        if not self.api_key:
            logger.warning("OpenAI API key not configured for transcription")
            return ""
        path = Path(file_path)
        if not path.exists():
            logger.error("Audio file not found: {}", file_path)
            return ""
        text, self.last_usage = await _post_transcription_with_retry(
            self.api_url,
            api_key=self.api_key,
            path=path,
            model=self.model,
            provider_label="OpenAI",
            language=self.language,
        )
        return text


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
        self.model = "whisper-large-v3"
        self.last_usage: dict[str, int] = {}

    async def transcribe(self, file_path: str | Path) -> str:
        """
        Transcribe an audio file using Groq.

        Args:
            file_path: Path to the audio file.

        Returns:
            Transcribed text.
        """
        self.last_usage = {}
        if not self.api_key:
            logger.warning("Groq API key not configured for transcription")
            return ""

        path = Path(file_path)
        if not path.exists():
            logger.error("Audio file not found: {}", file_path)
            return ""

        text, self.last_usage = await _post_transcription_with_retry(
            self.api_url,
            api_key=self.api_key,
            path=path,
            model=self.model,
            provider_label="Groq",
            language=self.language,
        )
        return text


class _GatewayTranscriptionProvider:
    """Speech-to-text through an OpenAI-compatible gateway (OpenRouter or UniAPI).

    The model comes from the caller or ``LLM_MODEL_TRANSCRIPTION``; there is no
    hard-coded default. Routing by model id:

    - Omni and other chat models go to ``/chat/completions`` with an
      ``input_audio`` block. WhatsApp Ogg/Opus is converted to WAV first.
    - Dedicated STT ids (``whisper``, ``stt``, ``asr``, ``transcribe``) are sent as
      JSON to ``/audio/transcriptions``.
    - Legacy bare ids ``whisper-1`` / ``gpt-4o-transcribe`` /
      ``gemini-3.5-flash-lite`` use multipart ``/audio/transcriptions``.
    """

    label = ""
    key_env = ""
    base_env = ""

    def __init__(
        self,
        api_key: str | None = None,
        api_base: str | None = None,
        language: str | None = None,
        model: str | None = None,
    ):
        self.api_key = api_key or os.environ.get(self.key_env)
        self._api_base = (api_base or os.environ.get(self.base_env) or "").strip().rstrip("/")
        self.api_url = f"{self._api_base}/audio/transcriptions"
        self.language = language or None
        self.model = (model or "").strip() or os.environ.get("LLM_MODEL_TRANSCRIPTION", "").strip()
        self.use_gateway_stt = _is_dedicated_stt_model(self.model)
        self.use_chat_audio = bool(self.model) and self.model not in _MULTIPART_MODELS and not self.use_gateway_stt
        # Token usage of the last ``transcribe`` call, for billing.
        self.last_usage: dict[str, int] = {}

    async def transcribe(self, file_path: str | Path) -> str:
        self.last_usage = {}
        if not self.api_key:
            logger.warning("{} API key not configured for transcription ({})", self.label, self.key_env)
            return ""
        if not self._api_base:
            logger.warning("{} API base not configured for transcription ({})", self.label, self.base_env)
            return ""
        if not self.model:
            logger.warning("{} transcription model not set (LLM_MODEL_TRANSCRIPTION)", self.label)
            return ""
        path = Path(file_path)
        if not path.exists():
            logger.error("Audio file not found: {}", file_path)
            return ""

        if self.use_gateway_stt:
            stt_lang, stt_prompt = _multipart_language_and_prompt(self.language)
            text, self.last_usage = await _post_gateway_stt_with_retry(
                api_url=self.api_url,
                api_key=self.api_key,
                path=path,
                model=self.model,
                language=stt_lang,
                provider_label=self.label,
                prompt=stt_prompt,
            )
            return text

        if self.use_chat_audio:
            text, self.last_usage = await _gateway_chat_input_audio_transcribe(
                api_base=self._api_base,
                api_key=self.api_key,
                path=path,
                model=self.model,
                language=self.language,
                provider_label=self.label,
            )
            return text

        text, self.last_usage = await _post_transcription_with_retry(
            self.api_url,
            api_key=self.api_key,
            path=path,
            model=self.model,
            provider_label=self.label,
            language=self.language,
        )
        return text


class UniAPITranscriptionProvider(_GatewayTranscriptionProvider):
    """Speech-to-text via UniAPI (``UNI_API_KEY`` / ``UNI_API_BASE``)."""

    label = "UniAPI"
    key_env = "UNI_API_KEY"
    base_env = "UNI_API_BASE"


class OpenRouterTranscriptionProvider(_GatewayTranscriptionProvider):
    """Speech-to-text via OpenRouter (``OPENROUTER_API_KEY`` / ``OPENROUTER_API_BASE``)."""

    label = "OpenRouter"
    key_env = "OPENROUTER_API_KEY"
    base_env = "OPENROUTER_API_BASE"


# Speech-to-text providers that ``transcription_provider`` may name.
TRANSCRIPTION_PROVIDERS = frozenset({"openrouter", "uniapi", "openai", "groq"})


def resolve_transcription_credentials(providers: Any, provider: str) -> tuple[str, str]:
    """``(api_key, api_base)`` for *provider* from ``config.providers``."""
    name = (provider or "").strip().lower()
    section = getattr(providers, name, None) if name in TRANSCRIPTION_PROVIDERS else None
    if section is None:
        return "", ""
    return section.api_key or "", section.api_base or ""


def create_transcription_provider(
    provider: str,
    *,
    api_key: str | None = None,
    api_base: str | None = None,
    language: str | None = None,
    model: str | None = None,
) -> (
    OpenAITranscriptionProvider
    | GroqTranscriptionProvider
    | UniAPITranscriptionProvider
    | OpenRouterTranscriptionProvider
    | None
):
    """Build the STT provider named by ``transcription_provider``.

    Returns ``None`` (and logs an error) for an unknown name instead of quietly
    falling back to another backend.
    """
    name = (provider or "").strip().lower()
    if name == "openrouter":
        return OpenRouterTranscriptionProvider(api_key, api_base, language, model)
    if name == "uniapi":
        return UniAPITranscriptionProvider(api_key, api_base, language, model)
    if name == "openai":
        return OpenAITranscriptionProvider(api_key, api_base, language)
    if name == "groq":
        return GroqTranscriptionProvider(api_key, api_base, language)
    logger.error(
        "Unknown transcription provider {!r}; expected one of {}",
        provider,
        ", ".join(sorted(TRANSCRIPTION_PROVIDERS)),
    )
    return None
