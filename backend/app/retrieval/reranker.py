"""Post-filter pluggable cross-encoder retrieval reranker (issue #1134).

Applied **strictly after** ``INV-2`` permission-filtered OpenSearch retrieval
and Postgres hydration inside :mod:`app.retrieval.service`:

* **Can ONLY reorder permitted candidates** — never widens, fabricates, or
  injects new chunk IDs. Out-of-range, negative, non-integer, or duplicate
  indices returned by a reranker service are ignored.
* **Degrades gracefully** — any timeout, HTTP error, SSRF/air-gap block, or
  malformed response logs a structured fallback event and returns the original
  OpenSearch hybrid ranking without failing search or chat.
* **No vendor SDK** — speaks HuggingFace Text Embeddings Inference (``/rerank``)
  and Cohere/Jina-compatible (``/v1/rerank``) over ``httpx.AsyncClient``.
* **SSRF-guarded** via :mod:`app.net.egress` (resolve-all / reject-any +
  IP-pinning) by default, with an explicit ``allow_private_egress`` opt-in for
  self-hosted Docker/LAN TEI instances (cloud metadata / link-local remain
  strictly blocked even with the opt-in).
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Literal, Protocol, runtime_checkable
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.core.config import Settings
from app.core.errors import DependencyError
from app.core.logging import get_logger
from app.domain.retrieval import RetrievedPassage
from app.net.egress import EgressBlockedError, pin_url_to_ip, resolve_safe_ip_async
from app.retrieval.ranking import InvalidRankingScores

log = get_logger(__name__)

RerankerKind = Literal["tei", "cohere", "jina"]

#: Upper bound on reranker HTTP response payloads (1 MiB) so a misbehaving
#: upstream cannot exhaust backend memory.
MAX_RERANK_RESPONSE_BYTES = 1024 * 1024

#: Conservative per-request truncation limits for text sent to cross-encoders.
#: The returned :class:`RetrievedPassage` always retains its full original text.
MAX_RERANK_QUERY_CHARS = 2048
MAX_RERANK_PASSAGE_CHARS = 4000

_DEFAULT_AIR_GAPPED_HOSTS: frozenset[str] = frozenset(
    {"localhost", "127.0.0.1", "::1", "ollama", "vllm", "tei-reranker", "host.docker.internal"}
)
_BLOCKED_METADATA_HOSTS: frozenset[str] = frozenset(
    {"metadata.google.internal", "metadata.goog", "instance-data"}
)


@runtime_checkable
class Reranker(Protocol):
    """Protocol for post-filter passage rerankers behind ``app/retrieval/``."""

    async def rerank(
        self,
        query: str,
        passages: Sequence[RetrievedPassage],
        *,
        top_n: int | None = None,
    ) -> list[RetrievedPassage]:
        """Reorder already-permitted passages for ``query`` (never widens)."""
        ...


class NoopReranker:
    """Default zero-overhead reranker that preserves OpenSearch hybrid order."""

    async def rerank(
        self,
        query: str,
        passages: Sequence[RetrievedPassage],
        *,
        top_n: int | None = None,
    ) -> list[RetrievedPassage]:
        _ = query
        if top_n is not None:
            return list(passages[: max(0, top_n)])
        return list(passages)


def _unwrap_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_always_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Ranges blocked even when local/private egress is explicitly enabled."""
    addr = _unwrap_ip(ip)
    if addr.is_loopback:
        return False
    return bool(addr.is_link_local or addr.is_unspecified or addr.is_reserved or addr.is_multicast)


def _is_local_or_private_host(host: str, allowed_hosts: frozenset[str]) -> bool:
    """True when ``host`` is a permitted local/private/air-gapped target."""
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


def _normalize_endpoint(endpoint: str, kind: RerankerKind) -> str:
    """Normalize a base URL or full endpoint path for the selected reranker API."""
    raw = endpoint.strip()
    if not raw:
        raise EgressBlockedError("reranker endpoint is blank")
    parts = urlsplit(raw)
    path = parts.path.rstrip("/")
    if kind == "tei":
        if not path.endswith("/rerank"):
            path = f"{path}/rerank"
    else:
        if not path.endswith("/rerank"):
            if path.endswith("/v1"):
                path = f"{path}/rerank"
            else:
                path = f"{path}/v1/rerank"
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def _is_valid_score(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, int | float)
        and math.isfinite(float(value))
    )


