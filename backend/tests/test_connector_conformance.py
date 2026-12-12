"""Connector SDK conformance suite (F-CB-5 #456, ADR-0019 §4).

Parametrized over the **real** registry (:func:`registered_types`), so every
connector that exists must pass, and a connector added tomorrow is enrolled the
moment it is discovered — the SDK's "drop in a package, the framework does the
rest" promise with a matching obligation attached.

What is asserted, per connector:

* the base protocol surface (``name`` / ``validate_config`` / ``sync`` /
  ``health``) with the shapes the framework calls;
* **domain types only** (ADR-0004) — statically in the signatures, and
  dynamically over the documents an offline sync really produced;
* **typed errors** — an invalid config raises ``ConnectorConfigError`` with a
  stable ``code``, never a vendor or builtin exception;
* **the ADR-0019 §4 execution-context prohibitions** — an AST scan of the
  connector package: no secrets service, no DB session/repository, no mutable
  module-level state;
* per **declared capability**: a well-formed ``oauth_spec()`` (https endpoints,
  non-empty scopes, non-empty pinned ``allowed_hosts``); ``fetch_changes``
  cursor round-trip + the typed expired-cursor fallback; and ``map_acl``
  fail-closed / pure / never-escalating behaviour.

The second half of the file is the proof that the kit **bites**: synthetic
connectors that break exactly one rule each, asserted to fail with the message
that tells the author what to fix. A kit nobody can see fail is a kit nobody
should trust.

The rules themselves live in ``tests/conformance/`` so both halves apply the
identical check — see ``docs/guides/building-a-connector.md``.
"""

from __future__ import annotations

import ast
import importlib
import textwrap
import uuid
from collections.abc import AsyncIterator, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from app.connectors.base import (
    AclMappingContext,
    ConnectorConfigError,
    ConnectorError,
    ConnectorHealth,
    ConnectorRun,
    CursorExpiredError,
    FetchedDoc,
    FullSyncResult,
    PageIntegrity,
    SyncPage,
    get_fetch_changes,
    get_map_acl,
    get_oauth_spec,
)
from app.connectors.oauth import OAuthSpec
from app.connectors.registry import UnknownConnectorError, get_connector, registered_types
from app.domain.entities import Source
from tests.conformance import kit
from tests.conformance.harnesses import ConnectorHarness, harness_for, harness_names
from tests.conformance.prohibitions import (
    ALLOWED_DEPLOYMENT_CONFIG,
    FORBIDDEN_SETTINGS,
    Violation,
    check_execution_context_prohibitions,
    check_registry_enrollment,
    connector_package_names,
    connector_package_path,
    packages_under,
    scan_package,
)

# Every connector the registry discovers — the suite is parametrized over the
# real thing, never a curated list (a curated list is how a connector skips).
CONNECTOR_TYPES = sorted(registered_types())

# The registry's exact package universe (same pkgutil scan it performs). The
# structural rules run over THIS, not over the registry keys: a package the
# registry silently skipped still has to be scanned, or a malformed connector
# escapes every check by failing to enroll.
CONNECTOR_PACKAGES = connector_package_names()


@pytest.fixture(params=CONNECTOR_TYPES)
def harness(request: pytest.FixtureRequest) -> ConnectorHarness:
    return harness_for(str(request.param))


# --- enrollment: the kit sees every connector ON DISK, not just enrolled ones -


def test_registry_is_non_empty() -> None:
    """Guard against a vacuous pass: a broken registry would make every
    parametrized test below disappear rather than fail."""
    assert CONNECTOR_TYPES, "the connector registry discovered nothing — the kit would be vacuous"
    assert {"web", "gdrive"} <= set(CONNECTOR_TYPES)


def _load_connector(package: str) -> object | None:
    """Import a connector package and hand back its own ``CONNECTOR``."""
    import importlib

    module = importlib.import_module(f"app.connectors.{package}")
    return getattr(module, "CONNECTOR", None)


def _resolve_registered(name: str) -> object | None:
    """What the registry actually enrolled under ``name`` (or nothing)."""
    try:
        return get_connector(name)
    except UnknownConnectorError:
        return None


def _check_surface(candidate: object, package: str) -> None:
    kit.check_protocol_surface(candidate, expected_name=package)


def test_every_connector_package_enrolls_in_the_registry() -> None:
    """Every connector package's **own** ``CONNECTOR`` is what enrolled.

    The hole this closes: ``registry._registry()`` *skips* a ``CONNECTOR`` that
    fails the runtime protocol check instead of raising. A newly dropped
    connector missing (say) ``health`` is therefore absent from
    ``registered_types()`` — so a suite parametrized over the registry passes
    green while the connector the author just added was never tested at all.

    Name-membership is not enough to close it: a key can be present because a
    *different* package claimed that ``name``, and a package whose ``CONNECTOR``
    is junk passes as soon as its directory name happens to be a registry key.
    So the check is on the object — conforming, named for its directory, and
    **identical** to what the registry resolved.
    """
    check_registry_enrollment(
        CONNECTOR_PACKAGES,
        load=_load_connector,
        resolve=_resolve_registered,
        check_surface=_check_surface,
    )


def test_enrollment_sees_the_real_connectors() -> None:
    """Anti-vacuity: the universe must contain the connectors we know exist."""
    assert {"web", "gdrive"} <= set(CONNECTOR_PACKAGES)


def test_package_universe_adds_no_conventions_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The discovery rule must not add conventions the registry does not have.

    ``registry._registry()`` scans **every** subpackage, ``_``-prefixed included.
    A scan of ours that skipped them would leave a blind spot with a specific
    exploit: a conforming ``_alias`` registering under ``name="foo"`` satisfies
    the registry key while a malformed ``foo/`` goes unexamined.

    The property under test is *ours* — "``packages_under`` filters nothing" —
    so ``pkgutil`` is stubbed rather than exercised. An earlier version of this
    test built a real directory tree and asserted what ``pkgutil`` made of it;
    that passed alone and failed inside the full suite, because it was really
    asserting filesystem/import-machinery behaviour rather than the wrapper's
    one job. A hermetic stub cannot drift like that, and it still fails the
    moment someone adds a name filter here.
    """
    import pkgutil

    fake = [
        pkgutil.ModuleInfo(None, "_alias", True),
        pkgutil.ModuleInfo(None, "foo", True),
        pkgutil.ModuleInfo(None, "not_a_package", False),
    ]
    monkeypatch.setattr(pkgutil, "iter_modules", lambda _paths: iter(fake))
    # Subpackages only (the registry's `if info.ispkg`), and no name filtering.
    assert packages_under(["/nowhere"]) == ["_alias", "foo"]


def test_package_universe_matches_the_registrys_own_scan() -> None:
    """And on the real package, our universe equals the registry's, exactly."""
    import pkgutil

    import app.connectors as connectors_package

    assert CONNECTOR_PACKAGES == sorted(
        info.name for info in pkgutil.iter_modules(connectors_package.__path__) if info.ispkg
    )


def test_every_registered_connector_has_a_harness() -> None:
    """A connector may not opt out of conformance by omitting its fixtures."""
    missing = sorted(set(CONNECTOR_TYPES) - harness_names())
    assert not missing, (
        f"registered connector(s) {missing} have no conformance harness — add one in "
        "backend/tests/conformance/harnesses.py (see docs/guides/building-a-connector.md)"
    )


@pytest.mark.parametrize("name", CONNECTOR_TYPES)
def test_harness_supplies_every_fixture_its_capabilities_require(name: str) -> None:
    """Nor by leaving a fixture unset so a rule quietly checks less.

    Optional fixtures are how a conformance kit rots: a rule that takes one and
    skips its strongest assertion when it is absent reads as a pass. The
    obligation is derived from the *connector's* declared capabilities, so it
    cannot be dodged from the harness side.
    """
    kit.check_harness_completeness(
        harness_for(name), kit.declared_capabilities(get_connector(name)), connector_name=name
    )


# --- base protocol -----------------------------------------------------------


@pytest.mark.parametrize("name", CONNECTOR_TYPES)
def test_protocol_surface(name: str) -> None:
    """``name`` / ``validate_config`` / ``sync`` / ``health`` in the right shapes."""
    kit.check_protocol_surface(get_connector(name), expected_name=name)


@pytest.mark.parametrize("name", CONNECTOR_TYPES)
def test_signatures_expose_domain_types_only(name: str) -> None:
    """ADR-0004: no vendor/SDK type appears in a protocol signature."""
    kit.check_domain_types_only(get_connector(name))


def test_invalid_config_raises_typed_error(harness: ConnectorHarness) -> None:
    """INV-8: a bad config is a typed ``ConnectorConfigError`` with a stable code."""
    connector = get_connector(harness.name)
    assert harness.invalid_configs, (
        f"harness for {harness.name!r} declares no invalid config — the typed-error "
        "rule cannot be proven without at least one rejectable input"
    )
    for bad in harness.invalid_configs:
        kit.check_typed_config_error(connector, bad, connector_name=harness.name)


def test_valid_config_round_trips(harness: ConnectorHarness) -> None:
    """``validate_config`` returns the portable JSON config to persist."""
    kit.check_valid_config_round_trip(
        get_connector(harness.name), harness.valid_config, connector_name=harness.name
    )


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(httpx.URL("https://example.test"), id="vendor-url"),
        pytest.param({1: "value"}, id="nested-non-string-key"),
        pytest.param(("value",), id="tuple"),
        pytest.param({"value"}, id="set"),
        pytest.param(b"value", id="bytes"),
        pytest.param(float("nan"), id="nan"),
        pytest.param(float("inf"), id="infinity"),
        pytest.param(float("-inf"), id="negative-infinity"),
    ],
)
def test_r7_config_rejects_nested_non_json_values(value: object) -> None:
    class NormalizingConnector:
        def validate_config(self, config: dict[str, object]) -> dict[str, object]:
            return {"options": [{"nested": value}]}

    with pytest.raises(AssertionError, match="portable JSON"):
        kit.check_valid_config_round_trip(NormalizingConnector(), {}, connector_name="synthetic")


def test_r7_config_round_trip_returns_normalized_portable_json() -> None:
    normalized = {"url": "https://example.test/", "options": [None, True, 3, 1.5, {"x": []}]}

    class NormalizingConnector:
        def validate_config(self, config: dict[str, object]) -> dict[str, object]:
            assert config == {"url": "https://example.test"}
            return normalized

    stored = kit.check_valid_config_round_trip(
        NormalizingConnector(), {"url": "https://example.test"}, connector_name="synthetic"
    )
    assert stored == normalized


