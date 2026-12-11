"""Registry discovery fails loudly on a malformed connector package (#480).

ADR-0009 §1: an unsupported type must never silently no-op. Before #480 the
registry's scan *skipped* any ``connectors/<name>/`` package whose ``CONNECTOR``
was missing or failed the protocol, so a broken connector simply vanished from
``registered_types()`` and the only symptom was a misleading 422
``unsupported_source_type``. Discovery now raises
:class:`MalformedConnectorError`, matching the duplicate-name precedent in the
same function. These tests drive the pure collection step with synthetic
modules — no filesystem package is created.
"""

from __future__ import annotations

from collections.abc import Iterable
from types import ModuleType

import pytest

from app.connectors.base import ConnectorHealth, ConnectorRun, FetchedDoc
from app.connectors.registry import (
    MalformedConnectorError,
    _collect,
    _registry,
    registered_types,
)
from app.domain.entities import Source


class _Good:
    name = "alpha"

    def validate_config(self, config: dict[str, object]) -> dict[str, object]:
        return config

    async def sync(self, source: Source, run: ConnectorRun) -> Iterable[FetchedDoc]:
        return []

    async def health(self, source: Source, run: ConnectorRun) -> ConnectorHealth:
        return ConnectorHealth(healthy=True)


class _MissingHealth:
    name = "alpha"

    def validate_config(self, config: dict[str, object]) -> dict[str, object]:
        return config

    async def sync(self, source: Source, run: ConnectorRun) -> Iterable[FetchedDoc]:
        return []


class _SyncNotAsync(_Good):
    def sync(self, source: Source, run: ConnectorRun) -> Iterable[FetchedDoc]:  # type: ignore[override]
        return []


class _HealthNotCallable(_Good):
    health = 42  # type: ignore[assignment]  # present (passes isinstance) but not callable


class _BlankName(_Good):
    name = ""


def _module(sub_name: str, **attrs: object) -> tuple[str, ModuleType]:
    module = ModuleType(f"app.connectors.{sub_name}")
    for key, value in attrs.items():
        setattr(module, key, value)
    return sub_name, module


def test_conforming_connector_is_registered_by_name() -> None:
    connector = _Good()
    assert _collect([_module("alpha", CONNECTOR=connector)]) == {"alpha": connector}


@pytest.mark.parametrize(
    ("attrs", "reason"),
    [
        pytest.param({}, "no module-level CONNECTOR", id="missing-connector"),
        pytest.param(
            {"CONECTOR": _Good()}, "no module-level CONNECTOR", id="typoed-attribute-name"
        ),
        pytest.param({"CONNECTOR": object()}, "Connector protocol", id="not-a-connector"),
        pytest.param({"CONNECTOR": _MissingHealth()}, "Connector protocol", id="missing-health"),
        pytest.param({"CONNECTOR": _HealthNotCallable()}, "`health`", id="health-not-callable"),
        pytest.param({"CONNECTOR": _SyncNotAsync()}, "`sync` must be async", id="sync-not-async"),
        pytest.param({"CONNECTOR": _BlankName()}, "`name`", id="blank-name"),
    ],
)
def test_malformed_connector_package_raises_naming_the_package(
    attrs: dict[str, object], reason: str
) -> None:
    """The negative case: a broken package is reported, never silently dropped."""
    with pytest.raises(MalformedConnectorError, match=reason) as excinfo:
        _collect([_module("alpha", CONNECTOR=_Good()), _module("broken", **attrs)])
    assert "connectors/broken" in str(excinfo.value)


def test_malformed_connector_error_is_a_runtime_error() -> None:
    """Same family as the duplicate-name error: a build-time programming mistake."""
    assert issubclass(MalformedConnectorError, RuntimeError)


def test_duplicate_connector_name_still_raises() -> None:
    with pytest.raises(RuntimeError, match="duplicate connector name 'alpha'"):
        _collect([_module("alpha", CONNECTOR=_Good()), _module("beta", CONNECTOR=_Good())])


def test_real_registry_still_discovers_the_shipped_connectors() -> None:
    """The shipped packages all conform, so the stricter scan still builds."""
    _registry.cache_clear()
    try:
        assert {"gdrive", "web"} <= registered_types()
    finally:
        _registry.cache_clear()
