"""UniAPI / OpenAI-compatible STT request shaping."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from viola.providers.transcription import (
    OpenRouterTranscriptionProvider,
    UniAPITranscriptionProvider,
    _multipart_audio_content_type,
    _multipart_language_and_prompt,
    _multipart_upload_name,
    _usage_from_body,
    create_transcription_provider,
    resolve_transcription_credentials,
)


def test_yue_becomes_cantonese_prompt_not_language_field() -> None:
    language, prompt = _multipart_language_and_prompt("yue")
    assert language is None
    assert prompt is not None
    assert "粵語" in prompt
    assert "普通話" in prompt
    assert "英文" in prompt


def test_zh_is_forwarded_as_iso6391() -> None:
    language, prompt = _multipart_language_and_prompt("zh")
    assert language == "zh"
    assert prompt is None


def test_unknown_three_letter_code_is_omitted() -> None:
    language, prompt = _multipart_language_and_prompt("cmn")
    assert language is None
    assert prompt is None


def test_ogg_bytes_get_audio_ogg_content_type(tmp_path: Path) -> None:
    path = tmp_path / "voice.bin"
    path.write_bytes(b"OggS" + b"\x00" * 12)
    data = path.read_bytes()
    assert _multipart_audio_content_type(path, data) == "audio/ogg"
    assert _multipart_upload_name(path, "audio/ogg") == "voice.ogg"


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload or {"text": "你好"}
        self.text = text

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    def __init__(self, captured: dict) -> None:
        self._captured = captured

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    async def post(self, url, headers=None, files=None, json=None, timeout=None):
        self._captured["url"] = url
        self._captured["files"] = files
        self._captured["json"] = json
        return _FakeResponse()


@pytest.mark.asyncio
async def test_uniapi_yue_does_not_send_language_field(tmp_path: Path) -> None:
    audio = tmp_path / "note.ogg"
    audio.write_bytes(b"OggS" + b"\x00" * 32)
    captured: dict = {}

    provider = UniAPITranscriptionProvider(
        api_key="sk-test",
        api_base="https://openrouter.ai/api/v1",
        language="yue",
        model="gemini-3.5-flash-lite",
    )
    with patch(
        "viola.providers.transcription.httpx.AsyncClient",
        lambda *args, **kwargs: _FakeClient(captured),
    ):
        text = await provider.transcribe(audio)

    assert text == "你好"
    files = captured["files"]
    assert "language" not in files
    assert files["prompt"][1] == _multipart_language_and_prompt("yue")[1]
    assert files["file"][0] == "note.ogg"
    assert files["file"][2] == "audio/ogg"
    assert files["model"][1] == "gemini-3.5-flash-lite"


@pytest.mark.asyncio
async def test_uniapi_bin_ogg_uploads_as_ogg(tmp_path: Path) -> None:
    audio = tmp_path / "media.bin"
    audio.write_bytes(b"OggS" + b"\x00" * 32)
    captured: dict = {}
    provider = UniAPITranscriptionProvider(
        api_key="sk-test",
        api_base="https://uniapi.test/v1",
        language="yue",
        model="whisper-1",
    )
    with patch(
        "viola.providers.transcription.httpx.AsyncClient",
        lambda *args, **kwargs: _FakeClient(captured),
    ):
        await provider.transcribe(audio)
    assert captured["files"]["file"][0] == "media.ogg"
    assert captured["files"]["file"][2] == "audio/ogg"


def test_gateway_model_has_no_hardcoded_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_MODEL_TRANSCRIPTION", raising=False)
    provider = UniAPITranscriptionProvider(api_key="sk-test", api_base="https://uniapi.test/v1")
    assert provider.model == ""
    assert provider.use_chat_audio is False


@pytest.mark.asyncio
async def test_gateway_without_base_or_model_returns_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("UNI_API_BASE", "OPENROUTER_API_BASE", "LLM_MODEL_TRANSCRIPTION"):
        monkeypatch.delenv(key, raising=False)
    audio = tmp_path / "note.ogg"
    audio.write_bytes(b"OggS" + b"\x00" * 32)
    no_base = OpenRouterTranscriptionProvider(api_key="sk-or-test", model="whisper-1")
    no_model = OpenRouterTranscriptionProvider(api_key="sk-or-test", api_base="https://openrouter.ai/api/v1")
    with patch("viola.providers.transcription.httpx.AsyncClient", lambda *a, **k: pytest.fail("posted")):
        assert await no_base.transcribe(audio) == ""
        assert await no_model.transcribe(audio) == ""


def test_whisper_1_stays_on_multipart() -> None:
    provider = OpenRouterTranscriptionProvider(
        api_key="k", api_base="https://openrouter.ai/api/v1", model="whisper-1"
    )
    assert provider.use_gateway_stt is False
    assert provider.use_chat_audio is False


@pytest.mark.parametrize(
    ("name", "cls"),
    [
        ("openrouter", "OpenRouterTranscriptionProvider"),
        ("uniapi", "UniAPITranscriptionProvider"),
        ("openai", "OpenAITranscriptionProvider"),
        ("groq", "GroqTranscriptionProvider"),
    ],
)
def test_factory_builds_named_provider(name: str, cls: str) -> None:
    provider = create_transcription_provider(name, api_key="k", api_base="https://x.test/v1", model="m")
    assert type(provider).__name__ == cls


def test_factory_rejects_unknown_provider() -> None:
    assert create_transcription_provider("anthropic", api_key="k") is None


def test_resolve_credentials_reads_named_provider_section() -> None:
    from types import SimpleNamespace

    providers = SimpleNamespace(
        openrouter=SimpleNamespace(api_key="or-key", api_base="https://openrouter.ai/api/v1"),
        groq=SimpleNamespace(api_key="groq-key", api_base=None),
    )
    assert resolve_transcription_credentials(providers, "openrouter") == (
        "or-key",
        "https://openrouter.ai/api/v1",
    )
    assert resolve_transcription_credentials(providers, "groq") == ("groq-key", "")
    assert resolve_transcription_credentials(providers, "anthropic") == ("", "")


class _FakeChatClient:
    def __init__(self, captured: dict) -> None:
        self._captured = captured

    async def __aenter__(self) -> _FakeChatClient:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    async def post(self, url, headers=None, json=None, timeout=None):
        self._captured["url"] = url
        self._captured["json"] = json
        return _FakeResponse(
            payload={
                "choices": [{"message": {"content": " 你好 "}}],
                "usage": {
                    "prompt_tokens": 300,
                    "completion_tokens": 12,
                    "total_tokens": 312,
                    "prompt_tokens_details": {"cached_tokens": 0},
                },
            }
        )


@pytest.mark.asyncio
async def test_openrouter_model_uses_chat_completions_input_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_MODEL_TRANSCRIPTION", "google/gemini-4-hydrogen")
    audio = tmp_path / "note.ogg"
    audio.write_bytes(b"OggS" + b"\x00" * 32)
    captured: dict = {}
    provider = UniAPITranscriptionProvider(
        api_key="sk-or-test", api_base="https://openrouter.ai/api/v1", language="yue"
    )
    assert provider.model == "google/gemini-4-hydrogen"
    assert provider.use_chat_audio is True

    async def _keep_ogg(_data: bytes, _suffix: str) -> None:
        return None

    monkeypatch.setattr("viola.providers.transcription._transcode_audio_to_wav", _keep_ogg)
    with patch(
        "viola.providers.transcription.httpx.AsyncClient",
        lambda *args, **kwargs: _FakeChatClient(captured),
    ):
        text = await provider.transcribe(audio)

    assert text == "你好"
    assert captured["url"] == "https://openrouter.ai/api/v1/chat/completions"
    body = captured["json"]
    assert body["model"] == "google/gemini-4-hydrogen"
    parts = body["messages"][0]["content"]
    assert parts[1]["type"] == "input_audio"
    assert parts[1]["input_audio"]["format"] == "ogg"
    assert "粵語" in parts[0]["text"]
    assert "普通話" in parts[0]["text"]
    assert "modalities" not in body
    assert provider.last_usage == {
        "prompt_tokens": 300,
        "completion_tokens": 12,
        "cached_tokens": 0,
        "total_tokens": 312,
    }


@pytest.mark.asyncio
async def test_qwen_omni_sends_wav_and_text_modality(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audio = tmp_path / "File.ogg"
    audio.write_bytes(b"OggS" + b"\x00" * 32)
    captured: dict = {}
    provider = UniAPITranscriptionProvider(
        api_key="sk-or-test",
        api_base="https://openrouter.ai/api/v1",
        language="yue",
        model="qwen/qwen3.8-omni-flash",
    )
    assert provider.use_chat_audio is True
    assert provider.use_gateway_stt is False

    async def _wav(_data: bytes, _suffix: str) -> bytes:
        return b"RIFF" + b"\x00" * 44

    monkeypatch.setattr("viola.providers.transcription._transcode_audio_to_wav", _wav)
    with patch(
        "viola.providers.transcription.httpx.AsyncClient",
        lambda *args, **kwargs: _FakeChatClient(captured),
    ):
        text = await provider.transcribe(audio)

    assert text == "你好"
    body = captured["json"]
    assert body["model"] == "qwen/qwen3.8-omni-flash"
    assert body["modalities"] == ["text"]
    audio_part = body["messages"][0]["content"][1]["input_audio"]
    assert audio_part["format"] == "wav"
    assert audio_part["data"]


@pytest.mark.asyncio
async def test_grok_stt_uses_transcriptions_endpoint(tmp_path: Path) -> None:
    audio = tmp_path / "File.ogg"
    audio.write_bytes(b"OggS" + b"\x00" * 32)
    captured: dict = {}
    provider = UniAPITranscriptionProvider(
        api_key="sk-or-test",
        api_base="https://openrouter.ai/api/v1",
        language="yue",
        model="x-ai/grok-stt-2.0",
    )
    assert provider.use_gateway_stt is True
    assert provider.use_chat_audio is False
    with patch(
        "viola.providers.transcription.httpx.AsyncClient",
        lambda *args, **kwargs: _FakeClient(captured),
    ):
        text = await provider.transcribe(audio)

    assert text == "你好"
    assert captured["url"] == "https://openrouter.ai/api/v1/audio/transcriptions"
    body = captured["json"]
    assert body["model"] == "x-ai/grok-stt-2.0"
    assert body["input_audio"]["format"] == "ogg"
    assert "language" not in body
    assert "粵語" in body["prompt"]


def test_usage_from_body_reads_chat_and_transcription_shapes() -> None:
    chat = {
        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": 4}}
    }
    assert _usage_from_body(chat) == {
        "prompt_tokens": 10,
        "completion_tokens": 2,
        "cached_tokens": 4,
        "total_tokens": 12,
    }
    stt = {"text": "hi", "usage": {"type": "tokens", "input_tokens": 50, "output_tokens": 5, "total_tokens": 55}}
    assert _usage_from_body(stt)["total_tokens"] == 55
    assert _usage_from_body({"text": "hi", "usage": {"type": "duration", "seconds": 7}}) == {}
    assert _usage_from_body({"text": "hi"}) == {}


@pytest.mark.asyncio
async def test_multipart_provider_records_usage(tmp_path: Path) -> None:
    audio = tmp_path / "note.ogg"
    audio.write_bytes(b"OggS" + b"\x00" * 32)

    class _UsageClient(_FakeClient):
        async def post(self, url, headers=None, files=None, json=None, timeout=None):
            return _FakeResponse(payload={"text": "ok", "usage": {"input_tokens": 20, "output_tokens": 3}})

    provider = OpenRouterTranscriptionProvider(
        api_key="k", api_base="https://openrouter.ai/api/v1", model="whisper-1"
    )
    with patch("viola.providers.transcription.httpx.AsyncClient", lambda *a, **k: _UsageClient({})):
        assert await provider.transcribe(audio) == "ok"
    assert provider.last_usage["total_tokens"] == 23


@pytest.mark.asyncio
async def test_agent_loop_collects_stt_usage_per_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from viola.agent.loop import AgentLoop

    class _Provider:
        model = "google/gemini-4-hydrogen"

        def __init__(self) -> None:
            self.last_usage: dict[str, int] = {}

        async def transcribe(self, _path) -> str:
            self.last_usage = {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105}
            return "hello"

    monkeypatch.setattr(
        "viola.providers.transcription.create_transcription_provider", lambda *a, **k: _Provider()
    )
    loop = SimpleNamespace(
        transcription_provider="openrouter",
        transcription_api_key="k",
        transcription_api_base="https://openrouter.ai/api/v1",
        transcription_language=None,
        transcription_model="google/gemini-4-hydrogen",
    )
    sink: dict[str, dict[str, int]] = {}
    for _ in range(2):
        assert await AgentLoop._transcribe_audio_file(loop, tmp_path / "a.ogg", sink) == "hello"
    assert sink == {
        "google/gemini-4-hydrogen": {"prompt_tokens": 200, "completion_tokens": 10, "total_tokens": 210}
    }
