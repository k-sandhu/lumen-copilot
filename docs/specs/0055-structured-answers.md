# Structured answers (#953)

The read-only endpoint `POST /api/v1/answers/structured` extracts one record.
The [wire contract](../../contracts/openapi.yaml) defines the request, response
and error types. Specs 0003 and 0004 apply. No new storage or model route is
required.

## Validation before retrieval

Require a nonblank prompt of up to 4,000 characters. Optional `collection_ids`
(Spaces) and `source_ids` each accept 1–20 UUIDs. Intersect both filters with
the caller's permissions. An invisible match is indistinguishable from a miss.
Require 1–3 distinct passages per asserted field, default 1.

Reject unsupported or malformed schemas with 422. The Draft 2020-12 subset
allows 8,192 compact UTF-8 bytes, six schema levels including the root and
64 schema nodes. Every node requires a type and may include a description.

* The root and nested objects declare nonempty properties. Only declared
  fields may appear. Optional keywords are required (declared names only)
  and additionalProperties (false only).
* Arrays specify items and may set minItems and maxItems up to 64.
* Strings, numbers, integers and booleans can also allow null via a two-type
  array. Scalars may specify up to 32 scalar enum values. Strings support
  minLength and maxLength. Numbers and integers support minimum and maximum.
* Reject other keywords including references, regular expressions and composition.

## Evidence and outcomes

Use the configured chat gateway with at most eight permitted passages (first
4,000 characters each). Request JSON data and a map from RFC 6901 pointers
to one-based passage numbers. Validate locally, including nested arrays,
without coercion. Only extract literal values found in every cited excerpt.
Use null for missing or conflicting scalar facts where allowed. A null has
no citation. Omit optional fields when unknown. Refuse records without any
supported facts. The service checks literal support and provenance. Semantic
interpretation and recognizing disagreement across sources remain model tasks.

Allow one fresh attempt after invalid JSON, schema mismatch or insufficient
citations. Never replay or return rejected provider content. Recheck evidence
under current permissions before retry and release. Derive citation IDs and
passage offsets from server records. A refusal returns null data, no citations,
false grounded and schema_valid flags and a fixed reason. A successful record
sets both flags true and refusal_reason to null.

Emit retrieval.query and answer.generated for accepted requests including
refusals. Correlate by request and record the route, schema fingerprint, query
hash, permitted document IDs, model, usage across attempts, timing and outcome.
Exclude raw questions, schemas, excerpts and provider output. Fail closed on
audit failure. Test authentication, scope isolation, revoked evidence, invalid
schemas and responses, citation coverage, repair bounds and audit read-back.
