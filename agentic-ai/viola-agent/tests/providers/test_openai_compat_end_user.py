"""The request's end user is forwarded as the OpenAI ``user`` field (OpenRouter attribution)."""

from __future__ import annotations

from viola.providers.base import llm_end_user
from viola.providers.openai_compat_provider import OpenAICompatProvider
from viola.providers.registry import find_by_name


def _provider() -> OpenAICompatProvider:
    return OpenAICompatProvider(
        api_key="test-key",
        api_base="https://openrouter.ai/api/v1",
        default_model="z-ai/glm-5.3-flash",
        spec=find_by_name("uniapi"),
    )


def _kwargs(provider: OpenAICompatProvider) -> dict:
    return provider._build_kwargs(
        [{"role": "user", "content": "hi"}], None, None, 256, 0.7, None, None,
    )


def test_user_field_set_from_context() -> None:
    token = llm_end_user.set("user-123")
    try:
        assert _kwargs(_provider())["user"] == "user-123"
    finally:
        llm_end_user.reset(token)


def test_user_field_omitted_without_context() -> None:
    assert "user" not in _kwargs(_provider())
