# 32. Optional hosted web search

- **Status** Proposed for #996, amending the provider choice in [ADR-0014](0014-web-search-provider.md)
- **Decision date** 2026-12-11
- **Owner** `backend/app/search_web/`

## Decision

Keep SearXNG as the default. Offer operator-configured Brave and Tavily clients behind
`WebSearchClient`. The provider receives a public query, the requested result count
and fixed search options. Its credentials travel in headers only. Use POST with JSON
at the documented [Brave](https://api-dashboard.search.brave.com/documentation/services/web-search)
and [Tavily](https://docs.tavily.com/documentation/api-reference/endpoint/search)
HTTPS endpoints to keep queries out of request URLs. Disable redirects and environment
proxy discovery. No provider retry or cross-provider fallback is implicit.

Hosted queries disclose text to an external service and can incur cost.
#996 provides the clients only. The existing default wiring stays untouched.
A subsequent activation change (#1003) requires tenant setup, enabled web mode and
automatic privacy screening (#1006) of the exact query before dispatch. Return
overly specific or unsafe queries to the agent for refinement. A tool call alone
cannot authorize disclosure. No private passages, memory or chat history may
accompany the query. Never send an unscreened query to an external classifier.
Keep tenant throttling, audits, page-fetch restrictions and result visibility in
the existing service and tool layers. Do not configure a hosted client globally.

## Verification contract

- Send a single bounded request per valid search. Reject missing keys, invalid
  limits and blank queries before sending. Restrict requests to at most 20 results
  and 400 characters per query. Respect the Brave limit of 75 words.
  Refuse longer queries without truncating them.
- Enforce the wall-clock deadline through body consumption. Request identity
  encoding and reject compressed or oversized responses to bound decoding.
- Preserve rank, use the same URL validation as the self-hosted client, and
  expose only titles, links, excerpts and verified publication timestamps.
  Both engines can return estimates based on last modification, so these
  transports leave publication unknown. Ignore generated answers,
  raw pages and highlights. Only the existing authorized fetch can produce
  fetched evidence.
- Keep empty success distinct from denied, malformed or throttled responses.
  Propagate cancellation. Do not echo credentials, queries or upstream diagnostics.
- Exercise request and response mapping, failures, cleanup and timing with
  isolated HTTP transports. Live relevance, provider cost, geographic processing
  and service latency remain unmeasured until separately authorized.
