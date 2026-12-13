# Spec 0056 — Scoped passage retrieval

Tracking [#952](https://github.com/k-sandhu/lumen-copilot/issues/952). Permissions
and auditing follow [spec 0004](0004-security-and-domain-invariants.md). Ranked
retrieval uses the shared OpenSearch hybrid search and Postgres evidence reads
from [ADR-0010](../architecture/0010-dedicated-text-search-engine.md).

Authenticated clients post one nonblank query (at most 2,000 characters) to
`/api/v1/retrieval/passages`. Hybrid is the supported mode. Clients compare query
variants by sending separate requests. `top_k` defaults to 10 and accepts 1–100.
Each optional filter accepts at most 100 values. Omission or null leaves the axis
unrestricted, and an empty list matches nothing. Values within an axis are
alternatives. The collection, document, source and connector-type axes
intersect. `space_ids` uses collection IDs and intersects with `collection_ids`
when both are supplied. Connector types match the connected source's type.

Results use the shared hybrid candidate window and preserve exact chunk text,
document ID, chunk ID, inclusive start and exclusive end character offsets,
available page, slide, or sheet locations, and media coordinates. Repeated chunk
IDs or identical document ranges collapse to the first candidate. The hybrid
score stays attached to the evidence. Leg ranks compare lexical and vector
matches within the returned evidence only. A missing leg match has a null rank.
Optional reranking defaults off and uses the configured scorer when available,
with the one-second and twenty-candidate limits in
[spec 0033](0033-retrieval-ranking-experiments.md). Incomplete scoring falls
back to the permitted hybrid order. Rerank rank identifies successfully scored
passages in that order.

Apply tenant, current ACL, scope and publication checks inside retrieval.
Recheck evidence before sending passage text to a scorer and before returning
results, including fallback. Missing, foreign and inaccessible targets have the
same empty response and zero timings. Return only bounded elapsed milliseconds
in 10 ms buckets, with zero for stages without a measurement. Fusion measures
the shared fused engine request, and the lexical and vector measurements are
separate bounded probes. Stages may overlap. Diagnostics contain no engine
payloads, scope-resolution counts, or restricted ranks.

Commit one `retrieval.query` event before acknowledging a valid retrieval,
including an empty result. Include the query hash, surfaced document IDs,
embedding model and citation count. Audit failures fail the request. The audit
never records query text, passage bodies, or unresolved scope IDs.
