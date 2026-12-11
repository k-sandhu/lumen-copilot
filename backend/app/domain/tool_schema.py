"""Pure, provider-portable tool schema projection and argument validation."""

from __future__ import annotations

import json
from copy import deepcopy
from functools import lru_cache
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing import Registry


def _object_schema(schema: dict[str, Any]) -> bool:
    types = schema.get("type", [])
    return (
        types == "object"
        or (isinstance(types, list) and "object" in types)
        or "properties" in schema
    )


def _composed(schema: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    """Hoist unconditional allOf property constraints to their shared object.

    Closing separate fragments would forbid their siblings' declared fields.
    Intersections on a shared property remain intersections, not last-wins.
    Non-property constraints remain in allOf and explicit fragment closures
    retain their original scope.
    """
    result = deepcopy(schema)
    if not isinstance(result.get("allOf"), list):
        return result
    properties = dict(result.get("properties", {}))
    required = list(result.get("required", []))
    fragments: list[Any] = []
    object_fragment = False
    for branch in result["allOf"]:
        if not isinstance(branch, dict):
            fragments.append(branch)
            continue
        fragment = _composed(_local_schema(branch, root), root)
        object_fragment = object_fragment or _object_schema(fragment)
        for name, child in fragment.get("properties", {}).items():
            if name in properties:
                properties[name] = {"allOf": [properties[name], child]}
            else:
                properties[name] = child
        required.extend(name for name in fragment.get("required", []) if name not in required)
        # Explicit scoped closure/pattern constraints still need their declarations.
        if not any(
            key in fragment
            for key in ("additionalProperties", "patternProperties", "unevaluatedProperties")
        ):
            fragment.pop("properties", None)
            fragment.pop("required", None)
        if fragment:
            fragments.append(fragment)
    if properties or object_fragment:
        result["properties"] = properties
    if required:
        result["required"] = required
    if fragments:
        result["allOf"] = fragments
    else:
        result.pop("allOf")
    return result


def _closed(
    schema: dict[str, Any],
    root: dict[str, Any] | None = None,
    *,
    strict: bool = False,
    close_object: bool = True,
) -> dict[str, Any]:
    root = root if root is not None else schema
    result = _composed(schema, root)
    for key in ("$defs", "definitions", "properties", "patternProperties"):
        if isinstance(result.get(key), dict):
            result[key] = {
                name: _closed(value, root, strict=strict) if isinstance(value, dict) else value
                for name, value in result[key].items()
            }
    for key in ("items", "not", "if", "then", "else", "contains"):
        if isinstance(result.get(key), dict):
            result[key] = _closed(result[key], root, strict=strict)
    for key in ("anyOf", "oneOf", "allOf", "prefixItems"):
        if isinstance(result.get(key), list):
            result[key] = [
                _closed(value, root, strict=strict, close_object=key != "allOf")
                if isinstance(value, dict)
                else value
                for value in result[key]
            ]
    if strict:
        result.pop("default", None)
    if close_object and _object_schema(result):
        result["additionalProperties"] = False
        if strict:
            properties = result.get("properties", {})
            required = set(result.get("required", []))
            for name, value in list(properties.items()):
                if name not in required:
                    properties[name] = {"anyOf": [value, {"type": "null"}]}
            result["properties"] = properties
            result["required"] = list(properties)
    return result


def strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Close objects and project omitted optional fields as required nullable fields.

    Does not enable provider-native strict mode or mutate local omission defaults.
    """
    if configuration_error := schema_error(schema):
        raise ValueError(configuration_error)
    try:
        return _closed(schema, strict=True)
    except Exception:
        raise ValueError("Tool schema is invalid; ask an administrator to repair it.") from None


def _remote_reference(node: Any) -> bool:
    if isinstance(node, list):
        return any(_remote_reference(value) for value in node)
    if not isinstance(node, dict):
        return False
    for key in ("$ref", "$dynamicRef"):
        ref = node.get(key)
        if isinstance(ref, str) and not ref.startswith("#"):
            return True
    return any(_remote_reference(value) for value in node.values())


#: Values some models put in every optional field they do not mean to use (#773).
_PLACEHOLDERS: tuple[Any, ...] = ("", "null", [])


def legacy_arguments(
    arguments: dict[str, Any], schema: dict[str, Any], *, omit_placeholders: bool = False
) -> dict[str, Any]:
    """Treat provider nulls for optional parameters as the legacy omission default.

    With ``omit_placeholders`` (read-only tools), ``""``, ``"null"`` and ``[]`` in
    an optional field are omitted the same way, unless that field's own ``enum``
    or ``const`` names the value. Required fields keep their exact values.
    """
    # Leave rejected input intact so the runner can finalize its original hash.
    if schema_error(schema) is not None:
        return deepcopy(arguments)
    try:
        return _legacy_arguments(arguments, schema, schema, omit_placeholders)
    except Exception:
        # Invalid local references/configuration must reach validate_arguments,
        # which returns a safe repair message through normal audited finalization.
        return deepcopy(arguments)


def schema_error(schema: dict[str, Any]) -> str | None:
    """Check metadata before projection/normalization can interpret it."""
    if _remote_reference(schema):
        return (
            "Tool schema uses an unsupported remote reference; ask an administrator to repair it."
        )
    if not metaschema_valid(schema):
        return "Tool schema is invalid; ask an administrator to repair it."
    return None


#: Bound on remembered metaschema verdicts (#851). Generous for the static tool
#: registry plus every tenant's MCP schemas; a miss only costs a re-validation.
_METASCHEMA_MEMO_SIZE = 1024


def metaschema_valid(schema: Any) -> bool:
    """Whether ``schema`` passes Draft 2020-12 metaschema validation, memoized (#851).

    ``Draft202012Validator.check_schema`` costs milliseconds per tool schema. Every
    model turn projects every advertised tool (assembly, refit, the pre-dispatch
    estimate and the gateway payload), and every tool call validates its arguments.
    Re-running it each time put tens of milliseconds per projection on the
    time-to-first-token path (#802). The verdict is a pure function of the schema's
    JSON content, so it is remembered under its exact canonical JSON text. A
    schema mutated in place gets a different key and is validated again. Only a
    boolean verdict is cached, never schema or tenant data. A schema without a
    lossless JSON form (non-string keys, tuples, NaN) is validated directly and
    never cached.
    """
    canonical = _canonical_json(schema)
    if canonical is None:
        return _check_metaschema(schema)
    return _metaschema_valid_json(canonical)


def _canonical_json(schema: Any) -> str | None:
    try:
        text = json.dumps(schema, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return None
    # Only a lossless round trip may share a verdict: ``json.dumps`` silently
    # coerces non-string keys and tuples, which would alias distinct schemas.
    return text if json.loads(text) == schema else None


@lru_cache(maxsize=_METASCHEMA_MEMO_SIZE)
def _metaschema_valid_json(canonical: str) -> bool:
    return _check_metaschema(json.loads(canonical))


def _check_metaschema(schema: Any) -> bool:
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        return False
    return True


def _local_schema(node: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    """Resolve local JSON pointers without retrieving external schema resources."""
    visited: set[str] = set()
    while isinstance(ref := node.get("$ref"), str) and ref.startswith("#/"):
        if ref in visited:
            break
        visited.add(ref)
        target: Any = root
        for part in ref[2:].split("/"):
            key = part.replace("~1", "/").replace("~0", "~")
            target = target.get(key) if isinstance(target, dict) else None
        if not isinstance(target, dict):
            break
        node = {**target, **{key: value for key, value in node.items() if key != "$ref"}}
    return node


def _legacy_arguments(
    arguments: dict[str, Any], schema: dict[str, Any], root: dict[str, Any], placeholders: bool
) -> dict[str, Any]:
    result = _legacy_value(arguments, schema, root, placeholders)
    assert isinstance(result, dict)
    return result


def _placeholder(value: Any, schema: Any, root: dict[str, Any]) -> bool:
    if not any(value == item and type(value) is type(item) for item in _PLACEHOLDERS):
        return False
    schema = _local_schema(schema, root) if isinstance(schema, dict) else {}
    # A schema that names the value makes it a real choice, not a placeholder.
    return value not in schema.get("enum", []) and schema.get("const", object()) != value


def _legacy_value(
    value: Any, schema: dict[str, Any], root: dict[str, Any], placeholders: bool = False
) -> Any:
    schema = _composed(_local_schema(schema, root), root)
    result = deepcopy(value)
    if isinstance(result, dict):
        properties = schema.get("properties", {})
        required = set(schema.get("required", []))
        for name, child_value in list(result.items()):
            child = properties.get(name)
            optional = name in properties and name not in required
            if optional and (
                child_value is None or (placeholders and _placeholder(child_value, child, root))
            ):
                result.pop(name)
            elif isinstance(child, dict):
                result[name] = _legacy_value(child_value, child, root, placeholders)
    elif isinstance(result, list):
        items = schema.get("items")
        prefix = schema.get("prefixItems", [])
        for index, item in enumerate(result):
            child = prefix[index] if index < len(prefix) else items
            if isinstance(child, dict):
                result[index] = _legacy_value(item, child, root, placeholders)
    for key in ("anyOf", "oneOf"):
        for branch in schema.get(key, []):
            if not isinstance(branch, dict):
                continue
            candidate = _legacy_value(result, branch, root, placeholders)
            validator = Draft202012Validator(_closed(root), registry=Registry()).evolve(
                schema=_closed(branch, root)
            )
            if validator.is_valid(candidate):
                result = candidate
                break
    return result


def validate_arguments(arguments: dict[str, Any], schema: dict[str, Any]) -> str | None:
    """Return an actionable field path and constraint, never raw values or I/O."""
    if configuration_error := schema_error(schema):
        return configuration_error
    try:
        closed = _closed(schema)
        if not metaschema_valid(closed):
            return "Tool schema is invalid; ask an administrator to repair it."
        errors = list(Draft202012Validator(closed, registry=Registry()).iter_errors(arguments))
    except SchemaError:
        return "Tool schema is invalid; ask an administrator to repair it."
    except Exception:
        # Broken local references (or other invalid provider schema metadata)
        # are tool configuration errors, never an answer-stream exception.
        return "Tool schema reference is invalid; ask an administrator to repair it."
    if not errors:
        return None
    error = min(
        errors, key=lambda item: (tuple(str(p) for p in item.absolute_path), item.validator)
    )
    path = ".".join(str(part) for part in error.absolute_path) or "arguments"
    constraint = error.validator
    if constraint == "required":
        missing = [key for key in error.validator_value if key not in error.instance]
        detail = f"provide required field(s) {', '.join(missing)}"
    elif constraint == "additionalProperties":
        extras = sorted(set(error.instance) - set(error.schema.get("properties", {})))
        if extras:
            path += "." + str(extras[0])[:80]
        detail = "remove unknown properties; use only the advertised fields"
    elif constraint in {
        "type",
        "enum",
        "minimum",
        "maximum",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
    }:
        detail = f"must satisfy {constraint} {error.validator_value}"
    else:
        detail = f"must satisfy {constraint}; check the advertised schema"
    return f"Invalid {path}: {detail}. Correct the arguments and retry."
