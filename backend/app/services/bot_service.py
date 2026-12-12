"""Slack & Microsoft Teams Bot orchestration and admin governance (#1132, spec 0054).

Layering (ADR-0004): orchestration only. Composes:
* ``app.domain.bots`` — pure Slack HMAC-SHA256 verification, mention stripping,
  intent classification, and Block Kit / Adaptive Card formatters;
* ``app.auth.bot_auth`` — Microsoft Teams Bot Framework Bearer JWT verification;
* ``app.db.repositories`` — tenant-scoped user/document/grant/group/policy lookups
  plus narrow pre-identity ``BotIdentityLookupRepository`` under ``bind_bypass``
  immediately followed by ``bind_tenant``;
* ``app.retrieval.RetrievalService`` — the single INV-2 permissioned retrieval
  chokepoint;
* ``app.llm.LLMGateway`` — the single LiteLLM caller;
* ``app.services.audit`` — canonical ``AuditSink`` & durable
  ``PermissionDeniedRecorder`` / ``PermissionDeniedContext`` (INV-6).

Security invariants enforced structurally:
* **INV-1 (tenant isolation):** tenant is derived strictly from the verified
  Slack ``team_id`` or Entra ``tenant_id`` binding (never spoofed by cross-tenant
  email or conflicting JWT claims); RLS is bound via ``bind_tenant`` immediately.
* **INV-2 (audience-safe retrieval):** retrieval executes strictly under the
  resolved active ``Principal``; in shared channels, private/restricted documents
  trigger ephemeral-only replies in Slack and are stripped before synthesis in
  Teams so private citations can never leak into public channel messages.
* **INV-3 (grounded citations):** citations are constructed exclusively from
  retrieved, audience-checked passages with deep links back into Lumen.
* **INV-4 (authn):** invalid/expired Slack HMAC signatures and Teams Bearer JWTs
  are rejected with 401; unmapped or deactivated users fail closed with 403 and
  never fall back to a shared/admin principal.
* **INV-6 (audit):** every retrieval emits ``retrieval.query`` (query hash only),
  every reply emits ``answer.generated``, every denial once tenant is known emits
  durable ``permission.denied``, and admin toggles emit ``tenant.settings_updated``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from typing import Any, Protocol
from urllib.parse import parse_qs
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.bot_auth import TeamsBotClaims, TeamsBotJwtVerifier
from app.auth.errors import InvalidTokenError
from app.auth.principal import Principal
from app.core.config import Settings
from app.core.errors import AppError, ForbiddenError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.db.repositories import (
    BotIdentityLookupRepository,
    DocumentRepository,
    GrantRepository,
    GroupRepository,
    TenantToolPolicyRepository,
    UserIdentityRepository,
    UserRepository,
)
from app.db.tenant_context import bind_bypass, bind_tenant
from app.domain.audit import AuditAction, AuditActor
from app.domain.bots import (
    BotAnswer,
    BotCitation,
    BotConversationScope,
    BotIntent,
    BotPlatform,
    BotPolicyStatus,
    BotReplyVisibility,
    BotSignatureError,
    BotThreadMessage,
    classify_bot_intent,
    format_slack_block_kit_reply,
    format_teams_adaptive_card_reply,
    parse_bot_platform,
    strip_bot_mention,
    verify_slack_signature,
)
from app.domain.entities import AuditOutcome, GroupKind, User
from app.domain.retrieval import RetrievedPassage
from app.llm import LLMGateway
from app.retrieval import RetrievalService
from app.services.audit import (
    AuditSink,
    PermissionDeniedContext,
    PermissionDeniedRecorder,
    audited_resource,
)
from app.services.prompts.bot_prompts import (
    BOT_EMPTY_THREAD_FALLBACK,
    BOT_NO_SOURCES_FALLBACK,
    BOT_PRIVATE_CHANNEL_REDIRECT,
    build_bot_qa_messages,
    build_bot_thread_summary_messages,
)

log = get_logger(__name__)

# Reserved keys stored in tenant_tool_policy (tenant-scoped, RLS-protected, no migration needed).
BOT_POLICY_KEYS: dict[BotPlatform, str] = {
    BotPlatform.SLACK: "bot:slack",
    BotPlatform.TEAMS: "bot:teams",
}

_BOT_RETRIEVAL_TOP_K = 6
_BOT_SYNTHESIS_MAX_PASSAGES = 4
_BOT_MAX_TOKENS = 600


class BotUserDirectory(Protocol):
    """Optional external user-email resolver (e.g. Slack ``users.info``)."""

    async def lookup_email(self, *, platform: BotPlatform, external_user_id: str) -> str | None: ...


class BotThreadFetcher(Protocol):
    """Optional external thread-transcript fetcher (e.g. Slack ``conversations.replies``)."""

    async def fetch_thread(
        self,
        *,
        platform: BotPlatform,
        channel_id: str,
        thread_id: str,
    ) -> list[BotThreadMessage]: ...


def _hash_query(query: str) -> str:
    """Non-reversible SHA-256 hash for ``retrieval.query`` audit rows (INV-6)."""
    return hashlib.sha256(query.encode("utf-8")).hexdigest()


def _non_empty_str(value: object) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned:
            return cleaned
    return None


def _parse_inline_thread_messages(raw: object) -> list[BotThreadMessage]:
    """Parse optional inline thread transcript messages defensively."""
    if not isinstance(raw, list):
        return []
    messages: list[BotThreadMessage] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        text = _non_empty_str(item.get("text"))
        if not text:
            continue
        author = (
            _non_empty_str(item.get("author")) or _non_empty_str(item.get("user")) or "participant"
        )
        ts = _non_empty_str(item.get("ts")) or _non_empty_str(item.get("timestamp"))
        messages.append(BotThreadMessage(author=author, text=text, timestamp=ts))
    return messages


def _deployment_enabled(settings: Settings, platform: BotPlatform) -> bool:
    if platform == BotPlatform.SLACK:
        return settings.slack_bot_enabled
    return settings.teams_bot_enabled


class BotAdminService:
    """Per-tenant admin governance for Slack & Microsoft Teams bot enablement (AC-3)."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        settings: Settings,
        audit: AuditSink,
        denials: PermissionDeniedContext,
        request_id: str,
        source_ip: str,
    ) -> None:
        denials.assert_user(tenant_id, actor_id)
        self._session = session
        self._tenant_id = tenant_id
        self._actor_id = actor_id
        self._settings = settings
        self._audit = audit
        self._denials = denials
        self._request_id = request_id
        self._source_ip = source_ip
        self._policies = TenantToolPolicyRepository(session, tenant_id)

    async def list_policies(self) -> list[BotPolicyStatus]:
        """Return effective deployment + per-tenant enablement for Slack and Teams."""
        results: list[BotPolicyStatus] = []
        for platform in (BotPlatform.SLACK, BotPlatform.TEAMS):
            override = await self._policies.get_by_tool(BOT_POLICY_KEYS[platform])
            dep_enabled = _deployment_enabled(self._settings, platform)
            tenant_enabled = True if override is None else bool(override.enabled)
            results.append(
                BotPolicyStatus(
                    platform=platform,
                    deployment_enabled=dep_enabled,
                    tenant_enabled=tenant_enabled,
                    effective_enabled=dep_enabled and tenant_enabled,
                    is_default=override is None,
                )
            )
        return results

    @audited_resource("bot_policy.update", "bot_policy", "platform")
    async def set_platform_enabled(self, platform: str, *, enabled: bool) -> BotPolicyStatus:
        """Enable or disable a bot platform for this tenant (admin-only, audited)."""
        parsed = parse_bot_platform(platform)
        if parsed is None:
            raise NotFoundError("Bot platform not found.", code="bot_platform_not_found")
        await self._policies.upsert(
            tool_name=BOT_POLICY_KEYS[parsed],
            enabled=enabled,
            requires_approval=False,
            updated_by=self._actor_id,
        )
        await self._audit.emit(
            action=AuditAction.TENANT_SETTINGS_UPDATED,
            actor=AuditActor.user(self._actor_id),
            resource_type="bot_policy",
            resource_id=parsed.value,
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "surface": f"{parsed.value}_bot",
                "platform": parsed.value,
                "enabled": enabled,
            },
        )
        dep_enabled = _deployment_enabled(self._settings, parsed)
        return BotPolicyStatus(
            platform=parsed,
            deployment_enabled=dep_enabled,
            tenant_enabled=enabled,
            effective_enabled=dep_enabled and enabled,
            is_default=False,
        )


