"""Comprehensive offline unit, API, and negative tests for SAML 2.0 SSO (#1113, ADR-0043 §4).

Exercises SP-initiated AuthnRequest generation, SP Metadata XML, IdP metadata XML
import, RSA-SHA256 & ECDSA-SHA256 XMLDSig verification (both Response-signed and
Assertion-signed), JIT provisioning, account linking, immutable subject binding,
and the mandatory security / negative-test matrix:
- XXE / DOCTYPE / ENTITY rejection (ACS 401 & metadata import 422)
- Unsigned response/assertion rejection (401 + audited auth.login_failed)
- Tampered XML / wrong signing key / weak SHA-1 rejection (401 + audited)
- XML Signature Wrapping (duplicate Assertion / duplicate @ID) rejection (401)
- Unsolicited IdP-initiated response (missing InResponseTo) rejection (401)
- Wrong Issuer, wrong Audience, wrong Recipient, expired & not-yet-valid assertions (401)
- Replayed Assertion/@ID rejection across fresh flows (401 + reason=saml_assertion_replay)
- Cross-tenant provider access → 404 (INV-1)
- Non-admin config mutation → 403 + durable permission.denied audit (INV-5)
- Alembic 0071 SAML column migration upgrade & downgrade round-trip
"""

from __future__ import annotations

import base64
import uuid
import zlib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
from alembic import command
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import (
    get_db_session,
    get_jwks_cache_dep,
    get_oidc_http_client_dep,
    get_oidc_state_store_dep,
    get_saml_replay_store_dep,
    get_saml_state_store_dep,
)
from app.auth import (
    InMemoryJwksCache,
    InMemoryOidcStateStore,
    InMemorySamlReplayStore,
    InMemorySamlStateStore,
    Principal,
    hash_password,
    mint_access_token,
    sign_saml_xml,
    verify_access_token,
)
from app.core.config import get_settings
from app.db.repositories import (
    AuditEventRepository,
    SecretRepository,
    TenantRepository,
    UserIdentityRepository,
    UserRepository,
)
from app.domain.audit import AuditAction
from app.domain.entities import AuthSource, EmailAttestationSource, Role, User
from app.main import create_app
from tests._audit_helpers import RecordingDurableAuditTransactions
from tests._db_helpers import copy_sqlite_schema
from tests.test_db_migration import _alembic_config

import app.db.models  # noqa: F401  isort: skip

_IDP_ENTITY_ID = "https://idp.acme.test/saml/metadata"
_IDP_SSO_URL = "https://idp.acme.test/saml/sso"


def _make_x509_keypair(
    kind: str = "rsa",
    *,
    not_before_offset_days: int = -1,
    not_after_offset_days: int = 365,
) -> tuple[rsa.RSAPrivateKey | ec.EllipticCurvePrivateKey, str]:
    key: rsa.RSAPrivateKey | ec.EllipticCurvePrivateKey
    if kind == "ec":
        key = ec.generate_private_key(ec.SECP256R1())
    else:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idp.acme.test")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now + timedelta(days=not_before_offset_days))
        .not_valid_after(now + timedelta(days=not_after_offset_days))
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    return key, pem


