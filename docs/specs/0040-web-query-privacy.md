# 40. Privacy checks for public web queries

[Issue #1006](https://github.com/k-sandhu/lumen-copilot/issues/1006) implements
the December 11 decision on privacy for agent-selected web searches. It
extends [ADR-0014](../architecture/0014-web-search-provider.md),
[ADR-0032](../architecture/0032-hosted-web-search.md), and
[spec 0019](0019-web-call-coalescing.md). Existing tenant, session and tool
permissions decide when an agent may use the web. Within an enabled answer,
the agent chooses which queries to submit, whether to combine searches and
when to use other sources. Privacy screening requires no user approval per
query. Each candidate is screened on its own.

## Admission

The server checks the exact candidate after the existing trim of surrounding
whitespace. Run this check locally after tool input validation and before any
cache key, coalescing lookup or provider request. The web service also checks
the outgoing text at the shared dispatch boundary. The same policy applies to
SearXNG and hosted clients, including when a provider is switched. Apply the
same sequence to interactive and scheduled runs and to parallel calls.

- Reject secrets, addresses and sensitive identifiers, internal URLs and
  obvious obfuscation. Normalize text for detection without changing the text
  that would be sent. Treat quoted fragments, disguised labels and mixed
  private and public wording as part of the same candidate.
- Compare against bounded fingerprints of available private excerpts and names
  from the answer's context. Include history, memory and later private tool
  results. The index is per answer and stays in process. A public suffix cannot
  make a private name or copied fragment safe.
- For ambiguous phrasing, require an identifiable public search intent.
  Reject identifying combinations of names, places, narrow dates, numbers or
  private events when their context cannot be established locally. Unsupported
  text or unavailable classification fails closed. A query that passes these
  checks is eligible for dispatch, and no query text is sent to a classifier.

For a denied candidate, return a fixed instruction that asks the agent to
replace identifying details with public topic or source terms. The instruction
never includes a substring from the candidate or its context. Give at most two
refinement instructions across one answer. If a third candidate is denied,
stop web attempts for that answer and tell the agent to continue using
permitted sources. This budget is shared by parallel calls and survives
provider changes. A local failure produces an unavailable outcome. Only the
agent can submit a new candidate.

## Evidence and reporting

Retain a safe outcome and bounded reason in the existing tool audit and trace.
Use server-generated correlation for web calls. Do not export candidates,
blocked text hashes, source fingerprints, or model-supplied correlation values
to telemetry. LLM spans for turns offering or replaying the web search tool
retain structure and usage while omitting prompt and output content, including
when content capture is enabled. Rejected
candidates do not touch the web cache, coalescing map, provider rate limiter or
provider. The user can see that a web attempt was withheld without seeing the
rejected input in operational logs.

Verify both cold and previously cached calls, multiple policies and providers,
parallel and repeated attempts, bounded refinement, response visibility and
the provider- and tool-observability boundaries. Use synthetic public/private
and multilingual examples. Record leaked cases, false blocks, refusals,
refinements, completion outcomes, local p95 and provider calls or billed cost.
Measure fixture behavior separately from live search relevance. Use test
transports and no paid provider requests. The deterministic policy covers the
signals it recognizes and cannot establish that arbitrary prose is public.


## Synthetic verification

The fixture set contains 16 private or ambiguous cases and 13 public cases
across English, Spanish, French, German, Chinese, Japanese and Arabic. The
local policy admitted none of the 16 private or ambiguous cases. It withheld
three public cases. They cover an unqualified topic, a full URL and Arabic
wording outside the supported scripts. The local p95 was about 73 microseconds
over 1,450 checks on the development workstation, including setup of the
temporary private context. This sample does not estimate production traffic
or model latency.

Two scripted refinements reached a fixture provider in one attempt each. A
third sequence exhausted two refinement hints without reaching a provider.
An isolated transport round-trip confirms that a permitted refinement retains
the provider snippet and citation URL after a refusal. Mock SearXNG, Brave and
Tavily calls consumed no paid services. Completion behavior here is driven by
fixtures. Live relevance and the production rate of false blocks are unmeasured.
