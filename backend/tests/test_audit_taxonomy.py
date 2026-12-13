"""Audit taxonomy + envelope validation — pure domain (issue #23, spec 0004 §2.4).

These exercise the *policy* half of the audit sink with zero I/O: the event-type
taxonomy is exactly the set spec 0004 §2.4 enumerates, the actor value object
models user / system / anonymous principals, and ``validate_envelope`` is the
fail-closed gate that rejects an event missing a required field **before** any
write (the INV-6 negative is asserted at the service layer in
``test_audit_sink.py``; here we pin the rule itself).
"""

from __future__ import annotations

import uuid

import pytest

from app.domain.audit import (
    AUDIT_ACTIONS,
    AuditAction,
    AuditActor,
    AuditEnvelopeError,
    validate_envelope,
)
from app.domain.entities import AuditOutcome


def test_taxonomy_is_exactly_spec_0004_set() -> None:
    """The action enum is the spec 0004 §2.4 taxonomy + the additive extensions.

    Spec 0004 §2.4 pins the MVP taxonomy; later-accepted features extend it
    additively (deny-by-default is preserved — the set only grows, no action is
    relaxed): ADR-0009 §5 (the connector framework) requires an audit event on
    every source add / sync / delete (``source.*``), and CC-1 / issue #18 (explicit
    ACL grants, spec 0004 §2.2) audits every share grant / revoke
    (``permission.granted`` / ``permission.revoked``); the per-tenant secrets vault
    (issue #209) audits every credential create / access / delete (``secret.*``);
    ADR-0022 §2 (the group access model) audits every group create / rename /
    delete and every membership change (``group.*``) — a change to *who can see
    what* has to be provable after the fact.
    """
    assert {a.value for a in AuditAction} == {
        "auth.login",
        "auth.login_failed",
        "auth.logout",
        # Enterprise identity & OIDC SSO (ADR-0043 §9, #1111, #1112).
        "auth.break_glass_login",
        "auth.session_revoked",
        # Native desktop auth (ADR-0045 §3.2 / §7.2, #1117).
        "auth.native_login",
        "auth.native_refresh",
        "auth.native_refresh_replayed",
        "user.jit_provisioned",
        "user.identity_linked",
        "user.break_glass_updated",
        "idp.created",
        "idp.updated",
        "idp.deleted",
        "idp.tested",
        "tenant.domain_added",
        "tenant.domain_verified",
        "tenant.domain_deleted",
        "tenant.auth_policy_updated",
        # Personal tasks and shared lists (spec 0042).
        "task.create",
        "task.index",
        "task.read",
        "task.update",
        "task_list.create",
        "task_list.index",
        "task_list.invite",
        "task_list.read",
        "task_list.revoke",
        "collection.created",
        "collection.ingestion_diagnostics_viewed",
        "collection.deleted",
        # Direct multipart upload + media transcription (spec 0008 / ADR-0023)
        # — completion keeps the existing document.uploaded action.
        "document.upload_started",
        "document.upload_aborted",
        "document.upload_expired",
        "document.uploaded",
        "document.transcribed",
        "document.viewed",
        "document.downloaded",
        "document.deleted",
        # Full-document summary with explicit coverage (spec 0057, #981).
        "document.summarized",
        # Connector sources (ADR-0009 §5) — additive to the spec 0004 MVP set.
        "source.added",
        "source.synced",
        "source.deleted",
        # Managed-connector OAuth + identity attestation (ADR-0019 §1/§2, #452).
        "source.connected",
        # Bounded, goal-directed web imports (spec 0054, issue #958).
        "web_import.discovered",
        "web_import.committed",
        # Approved connector & MCP server recommendations (spec 0058, issue #1018).
        "integration.recommended",
        "user.identity_attested",
        "retrieval.query",
        "answer.generated",
        "answer.cancelled",
        "approval_mode.updated",
        # An independent copy of a completed prefix (spec 0052).
        "chat.session.forked",
        "permission.denied",
        # Explicit ACL grants (CC-1 / issue #18, spec 0004 §2.2) — additive.
        "permission.granted",
        "permission.revoked",
        "group.created",
        "group.updated",
        "group.deleted",
        "group.member_added",
        "group.member_removed",
        # Admin per-tenant settings write (issue #148) — additive; the first
        # /admin write, a reversible T1 action audited like every consequential
        # action (mission filter #4 "auditable").
        "tenant.settings_updated",
        # Admin per-tenant application logo (branding) — additive; an admin sets or
        # clears the tenant's shell logo, a reversible T1 action audited (INV-6).
        "tenant.branding_updated",
        # Per-user profile avatar (user settings) — additive; a user sets or clears
        # their OWN avatar, a reversible account action audited (INV-6). Not
        # admin-gated: it only ever touches the caller's own row.
        "user.avatar_updated",
        # Per-tenant secrets vault (issue #209) — additive; store/access/delete of
        # an encrypted credential. ``secret.accessed`` records who/what read it,
        # never the value (mission filter #4 "auditable").
        "secret.created",
        "secret.accessed",
        "secret.deleted",
        # Agent/run-produced artifacts (issue #208, CC-12) — additive; every
        # create/download/delete of a produced file is audited (a T1 action).
        "artifact.created",
        "artifact.downloaded",
        "artifact.deleted",
        # Governed tool platform (CC-7 / issue #207) — additive; every tool
        # invocation emits both the intent and the outcome (INV-6).
        "tool.invoked",
        "tool.result",
        # Remote-to-local desktop client tool execution (ADR-0045 §7.2 / #1118).
        "local_tool.invoked",
        "local_tool.approved",
        "local_tool.denied",
        "local_tool.result",
        "local_tool.cancelled",
        # Unified HITL interactive tool approval lifecycle (ADR-0044, #501).
        "tool.approval_requested",
        "tool.approved",
        "tool.approval_denied",
        # Admin per-tenant tool governance (issue #223) — additive; setting a
        # tenant's per-tool enabled/requires_approval override (a T1 governance
        # write) is audited (INV-6). This is the switch the approval gate consults.
        "tool_policy.updated",
        # Custom assistants (ADR-0011 / issue #211) — additive; every assistant
        # lifecycle mutation (create/update/delete/publish/rollback) is audited.
        "assistant.created",
        "assistant.updated",
        "assistant.deleted",
        "assistant.published",
        "assistant.rolled_back",
        # Admin library governance (E6-6/E6-8 / issue #217) — additive; certifying/
        # featuring/deprecating/disabling an assistant + transferring its ownership are
        # admin-only governance actions, each audited (INV-5/INV-6).
        "assistant.certified",
        "assistant.featured",
        "assistant.deprecated",
        "assistant.disabled",
        "assistant.ownership_transferred",
        # Read-only test/preview/debug of a draft assistant (E6-5 / issue #215) —
        # additive; a test run is owner-gated and audited even though it mutates
        # nothing (write-tier tools forced into simulate/deny mode).
        "assistant.tested",
        # Conversational agent builder (E6-1 / issue #213) — additive; drafting a
        # config from a description is audited (INV-6) even though nothing is
        # persisted until the user saves via assistant.created.
        "assistant.drafted",
        # Headless agent runs (ADR-0015 / issue #235) — additive; every run is
        # bracketed by run.started/run.finished (INV-6), actor = the run owner.
        "run.started",
        "run.finished",
        # Run failure & escalation handling (ADR-0015 §6 / E7-5 / issue #239) —
        # additive; an escalated run's human handoff (resume/cancel/reroute) is
        # audited so it is never silently dropped, and the escalate itself is trailed.
        "run.escalated",
        "run.resumed",
        "run.cancelled",
        "run.rerouted",
        # Dynamic per-tenant scheduler (ADR-0015 §6 / issue #236) — additive; every
        # schedule lifecycle mutation + control is audited (INV-6): create/update/
        # delete, pause/resume, and run-now (the owner's control over the schedule; a
        # scheduled fire's run is still audited via run.started/run.finished).
        "schedule.created",
        "schedule.updated",
        "schedule.deleted",
        "schedule.paused",
        "schedule.resumed",
        "schedule.run_now",
        # Scheduled-run delivery (ADR-0015 §6 / issue #238) — additive; a completed
        # run's output is delivered to the owner's in-app inbox (run.delivered),
        # rolled into a periodic in-app digest (run.digest_sent), or marked read by
        # the owner (run.delivery_read). In-app only — no external egress (INV-7).
        "run.delivered",
        "run.delivery_read",
        "run.digest_sent",
        # Sandbox code execution (ADR-0020 / issue #457) — additive; every run is
        # bracketed by code_run.started/code_run.finished (INV-6) and a run refused
        # before execution is audited code_run.denied (never a silent drop).
        "code_run.started",
        "code_run.finished",
        "code_run.denied",
        "code_run.cancelled",
        # Reusable chat-scoped environment lifecycle. Reset/close are destructive to
        # mutable sandbox state and therefore always leave an audit trail (INV-6).
        "sandbox_session.created",
        "sandbox_session.reset",
        "sandbox_session.closed",
        # Admin per-tenant sandbox governance (issue #233) — additive; setting a
        # tenant's enablement/package policy is a T1 governance write audited (INV-6).
        "sandbox_policy.updated",
        # Admin per-tenant autonomy cap (ADR-0011 §3 / issue #218) — additive; setting
        # the tenant's maximum assistant autonomy (the ceiling an assistant's EFFECTIVE
        # autonomy is min'd to) is a T1 governance write audited (INV-6). This is the cap
        # the publish path and the run-time autonomy gate consult.
        "autonomy_cap.updated",
        # Per-tenant MCP server registration (ADR-0012 §5 / issue #226) — additive;
        # register/update/delete of a remote MCP server (a T1 config write) and the
        # on-demand health/discovery probe are each audited (INV-6). The stored
        # credential (CC-C #209) is never in the metadata — only its masked hint.
        "mcp_server.registered",
        "mcp_server.updated",
        "mcp_server.deleted",
        "mcp_server.tested",
        # Per-tenant LLM providers (foundation PR) — additive; register/update/delete
        # of an OpenAI-compatible provider (a T1 admin config write) and the on-demand
        # model-discovery probe are each audited (INV-6). The stored API key (CC-C
        # #209) is never in the metadata — only its masked hint. Routing chat/
        # embeddings through a provider is a follow-up PR.
        "llm_provider.created",
        "llm_provider.updated",
        "llm_provider.deleted",
        "llm_provider.discovered",
        "llm_provider.connection_tested",
        # #416 (ADR-0016 §3.2): the rolling-summary write + the next-answer
        # evidence-rehydration permission check are audited state events.
        "session.summarized",
        "retrieval.evidence_rehydrated",
        # SCIM 2.0 provisioning & bearer-token lifecycle (ADR-0043 §6/§9, #1112).
        "scim.token_created",
        "scim.token_revoked",
        "scim.user_provisioned",
        "scim.user_updated",
        "scim.user_deprovisioned",
        "scim.group_synced",
        "scim.group_deleted",
        # Knowledge Factory (ADR-0046 §7, #1099).
        "knowledge.policy.updated",
        "knowledge.flag.created",
        "knowledge.flag.triaged",
        "knowledge.curator.started",
        "knowledge.curator.finished",
        "knowledge.proposal.created",
        "knowledge.proposal.staged",
        "knowledge.proposal.decided",
        "knowledge.proposal.promoted",
        "knowledge.proposal.invalidated",
        "knowledge.proposal.rolled_back",
        # Reserved for the write tiers (T2+) — present but unused at MVP.
        "action.requested",
        "action.approved",
        "action.executed",
    }


