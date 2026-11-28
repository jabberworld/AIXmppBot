"""Classified LLM errors and safe user-facing presentation."""

from __future__ import annotations

import logging
from pathlib import Path

import httpx
import pytest

from agent.errors import (
    LLMAuthError,
    LLMConnectionError,
    LLMProviderError,
    LLMRateLimitError,
    LLMResponseError,
    LLMTimeoutError,
)
from agent.errors_presenter import present_error
from agent.i18n import Translator
from agent.llm.anthropic import AnthropicClient
from agent.llm.ollama import OllamaClient
from agent.llm.openai import OpenAIClient
from agent.memory.store import DataLayout, FilesystemSessionStore
from agent.runtime.runtime import AgentRuntime
from agent.security.credentials import Redactor
from agent.skills.registry import SkillRegistry
from tests.conftest import make_config


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _openai(handler) -> OpenAIClient:
    return OpenAIClient(
        base_url="https://api.example.test/v1",
        api_key="key",
        client=_client(handler),
    )


def _ollama(handler) -> OllamaClient:
    return OllamaClient(base_url="http://microllama:11434", client=_client(handler))


def _anthropic(handler) -> AnthropicClient:
    return AnthropicClient(
        base_url="https://api.anthropic.test",
        api_key="key",
        client=_client(handler),
    )


async def test_openai_status_errors_are_classified() -> None:
    with pytest.raises(LLMAuthError) as auth:
        await _openai(lambda r: httpx.Response(401, text="no")).chat([])
    assert auth.value.status == 401

    with pytest.raises(LLMRateLimitError):
        await _openai(lambda r: httpx.Response(429, text="slow")).chat([])

    with pytest.raises(LLMProviderError) as provider:
        await _openai(lambda r: httpx.Response(503, text="down")).chat([])
    assert provider.value.retryable is True


async def test_openai_invalid_json_and_transport_errors() -> None:
    with pytest.raises(LLMResponseError):
        await _openai(lambda r: httpx.Response(200, text="not json")).chat([])

    def connect_error(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with pytest.raises(LLMConnectionError) as exc:
        await _openai(connect_error).chat([])
    assert exc.value.endpoint == "https://api.example.test/v1/chat/completions"
    assert "Traceback" not in str(exc.value)

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(LLMTimeoutError):
        await _openai(timeout).chat([])


async def test_ollama_connection_error_contains_safe_endpoint() -> None:
    def connect_error(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("name not known", request=request)

    with pytest.raises(LLMConnectionError) as exc:
        await _ollama(connect_error).chat([])
    assert "microllama:11434" in str(exc.value)
    assert "api/chat" in str(exc.value)


async def test_anthropic_auth_error() -> None:
    with pytest.raises(LLMAuthError):
        await _anthropic(lambda r: httpx.Response(401, text="no")).chat([])


@pytest.mark.parametrize(
    "error,key",
    [
        (LLMConnectionError("x"), "error.llm.connection"),
        (LLMTimeoutError("x"), "error.llm.timeout"),
        (LLMAuthError("x"), "error.llm.auth"),
        (LLMRateLimitError("x"), "error.llm.rate_limit"),
        (LLMProviderError("x"), "error.llm.provider"),
        (LLMResponseError("x"), "error.llm.response"),
    ],
)
def test_presenter_uses_safe_messages(error: Exception, key: str) -> None:
    translator = Translator("en")
    message = present_error(error, translator)
    assert message == translator.t(key)
    assert "http" not in message.lower()
    assert "traceback" not in message.lower()


class _BrokenRouter:
    async def chat(self, *args, **kwargs):
        raise LLMConnectionError(
            "Ollama request to http://microllama:11434 failed",
            provider="ollama",
            endpoint="http://microllama:11434",
        )

    async def aclose(self) -> None:
        pass


async def test_runtime_returns_localized_error_without_traceback(tmp_path: Path, caplog) -> None:
    config = make_config()
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    runtime = AgentRuntime(
        config,
        _BrokenRouter(),  # type: ignore[arg-type]
        SkillRegistry(),
        store,
        layout,
        redactor=Redactor(),
        translator=Translator("en"),
    )

    with caplog.at_level(logging.INFO):
        reply = await runtime.handle_dm("alice@example.com", "hello")

    assert (
        reply == "The LLM provider is unreachable. Check the network and the configured base URL."
    )
    assert "Traceback" not in caplog.text
    assert "microllama" not in reply
