"""First-class local/air-gapped LLM & embedding provider presets (issue #1134).

Encapsulates Ollama and vLLM OpenAI-compatible provider presets and the
fail-closed ``air_gapped_mode`` egress guard inside ``app/llm/`` (ADR-0004).

* **Provider presets** (:data:`LOCAL_PROVIDER_PRESETS`): first-class ``ollama``
  and ``vllm`` profiles targeting their standard OpenAI-compatible ``/v1``
  endpoints, with explicit default embedding dimensions so operators know the
  vector width contract upfront (#840).
* **Air-gapped mode** (:func:`assert_air_gapped_egress_allowed`): when
  ``Settings.air_gapped_mode`` is ``True``, any attempt to dispatch a model or
  embedding call to an external SaaS provider (OpenRouter, OpenAI, Anthropic,
  Google, Bedrock, Azure, Vertex, or any non-local/non-private host) fails
  closed with a typed :class:`~app.core.errors.DependencyError`
  (``code="air_gapped_egress_blocked"``) before any network call is attempted.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal
from urllib.parse import urlsplit

from app.core.config import Settings
from app.core.errors import DependencyError, ValidationError
from app.core.logging import get_logger

log = get_logger(__name__)

LocalProviderName = Literal["ollama", "vllm"]

_DEFAULT_OPENROUTER_EMBEDDING_BASE = "https://openrouter.ai/api/v1"
_EXTERNAL_CLOUD_PREFIXES: tuple[str, ...] = (
    "openrouter/",
    "direct/",
    "bedrock/",
    "azure/",
    "vertex_ai/",
)
_BLOCKED_METADATA_HOSTS: frozenset[str] = frozenset(
    {"metadata.google.internal", "metadata.goog", "instance-data"}
)


@dataclass(frozen=True, slots=True)
class LocalProviderPreset:
    """Configuration preset for a self-hosted OpenAI-compatible model server."""

    name: LocalProviderName
    label: str
    default_api_base: str
    compose_api_base: str
    default_chat_model: str
    default_embedding_model: str
    default_embedding_dimensions: int
    requires_api_key: bool
    default_api_key_placeholder: str
    litellm_provider_prefix: str
    description: str


LOCAL_PROVIDER_PRESETS: Mapping[LocalProviderName, LocalProviderPreset] = MappingProxyType(
    {
        "ollama": LocalProviderPreset(
            name="ollama",
            label="Ollama (Local OpenAI-Compatible)",
            default_api_base="http://localhost:11434/v1",
            compose_api_base="http://ollama:11434/v1",
            default_chat_model="qwen2.5:7b-instruct",
            default_embedding_model="nomic-embed-text",
            default_embedding_dimensions=768,
            requires_api_key=False,
            default_api_key_placeholder="ollama",
            litellm_provider_prefix="openai/",
            description=(
                "Local Ollama server exposing OpenAI-compatible /v1 chat and "
                "embedding endpoints with zero external SaaS calls."
            ),
        ),
        "vllm": LocalProviderPreset(
            name="vllm",
            label="vLLM (Self-Hosted OpenAI-Compatible)",
            default_api_base="http://localhost:8000/v1",
            compose_api_base="http://vllm:8000/v1",
            default_chat_model="Qwen/Qwen2.5-7B-Instruct",
            default_embedding_model="BAAI/bge-m3",
            default_embedding_dimensions=1024,
            requires_api_key=False,
            default_api_key_placeholder="vllm-local",
            litellm_provider_prefix="openai/",
            description=(
                "Self-hosted vLLM OpenAI-compatible server for high-throughput "
                "GPU inference in private or air-gapped environments."
            ),
        ),
    }
)


@dataclass(frozen=True, slots=True)
class ResolvedLocalRoute:
    """Resolved local provider dispatch parameters for :class:`LLMGateway`."""

    provider: LocalProviderName
    model: str
    wire_model: str
    api_base: str
    api_key: str


def get_local_provider_preset(name: str) -> LocalProviderPreset:
    """Return the preset for ``ollama`` or ``vllm``; raise ``ValueError`` otherwise."""
    key = name.strip().lower()
    if key == "ollama":
        return LOCAL_PROVIDER_PRESETS["ollama"]
    if key == "vllm":
        return LOCAL_PROVIDER_PRESETS["vllm"]
    raise ValueError(f"Unknown local LLM provider preset {name!r}; expected one of: ollama, vllm")


def _unwrap_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_always_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Cloud metadata / link-local / unspecified / reserved / multicast are never allowed."""
    addr = _unwrap_ip(ip)
    if addr.is_loopback:
        return False
    return bool(addr.is_link_local or addr.is_unspecified or addr.is_reserved or addr.is_multicast)