def test_audit_actions_frozenset_mirrors_enum() -> None:
    """The string convenience set mirrors the enum (used for cheap membership)."""
    assert AUDIT_ACTIONS == frozenset(a.value for a in AuditAction)


def test_actor_user_carries_id() -> None:
    uid = uuid.uuid4()
    actor = AuditActor.user(uid)
    assert actor.actor_id == uid
    assert not actor.is_system
    assert not actor.is_anonymous
    assert actor.label == str(uid)


def test_actor_system_has_no_id() -> None:
    actor = AuditActor.system()
    assert actor.actor_id is None
    assert actor.is_system
    assert actor.label == "system"


def test_actor_anonymous_has_no_id() -> None:
    actor = AuditActor.anonymous()
    assert actor.actor_id is None
    assert actor.is_anonymous
    assert actor.label == "anonymous"


def _valid_kwargs() -> dict[str, object]:
    return {
        "tenant_id": uuid.uuid4(),
        "action": AuditAction.RETRIEVAL_QUERY,
        "resource_type": "query",
        "outcome": AuditOutcome.ALLOWED,
        "resource_id": str(uuid.uuid4()),
        "request_id": "req-abc",
        "source_ip": "203.0.113.7",
    }


def test_validate_envelope_accepts_a_complete_event() -> None:
    """A complete envelope passes the gate (returns the action, raises nothing)."""
    validate_envelope(**_valid_kwargs())  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "missing",
    [
        "tenant_id",
        "action",
        "resource_type",
        "outcome",
        # Spec 0004 §2.4 "Required fields (every event)" — enforced fail-closed.
        "resource_id",
        "request_id",
        "source_ip",
    ],
)
def test_validate_envelope_rejects_a_missing_required_field(missing: str) -> None:
    """INV-6 (policy): a missing required field is rejected *before* any write.

    Covers every spec 0004 §2.4 required field validated here — including
    ``resource_id``/``request_id``/``source_ip`` (the spec outranks code,
    AGENTS.md §4).
    """
    kwargs = _valid_kwargs()
    kwargs[missing] = None
    with pytest.raises(AuditEnvelopeError) as excinfo:
        validate_envelope(**kwargs)  # type: ignore[arg-type]
    assert missing in str(excinfo.value)


