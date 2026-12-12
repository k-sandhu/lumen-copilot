"""Thin async gateway over LiteLLM.

The ``app.llm`` boundary owns every LiteLLM import (ADR-0004). It exposes ``chat`` /
``stream`` / ``embed`` over domain types from ``app.domain.llm`` and never
leaks a vendor object upward. Notable behaviours:

* **No network at import time.** ``litellm`` is imported lazily inside the call
  methods, so importing this module (tests, app boot) never reaches out. The
  API lifespan pre-imports it off the event loop (``warmup.py``, #845), and the
  image pins LiteLLM's bundled cost map so that import makes no network call.
* **No-ops gracefully without a key.** When ``OPENROUTER_API_KEY`` is blank
  (the default in ``.env.example``), the gateway raises a typed, mapped error
  on use rather than crashing the process — the backend boots LLM-less.
* **Vendor errors never escape.** Every LiteLLM exception is mapped to a typed
  :class:`AppError` (``DependencyError`` / ``ValidationError``); the original
  vendor exception is suppressed before logging or returning the mapped error.
* **Config-driven.** Model ids, the per-request timeout, and the provider key
  come from :class:`Settings` only — switching ``LLM_MODEL`` or the provider is
  a config change, no code change (AC-4).

**Tool-calling (CC-6 #24).** :meth:`stream_tools` streams a tool-aware turn:
incremental answer tokens plus the model's tool-call requests, parsed into
domain :class:`~app.domain.llm.ToolCall` / :class:`~app.domain.llm.StreamEvent`
(never a vendor tool object). The agentic loop runs the tools and calls back for
the next turn. Provider-billed cost is extracted here only (ADR-0031), never
estimated from local prices. Missing cost remains explicitly unpriced. Spend
ceilings and tenant budgets remain separate concerns (#833 / #300).
Completion retries belong to the runtime: SDK retries are disabled so each
potentially billed attempt has its own accounting scope. Adapter pre-call
events supply dispatch evidence only after local provider/parameter validation.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from numbers import Real
from pathlib import Path
from typing import TYPE_CHECKING, Any, overload
from urllib.parse import urlparse
from uuid import UUID

from app.core.config import Settings
from app.core.errors import AppError, DependencyError, ValidationError
from app.core.logging import get_logger
from app.core.managed_model_settings import ManagedCapability
from app.domain.llm import (
    ChatMessage,
    Completion,
    CompletionChunk,
    Embedding,
    StreamClosure,
    StreamEvent,
    TokenUsage,
    ToolCall,
    ToolSpec,
    Transcription,
)
from app.llm.cache_scope import cache_scopes
from app.llm.calls import mark_dispatched
from app.llm.local_profiles import (
    assert_air_gapped_egress_allowed,
    resolve_local_provider_route,
)
from app.llm.managed import (
    ManagedCredentials,
    ManagedDispatch,
    is_managed_id,
    managed_dispatch,
    managed_route,
    provider_await,
    provider_completion,
    provider_embedding,
    provider_stream,
)
from app.llm.provider_http import install_provider_session
from app.llm.reasoning_guard import ReasoningGuard
from app.llm.tool_names import ToolNameMap
from app.llm.tool_wire import wire_tools
from app.observability import EmbeddingSpan, LlmCall, observe_embedding

if TYPE_CHECKING:
    from collections.abc import Awaitable

    import httpx


log = get_logger(__name__)


def _provider_call_event(details: dict[str, Any]) -> None:
    """Record the adapter's validated request boundary, without logging content.

    The library resolves the provider and validates adapter parameters before this
    callback. Entering ``acompletion`` alone is not dispatch evidence. The same
    callback also receives post-call events, which must not count as requests.
    """
    if details.get("log_event_type") == "pre_api_call":
        mark_dispatched()


class LlmProviderError(DependencyError):
    """A provider fault, classified for turn-level resilience (ADR-0016 §4, #413).

    The gateway is the ONLY reader of vendor exceptions, so retryability is
    decided here, once, and carried as typed state — the runtime never inspects
    a vendor error. ``retryable`` is True for transient weather (timeout,
    connection fault, 429 rate limit, provider 5xx) where a short backoff + a
    bounded retry is sound; False for faults a retry cannot fix (auth /
    permission / configuration — and anything unexpected, conservatively:
    hammering an unknown failure is worse than failing fast).
    ``retry_after_seconds`` is the provider's ``Retry-After`` hint when one was
    present on a 429 (parsed defensively, capped by the caller) — ``None``
    otherwise. Status/code stay exactly the pre-#413 ``DependencyError``
    surface, so every existing handler and the terminal envelope are unchanged.
    """

    def __init__(
        self,
        detail: str,
        *,
        code: str = "llm_unavailable",
        retryable: bool = False,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(detail, code=code)
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds


def _retry_after_hint(exc: Exception) -> float | None:
    """The 429's ``Retry-After`` seconds, if the vendor response carried one.

    Parsed defensively (the header is attacker-adjacent input): only a plain
    non-negative number is honored; date-form and garbage values are ignored.
    The CAP is applied by the retry loop, not here — the gateway only reports.
    Never touches the exception MESSAGE (which may carry the api_key).
    """
    try:
        # The WHOLE extraction sits under one broad guard: ``response`` /
        # ``headers`` may be hostile property objects, ``get`` may raise, and
        # the value's ``__str__`` may raise — none of that may escape this
        # boundary (a 429 must stay the typed retryable 503, never an opaque
        # 500). Only finite, non-negative numerics are honored.
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None)
        if headers is None:
            return None
        raw = headers.get("retry-after")
        if raw is None:
            return None
        seconds = float(str(raw).strip())
    except Exception:  # noqa: BLE001 — attacker-adjacent input; contain everything
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _cache_family(model: str | None, api_base: str | None) -> str | None:
    """The provider cache family for a resolved route — decided INSIDE the gateway.

    The capability map lives here (ADR-0016 §2.4 / #427 item 14: no provider
    categories leak above ``llm/``), keyed off the resolved route the gateway
    receives per call — (model id, api_base). Directives are granted ONLY to
    routes demonstrably going through OpenRouter — the one transport the
    pass-through was validated against (live, §2.4 amendment):

    * ``api_base`` given ⇒ its host must BE OpenRouter (a tenant's own
      OpenRouter key); any other host gets nothing, whatever the model is
      NAMED — a strict OpenAI-compatible endpoint must never receive vendor
      cache fields because its model id contains ``claude`` (AC-3).
    * no ``api_base`` ⇒ the id itself must carry the ``openrouter/`` prefix
      (LiteLLM's adapter namespace IS the routing decision). A registry id
      like ``anthropic/claude-...`` or ``openai/my-claude-reranker`` without
      the prefix routes through a NATIVE LiteLLM adapter we never validated
      directives against — fail-safe ``None``, never a name-derived guess.

    Within an OpenRouter route, the family is the upstream provider PREFIX of
    the raw id — the namespace OpenRouter itself routes by — never a substring
    of the model name: ``anthropic/…`` ⇒ ``cache_control`` breakpoints;
    ``openai/…`` ⇒ implicit caching steered by ``prompt_cache_key``; every
    other upstream ⇒ ``None``.
    """
    raw = _openrouter_model(model, api_base)
    if raw is None:
        return None
    upstream = raw.split("/", 1)[0]
    if upstream == "anthropic":
        return "anthropic"
    if upstream == "openai":
        return "openai"
    return None


def _openrouter_model(model: str | None, api_base: str | None) -> str | None:
    """Apply the existing transport predicate, including unknown upstream families."""
    if not model:
        return None
    lowered = model.lower()
    if api_base is not None:
        try:
            host = (urlparse(api_base).hostname or "").lower()
        except ValueError:
            return None
        if host != "openrouter.ai" and not host.endswith(".openrouter.ai"):
            return None
        raw = lowered.removeprefix("openrouter/")
    elif lowered.startswith("openrouter/"):
        raw = lowered[len("openrouter/") :]
    else:
        return None
    return raw


def _apply_cache_directives(wire: list[dict[str, Any]], family: str | None) -> list[dict[str, Any]]:
    """Decorate serialized messages with Anthropic cache breakpoints (#411).

    Applied AFTER :meth:`_to_wire_messages` so the assembler's token-count
    mirror keeps matching the undecorated shape (the ~20 tokens of directive
    framing sit comfortably inside the assembler's 1024-token safety margin).
    Two breakpoints (limit is four): the FIRST message (the stable
    system/tools prefix boundary) and the LAST cacheable block — the moving
    mark. Marking the LAST block is what makes the loop cache-first: the mark
    WRITES the entire request prefix this call, and the next call — append-only
    by construction (§2.2) — READS it back as its longest cached prefix, then
    writes its own mark one exchange further. Consecutive calls differ by at
    most one assistant turn plus a bounded tool batch (≤16, #412), safely
    inside Anthropic's ~20-block backward window from the new mark. Only
    plain-string contents can carry a mark, so a tool-call-only assistant tail
    (content ``""``) walks back to the newest wrappable block (in the runtime's
    shapes: the latest tool result, or the current question on the first call).
    Non-Anthropic families return the wire untouched.
    """
    if family != "anthropic" or not wire:
        return wire

    def _wrappable(i: int) -> bool:
        content = wire[i].get("content")
        return isinstance(content, str) and bool(content)

    anchors = {0} if _wrappable(0) else set()
    mark = next((i for i in range(len(wire) - 1, 0, -1) if _wrappable(i)), None)
    if mark is not None:
        anchors.add(mark)
    for i in anchors:
        wire[i] = {
            **wire[i],
            "content": [
                {
                    "type": "text",
                    "text": wire[i]["content"],
                    "cache_control": {"type": "ephemeral"},
                }
            ],
        }
    return wire


def _map_vendor_error(exc: Exception, managed: ManagedDispatch | None = None) -> AppError:
    """Map a LiteLLM/provider exception to a typed :class:`AppError`.

    The mapping keys off the LiteLLM exception class (all descend from
    ``litellm.exceptions.APIError``):

    * caller-correctable request faults (bad request, unknown model, oversize
      context, unsupported params) -> :class:`ValidationError` (422);
    * everything else — auth/permission, rate limit, timeout, connection,
      provider 5xx — is a downstream-dependency fault -> :class:`LlmProviderError`
      (a 503 :class:`DependencyError`), classified retryable/terminal for the
      #413 turn-resilience loop (ADR-0016 §4): timeout / connection / 429 /
      provider 5xx are retryable; auth / permission / config are terminal;
      anything unexpected is terminal (conservative).

    Only the vendor exception's **class name** is carried into the mapped
    error's detail — never its message, which LiteLLM is known to populate with
    the ``api_key`` (no secrets logged, backend/AGENTS.md). Call sites raise the
    mapped error with ``from None`` so the key-bearing vendor traceback never
    propagates into logs or to the client (AC-7).
    """
    import litellm.exceptions as le  # lazy: keep litellm import inside llm/

    vendor = type(exc).__name__
    detail = f"The model provider is unavailable ({vendor})."

    if managed is not None and managed.direct is not None:
        import httpx

        status = getattr(exc, "status_code", None)
        if status in (400, 404, 422):
            return ValidationError("The model request was rejected.", code="llm_bad_request")
        return LlmProviderError(
            "Direct model service unavailable.",
            retryable=isinstance(exc, httpx.TransportError)
            or (type(status) is int and (status in (408, 429) or 500 <= status < 600)),
        )
    if managed is not None and managed.vertex is not None:
        from app.llm.managed_vertex import vertex_response_status

        status = vertex_response_status(exc)
        if status in {400, 404}:
            return ValidationError("The Vertex model request was rejected.", code="llm_bad_request")
        if status is not None:
            return LlmProviderError(
                detail,
                retryable=status in {408, 429} or 500 <= status < 600,
                retry_after_seconds=_retry_after_hint(exc) if status == 429 else None,
            )

    # Request-shaped faults the caller could fix -> 422. ContextWindowExceeded
    # and UnsupportedParams subclass BadRequestError, so the base catches them.
    if isinstance(exc, le.BadRequestError | le.NotFoundError):
        return ValidationError(
            f"The model request was rejected ({vendor}).",
            code="llm_bad_request",
        )

    # Transient provider weather — a bounded retry is sound (ADR-0016 §4).
    if isinstance(exc, le.RateLimitError):
        return LlmProviderError(detail, retryable=True, retry_after_seconds=_retry_after_hint(exc))
    if isinstance(exc, le.Timeout | le.APIConnectionError):
        return LlmProviderError(detail, retryable=True)
    if isinstance(exc, le.InternalServerError | le.ServiceUnavailableError):
        return LlmProviderError(detail, retryable=True)

    # Auth / permission / anything else API-shaped: a retry cannot fix it.
    if isinstance(exc, le.APIError):
        return LlmProviderError(detail, retryable=False)

    # Anything else from the call path (unexpected) — stay opaque, do not leak,
    # and do not retry what we cannot classify.
    return LlmProviderError(detail, retryable=False)


# --- query-embedding cache (#395) -------------------------------------------
# Search re-embeds the IDENTICAL query text on every facet change (each filter
# is a server param, #118), paying a provider roundtrip for a deterministic
# result. A small process-local LRU+TTL cache absorbs those repeats. Scope is
# deliberately OPT-IN: the caller must supply a ``cache_namespace`` (the
# retrieval chokepoint passes the tenant id), so cardinality never infers
# intent — a single-chunk ingestion batch takes the uncached path because
# ingestion passes no namespace, and entries are never shared across
# namespaces/tenants. Credential overrides also bypass. The key carries a
# SHA-256 digest of the text (query text is sensitive — the audit trail hashes
# it for the same reason), never the raw string. Capacity/TTL come from
# Settings (LLM_EMBED_CACHE_MAX_ENTRIES / LLM_EMBED_CACHE_TTL_SECONDS).
_EmbedCacheKey = tuple[str, str, str, int, str]
_embed_cache: OrderedDict[_EmbedCacheKey, tuple[float, list[float]]] = OrderedDict()


def _monotonic() -> float:  # seam for TTL tests
    return time.monotonic()


def clear_embed_cache() -> None:
    """Drop every cached query embedding (test isolation)."""
    _embed_cache.clear()


def _embed_cache_get(key: _EmbedCacheKey, *, ttl_seconds: float) -> list[float] | None:
    entry = _embed_cache.get(key)
    if entry is None:
        return None
    stored_at, vector = entry
    if _monotonic() - stored_at > ttl_seconds:
        del _embed_cache[key]
        return None
    _embed_cache.move_to_end(key)
    return vector


def _embed_cache_put(key: _EmbedCacheKey, vector: list[float], *, max_entries: int) -> None:
    _embed_cache[key] = (_monotonic(), list(vector))
    _embed_cache.move_to_end(key)
    while len(_embed_cache) > max_entries:
        _embed_cache.popitem(last=False)


def _validate_embedding_vectors(
    vectors: Sequence[Sequence[object]],
    *,
    expected_count: int,
    expected_dimensions: int,
    model: str,
) -> list[list[float]]:
    """Fail at the provider boundary before a fixed-width store sees drift.

    Telemetry intentionally contains only counts, dimensions, and route id; input
    text and vector values are sensitive and never enter the log.
    """

    if len(vectors) != expected_count:
        log.error(
            "embedding.provider_count_mismatch",
            model=model,
            expected_count=expected_count,
            actual_count=len(vectors),
            configured_dimensions=expected_dimensions,
        )
        raise DependencyError(
            "Embedding provider returned an unexpected result count.",
            code="embedding_count_mismatch",
        )

    normalized_vectors: list[list[float]] = []
    for index, vector in enumerate(vectors):
        actual_dimensions = len(vector)
        if actual_dimensions != expected_dimensions:
            log.error(
                "embedding.provider_dimension_mismatch",
                model=model,
                vector_index=index,
                configured_dimensions=expected_dimensions,
                provider_dimensions=actual_dimensions,
            )
            raise DependencyError(
                "Embedding provider returned an incompatible vector.",
                code="embedding_dimension_mismatch",
            )
        normalized: list[float] = []
        for coordinate in vector:
            if isinstance(coordinate, bool) or not isinstance(coordinate, Real):
                normalized = []
                break
            try:
                # Convert exactly once. Python's JSON decoder accepts integers
                # of arbitrary precision, and ``float(10**10000)`` raises an
                # OverflowError; vendor scalar objects may raise TypeError or
                # ValueError from ``__float__`` as well. No raw value or vendor
                # exception may cross this adapter boundary (R2-005).
                converted = float(coordinate)
            except Exception:  # noqa: BLE001 — untrusted provider scalar boundary
                normalized = []
                break
            if not math.isfinite(converted):
                normalized = []
                break
            normalized.append(converted)
        if len(normalized) != expected_dimensions:
            log.error(
                "embedding.provider_coordinate_invalid",
                model=model,
                vector_index=index,
                configured_dimensions=expected_dimensions,
            )
            raise DependencyError(
                "Embedding provider returned a malformed vector.",
                code="embedding_response_invalid",
            )
        normalized_vectors.append(normalized)
    return normalized_vectors


def _ordered_embedding_vectors(
    data: object,
    *,
    expected_count: int,
    expected_dimensions: int,
    model: str,
) -> list[list[float]]:
    """Validate vendor items and return vectors in input-index order.

    OpenAI-compatible providers may return embedding items out of wire order.
    The item ``index`` is therefore authoritative: consuming response order can
    silently bind a valid vector to the wrong chunk. Malformed vendor shapes are
    normalized here instead of leaking ``KeyError``/``TypeError`` upstream.
    """

    if not isinstance(data, Sequence) or isinstance(data, str | bytes | bytearray):
        raise DependencyError(
            "Embedding provider returned a malformed response.",
            code="embedding_response_invalid",
        )
    if len(data) != expected_count:
        log.error(
            "embedding.provider_count_mismatch",
            model=model,
            expected_count=expected_count,
            actual_count=len(data),
            configured_dimensions=expected_dimensions,
        )
        raise DependencyError(
            "Embedding provider returned an unexpected result count.",
            code="embedding_count_mismatch",
        )

    ordered: list[list[object] | None] = [None] * expected_count
    for item in data:
        if isinstance(item, Mapping):
            raw_index = item.get("index")
            raw_vector = item.get("embedding")
        else:
            raw_index = getattr(item, "index", None)
            raw_vector = getattr(item, "embedding", None)
        if (
            isinstance(raw_index, bool)
            or not isinstance(raw_index, int)
            or raw_index < 0
            or raw_index >= expected_count
            or ordered[raw_index] is not None
            or not isinstance(raw_vector, Sequence)
            or isinstance(raw_vector, str | bytes | bytearray)
        ):
            raise DependencyError(
                "Embedding provider returned a malformed response.",
                code="embedding_response_invalid",
            )
        ordered[raw_index] = list(raw_vector)

    if any(vector is None for vector in ordered):
        raise DependencyError(
            "Embedding provider returned a malformed response.",
            code="embedding_response_invalid",
        )
    vectors = [vector for vector in ordered if vector is not None]
    return _validate_embedding_vectors(
        vectors,
        expected_count=expected_count,
        expected_dimensions=expected_dimensions,
        model=model,
    )


class LLMGateway:
    """Async facade over LiteLLM, returning domain types only.

    Construct with the process :class:`Settings`. The model id and embedding
    model id come from config (never hardcoded). When no provider key is
    configured the methods raise :class:`DependencyError`, which the exception
    handler maps to a 503 problem.
    """

    def __init__(
        self, settings: Settings, *, embedding_verified: Callable[[str], bool] | None = None
    ) -> None:
        self._settings = settings
        self._managed_credentials = ManagedCredentials(settings)
        self._embedding_verified = embedding_verified

    @property
    def enabled(self) -> bool:
        """Whether the deployment has a default chat route (no network probe)."""
        route = self._settings.managed_model(self._settings.llm_model)
        return (
            self._settings.llm_enabled
            or self._settings.llm_model in self._settings.direct_chat_models
            or (route is not None and "chat" in route.capabilities)
            or resolve_local_provider_route(self._settings.llm_model, self._settings) is not None
        )

    async def _resolve_chat_dispatch(
        self,
        model_id: str,
        capability: ManagedCapability,
        *,
        api_key: str | None,
        api_base: str | None,
        messages: Sequence[ChatMessage] = (),
        tools: bool = False,
    ) -> tuple[ManagedDispatch | None, dict[str, Any], str]:
        """Resolve local/managed/OpenRouter credentials and enforce air-gapped mode."""
        local = resolve_local_provider_route(
            model_id,
            self._settings,
            api_key=api_key,
            api_base=api_base,
            capability="chat",
        )
        if local is not None:
            assert_air_gapped_egress_allowed(
                self._settings, model_id=model_id, api_base=local.api_base
            )
            return None, {"api_key": local.api_key, "api_base": local.api_base}, local.wire_model

        assert_air_gapped_egress_allowed(self._settings, model_id=model_id, api_base=api_base)
        managed = await self._managed_request(
            model_id,
            capability,
            api_key=api_key,
            api_base=api_base,
            messages=messages,
            tools=tools,
        )
        credentials = (
            managed.options if managed else self._credentials(api_key=api_key, api_base=api_base)
        )
        wire_model = managed.model if managed else model_id
        return managed, credentials, wire_model

    def _require_enabled(self) -> None:
        if not self._settings.llm_enabled:
            raise DependencyError(
                "LLM provider is not configured (OPENROUTER_API_KEY is blank).",
                code="llm_unconfigured",
            )

    async def _managed_request(
        self,
        model: str,
        capability: ManagedCapability,
        *,
        api_key: str | None,
        api_base: str | None,
        messages: Sequence[ChatMessage] = (),
        tools: bool = False,
    ) -> ManagedDispatch | None:
        if model.strip().lower().startswith("direct/"):
            from app.llm.direct import direct_dispatch

            return direct_dispatch(
                self._settings, model, capability, api_key is not None or api_base is not None
            )
        if not is_managed_id(model):
            self._require_enabled()
            return None
        route = managed_route(
            self._settings,
            model,
            capability,
            tools=tools or any(m.tool_calls or m.role.value == "tool" for m in messages),
            credentials_override=api_key is not None or api_base is not None,
            embedding_verified=self._embedding_verified,
        )
        return await provider_await(
            managed_dispatch(self._settings, self._managed_credentials, route, capability),
            managed=True,
        )

    def _credentials(
        self, *, api_key: str | None = None, api_base: str | None = None
    ) -> dict[str, Any]:
        """LiteLLM kwargs carrying the provider key + base (never logged).

        Defaults to the process ``OPENROUTER_API_KEY`` and the provider's native
        route (no ``api_base``). A per-call ``api_key`` / ``api_base`` OVERRIDES
        those — this is how a per-tenant LLM provider routes a completion through
        its own base URL + decrypted key (PR 2a). Both are stateless per call: they
        are never stored on ``self``. ``None`` (the default) ⇒ behaviour is exactly
        as before.
        """
        creds: dict[str, Any] = {
            "api_key": api_key if api_key is not None else self._settings.openrouter_api_key
        }
        if api_base is not None:
            creds["api_base"] = api_base
        return creds

    @staticmethod
    def _to_wire_messages(messages: Sequence[ChatMessage]) -> list[dict[str, Any]]:
        """Render domain messages as the role/content dicts LiteLLM expects.

        Plain messages render as ``{"role", "content"}``. An assistant turn that
        requested tools also carries an OpenAI-style ``tool_calls`` array; a tool
        turn carries the ``tool_call_id`` (and optional ``name``) tying the result
        back to its call. This is the only place the vendor wire shape is built.
        """
        wire: list[dict[str, Any]] = []
        for m in messages:
            entry: dict[str, Any] = {"role": m.role.value, "content": m.content}
            if m.tool_calls:
                entry["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": (
                                "{}" if tc.argument_error is not None else json.dumps(tc.arguments)
                            ),
                        },
                    }
                    for tc in m.tool_calls
                ]
            if m.tool_call_id is not None:
                entry["tool_call_id"] = m.tool_call_id
            if m.name is not None:
                entry["name"] = m.name
            wire.append(entry)
        return wire

    @staticmethod
    def _to_wire_tools(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
        """Render domain tool specs into the OpenAI/LiteLLM ``tools`` array."""
        return wire_tools(tools)

    async def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: str | None = None,
        api_key: str | None = None,
        api_base: str | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        """Return a single (non-streamed) completion for ``messages``.

        ``model`` defaults to ``Settings.llm_model`` when not passed (AC-1). The
        returned :class:`Completion` carries token usage for later cost &
        observability (AC-5). ``api_key`` / ``api_base`` OVERRIDE the process
        defaults when given — the seam a per-tenant LLM provider routes through
        (PR 2a); ``None`` ⇒ the default credentials, unchanged. ``max_tokens``
        bounds the generation when the caller knows the shape of the answer it
        wants (e.g. the short search direct answer, #395); ``None`` ⇒ unbounded,
        unchanged.
        """
        model_id = model or self._settings.llm_model
        managed, credentials, wire_model = await self._resolve_chat_dispatch(
            model_id,
            "chat",
            api_key=api_key,
            api_base=api_base,
            messages=messages,
        )
        install_provider_session()  # #854: pooled, loop-scoped keep-alive

        # The LLM span (ADR-0027) is handed domain messages and non-secret
        # parameters only — never ``_credentials``.
        call = LlmCall(
            method="chat",
            model=model_id,
            messages=messages,
            invocation_parameters={"max_tokens": max_tokens, "stream": False},
        )
        try:
            wire_messages = self._to_wire_messages(messages)
            response = await provider_await(
                provider_completion(
                    managed,
                    model=wire_model,
                    messages=wire_messages,
                    stream=False,
                    num_retries=0,
                    logger_fn=_provider_call_event,
                    **_accounting_options(model_id, api_base),
                    timeout=self._settings.llm_timeout_seconds,
                    **({"max_tokens": max_tokens} if max_tokens is not None else {}),
                    **credentials,
                ),
                managed=managed is not None,
            )
            mark_dispatched()
        except Exception as exc:  # noqa: BLE001 — mapped to a typed AppError
            mapped = _map_vendor_error(exc, managed)
            call.fail(mapped)
            raise mapped from None
        except BaseException as exc:  # cancellation: recorded on the span, re-raised
            call.fail(exc)
            raise

        try:
            choice = response.choices[0]
            # #573: provider output is untrusted — inline reasoning blocks and
            # chat-template tokens never leave the gateway (a separate vendor
            # reasoning field is already dropped by reading only ``content``).
            # The span records only the guarded text (ADR-0027).
            guard = ReasoningGuard()
            content = guard.feed(choice.message.content or "") + guard.flush()
            if guard.blocked:
                log.info("llm.reasoning_blocked", blocks=guard.blocked_blocks)
            completion = Completion(
                content=content,
                model=model_id,
                finish_reason=getattr(choice, "finish_reason", None),
                usage=_extract_usage(response),
                content_filtered=guard.blocked,
            )
            call.succeed(
                content=completion.content,
                finish_reason=completion.finish_reason,
                usage=completion.usage,
            )
        except BaseException as exc:
            call.fail(exc)
            raise
        return completion

    async def stream(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: str | None = None,
        api_key: str | None = None,
        api_base: str | None = None,
    ) -> AsyncIterator[CompletionChunk]:
        """Yield incremental completion chunks for ``messages`` (AC-2).

        This is an async generator. Breaking out of the consumer loop (or the
        consumer being cancelled) closes the underlying provider stream in the
        ``finally`` block, so generation stops cleanly and no task or HTTP
        connection is leaked. ``api_key`` / ``api_base`` OVERRIDE the process
        defaults when given (a per-tenant provider route, PR 2a); ``None`` ⇒ the
        default credentials, unchanged.
        """
        model_id = model or self._settings.llm_model
        managed, credentials, wire_model = await self._resolve_chat_dispatch(
            model_id,
            "stream",
            api_key=api_key,
            api_base=api_base,
            messages=messages,
        )
        install_provider_session()  # #854: pooled, loop-scoped keep-alive

        call = LlmCall(
            method="stream",
            model=model_id,
            messages=messages,
            invocation_parameters={"stream": True},
        )
        try:
            wire_messages = self._to_wire_messages(messages)
            response = await provider_await(
                provider_completion(
                    managed,
                    model=wire_model,
                    messages=wire_messages,
                    stream=True,
                    num_retries=0,
                    logger_fn=_provider_call_event,
                    **_accounting_options(model_id, api_base, streaming=True),
                    **(
                        {"stream_options": {"include_usage": True}}
                        if managed is not None and managed.stream_usage_flag
                        else {}
                    ),
                    timeout=self._settings.llm_timeout_seconds,
                    **credentials,
                ),
                managed=managed is not None,
            )
            if managed is None or (managed.vertex is None and managed.direct is None):
                mark_dispatched()
        except Exception as exc:  # noqa: BLE001 — mapped to a typed AppError
            mapped = _map_vendor_error(exc, managed)
            call.fail(mapped)
            raise mapped from None
        except BaseException as exc:  # cancellation: recorded on the span, re-raised
            call.fail(exc)
            raise

        index = 0
        parts: list[str] = []
        # #573: strip inline reasoning BEFORE publishing, statefully across
        # chunks, so what streams is exactly what callers may persist — and the
        # only content the span may record (ADR-0027).
        guard = ReasoningGuard()
        try:
            async for part in provider_stream(response, managed=managed is not None):
                if getattr(part, "usage", None) is not None:
                    yield CompletionChunk(
                        delta="", index=index, usage=_extract_usage(part, response)
                    )
                    index += 1
                if not part.choices:
                    continue
                delta = part.choices[0].delta
                content = getattr(delta, "content", None)
                if content:
                    call.first_chunk()
                    safe = guard.feed(content)
                    if safe:
                        if call.records_content:
                            parts.append(safe)
                        yield CompletionChunk(delta=safe, index=index)
                        index += 1
            flushed = guard.flush()
            if flushed:
                if call.records_content:
                    parts.append(flushed)
                yield CompletionChunk(delta=flushed, index=index)
                index += 1
            if guard.blocked:
                log.info("llm.reasoning_blocked", blocks=guard.blocked_blocks)
        except GeneratorExit:
            call.abandon()
            raise
        except Exception as exc:  # noqa: BLE001 — mid-stream provider fault
            mapped = exc if isinstance(exc, AppError) else _map_vendor_error(exc, managed)
            call.fail(mapped)
            if mapped is exc:
                raise
            raise mapped from None
        except BaseException as exc:
            call.fail(exc)
            raise
        finally:
            # Cancellable: close the provider stream on break / cancel / error so
            # the upstream HTTP connection is released and no task lingers.
            await provider_await(_aclose(response), managed=managed is not None)
        call.succeed(content="".join(parts))

    @overload
    def stream_tools(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolSpec],
        model: str | None = None,
        tool_choice: str | None = None,
        api_key: str | None = None,
        api_base: str | None = None,
        tenant_id: UUID | None = None,
        user_id: UUID | None = None,
        session_id: UUID | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[StreamEvent]: ...

    @overload
    def stream_tools(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolSpec],
        model: str | None = None,
        tool_choice: str | None = None,
        api_key: str | None = None,
        api_base: str | None = None,
        tenant_id: UUID | None = None,
        user_id: UUID | None = None,
        session_id: UUID | None = None,
        max_tokens: int | None = None,
        closure: StreamClosure | None = None,
    ) -> AsyncIterator[StreamEvent]: ...

    async def stream_tools(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolSpec],
        model: str | None = None,
        tool_choice: str | None = None,
        api_key: str | None = None,
        api_base: str | None = None,
        tenant_id: UUID | None = None,
        user_id: UUID | None = None,
        session_id: UUID | None = None,
        max_tokens: int | None = None,
        closure: StreamClosure | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Stream one tool-aware completion turn, yielding :class:`StreamEvent`s.

        The tool-calling counterpart of :meth:`stream` (CC-6 #24). Sends
        ``messages`` with the ``tools`` the model may call; yields incremental
        ``text`` events as the answer streams, accumulates any tool-call deltas
        (providers stream them argument-fragment by fragment), and emits a final
        event carrying ``tool_calls`` (when the model chose to call tools) plus
        the ``finish_reason`` and ``usage``. The caller (the agentic loop) runs
        the requested tools, appends their results, and calls ``stream_tools``
        again for the next turn — so multi-step tool use is a loop over single
        turns, each fully streamed.

        ``tool_choice`` is the standard OpenAI/LiteLLM control (``"auto"`` |
        ``"none"`` | ``"required"``); it is only sent when given. The chat runtime
        passes ``"none"`` to force a final tool-free synthesis once its tool-turn
        budget is spent (issue #148), so the model answers from the gathered tool
        context instead of calling yet another tool.

        ``max_tokens`` bounds the generation length when set (#488): the chat
        runtime caps the answer/synthesis turn so answer length — and the tail of
        the streaming wait — stays bounded. ``None`` ⇒ unbounded (the exact
        pre-#488 wire), so a caller that does not set it is unaffected.

        Like :meth:`stream`, this is a cancellable async generator: breaking out
        of the consumer closes the provider stream in the ``finally`` block.
        ``api_key`` / ``api_base`` OVERRIDE the process defaults when given (a
        per-tenant provider route, PR 2a); ``None`` ⇒ the default credentials,
        unchanged.

        ``closure`` optionally records successful upstream cleanup for protocol
        qualification. A missing/failed hook stays false; ordinary callers keep
        the existing best-effort cleanup and error behaviour.
        """
        model_id = model or self._settings.llm_model
        managed, credentials, wire_model = await self._resolve_chat_dispatch(
            model_id,
            "stream",
            api_key=api_key,
            api_base=api_base,
            messages=messages,
            tools=tool_choice != "none" and (bool(tools) or tool_choice is not None),
        )
        install_provider_session()  # #854: pooled, loop-scoped keep-alive

        # ``tool_choice`` is optional: only send it when set so the default turn
        # (auto tool selection) keeps the exact wire shape it has today.
        extra: dict[str, Any] = _accounting_options(model_id, api_base)
        managed_tool_free = managed is not None and tool_choice == "none"
        if tool_choice is not None and not managed_tool_free:
            extra["tool_choice"] = tool_choice
        # Output cap (#488): only sent when set, so the default (unbounded) turn
        # keeps its exact pre-#488 wire. Distinct key from tool_choice/extra_body,
        # so it never collides with the spreads below.
        if max_tokens is not None:
            extra["max_tokens"] = max_tokens
        # Cache payloads are gateway-owned (ADR-0016/#763): per-user partition
        # on OpenAI, per-conversation transport affinity on every OpenRouter
        # family, and unchanged Anthropic breakpoints. Never send raw domain ids.
        # Missing domain identity fails closed for BOTH hints and breakpoints.
        scoped = (
            self._settings.chat_prompt_cache_enabled
            and isinstance(tenant_id, UUID)
            and isinstance(user_id, UUID)
            and isinstance(session_id, UUID)
            and _openrouter_model(model_id, api_base) is not None
        )
        family = _cache_family(model_id, api_base) if scoped else None
        if scoped:
            assert tenant_id is not None and user_id is not None and session_id is not None
            partition, sticky = cache_scopes(
                self._settings.chat_prompt_cache_scope_secret, tenant_id, user_id, session_id
            )
            hints = {"session_id": sticky}
            if family == "openai":
                hints["prompt_cache_key"] = partition
            extra.setdefault("extra_body", {}).update(hints)
        name_map = ToolNameMap(
            [t.name for t in tools]
            + [call.name for message in messages for call in message.tool_calls]
            + [message.name for message in messages if message.name is not None]
        )
        provider_messages = [
            replace(
                message,
                tool_calls=tuple(
                    replace(call, name=name_map.to_wire(call.name)) for call in message.tool_calls
                ),
                name=name_map.to_wire(message.name) if message.name is not None else None,
            )
            for message in messages
        ]
        provider_tools = [replace(tool, name=name_map.to_wire(tool.name)) for tool in tools]
        # Domain names and messages on the span (ADR-0027): what the runtime
        # sent, not the wire aliases; the cache hints in ``extra_body`` are
        # derived from domain ids and stay off the span with the credentials.
        call = LlmCall(
            method="stream_tools",
            model=model_id,
            messages=messages,
            tools=tools,
            invocation_parameters={
                "stream": True,
                "tool_choice": tool_choice,
                "max_tokens": max_tokens,
                "prompt_cache_scoped": scoped,
            },
        )
        try:
            wire_messages = _apply_cache_directives(
                self._to_wire_messages(provider_messages), family
            )
            wire_tool_specs = self._to_wire_tools(provider_tools)
            response = await provider_await(
                provider_completion(
                    managed,
                    model=wire_model,
                    messages=wire_messages,
                    **(
                        {"tools": wire_tool_specs}
                        if managed is None or (wire_tool_specs and not managed_tool_free)
                        else {}
                    ),
                    stream=True,
                    num_retries=0,
                    logger_fn=_provider_call_event,
                    **(
                        {"stream_options": {"include_usage": True}}
                        if managed is None or managed.stream_usage_flag
                        else {}
                    ),
                    timeout=self._settings.llm_timeout_seconds,
                    **extra,
                    **credentials,
                ),
                managed=managed is not None,
            )
            if managed is None or (managed.vertex is None and managed.direct is None):
                mark_dispatched()
        except Exception as exc:  # noqa: BLE001 — mapped to a typed AppError
            mapped = _map_vendor_error(exc, managed)
            call.fail(mapped)
            raise mapped from None
        except BaseException as exc:  # cancellation: recorded on the span, re-raised
            call.fail(exc)
            raise

        # Tool-call fragments arrive across many chunks keyed by ``index``; we
        # accumulate name + the arguments string per index and parse once at end.
        tool_acc: dict[int, _ToolCallAccumulator] = {}
        # #573: reasoning guard for this turn's text (see ``stream``).
        guard = ReasoningGuard()
        tool_call_signalled = False
        finish_reason: str | None = None
        usage: TokenUsage | None = None
        text_parts: list[str] = []
        try:
            async for part in provider_stream(response, managed=managed is not None):
                usage = _extract_usage(part, response) if getattr(part, "usage", None) else usage
                choices = getattr(part, "choices", None)
                if not choices:
                    continue
                choice = choices[0]
                delta = choice.delta
                content = getattr(delta, "content", None)
                if content:
                    call.first_chunk()
                    safe = guard.feed(content)
                    if safe:
                        if call.records_content:
                            text_parts.append(safe)
                        yield StreamEvent(text=safe)
                fragments = getattr(delta, "tool_calls", None) or []
                if fragments:
                    call.first_chunk()
                if fragments and not tool_call_signalled:
                    # The ADR-0016 §6 classification point (#414): the FIRST
                    # tool-call fragment proves the turn tool-calling. One
                    # provider-neutral signal, before accumulation continues —
                    # the runtime flushes buffered narration and closes the
                    # retry window HERE, not at stream end.
                    tool_call_signalled = True
                    yield StreamEvent(tool_call_started=True)
                for frag in fragments:
                    _accumulate_tool_call(tool_acc, frag)
                fr = getattr(choice, "finish_reason", None)
                if fr:
                    finish_reason = fr
            if (
                managed is not None
                and managed.direct is not None
                and bool(tool_acc) != (finish_reason == "tool_calls")
            ):
                raise LlmProviderError("Incomplete direct tool response.", retryable=False)
            # A length continuation starts a fresh guard. Never let it resume hidden
            # reasoning or a withheld marker/sentinel prefix from this completion.
            # Keep the safe partial answer and suppress continuation instead of flushing.
            if finish_reason == "length" and not guard.continuation_safe:
                finish_reason = "stop"
                flushed = ""
                log.info("llm.unsafe_continuation_blocked")
            else:
                flushed = guard.flush()
            if flushed:
                if call.records_content:
                    text_parts.append(flushed)
                yield StreamEvent(text=flushed)
            if guard.blocked:
                log.info("llm.reasoning_blocked", blocks=guard.blocked_blocks)
        except GeneratorExit:
            call.abandon()
            raise
        except Exception as exc:  # noqa: BLE001 — mid-stream provider fault
            mapped = exc if isinstance(exc, AppError) else _map_vendor_error(exc, managed)
            call.fail(mapped)
            if mapped is exc:
                raise
            raise mapped from None
        except BaseException as exc:
            call.fail(exc)
            raise
        finally:
            closed = await provider_await(_aclose(response), managed=managed is not None)
            if closure is not None:
                closure.closed = closed

        try:
            built_calls = _ToolCallAccumulator.build_turn(
                [acc for _, acc in sorted(tool_acc.items())], messages
            )
            tool_calls = tuple(
                replace(built, name=name_map.from_wire(built.name)) for built in built_calls
            )
        except BaseException as exc:
            call.fail(exc)
            raise
        final_reason = finish_reason or ("tool_calls" if tool_calls else "stop")
        call.succeed(
            content="".join(text_parts),
            tool_calls=tool_calls,
            finish_reason=final_reason,
            usage=usage,
        )
        yield StreamEvent(tool_calls=tool_calls, finish_reason=final_reason, usage=usage)

    async def embed(
        self,
        inputs: Sequence[str],
        *,
        model: str | None = None,
        api_key: str | None = None,
        api_base: str | None = None,
        cache_namespace: str | None = None,
    ) -> list[Embedding]:
        """Return one :class:`Embedding` per input string (AC-3).

        Inputs are sent in a single batched call; results preserve input order.
        ``model`` defaults to ``Settings.llm_embedding_model``. ``api_key`` /
        ``api_base`` OVERRIDE the process defaults when given (accepted for
        symmetry with the chat methods so a future embedding-routing PR reuses this
        seam; ``None`` ⇒ the configured embedding endpoint, unchanged).
        """
        with observe_embedding(
            model=model or self._settings.llm_embedding_model, inputs=inputs
        ) as span:
            return await self._embed(
                inputs,
                model=model,
                api_key=api_key,
                api_base=api_base,
                cache_namespace=cache_namespace,
                span=span,
            )

    async def _embed(
        self,
        inputs: Sequence[str],
        *,
        model: str | None,
        api_key: str | None,
        api_base: str | None,
        cache_namespace: str | None,
        span: EmbeddingSpan,
    ) -> list[Embedding]:
        model_id = model or self._settings.llm_embedding_model
        local = resolve_local_provider_route(
            model_id,
            self._settings,
            api_key=api_key,
            api_base=api_base,
            capability="embedding",
        )
        # OpenRouter embeddings ride its OpenAI-compatible endpoint (#32): send
        # api_base when configured. Chat does not — it uses the native route. A
        # per-call ``api_base`` overrides the configured embedding base.
        effective_api_base = (
            local.api_base
            if local is not None
            else (api_base if api_base is not None else self._settings.llm_embedding_api_base)
        )
        assert_air_gapped_egress_allowed(
            self._settings, model_id=model_id, api_base=effective_api_base
        )
        if local is not None:
            managed = None
            wire_model = local.wire_model
        else:
            managed = await self._managed_request(
                model_id, "embedding", api_key=api_key, api_base=api_base
            )
            wire_model = managed.model if managed else model_id
        install_provider_session()  # #854: pooled, loop-scoped keep-alive

        # #395: serve a repeated single-text query from the process-local cache —
        # OPT-IN only (the caller passes its namespace; retrieval passes the
        # tenant id). No namespace, no caching: ingestion batches — even a
        # singleton final batch — always go to the provider, and entries are
        # never shared across namespaces. Credential overrides also bypass.
        cacheable = (
            managed is None
            and cache_namespace is not None
            and len(inputs) == 1
            and api_key is None
            and api_base is None
        )
        cache_key: _EmbedCacheKey | None = None
        if cacheable:
            digest = hashlib.sha256(inputs[0].encode("utf-8")).hexdigest()
            cache_key = (
                cache_namespace or "",
                model_id,
                effective_api_base or "",
                self._settings.llm_embedding_dimensions,
                digest,
            )
            cached = _embed_cache_get(
                cache_key, ttl_seconds=self._settings.llm_embed_cache_ttl_seconds
            )
            if cached is not None:
                [normalized] = _validate_embedding_vectors(
                    [cached],
                    expected_count=1,
                    expected_dimensions=self._settings.llm_embedding_dimensions,
                    model=model_id,
                )
                # Copy on the way out so a caller mutating its vector cannot
                # poison the cache.
                span.cache_hit()
                return [Embedding(vector=normalized, model=model_id)]

        try:
            from app.llm.embedding_clients import embedding_client

            if managed is None:
                credentials = (
                    {"api_key": local.api_key, "api_base": local.api_base}
                    if local is not None
                    else self._credentials(api_key=api_key, api_base=effective_api_base or None)
                )
                client = embedding_client(
                    model=wire_model,
                    api_key=credentials["api_key"],
                    api_base=credentials.get("api_base"),
                    timeout=self._settings.llm_timeout_seconds,
                )
                if client is not None:
                    credentials["client"] = client
                # Existing OpenRouter embeddings pin floats (#430).
                credentials["encoding_format"] = "float"
                credentials.update(_accounting_options(model_id, effective_api_base))
            else:
                credentials = {**managed.options, "max_retries": 0}
            response = await provider_await(
                provider_embedding(
                    managed,
                    model=managed.model if managed else wire_model,
                    input=list(inputs),
                    logger_fn=_provider_call_event,
                    timeout=self._settings.llm_timeout_seconds,
                    **credentials,
                ),
                managed=managed is not None,
            )
            mark_dispatched()
        except Exception as exc:  # noqa: BLE001 — mapped to a typed AppError
            raise _map_vendor_error(exc, managed) from None

        vectors = _ordered_embedding_vectors(
            getattr(response, "data", None),
            expected_count=len(inputs),
            expected_dimensions=self._settings.llm_embedding_dimensions,
            model=model_id,
        )
        embeddings = [
            Embedding(
                vector=vector, model=model_id, usage=_extract_usage(response) if i == 0 else None
            )
            for i, vector in enumerate(vectors)
        ]
        if cache_key is not None and len(embeddings) == 1:
            _embed_cache_put(
                cache_key,
                embeddings[0].vector,
                max_entries=self._settings.llm_embed_cache_max_entries,
            )
        span.succeed(_extract_usage(response))
        return embeddings

    async def transcribe(
        self,
        audio_path: Path,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> Transcription:
        """Transcribe one bounded audio chunk through ADR-0023's STT seam.

        Unlike chat/embeddings, OpenRouter STT cannot currently preserve the
        required diarization fields through the pinned LiteLLM version.  The
        narrow direct adapter remains encapsulated in ``app.llm`` and this
        provider-neutral method is the only surface ingestion consumes.
        """
        from app.llm.openrouter_stt import OpenRouterTranscriber

        assert_air_gapped_egress_allowed(
            self._settings,
            model_id=self._settings.transcription_model,
            api_base=self._settings.transcription_base_url,
        )
        adapter = OpenRouterTranscriber(
            api_key=self._settings.openrouter_api_key,
            base_url=self._settings.transcription_base_url,
            model=self._settings.transcription_model,
            timeout_seconds=self._settings.transcription_timeout_seconds,
            provider_options=dict(self._settings.transcription_provider_options_json),
            require_diarization=self._settings.transcription_require_diarization,
            http_client=http_client,
        )
        return await adapter.transcribe(audio_path)


MAX_TOOL_ARGUMENT_CHARACTERS = 20_000
MAX_TOOL_ARGUMENT_DEPTH = 64
# Every advertised wire name fits ``tool_names._SAFE_NAME`` (64 characters), so a
# longer provider name can never select a real tool (#849).
MAX_TOOL_NAME_CHARACTERS = 64
# Replaces a provider tool name that cannot be dispatched, audited or stored
# (#849). The runner refuses it through the ordinary unknown-tool path.
INVALID_TOOL_NAME = "invalid_tool_name"


def _storable_text(value: str) -> bool:
    """Whether PostgreSQL text/JSONB can hold ``value`` (no NUL, no lone surrogate)."""
    if "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class _ToolCallAccumulator:
    """Accumulates a streamed tool call's fragments into one :class:`ToolCall`.

    Providers stream a tool call across chunks: the ``id`` + ``name`` arrive once
    (usually the first fragment), the ``arguments`` JSON string arrives in pieces.
    Retention is bounded while streaming. Decode failures remain explicit domain
    refusals; only an empty argument string is a valid no-argument request. A
    name or ID PostgreSQL cannot store never leaves the gateway (#849).
    """

    def __init__(self) -> None:
        self.id: str = ""
        self.name: str = ""
        self._args = ""
        self._argument_error: str | None = None

    def feed(self, *, call_id: str | None, name: str | None, arguments: str | None) -> None:
        if isinstance(call_id, str) and call_id.strip() and _storable_text(call_id):
            self.id = call_id
        if name:
            self.name = name
        if arguments is not None and self._argument_error is None:
            if not isinstance(arguments, str):
                self._argument_error = "invalid_json"
            elif len(self._args) + len(arguments) > MAX_TOOL_ARGUMENT_CHARACTERS:
                self._argument_error = "too_long"
            else:
                self._args += arguments
            if self._argument_error is not None:
                self._args = ""

    def build(self) -> ToolCall:
        error = self._argument_error
        parsed: dict[str, Any] = {}
        try:
            if error is None:
                self._args.encode("utf-8")
                decoded = json.loads(
                    self._args.strip() or "{}", parse_constant=self._reject_constant
                )
                if not isinstance(decoded, dict):
                    raise ValueError("non_object")
                pending: list[tuple[Any, int]] = [(decoded, 1)]
                while pending:
                    value, depth = pending.pop()
                    if isinstance(value, str) and "\x00" in value:
                        raise ValueError("invalid_text")
                    if isinstance(value, dict | list) and depth > MAX_TOOL_ARGUMENT_DEPTH:
                        raise ValueError("too_deep")
                    if isinstance(value, dict):
                        pending.extend((key, depth + 1) for key in value)
                        pending.extend((child, depth + 1) for child in value.values())
                    elif isinstance(value, list):
                        pending.extend((child, depth + 1) for child in value)
                # Also catches exponent overflow and escaped lone surrogates.
                json.dumps(decoded, ensure_ascii=False, allow_nan=False).encode("utf-8")
                parsed = decoded
        except (ValueError, TypeError, RecursionError):
            error = "invalid_json_object"
        name = self.name
        if not (
            isinstance(name, str)
            and name.strip()
            and len(name) <= MAX_TOOL_NAME_CHARACTERS
            and _storable_text(name)
        ):
            # A blank name fails the audit envelope; a long or NUL/surrogate one
            # fails the tool_invocations/audit_events writes. Either would end the
            # whole answer instead of giving the model a typed refusal.
            name = INVALID_TOOL_NAME
        return ToolCall(id=self.id, name=name, arguments=parsed, argument_error=error)

    @staticmethod
    def _reject_constant(_value: str) -> Any:
        raise ValueError("non_finite_number")

    @staticmethod
    def build_turn(
        accumulators: Sequence[_ToolCallAccumulator], messages: Sequence[ChatMessage]
    ) -> tuple[ToolCall, ...]:
        """Preserve real IDs and allocate deterministic replacements before dispatch."""
        calls = [acc.build() for acc in accumulators]
        used = {call.id for message in messages for call in message.tool_calls}
        used.update(message.tool_call_id for message in messages if message.tool_call_id)
        from app.llm.tool_ids import turn_ids

        ids = turn_ids(len(messages), used, [(call.id, call.name) for call in calls])
        return tuple(replace(call, id=key) for call, key in zip(calls, ids, strict=True))


def _accumulate_tool_call(acc: dict[int, _ToolCallAccumulator], frag: Any) -> None:
    """Fold one streamed tool-call fragment into the per-index accumulator."""
    index = int(getattr(frag, "index", 0) or 0)
    fn = getattr(frag, "function", None)
    acc.setdefault(index, _ToolCallAccumulator()).feed(
        call_id=getattr(frag, "id", None),
        name=getattr(fn, "name", None) if fn is not None else None,
        arguments=getattr(fn, "arguments", None) if fn is not None else None,
    )


def _as_count(value: Any) -> int:
    """Coerce a provider-reported token count to a safe non-negative int.

    Vendor usage objects are untrusted shapes (#419 review): a stray string,
    ``True``/``False`` (bools ARE ints in Python — a classic trap), a float,
    ``None``, or a negative must never crash extraction, inflate a count, or
    reach the ``done`` envelope (whose contract pins ``minimum: 0``). Booleans
    and unparseable values are 0; everything else clamps non-negative — so the
    emitted usage and the persisted row can never disagree about sign.
    """
    if value is None or isinstance(value, bool):
        return 0
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, count)


def _details_count(details: Any, key: str) -> int:
    """Read one count off ``prompt_tokens_details``, object- or dict-shaped.

    LiteLLM normally surfaces a ``PromptTokensDetailsWrapper``, but some paths
    hand back the raw mapping; ``getattr`` alone would silently miss the dict
    shape. Absent details and malformed values degrade to ``0`` via
    :func:`_as_count`, like every other usage field.
    """
    if details is None:
        return 0
    if isinstance(details, dict):
        return _as_count(details.get(key, 0))
    return _as_count(getattr(details, key, 0))


def _accounting_options(
    model: str, api_base: str | None, *, streaming: bool = False
) -> dict[str, Any]:
    if _openrouter_model(model, api_base) is None:
        return {}
    options: dict[str, Any] = {"extra_body": {"usage": {"include": True}}}
    if streaming:
        options["stream_options"] = {"include_usage": True}
    return options


def _billed_cost(value: object) -> Decimal | None:
    """Validate a provider number without accepting strings or local estimates."""
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return None
    try:
        cost = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not cost.is_finite() or cost < 0 or cost > 1000:
        return None
    if cost == 0:
        return Decimal(0)
    return cost if cost >= Decimal("1e-30") else None


_MISSING_COST = object()


def _reported_cost(usage: Any) -> object:
    if isinstance(usage, Mapping):
        return usage.get("cost", _MISSING_COST)
    value = getattr(usage, "cost", _MISSING_COST)
    if value is _MISSING_COST:
        extra = getattr(usage, "model_extra", None)
        if isinstance(extra, Mapping):
            return extra.get("cost", _MISSING_COST)
    return value


def _extract_usage(response: Any, stream: Any = None) -> TokenUsage:
    """Pull token usage off a LiteLLM response, defensively.

    Some providers omit ``usage`` entirely; in that case return a zeroed
    :class:`TokenUsage`. ``total_tokens`` falls back to the sum when absent.
    Every field passes through :func:`_as_count`, so malformed vendor values
    (strings, bools, negatives) degrade to ``0`` rather than raising or
    breaking the envelope's non-negative contract.

    Cache accounting (#409, ADR-0016 §2.6) is read from BOTH normalized shapes —
    OpenAI-style ``prompt_tokens_details.cached_tokens`` /
    ``prompt_tokens_details.cache_write_tokens`` (the shape OpenRouter's
    Anthropic route reports, #759) and Anthropic-native
    ``cache_read_input_tokens`` / ``cache_creation_input_tokens`` — whichever
    the provider populated (LiteLLM passes each through as-is). A zero/absent
    details field falls back to the Anthropic-native counterpart; the two
    shapes are never summed, so a provider populating both cannot
    double-count. Absent/None fields stay ``0``: a provider with no cache
    detail never breaks extraction.
    """
    usage = getattr(response, "usage", None)
    if usage is None:
        return TokenUsage()
    cost = _reported_cost(usage)
    # LiteLLM 1.55.9 synthesizes the final usage with token fields only. Its
    # original chunks retain provider extras; never read response_cost, which
    # is a local estimate. A present but invalid cost must stay unpriced.
    if cost is _MISSING_COST:
        chunks = getattr(stream, "chunks", None)
        if isinstance(chunks, list):
            for chunk in reversed(chunks):
                cost = _reported_cost(getattr(chunk, "usage", None))
                if cost is not _MISSING_COST:
                    break
    prompt = _as_count(getattr(usage, "prompt_tokens", 0))
    completion = _as_count(getattr(usage, "completion_tokens", 0))
    total = _as_count(getattr(usage, "total_tokens", 0)) or (prompt + completion)
    details = getattr(usage, "prompt_tokens_details", None)
    cached = _details_count(details, "cached_tokens")
    if not cached:
        cached = _as_count(getattr(usage, "cache_read_input_tokens", 0))
    cache_write = _details_count(details, "cache_write_tokens")
    if not cache_write:
        cache_write = _as_count(getattr(usage, "cache_creation_input_tokens", 0))
    return TokenUsage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        cached_prompt_tokens=cached,
        cache_write_tokens=cache_write,
        cost_usd=_billed_cost(cost),
    )


async def _aclose(stream: Any) -> bool:
    """Close a LiteLLM async stream if it exposes a close hook.

    LiteLLM's streaming wrapper may expose ``aclose`` (async) or ``close``
    (sync); either releases the upstream connection. Best-effort: a missing or
    failing close must not mask the original control flow. Return true only
    after a supported hook succeeds, for callers requesting closure evidence.
    """
    aclose: Any = getattr(stream, "aclose", None)
    if callable(aclose):
        try:
            result: Awaitable[Any] | None = aclose()
            if result is not None:
                await result
        except Exception:  # noqa: BLE001 — teardown is best-effort
            return False
        return True
    close: Any = getattr(stream, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001 — teardown is best-effort
            return False
        return True
    return False


async def aclose_litellm_clients() -> None:
    """Close LiteLLM's process-global async HTTP clients (#94).

    LiteLLM keeps reusable ``httpx.AsyncClient`` connections alive between calls:
    a ``module_level_aclient`` handler plus a per-model cache
    (``in_memory_llm_clients_cache``). A real call (the key-gated live smoke)
    opens sockets on those clients that are otherwise only released on late GC —
    which, under ``filterwarnings = error``, surfaces as a
    ``ResourceWarning: unclosed socket`` mis-attributed to whatever test runs
    next (see issue #94). Closing them here releases every upstream socket
    deterministically.

    Legacy isolated-test cleanup only: production task/app teardown uses
    ``aclose_embedding_clients`` instead, which closes only the owning loop and
    never mutates LiteLLM's process-global cache. This compatibility helper also
    retires the current loop's gateway-owned clients before its legacy cleanup.

    Confined to ``app/llm/`` because it is the only importer of LiteLLM
    (ADR-0004). Best-effort and idempotent: a missing attribute or a failing
    close is swallowed so teardown never masks the test's own result. Safe to
    call even when no live call was made (closing an unused client is a no-op).
    """
    from app.llm.embedding_clients import aclose_embedding_clients

    await aclose_embedding_clients()
    import litellm  # lazy: keep the litellm import inside app/llm/

    async def _close_handler(handler: Any) -> None:
        """Close one client/handler via whatever async-close hook it exposes."""
        for attr in ("close", "aclose"):
            hook: Any = getattr(handler, attr, None)
            if callable(hook):
                try:
                    result = hook()
                    if result is not None:
                        await result
                except Exception:  # noqa: BLE001 — teardown is best-effort
                    pass
                return
        # Some handlers wrap the httpx client on a ``.client`` attribute.
        inner: Any = getattr(handler, "client", None)
        inner_aclose: Any = getattr(inner, "aclose", None) if inner is not None else None
        if callable(inner_aclose):
            try:
                await inner_aclose()
            except Exception:  # noqa: BLE001 — teardown is best-effort
                pass

    # The module-level shared async handler.
    handler = getattr(litellm, "module_level_aclient", None)
    if handler is not None:
        await _close_handler(handler)

    # The per-model client cache: close each cached handler, then clear it so a
    # later call rebuilds fresh clients rather than reusing closed ones.
    cache = getattr(litellm, "in_memory_llm_clients_cache", None)
    cache_dict: Any = getattr(cache, "cache_dict", None) if cache is not None else None
    if isinstance(cache_dict, dict):
        for cached in list(cache_dict.values()):
            await _close_handler(cached)
        try:
            cache_dict.clear()
        except Exception:  # noqa: BLE001 — teardown is best-effort
            pass