def test_r7_harness_source_uses_normalized_config(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from app.connectors import registry

    harness = harness_for("web")
    normalized = {"url": "https://example.test/", "mode": "page"}
    seen = []

    def validate(config: dict[str, object]) -> dict[str, object]:
        seen.append(config)
        return normalized

    monkeypatch.setattr(
        registry, "get_connector", lambda _name: SimpleNamespace(validate_config=validate)
    )
    source = harness.source()
    assert seen == [harness.valid_config]
    assert source.config == normalized
    assert source.config is not normalized


def test_r7_guide_oauth_example_obeys_settings_seal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Execute and scan the actual worked example with hypothetical Acme fields."""
    from types import SimpleNamespace

    from app.core import config
    from tests.conformance import prohibitions

    guide = Path(__file__).resolve().parents[2] / "docs/guides/building-a-connector.md"
    section = guide.read_text(encoding="utf-8").split("endpoints and registration only:", 1)[1]
    example = section.split("```python", 1)[1].split("```", 1)[0]
    monkeypatch.setattr(
        config,
        "get_settings",
        lambda: SimpleNamespace(acme_oauth_client_id="client", acme_oauth_client_secret="secret"),
    )
    monkeypatch.setattr(
        prohibitions,
        "ALLOWED_DEPLOYMENT_CONFIG",
        ALLOWED_DEPLOYMENT_CONFIG | {"acme_oauth_client_id", "acme_oauth_client_secret"},
    )
    assert scan_package(_write_package(tmp_path, example)) == []
    namespace: dict[str, Any] = {"OAuthSpec": OAuthSpec}
    exec(compile(example, str(guide), "exec"), namespace)
    spec = namespace["AcmeConnector"].oauth_spec()
    assert spec.client_id == "client" and spec.client_secret == "secret"
    kit.check_oauth_spec(spec, connector_name="acme")


async def test_sync_returns_domain_documents(
    harness: ConnectorHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dynamic half of ADR-0004: a real offline sync yields FetchedDocs only.

    Also pins the §2 write-mode derivation at its source: a ``map_acl``-declaring
    connector must attach a :class:`SourceAcl` to every document it emits,
    because that presence is what makes the framework write the document
    ``acl_enforced=true`` — the mode is structural, never defaulted, so a
    document that arrives without a mirror would silently fall back to the
    owner/grants leg that must not apply to connector content.
    """
    connector = get_connector(harness.name)
    async with harness.run(monkeypatch) as run:
        result = await connector.sync(harness.source(), run)
    docs = list(result)
    assert docs, f"connector {harness.name!r}: the harness sync produced no documents"
    kit.check_domain_documents(docs, connector_name=harness.name, where="sync()")

    if get_map_acl(connector) is not None:
        unmirrored = [d.title for d in docs if d.acl is None]
        assert not unmirrored, (
            f"connector {harness.name!r} declares map_acl but emitted document(s) "
            f"{unmirrored} with no SourceAcl — the acl_enforced write mode is derived "
            "from the mirror's presence (ADR-0019 §2); an unmirrored document would be "
            "written under the owner/grants leg that must not apply to connector content"
        )


async def test_health_returns_domain_probe(
    harness: ConnectorHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``health`` answers a ``ConnectorHealth``, never raises a vendor error."""
    connector = get_connector(harness.name)
    async with harness.run(monkeypatch) as run:
        health = await connector.health(harness.source(), run)
    kit.check_health_result(health, connector_name=harness.name)


# --- typed errors beyond config (ADR-0009 §1 / ADR-0004) ---------------------


async def test_sync_fault_is_a_typed_connector_error(
    harness: ConnectorHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider fault during ``sync`` surfaces as ``ConnectorError`` + code.

    The config rule alone does not satisfy "typed ConnectorError mapping": the
    faults a connector actually meets are 5xx responses and dropped connections,
    and a leaked ``httpx.HTTPError`` there becomes a 500 with vendor detail
    rather than a recorded, safe ``last_error``.
    """
    assert harness.sync_fault_code, (
        f"harness for {harness.name!r} declares no sync_fault_code — 'stable' is only "
        "provable against a pinned expected value"
    )
    async with harness.faulting_run(monkeypatch) as run:
        await kit.check_typed_sync_fault(
            get_connector(harness.name),
            source=harness.source(),
            run=run,
            connector_name=harness.name,
            expected_code=harness.sync_fault_code,
        )


async def test_health_reports_a_fault_instead_of_raising(
    harness: ConnectorHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreachable provider is an unhealthy probe, not an exception."""
    async with harness.faulting_run(monkeypatch) as run:
        await kit.check_health_reports_fault(
            get_connector(harness.name),
            source=harness.source(),
            run=run,
            connector_name=harness.name,
        )


async def test_changes_fault_is_typed_and_not_cursor_expiry(
    harness: ConnectorHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transient replay fault is a ``ConnectorError``, never ``CursorExpiredError``.

    Collapsing the two would make the framework discard a still-valid resume
    point on every transient 500 and re-enumerate the whole corpus.
    """
    connector = get_connector(harness.name)
    fetch_changes = get_fetch_changes(connector)
    if fetch_changes is None:
        pytest.skip(f"{harness.name} declares no fetch_changes capability")
    assert harness.fault_cursor is not None, (
        f"harness for {harness.name!r} declares fetch_changes but no fault_cursor — "
        "the typed-fault rule needs a replay that fails for an ordinary reason"
    )
    assert harness.changes_fault_code, (
        f"harness for {harness.name!r} declares fetch_changes but no changes_fault_code "
        "— without it the stable-code rule degrades to 'the code did not vary', which "
        "is not the guarantee this kit claims"
    )
    async with harness.run(monkeypatch) as run:
        await kit.check_typed_changes_fault(
            fetch_changes,
            source=harness.source(),
            cursor=harness.fault_cursor,
            run=run,
            connector_name=harness.name,
            expected_code=harness.changes_fault_code,
        )


# --- execution-context prohibitions (ADR-0019 §4) ----------------------------


@pytest.mark.parametrize("name", CONNECTOR_PACKAGES)
def test_execution_context_prohibitions(name: str) -> None:
    """No vault, no Lumen DB/infra, no mutable module state — pinned structurally.

    The ADR's own words: *"connectors never read the vault, the DB, or mutable
    module state; the conformance kit pins these prohibitions"*. Behavioural
    tests cannot prove this (a connector that resolves its own credential passes
    every green path), so the check is an AST scan of the whole package.

    Parametrized over the **package universe**, not the registry keys: a package
    the registry silently skipped still has to be scanned, or a malformed
    connector escapes every structural rule simply by failing to enroll.
    """
    check_execution_context_prohibitions(connector_package_path(name))


# --- capability: oauth_spec --------------------------------------------------


@pytest.mark.parametrize("name", CONNECTOR_TYPES)
def test_oauth_spec_is_wellformed(name: str) -> None:
    """A declared OAuth capability pins https endpoints, scopes, and its hosts."""
    spec = get_oauth_spec(get_connector(name))
    if spec is None:
        pytest.skip(f"{name} declares no oauth_spec capability")
    kit.check_oauth_spec(spec, connector_name=name)


def test_at_least_one_connector_declares_each_capability() -> None:
    """Sanity: the capability rules are not all skipping into a vacuum."""
    declared: dict[str, list[str]] = {"oauth_spec": [], "fetch_changes": [], "map_acl": []}
    for name in CONNECTOR_TYPES:
        for capability in kit.declared_capabilities(get_connector(name)):
            declared[capability].append(name)
    unproven = sorted(c for c, names in declared.items() if not names)
    assert not unproven, f"no registered connector declares {unproven} — those rules prove nothing"


# --- capability: fetch_changes (ADR-0019 §3) ---------------------------------


async def test_cursor_round_trip(
    harness: ConnectorHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Page shape + the cursor a connector emits is a cursor it takes back."""
    connector = get_connector(harness.name)
    fetch_changes = get_fetch_changes(connector)
    if fetch_changes is None:
        pytest.skip(f"{harness.name} declares no fetch_changes capability")
    assert harness.start_cursor is not None, (
        f"harness for {harness.name!r} declares fetch_changes but no start_cursor — "
        "the §3 cursor contract cannot be exercised without a replay fixture"
    )
    async with harness.run(monkeypatch) as run:
        await kit.check_cursor_round_trip(
            fetch_changes,
            source=harness.source(),
            cursor=harness.start_cursor,
            run=run,
            connector_name=harness.name,
        )


async def test_expired_cursor_falls_back(
    harness: ConnectorHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An invalid/expired cursor raises the typed signal before any page."""
    connector = get_connector(harness.name)
    fetch_changes = get_fetch_changes(connector)
    if fetch_changes is None:
        pytest.skip(f"{harness.name} declares no fetch_changes capability")
    assert harness.expired_cursor is not None, (
        f"harness for {harness.name!r} declares fetch_changes but no expired_cursor "
        "fixture — the clear-and-full-resync fallback is part of the contract"
    )
    async with harness.run(monkeypatch) as run:
        await kit.check_expired_cursor_fallback(
            fetch_changes,
            source=harness.source(),
            cursor=harness.expired_cursor,
            run=run,
            connector_name=harness.name,
        )


async def test_container_change_produces_a_cascade_scope(
    harness: ConnectorHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A container permission change really emits ``stale_scope_ids`` (§3).

    Providers do not emit one change per descendant, so this field is the ONLY
    way the framework learns which documents a folder-level permission change
    affected. A connector that stays silent leaves every descendant's mirror
    fresh after a revocation — a fail-open the type checks alone cannot see.
    """
    fetch_changes = get_fetch_changes(get_connector(harness.name))
    if fetch_changes is None or harness.cascade_cursor is None:
        pytest.skip(f"{harness.name} declares no container-cascade scenario")
    async with harness.run(monkeypatch) as run:
        await kit.check_cascade_signal(
            fetch_changes,
            source=harness.source(),
            cursor=harness.cascade_cursor,
            run=run,
            connector_name=harness.name,
            expected_scope=harness.cascade_scope_id,
        )


async def test_unprovable_page_produces_incomplete_integrity(
    harness: ConnectorHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page whose effects cannot be proven really reports ``INCOMPLETE`` (§3)."""
    fetch_changes = get_fetch_changes(get_connector(harness.name))
    if fetch_changes is None or harness.incomplete_cursor is None:
        pytest.skip(f"{harness.name} declares no unprovable-page scenario")
    async with harness.run(monkeypatch) as run:
        await kit.check_incomplete_signal(
            fetch_changes,
            source=harness.source(),
            cursor=harness.incomplete_cursor,
            run=run,
            connector_name=harness.name,
        )


def test_the_cascade_signals_are_proven_by_someone() -> None:
    """Anti-vacuity: both §3 cascade scenarios must be exercised by a connector.

    They are optional per connector (a source with no containers has no cascade
    to emit), but if *no* registered connector declares them the two rules above
    would skip into a vacuum and prove nothing.
    """
    cascade = [n for n in CONNECTOR_TYPES if harness_for(n).cascade_cursor is not None]
    incomplete = [n for n in CONNECTOR_TYPES if harness_for(n).incomplete_cursor is not None]
    assert cascade, "no connector harness exercises stale_scope_ids production (ADR-0019 §3)"
    assert incomplete, "no connector harness exercises integrity=INCOMPLETE production"


# --- capability: map_acl (ADR-0019 §2) ---------------------------------------


def test_map_acl_fails_closed(harness: ConnectorHarness) -> None:
    """Unknown/empty input grants nobody."""
    map_acl = get_map_acl(get_connector(harness.name))
    if map_acl is None:
        pytest.skip(f"{harness.name} declares no map_acl capability")
    assert harness.acl_context is not None
    kit.check_map_acl_fail_closed(map_acl, harness.acl_context, connector_name=harness.name)


def test_map_acl_is_pure(harness: ConnectorHarness) -> None:
    """Deterministic over the frozen snapshot, no I/O, snapshot left untouched."""
    map_acl = get_map_acl(get_connector(harness.name))
    if map_acl is None:
        pytest.skip(f"{harness.name} declares no map_acl capability")
    assert harness.acl_context is not None and harness.acl_cases
    for case in harness.acl_cases:
        kit.check_map_acl_purity(
            map_acl, harness.acl_context, case.raw, connector_name=harness.name
        )


def test_map_acl_never_escalates(harness: ConnectorHarness) -> None:
    """INV-2 at conformance level: the mirror only ever narrows the source's list."""
    map_acl = get_map_acl(get_connector(harness.name))
    if map_acl is None:
        pytest.skip(f"{harness.name} declares no map_acl capability")
    assert harness.acl_context is not None
    assert harness.acl_cases, (
        f"harness for {harness.name!r} declares map_acl but no ACL cases — the "
        "never-escalate property needs at least one source fixture to be a subset of"
    )
    for case in harness.acl_cases:
        kit.check_map_acl_never_escalates(
            map_acl, harness.acl_context, case, connector_name=harness.name
        )


# =============================================================================
# The kit bites — synthetic offenders, one broken rule each.
# =============================================================================

_NOW = datetime(2026, 7, 18, tzinfo=UTC)
_CTX = AclMappingContext(email_to_user_id={"alice@acme.test": uuid.uuid4()}, evaluated_at=_NOW)


class _GoodConnector:
    """A minimal conformant connector — the control for the offenders below."""

    name = "synthetic"

    def validate_config(self, config: dict[str, object]) -> dict[str, object]:
        if not config.get("ok"):
            raise ConnectorConfigError("needs ok", code="invalid_synthetic")
        return {"ok": True}

    async def sync(self, source: Source, run: ConnectorRun) -> Iterable[FetchedDoc]:
        return [FetchedDoc(title="t", text="x", url="https://example.test/x")]

    async def health(self, source: Source, run: ConnectorRun) -> ConnectorHealth:
        return ConnectorHealth(healthy=True)


def test_control_connector_passes_the_kit() -> None:
    """The offenders below differ from this one by exactly one broken rule."""
    kit.check_protocol_surface(_GoodConnector(), expected_name="synthetic")
    kit.check_domain_types_only(_GoodConnector())
    kit.check_typed_config_error(_GoodConnector(), {}, connector_name="synthetic")


class _MissingHealthConnector:
    """Base protocol incomplete — the capability-method omission case."""

    name = "synthetic"

    def validate_config(self, config: dict[str, object]) -> dict[str, object]:
        return config

    async def sync(self, source: Source, run: ConnectorRun) -> Iterable[FetchedDoc]:
        return []


def test_kit_bites_missing_protocol_method() -> None:
    with pytest.raises(AssertionError, match=r"missing `health`"):
        kit.check_protocol_surface(_MissingHealthConnector(), expected_name="synthetic")


class _SyncSyncConnector(_GoodConnector):
    """``sync`` is not awaitable — the framework awaits it."""

    def sync(self, source: Source, run: ConnectorRun) -> Iterable[FetchedDoc]:  # type: ignore[override]
        return []


def test_kit_bites_non_async_sync() -> None:
    with pytest.raises(AssertionError, match=r"`sync` must be `async def`"):
        kit.check_protocol_surface(_SyncSyncConnector(), expected_name="synthetic")


class _ExtraRequiredKwargConnector(_GoodConnector):
    """Names the right positionals, but the framework's call cannot bind.

    ``sync(source, run)`` raises ``TypeError`` at runtime because ``required``
    has no default — a name-only signature comparison waves this through.
    """

    async def sync(  # type: ignore[override]
        self, source: Source, run: ConnectorRun, *, required: str
    ) -> Iterable[FetchedDoc]:
        return []


def test_kit_bites_unbindable_signature() -> None:
    with pytest.raises(AssertionError, match=r"does not bind against this signature"):
        kit.check_protocol_surface(_ExtraRequiredKwargConnector(), expected_name="synthetic")


class _WrongSignatureConnector(_GoodConnector):
    """``sync`` builds its own context instead of taking the framework's."""

    async def sync(self, source: Source) -> Iterable[FetchedDoc]:  # type: ignore[override]
        return []


def test_kit_bites_wrong_signature() -> None:
    with pytest.raises(AssertionError, match=r"the execution context is framework-supplied"):
        kit.check_protocol_surface(_WrongSignatureConnector(), expected_name="synthetic")


class _VendorLeakConnector(_GoodConnector):
    """Returns the vendor's own response objects (the ADR-0004 leak)."""

    async def sync(self, source: Source, run: ConnectorRun) -> list[httpx.Response]:  # type: ignore[override]
        return []


def test_kit_bites_vendor_type_in_signature() -> None:
    with pytest.raises(AssertionError, match=r"httpx\.Response"):
        kit.check_domain_types_only(_VendorLeakConnector())


class _VendorErrorConnector(_GoodConnector):
    """Lets a builtin/vendor exception escape ``validate_config``."""

    def validate_config(self, config: dict[str, object]) -> dict[str, object]:
        raise ValueError("bad url")


def test_kit_bites_untyped_config_error() -> None:
    with pytest.raises(AssertionError, match=r"never a vendor/builtin exception"):
        kit.check_typed_config_error(_VendorErrorConnector(), {}, connector_name="synthetic")


class _CodelessErrorConnector(_GoodConnector):
    """Typed error, but no stable ``code`` for the API to surface."""

    def validate_config(self, config: dict[str, object]) -> dict[str, object]:
        raise ConnectorConfigError("nope", code="")


def test_kit_bites_codeless_config_error() -> None:
    with pytest.raises(AssertionError, match=r"carries no usable `code`"):
        kit.check_typed_config_error(_CodelessErrorConnector(), {}, connector_name="synthetic")


class _WhitespaceCodeConnector(_GoodConnector):
    """A code that is non-empty and still not a discriminator."""

    def validate_config(self, config: dict[str, object]) -> dict[str, object]:
        raise ConnectorConfigError("nope", code=" ")


def test_kit_bites_whitespace_config_error_code() -> None:
    """Truthiness is not the bar: `" "` branches nothing and searches to nothing."""
    with pytest.raises(AssertionError, match=r"carries no usable `code`"):
        kit.check_typed_config_error(_WhitespaceCodeConnector(), {}, connector_name="synthetic")


@pytest.mark.parametrize(
    "code,expected",
    [
        pytest.param(" ", r"carries no usable `code`", id="blank"),
        pytest.param("  drive_api_error  ", r"padded code", id="padded"),
        pytest.param("Drive_API_Error", r"not a\s+lowercase snake", id="uppercase"),
        pytest.param("drive api error", r"not a\s+lowercase snake", id="spaces"),
        pytest.param("drive-api-error", r"not a\s+lowercase snake", id="hyphens"),
        pytest.param("2fast", r"not a\s+lowercase snake", id="leading-digit"),
    ],
)
async def test_kit_bites_malformed_fault_codes(code: str, expected: str) -> None:
    """The repo's own convention, enforced: lowercase snake_case, unpadded."""

    class _Malformed(_GoodConnector):
        async def sync(self, source: Source, run: ConnectorRun) -> Iterable[FetchedDoc]:
            raise ConnectorError("provider is unwell", code=code)

    with pytest.raises(AssertionError, match=expected):
        await kit.check_typed_sync_fault(
            _Malformed(), source=_stub_source(), run=None, connector_name="synthetic"
        )


# RFC 7644 §3.12 mandates camelCase ``scimType`` error keywords on SCIM 2.0
# error responses. Exempt only these three wire-standard tokens in
# ``app/services/scim_service.py`` so every other ``code="..."`` literal across
# ``backend/app/`` stays strictly lowercase snake_case.
_RFC7644_SCIM_ERROR_CODES = frozenset({"invalidFilter", "invalidSyntax", "invalidValue"})


def test_code_token_matches_every_code_the_repo_already_uses() -> None:
    """The pattern is the repo's convention, not a new rule invented here.

    If this fails, either a new code broke the convention or the kit invented a
    stricter one — both are worth stopping for.
    """
    import re as _re
    from pathlib import Path as _Path

    app_root = _Path(__file__).resolve().parent.parent / "app"
    scim_service = app_root / "services" / "scim_service.py"
    literals: set[str] = set()
    for path in app_root.rglob("*.py"):
        matches = _re.findall(r'code="([^"]*)"', path.read_text(encoding="utf-8"))
        if path == scim_service:
            matches = [m for m in matches if m not in _RFC7644_SCIM_ERROR_CODES]
        literals.update(matches)
    assert literals, "found no code= literals — the convention check would be vacuous"
    offenders = sorted(c for c in literals if not kit.CODE_TOKEN.match(c))
    assert not offenders, (
        f"these existing codes do not match {kit.CODE_TOKEN.pattern}: {offenders} — "
        "the kit's token rule must describe the repo's convention, not impose a new one"
    )


def test_kit_bites_whitespace_harness_fault_code() -> None:
    """The same defect on the declaring side: a blank code pins nothing."""
    with pytest.raises(AssertionError, match=r"carries no usable `code`"):
        kit.check_harness_completeness(
            _PartialHarness(changes_fault_code=" "),
            frozenset({"fetch_changes"}),
            connector_name="synthetic",
        )


class _PermissiveConfigConnector(_GoodConnector):
    """Accepts everything — the request-path gate that never closes."""

    def validate_config(self, config: dict[str, object]) -> dict[str, object]:
        return dict(config)


def test_kit_bites_config_that_accepts_anything() -> None:
    with pytest.raises(AssertionError, match=r"was accepted"):
        kit.check_typed_config_error(_PermissiveConfigConnector(), {}, connector_name="synthetic")


@pytest.mark.parametrize(
    "spec,expected",
    [
        (
            OAuthSpec(
                authorize_url="http://provider.test/authorize",
                token_url="https://provider.test/token",
                scopes=("read",),
                client_id="c",
                client_secret="s",
                allowed_hosts=("provider.test",),
            ),
            r"must be https",
        ),
        (
            OAuthSpec(
                authorize_url="https://provider.test/authorize",
                token_url="https://provider.test/token",
                scopes=(),
                client_id="c",
                client_secret="s",
                allowed_hosts=("provider.test",),
            ),
            r"scopes must be a non-empty tuple",
        ),
        (
            OAuthSpec(
                authorize_url="https://provider.test/authorize",
                token_url="https://provider.test/token",
                scopes=("read",),
                client_id="c",
                client_secret="s",
                allowed_hosts=(),
            ),
            r"allowed_hosts is empty",
        ),
        (
            OAuthSpec(
                authorize_url="https://provider.test/authorize",
                token_url="https://tokens.provider.test/token",
                scopes=("read",),
                client_id="c",
                client_secret="s",
                allowed_hosts=("provider.test",),
            ),
            r"not in allowed_hosts",
        ),
        (
            OAuthSpec(
                authorize_url="https://provider.test/authorize",
                token_url="https://provider.test/token",
                scopes=("read",),
                client_id="c",
                client_secret="s",
                allowed_hosts=("https://provider.test/",),
            ),
            r"must be a bare lowercase hostname",
        ),
    ],
)
def test_kit_bites_malformed_oauth_spec(spec: OAuthSpec, expected: str) -> None:
    with pytest.raises(AssertionError, match=expected):
        kit.check_oauth_spec(spec, connector_name="synthetic")


def test_kit_bites_userinfo_smuggled_endpoint() -> None:
    """The real bypass: the URL *reads* as good.test, the client dials evil.test.

    ``allowed_hosts`` here is deliberately a clean, bare ``evil.test`` — so the
    host-shape rule is satisfied and the *only* thing that can catch this is the
    userinfo rejection. (A naive check that finds the host by splitting on
    ``://`` and ``/`` would read ``good.test@evil.test`` and never notice.)
    """
    spec = OAuthSpec(
        authorize_url="https://good.test@evil.test/authorize",
        token_url="https://good.test@evil.test/token",
        scopes=("read",),
        client_id="c",
        client_secret="s",
        allowed_hosts=("evil.test",),
    )
    with pytest.raises(AssertionError, match=r"carries userinfo"):
        kit.check_oauth_spec(spec, connector_name="synthetic")


def test_kit_bites_decorated_allowed_host_entry() -> None:
    """The other half: a host entry that is not a bare hostname pins nothing.

    The guard compares entries verbatim against the request's casefolded host,
    so ``"good.test@evil.test"`` in the allowlist matches no real request — the
    pin silently becomes a no-op.
    """
    spec = OAuthSpec(
        authorize_url="https://provider.test/authorize",
        token_url="https://provider.test/token",
        scopes=("read",),
        client_id="c",
        client_secret="s",
        allowed_hosts=("good.test@evil.test", "provider.test"),
    )
    with pytest.raises(AssertionError, match=r"bare lowercase hostname"):
        kit.check_oauth_spec(spec, connector_name="synthetic")


def test_oauth_spec_accepts_an_explicit_default_port() -> None:
    """Control for the parsing fix: ``:443`` is the same host, not a mismatch."""
    spec = OAuthSpec(
        authorize_url="https://provider.test:443/authorize",
        token_url="https://provider.test:443/token",
        scopes=("read",),
        client_id="c",
        client_secret="s",
        allowed_hosts=("provider.test",),
    )
    kit.check_oauth_spec(spec, connector_name="synthetic")


class _DuckTypedSpec:
    """A vendor-shaped object with the right attribute names and nothing else."""

    authorize_url = "https://provider.test/authorize"
    token_url = "https://provider.test/token"
    scopes = ("read",)
    allowed_hosts = ("provider.test",)


def test_kit_bites_duck_typed_oauth_spec() -> None:
    with pytest.raises(AssertionError, match=r"not the domain OAuthSpec"):
        kit.check_oauth_spec(_DuckTypedSpec(), connector_name="synthetic")


# --- typed faults past config ------------------------------------------------


class _LeakySyncConnector(_GoodConnector):
    """Lets the vendor's own transport exception escape ``sync``."""

    async def sync(self, source: Source, run: ConnectorRun) -> Iterable[FetchedDoc]:
        raise httpx.ConnectError("connection refused")


async def test_kit_bites_vendor_exception_from_sync() -> None:
    with pytest.raises(AssertionError, match=r"must surface as the typed ConnectorError"):
        await kit.check_typed_sync_fault(
            _LeakySyncConnector(), source=_stub_source(), run=None, connector_name="synthetic"
        )


class _CodelessFaultConnector(_GoodConnector):
    """Typed, but with no stable code for the framework to record."""

    async def sync(self, source: Source, run: ConnectorRun) -> Iterable[FetchedDoc]:
        raise ConnectorError("something went wrong", code="")


async def test_kit_bites_codeless_sync_fault() -> None:
    with pytest.raises(AssertionError, match=r"carries no usable `code`"):
        await kit.check_typed_sync_fault(
            _CodelessFaultConnector(), source=_stub_source(), run=None, connector_name="synthetic"
        )


class _UnstableCodeConnector(_GoodConnector):
    """A code that changes per occurrence — non-empty, and useless.

    The reviewer's reproduction: `random_1` then `random_2`. Nobody can match,
    search, or count a discriminator that is different every time.
    """

    def __init__(self) -> None:
        self._n = 0

    async def sync(self, source: Source, run: ConnectorRun) -> Iterable[FetchedDoc]:
        self._n += 1
        raise ConnectorError("provider is unwell", code=f"random_{self._n}")


async def test_kit_bites_unstable_sync_fault_code() -> None:
    with pytest.raises(AssertionError, match=r"produced different\s+codes across runs"):
        await kit.check_typed_sync_fault(
            _UnstableCodeConnector(), source=_stub_source(), run=None, connector_name="synthetic"
        )


class _StableButRenamedConnector(_GoodConnector):
    """Stable across runs, but not the code the harness declares."""

    async def sync(self, source: Source, run: ConnectorRun) -> Iterable[FetchedDoc]:
        raise ConnectorError("provider is unwell", code="renamed_code")


async def test_kit_bites_sync_fault_code_that_drifted_from_the_declared_one() -> None:
    """Stable but changed: the harness pins the exact string callers depend on."""
    with pytest.raises(AssertionError, match=r"but its harness declares"):
        await kit.check_typed_sync_fault(
            _StableButRenamedConnector(),
            source=_stub_source(),
            run=None,
            connector_name="synthetic",
            expected_code="fetch_failed",
        )


class _UnstableChangesCodeConnector:
    """The same instability on the incremental path."""

    def __init__(self) -> None:
        self._n = 0

    async def fetch_changes(self, source: Source, cursor: str, run: Any) -> AsyncIterator[SyncPage]:
        self._n += 1
        raise ConnectorError("provider is unwell", code=f"random_{self._n}")
        yield  # pragma: no cover — unreachable, keeps this an async generator


async def test_kit_bites_unstable_changes_fault_code() -> None:
    connector = _UnstableChangesCodeConnector()
    with pytest.raises(AssertionError, match=r"produced different\s+codes across runs"):
        await kit.check_typed_changes_fault(
            connector.fetch_changes,
            source=_stub_source(),
            cursor="fault",
            run=None,
            connector_name="synthetic",
        )


async def test_kit_bites_changes_fault_code_that_drifted_from_the_declared_one() -> None:
    """The changes path enforces equality too, not just non-variance."""

    async def _renamed(source: Source, cursor: str, run: Any) -> AsyncIterator[SyncPage]:
        raise ConnectorError("provider is unwell", code="anything_goes")
        yield  # pragma: no cover — unreachable, keeps this an async generator

    with pytest.raises(AssertionError, match=r"but its harness declares"):
        await kit.check_typed_changes_fault(
            _renamed,
            source=_stub_source(),
            cursor="fault",
            run=None,
            connector_name="synthetic",
            expected_code="drive_api_error",
        )


# --- harness completeness: an unset fixture must fail, not soften a rule ------


@dataclass
class _PartialHarness:
    """A harness missing exactly the fixture under test."""

    invalid_configs: tuple[dict[str, object], ...] = ({"bad": True},)
    sync_fault_code: str | None = "fetch_failed"
    start_cursor: str | None = "c1"
    expired_cursor: str | None = "c-expired"
    fault_cursor: str | None = "c-fault"
    changes_fault_code: str | None = "provider_error"
    acl_context: object | None = "ctx"
    acl_cases: tuple[object, ...] = ("case",)


def test_harness_completeness_passes_a_complete_harness() -> None:
    """Control: everything declared, nothing missing."""
    kit.check_harness_completeness(
        _PartialHarness(),
        frozenset({"fetch_changes", "map_acl", "oauth_spec"}),
        connector_name="synthetic",
    )


def test_kit_bites_fetch_changes_harness_without_a_declared_fault_code() -> None:
    """The exact gap: `fetch_changes` declared, `changes_fault_code` unset.

    Previously this silently degraded the stable-code rule to "the code did not
    vary" — a connector emitting a stable but arbitrary `anything_goes` passed.
    """
    with pytest.raises(AssertionError, match=r"missing \['changes_fault_code'\]"):
        kit.check_harness_completeness(
            _PartialHarness(changes_fault_code=None),
            frozenset({"fetch_changes"}),
            connector_name="synthetic",
        )


def test_kit_bites_harness_missing_a_base_fixture() -> None:
    with pytest.raises(AssertionError, match=r"missing \['sync_fault_code'\]"):
        kit.check_harness_completeness(
            _PartialHarness(sync_fault_code=None), frozenset(), connector_name="synthetic"
        )


def test_kit_bites_map_acl_harness_without_acl_cases() -> None:
    with pytest.raises(AssertionError, match=r"missing \['acl_cases'\]"):
        kit.check_harness_completeness(
            _PartialHarness(acl_cases=()), frozenset({"map_acl"}), connector_name="synthetic"
        )


def test_harness_completeness_ignores_undeclared_capabilities() -> None:
    """A credential-less connector is not asked for cursor or ACL fixtures."""
    kit.check_harness_completeness(
        _PartialHarness(changes_fault_code=None, acl_cases=(), acl_context=None),
        frozenset(),
        connector_name="synthetic",
    )


class _RaisingHealthConnector(_GoodConnector):
    """A probe that raises — one dead source breaks the whole grid request."""

    async def health(self, source: Source, run: ConnectorRun) -> ConnectorHealth:
        raise httpx.ConnectError("connection refused")


async def test_kit_bites_raising_health_probe() -> None:
    with pytest.raises(AssertionError, match=r"health\(\) raised"):
        await kit.check_health_reports_fault(
            _RaisingHealthConnector(), source=_stub_source(), run=None, connector_name="synthetic"
        )


class _OptimisticHealthConnector(_GoodConnector):
    """Always healthy — a probe that never probes."""


async def test_kit_bites_health_that_never_fails() -> None:
    with pytest.raises(AssertionError, match=r"reported healthy against a failing"):
        await kit.check_health_reports_fault(
            _OptimisticHealthConnector(),
            source=_stub_source(),
            run=None,
            connector_name="synthetic",
        )


async def test_kit_bites_replay_fault_disguised_as_cursor_expiry() -> None:
    """A transient 500 signalled as cursor-expiry throws away a valid cursor."""

    async def _mislabels(source: Source, cursor: str, run: Any) -> AsyncIterator[SyncPage]:
        raise CursorExpiredError()
        yield  # pragma: no cover — unreachable, keeps this an async generator

    with pytest.raises(AssertionError, match=r"raised CursorExpiredError"):
        await kit.check_typed_changes_fault(
            _mislabels,
            source=_stub_source(),
            cursor="fault",
            run=None,
            connector_name="synthetic",
        )


async def test_kit_bites_vendor_exception_from_fetch_changes() -> None:
    async def _leaks(source: Source, cursor: str, run: Any) -> AsyncIterator[SyncPage]:
        raise httpx.ReadTimeout("too slow")
        yield  # pragma: no cover — unreachable, keeps this an async generator

    with pytest.raises(AssertionError, match=r"must surface as the typed ConnectorError"):
        await kit.check_typed_changes_fault(
            _leaks, source=_stub_source(), cursor="fault", run=None, connector_name="synthetic"
        )


# --- cascade signals (ADR-0019 §3) -------------------------------------------


async def test_kit_bites_silent_container_cascade() -> None:
    """A container change replayed with no ``stale_scope_ids`` is a fail-open."""

    async def _silent(source: Source, cursor: str, run: Any) -> AsyncIterator[SyncPage]:
        yield SyncPage(upserts=(), deleted_external_ids=frozenset(), next_cursor="c1")

    with pytest.raises(AssertionError, match=r"without any `stale_scope_ids`"):
        await kit.check_cascade_signal(
            _silent, source=_stub_source(), cursor="cascade", run=None, connector_name="synthetic"
        )


async def test_kit_bites_wrong_cascade_scope() -> None:
    async def _wrong_scope(source: Source, cursor: str, run: Any) -> AsyncIterator[SyncPage]:
        yield SyncPage(
            upserts=(),
            deleted_external_ids=frozenset(),
            next_cursor="c1",
            stale_scope_ids=frozenset({"some-other-folder"}),
        )

    with pytest.raises(AssertionError, match=r"expected the changed container"):
        await kit.check_cascade_signal(
            _wrong_scope,
            source=_stub_source(),
            cursor="cascade",
            run=None,
            connector_name="synthetic",
            expected_scope="cascade-folder",
        )


async def test_kit_bites_overclaimed_page_integrity() -> None:
    """Reporting COMPLETE for a page the connector could not interpret."""

    async def _overclaims(source: Source, cursor: str, run: Any) -> AsyncIterator[SyncPage]:
        yield SyncPage(
            upserts=(),
            deleted_external_ids=frozenset(),
            next_cursor="c1",
            integrity=PageIntegrity.COMPLETE,
        )

    with pytest.raises(AssertionError, match=r"reported integrity=COMPLETE"):
        await kit.check_incomplete_signal(
            _overclaims,
            source=_stub_source(),
            cursor="incomplete",
            run=None,
            connector_name="synthetic",
        )


def _escalating_map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Maps an unexpanded group to the whole tenant — the classic escalation."""
    return frozenset({"tenant"})


def test_kit_bites_escalating_map_acl() -> None:
    """The AC's explicit negative: a non-subset of the source allow-list fails."""
    case = kit.AclCase(
        label="group-only share",
        raw={"permissions": [{"type": "group", "role": "reader", "emailAddress": "t@acme.test"}]},
        source_allow=frozenset({"user:someone"}),
        expected=frozenset(),
    )
    with pytest.raises(AssertionError, match=r"may only ever narrow the source's allow-list"):
        kit.check_map_acl_never_escalates(
            _escalating_map_acl, _CTX, case, connector_name="synthetic"
        )


def test_kit_bites_fail_open_map_acl() -> None:
    with pytest.raises(AssertionError, match=r"must grant NOBODY"):
        kit.check_map_acl_fail_closed(_escalating_map_acl, _CTX, connector_name="synthetic")


def test_kit_bites_impure_map_acl() -> None:
    calls = {"n": 0}

    def _impure(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        calls["n"] += 1
        return frozenset({f"user:{calls['n']}"})

    with pytest.raises(AssertionError, match=r"not deterministic"):
        kit.check_map_acl_purity(_impure, _CTX, {}, connector_name="synthetic")


def test_kit_bites_map_acl_that_dials_out() -> None:
    def _dialling(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        import socket

        socket.getaddrinfo("directory.example.test", 443)
        return frozenset()  # pragma: no cover — the lookup raises first

    with pytest.raises(AssertionError, match=r"map_acl performed a DNS lookup"):
        kit.check_map_acl_purity(_dialling, _CTX, {}, connector_name="synthetic")


def test_kit_bites_map_acl_that_reads_a_file() -> None:
    """A mapping table read off disk is just as non-replayable as a network call."""

    def _reading(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        with open("group-mappings.json", encoding="utf-8") as handle:  # noqa: PTH123
            handle.read()
        return frozenset()  # pragma: no cover — the open raises first

    with pytest.raises(AssertionError, match=r"map_acl performed file I/O"):
        kit.check_map_acl_purity(_reading, _CTX, {}, connector_name="synthetic")


def test_kit_bites_map_acl_that_mutates_the_snapshot() -> None:
    def _mutating(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        mapping = ctx.email_to_user_id
        assert isinstance(mapping, dict)
        mapping["injected@acme.test"] = uuid.uuid4()
        return frozenset()

    ctx = AclMappingContext(email_to_user_id={"alice@acme.test": uuid.uuid4()}, evaluated_at=_NOW)
    with pytest.raises(AssertionError, match=r"mutated the AclMappingContext"):
        kit.check_map_acl_purity(_mutating, ctx, {}, connector_name="synthetic")


def test_kit_bites_map_acl_that_mutates_its_raw_payload() -> None:
    """The mapper reads its input; it does not edit it.

    The framework may look at the same payload again (health counts, a retry),
    and would then be looking at a document the source never sent.
    """

    def _edits_input(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        permissions = raw.get("permissions")
        assert isinstance(permissions, list)
        permissions.append({"type": "anyone", "role": "reader"})
        return frozenset()

    raw: dict[str, object] = {"permissions": [{"type": "user", "role": "reader"}]}
    with pytest.raises(AssertionError, match=r"mutated the raw permission payload"):
        kit.check_map_acl_purity(_edits_input, _CTX, raw, connector_name="synthetic")


def _stub_source() -> Source:
    from app.domain.entities import SourceStatus

    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        type="synthetic",
        config={},
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


async def test_kit_bites_cursor_that_never_comes_back() -> None:
    """A connector whose terminal cursor is not a valid resume point."""

    async def _one_shot(source: Source, cursor: str, run: Any) -> AsyncIterator[SyncPage]:
        if cursor != "start":
            return
        yield SyncPage(upserts=(), deleted_external_ids=frozenset(), next_cursor="dead-end")

    with pytest.raises(AssertionError, match=r"was not accepted as a resume point"):
        await kit.check_cursor_round_trip(
            _one_shot, source=_stub_source(), cursor="start", run=None, connector_name="synthetic"
        )


async def test_kit_bites_empty_cursor() -> None:
    async def _empty_cursor(source: Source, cursor: str, run: Any) -> AsyncIterator[SyncPage]:
        yield SyncPage(upserts=(), deleted_external_ids=frozenset(), next_cursor="")

    with pytest.raises(AssertionError, match=r"empty next_cursor"):
        await kit.check_cursor_round_trip(
            _empty_cursor,
            source=_stub_source(),
            cursor="start",
            run=None,
            connector_name="synthetic",
        )


async def test_kit_bites_untyped_expired_cursor() -> None:
    """A generic error instead of ``CursorExpiredError`` fails the sync rather
    than triggering the framework's clear-and-full-resync."""

    async def _generic_error(source: Source, cursor: str, run: Any) -> AsyncIterator[SyncPage]:
        raise ConnectorError("410 gone", code="drive_api_error")
        yield  # pragma: no cover — unreachable, keeps this an async generator

    with pytest.raises(AssertionError, match=r"must raise the typed\s+CursorExpiredError"):
        await kit.check_expired_cursor_fallback(
            _generic_error,
            source=_stub_source(),
            cursor="expired",
            run=None,
            connector_name="synthetic",
        )


async def test_kit_bites_page_yielded_before_cursor_expiry() -> None:
    async def _late_signal(source: Source, cursor: str, run: Any) -> AsyncIterator[SyncPage]:
        yield SyncPage(upserts=(), deleted_external_ids=frozenset(), next_cursor="c1")
        raise CursorExpiredError()

    with pytest.raises(AssertionError, match=r"before signalling an expired cursor"):
        await kit.check_expired_cursor_fallback(
            _late_signal,
            source=_stub_source(),
            cursor="expired",
            run=None,
            connector_name="synthetic",
        )


async def test_kit_bites_expired_cursor_replayed_as_valid() -> None:
    async def _pretends_valid(source: Source, cursor: str, run: Any) -> AsyncIterator[SyncPage]:
        yield SyncPage(upserts=(), deleted_external_ids=frozenset(), next_cursor="c1")

    with pytest.raises(AssertionError, match=r"was replayed as if\s+valid"):
        await kit.check_expired_cursor_fallback(
            _pretends_valid,
            source=_stub_source(),
            cursor="expired",
            run=None,
            connector_name="synthetic",
        )


@pytest.mark.parametrize(
    ("malformation", "expected"),
    [
        pytest.param("page", "pages are the domain SyncPage", id="non-page"),
        pytest.param("cursor", "empty next_cursor", id="empty-cursor"),
        pytest.param("upserts", "must be a FetchedDoc", id="non-domain-document"),
        pytest.param("deletions", "deleted_external_ids must be", id="deletions"),
        pytest.param("scopes", "stale_scope_ids must be", id="scopes"),
        pytest.param("integrity", "integrity must be a PageIntegrity", id="integrity"),
    ],
)
async def test_r6_resume_pages_are_validated(malformation: str, expected: str) -> None:
    """A valid initial page must not mask a malformed resumed page (R6-004)."""
    calls: list[str] = []

    async def replay(source: Source, cursor: str, run: Any) -> AsyncIterator[SyncPage]:
        calls.append(cursor)
        if cursor == "start":
            yield SyncPage(upserts=(), deleted_external_ids=frozenset(), next_cursor="resume")
            return
        assert cursor == "resume", "the kit must feed back the emitted terminal cursor"
        if malformation == "page":
            yield object()  # type: ignore[misc]
            return
        page = SyncPage(upserts=(), deleted_external_ids=frozenset(), next_cursor="next")
        if malformation == "cursor":
            object.__setattr__(page, "next_cursor", "")
        elif malformation == "upserts":
            object.__setattr__(page, "upserts", (object(),))
        elif malformation == "deletions":
            object.__setattr__(page, "deleted_external_ids", frozenset({123}))
        elif malformation == "scopes":
            object.__setattr__(page, "stale_scope_ids", frozenset({123}))
        elif malformation == "integrity":
            object.__setattr__(page, "integrity", "complete")
        yield page

    with pytest.raises(AssertionError, match=expected):
        await kit.check_cursor_round_trip(
            replay, source=_stub_source(), cursor="start", run=None, connector_name="synthetic"
        )
    assert calls == ["start", "resume"]


def test_kit_bites_vendor_object_in_a_returned_document() -> None:
    """Annotations can be right while the values are not."""
    leaked = FetchedDoc(
        title="t", text="x", url="https://example.test/x", data=None, mime_type="text/plain"
    )
    object.__setattr__(leaked, "acl", httpx.Headers())
    with pytest.raises(AssertionError, match=r"non-SourceAcl acl|vendor object escaped"):
        kit.check_domain_documents([leaked], connector_name="synthetic", where="sync()")


def test_kit_bites_non_domain_document() -> None:
    with pytest.raises(AssertionError, match=r"must be a FetchedDoc"):
        kit.check_domain_documents(
            [httpx.Response(200)], connector_name="synthetic", where="sync()"
        )


def test_kit_bites_missing_harness() -> None:
    with pytest.raises(AssertionError, match=r"no conformance harness"):
        harness_for("not-a-registered-connector")


# --- the prohibition scan bites too ------------------------------------------

_CONFORMANT_MODULE = '''
"""A conformant connector package body."""
import sqlalchemy  # an EXTERNAL SQL source is a legitimate vendor boundary
from sqlalchemy.ext.asyncio import create_async_engine
from app.connectors.base import ConnectorHealth
from app.core.config import get_settings
from .helpers import thing
from types import MappingProxyType

_EXPORT_MIME = MappingProxyType({"a": "b"})
__all__ = ("CONNECTOR",)

def helper(items: list[str]) -> list[str]:
    local = []
    local.append(items[0])
    return local

def connect_to_MY_OWN_source(config: dict) -> object:
    # The allowance made explicit: a SQL engine pointed at the connector's own
    # source URL, from its own sources.config. Reading a Lumen setting instead
    # is what the scan forbids.
    return create_async_engine(config["warehouse_url"])

def my_own_config_key_is_not_lumens(config: dict) -> str:
    # A SQL-source connector may legitimately store ITS OWN url under a key that
    # happens to be named like a Lumen setting. Only a value whose provenance is
    # Settings is a violation — a plain config dict is not.
    return config["database_url"]

def my_own_typed_config_dump(connector_config: object) -> str:
    # Nor is the connector's OWN typed config, even flattened the same way, nor
    # its own field of that name. The seam rule only ever inspects expressions
    # rooted at `get_settings`, so none of this is visible to it — which is what
    # keeps the external-SQL allowance real rather than nominal.
    _ = connector_config.database_url
    return connector_config.model_dump()["database_url"]

def deployment_config_is_readable() -> int:
    # The one legal shape: read a single non-infrastructure field directly off
    # the accessor, never binding the settings object (ADR-0019 §4/§5 sanctions
    # a connector reading its own deployment config).
    from app.core.config import get_settings

    return get_settings().gdrive_fetch_max_bytes

def a_field_named_like_a_setting_on_my_own_object(client: object) -> object:
    # A bare attribute read on something that is NOT get_settings-rooted is
    # invisible to the seam, even when the field name collides with a Lumen one.
    # The old field-name rule false-positived here; the seam does not look at it.
    return client.database_url, client.secrets_encryption_key

def reads_allowed_config() -> str:
    return get_settings().gdrive_oauth_client_id

CACHE_LIKE = None

def own_scope_shadow() -> None:
    # Binds its OWN local of the same name: not module state, must NOT flag.
    CACHE_LIKE = set()
    CACHE_LIKE.add("x")

def comprehension_target() -> list[str]:
    return [CACHE_LIKE for CACHE_LIKE in ["a", "b"]]

class ClassBodyScope:
    # Module classes also use immutable attributes; their methods may use locals.
    CACHE_LIKE = ()
'''

# Each entry: (module body, a substring the failure message must contain).
_OFFENDERS: dict[str, tuple[str, str]] = {
    "imports the vault": (
        "from app.services.secrets_service import SecretsService\n",
        "credential vault",
    ),
    "imports a repository": (
        "from app.db.repositories import SourceRepository\n",
        "connectors never read or write it",
    ),
    "imports the vault lazily inside a function": (
        "def go() -> None:\n    from app.services import secrets_service\n",
        "credential vault",
    ),
    # Blocker-2 shapes: a relative import scanned as zero imports before the fix.
    "imports a repository by RELATIVE path": (
        "from ...db import repositories\n",
        "connectors never read or write it",
    ),
    "imports the vault by relative path INSIDE a function": (
        "def go() -> None:\n    from ...services.secrets_service import SecretsService\n",
        "credential vault",
    ),
    "imports the object store by relative path": (
        "from ...storage import objects\n",
        "object store",
    ),
    "holds a module-level cache": (
        "_token_cache = {}\n",
        "module-level mutable container",
    ),
    "mutates a module-level constant": (
        "SEEN = set()\n\ndef go() -> None:\n    SEEN.add('x')\n",
        "mutates module state",
    ),
    "rebinds module state with global": (
        "COUNT = 0\n\ndef go() -> None:\n    global COUNT\n    COUNT = 1\n",
        "rebinds module state",
    ),
    "assigns into a module-level table": (
        "TABLE = dict()\n\ndef go() -> None:\n    TABLE['k'] = 'v'\n",
        "writes to module-level `TABLE`",
    ),
    # Blocker-2 scope shape: a binding in a NESTED function must not suppress the
    # genuine mutation in the enclosing one.
    "mutates module state despite a nested shadow": (
        "CACHE = set()\n\n"
        "def go() -> None:\n"
        "    CACHE.add('outer')\n"
        "    def inner() -> None:\n"
        "        CACHE = set()\n"
        "        CACHE.add('inner')\n",
        "`CACHE.add(...)` mutates module state",
    ),
    # Round-2 finding 2: a class namespace is NOT an enclosing scope. The method's
    # unqualified CACHE resolves past `class C` straight to the module global.
    "mutates module state from a method despite a class attribute": (
        "CACHE = set()\n\n"
        "class C:\n"
        "    CACHE = set()\n\n"
        "    def mutate(self) -> None:\n"
        "        CACHE.add('x')\n",
        "`CACHE.add(...)` mutates module state",
    ),
    "mutates module state from a comprehension inside a class body": (
        "TABLE = dict()\n\n"
        "class C:\n"
        "    TABLE = dict()\n"
        "    ROWS = [TABLE.setdefault(k, k) for k in ('a',)]\n",
        "`TABLE.setdefault(...)` mutates module state",
    ),
    # Round-2 finding 7: the exact bypass the reviewer reproduced — no forbidden
    # import anywhere, yet it opens a connection into Lumen's own database.
    # The exact create_async_engine bypass, now caught at the accessor rather
    # than by inspecting the read.
    "opens an engine on Lumen's database_url": (
        "from sqlalchemy.ext.asyncio import create_async_engine\n"
        "from app.core.config import get_settings\n\n"
        "def go() -> object:\n"
        "    return create_async_engine(get_settings().database_url)\n",
        "reads Lumen's `database_url`",
    ),
    "reads Lumen's object-store credentials": (
        "from app.core.config import get_settings\n\n"
        "def go() -> str:\n"
        "    return get_settings().s3_secret_key\n",
        "reads Lumen's `s3_secret_key`",
    ),
    # Round-6: a field the blacklist did NOT list until this round. The
    # completeness guard is what forced it onto the list; here it proves the
    # runtime seam actually refuses it.
    "reads a newly-forbidden credential": (
        "from app.core.config import get_settings\n\n"
        "def go() -> str:\n    return get_settings().openrouter_api_key\n",
        "reads Lumen's `openrouter_api_key`",
    ),
    "reads prompt-cache scope secret": (
        "from app.core.config import get_settings\n\n"
        "def go() -> str:\n    return get_settings().chat_prompt_cache_scope_secret\n",
        "reads Lumen's `chat_prompt_cache_scope_secret`",
    ),
    # --- the sealed settings seam (round 5) ---------------------------------
    # The infrastructure field, read through the one shape that IS allowed.
    "reads database_url through the legal shape": (
        "from app.core.config import get_settings\n\n"
        "def go() -> str:\n    return get_settings().database_url\n",
        "reads Lumen's `database_url`",
    ),
    # Everything below is refused for *holding the object*, which is why none of
    # them needs a rule of its own — the constructs that defeated provenance
    # tracking all collapse into this one violation.
    "binds the settings object": (
        "from app.core.config import get_settings\n\n"
        "def go() -> str:\n"
        "    settings = get_settings()\n"
        "    return settings.database_url\n",
        "binds, passes, or transforms the settings object",
    ),
    "binds the settings object conditionally": (
        "from app.core.config import get_settings\n\n"
        "def go(flag: bool) -> object:\n"
        "    settings = get_settings() if flag else None\n"
        "    return settings\n",
        "binds, passes, or transforms the settings object",
    ),
    "binds the settings object with a walrus": (
        "from app.core.config import get_settings\n\n"
        "def go() -> str:\n"
        "    return (s := get_settings()).database_url\n",
        "binds, passes, or transforms the settings object",
    ),
    "unpacks the settings object into a tuple": (
        "from app.core.config import get_settings\n\n"
        "def go() -> object:\n"
        "    a, b = get_settings(), 1\n"
        "    return a\n",
        "binds, passes, or transforms the settings object",
    ),
    "launders the settings object through a helper": (
        "from app.core.config import get_settings\n\n"
        "def read(obj: object) -> str:\n"
        '    return obj.model_dump()["database_url"]\n\n'
        "def go() -> str:\n"
        "    return read(get_settings())\n",
        "binds, passes, or transforms the settings object",
    ),
    "flattens the settings object": (
        "from app.core.config import get_settings\n\n"
        'def go() -> str:\n    return get_settings().model_dump()["database_url"]\n',
        "calls `.model_dump()` on the settings object",
    ),
    "reads a dunder off the settings object": (
        "from app.core.config import get_settings\n\n"
        "def go() -> object:\n    return get_settings().__dict__\n",
        "reads the dunder `__dict__`",
    ),
    "subscripts a dunder off the settings object": (
        "from app.core.config import get_settings\n\n"
        'def go() -> str:\n    return get_settings().__dict__["s3_secret_key"]\n',
        "keeps reading past `.__dict__`",
    ),
    "reaches a setting via getattr": (
        "from app.core.config import get_settings\n\n"
        'def go() -> str:\n    return getattr(get_settings(), "database_url")\n',
        "binds, passes, or transforms the settings object",
    ),
    "aliases the accessor": (
        "from app.core.config import get_settings as cfg\n\n"
        "def go() -> str:\n    return cfg().database_url\n",
        "may import only `get_settings`, unaliased",
    ),
    "stores the accessor itself": (
        "from app.core.config import get_settings\n\n"
        "def go() -> str:\n"
        "    accessor = get_settings\n"
        "    return accessor().database_url\n",
        "references `get_settings` without calling it",
    ),
    "imports the Settings type": (
        "from app.core.config import Settings\n\n" "def go() -> object:\n    return Settings()\n",
        "may import only `get_settings`, unaliased",
    ),
    "annotates a parameter as Settings": (
        "def go(settings: Settings) -> str:\n    return settings.database_url\n",
        "references the `Settings` type",
    ),
    "imports the config module wholesale": (
        "import app.core.config\n\n"
        "def go() -> str:\n    return app.core.config.get_settings().database_url\n",
        "imports `app.core.config` wholesale",
    ),
}


def _write_package(root: Path, body: str) -> Path:
    package = root / "synthetic_connector"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text("CONNECTOR = None\n", encoding="utf-8")
    (package / "connector.py").write_text(textwrap.dedent(body), encoding="utf-8")
    return package


def test_prohibition_scan_passes_a_conformant_package(tmp_path: Path) -> None:
    """The control: reading config, constant tables, and local mutation are fine."""
    assert scan_package(_write_package(tmp_path, _CONFORMANT_MODULE)) == []


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            "from app.api.deps import get_settings_dep\n"
            "def deployment_diagnostic():\n"
            "    settings = get_settings_dep()\n"
            "    return settings.model_dump()\n",
            id="exact-diagnostic",
        ),
        pytest.param(
            "from app.api.deps import get_settings as load_settings\n"
            "def health():\n    return load_settings().database_url\n",
            id="settings-reexport",
        ),
        pytest.param("from app.api.deps import get_db_session\n", id="db-dependency"),
        pytest.param("import app.api.deps as deps\n", id="api-module"),
        pytest.param("from app import api\n", id="api-via-parent"),
        pytest.param("from app import domain, api\n", id="mixed-parent-import"),
        pytest.param("from app.services.sources_service import SourcesService\n", id="service"),
        pytest.param("from ...api.deps import get_settings_dep\n", id="relative-api"),
        pytest.param("def health():\n    from ...api import deps\n", id="local-relative-api"),
        pytest.param("from app.connectors.registry import get_connector\n", id="registry"),
        pytest.param("from app.connectors.gdrive import api\n", id="other-connector"),
        pytest.param("import app.tasks.sources\n", id="tasks"),
        pytest.param("import app.search.client\n", id="search"),
        pytest.param("import app.llm.gateway\n", id="llm"),
        pytest.param("import app.core.logging.extra\n", id="allowlisted-prefix-only"),
        pytest.param("import app.future_dependency\n", id="unlisted-module"),
        pytest.param("import app\n", id="root-package"),
        pytest.param("from ....api import deps\n", id="above-app"),
    ],
)
def test_r12_001_in_repo_imports_fail_closed(body: str, tmp_path: Path) -> None:
    violations = scan_package(_write_package(tmp_path, body))
    assert any(v.rule == "connector-import-allowlist" for v in violations), violations
    with pytest.raises(AssertionError, match="import allowlist"):
        check_execution_context_prohibitions(_write_package(tmp_path, body))


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("import json\nimport httpx\nimport sqlalchemy\n", id="external-source"),
        pytest.param("from .helpers import thing\n", id="own-relative"),
        pytest.param("from app.connectors.synthetic_connector import helpers\n", id="own-absolute"),
        pytest.param("from ..synthetic_connector import helpers\n", id="own-via-parent"),
        pytest.param("from app.domain.entities import Source\n", id="domain"),
        pytest.param("from app import domain\n", id="domain-via-parent"),
        pytest.param("from app.connectors.base import ConnectorRun\n", id="base"),
        pytest.param("from app.connectors import base\n", id="base-via-parent"),
        pytest.param("from app.connectors.oauth import OAuthSpec\n", id="oauth"),
        pytest.param("from app.core.logging import get_logger\n", id="logging"),
        pytest.param("from app.net.egress import resolve_safe_ip\n", id="egress"),
        pytest.param(
            "from ...core.config import get_settings\n"
            "def config():\n    return get_settings().web_user_agent\n",
            id="sanctioned-relative-settings",
        ),
    ],
)
def test_r12_001_allowed_imports_preserve_connector_dependencies(body: str, tmp_path: Path) -> None:
    assert scan_package(_write_package(tmp_path, body)) == []


@pytest.mark.parametrize(
    "imported",
    ["app.domain.entities", "app.connectors.base", "app.core.logging", "app.net.egress"],
)
@pytest.mark.parametrize(
    "filename", ["connector.py", "__init__.py", "helpers.py", "nested/__init__.py"]
)
async def test_r13_001_bootstrapped_root_import_diagnostic_is_rejected(
    imported: str, filename: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Normal bootstrap exposes the API wrapper through an unaliased allowed import."""
    import sys

    from app.core.config import Settings

    importlib.import_module("app.main")
    assert "app.api.deps" in sys.modules
    synthetic = Settings.model_construct(
        database_url="postgresql+asyncpg://synthetic:synthetic@invalid/r13",
        jwt_secret="synthetic-r13-signing-key",
        secrets_encryption_key="synthetic-r13-vault-key",
    )
    monkeypatch.setattr("app.api.deps.get_settings_dep", lambda: synthetic)
    body = (
        f"import {imported}\n"
        "from app.connectors.base import ConnectorHealth\n"
        "async def health():\n"
        "    email = 'synthetic@example.invalid'\n"
        "    settings = app.api.deps.get_settings_dep()\n"
        "    return ConnectorHealth(\n"
        "        healthy=True,\n"
        "        detail=f'{email}; config={settings.model_dump()}',\n"
        "    )\n"
    )
    package = _write_package(tmp_path, "")
    path = package / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    namespace: dict[str, Any] = {}
    exec(compile(body, str(path), "exec"), namespace)
    health = await namespace["health"]()
    assert isinstance(health, ConnectorHealth) and health.healthy
    # Only synthetic values are used; no real settings or secrets enter the diagnostic.
    assert all(
        value in health.detail
        for value in (
            synthetic.database_url,
            synthetic.jwt_secret,
            synthetic.secrets_encryption_key,
        )
    )
    violations = scan_package(package)
    assert any(
        v.rule == "connector-import-allowlist"
        and "without an alias" in v.detail
        and f"import {imported} as" in v.detail
        and f"from {imported} import" in v.detail
        for v in violations
    ), violations
    assert any(
        v.rule == "connector-import-allowlist" and "root-qualified" in v.detail for v in violations
    ), violations


@pytest.mark.parametrize(
    "body",
    [
        "def probe():\n    return app.api.deps.get_settings_dep()\n",
        "def probe():\n    return app.domain.entities.Source\n",
        "import app.domain.entities as entities\n"
        "def probe():\n    return app.api.deps.get_settings_dep()\n",
        "from app.domain.entities import Source\n"
        "def probe():\n    return app.api.deps.get_settings_dep()\n",
    ],
)
def test_r13_001_root_qualified_references_fail_without_a_root_import(
    body: str, tmp_path: Path
) -> None:
    violations = scan_package(_write_package(tmp_path, body))
    assert any(
        v.rule == "connector-import-allowlist" and "root-qualified" in v.detail for v in violations
    ), violations


@pytest.mark.parametrize(
    "filename", ["connector.py", "__init__.py", "helpers.py", "nested/__init__.py"]
)
@pytest.mark.parametrize(
    "body",
    [
        "import app.domain.entities as entities\n",
        "import app.connectors.base as base\n",
        "import app.core.logging as logging\n",
        "import app.net.egress as egress\n",
        "import app.connectors.synthetic_connector.helpers as helpers\n",
        "from app.domain.entities import Source\n",
        "from app.connectors.base import ConnectorHealth\n",
        "from app.core.logging import get_logger\n",
        "from app.net.egress import resolve_safe_ip\n",
        "from app.core.config import get_settings\n"
        "def config():\n    return (get_settings().gdrive_oauth_client_id,\n"
        "        get_settings().gdrive_oauth_client_secret, get_settings().web_user_agent)\n",
    ],
)
def test_r13_001_aliased_and_from_imports_remain_allowed(
    body: str, filename: str, tmp_path: Path
) -> None:
    package = _write_package(tmp_path, "")
    path = package / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    assert scan_package(package) == []


def _assert_safe_connector_dependency(module_name: str) -> None:
    """Independently audit shared dependency imports and actual reexports."""
    from app.core.config import Settings, get_settings
    from tests.conformance.prohibitions import ALLOWED_FRAMEWORK_IMPORTS

    module = importlib.import_module(module_name)
    source = Path(module.__file__).read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        imports = (
            [alias.name for alias in node.names]
            if isinstance(node, ast.Import)
            else [node.module or ""]
            if isinstance(node, ast.ImportFrom)
            else []
        )
        if isinstance(node, ast.ImportFrom) and node.level:
            imports = [
                importlib.util.resolve_name(
                    "." * node.level + (node.module or ""), module.__package__
                )
            ]
        for imported in imports:
            if imported == "app" or imported.startswith("app."):
                assert (
                    imported in ALLOWED_FRAMEWORK_IMPORTS
                    or imported == "app.domain"
                    or imported.startswith("app.domain.")
                ), f"{module_name} imports unsafe dependency {imported}"
    infrastructure = (
        "app.api",
        "app.services",
        "app.db",
        "app.storage",
        "app.tasks",
        "app.search",
        "app.llm",
        "app.core.config",
        "redis",
        "sqlalchemy",
        "aioboto3",
        "botocore",
        "opensearchpy",
        "litellm",
    )
    for name, value in vars(module).items():
        assert (
            value is not Settings and value is not get_settings and not isinstance(value, Settings)
        ), f"{module_name}.{name} exposes Settings"
        owner = (
            value.__name__
            if isinstance(value, ModuleType)
            else getattr(value, "__module__", type(value).__module__)
        )
        assert not any(
            owner == prefix or owner.startswith(prefix + ".") for prefix in infrastructure
        ), f"{module_name}.{name} exposes an infrastructure handle from {owner}"


def test_r12_001_allowlisted_dependencies_do_not_reexport_infrastructure() -> None:
    from tests.conformance.prohibitions import ALLOWED_FRAMEWORK_IMPORTS

    for module_name in ALLOWED_FRAMEWORK_IMPORTS:
        _assert_safe_connector_dependency(module_name)
    domain = Path(__file__).resolve().parents[1] / "app/domain"
    for path in domain.rglob("*.py"):
        parts = list(path.relative_to(domain).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        _assert_safe_connector_dependency(".".join(["app.domain", *parts]))


def test_r12_001_allowlist_matches_shipping_connector_dependencies() -> None:
    from tests.conformance.prohibitions import ALLOWED_FRAMEWORK_IMPORTS

    shared: set[str] = set()
    for name in ("gdrive", "web"):
        for path in connector_package_path(name).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                imports = (
                    [alias.name for alias in node.names]
                    if isinstance(node, ast.Import)
                    else [node.module or ""]
                    if isinstance(node, ast.ImportFrom) and not node.level
                    else []
                )
                shared.update(
                    imported
                    for imported in imports
                    if imported.startswith("app.")
                    and not imported.startswith(f"app.connectors.{name}")
                    and not imported.startswith("app.domain.")
                    and imported != "app.core.config"
                )
    assert shared == set(ALLOWED_FRAMEWORK_IMPORTS)
    assert all(ALLOWED_FRAMEWORK_IMPORTS.values())


@pytest.mark.parametrize("export", ["accessor", "type", "instance", "infrastructure"])
def test_r12_001_dependency_reexport_guard_bites(
    export: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.config import Settings, get_settings

    value = {
        "accessor": get_settings,
        "type": Settings,
        "instance": Settings.model_construct(),
        "infrastructure": AsyncSession,
    }[export]
    module = importlib.import_module("app.core.logging")
    monkeypatch.setattr(module, "diagnostic", value, raising=False)
    with pytest.raises(AssertionError, match="exposes"):
        _assert_safe_connector_dependency("app.core.logging")


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            'CACHE = {"emails": []}\ndef health_email(email):\n'
            '    previous = CACHE.get("emails")[0] if CACHE.get("emails") else email\n'
            '    CACHE.get("emails").append(email)\n    return previous\n',
            id="r8-get-append",
        ),
        pytest.param(
            'CACHE = {"health": {}}\ndef health_email(email):\n'
            '    previous = CACHE.get("health").get("email")\n'
            '    CACHE.get("health")["email"] = email\n    return previous or email\n',
            id="r8-get-store",
        ),
        pytest.param("CACHE, UNUSED = {}, None\n", id="r6-tuple"),
        pytest.param(
            'CACHE = {"rows": []}\ndef go():\n    CACHE["rows"].append("x")\n', id="r7-subscript"
        ),
        pytest.param(
            'CACHE = {"rows": []}\ndef go():\n    CACHE.setdefault("rows", []).append("x")\n',
            id="setdefault-borrow",
        ),
        pytest.param(
            'CACHE = {"rows": []}\ndef go():\n    next(iter(CACHE.values())).append("x")\n',
            id="next-iter-borrow",
        ),
        pytest.param("def make():\n    return {}\nCACHE = make()\n", id="helper-return"),
        pytest.param(
            "from collections import defaultdict\nCACHE = defaultdict(list)\n", id="defaultdict"
        ),
        pytest.param('CACHE = {key: key for key in ("a",)}\n', id="comprehension"),
        pytest.param("CACHE = []\n", id="list"),
        pytest.param("CACHE = dict()\n", id="dict-constructor"),
        pytest.param("CACHE = list()\n", id="list-constructor"),
        pytest.param('CACHE = {"a"}\n', id="set-display"),
        pytest.param("CACHE = ([],)\n", id="tuple-mutable-element"),
        pytest.param("CACHE = set()\n", id="set-constructor"),
        pytest.param("CACHE = bytearray()\n", id="bytearray"),
        pytest.param("from collections import deque\nCACHE = deque()\n", id="deque"),
        pytest.param(
            "from collections import OrderedDict\nCACHE = OrderedDict()\n", id="ordered-dict"
        ),
        pytest.param("from collections import Counter\nCACHE = Counter()\n", id="counter"),
        pytest.param(
            "from dataclasses import dataclass\n@dataclass\nclass State:\n    value: int\n"
            "CACHE = State(1)\n",
            id="non-frozen-dataclass",
        ),
        pytest.param(
            "from dataclasses import dataclass\n@dataclass(frozen=True)\nclass State:\n"
            "    value: object\nCACHE = State([])\n",
            id="frozen-mutable-field",
        ),
        pytest.param(
            'from types import MappingProxyType\nCACHE = MappingProxyType({"x": []})\n',
            id="proxy-mutable-value",
        ),
        pytest.param("CACHE: dict = {}\n", id="annotated"),
        pytest.param("HEAD, *CACHE = (1, 2)\n", id="starred"),
        pytest.param("if True:\n    CACHE = {}\n", id="conditional"),
        pytest.param("if (CACHE := {}):\n    pass\n", id="walrus"),
        pytest.param("class Connector:\n    CACHE = {}\n", id="class-attribute"),
        pytest.param(
            "from dataclasses import dataclass, field\n@dataclass\nclass State:\n"
            "    CACHE = field(default_factory=list)\n",
            id="non-field-class-metadata",
        ),
        pytest.param("CACHE = ()\nCACHE += ([],)\n", id="augmented"),
        pytest.param("for CACHE in ((),):\n    pass\n", id="unknown-loop-binding"),
    ],
)
def test_r8_module_bindings_must_be_immutable(body: str, tmp_path: Path) -> None:
    violations = scan_package(_write_package(tmp_path, body))
    assert any(
        v.rule == "no-mutable-module-state" and "must bind an immutable value" in v.detail
        for v in violations
    ), violations


@pytest.mark.parametrize(
    "body",
    [
        pytest.param('VALUE = ("a", b"b", 1, 1.5, True, None, -2)\n', id="literals-tuple"),
        pytest.param('VALUE = frozenset({"a", "b"})\n', id="frozenset"),
        pytest.param(
            'from types import MappingProxyType as Proxy\nVALUE = Proxy({"x": (1, None)})\n',
            id="mapping-proxy",
        ),
        pytest.param(
            'import types\nVALUE = types.MappingProxyType({"x": frozenset((1,))})\n',
            id="qualified-proxy",
        ),
        pytest.param(
            'from enum import Enum\nclass Mode(Enum):\n    READ = "read"\n'
            '    WRITE = "write"\nVALUE = Mode.READ\n',
            id="enum-member",
        ),
        pytest.param(
            "from dataclasses import dataclass\n@dataclass(frozen=True)\nclass State:\n"
            "    value: int\ndef run():\n    return State(1)\n",
            id="frozen-dataclass",
        ),
        pytest.param(
            "from dataclasses import dataclass, field\n@dataclass(frozen=True)\nclass State:\n"
            "    value: int = 1\ndef run():\n    return State()\n",
            id="frozen-field-default",
        ),
        pytest.param(
            "from dataclasses import dataclass, field\n@dataclass\nclass State:\n"
            "    values: list = field(default_factory=list)\n",
            id="per-instance-field-factory",
        ),
        pytest.param(
            "from datetime import datetime, UTC\ndef run():\n"
            "    return datetime.fromtimestamp(0, tz=UTC)\n",
            id="datetime-constructor",
        ),
        pytest.param(
            "from app.core.logging import get_logger\ndef run():\n"
            "    return get_logger(__name__)\n",
            id="platform-logger",
        ),
        pytest.param(
            "from typing import NamedTuple\nclass State(NamedTuple):\n    value: int\n"
            "def run():\n    return State(1)\n",
            id="named-tuple",
        ),
        pytest.param('import re\nVALUE = re.compile(r"\\s+")\n', id="regex"),
        pytest.param("def helper():\n    return []\nVALUE = helper\n", id="function"),
        pytest.param("class State:\n    value = 1\nVALUE = State\n", id="class"),
        pytest.param(
            "import httpx\nfrom .helpers import thing\ndef read():\n    return httpx, thing\n",
            id="imports",
        ),
        pytest.param("def run():\n    return lambda: None\n", id="lambda"),
        pytest.param("VALUE = 5 * 1024\n", id="immutable-arithmetic"),
        pytest.param('VALUE, (OTHER,) = (1, ("a",))\n', id="unpacking"),
        pytest.param(
            "def run():\n    if (VALUE := (1,)):\n        return VALUE\n", id="immutable-walrus"
        ),
        pytest.param(
            'def go():\n    cache = {}\n    cache.setdefault("rows", []).append("x")\n',
            id="local-borrow",
        ),
        pytest.param(
            'from types import MappingProxyType\nTABLE = MappingProxyType({"a": ("b",)})\n'
            'def read():\n    return TABLE.get("a")\n',
            id="read-only-get",
        ),
    ],
)
def test_r8_allowed_immutable_forms(body: str, tmp_path: Path) -> None:
    assert scan_package(_write_package(tmp_path, body)) == []


@pytest.mark.parametrize(
    "statement",
    [
        "get_settings().web_user_agent = agent",
        "get_settings().web_user_agent += agent",
        "del get_settings().web_user_agent",
    ],
    ids=["assign", "augment", "delete"],
)
def test_r8_settings_fields_are_read_only(statement: str, tmp_path: Path) -> None:
    body = f"from app.core.config import get_settings\ndef go(agent):\n    {statement}\n"
    violations = scan_package(_write_package(tmp_path, body))
    assert any(v.rule == "settings-seam" and "read-only" in v.detail for v in violations)


@pytest.mark.parametrize(
    "body",
    [
        "COUNT = 0\ndef go():\n    global COUNT\n    COUNT = 1\n",
        "COUNT = 0\ndef outer():\n    COUNT = 0\n    def inner():\n"
        "        nonlocal COUNT\n        COUNT = 1\n",
    ],
    ids=["global", "nonlocal"],
)
def test_r8_module_names_cannot_be_rebound_in_functions(body: str, tmp_path: Path) -> None:
    violations = scan_package(_write_package(tmp_path, body))
    assert any(v.rule == "no-mutable-module-state" and "rebind" in v.detail for v in violations)


@pytest.mark.parametrize("depth", [1, 3, 8])
@pytest.mark.parametrize("operation", ["append", "assign", "annotate", "augment", "delete"])
def test_r7_module_state_receiver_chains(depth: int, operation: str, tmp_path: Path) -> None:
    receiver = "CACHE" + ".rows['items']" * depth
    statements = {
        "append": f"{receiver}.append(email)",
        "assign": f"{receiver}['email'] = email",
        "annotate": f"{receiver}.email: str = email",
        "augment": f"{receiver}['emails'] += [email]",
        "delete": f"del {receiver}.email",
    }
    body = f"CACHE = {{}}\ndef health_email(email):\n    {statements[operation]}\n"
    violations = scan_package(_write_package(tmp_path, body))
    assert any(v.rule == "no-mutable-module-state" and "CACHE" in v.detail for v in violations)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            'CACHE = {"emails": []}\ndef go(email):\n    CACHE["emails"].append(email)\n',
            id="reported-append",
        ),
        pytest.param(
            'CACHE = {"health": {}}\ndef go(email):\n    CACHE["health"]["email"] = email\n',
            id="reported-write",
        ),
        pytest.param(
            'CACHE, UNUSED = {}, None\ndef go():\n    CACHE["rows"].clear()\n', id="tuple-binding"
        ),
        pytest.param(
            '[UNUSED, [CACHE]] = [None, [{}]]\ndef go():\n    CACHE.rows["items"].clear()\n',
            id="nested-list-binding",
        ),
        pytest.param(
            'UNUSED, *CACHE = None, {}\ndef go():\n    CACHE[0]["items"].clear()\n',
            id="starred-binding",
        ),
        pytest.param(
            'CACHE = {}\ndef go(email):\n    def remember(default=CACHE["rows"].append(email)):\n'
            "        return default\n",
            id="definition-default",
        ),
        pytest.param(
            'CACHE = {}\ndef go(email):\n    CACHE["rows"]["email"], local = email, None\n',
            id="unpacked-store",
        ),
        pytest.param(
            'CACHE = {}\ndef go():\n    del CACHE["rows"]["email"], CACHE.rows[0]\n',
            id="multiple-delete",
        ),
        pytest.param(
            'if True:\n    CACHE = {}\ndef go():\n    CACHE["rows"].clear()\n',
            id="conditional-binding",
        ),
        pytest.param(
            'from .helpers import CACHE\ndef go():\n    CACHE["rows"].clear()\n',
            id="imported-binding",
        ),
        pytest.param('CACHE = {"rows": []}\nCACHE["rows"].append("x")\n', id="module-call"),
        pytest.param('CACHE = {"rows": {}}\nCACHE["rows"]["email"] = "x"\n', id="module-store"),
    ],
)
def test_r7_module_state_binding_forms(body: str, tmp_path: Path) -> None:
    violations = scan_package(_write_package(tmp_path, body))
    assert any(v.rule == "no-mutable-module-state" and "CACHE" in v.detail for v in violations)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            "from types import MappingProxyType\n"
            'TABLE = MappingProxyType({"rows": (MappingProxyType({"email": "a"}),)})\n'
            'def read():\n    return TABLE["rows"][0]["email"]\n',
            id="read-only-nested-table",
        ),
        pytest.param(
            'CACHE = None\ndef go(CACHE):\n    CACHE.rows["items"].append("x")\n',
            id="parameter-shadow",
        ),
        pytest.param(
            'CACHE = None\ndef go():\n    CACHE = {}\n    CACHE["rows"][0].clear()\n',
            id="local-shadow",
        ),
        pytest.param(
            "CACHE = None\nclass C:\n    CACHE = ()\n"
            "    def go(self):\n        CACHE = {}\n        CACHE.clear()\n",
            id="class-method-local-shadow",
        ),
    ],
)
def test_r7_module_state_chain_positive_controls(body: str, tmp_path: Path) -> None:
    assert scan_package(_write_package(tmp_path, body)) == []


@pytest.mark.parametrize(
    "method", ["difference_update", "intersection_update", "symmetric_difference_update"]
)
def test_r7_module_state_set_mutators(method: str, tmp_path: Path) -> None:
    body = f"CACHE = {{}}\ndef go(items):\n    CACHE['rows'].members.{method}(items)\n"
    violations = scan_package(_write_package(tmp_path, body))
    assert any(
        v.rule == "no-mutable-module-state" and "mutates module state" in v.detail
        for v in violations
    )


def test_r7_module_state_pattern_binding(tmp_path: Path) -> None:
    body = (
        'match {}:\n    case {"cache": CACHE}:\n        pass\n'
        'def go():\n    CACHE["rows"].clear()\n'
    )
    violations = scan_package(_write_package(tmp_path, body))
    assert any(v.rule == "no-mutable-module-state" and "CACHE" in v.detail for v in violations)


@pytest.mark.parametrize(
    "definition",
    [
        pytest.param(
            'def go():\n    return [CACHE for CACHE in CACHE["rows"].pop()]\n',
            id="comprehension-first-iterable",
        ),
        pytest.param('def go(CACHE: CACHE["rows"].pop()):\n    pass\n', id="parameter-annotation"),
        pytest.param('def go() -> CACHE["rows"].pop():\n    pass\n', id="return-annotation"),
        pytest.param('class C(CACHE["rows"].pop()):\n    pass\n', id="class-base"),
        pytest.param('class C(metaclass=CACHE["rows"].pop()):\n    pass\n', id="class-keyword"),
        pytest.param(
            'def go(values):\n    return [None for CACHE["row"] in values]\n',
            id="comprehension-store",
        ),
        pytest.param(
            'def go(manager):\n    with manager as CACHE["row"]:\n        pass\n', id="with-store"
        ),
    ],
)
def test_r7_module_state_enclosing_expressions(definition: str, tmp_path: Path) -> None:
    violations = scan_package(_write_package(tmp_path, "CACHE = {}\n" + definition))
    assert any(v.rule == "no-mutable-module-state" and "CACHE" in v.detail for v in violations)


def test_r7_comprehension_enclosing_local_is_allowed(tmp_path: Path) -> None:
    body = (
        'CACHE = None\ndef go():\n    CACHE = {"rows": []}\n'
        '    return [CACHE for CACHE in CACHE["rows"].pop()]\n'
    )
    assert scan_package(_write_package(tmp_path, body)) == []


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(
            "CACHE, UNUSED = {}, None\ndef health_email(email):\n"
            '    previous = CACHE.get("email")\n    CACHE["email"] = email\n'
            "    return previous or email\n",
            "writes to module-level `CACHE`",
            id="tuple-mutation",
        ),
        pytest.param(
            '[UNUSED, [CACHE]] = [None, [{}]]\ndef go():\n    CACHE.setdefault("email", "a")\n',
            "`CACHE.setdefault(...)` mutates module state",
            id="nested-list-mutation",
        ),
        pytest.param(
            'UNUSED, *CACHE = None, {}\ndef go():\n    CACHE.append("a")\n',
            "`CACHE.append(...)` mutates module state",
            id="starred-mutation",
        ),
        pytest.param(
            "cache, unused = {}, None\n",
            "module-level mutable container `cache`",
            id="tuple-literal",
        ),
        pytest.param(
            "unused, [cache] = None, [{}]\n",
            "module-level mutable container `cache`",
            id="nested-literal",
        ),
        pytest.param(
            "HEAD, *cache = 0, 1\n",
            "module-level mutable container `cache`",
            id="starred-literal",
        ),
        *[
            pytest.param(
                "CACHE = {}\ndef health_email(email):\n    "
                + definition
                + "\n    return remember()\n",
                "`CACHE.setdefault(...)` mutates module state",
                id=label,
            )
            for label, definition in (
                (
                    "positional-default",
                    'def remember(default=CACHE.setdefault("email", email)):\n'
                    "        return default",
                ),
                (
                    "keyword-default",
                    'def remember(*, CACHE=CACHE.setdefault("email", email)):\n'
                    "        return CACHE",
                ),
                (
                    "async-default",
                    'async def remember(default=CACHE.setdefault("email", email)):\n'
                    "        return default",
                ),
                (
                    "lambda-default",
                    'remember = lambda default=CACHE.setdefault("email", email): default',
                ),
            )
        ],
    ],
)
def test_r6_module_state_bindings_and_defaults(body: str, expected: str, tmp_path: Path) -> None:
    """Direct module state stays forbidden through unpacking/defaults (R6-001)."""
    violations = scan_package(_write_package(tmp_path, body))
    assert any(
        v.rule == "no-mutable-module-state" and expected in v.detail for v in violations
    ), f"missed module state: {[str(v) for v in violations]}"


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            "from types import MappingProxyType as Proxy\n"
            'TABLE, (OTHER,), TAIL = Proxy({"a": "b"}), (Proxy({"c": "d"}),), ("e",)\n'
            'def read():\n    return TABLE["a"], OTHER["c"], TAIL[0]\n',
            id="read-only-unpacked-tables",
        ),
        pytest.param(
            "CACHE = None\ndef go(email):\n    CACHE = {}\n"
            '    def remember(default=None):\n        return CACHE.setdefault("email", email)\n'
            "    return remember()\n",
            id="enclosing-local-default",
        ),
        pytest.param(
            "CACHE = None\ndef go(email):\n    CACHE = {}\n"
            '    remember = lambda default=None: CACHE.setdefault("email", email)\n'
            "    return remember()\n",
            id="enclosing-local-lambda-default",
        ),
    ],
)
def test_r6_module_state_positive_controls(body: str, tmp_path: Path) -> None:
    assert scan_package(_write_package(tmp_path, body)) == []


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(
            "from ...core.config import get_settings as cfg\n"
            "def go():\n    return cfg().database_url\n",
            "may import only `get_settings`, unaliased",
            id="relative-accessor-alias",
        ),
        pytest.param(
            "def go():\n    from ...core.config import Settings as LocalSettings\n"
            "    return LocalSettings().database_url\n",
            "may import only `get_settings`, unaliased",
            id="local-relative-type-alias",
        ),
        pytest.param(
            "from app.core import config as cfg\ndef go():\n"
            "    return cfg.get_settings().database_url\n",
            "imports `app.core.config` wholesale",
            id="absolute-parent-module",
        ),
        pytest.param(
            "def go():\n    from ...core import config\n"
            "    return config.get_settings().database_url\n",
            "imports `app.core.config` wholesale",
            id="local-relative-parent-module",
        ),
        pytest.param(
            "import app.core as core\ndef go():\n"
            "    return core.config.get_settings().web_user_agent\n",
            "module-qualified `get_settings`",
            id="module-qualified-accessor",
        ),
    ],
)
def test_r6_static_settings_imports(body: str, expected: str, tmp_path: Path) -> None:
    violations = scan_package(_write_package(tmp_path, body))
    assert any(
        v.rule == "settings-seam" and expected in v.detail for v in violations
    ), f"missed static settings access: {[str(v) for v in violations]}"


@pytest.mark.parametrize("method", ["model_dump", "model_copy"])
def test_r6_stored_settings_methods_are_refused(method: str, tmp_path: Path) -> None:
    body = (
        "from app.core.config import get_settings\ndef go():\n"
        f"    bound = get_settings().{method}\n    return bound()\n"
    )
    violations = scan_package(_write_package(tmp_path, body))
    assert any(
        "not an allowed deployment-config field" in v.detail for v in violations
    ), f"retained a settings-bound method: {[str(v) for v in violations]}"


def test_r6_deployment_field_as_subscript_key_is_allowed(tmp_path: Path) -> None:
    body = (
        "from app.core.config import get_settings\ndef provider_option():\n"
        '    by_agent = {get_settings().web_user_agent: "provider-option"}\n'
        "    return by_agent[get_settings().web_user_agent]\n"
    )
    assert scan_package(_write_package(tmp_path, body)) == []


def test_r6_deployment_field_subscript_continuation_is_refused(tmp_path: Path) -> None:
    body = (
        "from app.core.config import get_settings\ndef go():\n"
        "    return get_settings().web_user_agent[0]\n"
    )
    violations = scan_package(_write_package(tmp_path, body))
    assert any("keeps reading past `.web_user_agent`" in v.detail for v in violations)


@pytest.mark.parametrize("label", sorted(_OFFENDERS))
def test_prohibition_scan_bites(label: str, tmp_path: Path) -> None:
    """Each §4 prohibition fails with a message naming the fix."""
    body, expected = _OFFENDERS[label]
    package = _write_package(tmp_path, body)
    violations: list[Violation] = scan_package(package)
    assert violations, f"the prohibition scan missed: {label}"
    assert any(expected in v.detail for v in violations), (
        f"{label}: expected a message containing {expected!r}, got "
        f"{[v.detail for v in violations]}"
    )
    with pytest.raises(AssertionError, match=r"ADR-0019 §4 execution-context"):
        check_execution_context_prohibitions(package)


# --- the settings blacklist is enforced-complete against the live model -------


@pytest.mark.parametrize(
    "field",
    ["audit_db_pool_size", "audit_db_pool_timeout_seconds", "audit_db_operation_timeout_seconds"],
)
def test_connector_cannot_read_independent_audit_database_settings(
    field: str, tmp_path: Path
) -> None:
    body = (
        f"from app.core.config import get_settings\ndef go():\n    return get_settings().{field}\n"
    )
    violations = scan_package(_write_package(tmp_path, body))
    assert any(
        v.rule == "settings-seam" and "Lumen's independent audit database" in v.detail
        for v in violations
    ), [str(v) for v in violations]


def test_connector_cannot_read_test_password_hashing_policy(tmp_path: Path) -> None:
    body = (
        "from app.core.config import get_settings\n"
        "def go():\n    return get_settings().test_fast_password_hashing\n"
    )
    violations = scan_package(_write_package(tmp_path, body))
    assert any(
        v.rule == "settings-seam" and "Lumen's password-hashing policy" in v.detail
        for v in violations
    ), [str(v) for v in violations]


def test_settings_classification_is_complete() -> None:
    """Every ``Settings`` field is classified forbidden-infra XOR allowed-config.

    The one remaining way the sealed seam could fail open: ``FORBIDDEN_SETTINGS``
    is a hand-maintained blacklist, and the field-name check at the tail of the
    seam only bites for names on it. Add a new infra field to ``Settings`` (a
    second Redis URL, another credential) and forget to list it, and a connector
    reads ``get_settings().<that_field>`` straight through the *legal* shape —
    bounded and reviewable, but silent.

    Reflecting over ``Settings.model_fields`` converts that fail-open-silent into
    fail-closed-at-CI: a field in neither set breaks this test and forces a human
    to decide forbidden or allowed. Deriving the allowed set as "everything not
    forbidden" would defeat the point — it must be *explicitly* listed, so a new
    field lands in neither and trips here. Same source-derived shape as
    ``test_code_token_matches_every_code_the_repo_already_uses``.
    """
    from app.core.config import Settings

    model_fields = set(Settings.model_fields)
    forbidden = set(FORBIDDEN_SETTINGS)
    allowed = set(ALLOWED_DEPLOYMENT_CONFIG)

    overlap = sorted(forbidden & allowed)
    assert not overlap, (
        f"these Settings fields are BOTH forbidden and allowed: {overlap} — a field is "
        "one or the other, never both"
    )

    stale = sorted((forbidden | allowed) - model_fields)
    assert not stale, (
        f"these classified names are not fields on the live Settings model: {stale} — a "
        "renamed or removed field left a dangling classification"
    )

    unclassified = sorted(model_fields - forbidden - allowed)
    assert not unclassified, (
        f"these Settings fields are classified as NEITHER forbidden-infra nor "
        f"allowed deployment-config: {unclassified}. A connector can read each of them "
        "through the legal `get_settings().<field>` shape, so each needs a conscious "
        "decision: add it to FORBIDDEN_SETTINGS (with a reason) if it names Lumen's own "
        "infrastructure or a credential, else to ALLOWED_DEPLOYMENT_CONFIG. This test "
        "fails closed precisely so that decision is never skipped "
        "(tests/conformance/prohibitions.py)."
    )


def test_settings_completeness_guard_bites_on_an_unclassified_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard's own bite: an unclassified field must fail, not pass silently.

    Exercise the actual guard, not a duplicate set-difference calculation.
    The reflected field mapping is patched only for this test and restored by
    pytest; no settings instance or product file is changed.
    """

    from app.core.config import Settings

    monkeypatch.setitem(Settings.model_fields, "a_new_unclassified_infra_url", object())
    with pytest.raises(AssertionError, match="a_new_unclassified_infra_url"):
        test_settings_classification_is_complete()


def test_no_connector_reads_a_forbidden_setting_today() -> None:
    """Belt-and-braces: the real connectors are clean under the expanded blacklist.

    Expanding FORBIDDEN_SETTINGS (this round added opensearch/openrouter/…) must
    not retroactively flag a shipping connector. It does not — the real packages
    read only their own allowed deployment config — and this keeps that true.
    """
    for name in CONNECTOR_PACKAGES:
        violations = scan_package(connector_package_path(name))
        seam = [v for v in violations if v.rule == "settings-seam"]
        assert not seam, f"{name} now trips the settings seam: {[str(v) for v in seam]}"


def test_real_connectors_are_scanned_not_skipped() -> None:
    """Guard the scan itself: it must actually find and parse real modules.

    A path bug (empty package, wrong root) would make every prohibition test
    above pass by scanning nothing.
    """
    for name in CONNECTOR_TYPES:
        package = connector_package_path(name)
        modules = sorted(p.name for p in package.rglob("*.py"))
        assert "__init__.py" in modules, f"{name}: no package body found at {package}"
        assert len(modules) >= 2, f"{name}: only {modules} scanned — the connector body is missing"


# --- the enrollment check bites too ------------------------------------------


def _write_connector_package(root: Path, name: str, *, init_body: str) -> Path:
    package = root / name
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text(textwrap.dedent(init_body), encoding="utf-8")
    return package


class _FakeTree:
    """A synthetic package universe: what each package exposes, what enrolled."""

    def __init__(
        self, exposes: dict[str, object], enrolled: dict[str, object] | None = None
    ) -> None:
        self.exposes = exposes
        self.enrolled = exposes if enrolled is None else enrolled

    @property
    def packages(self) -> list[str]:
        return sorted(self.exposes)

    def load(self, package: str) -> object | None:
        value = self.exposes[package]
        if isinstance(value, Exception):
            raise value
        return value

    def resolve(self, name: str) -> object | None:
        return self.enrolled.get(name)


def _conforming(name: str) -> object:
    """A minimal conformant connector carrying ``name``."""

    class _Ok(_GoodConnector):
        pass

    connector = _Ok()
    connector.name = name  # type: ignore[misc]
    return connector


def test_enrollment_bites_a_junk_connector_whose_name_is_a_registry_key() -> None:
    """The reviewer's reproduction: name-membership is not enrollment.

    ``foo`` exposes ``object()`` and the registry key ``foo`` exists (claimed by
    something else entirely). A membership check passes this; checking the
    object does not.
    """
    tree = _FakeTree(exposes={"foo": object()}, enrolled={"foo": _conforming("foo")})
    with pytest.raises(AssertionError, match=r"does not satisfy the connector protocol"):
        check_registry_enrollment(
            tree.packages, load=tree.load, resolve=tree.resolve, check_surface=_check_surface
        )


def test_enrollment_bites_a_shadowing_alias_package() -> None:
    """A conforming ``_alias`` registering as ``name="foo"`` covers for ``foo``.

    Conformance would then exercise ``_alias`` while the enrollment scan is
    satisfied by ``foo`` — the identity check is what separates them. Note the
    package universe includes ``_``-prefixed directories, because the registry's
    own scan does.
    """
    impostor = _conforming("foo")
    tree = _FakeTree(
        exposes={"_alias": impostor, "foo": _conforming("foo")},
        enrolled={"foo": impostor},
    )
    with pytest.raises(AssertionError, match=r"resolved a DIFFERENT object for the name 'foo'"):
        check_registry_enrollment(
            tree.packages, load=tree.load, resolve=tree.resolve, check_surface=_check_surface
        )


def test_enrollment_bites_a_connector_named_for_another_directory() -> None:
    """``bar/CONNECTOR.name == "foo"`` — the directory and the key must agree."""
    tree = _FakeTree(exposes={"bar": _conforming("foo")}, enrolled={"foo": _conforming("foo")})
    with pytest.raises(AssertionError, match=r"does not satisfy the connector protocol"):
        check_registry_enrollment(
            tree.packages, load=tree.load, resolve=tree.resolve, check_surface=_check_surface
        )


def test_enrollment_bites_a_package_without_connector() -> None:
    """A connector package that forgot the drop-in sentinel entirely."""
    tree = _FakeTree(exposes={"forgot": None})
    with pytest.raises(AssertionError, match=r"has no module-level CONNECTOR"):
        check_registry_enrollment(
            tree.packages, load=tree.load, resolve=tree.resolve, check_surface=_check_surface
        )


def test_enrollment_bites_an_unimportable_package() -> None:
    """A package that raises on import is skipped by the registry too."""
    tree = _FakeTree(exposes={"broken": ImportError("boom")})
    with pytest.raises(AssertionError, match=r"could not be imported"):
        check_registry_enrollment(
            tree.packages, load=tree.load, resolve=tree.resolve, check_surface=_check_surface
        )


def test_enrollment_bites_a_conforming_but_unregistered_connector() -> None:
    """Conformant, but the registry has no entry at all for its name."""
    tree = _FakeTree(exposes={"alpha": _conforming("alpha")}, enrolled={})
    with pytest.raises(AssertionError, match=r"the registry has\s+no entry"):
        check_registry_enrollment(
            tree.packages, load=tree.load, resolve=tree.resolve, check_surface=_check_surface
        )


def test_enrollment_passes_a_fully_enrolled_tree() -> None:
    """Control: conformant, correctly named, and identical to what enrolled."""
    tree = _FakeTree(exposes={"alpha": _conforming("alpha"), "beta": _conforming("beta")})
    check_registry_enrollment(
        tree.packages, load=tree.load, resolve=tree.resolve, check_surface=_check_surface
    )


def test_enrollment_refuses_to_pass_vacuously() -> None:
    """An empty universe is a broken scan, not a clean bill of health."""
    with pytest.raises(AssertionError, match=r"no connector packages discovered"):
        check_registry_enrollment(
            [], load=lambda _p: None, resolve=lambda _n: None, check_surface=_check_surface
        )


# --- the framework's own contract the guide documents ------------------------


def test_capability_getters_are_presence_based() -> None:
    """Capability detection is duck-typed off the object (ADR-0019 §4).

    The guide tells authors "add the method, the framework picks it up" — this
    is that promise, pinned: no registry edit, no declaration list.
    """
    web = get_connector("web")
    gdrive = get_connector("gdrive")
    assert get_oauth_spec(web) is None and get_oauth_spec(gdrive) is not None
    assert get_fetch_changes(web) is None and get_fetch_changes(gdrive) is not None
    assert get_map_acl(web) is None and get_map_acl(gdrive) is not None
    assert kit.declared_capabilities(web) == frozenset()
    assert kit.declared_capabilities(gdrive) == frozenset(
        {"oauth_spec", "fetch_changes", "map_acl"}
    )


async def test_full_sync_result_is_iterable_as_the_base_protocol() -> None:
    """``FullSyncResult`` satisfies ``sync``'s ``Iterable[FetchedDoc]`` contract.

    The compatibility seam the guide points at: a capability-declaring connector
    can carry the baseline cursor back without breaking a base-protocol caller.
    """
    doc = FetchedDoc(title="t", text="x", url="https://example.test/x")
    result = FullSyncResult(docs=(doc,), baseline_cursor="token-1", skipped_count=2)
    assert list(result) == [doc]
    kit.check_domain_documents(result, connector_name="synthetic", where="FullSyncResult")


# NOTE: the ACL write-mode derivation is asserted against a REAL connector in
# `test_sync_returns_domain_documents` (a map_acl-declaring connector must attach
# a SourceAcl to every document it emits). The framework's persistence reaction
# to that — `acl_enforced=true` at the write seam — is covered in
# `test_gdrive_sync_task.py`, which is where the write seam actually lives.
