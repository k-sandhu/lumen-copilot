"""Bounded extractive JSON records and field-level evidence (spec 0055)."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing import Registry

from app.domain.llm import Completion
from app.domain.retrieval import RetrievedPassage

EXCERPT_CHARS = 4000
_SCALARS = ("string", "integer", "number", "boolean")
_KEYWORDS = {
    "object": {"properties", "required", "additionalProperties"},
    "array": {"items", "minItems", "maxItems"},
    "boolean": {"enum"},
    "string": {"enum", "minLength", "maxLength"},
    "integer": {"enum", "minimum", "maximum"},
    "number": {"enum", "minimum", "maximum"},
}

Refusal = Literal[
    "no_evidence", "invalid_output", "insufficient_citations", "evidence_changed", "unavailable"
]


@dataclass(frozen=True)
class StructuredAnswerCitation:
    path: str
    document_id: UUID
    chunk_id: UUID
    char_start: int
    char_end: int


@dataclass(frozen=True)
class Record:
    data: dict[str, Any]
    citations: list[StructuredAnswerCitation]


def _check_node(node: Any, depth: int) -> int:
    """Allow only structural, non-recursive constraints before running the metaschema."""
    if depth > 6 or not isinstance(node, dict):
        raise ValueError
    kind = node.get("type")
    if isinstance(kind, list) and len(kind) == 2 and "null" in kind:
        kind = kind[1] if kind[0] == "null" else kind[0]
        if kind not in _SCALARS:
            raise ValueError
    if not isinstance(kind, str) or kind not in _KEYWORDS:
        raise ValueError
    if node.keys() - _KEYWORDS[kind] - {"type", "description"}:
        raise ValueError
    if kind == "object":
        props = node.get("properties")
        if (
            not isinstance(props, dict)
            or not props
            or node.get("additionalProperties", False) is not False
        ):
            raise ValueError
        required = node.get("required", [])
        if not isinstance(required, list) or any(name not in props for name in required):
            raise ValueError
        return 1 + sum(_check_node(child, depth + 1) for child in props.values())
    if kind == "array":
        if not 0 <= node.get("minItems", 0) <= node.get("maxItems", 64) <= 64:
            raise ValueError
        return 1 + _check_node(node.get("items"), depth + 1)
    if "enum" in node:
        choices = node["enum"]
        if (
            not isinstance(choices, list)
            or not 1 <= len(choices) <= 32
            or any(isinstance(value, dict | list) for value in choices)
        ):
            raise ValueError
    for lower, upper in (("minLength", "maxLength"), ("minimum", "maximum")):
        if lower in node and upper in node and node[lower] > node[upper]:
            raise ValueError
    return 1


def validate_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Validate and close the permitted subset. Never resolve caller references."""
    try:
        encoded = json.dumps(schema, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        if (
            len(encoded.encode()) > 8192
            or schema.get("type") != "object"
            or _check_node(schema, 1) > 64
        ):
            raise ValueError
        Draft202012Validator.check_schema(schema)
    except (ValueError, TypeError, RecursionError, SchemaError):
        raise ValueError("Invalid or unsupported structured answer schema.") from None

    def close(node: dict[str, Any]) -> None:
        if node["type"] == "object":
            node["additionalProperties"] = False
            for child in node["properties"].values():
                close(child)
        elif node["type"] == "array":
            node.setdefault("maxItems", 64)
            close(node["items"])

    closed: dict[str, Any] = json.loads(encoded)
    close(closed)
    return closed


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _claims(value: Any, path: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(value, dict):
        for key, child in value.items():
            token = key.replace("~", "~0").replace("/", "~1")
            yield from _claims(child, f"{path}/{token}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _claims(child, f"{path}/{index}")
    elif value is not None:
        yield path, value


def _supports(value: Any, text: str) -> bool:
    """Extract literals only. Do not accept e.g. 12 from 120 or -12."""
    literal = value if isinstance(value, str) else json.dumps(value)
    if not literal.strip():
        return False
    if isinstance(value, int | float) and not isinstance(value, bool):
        pattern = rf"(?<![\w.+-])(?<!\d,){re.escape(literal)}(?!\w|[.,]\d)"
    else:
        pattern = rf"(?<!\w){re.escape(literal)}(?!\w)"
    return re.search(pattern, text[:EXCERPT_CHARS], re.IGNORECASE) is not None


def check_record(
    reply: Completion,
    schema: dict[str, Any],
    evidence: list[RetrievedPassage],
    minimum: int,
) -> Record | Refusal:
    """Untrusted model IDs are one-based indexes, never document IDs or offsets."""
    if (
        reply.content_filtered
        or reply.finish_reason not in (None, "stop")
        or len(reply.content) > 32768
    ):
        return "invalid_output"
    try:
        envelope = json.loads(reply.content, object_pairs_hook=_unique_object)
        # Also reject non-finite numbers (including overflow) and lone surrogates.
        json.dumps(envelope, allow_nan=False, ensure_ascii=False).encode()
    except (ValueError, RecursionError):
        return "invalid_output"
    if not isinstance(envelope, dict) or envelope.keys() - {"data", "citations"}:
        return "invalid_output"
    data = envelope.get("data")
    if not isinstance(data, dict) or not Draft202012Validator(schema, registry=Registry()).is_valid(
        data
    ):
        return "invalid_output"
    refs = envelope.get("citations")
    claims = dict(_claims(data))
    if not claims or not isinstance(refs, dict) or claims.keys() != refs.keys():
        return "insufficient_citations"
    citations = []
    for path, value in claims.items():
        indexes = refs[path]
        if not isinstance(indexes, list) or not minimum <= len(indexes) <= len(evidence):
            return "insufficient_citations"
        seen = set()
        for index in indexes:
            if type(index) is not int or not 1 <= index <= len(evidence):
                return "insufficient_citations"
            passage = evidence[index - 1]
            if passage.chunk_id in seen or not _supports(value, passage.text):
                return "insufficient_citations"
            seen.add(passage.chunk_id)
            citations.append(
                StructuredAnswerCitation(
                    path,
                    passage.document_id,
                    passage.chunk_id,
                    passage.char_start,
                    passage.char_end,
                )
            )
    return Record(data, citations)