class BotService:
    """Orchestrates signed Slack & Microsoft Teams bot webhooks with zero-trust binding."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        settings: Settings,
        gateway: LLMGateway,
        retrieval: RetrievalService,
        make_audit_sink: Callable[[UUID], AuditSink],
        make_denials: Callable[[UUID], PermissionDeniedRecorder],
        teams_verifier: TeamsBotJwtVerifier,
        request_id: str,
        source_ip: str,
        user_directory: BotUserDirectory | None = None,
        thread_fetcher: BotThreadFetcher | None = None,
    ) -> None:
        self._session = session
        self._settings = settings
        self._gateway = gateway
        self._retrieval = retrieval
        self._make_audit_sink = make_audit_sink
        self._make_denials = make_denials
        self._teams_verifier = teams_verifier
        self._request_id = request_id
        self._source_ip = source_ip
        self._user_directory = user_directory
        self._thread_fetcher = thread_fetcher

    # --- Slack Events API (POST /api/v1/bots/slack/events) ------------------

    async def handle_slack_event(
        self,
        raw_body: bytes,
        *,
        timestamp_header: str | None,
        signature_header: str | None,
    ) -> dict[str, Any]:
        """Verify Slack HMAC signature, handle url_verification, or answer mention/DM."""
        self._verify_slack_request(
            raw_body=raw_body,
            timestamp_header=timestamp_header,
            signature_header=signature_header,
        )
        try:
            payload: object = json.loads(raw_body)
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValidationError(
                "Malformed Slack event JSON payload.", code="invalid_slack_payload"
            ) from exc
        if not isinstance(payload, dict):
            raise ValidationError(
                "Slack event payload must be a JSON object.", code="invalid_slack_payload"
            )

        payload_type = _non_empty_str(payload.get("type"))
        if payload_type == "url_verification":
            challenge = _non_empty_str(payload.get("challenge"))
            if not challenge:
                raise ValidationError(
                    "Slack url_verification requires a non-empty challenge.",
                    code="invalid_slack_challenge",
                )
            return {"challenge": challenge}

        if payload_type != "event_callback":
            return {"ok": True, "ignored": True}

        event = payload.get("event")
        if not isinstance(event, dict):
            raise ValidationError(
                "Slack event_callback requires an event object.", code="invalid_slack_payload"
            )

        # Ignore bot messages / message edits to avoid infinite reply loops.
        if event.get("bot_id") or event.get("subtype") in {
            "bot_message",
            "message_changed",
            "message_deleted",
        }:
            return {"ok": True, "ignored": True}

        event_type = _non_empty_str(event.get("type"))
        channel_type = _non_empty_str(event.get("channel_type")) or ""
        if event_type not in {"app_mention", "message"}:
            return {"ok": True, "ignored": True}
        if event_type == "message" and channel_type != "im":
            # Only direct messages use plain message events; shared channels use app_mention.
            return {"ok": True, "ignored": True}

        team_id = _non_empty_str(payload.get("team_id")) or _non_empty_str(event.get("team"))
        slack_user_id = _non_empty_str(event.get("user"))
        user_email = _non_empty_str(event.get("user_email"))
        channel_id = _non_empty_str(event.get("channel")) or ""
        thread_ts = _non_empty_str(event.get("thread_ts")) or _non_empty_str(event.get("ts"))
        raw_text = _non_empty_str(event.get("text")) or ""
        inline_thread = _parse_inline_thread_messages(event.get("thread_messages"))

        scope = (
            BotConversationScope.DIRECT_MESSAGE
            if channel_type == "im" or channel_id.startswith("D")
            else BotConversationScope.SHARED_CHANNEL
        )

        principal = await self._resolve_verified_principal(
            platform=BotPlatform.SLACK,
            workspace_id=team_id,
            external_user_ids=(slack_user_id,) if slack_user_id else (),
            user_email=user_email,
        )

        thread_messages = await self._resolve_thread_messages(
            platform=BotPlatform.SLACK,
            channel_id=channel_id,
            thread_id=thread_ts,
            inline_messages=inline_thread,
        )

        answer = await self._execute_bot_turn(
            platform=BotPlatform.SLACK,
            principal=principal,
            raw_text=raw_text,
            scope=scope,
            thread_messages=thread_messages,
            allow_channel_ephemeral=True,
            conversation_id=channel_id or thread_ts or "slack",
        )
        return format_slack_block_kit_reply(answer, thread_ts=thread_ts)

    # --- Slack Slash Command (POST /api/v1/bots/slack/commands) -------------

    async def handle_slack_command(
        self,
        raw_body: bytes,
        *,
        timestamp_header: str | None,
        signature_header: str | None,
    ) -> dict[str, Any]:
        """Verify Slack HMAC signature and execute ``/lumen`` slash command."""
        self._verify_slack_request(
            raw_body=raw_body,
            timestamp_header=timestamp_header,
            signature_header=signature_header,
        )
        try:
            decoded = raw_body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationError(
                "Malformed Slack slash command body.", code="invalid_slack_payload"
            ) from exc

        form = parse_qs(decoded, keep_blank_values=True)
        team_id = _non_empty_str(form.get("team_id", [""])[0])
        slack_user_id = _non_empty_str(form.get("user_id", [""])[0])
        user_email = _non_empty_str(form.get("user_email", [""])[0])
        channel_id = _non_empty_str(form.get("channel_id", [""])[0]) or ""
        channel_name = (_non_empty_str(form.get("channel_name", [""])[0]) or "").casefold()
        raw_text = _non_empty_str(form.get("text", [""])[0]) or ""
        thread_ts = _non_empty_str(form.get("thread_ts", [""])[0])

        inline_thread: list[BotThreadMessage] = []
        raw_thread_json = _non_empty_str(form.get("thread_messages", [""])[0])
        if raw_thread_json:
            try:
                inline_thread = _parse_inline_thread_messages(json.loads(raw_thread_json))
            except ValueError as exc:
                raise ValidationError(
                    "Invalid thread_messages JSON in slash command.",
                    code="invalid_slack_payload",
                ) from exc

        scope = (
            BotConversationScope.DIRECT_MESSAGE
            if channel_name == "directmessage" or channel_id.startswith("D")
            else BotConversationScope.SHARED_CHANNEL
        )

        principal = await self._resolve_verified_principal(
            platform=BotPlatform.SLACK,
            workspace_id=team_id,
            external_user_ids=(slack_user_id,) if slack_user_id else (),
            user_email=user_email,
        )

        thread_messages = await self._resolve_thread_messages(
            platform=BotPlatform.SLACK,
            channel_id=channel_id,
            thread_id=thread_ts,
            inline_messages=inline_thread,
        )

        answer = await self._execute_bot_turn(
            platform=BotPlatform.SLACK,
            principal=principal,
            raw_text=raw_text,
            scope=scope,
            thread_messages=thread_messages,
            allow_channel_ephemeral=True,
            conversation_id=channel_id or "slash",
        )
        return format_slack_block_kit_reply(answer, thread_ts=thread_ts)

    # --- Microsoft Teams Bot Framework (POST /api/v1/bots/teams/messages) ---

    async def handle_teams_activity(
        self,
        raw_body: bytes,
        *,
        authorization_header: str | None,
    ) -> dict[str, Any]:
        """Verify Bot Framework Bearer JWT and answer Teams @lumen mention or 1:1 chat."""
        token = self._extract_bearer_token(authorization_header)
        claims: TeamsBotClaims = await self._teams_verifier.verify(
            token, expected_app_id=self._settings.teams_bot_app_id
        )

        try:
            activity: object = json.loads(raw_body)
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValidationError(
                "Malformed Teams activity JSON payload.", code="invalid_teams_payload"
            ) from exc
        if not isinstance(activity, dict):
            raise ValidationError(
                "Teams activity payload must be a JSON object.", code="invalid_teams_payload"
            )

        activity_type = _non_empty_str(activity.get("type"))
        if not activity_type:
            raise ValidationError(
                "Teams activity requires a non-empty type.", code="invalid_teams_payload"
            )
        if activity_type != "message":
            return {"type": "message", "ignored": True}

        channel_data = activity.get("channelData")
        channel_data_dict = channel_data if isinstance(channel_data, dict) else {}
        tenant_block = channel_data_dict.get("tenant")
        payload_tenant_id = (
            _non_empty_str(tenant_block.get("id")) if isinstance(tenant_block, dict) else None
        )
        conversation = activity.get("conversation")
        conversation_dict = conversation if isinstance(conversation, dict) else {}
        if payload_tenant_id is None:
            payload_tenant_id = _non_empty_str(conversation_dict.get("tenantId"))

        # Cross-tenant spoofing guard: signed JWT tid MUST NOT conflict with payload tenantId.
        if (
            claims.aad_tenant_id
            and payload_tenant_id
            and claims.aad_tenant_id.casefold() != payload_tenant_id.casefold()
        ):
            raise ForbiddenError(
                "Teams activity tenant does not match verified token tenant.",
                code="bot_tenant_mismatch",
            )

        aad_tenant_id = claims.aad_tenant_id or payload_tenant_id

        sender = activity.get("from")
        sender_dict = sender if isinstance(sender, dict) else {}
        aad_object_id = _non_empty_str(sender_dict.get("aadObjectId"))
        sender_id = _non_empty_str(sender_dict.get("id"))
        sender_email = _non_empty_str(sender_dict.get("email")) or _non_empty_str(
            sender_dict.get("userPrincipalName")
        )
        external_ids = tuple(x for x in (aad_object_id, sender_id) if x is not None)

        conversation_type = (
            _non_empty_str(conversation_dict.get("conversationType")) or ""
        ).casefold()
        scope = (
            BotConversationScope.DIRECT_MESSAGE
            if conversation_type == "personal"
            else BotConversationScope.SHARED_CHANNEL
        )

        conversation_id = _non_empty_str(conversation_dict.get("id")) or "teams"
        activity_id = _non_empty_str(activity.get("id"))
        raw_text = _non_empty_str(activity.get("text")) or ""
        inline_thread = _parse_inline_thread_messages(channel_data_dict.get("threadMessages"))

        principal = await self._resolve_verified_principal(
            platform=BotPlatform.TEAMS,
            workspace_id=aad_tenant_id,
            external_user_ids=external_ids,
            user_email=sender_email,
        )

        thread_messages = await self._resolve_thread_messages(
            platform=BotPlatform.TEAMS,
            channel_id=conversation_id,
            thread_id=activity_id,
            inline_messages=inline_thread,
        )

        # Teams channel replies are visible to every member in the channel; never leak private docs.
        answer = await self._execute_bot_turn(
            platform=BotPlatform.TEAMS,
            principal=principal,
            raw_text=raw_text,
            scope=scope,
            thread_messages=thread_messages,
            allow_channel_ephemeral=False,
            conversation_id=conversation_id,
        )
        return format_teams_adaptive_card_reply(answer, reply_to_id=activity_id)

    # --- Verification & Zero-Trust Identity Resolution (INV-1, INV-4) -------

    def _verify_slack_request(
        self,
        *,
        raw_body: bytes,
        timestamp_header: str | None,
        signature_header: str | None,
    ) -> None:
        try:
            verify_slack_signature(
                signing_secret=self._settings.slack_bot_signing_secret,
                timestamp_header=timestamp_header,
                signature_header=signature_header,
                raw_body=raw_body,
                replay_window_seconds=self._settings.slack_bot_replay_window_seconds,
            )
        except BotSignatureError as exc:
            log.info("bot.slack_signature_rejected", reason=exc.reason)
            raise InvalidTokenError("Invalid Slack webhook signature.") from exc

    @staticmethod
    def _extract_bearer_token(authorization_header: str | None) -> str:
        if not authorization_header:
            raise InvalidTokenError("Missing Bot Framework bearer token.")
        parts = authorization_header.strip().split(None, 1)
        if len(parts) != 2 or parts[0].casefold() != "bearer" or not parts[1].strip():
            raise InvalidTokenError("Missing Bot Framework bearer token.")
        return parts[1].strip()

    async def _resolve_tenant_id(
        self, *, platform: BotPlatform, workspace_id: str | None
    ) -> UUID | None:
        if not workspace_id:
            return None
        bindings = (
            self._settings.slack_bot_tenant_bindings
            if platform == BotPlatform.SLACK
            else self._settings.teams_bot_tenant_bindings
        )
        bound = bindings.get(workspace_id)
        if bound is None and platform == BotPlatform.TEAMS:
            # Entra tenant UUIDs are case-insensitive.
            target = workspace_id.casefold()
            for key, val in bindings.items():
                if key.casefold() == target:
                    bound = val
                    break
        if bound is not None:
            try:
                return UUID(bound)
            except ValueError:
                return None

        # Fall back to unique DB source / Entra IdP binding under narrow pre-identity bypass.
        await bind_bypass(self._session)
        lookup = BotIdentityLookupRepository(self._session)
        if platform == BotPlatform.SLACK:
            return await lookup.find_tenant_id_for_slack_team(workspace_id)
        return await lookup.find_tenant_id_for_teams_tenant(workspace_id)

    async def _resolve_verified_principal(
        self,
        *,
        platform: BotPlatform,
        workspace_id: str | None,
        external_user_ids: tuple[str, ...],
        user_email: str | None,
    ) -> Principal:
        """Fail-closed resolution of verified workspace + user to an active Lumen Principal."""
        if not _deployment_enabled(self._settings, platform):
            tenant_id_opt = await self._resolve_tenant_id(
                platform=platform, workspace_id=workspace_id
            )
            if tenant_id_opt is not None:
                await bind_tenant(self._session, tenant_id_opt)
                await self._record_denial(
                    tenant_id=tenant_id_opt,
                    actor=AuditActor.anonymous(),
                    resource_type="bot_surface",
                    resource_id=platform.value,
                    attempted_action=f"bot.{platform.value}.invoke",
                    reason="bot_disabled_deployment",
                )
            raise ForbiddenError(
                f"{platform.value.title()} bot is disabled for this deployment.",
                code="bot_disabled",
            )

        tenant_id = await self._resolve_tenant_id(platform=platform, workspace_id=workspace_id)
        if tenant_id is None:
            raise ForbiddenError(
                "Workspace is not bound to an active Lumen tenant.",
                code="bot_workspace_unmapped",
            )

        # Immediately bind Postgres RLS to the verified tenant (INV-1).
        await bind_tenant(self._session, tenant_id)

        # Enforce per-tenant admin kill-switch (AC-3).
        policy = await TenantToolPolicyRepository(self._session, tenant_id).get_by_tool(
            BOT_POLICY_KEYS[platform]
        )
        if policy is not None and not policy.enabled:
            await self._record_denial(
                tenant_id=tenant_id,
                actor=AuditActor.anonymous(),
                resource_type="bot_surface",
                resource_id=platform.value,
                attempted_action=f"bot.{platform.value}.invoke",
                reason="bot_disabled_tenant",
            )
            raise ForbiddenError(
                f"{platform.value.title()} bot is disabled by your workspace administrator.",
                code="bot_disabled",
            )

        user = await self._lookup_tenant_user(
            tenant_id=tenant_id,
            platform=platform,
            external_user_ids=external_user_ids,
            user_email=user_email,
        )
        if user is None:
            await self._record_denial(
                tenant_id=tenant_id,
                actor=AuditActor.anonymous(),
                resource_type="bot_identity",
                resource_id=(external_user_ids[0][:120] if external_user_ids else "unknown"),
                attempted_action=f"bot.{platform.value}.identity_resolve",
                reason="unmapped_bot_user",
            )
            raise ForbiddenError(
                "Your chat account is not linked to an active Lumen Copilot user in this tenant.",
                code="bot_user_unmapped",
            )

        if not user.is_active:
            await self._record_denial(
                tenant_id=tenant_id,
                actor=AuditActor.user(user.id),
                resource_type="bot_identity",
                resource_id=str(user.id),
                attempted_action=f"bot.{platform.value}.identity_resolve",
                reason="user_deactivated",
            )
            raise ForbiddenError(
                "Your Lumen Copilot account is deactivated.",
                code="bot_user_deactivated",
            )

        return Principal.from_user(user, auth_method=f"{platform.value}_bot")

    async def _lookup_tenant_user(
        self,
        *,
        tenant_id: UUID,
        platform: BotPlatform,
        external_user_ids: tuple[str, ...],
        user_email: str | None,
    ) -> User | None:
        """Strictly tenant-scoped user lookup: external subject -> SCIM id -> verified email."""
        users = UserRepository(self._session, tenant_id)
        identities = UserIdentityRepository(self._session, tenant_id)

        for ext_id in external_user_ids:
            identity = await identities.find_by_external_subject(ext_id)
            if identity is not None:
                found = await users.get(identity.user_id)
                if found is not None:
                    return found
            scim_user = await users.get_by_scim_external_id(ext_id)
            if scim_user is not None:
                return scim_user

        resolved_email = user_email
        if resolved_email is None and self._user_directory is not None and external_user_ids:
            resolved_email = await self._user_directory.lookup_email(
                platform=platform, external_user_id=external_user_ids[0]
            )

        if resolved_email:
            return await users.get_by_email_casefold(resolved_email)

        return None

    async def _resolve_thread_messages(
        self,
        *,
        platform: BotPlatform,
        channel_id: str,
        thread_id: str | None,
        inline_messages: list[BotThreadMessage],
    ) -> list[BotThreadMessage]:
        if inline_messages:
            return inline_messages
        if self._thread_fetcher is not None and channel_id and thread_id:
            return await self._thread_fetcher.fetch_thread(
                platform=platform, channel_id=channel_id, thread_id=thread_id
            )
        return []

    # --- Grounded Q&A, Audience-Safe Filtering & Thread Summary -------------

    async def _execute_bot_turn(
        self,
        *,
        platform: BotPlatform,
        principal: Principal,
        raw_text: str,
        scope: BotConversationScope,
        thread_messages: Sequence[BotThreadMessage],
        allow_channel_ephemeral: bool,
        conversation_id: str,
    ) -> BotAnswer:
        cleaned = strip_bot_mention(raw_text)
        intent = classify_bot_intent(cleaned, has_thread_context=bool(thread_messages))
        audit = self._make_audit_sink(principal.tenant_id)
        surface = f"{platform.value}_bot"

        if intent == BotIntent.THREAD_SUMMARY:
            return await self._handle_thread_summary(
                principal=principal,
                instruction=cleaned,
                thread_messages=thread_messages,
                scope=scope,
                audit=audit,
                surface=surface,
                conversation_id=conversation_id,
            )

        if not cleaned:
            return BotAnswer(
                text=(
                    "Ask me a question about your organization's knowledge base, or mention "
                    "@lumen summarize this thread in any thread."
                ),
                citations=(),
                visibility=BotReplyVisibility.EPHEMERAL
                if scope == BotConversationScope.SHARED_CHANNEL and allow_channel_ephemeral
                else BotReplyVisibility.PUBLIC,
                intent=BotIntent.QA,
                answer_found=False,
            )

        # 1. Permission-filtered retrieval through the single INV-2 chokepoint.
        passages = await self._retrieval.search(
            principal=principal,
            query=cleaned,
            k=_BOT_RETRIEVAL_TOP_K,
        )
        query_hash = _hash_query(cleaned)
        await audit.emit(
            action=AuditAction.RETRIEVAL_QUERY,
            actor=AuditActor.user(principal.user_id),
            resource_type="bot_query",
            resource_id=query_hash,
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "surface": surface,
                "scope": scope.value,
                "query_hash": query_hash,
                "hit_count": len(passages),
                "document_ids": sorted({str(p.document_id) for p in passages}),
            },
        )

        # 2. Audience-safety check for shared channels (AC-2 / INV-2 / INV-3).
        visibility = BotReplyVisibility.PUBLIC
        private_withheld = False
        grounded_passages: list[RetrievedPassage] = list(passages)

        if scope == BotConversationScope.SHARED_CHANNEL and passages:
            channel_safe_doc_ids = await self._channel_safe_document_ids(
                tenant_id=principal.tenant_id,
                passages=passages,
            )
            has_private = any(p.document_id not in channel_safe_doc_ids for p in passages)
            if has_private:
                if allow_channel_ephemeral:
                    # Slack shared channel: keep the user's permitted passages, force ephemeral!
                    visibility = BotReplyVisibility.EPHEMERAL
                else:
                    # Teams shared channel (public reply): strip private docs BEFORE synthesis!
                    grounded_passages = [
                        p for p in passages if p.document_id in channel_safe_doc_ids
                    ]
                    private_withheld = True

        # 3. Handle zero grounded passages honestly (INV-3).
        if not grounded_passages:
            fallback_text = (
                BOT_PRIVATE_CHANNEL_REDIRECT if private_withheld else BOT_NO_SOURCES_FALLBACK
            )
            await audit.emit(
                action=AuditAction.ANSWER_GENERATED,
                actor=AuditActor.user(principal.user_id),
                resource_type="bot_reply",
                resource_id=query_hash,
                outcome=AuditOutcome.ALLOWED,
                request_id=self._request_id,
                source_ip=self._source_ip,
                metadata={
                    "surface": surface,
                    "intent": BotIntent.QA.value,
                    "scope": scope.value,
                    "visibility": visibility.value,
                    "citation_count": 0,
                    "private_sources_withheld": private_withheld,
                    "answer_found": False,
                },
            )
            return BotAnswer(
                text=fallback_text,
                citations=(),
                visibility=visibility,
                intent=BotIntent.QA,
                private_sources_withheld=private_withheld,
                answer_found=False,
            )

        selected = grounded_passages[:_BOT_SYNTHESIS_MAX_PASSAGES]
        answer_text, model_id = await self._synthesize_qa(
            question=cleaned,
            passages=selected,
            thread_messages=thread_messages,
        )

        # Structural INV-3: citations are built ONLY from selected permitted passages.
        base_url = self._settings.effective_bot_app_base_url
        citations = tuple(
            BotCitation(
                index=idx,
                document_id=p.document_id,
                chunk_id=p.chunk_id,
                document_name=p.document_name,
                snippet=p.text,
                url=f"{base_url}/documents/{p.document_id}",
                char_start=p.char_start,
                char_end=p.char_end,
            )
            for idx, p in enumerate(selected, start=1)
        )

        await audit.emit(
            action=AuditAction.ANSWER_GENERATED,
            actor=AuditActor.user(principal.user_id),
            resource_type="bot_reply",
            resource_id=query_hash,
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "surface": surface,
                "intent": BotIntent.QA.value,
                "scope": scope.value,
                "visibility": visibility.value,
                "citation_count": len(citations),
                "document_ids": sorted({str(c.document_id) for c in citations}),
                "private_sources_withheld": private_withheld,
                "model": model_id,
            },
        )
        return BotAnswer(
            text=answer_text,
            citations=citations,
            visibility=visibility,
            intent=BotIntent.QA,
            private_sources_withheld=private_withheld,
            answer_found=True,
        )

    async def _handle_thread_summary(
        self,
        *,
        principal: Principal,
        instruction: str,
        thread_messages: Sequence[BotThreadMessage],
        scope: BotConversationScope,
        audit: AuditSink,
        surface: str,
        conversation_id: str,
    ) -> BotAnswer:
        if not thread_messages:
            summary_text = BOT_EMPTY_THREAD_FALLBACK
            model_id = "none"
            found = False
        elif getattr(self._gateway, "enabled", True):
            try:
                completion = await self._gateway.chat(
                    build_bot_thread_summary_messages(
                        instruction=instruction,
                        thread_messages=thread_messages,
                    ),
                    max_tokens=_BOT_MAX_TOKENS,
                )
                summary_text = completion.content.strip() or BOT_EMPTY_THREAD_FALLBACK
                model_id = completion.model
                found = bool(completion.content.strip())
            except AppError as exc:
                log.info("bot.thread_summary_fallback", code=exc.code)
                summary_text = self._extractive_thread_summary(thread_messages)
                model_id = "extractive_fallback"
                found = True
        else:
            summary_text = self._extractive_thread_summary(thread_messages)
            model_id = "extractive_fallback"
            found = True

        resource_id = _hash_query(f"{conversation_id}:{len(thread_messages)}")
        await audit.emit(
            action=AuditAction.ANSWER_GENERATED,
            actor=AuditActor.user(principal.user_id),
            resource_type="bot_thread_summary",
            resource_id=resource_id,
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "surface": surface,
                "intent": BotIntent.THREAD_SUMMARY.value,
                "scope": scope.value,
                "visibility": BotReplyVisibility.PUBLIC.value,
                "message_count": len(thread_messages),
                "citation_count": 0,
                "model": model_id,
            },
        )
        return BotAnswer(
            text=summary_text,
            citations=(),
            visibility=BotReplyVisibility.PUBLIC,
            intent=BotIntent.THREAD_SUMMARY,
            answer_found=found,
        )

    async def _synthesize_qa(
        self,
        *,
        question: str,
        passages: Sequence[RetrievedPassage],
        thread_messages: Sequence[BotThreadMessage],
    ) -> tuple[str, str]:
        if getattr(self._gateway, "enabled", True):
            try:
                completion = await self._gateway.chat(
                    build_bot_qa_messages(
                        question=question,
                        passages=passages,
                        thread_messages=thread_messages,
                    ),
                    max_tokens=_BOT_MAX_TOKENS,
                )
                text = completion.content.strip()
                if text:
                    return text, completion.model
            except AppError as exc:
                log.info("bot.qa_synthesis_fallback", code=exc.code)

        # Deterministic grounded extractive fallback when LLM provider is unavailable.
        top = passages[0]
        return f"From {top.document_name} [1]: {top.text[:300]}", "extractive_fallback"

    @staticmethod
    def _extractive_thread_summary(thread_messages: Sequence[BotThreadMessage]) -> str:
        lines = [f"- **{m.author}**: {m.text[:160]}" for m in thread_messages[:5]]
        return "Thread highlights:\n" + "\n".join(lines)

    async def _channel_safe_document_ids(
        self,
        *,
        tenant_id: UUID,
        passages: Sequence[RetrievedPassage],
    ) -> set[UUID]:
        """Return document IDs safe for public shared-channel replies (tenant-wide only)."""
        doc_ids = {p.document_id for p in passages}
        docs = await DocumentRepository(self._session, tenant_id).get_many(doc_ids)

        groups = await GroupRepository(self._session, tenant_id).list_all()
        system_group = next((g for g in groups if g.kind == GroupKind.SYSTEM), None)
        all_member_docs: frozenset[UUID] = frozenset()
        all_member_colls: frozenset[UUID] = frozenset()
        if system_group is not None:
            all_member_docs, all_member_colls = await GrantRepository(
                self._session, tenant_id
            ).granted_resource_ids(
                system_group.id,
                group_ids=frozenset({system_group.id}),
            )

        safe_ids: set[UUID] = set()
        for doc_id, doc in docs.items():
            if doc.acl_enforced:
                if doc.acl_principals is not None and "tenant" in doc.acl_principals:
                    safe_ids.add(doc_id)
            else:
                if doc.id in all_member_docs or doc.collection_id in all_member_colls:
                    safe_ids.add(doc_id)
        return safe_ids

    async def _record_denial(
        self,
        *,
        tenant_id: UUID,
        actor: AuditActor,
        resource_type: str,
        resource_id: str,
        attempted_action: str,
        reason: str,
    ) -> None:
        recorder = self._make_denials(tenant_id)
        await recorder.emit(
            actor=actor,
            resource_type=resource_type,
            resource_id=resource_id,
            attempted_action=attempted_action,
            reason=reason,
            request_id=self._request_id,
            source_ip=self._source_ip,
        )


__all__ = [
    "BOT_POLICY_KEYS",
    "BotAdminService",
    "BotService",
    "BotThreadFetcher",
    "BotUserDirectory",
]