def _extract_ranked_indices(
    payload: object,
    *,
    kind: RerankerKind,
    candidate_count: int,
) -> list[tuple[int, float]]:
    """Extract validated ``(index, score)`` pairs strictly within ``[0, candidate_count)``.

    Out-of-range, negative, non-integer, duplicate, or non-finite entries are
    silently discarded so an upstream reranker can never widen or corrupt the
    permitted candidate set (INV-2).
    """
    items: list[object]
    if kind == "tei":
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, Mapping) and isinstance(payload.get("results"), list):
            items = payload["results"]
        else:
            return []
    else:
        if not isinstance(payload, Mapping):
            return []
        raw_results = payload.get("results")
        if not isinstance(raw_results, list):
            return []
        items = raw_results

    seen: set[int] = set()
    scored: list[tuple[int, float]] = []
    for entry in items:
        if not isinstance(entry, Mapping):
            continue
        raw_index = entry.get("index")
        if isinstance(raw_index, bool) or not isinstance(raw_index, int):
            continue
        if raw_index < 0 or raw_index >= candidate_count or raw_index in seen:
            continue
        raw_score = (
            entry.get("score")
            if kind == "tei"
            else (
                entry.get("relevance_score") if "relevance_score" in entry else entry.get("score")
            )
        )
        if not _is_valid_score(raw_score):
            continue
        seen.add(raw_index)
        scored.append((raw_index, float(raw_score)))  # type: ignore[arg-type]

    # Stable descending sort preserves original OpenSearch rank on score ties.
    return sorted(scored, key=lambda pair: pair[1], reverse=True)


