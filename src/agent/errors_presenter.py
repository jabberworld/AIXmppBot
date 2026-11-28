"""Map exceptions to short, safe, localised user-facing messages.

Technical details (hostnames, HTTP bodies, tracebacks) stay in the log; the XMPP
reply only gets a category and a hint so internal infrastructure is not exposed
in public rooms.
"""

from __future__ import annotations

from agent.errors import (
    AgentError,
    AuthenticationError,
    AuthorizationError,
    ConfigError,
    LLMAuthError,
    LLMConnectionError,
    LLMError,
    LLMProviderError,
    LLMRateLimitError,
    LLMResponseError,
    LLMTimeoutError,
    QuotaError,
    SecurityError,
    StorageError,
    XMPPError,
)
from agent.i18n import Translator


def present_error(
    exc: BaseException,
    translator: Translator,
    *,
    public_room: bool = False,
) -> str:
    del public_room  # all mapped messages are safe for public rooms
    if isinstance(exc, LLMConnectionError):
        key = "error.llm.connection"
    elif isinstance(exc, LLMTimeoutError):
        key = "error.llm.timeout"
    elif isinstance(exc, LLMAuthError):
        key = "error.llm.auth"
    elif isinstance(exc, LLMRateLimitError):
        key = "error.llm.rate_limit"
    elif isinstance(exc, LLMProviderError):
        key = "error.llm.provider"
    elif isinstance(exc, LLMResponseError):
        key = "error.llm.response"
    elif isinstance(exc, LLMError):
        key = "error.llm.provider"
    elif isinstance(exc, XMPPError):
        key = "error.xmpp"
    elif isinstance(exc, AuthenticationError):
        key = "error.auth"
    elif isinstance(exc, AuthorizationError):
        key = "error.authorization"
    elif isinstance(exc, StorageError):
        key = "error.storage"
    elif isinstance(exc, SecurityError):
        key = "error.security"
    elif isinstance(exc, QuotaError):
        key = "error.quota"
    elif isinstance(exc, ConfigError):
        key = "error.config"
    elif isinstance(exc, AgentError):
        key = "error.generic"
    else:
        key = "error.unexpected"
    return translator.t(key)
