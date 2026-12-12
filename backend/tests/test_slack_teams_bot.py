"""Unit, API integration, and security-invariant tests for Slack & Teams bots (#1132).

Covers spec 0054 and Issue #1132 acceptance criteria:
* AC-1: Signed Slack Events API (HMAC-SHA256 + 5-min replay window), Slack ``/lumen``
  slash commands, and Microsoft Teams Bot Framework Bearer JWT (real RS256 JWKS)
  verified end-to-end, mapping callers to active Lumen Principals and returning
  cited Block Kit / Adaptive Card replies with deep links back to Lumen.
* AC-2: Audience-safe channel retrieval — private documents force ephemeral replies
  in Slack shared channels and are stripped before synthesis in Teams shared channels
  so private citations never leak into public channel messages (INV-2 / INV-3).
* AC-3: Thread summarization (``@lumen summarize this thread``) and per-tenant admin
  enable/disable governance (``GET/PUT /api/v1/admin/bots``) with full INV-6 audit trail.
* AC-N (negative): invalid/expired Slack signatures (401), invalid/expired/wrong-aud/HS256
  Teams JWTs (401), cross-tenant spoofing (403), unmapped users fail closed (403 + durable
  ``permission.denied``), deactivated users denied (403 + durable ``permission.denied``),
  non-admin denied on admin bot routes (403), unknown bot platform (404 + durable denial).
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import jwt
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import (
    DbSession,
    get_db_session,
    get_llm_gateway_dep,
    get_settings_dep,
)
from app.api.v1.bots import get_bot_retrieval_service, get_teams_bot_jwt_verifier
from app.auth import (
    InvalidTokenError,
    Principal,
    TeamsBotClaims,
    hash_password,
    mint_access_token,
    verify_teams_bot_jwt_with_jwks,
)
from app.core.config import Settings, get_settings
from app.db import models as db_models
from app.db.repositories import (
    AuditEventRepository,
    ChunkInput,
    ChunkRepository,
    CollectionRepository,
    DocumentRepository,
    GrantRepository,
    GroupRepository,
    SourceRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.audit import AuditAction
from app.domain.bots import (
    BotAnswer,
    BotCitation,
    BotIntent,
    BotReplyVisibility,
    BotSignatureError,
    classify_bot_intent,
    compute_slack_signature,
    format_slack_block_kit_reply,
    format_teams_adaptive_card_reply,
    strip_bot_mention,
    verify_slack_signature,
)
from app.domain.entities import (
    AuditOutcome,
    DocumentStatus,
    GrantPrincipalType,
    GrantResourceType,
    GrantRole,
    Role,
)
from app.domain.llm import ChatMessage, Completion, Embedding, TokenUsage
from app.main import create_app
from app.retrieval import RetrievalService
from app.search.filters import SearchAllowFilter
from app.search.store import SearchHit
from tests._audit_helpers import RecordingDurableAuditTransactions
from tests._db_helpers import copy_sqlite_schema

_PASSWORD = "devpassword"
_SLACK_SIGNING_SECRET = "test-slack-signing-secret-0123456789abcdef"
_TEAMS_APP_ID = "11111111-2222-3333-4444-555555555555"
_SLACK_TEAM_A = "T0ACME001"
_SLACK_TEAM_B = "T0GLOBEX2"
_AAD_TENANT_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_AAD_TENANT_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


def _make_rsa_keypair() -> tuple[rsa.RSAPrivateKey, dict[str, Any]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk["kid"] = "bot-key-1"
    public_jwk["use"] = "sig"
    public_jwk["alg"] = "RS256"
    return private_key, {"keys": [public_jwk]}


def _mint_teams_jwt(
    private_key: rsa.RSAPrivateKey,
    *,
    aud: str = _TEAMS_APP_ID,
    iss: str = "https://api.botframework.com",
    tid: str | None = _AAD_TENANT_A,
    exp_delta_seconds: int = 300,
    kid: str = "bot-key-1",
) -> str:
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "aud": aud,
        "iss": iss,
        "iat": int(now.timestamp()),
        "nbf": int((now - timedelta(seconds=5)).timestamp()),
        "exp": int((now + timedelta(seconds=exp_delta_seconds)).timestamp()),
        "serviceurl": "https://smba.trafficmanager.net/amer/",
    }
    if tid is not None:
        payload["tid"] = tid
    return jwt.encode(payload, private_key, algorithm="RS256", headers={"kid": kid})


def _slack_headers(
    raw_body: bytes,
    *,
    secret: str = _SLACK_SIGNING_SECRET,
    timestamp: int | None = None,
) -> dict[str, str]:
    ts = int(time.time()) if timestamp is None else timestamp
    sig = compute_slack_signature(signing_secret=secret, timestamp=ts, raw_body=raw_body)
    return {
        "X-Slack-Request-Timestamp": str(ts),
        "X-Slack-Signature": sig,
    }


class _FakeBotGateway:
    """Offline LLM gateway double recording calls and returning deterministic answers."""

    enabled = True

    def __init__(self) -> None:
        self.chat_calls: list[list[ChatMessage]] = []

    async def embed(
        self,
        inputs: list[str],
        *,
        cache_namespace: str | None = None,
    ) -> list[Embedding]:
        return [Embedding(vector=[0.1, 0.2, 0.3], model="fake-embed") for _ in inputs]

    async def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: str | None = None,
        max_tokens: int | None = None,
        **kwargs: Any,
    ) -> Completion:
        msg_list = list(messages)
        self.chat_calls.append(msg_list)
        system_prompt = msg_list[0].content if msg_list else ""
        if "summarizing a chat thread" in system_prompt:
            return Completion(
                content="Key decision: launch Q4 roadmap on Friday; Alice owns release notes.",
                model="fake-chat-model",
                finish_reason="stop",
                usage=TokenUsage(prompt_tokens=20, completion_tokens=15, total_tokens=35),
            )
        return Completion(
            content="Based on the sources [1], the policy takes effect on January 15.",
            model="fake-chat-model",
            finish_reason="stop",
            usage=TokenUsage(prompt_tokens=30, completion_tokens=18, total_tokens=48),
        )


class _OverBroadFakeSearchStore:
    """Returns candidate hits across ALL tenants/owners to prove SQL hydration enforces INV-1/2."""

    def __init__(self, hits: list[SearchHit]) -> None:
        self._hits = hits
        self.active_hits: list[SearchHit] = list(hits)

    async def ensure_index(self) -> None:
        return None

    async def hybrid_search(
        self,
        *,
        query_text: str,
        embedding: Sequence[float],
        allow: SearchAllowFilter,
        k: int,
        collection_ids: Sequence[uuid.UUID] | None = None,
        document_ids: Sequence[uuid.UUID] | None = None,
    ) -> list[SearchHit]:
        hits = self.active_hits
        if document_ids is not None:
            allowed_docs = set(document_ids)
            hits = [h for h in hits if h.document_id in allowed_docs]
        return hits[:k]


class _StaticJwksTeamsVerifier:
    """Offline TeamsBotJwtVerifier running real RS256 verification against a test JWKS."""

    def __init__(self, jwks_doc: dict[str, Any]) -> None:
        self._jwks_doc = jwks_doc

    async def verify(self, token: str, *, expected_app_id: str) -> TeamsBotClaims:
        return verify_teams_bot_jwt_with_jwks(
            token,
            expected_app_id=expected_app_id,
            jwks_doc=self._jwks_doc,
        )


class _SeededEnv:
    def __init__(
        self,
        *,
        tenant_a: uuid.UUID,
        tenant_b: uuid.UUID,
        alice_id: uuid.UUID,
        bob_id: uuid.UUID,
        admin_id: uuid.UUID,
        dave_id: uuid.UUID,
        carol_id: uuid.UUID,
        alice_private_doc_id: uuid.UUID,
        alice_private_chunk_id: uuid.UUID,
        org_public_doc_id: uuid.UUID,
        org_public_chunk_id: uuid.UUID,
        bob_private_doc_id: uuid.UUID,
        bob_private_chunk_id: uuid.UUID,
        carol_doc_id: uuid.UUID,
        carol_chunk_id: uuid.UUID,
        rsa_private: rsa.RSAPrivateKey,
        jwks_doc: dict[str, Any],
        embedding_fingerprint: str,
    ) -> None:
        self.tenant_a = tenant_a
        self.tenant_b = tenant_b
        self.alice_id = alice_id
        self.bob_id = bob_id
        self.admin_id = admin_id
        self.dave_id = dave_id
        self.carol_id = carol_id
        self.alice_private_doc_id = alice_private_doc_id
        self.alice_private_chunk_id = alice_private_chunk_id
        self.org_public_doc_id = org_public_doc_id
        self.org_public_chunk_id = org_public_chunk_id
        self.bob_private_doc_id = bob_private_doc_id
        self.bob_private_chunk_id = bob_private_chunk_id
        self.carol_doc_id = carol_doc_id
        self.carol_chunk_id = carol_chunk_id
        self.rsa_private = rsa_private
        self.jwks_doc = jwks_doc
        self.embedding_fingerprint = embedding_fingerprint

    def hit(self, chunk_id: uuid.UUID, document_id: uuid.UUID, score: float) -> SearchHit:
        return SearchHit(
            chunk_id=chunk_id,
            document_id=document_id,
            score=score,
            ingestion_attempt=0,
            embedding_fingerprint=self.embedding_fingerprint,
        )


# ===========================================================================
# 1. Pure domain unit tests (zero mocks)
# ===========================================================================


def test_slack_signature_verification_valid_and_negative_cases() -> None:
    body = b'{"type":"url_verification","challenge":"abc123"}'
    now = 1_700_000_000.0
    valid_sig = compute_slack_signature(
        signing_secret=_SLACK_SIGNING_SECRET, timestamp=int(now), raw_body=body
    )
    verify_slack_signature(
        signing_secret=_SLACK_SIGNING_SECRET,
        timestamp_header=str(int(now)),
        signature_header=valid_sig,
        raw_body=body,
        now_epoch=now + 60,
    )

    with pytest.raises(BotSignatureError, match="not_configured"):
        verify_slack_signature(
            signing_secret="",
            timestamp_header=str(int(now)),
            signature_header=valid_sig,
            raw_body=body,
            now_epoch=now,
        )
    with pytest.raises(BotSignatureError, match="missing_slack_timestamp"):
        verify_slack_signature(
            signing_secret=_SLACK_SIGNING_SECRET,
            timestamp_header=None,
            signature_header=valid_sig,
            raw_body=body,
            now_epoch=now,
        )
    with pytest.raises(BotSignatureError, match="missing_slack_signature"):
        verify_slack_signature(
            signing_secret=_SLACK_SIGNING_SECRET,
            timestamp_header=str(int(now)),
            signature_header=None,
            raw_body=body,
            now_epoch=now,
        )
    with pytest.raises(BotSignatureError, match="invalid_slack_timestamp"):
        verify_slack_signature(
            signing_secret=_SLACK_SIGNING_SECRET,
            timestamp_header="not-an-int",
            signature_header=valid_sig,
            raw_body=body,
            now_epoch=now,
        )
    with pytest.raises(BotSignatureError, match="slack_timestamp_expired"):
        verify_slack_signature(
            signing_secret=_SLACK_SIGNING_SECRET,
            timestamp_header=str(int(now) - 301),
            signature_header=valid_sig,
            raw_body=body,
            now_epoch=now,
        )
    with pytest.raises(BotSignatureError, match="invalid_slack_signature_version"):
        verify_slack_signature(
            signing_secret=_SLACK_SIGNING_SECRET,
            timestamp_header=str(int(now)),
            signature_header="v1=deadbeef",
            raw_body=body,
            now_epoch=now,
        )
    with pytest.raises(BotSignatureError, match="slack_signature_mismatch"):
        verify_slack_signature(
            signing_secret=_SLACK_SIGNING_SECRET,
            timestamp_header=str(int(now)),
            signature_header=valid_sig,
            raw_body=body + b"tampered",
            now_epoch=now,
        )


def test_mention_stripping_and_intent_classification() -> None:
    assert strip_bot_mention("<@U0123LUMEN> What is our PTO policy?") == "What is our PTO policy?"
    assert (
        strip_bot_mention("<at>Lumen Copilot</at> summarize this thread") == "summarize this thread"
    )
    assert strip_bot_mention("@lumen: TL;DR") == "TL;DR"
    assert classify_bot_intent("summarize this thread") == BotIntent.THREAD_SUMMARY
    assert classify_bot_intent("Can you give a quick tl;dr?") == BotIntent.THREAD_SUMMARY
    assert classify_bot_intent("What is our travel reimbursement cap?") == BotIntent.QA


def test_block_kit_and_adaptive_card_citation_formatting() -> None:
    doc_id = uuid.uuid4()
    chunk_id = uuid.uuid4()
    citation = BotCitation(
        index=1,
        document_id=doc_id,
        chunk_id=chunk_id,
        document_name="Handbook.pdf",
        snippet="Employees receive 20 days of PTO per year.",
        url=f"https://app.example.test/documents/{doc_id}",
    )
    answer = BotAnswer(
        text="Employees get 20 days of PTO [1].",
        citations=(citation,),
        visibility=BotReplyVisibility.EPHEMERAL,
        intent=BotIntent.QA,
    )
    slack_payload = format_slack_block_kit_reply(answer, thread_ts="1700000000.000100")
    assert slack_payload["response_type"] == "ephemeral"
    assert slack_payload["thread_ts"] == "1700000000.000100"
    assert any(
        f"<https://app.example.test/documents/{doc_id}|[1] Handbook.pdf>"
        in str(b.get("text", {}).get("text", ""))
        for b in slack_payload["blocks"]
    )

    teams_payload = format_teams_adaptive_card_reply(answer, reply_to_id="act-99")
    assert teams_payload["type"] == "message"
    assert teams_payload["replyToId"] == "act-99"
    card = teams_payload["attachments"][0]["content"]
    assert card["type"] == "AdaptiveCard"
    assert card["version"] == "1.5"
    assert card["actions"][0]["type"] == "Action.OpenUrl"
    assert card["actions"][0]["url"] == f"https://app.example.test/documents/{doc_id}"


def test_teams_jwt_verification_unit_rejects_downgrade_wrong_aud_expired_and_issuer() -> None:
    private_key, jwks_doc = _make_rsa_keypair()

    valid = _mint_teams_jwt(private_key)
    claims = verify_teams_bot_jwt_with_jwks(valid, expected_app_id=_TEAMS_APP_ID, jwks_doc=jwks_doc)
    assert claims.app_id == _TEAMS_APP_ID
    assert claims.aad_tenant_id == _AAD_TENANT_A

    # Wrong audience -> 401
    wrong_aud = _mint_teams_jwt(private_key, aud="other-app-id")
    with pytest.raises(InvalidTokenError):
        verify_teams_bot_jwt_with_jwks(wrong_aud, expected_app_id=_TEAMS_APP_ID, jwks_doc=jwks_doc)

    # Expired token -> 401
    expired = _mint_teams_jwt(private_key, exp_delta_seconds=-300)
    with pytest.raises(InvalidTokenError):
        verify_teams_bot_jwt_with_jwks(expired, expected_app_id=_TEAMS_APP_ID, jwks_doc=jwks_doc)

    # Disallowed issuer -> 401
    bad_iss = _mint_teams_jwt(private_key, iss="https://evil.example.test")
    with pytest.raises(InvalidTokenError):
        verify_teams_bot_jwt_with_jwks(bad_iss, expected_app_id=_TEAMS_APP_ID, jwks_doc=jwks_doc)

    # Symmetric HS256 downgrade -> 401
    hs256_token = jwt.encode(
        {
            "aud": _TEAMS_APP_ID,
            "iss": "https://api.botframework.com",
            "exp": int(time.time()) + 300,
        },
        "symmetric-secret",
        algorithm="HS256",
    )
    with pytest.raises(InvalidTokenError):
        verify_teams_bot_jwt_with_jwks(
            hs256_token, expected_app_id=_TEAMS_APP_ID, jwks_doc=jwks_doc
        )

    # Blank configured app id -> fail closed 401
    with pytest.raises(InvalidTokenError):
        verify_teams_bot_jwt_with_jwks(valid, expected_app_id="", jwks_doc=jwks_doc)


# ===========================================================================
# 2. Full FastAPI integration + security-invariant tests (offline SQLite)
# ===========================================================================


@pytest_asyncio.fixture
async def bot_env() -> (
    AsyncIterator[
        tuple[
            FastAPI,
            async_sessionmaker[AsyncSession],
            _SeededEnv,
            _OverBroadFakeSearchStore,
            _FakeBotGateway,
            RecordingDurableAuditTransactions,
            Settings,
        ]
    ]
):
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    rsa_private, jwks_doc = _make_rsa_keypair()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        fingerprint = get_settings().embedding_space_fingerprint

        async with factory() as seed:
            ta = await TenantRepository(seed).create(name="Acme")
            tb = await TenantRepository(seed).create(name="Globex")

            alice = await UserRepository(seed, ta.id).create(
                email="alice@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
                scim_external_id="U_ALICE_SLACK",
            )
            bob = await UserRepository(seed, ta.id).create(
                email="bob@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
                scim_external_id="U_BOB_SLACK",
            )
            admin = await UserRepository(seed, ta.id).create(
                email="admin@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.ADMIN, Role.MEMBER],
            )
            dave = await UserRepository(seed, ta.id).create(
                email="dave@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
                is_active=False,
                scim_external_id="U_DAVE_DEACTIVATED",
            )
            carol = await UserRepository(seed, tb.id).create(
                email="carol@globex.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
                scim_external_id="U_CAROL_GLOBEX",
            )

            # Bind Slack workspace B via DB Source (testing DB fallback alongside config binding).
            await SourceRepository(seed, tb.id).create(
                owner_id=carol.id,
                type="slack",
                config={"mode": "all_channels", "team_id": _SLACK_TEAM_B},
            )

            # Create collections & documents in Tenant A and Tenant B.
            alice_priv_col = await CollectionRepository(seed, ta.id).create(
                owner_id=alice.id, name="Alice Private", description="Personal notes"
            )
            org_pub_col = await CollectionRepository(seed, ta.id).create(
                owner_id=admin.id, name="Company Handbook", description="Org-wide policies"
            )
            bob_priv_col = await CollectionRepository(seed, ta.id).create(
                owner_id=bob.id, name="Bob Private", description="Bob only"
            )
            carol_col = await CollectionRepository(seed, tb.id).create(
                owner_id=carol.id, name="Globex Secret", description="Tenant B only"
            )

            # Grant org_pub_col to Tenant A's derived "All members" system group.
            all_members_group, _ = await GroupRepository(seed, ta.id).ensure_system_group()
            await GrantRepository(seed, ta.id).create(
                resource_type=GrantResourceType.COLLECTION,
                resource_id=org_pub_col.id,
                principal_type=GrantPrincipalType.GROUP,
                principal_id=all_members_group.id,
                role=GrantRole.VIEWER,
                granted_by=admin.id,
            )

            alice_priv_doc = await DocumentRepository(seed, ta.id).create(
                owner_id=alice.id,
                collection_id=alice_priv_col.id,
                filename="alice-private-comp-plan.pdf",
                mime_type="application/pdf",
                size_bytes=512,
                storage_key=f"{ta.id}/alice-private.pdf",
                status=DocumentStatus.READY,
                acl_enforced=False,
            )
            org_pub_doc = await DocumentRepository(seed, ta.id).create(
                owner_id=admin.id,
                collection_id=org_pub_col.id,
                filename="company-pto-policy.pdf",
                mime_type="application/pdf",
                size_bytes=512,
                storage_key=f"{ta.id}/company-pto.pdf",
                status=DocumentStatus.READY,
                acl_enforced=False,
            )
            bob_priv_doc = await DocumentRepository(seed, ta.id).create(
                owner_id=bob.id,
                collection_id=bob_priv_col.id,
                filename="bob-secret-review.pdf",
                mime_type="application/pdf",
                size_bytes=512,
                storage_key=f"{ta.id}/bob-secret.pdf",
                status=DocumentStatus.READY,
                acl_enforced=False,
            )
            carol_doc = await DocumentRepository(seed, tb.id).create(
                owner_id=carol.id,
                collection_id=carol_col.id,
                filename="globex-ma-targets.pdf",
                mime_type="application/pdf",
                size_bytes=512,
                storage_key=f"{tb.id}/globex-ma.pdf",
                status=DocumentStatus.READY,
                acl_enforced=False,
            )

            async def _add_chunk(tenant_id: uuid.UUID, doc_id: uuid.UUID, text: str) -> uuid.UUID:
                chunks = await ChunkRepository(seed, tenant_id).replace_for_document(
                    doc_id,
                    [
                        ChunkInput(
                            text=text,
                            char_start=0,
                            char_end=len(text),
                        )
                    ],
                )
                await seed.execute(
                    update(db_models.Chunk)
                    .where(db_models.Chunk.id == chunks[0].id)
                    .values(embedding=[0.1, 0.2, 0.3], embedding_fingerprint=fingerprint)
                )
                return chunks[0].id

            alice_priv_chunk = await _add_chunk(
                ta.id,
                alice_priv_doc.id,
                "CONFIDENTIAL_ALICE_SALARY: Alice's private executive compensation plan is $420k.",
            )
            org_pub_chunk = await _add_chunk(
                ta.id,
                org_pub_doc.id,
                "PUBLIC_PTO_POLICY: All Acme employees get 20 days of PTO effective January 15.",
            )
            bob_priv_chunk = await _add_chunk(
                ta.id,
                bob_priv_doc.id,
                "CONFIDENTIAL_BOB_SECRET: Bob's private performance notes.",
            )
            carol_chunk = await _add_chunk(
                tb.id,
                carol_doc.id,
                "CONFIDENTIAL_GLOBEX_SECRET: Tenant B merger target details.",
            )
            await seed.commit()

        seeded = _SeededEnv(
            tenant_a=ta.id,
            tenant_b=tb.id,
            alice_id=alice.id,
            bob_id=bob.id,
            admin_id=admin.id,
            dave_id=dave.id,
            carol_id=carol.id,
            alice_private_doc_id=alice_priv_doc.id,
            alice_private_chunk_id=alice_priv_chunk,
            org_public_doc_id=org_pub_doc.id,
            org_public_chunk_id=org_pub_chunk,
            bob_private_doc_id=bob_priv_doc.id,
            bob_private_chunk_id=bob_priv_chunk,
            carol_doc_id=carol_doc.id,
            carol_chunk_id=carol_chunk,
            rsa_private=rsa_private,
            jwks_doc=jwks_doc,
            embedding_fingerprint=fingerprint,
        )

        all_hits = [
            seeded.hit(seeded.org_public_chunk_id, seeded.org_public_doc_id, 0.95),
            seeded.hit(seeded.alice_private_chunk_id, seeded.alice_private_doc_id, 0.92),
            seeded.hit(seeded.bob_private_chunk_id, seeded.bob_private_doc_id, 0.91),
            seeded.hit(seeded.carol_chunk_id, seeded.carol_doc_id, 0.99),
        ]
        search_store = _OverBroadFakeSearchStore(all_hits)
        fake_gateway = _FakeBotGateway()
        durable_denials = RecordingDurableAuditTransactions()

        base_settings = get_settings()
        bot_settings = base_settings.model_copy(
            update={
                "slack_bot_enabled": True,
                "slack_bot_signing_secret": _SLACK_SIGNING_SECRET,
                "slack_bot_tenant_bindings": {_SLACK_TEAM_A: str(seeded.tenant_a)},
                "teams_bot_enabled": True,
                "teams_bot_app_id": _TEAMS_APP_ID,
                "teams_bot_tenant_bindings": {
                    _AAD_TENANT_A: str(seeded.tenant_a),
                    _AAD_TENANT_B: str(seeded.tenant_b),
                },
                "bot_app_base_url": "https://lumen.acme.test",
            }
        )

        app = create_app(bot_settings)

        async def _override_db() -> AsyncIterator[AsyncSession]:
            async with factory() as session:
                yield session

        def _override_settings() -> Settings:
            return bot_settings

        def _override_gateway() -> _FakeBotGateway:
            return fake_gateway

        def _override_retrieval(session: DbSession) -> RetrievalService:
            return RetrievalService(
                session,
                gateway=fake_gateway,  # type: ignore[arg-type]
                store=search_store,  # type: ignore[arg-type]
            )

        app.dependency_overrides[get_db_session] = _override_db
        app.dependency_overrides[get_settings_dep] = _override_settings
        app.dependency_overrides[get_llm_gateway_dep] = _override_gateway
        app.dependency_overrides[get_bot_retrieval_service] = _override_retrieval
        app.dependency_overrides[get_teams_bot_jwt_verifier] = lambda: _StaticJwksTeamsVerifier(
            seeded.jwks_doc
        )

        from app.api.deps import get_durable_audit_transactions_dep

        app.dependency_overrides[get_durable_audit_transactions_dep] = lambda: durable_denials

        yield app, factory, seeded, search_store, fake_gateway, durable_denials, bot_settings
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_slack_url_verification_and_signature_enforcement(bot_env) -> None:
    app, *_ = bot_env
    body = json.dumps({"type": "url_verification", "challenge": "challenge-xyz"}).encode("utf-8")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Unsigned -> 401
        r_missing = await client.post("/api/v1/bots/slack/events", content=body)
        assert r_missing.status_code == 401

        # Wrong secret -> 401
        r_bad = await client.post(
            "/api/v1/bots/slack/events",
            content=body,
            headers=_slack_headers(body, secret="wrong-secret"),
        )
        assert r_bad.status_code == 401

        # Expired (>5 min old) -> 401
        r_expired = await client.post(
            "/api/v1/bots/slack/events",
            content=body,
            headers=_slack_headers(body, timestamp=int(time.time()) - 400),
        )
        assert r_expired.status_code == 401

        # Valid signed -> 200 challenge echo
        r_ok = await client.post(
            "/api/v1/bots/slack/events",
            content=body,
            headers=_slack_headers(body),
        )
        assert r_ok.status_code == 200
        assert r_ok.json() == {"challenge": "challenge-xyz"}


@pytest.mark.asyncio
async def test_slack_shared_channel_public_vs_ephemeral_and_audit(bot_env) -> None:
    app, factory, seeded, search_store, _, _, _ = bot_env

    # (A) Only org-wide document matches -> public in_channel reply with deep links.
    search_store.active_hits = [
        seeded.hit(seeded.org_public_chunk_id, seeded.org_public_doc_id, 0.95),
        # Cross-tenant & Bob private hits are also offered by the overbroad fake store,
        # proving SQL hydration drops them before audience classification!
        seeded.hit(seeded.bob_private_chunk_id, seeded.bob_private_doc_id, 0.99),
        seeded.hit(seeded.carol_chunk_id, seeded.carol_doc_id, 0.99),
    ]
    question = "What is the company PTO policy?"
    payload = {
        "type": "event_callback",
        "team_id": _SLACK_TEAM_A,
        "event": {
            "type": "app_mention",
            "user": "U_ALICE_SLACK",
            "channel": "C0GENERAL",
            "channel_type": "channel",
            "ts": "1700000001.000100",
            "text": f"<@U0BOT> {question}",
        },
    }
    raw = json.dumps(payload).encode("utf-8")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/bots/slack/events",
            content=raw,
            headers=_slack_headers(raw),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["response_type"] == "in_channel"
        assert data["thread_ts"] == "1700000001.000100"
        cited_doc_ids = {c["document_id"] for c in data["citations"]}
        assert cited_doc_ids == {str(seeded.org_public_doc_id)}
        assert data["citations"][0]["url"] == (
            f"https://lumen.acme.test/documents/{seeded.org_public_doc_id}"
        )
        assert str(seeded.bob_private_doc_id) not in json.dumps(data)
        assert str(seeded.carol_doc_id) not in json.dumps(data)

        # (B) Now Alice's private document matches in a shared channel -> MUST force ephemeral!
        search_store.active_hits = [
            seeded.hit(seeded.alice_private_chunk_id, seeded.alice_private_doc_id, 0.98),
        ]
        priv_payload = {
            "type": "event_callback",
            "team_id": _SLACK_TEAM_A,
            "event": {
                "type": "app_mention",
                "user": "U_ALICE_SLACK",
                "channel": "C0GENERAL",
                "channel_type": "channel",
                "ts": "1700000002.000100",
                "text": "<@U0BOT> What is my compensation plan?",
            },
        }
        priv_raw = json.dumps(priv_payload).encode("utf-8")
        resp_priv = await client.post(
            "/api/v1/bots/slack/events",
            content=priv_raw,
            headers=_slack_headers(priv_raw),
        )
        assert resp_priv.status_code == 200
        priv_data = resp_priv.json()
        assert priv_data["response_type"] == "ephemeral"
        assert {c["document_id"] for c in priv_data["citations"]} == {
            str(seeded.alice_private_doc_id)
        }

    # Verify INV-6 audit trail (query hash only, never raw question text).
    async with factory() as verify_db:
        events = await AuditEventRepository(verify_db, seeded.tenant_a).list_recent(limit=20)
    actions = [e.action for e in events]
    assert AuditAction.RETRIEVAL_QUERY.value in actions
    assert AuditAction.ANSWER_GENERATED.value in actions
    expected_hash = hashlib.sha256(question.encode("utf-8")).hexdigest()
    retrieval_ev = next(
        e
        for e in events
        if e.action == AuditAction.RETRIEVAL_QUERY.value and e.resource_id == expected_hash
    )
    assert retrieval_ev.actor_id == seeded.alice_id
    assert retrieval_ev.metadata["surface"] == "slack_bot"
    assert question not in json.dumps(retrieval_ev.metadata)


@pytest.mark.asyncio
async def test_slack_thread_summary_and_slash_command(bot_env) -> None:
    app, _, seeded, search_store, _, _, _ = bot_env

    # Thread summary via app_mention
    thread_payload = {
        "type": "event_callback",
        "team_id": _SLACK_TEAM_A,
        "event": {
            "type": "app_mention",
            "user": "U_ALICE_SLACK",
            "channel": "C0ENG",
            "channel_type": "channel",
            "thread_ts": "1700000010.000100",
            "text": "<@U0BOT> summarize this thread",
            "thread_messages": [
                {"author": "Alice", "text": "Should we ship the Q4 roadmap on Friday?"},
                {"author": "Bob", "text": "Yes, let's ship Friday. Alice can own release notes."},
            ],
        },
    }
    raw_thread = json.dumps(thread_payload).encode("utf-8")

    # Slash command /lumen in DM
    search_store.active_hits = [
        seeded.hit(seeded.alice_private_chunk_id, seeded.alice_private_doc_id, 0.97),
    ]
    slash_raw = urlencode(
        {
            "team_id": _SLACK_TEAM_A,
            "user_id": "U_ALICE_SLACK",
            "channel_id": "D0DMALICE",
            "channel_name": "directmessage",
            "command": "/lumen",
            "text": "What is my comp plan?",
        }
    ).encode("utf-8")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r_sum = await client.post(
            "/api/v1/bots/slack/events",
            content=raw_thread,
            headers=_slack_headers(raw_thread),
        )
        assert r_sum.status_code == 200
        sum_data = r_sum.json()
        assert sum_data["blocks"][0]["type"] == "header"
        assert sum_data["blocks"][0]["text"]["text"] == "Thread Summary"
        assert "Friday" in sum_data["text"]

        # Valid signed slash command
        r_cmd = await client.post(
            "/api/v1/bots/slack/commands",
            content=slash_raw,
            headers={
                **_slack_headers(slash_raw),
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert r_cmd.status_code == 200
        cmd_data = r_cmd.json()
        assert {c["document_id"] for c in cmd_data["citations"]} == {
            str(seeded.alice_private_doc_id)
        }

        # Invalid signature on slash command -> 401
        r_bad_cmd = await client.post(
            "/api/v1/bots/slack/commands",
            content=slash_raw,
            headers={
                **_slack_headers(slash_raw, secret="bad"),
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert r_bad_cmd.status_code == 401


@pytest.mark.asyncio
async def test_teams_dm_vs_shared_channel_private_doc_non_disclosure(bot_env) -> None:
    app, _, seeded, search_store, fake_gateway, _, _ = bot_env
    token = _mint_teams_jwt(seeded.rsa_private, tid=_AAD_TENANT_A)
    headers = {"Authorization": f"Bearer {token}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Missing / bad JWT -> 401
        r_no_auth = await client.post("/api/v1/bots/teams/messages", json={"type": "message"})
        assert r_no_auth.status_code == 401

        bad_jwt = _mint_teams_jwt(seeded.rsa_private, aud="wrong-app-id")
        r_bad_auth = await client.post(
            "/api/v1/bots/teams/messages",
            json={"type": "message"},
            headers={"Authorization": f"Bearer {bad_jwt}"},
        )
        assert r_bad_auth.status_code == 401

        # 2. Teams 1:1 personal chat -> Alice's private doc IS grounded & cited in Adaptive Card.
        search_store.active_hits = [
            seeded.hit(seeded.alice_private_chunk_id, seeded.alice_private_doc_id, 0.98),
            seeded.hit(seeded.carol_chunk_id, seeded.carol_doc_id, 0.99),
        ]
        dm_activity = {
            "type": "message",
            "id": "teams-dm-1",
            "text": "What is my compensation plan?",
            "from": {"id": "29:alice", "email": "alice@acme.test"},
            "conversation": {"id": "conv-dm-1", "conversationType": "personal"},
            "channelData": {"tenant": {"id": _AAD_TENANT_A}},
        }
        r_dm = await client.post("/api/v1/bots/teams/messages", json=dm_activity, headers=headers)
        assert r_dm.status_code == 200
        dm_body = r_dm.json()
        card = dm_body["attachments"][0]["content"]
        assert card["type"] == "AdaptiveCard"
        assert {c["document_id"] for c in dm_body["citations"]} == {
            str(seeded.alice_private_doc_id)
        }
        assert card["actions"][0]["url"] == (
            f"https://lumen.acme.test/documents/{seeded.alice_private_doc_id}"
        )
        assert str(seeded.carol_doc_id) not in json.dumps(dm_body)

        # 3. Teams SHARED CHANNEL -> Alice's private doc MUST NEVER be exposed in public reply!
        fake_gateway.chat_calls.clear()
        channel_activity = {
            "type": "message",
            "id": "teams-ch-1",
            "text": "<at>Lumen</at> What is my compensation plan?",
            "from": {"id": "29:alice", "email": "alice@acme.test"},
            "conversation": {"id": "19:channel@thread", "conversationType": "channel"},
            "channelData": {"tenant": {"id": _AAD_TENANT_A}},
        }
        r_ch = await client.post(
            "/api/v1/bots/teams/messages", json=channel_activity, headers=headers
        )
        assert r_ch.status_code == 200
        ch_body = r_ch.json()
        assert ch_body["citations"] == []
        assert ch_body["channelData"]["privateSourcesWithheld"] is True
        # Zero leakage: private filename, ID, and snippet never entered LLM prompt or response!
        assert fake_gateway.chat_calls == []
        serialized = json.dumps(ch_body)
        assert "alice-private-comp-plan.pdf" not in serialized
        assert "CONFIDENTIAL_ALICE_SALARY" not in serialized
        assert str(seeded.alice_private_doc_id) not in serialized

        # 4. Teams thread summarization
        thread_activity = {
            "type": "message",
            "id": "teams-th-1",
            "text": "<at>Lumen Copilot</at> summarize this thread",
            "from": {"id": "29:alice", "email": "alice@acme.test"},
            "conversation": {"id": "19:channel@thread", "conversationType": "channel"},
            "channelData": {
                "tenant": {"id": _AAD_TENANT_A},
                "threadMessages": [
                    {"author": "Alice", "text": "Ready to launch Friday."},
                    {"author": "Bob", "text": "Approved!"},
                ],
            },
        }
        r_th = await client.post(
            "/api/v1/bots/teams/messages", json=thread_activity, headers=headers
        )
        assert r_th.status_code == 200
        th_card = r_th.json()["attachments"][0]["content"]
        assert th_card["body"][0]["text"] == "Lumen Copilot — Thread Summary"


@pytest.mark.asyncio
async def test_zero_trust_identity_negatives_unmapped_deactivated_and_cross_tenant(bot_env) -> None:
    app, _, seeded, _, _, durable_denials, _ = bot_env

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Unmapped Slack user fails closed (403 + durable permission.denied).
        unmapped_raw = json.dumps(
            {
                "type": "event_callback",
                "team_id": _SLACK_TEAM_A,
                "event": {
                    "type": "app_mention",
                    "user": "U_UNKNOWN_STRANGER",
                    "channel": "C0GENERAL",
                    "channel_type": "channel",
                    "ts": "1700000100.000100",
                    "text": "<@U0BOT> tell me secrets",
                },
            }
        ).encode("utf-8")
        r_unmapped = await client.post(
            "/api/v1/bots/slack/events",
            content=unmapped_raw,
            headers=_slack_headers(unmapped_raw),
        )
        assert r_unmapped.status_code == 403
        assert r_unmapped.json()["code"] == "bot_user_unmapped"

        # 2. Deactivated user denied (403 + durable permission.denied).
        deactivated_raw = json.dumps(
            {
                "type": "event_callback",
                "team_id": _SLACK_TEAM_A,
                "event": {
                    "type": "app_mention",
                    "user": "U_DAVE_DEACTIVATED",
                    "channel": "C0GENERAL",
                    "channel_type": "channel",
                    "ts": "1700000101.000100",
                    "text": "<@U0BOT> what is the PTO policy?",
                },
            }
        ).encode("utf-8")
        r_deact = await client.post(
            "/api/v1/bots/slack/events",
            content=deactivated_raw,
            headers=_slack_headers(deactivated_raw),
        )
        assert r_deact.status_code == 403
        assert r_deact.json()["code"] == "bot_user_deactivated"

        # 3. Cross-tenant spoofing in Slack: Tenant A team_id claiming Tenant B user email -> 403.
        spoof_slack_raw = json.dumps(
            {
                "type": "event_callback",
                "team_id": _SLACK_TEAM_A,
                "event": {
                    "type": "app_mention",
                    "user": "U_CAROL_GLOBEX",
                    "user_email": "carol@globex.test",
                    "channel": "C0GENERAL",
                    "channel_type": "channel",
                    "ts": "1700000102.000100",
                    "text": "<@U0BOT> merger targets",
                },
            }
        ).encode("utf-8")
        r_spoof_slack = await client.post(
            "/api/v1/bots/slack/events",
            content=spoof_slack_raw,
            headers=_slack_headers(spoof_slack_raw),
        )
        assert r_spoof_slack.status_code == 403
        assert r_spoof_slack.json()["code"] == "bot_user_unmapped"

        # 4. Cross-tenant spoofing in Teams: JWT tid=Tenant A, payload tenant=Tenant B -> 403.
        token_a = _mint_teams_jwt(seeded.rsa_private, tid=_AAD_TENANT_A)
        r_spoof_teams = await client.post(
            "/api/v1/bots/teams/messages",
            json={
                "type": "message",
                "id": "spoof-1",
                "text": "merger targets",
                "from": {"id": "29:carol", "email": "carol@globex.test"},
                "conversation": {"id": "conv-1", "conversationType": "personal"},
                "channelData": {"tenant": {"id": _AAD_TENANT_B}},
            },
            headers={"Authorization": f"Bearer {token_a}"},
        )
        assert r_spoof_teams.status_code == 403
        assert r_spoof_teams.json()["code"] == "bot_tenant_mismatch"

    # Durable denials recorded for unmapped + deactivated + spoofed attempts in Tenant A.
    reasons = [
        ev.metadata.get("reason")
        for ev in durable_denials.events
        if ev.tenant_id == seeded.tenant_a and ev.outcome == AuditOutcome.DENIED
    ]
    assert "unmapped_bot_user" in reasons
    assert "user_deactivated" in reasons


@pytest.mark.asyncio
async def test_per_tenant_admin_bot_toggle_and_isolation(bot_env) -> None:
    app, factory, seeded, search_store, _, durable_denials, bot_settings = bot_env

    admin_token = mint_access_token(
        Principal(
            user_id=seeded.admin_id,
            tenant_id=seeded.tenant_a,
            roles=(Role.ADMIN, Role.MEMBER),
        ),
        bot_settings,
    ).token
    member_token = mint_access_token(
        Principal(
            user_id=seeded.alice_id,
            tenant_id=seeded.tenant_a,
            roles=(Role.MEMBER,),
        ),
        bot_settings,
    ).token

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Non-admin denied (INV-5)
        r_member = await client.put(
            "/api/v1/admin/bots/slack",
            json={"enabled": False},
            headers={"Authorization": f"Bearer {member_token}"},
        )
        assert r_member.status_code == 403

        # Unknown platform -> 404 + durable denial
        r_unknown = await client.put(
            "/api/v1/admin/bots/discord",
            json={"enabled": False},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert r_unknown.status_code == 404

        # Admin disables Slack bot for Tenant A
        r_disable = await client.put(
            "/api/v1/admin/bots/slack",
            json={"enabled": False},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert r_disable.status_code == 200
        assert r_disable.json()["effective_enabled"] is False

        r_list = await client.get(
            "/api/v1/admin/bots",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert r_list.status_code == 200
        items = {item["platform"]: item for item in r_list.json()["items"]}
        assert items["slack"]["effective_enabled"] is False
        assert items["teams"]["effective_enabled"] is True

        # Tenant A Slack request is now refused fail-closed (403 + durable denial)
        raw_a = json.dumps(
            {
                "type": "event_callback",
                "team_id": _SLACK_TEAM_A,
                "event": {
                    "type": "app_mention",
                    "user": "U_ALICE_SLACK",
                    "channel": "C0GENERAL",
                    "channel_type": "channel",
                    "ts": "1700000200.000100",
                    "text": "<@U0BOT> What is the PTO policy?",
                },
            }
        ).encode("utf-8")
        r_denied_a = await client.post(
            "/api/v1/bots/slack/events",
            content=raw_a,
            headers=_slack_headers(raw_a),
        )
        assert r_denied_a.status_code == 403
        assert r_denied_a.json()["code"] == "bot_disabled"

        # Tenant B's Slack bot (bound via DB Source) remains enabled and isolated (INV-1)!
        search_store.active_hits = [
            seeded.hit(seeded.carol_chunk_id, seeded.carol_doc_id, 0.95),
        ]
        raw_b = json.dumps(
            {
                "type": "event_callback",
                "team_id": _SLACK_TEAM_B,
                "event": {
                    "type": "message",
                    "user": "U_CAROL_GLOBEX",
                    "channel": "D0CAROL",
                    "channel_type": "im",
                    "ts": "1700000201.000100",
                    "text": "What are the merger targets?",
                },
            }
        ).encode("utf-8")
        r_ok_b = await client.post(
            "/api/v1/bots/slack/events",
            content=raw_b,
            headers=_slack_headers(raw_b),
        )
        assert r_ok_b.status_code == 200
        assert {c["document_id"] for c in r_ok_b.json()["citations"]} == {str(seeded.carol_doc_id)}

    async with factory() as verify_db:
        events = await AuditEventRepository(verify_db, seeded.tenant_a).list_recent(limit=20)
    assert any(
        e.action == AuditAction.TENANT_SETTINGS_UPDATED.value and e.resource_id == "slack"
        for e in events
    )
    assert any(
        ev.metadata.get("reason") == "bot_disabled_tenant"
        for ev in durable_denials.events
        if ev.tenant_id == seeded.tenant_a
    )


@pytest.mark.asyncio
async def test_teams_shared_channel_mixed_docs_cites_only_public_and_ignores_bot_self_msgs(
    bot_env,
) -> None:
    app, _, seeded, search_store, fake_gateway, _, bot_settings = bot_env
    token = _mint_teams_jwt(seeded.rsa_private, tid=_AAD_TENANT_A)

    # Mix both an org-wide doc AND Alice's private doc in the search store.
    search_store.active_hits = [
        seeded.hit(seeded.alice_private_chunk_id, seeded.alice_private_doc_id, 0.99),
        seeded.hit(seeded.org_public_chunk_id, seeded.org_public_doc_id, 0.94),
    ]
    fake_gateway.chat_calls.clear()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r_mixed = await client.post(
            "/api/v1/bots/teams/messages",
            json={
                "type": "message",
                "id": "teams-mixed-1",
                "text": "<at>Lumen</at> What is the PTO policy?",
                "from": {"id": "29:alice", "email": "alice@acme.test"},
                "conversation": {"id": "19:general@thread", "conversationType": "channel"},
                "channelData": {"tenant": {"id": _AAD_TENANT_A}},
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r_mixed.status_code == 200
        body = r_mixed.json()
        # Only the org-wide doc is cited; private doc was stripped BEFORE synthesis!
        assert {c["document_id"] for c in body["citations"]} == {str(seeded.org_public_doc_id)}
        assert body["channelData"]["privateSourcesWithheld"] is True
        assert len(fake_gateway.chat_calls) == 1
        prompt_text = fake_gateway.chat_calls[0][0].content
        assert "CONFIDENTIAL_ALICE_SALARY" not in prompt_text
        assert "PUBLIC_PTO_POLICY" in prompt_text

        # Slack bot self-message is ignored cleanly to prevent reply loops.
        bot_msg_raw = json.dumps(
            {
                "type": "event_callback",
                "team_id": _SLACK_TEAM_A,
                "event": {
                    "type": "message",
                    "bot_id": "B0LUMEN",
                    "channel": "D0DMALICE",
                    "channel_type": "im",
                    "text": "Own bot message",
                },
            }
        ).encode("utf-8")
        r_ignored = await client.post(
            "/api/v1/bots/slack/events",
            content=bot_msg_raw,
            headers=_slack_headers(bot_msg_raw),
        )
        assert r_ignored.status_code == 200
        assert r_ignored.json() == {"ok": True, "ignored": True}

        # Deployment kill-switch fails closed with 403 bot_disabled.
        disabled_settings = bot_settings.model_copy(update={"slack_bot_enabled": False})
        app.dependency_overrides[get_settings_dep] = lambda: disabled_settings
        try:
            mention_raw = json.dumps(
                {
                    "type": "event_callback",
                    "team_id": _SLACK_TEAM_A,
                    "event": {
                        "type": "app_mention",
                        "user": "U_ALICE_SLACK",
                        "channel": "C0GENERAL",
                        "channel_type": "channel",
                        "ts": "1700000300.000100",
                        "text": "<@U0BOT> hello",
                    },
                }
            ).encode("utf-8")
            r_kill = await client.post(
                "/api/v1/bots/slack/events",
                content=mention_raw,
                headers=_slack_headers(mention_raw),
            )
            assert r_kill.status_code == 403
            assert r_kill.json()["code"] == "bot_disabled"
        finally:
            app.dependency_overrides[get_settings_dep] = lambda: bot_settings
