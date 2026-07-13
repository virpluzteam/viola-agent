"""UniAPI transcription URL and model resolution."""

import os

import pytest

from viola.providers.transcription import (
    UniAPITranscriptionProvider,
    _normalize_uniapi_gemini_model,
    _resolve_uniapi_audio_transcription_url,
    _resolve_uniapi_audio_transcription_urls,
    _uniapi_chat_audio_fallbacks,
    _uniapi_chat_audio_model,
    _uniapi_whisper_model,
)


def test_audio_url_uses_uniapi_v1_only():
    url = _resolve_uniapi_audio_transcription_url("https://hk.uniapi.io/claude")
    assert url == "https://api.uniapi.io/v1/audio/transcriptions"


def test_audio_urls_single_default_endpoint(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("UNI_API_AUDIO_BASE", raising=False)
    urls = _resolve_uniapi_audio_transcription_urls()
    assert urls == ["https://api.uniapi.io/v1/audio/transcriptions"]


def test_audio_url_honors_uni_api_audio_base(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("UNI_API_AUDIO_BASE", "https://api.uniapi.io/v1")
    url = _resolve_uniapi_audio_transcription_url("https://hk.uniapi.io/claude")
    assert url == "https://api.uniapi.io/v1/audio/transcriptions"


def test_normalize_uniapi_gemini_model_strips_google_prefix():
    assert _normalize_uniapi_gemini_model("google/gemini-3.1-flash-lite") == "gemini-3.1-flash-lite"
    assert _normalize_uniapi_gemini_model("gemini-3.1-flash-lite") == "gemini-3.1-flash-lite"


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        (None, "whisper-1"),
        ("", "whisper-1"),
        ("gemini-3.1-flash-lite", "whisper-1"),
        ("whisper-1", "whisper-1"),
        ("gpt-4o-mini-transcribe", "gpt-4o-mini-transcribe"),
    ],
)
def test_uniapi_whisper_model_maps_gemini_to_whisper(configured, expected):
    assert _uniapi_whisper_model(configured) == expected


def test_uniapi_chat_audio_model_normalizes_gemini_slug():
    assert _uniapi_chat_audio_model(
        "google/gemini-3.1-flash-lite",
        default=UniAPITranscriptionProvider.DEFAULT_CHAT_MODEL,
    ) == "gemini-3.1-flash-lite"


def test_uniapi_chat_audio_model_rejects_transcribe_models():
    default = UniAPITranscriptionProvider.DEFAULT_CHAT_MODEL
    assert _uniapi_chat_audio_model("gpt-4o-mini-transcribe", default=default) == default
    assert _uniapi_chat_audio_model("whisper-1", default=default) == default


def test_uniapi_chat_audio_fallbacks_use_api_uniapi_and_agent_model(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CLAUDE_MODEL", "gemini-3.1-flash-lite")
    pairs = _uniapi_chat_audio_fallbacks("whisper-1", UniAPITranscriptionProvider.DEFAULT_CHAT_MODEL)
    assert pairs == [("https://api.uniapi.io/v1", "gemini-3.1-flash-lite")]


def test_uniapi_stt_model_chain_falls_back_to_whisper():
    from viola.providers.transcription import _uniapi_stt_model_chain

    assert _uniapi_stt_model_chain("gpt-4o-mini-transcribe") == [
        "gpt-4o-mini-transcribe",
        "whisper-1",
    ]
    assert _uniapi_stt_model_chain("whisper-1") == ["whisper-1"]


def test_provider_uses_official_audio_endpoint(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("UNI_API_AUDIO_BASE", raising=False)
    provider = UniAPITranscriptionProvider(
        api_key="test-key",
        api_base="https://hk.uniapi.io/claude",
        model="gemini-3.1-flash-lite",
    )
    assert provider.api_url == "https://api.uniapi.io/v1/audio/transcriptions"
    assert provider._stt_models == ["whisper-1"]
    assert provider._audio_urls == ["https://api.uniapi.io/v1/audio/transcriptions"]
