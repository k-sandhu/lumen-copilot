# Spec 0050 — Direct chat provider tests

[Issue #1090](https://github.com/k-sandhu/lumen-copilot/issues/1090)
uses the [existing gateway](../architecture/0004-architecture-boundaries-and-adapters.md),
the authenticated model picker, the current chat and usage contracts and
[ADR-0042](../architecture/0042-evidence-and-memory-boundaries.md).
This is a deployment profile for testing. No API schema changes.

## Activation

The operator selects exact supported model IDs with LUMEN_DIRECT_CHAT_MODELS
as a JSON array. Empty by default. The first selected route is the chat
default for new conversations when the standard registry is in use.
Append existing registry options when the OpenRouter key is present.
Preserve explicit custom registries unless LUMEN_DIRECT_PROMOTE is true.
In that case prepend selected direct routes, de-duplicate IDs and keep
the prior options in their original order. Keep user choices authoritative.
Preserve existing sessions, managed workload identity and tenant routes.
Do not switch providers after a failure. Require a dedicated, non-blank
LUMEN_DIRECT_*_KEY for each selected vendor. No implicit use of ambient
SDK credentials. The opt-in local Compose overlay reads host keys only
for backend and worker and supports an off switch by removing the overlay.
No keys in image layers, browser, logs, GitHub or tracked configuration.
Keep unconfigured providers absent from the direct picker.

| Picker route | Interface | Workload |
| --- | --- | --- |
| direct/openai/gpt-6-luna | OpenAI Responses | Fast interactive chat |
| direct/openai/gpt-6.2-sol | OpenAI Responses | Complex tool use |
| direct/openai/gpt-6.3-astra | OpenAI Responses | Advanced analysis |
| direct/openai/gpt-6.2-astra | OpenAI Responses | Deliberate analysis |
| direct/anthropic/claude-sonnet-5-5 | Anthropic Messages | General analysis |
| direct/anthropic/claude-haiku-5-5 | Anthropic Messages | Fast interactive chat |
| direct/google/gemini-3.8-flash | Google Gemini Developer API | Fast multimodal model for text and tools |

Use an explicit conservative **64,000 input token** application ceiling
for every reviewed route, before existing headroom and safety deductions.
Block unknown direct IDs and a user-supplied credential or base override.
A direct chat ID can never resolve an embedding request. Preserve the
free Nemotron embedding model, 2,048 dimensions, provider and fingerprint
for this local profile. No managed embedding cutover or index rewrite.
Keep tasks with separately configured models on their existing routes.
When promoting a new chat default, preserve the prior background
summarizer if its route remains available, unless explicitly pinned.

## Transport and accounting

Adapters live only inside `backend/app/llm/` behind the existing gateway.
Use fixed first-party HTTPS destinations with TLS verification, no redirects,
no environment proxy and no credential in the URL. Preserve cancellation,
timeouts, stream closure, optional tool choice, tool/result pairing, inline
reasoning guards, explicit dispatch accounting and final usage. Do not
publish provider reasoning or signature material. Use stateless calls
and disable server storage where the protocol exposes the option.
Missing price or usage stays unknown. Existing cost ceilings still apply.
Never estimate a vendor invoice from tokens. For Gemini, keep the transcript
prefix through the latest signed tool call intact within a single answer.
New results may still be compacted. When the signed prefix cannot fit, use
the existing context-limit error before issuing a request with missing state. Normalize errors to typed,
sanitized problems and retry only under existing answer policies.

References include the [OpenAI model guide](https://developers.openai.com/api/docs/models),
[Responses guide](https://developers.openai.com/api/docs/guides/migrate-to-responses),
[Anthropic model guide](https://platform.claude.com/docs/en/about-claude/models/overview)
and [Google model guide](https://ai.google.dev/gemini-api/docs/models).

## Release checks

Use offline fixtures for conversations, streaming tools, continuation,
cancellation, transport failures, registry isolation and free embeddings.
Use only synthetic test prompts and bounded outputs in optional provider
checks. Inspect the model catalogs with metadata requests first. Enable
only tested routes in the running local test deployment. Distinguish
untested vendors from passing vendors and retain a rollback path.
No customer content, paid embedding calls, document ingestion or secrets
in test fixtures. Confirm the model picker, no cross-provider fallback,
and unchanged embedding identity after deployment.

## Local test deployment

Start the normal fast stack on a trusted local Docker daemon. The following
PowerShell example assumes OpenAI and Gemini keys already exist in the
current process. Set only keys for vendors you intend to test. The example
sets the new default for the entire deployment. Existing model preferences
and saved conversations still take precedence. Prompts, permitted evidence
and tool results sent to the selected provider can incur charges. Use
synthetic data on this test stack. Operators with daemon access can inspect
the process environment. Keep secrets out of shared env files, shell
history, rendered Compose output, builds and diagnostic bundles.

```powershell
$env:LUMEN_DIRECT_CHAT_MODELS = '["direct/openai/gpt-6-luna","direct/openai/gpt-6.2-sol","direct/openai/gpt-6.3-astra","direct/openai/gpt-6.2-astra","direct/google/gemini-3.8-flash"]'
$env:LUMEN_DIRECT_OPENAI_KEY = $env:OPENAI_API_KEY
$env:LUMEN_DIRECT_GOOGLE_KEY = $env:GEMINI_API_KEY
$stack = @('-p', 'lumen-copilot', '-f', 'docker-compose.yml', '-f', 'docker-compose.fast.yml')
$profileFiles = @('-f', 'docker-compose.direct-chat.yml')
docker compose @stack @profileFiles config --quiet
docker compose @stack @profileFiles up -d --no-deps --wait backend worker
```

To include Anthropic, set `$env:LUMEN_DIRECT_ANTHROPIC_KEY` from an
operator-provided API key and add an exact Anthropic route above to the
JSON list after verifying account access. Never share credentials across
providers. For a single provider, remove every other vendor's IDs and
omit their keys. The gateway does not discover models on the request path.

Sign in and open the model picker in a new chat. Check the first selected
model, then select a second route and test a short synthetic tool exchange.
Compare the embedding model, dimensions and embedding-space fingerprint
with the pre-change values. A direct request cannot enter a tenant failover
chain and a direct provider cannot be used as an automatic fallback. Failed,
blocked and truncated tool responses cannot release pending tool calls.

To roll back, first switch any new saved direct model preferences to a
remaining model. Recreate the backend and worker without the overlay.
Sessions pinned to a removed model require an explicit model change.

```powershell
docker compose @stack up -d --no-deps --wait backend worker
```
