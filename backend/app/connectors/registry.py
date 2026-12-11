"""Auto-discovered connector registry (ADR-0008 §3 / ADR-0009 §1).

Scans the ``app.connectors`` package for **subpackages** that expose a
module-level ``CONNECTOR`` implementing the :class:`~app.connectors.base.Connector`
protocol, keyed by the connector's ``name`` (the ``SourceType`` value). Adding a
connector means dropping ``connectors/<name>/`` with a ``CONNECTOR`` — **no edit
to this file** (the same scan pattern as ``api/v1/__init__.py``).

Discovery is lazy + cached: the first lookup imports the subpackages and builds
the map; later lookups are O(1). The map is deterministic (sorted by name) so two
connectors can never silently shadow each other.

Discovery **fails loudly** (#480): every subpackage of ``app.connectors`` is a
connector package, so one whose ``CONNECTOR`` is missing or does not satisfy the
protocol raises :class:`MalformedConnectorError` instead of silently vanishing
from :func:`registered_types` — exactly like the duplicate-name check. A broken
connector is a programming error; dropping it would surface only as a misleading
``unsupported_source_type`` far from the cause (ADR-0009 §1: an unsupported type
never silently no-ops).
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil
from collections.abc import Iterable, Iterator
from functools import lru_cache
from types import ModuleType

from app.connectors.base import CONNECTOR_ATTR, Connector


class UnknownConnectorError(KeyError):
    """No connector is registered for the requested ``type`` (deny by default)."""


class MalformedConnectorError(RuntimeError):
    """A ``connectors/<name>/`` package exposes no valid ``CONNECTOR`` (#480).

    Raised at discovery — a build-time mistake, the same family as the
    duplicate-name ``RuntimeError`` — naming the package and the broken rule.
    """

    def __init__(self, sub_name: str, reason: str) -> None:
        self.sub_name = sub_name
        self.reason = reason
        super().__init__(f"connectors/{sub_name}: {reason}")


def _malformation(candidate: object) -> str | None:
    """Why ``candidate`` is not a usable connector, or ``None`` if it is.

    The runtime-checkable protocol only proves the attributes *exist*; the
    cheap extra checks catch the common slips it lets through (a non-callable
    method, a blocking ``sync``/``health``, a blank ``name``). The full
    behavioural surface stays the conformance kit's job.
    """
    if candidate is None:
        return f"no module-level {CONNECTOR_ATTR} (every connectors/ subpackage must expose one)"
    if not isinstance(candidate, Connector):
        kind = type(candidate).__name__
        return f"{CONNECTOR_ATTR} {kind} does not satisfy the Connector protocol"
    name = getattr(candidate, "name", None)
    if not isinstance(name, str) or not name:
        return f"{CONNECTOR_ATTR}.`name` must be a non-empty string"
    if not callable(getattr(candidate, "validate_config", None)):
        return f"{CONNECTOR_ATTR}.`validate_config` is not callable"
    for method in ("sync", "health"):
        member = getattr(candidate, method, None)
        if not callable(member):
            return f"{CONNECTOR_ATTR}.`{method}` is not callable"
        if not inspect.iscoroutinefunction(member):
            return f"{CONNECTOR_ATTR}.`{method}` must be async"
    return None


def _collect(modules: Iterable[tuple[str, ModuleType]]) -> dict[str, Connector]:
    """Build the ``{name: Connector}`` map from ``(sub_name, module)`` pairs.

    Raises:
        MalformedConnectorError: a package's ``CONNECTOR`` is missing/invalid.
        RuntimeError: two packages claim the same connector ``name``.
    """
    found: dict[str, Connector] = {}
    for sub_name, module in modules:
        candidate = getattr(module, CONNECTOR_ATTR, None)
        reason = _malformation(candidate)
        if reason is not None:
            raise MalformedConnectorError(sub_name, reason)
        assert isinstance(candidate, Connector)  # proven by _malformation  # noqa: S101
        key = candidate.name
        if key in found:
            raise RuntimeError(f"duplicate connector name {key!r} (in {sub_name})")
        found[key] = candidate
    return found


@lru_cache(maxsize=1)
def _registry() -> dict[str, Connector]:
    """Build the ``{name: Connector}`` map by scanning the connectors package.

    Imports each **subpackage** of ``app.connectors`` (connectors live under
    ``connectors/<name>/``) in sorted order, so registration is deterministic,
    and hands them to :func:`_collect`, which raises on a malformed package or
    a duplicate ``name``. A package that fails to import propagates its error.
    """
    import app.connectors as package

    module_names = sorted(
        info.name for info in pkgutil.iter_modules(package.__path__) if info.ispkg
    )

    def _modules() -> Iterator[tuple[str, ModuleType]]:
        for sub_name in module_names:
            yield sub_name, importlib.import_module(f"{package.__name__}.{sub_name}")

    return _collect(_modules())


def get_connector(source_type: str) -> Connector:
    """Return the connector registered for ``source_type``, or raise.

    Raises:
        UnknownConnectorError: no connector is registered for the type. Deny by
            default — an unsupported ``type`` never silently no-ops (the API maps
            it to a 422 ``unsupported_source_type``).
    """
    try:
        return _registry()[source_type]
    except KeyError as exc:
        raise UnknownConnectorError(source_type) from exc


def registered_types() -> frozenset[str]:
    """The set of connector ``type`` values currently discoverable."""
    return frozenset(_registry())


__all__ = [
    "MalformedConnectorError",
    "UnknownConnectorError",
    "get_connector",
    "registered_types",
]