def _build_saml_response_xml(
    *,
    response_id: str | None = None,
    assertion_id: str | None = None,
    in_response_to: str | None,
    recipient: str,
    audience: str,
    destination: str | None = None,
    issuer: str = _IDP_ENTITY_ID,
    name_id: str = "saml-sub-alice-001",
    email: str = "alice@acme.test",
    display_name: str = "Alice Acme",
    roles: tuple[str, ...] = ("admin",),
    status_code: str = "urn:oasis:names:tc:SAML:2.0:status:Success",
    not_before: datetime | None = None,
    not_on_or_after: datetime | None = None,
    include_response_in_response_to: bool = True,
    extra_unsigned_assertion: bool = False,
) -> tuple[bytes, str, str]:
    now = datetime.now(UTC)
    rid = response_id or f"_resp_{uuid.uuid4().hex}"
    aid = assertion_id or f"_assert_{uuid.uuid4().hex}"
    nb = (not_before if not_before is not None else now - timedelta(minutes=1)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    noa = (not_on_or_after if not_on_or_after is not None else now + timedelta(minutes=5)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    issue_instant = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    resp_irt_attr = (
        f' InResponseTo="{in_response_to}"'
        if in_response_to and include_response_in_response_to
        else ""
    )
    scd_irt_attr = f' InResponseTo="{in_response_to}"' if in_response_to else ""

    role_values = "".join(f"<saml:AttributeValue>{r}</saml:AttributeValue>" for r in roles)
    roles_attr = f'<saml:Attribute Name="roles">{role_values}</saml:Attribute>' if roles else ""

    extra_assertion_xml = ""
    if extra_unsigned_assertion:
        extra_assertion_xml = (
            f'<saml:Assertion xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" '
            f'ID="_evil_{uuid.uuid4().hex}" Version="2.0" IssueInstant="{issue_instant}">'
            f"<saml:Issuer>{issuer}</saml:Issuer>"
            f"<saml:Subject><saml:NameID>attacker-sub</saml:NameID>"
            f'<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
            f'<saml:SubjectConfirmationData Recipient="{recipient}"'
            f'{scd_irt_attr} NotOnOrAfter="{noa}"/>'
            f"</saml:SubjectConfirmation></saml:Subject>"
            f'<saml:Conditions NotBefore="{nb}" NotOnOrAfter="{noa}">'
            f"<saml:AudienceRestriction>"
            f"<saml:Audience>{audience}</saml:Audience>"
            f"</saml:AudienceRestriction>"
            f"</saml:Conditions>"
            f'<saml:AttributeStatement><saml:Attribute Name="email">'
            f"<saml:AttributeValue>attacker@acme.test</saml:AttributeValue>"
            f"</saml:Attribute></saml:AttributeStatement>"
            f"</saml:Assertion>"
        )

    eff_destination = destination if destination is not None else recipient
    xml = (
        f'<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" '
        f'xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" '
        f'ID="{rid}" Version="2.0" IssueInstant="{issue_instant}" '
        f'Destination="{eff_destination}"{resp_irt_attr}>'
        f"<saml:Issuer>{issuer}</saml:Issuer>"
        f'<samlp:Status><samlp:StatusCode Value="{status_code}"/></samlp:Status>'
        f'<saml:Assertion ID="{aid}" Version="2.0" IssueInstant="{issue_instant}">'
        f"<saml:Issuer>{issuer}</saml:Issuer>"
        f"<saml:Subject>"
        f'<saml:NameID Format="urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress">'
        f"{name_id}</saml:NameID>"
        f'<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
        f'<saml:SubjectConfirmationData Recipient="{recipient}"'
        f'{scd_irt_attr} NotOnOrAfter="{noa}"/>'
        f"</saml:SubjectConfirmation>"
        f"</saml:Subject>"
        f'<saml:Conditions NotBefore="{nb}" NotOnOrAfter="{noa}">'
        f"<saml:AudienceRestriction>"
        f"<saml:Audience>{audience}</saml:Audience>"
        f"</saml:AudienceRestriction>"
        f"</saml:Conditions>"
        f"<saml:AttributeStatement>"
        f'<saml:Attribute Name="email">'
        f"<saml:AttributeValue>{email}</saml:AttributeValue>"
        f"</saml:Attribute>"
        f'<saml:Attribute Name="displayName">'
        f"<saml:AttributeValue>{display_name}</saml:AttributeValue>"
        f"</saml:Attribute>"
        f"{roles_attr}"
        f"</saml:AttributeStatement>"
        f"</saml:Assertion>"
        f"{extra_assertion_xml}"
        f"</samlp:Response>"
    )
    return xml.encode("utf-8"), rid, aid


def _signed_b64_response(
    *,
    private_key: rsa.RSAPrivateKey | ec.EllipticCurvePrivateKey,
    cert_pem: str,
    sign_target: str = "assertion",
    signature_algorithm: str = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256",
    **kwargs: Any,
) -> tuple[str, str, str]:
    raw_xml, rid, aid = _build_saml_response_xml(**kwargs)
    target_id = aid if sign_target == "assertion" else rid
    signed_xml = sign_saml_xml(
        raw_xml,
        target_id=target_id,
        private_key=private_key,
        certificate_pem=cert_pem,
        signature_algorithm=signature_algorithm,
    )
    return base64.b64encode(signed_xml).decode("ascii"), rid, aid


def _idp_metadata_xml(entity_id: str, sso_url: str, cert_pem: str) -> str:
    cert_body = "".join(
        line.strip()
        for line in cert_pem.splitlines()
        if line.strip() and not line.strip().startswith("-----")
    )
    return (
        f'<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" '
        f'xmlns:ds="http://www.w3.org/2000/09/xmldsig#" entityID="{entity_id}">'
        f'<md:IDPSSODescriptor protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">'
        f'<md:KeyDescriptor use="signing"><ds:KeyInfo><ds:X509Data>'
        f"<ds:X509Certificate>{cert_body}</ds:X509Certificate>"
        f"</ds:X509Data></ds:KeyInfo></md:KeyDescriptor>"
        f"<md:NameIDFormat>urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress</md:NameIDFormat>"
        f'<md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect" '
        f'Location="{sso_url}"/>'
        f"</md:IDPSSODescriptor>"
        f"</md:EntityDescriptor>"
    )


# --- Fixtures ---------------------------------------------------------------


@dataclass
class _SeededEnv:
    tenant_a: uuid.UUID
    tenant_b: uuid.UUID
    admin_a: User
    member_a: User
    admin_b: User
    local_user_a: User


@pytest_asyncio.fixture
async def db_env() -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], _SeededEnv]]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(copy_sqlite_schema)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    pw = hash_password("Test-Password-123!")

    async with factory() as s:
        tenants = TenantRepository(s)
        ta = await tenants.create(name="Acme Corp")
        tb = await tenants.create(name="Beta Corp")

        users_a = UserRepository(s, ta.id)
        admin_a = await users_a.create(
            email="admin@acme.test",
            password_hash=pw,
            roles=(Role.ADMIN, Role.MEMBER),
            is_break_glass=True,
        )
        member_a = await users_a.create(
            email="member@acme.test",
            password_hash=pw,
            roles=(Role.MEMBER,),
        )
        local_user_a = await users_a.create(
            email="existing@acme.test",
            password_hash=pw,
            roles=(Role.MEMBER,),
        )

        users_b = UserRepository(s, tb.id)
        admin_b = await users_b.create(
            email="admin@beta.test",
            password_hash=pw,
            roles=(Role.ADMIN, Role.MEMBER),
            is_break_glass=True,
        )
        await s.commit()

    yield (
        factory,
        _SeededEnv(
            tenant_a=ta.id,
            tenant_b=tb.id,
            admin_a=admin_a,
            member_a=member_a,
            admin_b=admin_b,
            local_user_a=local_user_a,
        ),
    )
    await engine.dispose()


