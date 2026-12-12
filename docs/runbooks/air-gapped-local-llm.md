# Air-Gapped Local LLM & Cross-Encoder Reranker Runbook

This runbook explains how to run Lumen Copilot with **zero external SaaS model calls** using first-class local provider presets (`ollama`, `vllm`) and the **post-filter pluggable cross-encoder reranker** (`tei`, `cohere`, `jina`), introduced in issue #1134.

## Security & Architecture Guarantees

1. **Post-filter `INV-2` Reranking (`backend/app/retrieval/reranker.py`):**
   - Cross-encoder reranking executes strictly **after** permission-filtered OpenSearch hybrid retrieval and Postgres re-hydration.
   - The reranker can **only reorder** already-permitted `RetrievedPassage` candidates; out-of-range, negative, duplicate, or unknown indices are discarded and no new `chunk_id` or altered citation offset can ever enter results.
   - Any reranker timeout, HTTP error, SSRF/air-gap block, or malformed response degrades cleanly to the original OpenSearch hybrid score without failing search or chat.
2. **Fail-Closed Air-Gapped Mode (`AIR_GAPPED_MODE=true`):**
   - Enforced inside `backend/app/llm/local_profiles.py` (wired into `LLMGateway`) and `HttpCrossEncoderReranker`.
   - Blocks unintended calls to external SaaS routes (`openrouter/...`, `direct/...`, `bedrock/...`, `azure/...`, `vertex_ai/...`, `api.openai.com`, `api.cohere.com`, `api.jina.ai`, public IPs) with a typed `DependencyError` (`code="air_gapped_egress_blocked"`).
   - Allows only loopback, RFC-1918 / ULA private addresses, `.local` / `.internal` / `.localhost` hosts, and explicitly configured `AIR_GAPPED_ALLOWED_HOSTS` — while still unconditionally blocking cloud metadata / link-local addresses (`169.254.169.254`, `fe80::/10`, `metadata.google.internal`).
3. **SSRF-Guarded Remote Rerankers (`app.net.egress`):**
   - Remote rerankers (`cohere`, `jina`) require `https://` and pass through the canonical resolve-all / reject-any + IP-pinning guard.
   - Self-hosted Docker/LAN TEI instances opt into private HTTP/DNS explicitly via `RERANKER_ALLOW_PRIVATE_EGRESS=true` (or `AIR_GAPPED_MODE=true`).

## Quick Start: Local Compose Stack (Ollama + TEI Reranker)

1. Start the base stack with the local-LLM overlay:

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.local-llm.yml --profile local-llm up -d
   ```

2. Pull the local chat and embedding models into the Ollama volume (one-time setup; on a truly air-gapped network, pre-seed the `ollamadata` and `teidata` volumes before disconnecting):

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.local-llm.yml exec ollama ollama pull qwen2.5:7b-instruct
   docker compose -f docker-compose.yml -f docker-compose.local-llm.yml exec ollama ollama pull nomic-embed-text
   ```

3. Verify the local services:

   ```bash
   curl -sf http://localhost:47191/v1/models
   curl -sf http://localhost:47192/health
   ```

4. Configure `CHAT_MODEL_REGISTRY` in `.env` so the chat picker defaults to your local Ollama model:

   ```env
   CHAT_MODEL_REGISTRY=[{"id":"ollama/qwen2.5:7b-instruct","label":"Qwen 2.5 7B (Local)","provider":"ollama","tier":"oss","is_default":true}]
   CHAT_SUGGESTIONS_MODEL=ollama/qwen2.5:7b-instruct
   CHAT_SUMMARY_MODEL=ollama/qwen2.5:7b-instruct
   ```

## Switching to Self-Hosted vLLM

Point Lumen at an existing GPU-backed vLLM OpenAI-compatible server:

```env
AIR_GAPPED_MODE=true
LLM_LOCAL_PROVIDER=vllm
LLM_LOCAL_API_BASE=http://vllm.internal:8000/v1
LLM_LOCAL_API_KEY=                   # optional Bearer token if vLLM enforces --api-key
LLM_MODEL=vllm/Qwen/Qwen2.5-7B-Instruct
LLM_EMBEDDING_MODEL=vllm/BAAI/bge-m3
LLM_EMBEDDING_API_BASE=http://vllm.internal:8000/v1
LLM_EMBEDDING_DIMENSIONS=1024
AIR_GAPPED_ALLOWED_HOSTS=localhost,127.0.0.1,::1,vllm.internal,tei-reranker
```

> **Embedding dimension cutover (#840):** OpenSearch kNN and pgvector columns enforce a fixed vector width. If switching from the canonical 2048-dim OpenRouter embedding model to a 768-dim (`nomic-embed-text`) or 1024-dim (`BAAI/bge-m3`) local model on an existing deployment, follow [embedding-dimension-cutover.md](embedding-dimension-cutover.md) to create a matching index and re-embed cleanly.

## Optional: Remote Cross-Encoder Rerankers (Non-Air-Gapped)

For cloud deployments (`AIR_GAPPED_MODE=false`), configure a Cohere or Jina `/v1/rerank` endpoint:

```env
RERANKER_PROVIDER=cohere             # or: jina | tei | none
RERANKER_ENDPOINT=https://api.cohere.com/v1/rerank
RERANKER_MODEL=rerank-v3.5
RERANKER_API_KEY=your-reranker-api-key
RERANKER_TIMEOUT_SECONDS=2.0
RERANKER_MAX_CANDIDATES=20
RERANKER_ALLOW_PRIVATE_EGRESS=false
```

## Operational Checks

- Validate Compose overlay syntax:
  ```bash
  docker compose -f docker-compose.yml -f docker-compose.local-llm.yml config -q
  ```
- Confirm air-gap enforcement: with `AIR_GAPPED_MODE=true`, requesting `openrouter/openai/gpt-4o-mini` returns a typed `503` (`code="air_gapped_egress_blocked"`) with zero outbound traffic.
- Confirm reranker graceful degradation: stopping `tei-reranker` logs `retrieval.reranker_fallback` and continues serving permission-filtered OpenSearch hybrid results without error.