def is_air_gapped_host_allowed(host: str, allowed_hosts: frozenset[str]) -> bool:
    """True iff ``host`` is a permitted local/private/air-gapped target.

    Public internet hosts and IPs return ``False`` (fail closed). Link-local /
    cloud metadata targets (``169.254.169.254``, ``fe80::/10``,
    ``metadata.google.internal``) also always return ``False``.
    """
    normalized = host.strip().lower().rstrip(".")
    if not normalized or normalized in _BLOCKED_METADATA_HOSTS:
        return False
    try:
        ip = _unwrap_ip(ipaddress.ip_address(normalized))
    except ValueError:
        normalized_allow = {item.strip().lower().rstrip(".") for item in allowed_hosts}
        if normalized in normalized_allow:
            return True
        return normalized.endswith((".local", ".internal", ".localhost"))
    if _is_always_blocked_ip(ip):
        return False
    return bool(ip.is_loopback or ip.is_private)


def assert_air_gapped_egress_allowed(
    settings: Settings,
    *,
    model_id: str | None = None,
    api_base: str | None = None,
) -> None:
    """Enforce ``AIR_GAPPED_MODE=true`` fail-closed before any outbound model call.

    Raises:
        DependencyError: ``code="air_gapped_egress_blocked"`` when air-gapped
            mode is enabled and the target resolves to an external SaaS model
            or non-local endpoint.
    """
    if not settings.air_gapped_mode:
        return

    raw_base = (api_base or "").strip()
    if not raw_base:
        log.warning(
            "llm.air_gapped_egress_blocked",
            reason="missing_local_api_base",
            model=model_id or "",
        )
        raise DependencyError(
            "Air-gapped mode blocks external model calls; configure a local "
            "Ollama or vLLM endpoint.",
            code="air_gapped_egress_blocked",
        )

    try:
        parts = urlsplit(raw_base)
        host = (parts.hostname or "").strip()
        port = parts.port
    except ValueError:
        host = ""
        port = None
        parts = urlsplit("")

    if (
        parts.scheme.lower() not in ("http", "https")
        or not host
        or port == 0
        or not is_air_gapped_host_allowed(host, settings.air_gapped_allowed_hosts)
    ):
        log.warning(
            "llm.air_gapped_egress_blocked",
            reason="external_host",
            host=host or "invalid",
            model=model_id or "",
        )
        raise DependencyError(
            "Air-gapped mode blocks non-local model endpoints.",
            code="air_gapped_egress_blocked",
        )


def resolve_local_provider_route(
    model_id: str,
    settings: Settings,
    *,
    api_key: str | None = None,
    api_base: str | None = None,
    capability: Literal["chat", "embedding"] = "chat",
) -> ResolvedLocalRoute | None:
    """Resolve an ``ollama/...``, ``vllm/...``, or configured local-provider route.

    Returns ``None`` when ``model_id`` targets an external/managed/direct route
    and no local provider prefix or deployment preset applies.
    """
    raw_model = model_id.strip()
    lowered = raw_model.lower()

    preset: LocalProviderPreset | None = None
    stripped_model = raw_model

    if lowered.startswith("ollama/"):
        preset = LOCAL_PROVIDER_PRESETS["ollama"]
        stripped_model = raw_model[len("ollama/") :].strip()
        if not stripped_model:
            raise ValidationError(
                "Local Ollama model id must include a model name after 'ollama/'.",
                code="llm_bad_request",
            )
    elif lowered.startswith("vllm/"):
        preset = LOCAL_PROVIDER_PRESETS["vllm"]
        stripped_model = raw_model[len("vllm/") :].strip()
        if not stripped_model:
            raise ValidationError(
                "Local vLLM model id must include a model name after 'vllm/'.",
                code="llm_bad_request",
            )
    elif settings.llm_local_provider != "none" and not lowered.startswith(_EXTERNAL_CLOUD_PREFIXES):
        preset = LOCAL_PROVIDER_PRESETS[settings.llm_local_provider]
        if lowered.startswith("openai/"):
            stripped_model = raw_model[len("openai/") :].strip()
            if not stripped_model:
                raise ValidationError(
                    "Local model id must include a model name after 'openai/'.",
                    code="llm_bad_request",
                )

    if preset is None:
        return None

    explicit_base = (api_base or "").strip()
    configured_local_base = settings.llm_local_api_base.strip()
    if explicit_base:
        resolved_base = explicit_base
    elif configured_local_base:
        resolved_base = configured_local_base
    elif (
        capability == "embedding"
        and settings.llm_embedding_api_base.strip()
        and settings.llm_embedding_api_base.strip().rstrip("/")
        != _DEFAULT_OPENROUTER_EMBEDDING_BASE
    ):
        resolved_base = settings.llm_embedding_api_base.strip()
    else:
        resolved_base = preset.default_api_base

    explicit_key = (api_key or "").strip()
    configured_local_key = settings.llm_local_api_key.get_secret_value().strip()
    resolved_key = explicit_key or configured_local_key or preset.default_api_key_placeholder

    return ResolvedLocalRoute(
        provider=preset.name,
        model=stripped_model,
        wire_model=f"{preset.litellm_provider_prefix}{stripped_model}",
        api_base=resolved_base,
        api_key=resolved_key,
    )


__all__ = [
    "LOCAL_PROVIDER_PRESETS",
    "LocalProviderName",
    "LocalProviderPreset",
    "ResolvedLocalRoute",
    "assert_air_gapped_egress_allowed",
    "get_local_provider_preset",
    "is_air_gapped_host_allowed",
    "resolve_local_provider_route",
]