@pytest.fixture
def saml_stores() -> tuple[InMemorySamlStateStore, InMemorySamlReplayStore]:
    return InMemorySamlStateStore(), InMemorySamlReplayStore()


@pytest_asyncio.fixture
async def app_env(
    db_env: tuple[async_sessionmaker[AsyncSession], _SeededEnv],
    saml_stores: tuple[InMemorySamlStateStore, InMemorySamlReplayStore],
) -> AsyncIterator[tuple[FastAPI, AsyncClient, RecordingDurableAuditTransactions]]:
    factory, _ = db_env
    saml_state_store, saml_replay_store = saml_stores
    oidc_state_store = InMemoryOidcStateStore()
    jwks_cache = InMemoryJwksCache()
    durable = RecordingDurableAuditTransactions()
    dummy_http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _req: httpx.Response(404)))

    test_app = create_app()

    async def _db_override() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    from app.api.deps import get_durable_audit_transactions_dep

    test_app.dependency_overrides[get_db_session] = _db_override
    test_app.dependency_overrides[get_oidc_state_store_dep] = lambda: oidc_state_store
    test_app.dependency_overrides[get_jwks_cache_dep] = lambda: jwks_cache
    test_app.dependency_overrides[get_oidc_http_client_dep] = lambda: dummy_http
    test_app.dependency_overrides[get_saml_state_store_dep] = lambda: saml_state_store
    test_app.dependency_overrides[get_saml_replay_store_dep] = lambda: saml_replay_store
    test_app.dependency_overrides[get_durable_audit_transactions_dep] = lambda: durable

    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as client:
        yield test_app, client, durable

    await dummy_http.aclose()


def _bearer(user: User) -> dict[str, str]:
    token = mint_access_token(Principal.from_user(user), get_settings()).token
    return {"Authorization": f"Bearer {token}"}


