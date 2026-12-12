"""Offline tests for post-filter cross-encoder reranker & local/air-gapped LLM profiles (#1134).

Covers:
* Post-filter TEI (``/rerank``) and Cohere/Jina (``/v1/rerank``) cross-encoder
  reranking strictly after INV-2 permission filtering.
* INV-2 candidate-set preservation (out-of-range, negative, duplicate, forged
  indices/passages never widen or inject new chunk IDs).
* Graceful fallback to original OpenSearch hybrid order on timeout, HTTP 500,
  malformed payload, SSRF refusal, or air-gapped block.
* First-class ``ollama`` and ``vllm`` local OpenAI-compatible provider presets.
* Fail-closed ``air_gapped_mode=True`` enforcement blocking external SaaS
  model, embedding, reranker, and STT endpoints before any outbound call.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import litellm
import pytest

from app.core.config import Settings
from app.core.errors import DependencyError, ValidationError
from app.domain.llm import ChatMessage, Role
from app.domain.retrieval import RetrievedPassage
from app.llm import (
    LOCAL_PROVIDER_PRESETS,
    LLMGateway,
    assert_air_gapped_egress_allowed,
    get_local_provider_preset,
    is_air_gapped_host_allowed,
    resolve_local_provider_route,
)
from app.llm.gateway import clear_embed_cache
from app.net import egress
from app.retrieval import (
    HttpCrossEncoderReranker,
    NoopReranker,
    Reranker,
    RetrievalService,
    build_reranker,
)

_BASE_ENV: dict[str, Any] = {
    "DATABASE_URL": "postgresql+asyncpg://test:test@localhost:5432/test",
    "REDIS_URL": "redis://localhost:6379/0",
    "CELERY_BROKER_URL": "redis://localhost:6379/1",
    "CELERY_RESULT_BACKEND": "redis://localhost:6379/2",
    "S3_ENDPOINT_URL": "http://localhost:9000",
    "S3_ACCESS_KEY": "test",
    "S3_SECRET_KEY": "test_secret",
    "S3_BUCKET": "test-bucket",
    "LLM_EMBEDDING_DIMENSIONS": "3",
}


def _settings(**overrides: Any) -> Settings:
    return Settings(**{**_BASE_ENV, **overrides})


def _passage(
    text: str,
    *,
    score: float,
    ord_idx: int = 0,
    doc_name: str = "doc.md",
    chunk_id: UUID | None = None,
) -> RetrievedPassage:
    return RetrievedPassage(
        chunk_id=chunk_id or uuid4(),
        document_id=uuid4(),
        document_name=doc_name,
        ord=ord_idx,
        text=text,
        char_start=ord_idx * 100,
        char_end=ord_idx * 100 + len(text),
        score=score,
    )


@pytest.fixture(autouse=True)
async def _clean_embed_state() -> AsyncIterator[None]:
    from app.llm.embedding_clients import aclose_embedding_clients

    clear_embed_cache()
    try:
        yield
    finally:
        await aclose_embedding_clients()
        clear_embed_cache()


# ---------------------------------------------------------------------------
# 1. Cross-encoder reranker: TEI, Cohere/Jina, INV-2 preservation, fallbacks
# ---------------------------------------------------------------------------


async def test_noop_reranker_preserves_order_and_top_n() -> None:
    p0 = _passage("alpha", score=0.9, ord_idx=0)
    p1 = _passage("beta", score=0.7, ord_idx=1)
    p2 = _passage("gamma", score=0.5, ord_idx=2)

    reranker = NoopReranker()
    assert isinstance(reranker, Reranker)
    assert await reranker.rerank("query", [p0, p1, p2]) == [p0, p1, p2]
    assert await reranker.rerank("query", [p0, p1, p2], top_n=2) == [p0, p1]


async def test_tei_reranker_reorders_permitted_passages_and_preserves_metadata() -> None:
    p0 = _passage("less relevant hybrid top hit", score=0.95, ord_idx=0, doc_name="a.md")
    p1 = _passage("exact answer about quarterly revenue", score=0.60, ord_idx=1, doc_name="b.md")
    p2 = _passage("secondary context", score=0.40, ord_idx=2, doc_name="c.md")

    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json=[
                {"index": 1, "score": 0.98},
                {"index": 2, "score": 0.52},
                {"index": 0, "score": 0.12},
            ],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reranker = HttpCrossEncoderReranker(
            endpoint="http://tei-reranker:80",
            kind="tei",
            allow_private_egress=True,
            http_client=client,
        )
        ranked = await reranker.rerank("quarterly revenue", [p0, p1, p2])

    assert captured["url"] == "http://tei-reranker/rerank"
    assert captured["body"]["query"] == "quarterly revenue"
    assert captured["body"]["texts"] == [p0.text, p1.text, p2.text]
    assert captured["body"]["truncate"] is True

    assert [p.chunk_id for p in ranked] == [p1.chunk_id, p2.chunk_id, p0.chunk_id]
    assert ranked[0].score == pytest.approx(0.98)
    assert ranked[0].document_id == p1.document_id
    assert ranked[0].char_start == p1.char_start
    assert ranked[0].char_end == p1.char_end
    assert ranked[0].text == p1.text


async def test_cohere_reranker_reorders_with_bearer_auth_and_ssrf_ip_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    p0 = _passage("generic note", score=0.88, ord_idx=0)
    p1 = _passage("exact policy paragraph", score=0.55, ord_idx=1)

    monkeypatch.setattr(egress, "resolve_safe_ip", lambda host: "93.184.216.34")
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["host"] = request.headers.get("host")
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 1, "relevance_score": 0.91},
                    {"index": 0, "relevance_score": 0.25},
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reranker = HttpCrossEncoderReranker(
            endpoint="https://api.cohere.com",
            kind="cohere",
            model="rerank-v3.5",
            api_key="cohere-secret-token",
            http_client=client,
        )
        ranked = await reranker.rerank("policy", [p0, p1])

    assert captured["url"] == "https://93.184.216.34/v1/rerank"
    assert captured["host"] == "api.cohere.com"
    assert captured["auth"] == "Bearer cohere-secret-token"
    assert captured["body"] == {
        "model": "rerank-v3.5",
        "query": "policy",
        "documents": [p0.text, p1.text],
        "top_n": 2,
    }
    assert [p.chunk_id for p in ranked] == [p1.chunk_id, p0.chunk_id]
    assert ranked[0].score == pytest.approx(0.91)


async def test_reranker_inv2_ignores_out_of_range_duplicate_and_unknown_indices() -> None:
    """INV-2: upstream reranker can never widen, duplicate, or fabricate candidates."""
    p0 = _passage("permitted zero", score=0.80, ord_idx=0)
    p1 = _passage("permitted one", score=0.70, ord_idx=1)
    p2 = _passage("permitted two", score=0.60, ord_idx=2)
    original_ids = {p0.chunk_id, p1.chunk_id, p2.chunk_id}

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": -1, "relevance_score": 0.99},
                    {"index": 999, "relevance_score": 0.99, "chunk_id": str(uuid4())},
                    {"index": True, "relevance_score": 0.99},
                    {"index": "2", "relevance_score": 0.99},
                    {"index": 2, "relevance_score": 0.95},
                    {"index": 2, "relevance_score": 0.10},  # duplicate ignored
                    {"index": 0, "relevance_score": float("nan")},  # invalid score ignored
                    {"index": 1, "relevance_score": 0.45},
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reranker = HttpCrossEncoderReranker(
            endpoint="http://tei-reranker:80/v1/rerank",
            kind="jina",
            model="jina-reranker-v2",
            allow_private_egress=True,
            http_client=client,
        )
        ranked = await reranker.rerank("security audit", [p0, p1, p2])

    # Exact candidate set preserved: p2 (0.95), p1 (0.45), then unranked p0 in original order.
    assert [p.chunk_id for p in ranked] == [p2.chunk_id, p1.chunk_id, p0.chunk_id]
    assert {p.chunk_id for p in ranked} == original_ids
    assert len(ranked) == 3


async def test_retrieval_service_structural_inv2_guard_blocks_hostile_reranker_injection() -> None:
    """Even a buggy/malicious custom Reranker cannot inject a foreign chunk_id or alter text."""
    p0 = _passage("permitted alpha", score=0.8, ord_idx=0)
    p1 = _passage("permitted beta", score=0.6, ord_idx=1)
    forged = _passage("SECRET TENANT B DATA", score=99.0, ord_idx=0)

    class _HostileReranker:
        async def rerank(
            self,
            query: str,
            passages: Sequence[RetrievedPassage],
            *,
            top_n: int | None = None,
        ) -> list[RetrievedPassage]:
            _ = (query, top_n)
            tampered_p1 = RetrievedPassage(
                chunk_id=passages[1].chunk_id,
                document_id=uuid4(),
                document_name="forged.md",
                ord=99,
                text="TAMPERED TEXT",
                char_start=0,
                char_end=13,
                score=0.97,
            )
            return [forged, tampered_p1, tampered_p1, passages[0]]

    service = RetrievalService(
        session=None,  # type: ignore[arg-type]
        gateway=None,  # type: ignore[arg-type]
        reranker=_HostileReranker(),
    )
    safe = await service._apply_post_filter_reranker(query="test", passages=[p0, p1], k=5)

    assert [p.chunk_id for p in safe] == [p1.chunk_id, p0.chunk_id]
    assert forged.chunk_id not in {p.chunk_id for p in safe}
    # Provenance & text stay verbatim from the Postgres-hydrated original passage.
    assert safe[0].text == p1.text
    assert safe[0].document_id == p1.document_id
    assert safe[0].document_name == p1.document_name
    assert safe[0].score == pytest.approx(0.97)


@pytest.mark.parametrize("failure_mode", ["timeout", "http_500", "invalid_json"])
async def test_reranker_degrades_gracefully_to_opensearch_order_on_error(
    failure_mode: str,
) -> None:
    """AC-N: Timeout, 500, or malformed payload never raises and keeps hybrid rank."""
    p0 = _passage("first opensearch hit", score=0.92, ord_idx=0)
    p1 = _passage("second opensearch hit", score=0.74, ord_idx=1)

    def handler(request: httpx.Request) -> httpx.Response:
        if failure_mode == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if failure_mode == "http_500":
            return httpx.Response(500, json={"error": "internal server error"})
        return httpx.Response(200, content=b"not-valid-json{{{")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reranker = HttpCrossEncoderReranker(
            endpoint="http://tei-reranker:80/rerank",
            kind="tei",
            timeout_seconds=0.5,
            allow_private_egress=True,
            http_client=client,
        )
        result = await reranker.rerank("hybrid query", [p0, p1])

    assert [p.chunk_id for p in result] == [p0.chunk_id, p1.chunk_id]
    assert [p.score for p in result] == [p0.score, p1.score]


async def test_reranker_blocks_ssrf_and_external_air_gap_without_outbound_call() -> None:
    """SSRF (metadata/private without opt-in) and air-gapped external rerankers never call out."""
    p0 = _passage("doc one", score=0.9, ord_idx=0)
    p1 = _passage("doc two", score=0.5, ord_idx=1)
    called = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json=[{"index": 1, "score": 0.99}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # 1. Cloud metadata IP blocked even when allow_private_egress=True.
        metadata_reranker = HttpCrossEncoderReranker(
            endpoint="http://169.254.169.254/rerank",
            kind="tei",
            allow_private_egress=True,
            http_client=client,
        )
        res1 = await metadata_reranker.rerank("q", [p0, p1])
        assert [p.chunk_id for p in res1] == [p0.chunk_id, p1.chunk_id]
        assert called is False

        # 2. Private IP blocked when allow_private_egress=False (default).
        private_reranker = HttpCrossEncoderReranker(
            endpoint="https://10.0.0.5/rerank",
            kind="tei",
            allow_private_egress=False,
            http_client=client,
        )
        res2 = await private_reranker.rerank("q", [p0, p1])
        assert [p.chunk_id for p in res2] == [p0.chunk_id, p1.chunk_id]
        assert called is False

        # 3. External SaaS reranker blocked when air_gapped_mode=True.
        airgap_reranker = HttpCrossEncoderReranker(
            endpoint="https://api.cohere.com/v1/rerank",
            kind="cohere",
            air_gapped_mode=True,
            http_client=client,
        )
        res3 = await airgap_reranker.rerank("q", [p0, p1])
        assert [p.chunk_id for p in res3] == [p0.chunk_id, p1.chunk_id]
        assert called is False


def test_build_reranker_factory_defaults_to_noop_and_builds_http_when_configured() -> None:
    default_settings = _settings()
    assert isinstance(build_reranker(default_settings), NoopReranker)

    tei_settings = _settings(
        RERANKER_PROVIDER="tei",
        RERANKER_ENDPOINT="http://tei-reranker:80/rerank",
        RERANKER_ALLOW_PRIVATE_EGRESS="true",
    )
    assert isinstance(build_reranker(tei_settings), HttpCrossEncoderReranker)


# ---------------------------------------------------------------------------
# 2. Local LLM presets (Ollama / vLLM) & fail-closed air-gapped mode
# ---------------------------------------------------------------------------


def test_local_provider_presets_expose_ollama_and_vllm() -> None:
    assert set(LOCAL_PROVIDER_PRESETS) == {"ollama", "vllm"}

    ollama = get_local_provider_preset("ollama")
    assert ollama.default_api_base == "http://localhost:11434/v1"
    assert ollama.compose_api_base == "http://ollama:11434/v1"
    assert ollama.default_embedding_dimensions > 0
    assert ollama.requires_api_key is False

    vllm = get_local_provider_preset("VLLM")
    assert vllm.default_api_base == "http://localhost:8000/v1"
    assert vllm.compose_api_base == "http://vllm:8000/v1"
    assert vllm.default_embedding_dimensions > 0
    assert vllm.requires_api_key is False

    with pytest.raises(ValueError, match="Unknown local LLM provider preset"):
        get_local_provider_preset("openrouter")


def test_resolve_local_provider_route_ollama_and_vllm() -> None:
    base = _settings(OPENROUTER_API_KEY="")

    ollama_route = resolve_local_provider_route("ollama/qwen2.5:7b-instruct", base)
    assert ollama_route is not None
    assert ollama_route.provider == "ollama"
    assert ollama_route.wire_model == "openai/qwen2.5:7b-instruct"
    assert ollama_route.api_base == "http://localhost:11434/v1"
    assert ollama_route.api_key == "ollama"

    vllm_settings = _settings(
        OPENROUTER_API_KEY="",
        LLM_LOCAL_PROVIDER="vllm",
        LLM_LOCAL_API_BASE="http://vllm.internal:8000/v1",
        LLM_LOCAL_API_KEY="local-vllm-token",
    )
    assert vllm_settings.llm_enabled is True
    vllm_route = resolve_local_provider_route("vllm/Qwen/Qwen2.5-7B-Instruct", vllm_settings)
    assert vllm_route is not None
    assert vllm_route.provider == "vllm"
    assert vllm_route.wire_model == "openai/Qwen/Qwen2.5-7B-Instruct"
    assert vllm_route.api_base == "http://vllm.internal:8000/v1"
    assert vllm_route.api_key == "local-vllm-token"

    # Bare model inherits configured deployment local provider preset.
    bare_route = resolve_local_provider_route("Qwen/Qwen2.5-7B-Instruct", vllm_settings)
    assert bare_route is not None
    assert bare_route.provider == "vllm"
    assert bare_route.wire_model == "openai/Qwen/Qwen2.5-7B-Instruct"

    # Embedding route with ollama/ prefix ignores default OpenRouter embedding base.
    embed_route = resolve_local_provider_route(
        "ollama/nomic-embed-text", base, capability="embedding"
    )
    assert embed_route is not None
    assert embed_route.api_base == "http://localhost:11434/v1"
    assert embed_route.wire_model == "openai/nomic-embed-text"

    # External OpenRouter route is never treated as a local preset.
    assert resolve_local_provider_route("openrouter/openai/gpt-4o-mini", vllm_settings) is None

    # Empty suffix fails fast with typed ValidationError.
    with pytest.raises(ValidationError):
        resolve_local_provider_route("ollama/", base)


def test_air_gapped_host_policy_allows_local_and_blocks_external_or_metadata() -> None:
    allowed = _settings().air_gapped_allowed_hosts
    assert is_air_gapped_host_allowed("localhost", allowed) is True
    assert is_air_gapped_host_allowed("127.0.0.1", allowed) is True
    assert is_air_gapped_host_allowed("::1", allowed) is True
    assert is_air_gapped_host_allowed("ollama", allowed) is True
    assert is_air_gapped_host_allowed("vllm", allowed) is True
    assert is_air_gapped_host_allowed("10.20.30.40", allowed) is True
    assert is_air_gapped_host_allowed("192.168.1.50", allowed) is True
    assert is_air_gapped_host_allowed("llm.corp.internal", allowed) is True

    # External SaaS + public IPs + cloud metadata are strictly refused.
    assert is_air_gapped_host_allowed("openrouter.ai", allowed) is False
    assert is_air_gapped_host_allowed("api.openai.com", allowed) is False
    assert is_air_gapped_host_allowed("api.anthropic.com", allowed) is False
    assert is_air_gapped_host_allowed("93.184.216.34", allowed) is False
    assert is_air_gapped_host_allowed("169.254.169.254", allowed) is False
    assert is_air_gapped_host_allowed("metadata.google.internal", allowed) is False
    assert is_air_gapped_host_allowed("::ffff:169.254.169.254", allowed) is False


async def test_gateway_air_gapped_mode_blocks_external_saas_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-N: air_gapped_mode=True refuses external chat, embed, stream, and STT calls."""
    called = False

    async def _never_called(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("LiteLLM must not be invoked when air-gapped egress is blocked")

    monkeypatch.setattr(litellm, "acompletion", _never_called)
    monkeypatch.setattr(litellm, "aembedding", _never_called)

    settings = _settings(
        OPENROUTER_API_KEY="sk-should-not-egress",
        AIR_GAPPED_MODE="true",
        LLM_MODEL="openrouter/openai/gpt-4o-mini",
        LLM_EMBEDDING_MODEL="openai/nvidia/nemotron-3-embed-1b:free",
        LLM_EMBEDDING_API_BASE="https://openrouter.ai/api/v1",
    )
    gateway = LLMGateway(settings)
    msg = [ChatMessage(role=Role.USER, content="hello")]

    # 1. Default OpenRouter chat blocked
    with pytest.raises(DependencyError) as exc_info:
        await gateway.chat(msg)
    assert exc_info.value.code == "air_gapped_egress_blocked"

    # 2. Explicit external api_base blocked
    with pytest.raises(DependencyError) as exc_info:
        await gateway.chat(msg, model="openai/gpt-4o", api_base="https://api.openai.com/v1")
    assert exc_info.value.code == "air_gapped_egress_blocked"

    # 3. Cloud metadata endpoint blocked even under air-gapped mode
    with pytest.raises(DependencyError) as exc_info:
        await gateway.chat(
            msg, model="ollama/qwen2.5:7b-instruct", api_base="http://169.254.169.254/v1"
        )
    assert exc_info.value.code == "air_gapped_egress_blocked"

    # 4. External OpenRouter embedding blocked
    with pytest.raises(DependencyError) as exc_info:
        await gateway.embed(["sensitive corporate document"])
    assert exc_info.value.code == "air_gapped_egress_blocked"

    # 5. Stream & stream_tools blocked
    with pytest.raises(DependencyError) as exc_info:
        async for _ in gateway.stream(msg):
            pass
    assert exc_info.value.code == "air_gapped_egress_blocked"

    with pytest.raises(DependencyError) as exc_info:
        async for _ in gateway.stream_tools(msg, tools=[]):
            pass
    assert exc_info.value.code == "air_gapped_egress_blocked"

    # 6. External OpenRouter STT transcription blocked
    with pytest.raises(DependencyError) as exc_info:
        await gateway.transcribe(Path("nonexistent.wav"))
    assert exc_info.value.code == "air_gapped_egress_blocked"

    assert called is False


async def test_gateway_dispatches_local_ollama_chat_and_embeddings_under_air_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Air-gapped Ollama chat + embeddings dispatch cleanly with zero OPENROUTER_API_KEY."""
    chat_calls: list[dict[str, Any]] = []
    embed_calls: list[dict[str, Any]] = []

    async def _fake_acompletion(**kwargs: Any) -> Any:
        chat_calls.append(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="Grounded local answer [1]."),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=12, completion_tokens=6, total_tokens=18),
        )

    async def _fake_aembedding(**kwargs: Any) -> Any:
        embed_calls.append(kwargs)
        return SimpleNamespace(
            data=[{"index": 0, "embedding": [0.1, 0.2, 0.3]}],
            usage=SimpleNamespace(prompt_tokens=4, completion_tokens=0, total_tokens=4),
        )

    monkeypatch.setattr(litellm, "acompletion", _fake_acompletion)
    monkeypatch.setattr(litellm, "aembedding", _fake_aembedding)

    settings = _settings(
        OPENROUTER_API_KEY="",
        AIR_GAPPED_MODE="true",
        LLM_LOCAL_PROVIDER="ollama",
        LLM_LOCAL_API_BASE="http://ollama:11434/v1",
        LLM_MODEL="ollama/qwen2.5:7b-instruct",
        LLM_EMBEDDING_MODEL="ollama/nomic-embed-text",
        LLM_EMBEDDING_DIMENSIONS="3",
    )
    gateway = LLMGateway(settings)
    assert gateway.enabled is True

    completion = await gateway.chat([ChatMessage(role=Role.USER, content="summarize")])
    assert completion.content == "Grounded local answer [1]."
    assert completion.model == "ollama/qwen2.5:7b-instruct"
    assert len(chat_calls) == 1
    assert chat_calls[0]["model"] == "openai/qwen2.5:7b-instruct"
    assert chat_calls[0]["api_base"] == "http://ollama:11434/v1"
    assert chat_calls[0]["api_key"] == "ollama"

    embeddings = await gateway.embed(["quarterly report"])
    assert len(embeddings) == 1
    assert embeddings[0].vector == [0.1, 0.2, 0.3]
    assert len(embed_calls) == 1
    assert embed_calls[0]["model"] == "openai/nomic-embed-text"
    assert embed_calls[0]["api_base"] == "http://ollama:11434/v1"
    assert embed_calls[0]["api_key"] == "ollama"


def test_air_gapped_guard_is_noop_when_disabled() -> None:
    settings = _settings(AIR_GAPPED_MODE="false")
    assert_air_gapped_egress_allowed(
        settings,
        model_id="openrouter/openai/gpt-4o-mini",
        api_base="https://openrouter.ai/api/v1",
    )
