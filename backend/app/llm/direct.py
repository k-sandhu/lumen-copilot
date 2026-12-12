"""Allowlisted direct chat transports within the model gateway (spec 0050)."""

from __future__ import annotations

from typing import Any, Protocol

from app.core.config import DIRECT_CHAT_CATALOG, Settings
from app.core.errors import DependencyError
from app.llm.managed import ManagedDispatch


class DirectTransport(Protocol):
    async def completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        stream: bool,
        timeout: float,  # noqa: ASYNC109 — gateway request timeout
        max_tokens: int | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        **unsupported: Any,
    ) -> Any: ...


def transport(vendor: str, key: str) -> DirectTransport:
    if vendor == "openai":
        from app.llm.direct_openai import OpenAITransport

        return OpenAITransport(key)
    if vendor == "google":
        from app.llm.direct_google import GoogleTransport

        return GoogleTransport(key)
    if vendor == "anthropic":
        from app.llm.direct_anthropic import AnthropicTransport

        return AnthropicTransport(key)
    raise DependencyError("Direct provider not available.", code="llm_unconfigured")


def direct_dispatch(
    settings: Settings, model: str, capability: str, override: bool
) -> ManagedDispatch:
    if (
        override
        or capability not in {"chat", "stream", "tools"}
        or model not in DIRECT_CHAT_CATALOG
        or model not in settings.direct_chat_models
    ):
        raise DependencyError("This direct chat route is unavailable.", code="llm_unconfigured")
    _, vendor, name = model.split("/")
    key = settings.direct_key(vendor).get_secret_value()
    if not key.strip():
        raise DependencyError("This direct chat route is unavailable.", code="llm_unconfigured")
    return ManagedDispatch(model=name, options={}, direct=transport(vendor, key))