@pytest.mark.parametrize("blank_field", ["resource_type", "resource_id", "request_id", "source_ip"])
def test_validate_envelope_rejects_a_blank_required_string(blank_field: str) -> None:
    """A whitespace-only required string is as good as missing (fail-closed)."""
    kwargs = _valid_kwargs()
    kwargs[blank_field] = "   "
    with pytest.raises(AuditEnvelopeError) as excinfo:
        validate_envelope(**kwargs)  # type: ignore[arg-type]
    assert blank_field in str(excinfo.value)


def test_validate_envelope_rejects_an_unknown_action_string() -> None:
    """A free-text action outside the taxonomy is rejected (deny by default)."""
    kwargs = _valid_kwargs()
    kwargs["action"] = "totally.made.up"
    with pytest.raises(AuditEnvelopeError):
        validate_envelope(**kwargs)  # type: ignore[arg-type]


def test_validate_envelope_accepts_action_as_string_in_taxonomy() -> None:
    """A taxonomy string (not the enum) is accepted and normalised."""
    kwargs = _valid_kwargs()
    kwargs["action"] = "answer.generated"
    validate_envelope(**kwargs)  # type: ignore[arg-type]


# --- #545: the contract must declare every action the backend can emit ---------


def test_the_contract_declares_exactly_the_actions_the_backend_can_emit() -> None:
    """`AuditEventType` is a CLOSED enum, so drift silently breaks the API (#545).

    `GET /audit?type=` is typed by this enum, and clients are generated from it. It
    had drifted to 19 of 84 values — so 65 emitted actions were unfilterable through
    the documented API and invisible to every generated client, while the events
    themselves were being written all along. A closed enum that omits two thirds of
    its domain is worse than an open one: it looks authoritative.

    Both directions are asserted deliberately. Missing values are the bug that was
    filed; EXTRA values would be the opposite and worse — a contract advertising a
    filter that can never match anything, which reads to a client author as "this
    event type exists but never happens".

    The taxonomy only ever grows, so this test failing means one thing: add the new
    action to `contracts/openapi.yaml` in the same change that adds it here.
    """
    import pathlib

    import yaml

    spec_path = pathlib.Path(__file__).resolve().parents[2] / "contracts" / "openapi.yaml"
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    declared = set(spec["components"]["schemas"]["AuditEventType"]["enum"])
    emittable = {action.value for action in AuditAction}

    assert declared - emittable == set(), "the contract declares actions nothing emits"
    assert emittable - declared == set(), (
        "the backend emits actions the contract does not declare — they are "
        "unfilterable through GET /audit and absent from generated clients"
    )