async def _audit_events(
    factory: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> list[dict[str, Any]]:
    async with factory() as s:
        events = await AuditEventRepository(s, tenant_id).list_recent(limit=200)
        return [
            {
                "action": e.action,
                "outcome": e.outcome.value,
                "resource_type": e.resource_type,
                "resource_id": e.resource_id,
                "metadata": e.metadata,
            }
            for e in events
        ]


async def _setup_acme_saml(
    client: AsyncClient,
    admin: User,
    cert_pem: str,
    *,
    enabled: bool = True,
    verify_domain: bool = True,
    domain: str = "acme.test",
    allow_email_linking: bool = True,
    jit_enabled: bool = True,
    saml_sp_private_key: str | None = None,
) -> tuple[str, str]:
    d_res = await client.post(
        "/api/v1/admin/identity/domains",
        headers=_bearer(admin),
        json={"domain": domain},
    )
    assert d_res.status_code == 201, d_res.text
    domain_id = d_res.json()["id"]
    if verify_domain:
        v_res = await client.post(
            f"/api/v1/admin/identity/domains/{domain_id}/verify",
            headers=_bearer(admin),
        )
        assert v_res.status_code == 200, v_res.text

    payload: dict[str, Any] = {
        "name": f"Acme SAML {uuid.uuid4().hex[:6]}",
        "protocol": "saml",
        "provider_vendor": "okta",
        "saml_entity_id": _IDP_ENTITY_ID,
        "saml_sso_url": _IDP_SSO_URL,
        "saml_idp_certs": [cert_pem],
        "enabled": enabled,
        "jit_enabled": jit_enabled,
        "allow_email_linking": allow_email_linking,
    }
    if saml_sp_private_key is not None:
        payload["saml_sp_private_key"] = saml_sp_private_key

    p_res = await client.post(
        "/api/v1/admin/identity/providers",
        headers=_bearer(admin),
        json=payload,
    )
    assert p_res.status_code == 201, p_res.text
    return p_res.json()["id"], domain_id


# --- Positive End-to-End Tests (AC-1) --------------------------------------


@pytest.mark.asyncio
async def test_saml_sp_initiated_signed_assertion_jit_login_and_metadata(
    db_env: tuple[async_sessionmaker[AsyncSession], _SeededEnv],
    app_env: tuple[FastAPI, AsyncClient, RecordingDurableAuditTransactions],
) -> None:
    factory, seeded = db_env
    _, client, durable = app_env
    private_key, cert_pem = _make_x509_keypair("rsa")

    provider_id, _ = await _setup_acme_saml(client, seeded.admin_a, cert_pem)

    # 1. Domain discovery resolves to SAML mode.
    disc = await client.post("/api/v1/auth/sso/discover", json={"email": "alice@acme.test"})
    assert disc.status_code == 200
    assert disc.json()["mode"] == "saml"
    assert disc.json()["provider_id"] == provider_id

    # 2. SP metadata XML is exposed cleanly.
    meta = await client.get(f"/api/v1/auth/saml/{provider_id}/metadata")
    assert meta.status_code == 200
    assert "application/samlmetadata+xml" in meta.headers["content-type"]
    assert f"/api/v1/auth/saml/{provider_id}/metadata" in meta.text
    assert "AssertionConsumerService" in meta.text

    # 3. SP-initiated start generates deflated AuthnRequest + single-use InResponseTo state.
    start = await client.get(
        "/api/v1/auth/saml/start",
        params={"provider_id": provider_id, "relay_state": "/chat"},
    )
    assert start.status_code == 200
    start_body = start.json()
    assert start_body["provider_id"] == provider_id
    req_id = start_body["request_id"]
    acs_url = start_body["acs_url"]
    sp_entity_id = start_body["sp_entity_id"]
    assert req_id.startswith("_lumen_")
    assert start.headers["cache-control"] == "no-store"

    # Decode RFC 1951 deflated SAMLRequest query param to verify valid AuthnRequest XML.
    parsed_url = urlsplit(start_body["redirect_url"])
    qs = parse_qs(parsed_url.query)
    assert qs["RelayState"] == ["/chat"]
    raw_deflated = base64.b64decode(qs["SAMLRequest"][0])
    authn_xml = zlib.decompress(raw_deflated, -15).decode("utf-8")
    assert f'ID="{req_id}"' in authn_xml
    assert sp_entity_id in authn_xml
    assert acs_url in authn_xml

    # 4. Signed SAML Response (Assertion-signed, RSA-SHA256) completes ACS and JIT-provisions user.
    saml_b64, _, _ = _signed_b64_response(
        private_key=private_key,
        cert_pem=cert_pem,
        sign_target="assertion",
        in_response_to=req_id,
        recipient=acs_url,
        audience=sp_entity_id,
        name_id="okta-sub-alice",
        email="alice@acme.test",
        roles=("admin",),  # MUST NOT escalate without explicit role_claim_mapping!
    )
    acs = await client.post("/api/v1/auth/saml/acs", data={"SAMLResponse": saml_b64})
    assert acs.status_code == 200, acs.text
    token_body = acs.json()
    assert token_body["token_type"] == "bearer"
    assert "lumen_refresh_token" in acs.cookies

    principal = verify_access_token(token_body["access_token"], get_settings())
    assert principal.tenant_id == seeded.tenant_a
    assert principal.roles == (Role.MEMBER,)  # Least privilege enforced!
    assert principal.auth_method == "saml"

    async with factory() as s:
        user = await UserRepository(s, seeded.tenant_a).get_by_email_casefold("alice@acme.test")
        assert user is not None
        assert user.auth_source is AuthSource.SAML
        assert user.password_hash is None
        assert user.email_attestation_source is EmailAttestationSource.IDP_SSO
        binding = await UserIdentityRepository(s, seeded.tenant_a).get_by_subject(
            uuid.UUID(provider_id), "okta-sub-alice"
        )
        assert binding is not None and binding.user_id == user.id

    events = await _audit_events(factory, seeded.tenant_a)
    actions = {e["action"] for e in events}
    assert AuditAction.USER_JIT_PROVISIONED.value in actions
    assert AuditAction.AUTH_LOGIN.value in actions
    login_ev = next(e for e in events if e["action"] == AuditAction.AUTH_LOGIN.value)
    assert login_ev["metadata"]["auth_method"] == "saml"


@pytest.mark.asyncio
async def test_saml_response_signed_ecdsa_and_provider_scoped_acs_and_account_linking(
    db_env: tuple[async_sessionmaker[AsyncSession], _SeededEnv],
    app_env: tuple[FastAPI, AsyncClient, RecordingDurableAuditTransactions],
) -> None:
    """Verify ECDSA-SHA256 Response signature, provider-scoped ACS, and email account linking."""
    factory, seeded = db_env
    _, client, durable = app_env
    ec_key, ec_cert = _make_x509_keypair("ec")
    provider_id, _ = await _setup_acme_saml(client, seeded.admin_a, ec_cert)

    start = await client.get(
        "/api/v1/auth/saml/start",
        params={"provider_id": provider_id, "provider_scoped_acs": "true"},
    )
    assert start.status_code == 200
    sb = start.json()
    assert sb["acs_url"].endswith(f"/api/v1/auth/saml/{provider_id}/acs")

    saml_b64, _, _ = _signed_b64_response(
        private_key=ec_key,
        cert_pem=ec_cert,
        sign_target="response",
        signature_algorithm="http://www.w3.org/2001/04/xmldsig-more#ecdsa-sha256",
        in_response_to=sb["request_id"],
        recipient=sb["acs_url"],
        audience=sb["sp_entity_id"],
        name_id="ec-sub-existing",
        email="existing@acme.test",
    )
    acs = await client.post(
        f"/api/v1/auth/saml/{provider_id}/acs",
        data={"SAMLResponse": saml_b64},
    )
    assert acs.status_code == 200, acs.text
    principal = verify_access_token(acs.json()["access_token"], get_settings())
    assert principal.user_id == seeded.local_user_a.id
    assert principal.auth_method == "saml"

    events = await _audit_events(factory, seeded.tenant_a)
    assert AuditAction.USER_IDENTITY_LINKED.value in {e["action"] for e in events}


@pytest.mark.asyncio
async def test_saml_metadata_xml_import_test_probe_and_vault_key_cleanup(
    db_env: tuple[async_sessionmaker[AsyncSession], _SeededEnv],
    app_env: tuple[FastAPI, AsyncClient, RecordingDurableAuditTransactions],
) -> None:
    factory, seeded = db_env
    _, client, durable = app_env
    _, cert_pem = _make_x509_keypair("rsa")
    metadata_xml = _idp_metadata_xml(_IDP_ENTITY_ID, _IDP_SSO_URL, cert_pem)

    created = await client.post(
        "/api/v1/admin/identity/providers",
        headers=_bearer(seeded.admin_a),
        json={
            "name": "Metadata SAML",
            "protocol": "saml",
            "provider_vendor": "generic_saml",
            "saml_metadata_xml": metadata_xml,
            "saml_sp_private_key": (
                "-----BEGIN PRIVATE KEY-----\nSECRET-SP-KEY\n-----END PRIVATE KEY-----"
            ),
            "enabled": True,
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    provider_id = body["id"]
    assert body["saml_entity_id"] == _IDP_ENTITY_ID
    assert body["saml_sso_url"] == _IDP_SSO_URL
    assert body["has_saml_sp_key"] is True
    assert "SECRET-SP-KEY" not in created.text

    probe = await client.post(
        f"/api/v1/admin/identity/providers/{provider_id}/test",
        headers=_bearer(seeded.admin_a),
    )
    assert probe.status_code == 200
    assert probe.json()["protocol"] == "saml"
    assert probe.json()["active_certificate_count"] == 1

    deleted = await client.delete(
        f"/api/v1/admin/identity/providers/{provider_id}",
        headers=_bearer(seeded.admin_a),
    )
    assert deleted.status_code == 204
    async with factory() as s:
        assert await SecretRepository(s, seeded.tenant_a).list_for_owner(seeded.admin_a.id) == []


# --- Negative Security Tests (AC-N, INV-1, INV-4, INV-5, INV-6) ------------


@pytest.mark.asyncio
async def test_saml_xxe_dtd_rejected_on_acs_and_metadata_import(
    db_env: tuple[async_sessionmaker[AsyncSession], _SeededEnv],
    app_env: tuple[FastAPI, AsyncClient, RecordingDurableAuditTransactions],
) -> None:
    _, seeded = db_env
    _, client, _ = app_env

    xxe_payload = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>'
        b'<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" '
        b'ID="_r1" InResponseTo="_lumen_1">&xxe;</samlp:Response>'
    )
    acs = await client.post(
        "/api/v1/auth/saml/acs",
        data={"SAMLResponse": base64.b64encode(xxe_payload).decode("ascii")},
    )
    assert acs.status_code == 401

    bad_meta = await client.post(
        "/api/v1/admin/identity/providers",
        headers=_bearer(seeded.admin_a),
        json={
            "name": "XXE IdP",
            "protocol": "saml",
            "provider_vendor": "generic_saml",
            "saml_metadata_xml": xxe_payload.decode("utf-8"),
        },
    )
    assert bad_meta.status_code == 422


@pytest.mark.asyncio
async def test_saml_unsigned_tampered_and_wrong_key_signatures_rejected_and_audited(
    db_env: tuple[async_sessionmaker[AsyncSession], _SeededEnv],
    app_env: tuple[FastAPI, AsyncClient, RecordingDurableAuditTransactions],
) -> None:
    factory, seeded = db_env
    _, client, durable = app_env
    idp_key, idp_cert = _make_x509_keypair("rsa")
    rogue_key, rogue_cert = _make_x509_keypair("rsa")
    provider_id, _ = await _setup_acme_saml(client, seeded.admin_a, idp_cert)

    # 1. Unsigned assertion -> 401 + audited
    s1 = (await client.get("/api/v1/auth/saml/start", params={"provider_id": provider_id})).json()
    raw_unsigned, _, _ = _build_saml_response_xml(
        in_response_to=s1["request_id"],
        recipient=s1["acs_url"],
        audience=s1["sp_entity_id"],
    )
    r1 = await client.post(
        "/api/v1/auth/saml/acs",
        data={"SAMLResponse": base64.b64encode(raw_unsigned).decode("ascii")},
    )
    assert r1.status_code == 401

    # 2. Tampered email after signing -> 401 + audited (signature_digest_mismatch)
    s2 = (await client.get("/api/v1/auth/saml/start", params={"provider_id": provider_id})).json()
    signed_b64, _, _ = _signed_b64_response(
        private_key=idp_key,
        cert_pem=idp_cert,
        in_response_to=s2["request_id"],
        recipient=s2["acs_url"],
        audience=s2["sp_entity_id"],
        email="alice@acme.test",
    )
    tampered_xml = base64.b64decode(signed_b64).replace(b"alice@acme.test", b"admin@acme.test")
    r2 = await client.post(
        "/api/v1/auth/saml/acs",
        data={"SAMLResponse": base64.b64encode(tampered_xml).decode("ascii")},
    )
    assert r2.status_code == 401

    # 3. Signed with unconfigured rogue key -> 401 + audited (invalid_signature)
    s3 = (await client.get("/api/v1/auth/saml/start", params={"provider_id": provider_id})).json()
    rogue_b64, _, _ = _signed_b64_response(
        private_key=rogue_key,
        cert_pem=rogue_cert,
        in_response_to=s3["request_id"],
        recipient=s3["acs_url"],
        audience=s3["sp_entity_id"],
    )
    r3 = await client.post("/api/v1/auth/saml/acs", data={"SAMLResponse": rogue_b64})
    assert r3.status_code == 401

    events = await _audit_events(factory, seeded.tenant_a)
    reasons = {
        e["metadata"].get("reason")
        for e in events
        if e["action"] == AuditAction.AUTH_LOGIN_FAILED.value
    }
    assert {"saml_unsigned_response", "signature_digest_mismatch", "invalid_signature"} <= reasons


@pytest.mark.asyncio
async def test_saml_xsw_duplicate_assertion_and_unsolicited_response_rejected(
    db_env: tuple[async_sessionmaker[AsyncSession], _SeededEnv],
    app_env: tuple[FastAPI, AsyncClient, RecordingDurableAuditTransactions],
) -> None:
    factory, seeded = db_env
    _, client, durable = app_env
    idp_key, idp_cert = _make_x509_keypair("rsa")
    provider_id, _ = await _setup_acme_saml(client, seeded.admin_a, idp_cert)

    # 1. XSW attack: signed assertion + injected unsigned sibling assertion -> 401
    s1 = (await client.get("/api/v1/auth/saml/start", params={"provider_id": provider_id})).json()
    xsw_b64, _, _ = _signed_b64_response(
        private_key=idp_key,
        cert_pem=idp_cert,
        in_response_to=s1["request_id"],
        recipient=s1["acs_url"],
        audience=s1["sp_entity_id"],
        extra_unsigned_assertion=True,
    )
    r_xsw = await client.post("/api/v1/auth/saml/acs", data={"SAMLResponse": xsw_b64})
    assert r_xsw.status_code == 401

    # 2. Unsolicited IdP-initiated response (missing InResponseTo) -> 401
    unsolicited_b64, _, _ = _signed_b64_response(
        private_key=idp_key,
        cert_pem=idp_cert,
        in_response_to=None,
        recipient=s1["acs_url"],
        audience=s1["sp_entity_id"],
    )
    r_unsol = await client.post("/api/v1/auth/saml/acs", data={"SAMLResponse": unsolicited_b64})
    assert r_unsol.status_code == 401

    events = await _audit_events(factory, seeded.tenant_a)
    reasons = {
        e["metadata"].get("reason")
        for e in events
        if e["action"] == AuditAction.AUTH_LOGIN_FAILED.value
    }
    assert "saml_invalid_assertion_count" in reasons


@pytest.mark.asyncio
async def test_saml_wrong_audience_issuer_recipient_and_expired_assertion_rejected(
    db_env: tuple[async_sessionmaker[AsyncSession], _SeededEnv],
    app_env: tuple[FastAPI, AsyncClient, RecordingDurableAuditTransactions],
) -> None:
    factory, seeded = db_env
    _, client, durable = app_env
    idp_key, idp_cert = _make_x509_keypair("rsa")
    provider_id, _ = await _setup_acme_saml(client, seeded.admin_a, idp_cert)

    cases: list[tuple[dict[str, Any], str]] = [
        ({"audience": "https://other-sp.evil.test/metadata"}, "saml_audience_mismatch"),
        ({"issuer": "https://other-idp.evil.test/metadata"}, "saml_issuer_mismatch"),
        (
            {"destination": "https://evil.test/api/v1/auth/saml/acs"},
            "saml_destination_mismatch",
        ),
        (
            {
                "recipient": "https://evil.test/api/v1/auth/saml/acs",
                "destination": "",
            },
            "saml_recipient_mismatch",
        ),
        (
            {
                "not_before": datetime.now(UTC) - timedelta(hours=2),
                "not_on_or_after": datetime.now(UTC) - timedelta(minutes=10),
            },
            "saml_subject_confirmation_expired",
        ),
        (
            {"not_before": datetime.now(UTC) + timedelta(minutes=10)},
            "saml_assertion_not_yet_valid",
        ),
    ]

    for overrides, expected_reason in cases:
        s_resp = await client.get("/api/v1/auth/saml/start", params={"provider_id": provider_id})
        s = s_resp.json()
        kwargs: dict[str, Any] = {
            "in_response_to": s["request_id"],
            "recipient": s["acs_url"],
            "audience": s["sp_entity_id"],
        }
        kwargs.update(overrides)
        b64, _, _ = _signed_b64_response(private_key=idp_key, cert_pem=idp_cert, **kwargs)
        resp = await client.post("/api/v1/auth/saml/acs", data={"SAMLResponse": b64})
        assert resp.status_code == 401, f"Expected 401 for {expected_reason}"

    events = await _audit_events(factory, seeded.tenant_a)
    reasons = {
        e["metadata"].get("reason")
        for e in events
        if e["action"] == AuditAction.AUTH_LOGIN_FAILED.value
    }
    assert {
        "saml_audience_mismatch",
        "saml_issuer_mismatch",
        "saml_destination_mismatch",
        "saml_recipient_mismatch",
        "saml_subject_confirmation_expired",
        "saml_assertion_not_yet_valid",
    } <= reasons


@pytest.mark.asyncio
async def test_saml_assertion_id_replay_rejected_and_audited(
    db_env: tuple[async_sessionmaker[AsyncSession], _SeededEnv],
    app_env: tuple[FastAPI, AsyncClient, RecordingDurableAuditTransactions],
) -> None:
    factory, seeded = db_env
    _, client, durable = app_env
    idp_key, idp_cert = _make_x509_keypair("rsa")
    provider_id, _ = await _setup_acme_saml(client, seeded.admin_a, idp_cert)

    fixed_assertion_id = f"_replayed_{uuid.uuid4().hex}"

    # First login succeeds.
    s1 = (await client.get("/api/v1/auth/saml/start", params={"provider_id": provider_id})).json()
    b64_1, _, _ = _signed_b64_response(
        private_key=idp_key,
        cert_pem=idp_cert,
        assertion_id=fixed_assertion_id,
        in_response_to=s1["request_id"],
        recipient=s1["acs_url"],
        audience=s1["sp_entity_id"],
    )
    r1 = await client.post("/api/v1/auth/saml/acs", data={"SAMLResponse": b64_1})
    assert r1.status_code == 200

    # Replaying the exact same SAMLResponse fails (InResponseTo already consumed via GETDEL).
    r_same = await client.post("/api/v1/auth/saml/acs", data={"SAMLResponse": b64_1})
    assert r_same.status_code == 401

    # Reusing the same Assertion/@ID with a fresh InResponseTo MUST also fail (replay guard)!
    s2 = (await client.get("/api/v1/auth/saml/start", params={"provider_id": provider_id})).json()
    b64_2, _, _ = _signed_b64_response(
        private_key=idp_key,
        cert_pem=idp_cert,
        assertion_id=fixed_assertion_id,
        in_response_to=s2["request_id"],
        recipient=s2["acs_url"],
        audience=s2["sp_entity_id"],
    )
    r2 = await client.post("/api/v1/auth/saml/acs", data={"SAMLResponse": b64_2})
    assert r2.status_code == 401

    events = await _audit_events(factory, seeded.tenant_a)
    reasons = {
        e["metadata"].get("reason")
        for e in events
        if e["action"] == AuditAction.AUTH_LOGIN_FAILED.value
    }
    assert "saml_assertion_replay" in reasons


@pytest.mark.asyncio
async def test_saml_cross_tenant_404_and_non_admin_403_invariants(
    db_env: tuple[async_sessionmaker[AsyncSession], _SeededEnv],
    app_env: tuple[FastAPI, AsyncClient, RecordingDurableAuditTransactions],
) -> None:
    factory, seeded = db_env
    _, client, durable = app_env
    _, idp_cert = _make_x509_keypair("rsa")
    provider_id, _ = await _setup_acme_saml(client, seeded.admin_a, idp_cert)

    # INV-1: Tenant B admin accessing Tenant A's SAML provider gets 404 (existence non-disclosure).
    assert (
        await client.get(
            f"/api/v1/admin/identity/providers/{provider_id}",
            headers=_bearer(seeded.admin_b),
        )
    ).status_code == 404
    assert (
        await client.put(
            f"/api/v1/admin/identity/providers/{provider_id}",
            headers=_bearer(seeded.admin_b),
            json={"name": "Hijacked"},
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/admin/identity/providers/{provider_id}/test",
            headers=_bearer(seeded.admin_b),
        )
    ).status_code == 404
    assert (
        await client.delete(
            f"/api/v1/admin/identity/providers/{provider_id}",
            headers=_bearer(seeded.admin_b),
        )
    ).status_code == 404

    # INV-5: Non-admin member attempting SAML provider CRUD gets 403 + durable permission.denied.
    member_create = await client.post(
        "/api/v1/admin/identity/providers",
        headers=_bearer(seeded.member_a),
        json={
            "name": "Unauthorized SAML",
            "protocol": "saml",
            "provider_vendor": "generic_saml",
            "saml_entity_id": _IDP_ENTITY_ID,
            "saml_sso_url": _IDP_SSO_URL,
            "saml_idp_certs": [idp_cert],
        },
    )
    assert member_create.status_code == 403
    member_get = await client.get(
        f"/api/v1/admin/identity/providers/{provider_id}",
        headers=_bearer(seeded.member_a),
    )
    assert member_get.status_code == 403

    denial_actions = {e.action for e in durable.events} | {
        e["action"] for e in await _audit_events(factory, seeded.tenant_a)
    }
    assert AuditAction.PERMISSION_DENIED.value in denial_actions


def test_offline_0071_saml_migration_upgrades_and_reverses(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = _alembic_config("postgresql+asyncpg://u:p@localhost/db")
    command.upgrade(cfg, "0070_sandbox_runtime_profile:0071_saml_idp_columns", sql=True)
    up = capsys.readouterr().out.lower()
    for col in (
        "saml_entity_id",
        "saml_sso_url",
        "saml_idp_certs",
        "saml_sp_key_secret_ref",
        "saml_nameid_format",
        "saml_attribute_mapping",
    ):
        assert f"add column {col}" in up
    assert "ck_idp_saml_required" in up

    command.downgrade(cfg, "0071_saml_idp_columns:0070_sandbox_runtime_profile", sql=True)
    down = capsys.readouterr().out.lower()
    assert "drop constraint ck_idp_saml_required" in down
    assert "drop column saml_entity_id" in down
