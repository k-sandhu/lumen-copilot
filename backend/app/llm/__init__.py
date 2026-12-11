"""Model gateway — the only module that speaks to a model provider.

Single responsibility (ADR-0004 boundary table): wrap LiteLLM (OpenRouter
first, swappable) behind a small async interface for chat/embeddings/tools, plus
ADR-0023's narrow direct OpenRouter speech-to-text adapter while pinned LiteLLM
cannot preserve diarization. **Nobody else may import LiteLLM or call a model
endpoint.** Callers receive domain types (``app.domain.llm``), never vendor
objects, so swapping a provider remains confined to this module.
"""

from app.llm.embedding_clients import aclose_embedding_clients
from app.llm.gateway import LLMGateway, LlmProviderError, aclose_litellm_clients
from app.llm.openrouter_stt import InvalidTranscriptionResponse, OpenRouterTranscriber
from app.llm.warmup import warm_llm_gateway

__all__ = [
    "InvalidTranscriptionResponse",
    "LLMGateway",
    "LlmProviderError",
    "OpenRouterTranscriber",
    "aclose_litellm_clients",
    "aclose_embedding_clients",
    "warm_llm_gateway",
]