class HttpCrossEncoderReranker:
    """HTTP cross-encoder reranker for TEI (``/rerank``) and Cohere/Jina (``/v1/rerank``)."""

    def __init__(
        self,
        *,
        endpoint: str,
        kind: RerankerKind = "tei",
        model: str = "",
        api_key: str = "",
        timeout_seconds: float = 2.0,
        max_candidates: int = 20,
        allow_private_egress: bool = False,
        air_gapped_mode: bool = False,
        air_gapped_allowed_hosts: frozenset[str] = _DEFAULT_AIR_GAPPED_HOSTS,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("reranker timeout_seconds must be positive")
        if max_candidates < 2:
            raise ValueError("reranker max_candidates must be at least 2")
        self._endpoint = endpoint.strip()
        self._kind: RerankerKind = kind
        self._model = model.strip()
        self._api_key = api_key.strip()
        self._timeout_seconds = timeout_seconds
        self._max_candidates = max_candidates
        self._allow_private_egress = allow_private_egress
        self._air_gapped_mode = air_gapped_mode
        self._air_gapped_allowed_hosts = air_gapped_allowed_hosts
        self._http_client = http_client

    async def _resolve_target(self) -> tuple[str, str, str, bool]:
        """Validate egress policy and return ``(request_url, host, netloc, pinned)``."""
        normalized = _normalize_endpoint(self._endpoint, self._kind)
        parts = urlsplit(normalized)
        host = (parts.hostname or "").strip()
        scheme = parts.scheme.lower()
        try:
            port = parts.port
        except ValueError as exc:
            raise EgressBlockedError("invalid port in reranker endpoint") from exc

        if (
            not host
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or port == 0
        ):
            raise EgressBlockedError("malformed reranker endpoint URL")

        private_permitted = self._allow_private_egress or self._air_gapped_mode
        allowed_schemes = ("http", "https") if private_permitted else ("https",)
        if scheme not in allowed_schemes:
            raise EgressBlockedError(f"disallowed scheme {scheme!r} for reranker endpoint")

        lower_host = host.lower().rstrip(".")
        if lower_host in _BLOCKED_METADATA_HOSTS:
            raise EgressBlockedError("cloud metadata host is blocked")

        if self._air_gapped_mode:
            if not _is_local_or_private_host(host, self._air_gapped_allowed_hosts):
                raise EgressBlockedError(f"air-gapped mode blocks external reranker host {host!r}")
            return normalized, host, parts.netloc, False

        if self._allow_private_egress:
            try:
                literal = ipaddress.ip_address(host)
            except ValueError:
                pass
            else:
                if _is_always_blocked_ip(literal):
                    raise EgressBlockedError(
                        f"address {host} is in an always-blocked range (link-local/metadata)"
                    )
            return normalized, host, parts.netloc, False

        # Public external reranker: enforce the canonical SSRF guard + IP-pin.
        safe_ip = await resolve_safe_ip_async(host)
        return pin_url_to_ip(normalized, safe_ip), host, parts.netloc, True

    @property
    def max_candidates(self) -> int:
        return self._max_candidates

    def _build_request_body(self, query: str, candidates: Sequence[str]) -> dict[str, object]:
        trimmed_query = query[:MAX_RERANK_QUERY_CHARS]
        texts = [text[:MAX_RERANK_PASSAGE_CHARS] for text in candidates]
        if self._kind == "tei":
            return {
                "query": trimmed_query,
                "texts": texts,
                "truncate": True,
            }
        body: dict[str, object] = {
            "query": trimmed_query,
            "documents": texts,
            "top_n": len(texts),
        }
        if self._model:
            body["model"] = self._model
        return body

    async def rerank(
        self,
        query: str,
        passages: Sequence[RetrievedPassage],
        *,
        top_n: int | None = None,
    ) -> list[RetrievedPassage]:
        """Rerank ``passages`` via HTTP cross-encoder; degrade gracefully on fault."""
        original = list(passages)
        limit = max(0, top_n) if top_n is not None else len(original)
        if not original or limit == 0:
            return []
        if len(original) < 2 or not query.strip():
            return original[:limit]

        candidates = original[: self._max_candidates]
        tail = original[self._max_candidates :]

        try:
            payload = await self._post_rerank(query, [p.text for p in candidates])
        except EgressBlockedError:
            log.warning(
                "retrieval.reranker_fallback",
                provider=self._kind,
                reason="egress_blocked",
            )
            return original[:limit]
        except (TimeoutError, httpx.TimeoutException):
            log.warning(
                "retrieval.reranker_fallback",
                provider=self._kind,
                reason="timeout",
            )
            return original[:limit]
        except httpx.HTTPError:
            log.warning(
                "retrieval.reranker_fallback",
                provider=self._kind,
                reason="http_error",
            )
            return original[:limit]
        except ValueError:
            log.warning(
                "retrieval.reranker_fallback",
                provider=self._kind,
                reason="invalid_response",
            )
            return original[:limit]
        except Exception:  # noqa: BLE001 — reranker must never break retrieval
            log.warning(
                "retrieval.reranker_fallback",
                provider=self._kind,
                reason="unexpected_error",
            )
            return original[:limit]

        ranked = _extract_ranked_indices(payload, kind=self._kind, candidate_count=len(candidates))
        if not ranked:
            log.warning(
                "retrieval.reranker_fallback",
                provider=self._kind,
                reason="empty_or_invalid_scores",
            )
            return original[:limit]

        ranked_indices = {idx for idx, _ in ranked}
        reordered: list[RetrievedPassage] = [
            replace(candidates[idx], score=score) for idx, score in ranked
        ]
        # Preserve any permitted candidates the upstream omitted, in original order.
        for idx, passage in enumerate(candidates):
            if idx not in ranked_indices:
                reordered.append(passage)
        reordered.extend(tail)
        return reordered[:limit]

    async def score(self, query: str, passages: tuple[str, ...]) -> Sequence[float]:
        """Return complete scores in submission order for explicit reranking."""
        try:
            payload = await self._post_rerank(query, passages)
        except (EgressBlockedError, httpx.HTTPError) as exc:
            raise DependencyError("The reranker is unavailable.") from exc
        except ValueError as exc:
            raise InvalidRankingScores() from exc
        by_index = dict(
            _extract_ranked_indices(payload, kind=self._kind, candidate_count=len(passages))
        )
        if len(by_index) != len(passages):
            raise InvalidRankingScores()
        return [by_index[index] for index in range(len(passages))]

    async def _post_rerank(
        self,
        query: str,
        candidates: Sequence[str],
    ) -> object:
        body = self._build_request_body(query, candidates)
        headers: dict[str, str] = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        owns_client = self._http_client is None
        client = self._http_client
        try:
            if client is None:
                client = httpx.AsyncClient(
                    timeout=self._timeout_seconds,
                    follow_redirects=False,
                )
            async with asyncio.timeout(self._timeout_seconds):
                request_url, host, netloc, pinned = await self._resolve_target()
                req_headers = {**headers, "Host": netloc} if pinned else headers
                extensions = {"sni_hostname": host} if pinned else None
                async with client.stream(
                    "POST",
                    request_url,
                    headers=req_headers,
                    extensions=extensions,
                    json=body,
                    follow_redirects=False,
                    timeout=self._timeout_seconds,
                ) as response:
                    if not (200 <= response.status_code <= 299):
                        raise httpx.HTTPStatusError(
                            f"reranker returned HTTP {response.status_code}",
                            request=response.request,
                            response=response,
                        )
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(raw) + len(chunk) > MAX_RERANK_RESPONSE_BYTES:
                            raise ValueError("reranker response exceeded byte cap")
                        raw.extend(chunk)
                    return json.loads(raw)
        finally:
            if owns_client and client is not None:
                await client.aclose()


def build_reranker(
    settings: Settings,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> Reranker:
    """Construct the configured :class:`Reranker` from process :class:`Settings`."""
    if settings.reranker_provider == "none" or not settings.reranker_endpoint.strip():
        return NoopReranker()
    return HttpCrossEncoderReranker(
        endpoint=settings.reranker_endpoint,
        kind=settings.reranker_provider,
        model=settings.reranker_model,
        api_key=settings.reranker_api_key.get_secret_value(),
        timeout_seconds=settings.reranker_timeout_seconds,
        max_candidates=settings.reranker_max_candidates,
        allow_private_egress=settings.reranker_allow_private_egress,
        air_gapped_mode=settings.air_gapped_mode,
        air_gapped_allowed_hosts=settings.air_gapped_allowed_hosts,
        http_client=http_client,
    )


__all__ = [
    "HttpCrossEncoderReranker",
    "MAX_RERANK_PASSAGE_CHARS",
    "MAX_RERANK_QUERY_CHARS",
    "MAX_RERANK_RESPONSE_BYTES",
    "NoopReranker",
    "Reranker",
    "RerankerKind",
    "build_reranker",
]
