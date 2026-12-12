"""Tests for #1196: local-only private egress, JSON/Basic OAuth exchange, and /sources wiring."""

from __future__ import annotations

import base64
import ipaddress
import json
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
import yaml
from pydantic import ValidationError

from app.connectors.confluence.connector import ConfluenceConnector
from app.connectors.jira.connector import JiraConnector
from app.connectors.notion.connector import NotionConnector
from app.connectors.oauth import (
    EgressNotAllowedError,
    OAuthSpec,
    build_authenticated_client,
    exchange_code,
    refresh_access_token,
)
from app.core.config import Settings
from app.net.egress import is_blocked_ip, resolve_safe_ip

_OPENAPI_PATH = Path(__file__).resolve().parents[2] / "contracts" / "openapi.yaml"


def _base_settings_kwargs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "ENVIRONMENT": "local",
        "DATABASE_URL": "postgresql+asyncpg://u:p@localhost:5432/db",
        "REDIS_URL": "redis://localhost:6379/0",
        "CELERY_BROKER_URL": "redis://localhost:6379/1",
        "CELERY_RESULT_BACKEND": "redis://localhost:6379/2",
        "S3_ENDPOINT_URL": "http://localhost:9000",
        "S3_ACCESS_KEY": "k",
        "S3_SECRET_KEY": "s",
        "S3_BUCKET": "b",
        "OPENSEARCH_URL": "http://localhost:9200",
    }
    base.update(overrides)
    return base


# --- Settings fail-fast gate for ALLOW_PRIVATE_EGRESS -----------------------


def test_allow_private_egress_allowed_in_local_and_test() -> None:
    s_local = Settings(**_base_settings_kwargs(ENVIRONMENT="local", ALLOW_PRIVATE_EGRESS=True))
    assert s_local.allow_private_egress is True

    s_test = Settings(
        **_base_settings_kwargs(
            ENVIRONMENT="test",
            ALLOW_PRIVATE_EGRESS=True,
            JWT_SECRET="test-secret-not-dev-default",
            SECRETS_ENCRYPTION_KEY="MTIzNDU2Nzg5MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTI=",
            GDRIVE_OAUTH_CLIENT_ID="cid",
            GDRIVE_OAUTH_CLIENT_SECRET="csec",
            CONNECTOR_OAUTH_REDIRECT_BASE_URL="https://api.example.com",
            CONNECTOR_OAUTH_FRONTEND_RETURN_URL="https://app.example.com/sources",
        )
    )
    assert s_test.allow_private_egress is True


@pytest.mark.parametrize("env", ["production", "staging"])
def test_allow_private_egress_rejected_outside_local_or_test(env: str) -> None:
    with pytest.raises(ValidationError, match="ALLOW_PRIVATE_EGRESS"):
        Settings(
            **_base_settings_kwargs(
                ENVIRONMENT=env,
                ALLOW_PRIVATE_EGRESS=True,
                JWT_SECRET="prod-secret-not-dev-default",
                SECRETS_ENCRYPTION_KEY="MTIzNDU2Nzg5MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTI=",
                GDRIVE_OAUTH_CLIENT_ID="cid",
                GDRIVE_OAUTH_CLIENT_SECRET="csec",
                CONNECTOR_OAUTH_REDIRECT_BASE_URL="https://api.example.com",
                CONNECTOR_OAUTH_FRONTEND_RETURN_URL="https://app.example.com/sources",
            )
        )


# --- Egress guard: RFC-1918 allowed only when allow_private=True ------------


@pytest.mark.parametrize("addr", ["10.0.0.5", "172.18.0.4", "192.168.1.42", "fd00::1"])
def test_rfc1918_and_ula_blocked_by_default_allowed_with_flag(addr: str) -> None:
    ip = ipaddress.ip_address(addr)
    assert is_blocked_ip(ip) is True
    assert is_blocked_ip(ip, allow_private=True) is False


@pytest.mark.parametrize(
    "addr",
    [
        "127.0.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "169.254.169.254",
        "fe80::1",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
    ],
)
def test_metadata_loopback_and_special_ranges_always_blocked_even_with_allow_private(
    addr: str,
) -> None:
    ip = ipaddress.ip_address(addr)
    assert is_blocked_ip(ip, allow_private=False) is True
    assert is_blocked_ip(ip, allow_private=True) is True


def test_resolve_safe_ip_respects_allow_private_for_literal() -> None:
    assert resolve_safe_ip("172.18.0.5", allow_private=True) == "172.18.0.5"


# --- OAuth token exchange wire formats (form / json / basic) ----------------


async def test_exchange_and_refresh_json_body_for_atlassian() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content.decode("utf-8"))
        assert request.headers["content-type"].startswith("application/json")
        assert body["client_id"] == "atl-cid"
        assert body["client_secret"] == "atl-sec"
        return httpx.Response(200, json={"access_token": "acc-1", "refresh_token": "ref-2"})

    spec = OAuthSpec(
        authorize_url="https://auth.atlassian.com/authorize",
        token_url="https://auth.atlassian.com/oauth/token",
        scopes=("read:me",),
        client_id="atl-cid",
        client_secret="atl-sec",
        allowed_hosts=("auth.atlassian.com", "api.atlassian.com"),
        token_request_format="json",
        token_auth_method="body",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        tok1 = await exchange_code(
            client,
            spec,
            code="c1",
            redirect_uri="http://localhost:47181/api/v1/sources/oauth/callback",
            code_verifier="verif",
        )
        tok2 = await refresh_access_token(client, spec, refresh_token="ref-2")
    assert tok1.access_token == "acc-1"
    assert tok2.refresh_token == "ref-2"
    assert len(seen) == 2


async def test_exchange_and_refresh_basic_auth_json_and_headers_for_notion() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.headers["content-type"].startswith("application/json")
        assert request.headers["notion-version"] == "2022-06-28"
        expected_basic = base64.b64encode(b"not-cid:not-sec").decode("ascii")
        assert request.headers["authorization"] == f"Basic {expected_basic}"
        body = json.loads(request.content.decode("utf-8"))
        assert "client_id" not in body
        assert "client_secret" not in body
        return httpx.Response(200, json={"access_token": "ntn_acc", "refresh_token": "ntn_ref"})

    spec = OAuthSpec(
        authorize_url="https://api.notion.com/v1/oauth/authorize",
        token_url="https://api.notion.com/v1/oauth/token",
        scopes=("read_content",),
        client_id="not-cid",
        client_secret="not-sec",
        allowed_hosts=("api.notion.com",),
        token_request_format="json",
        token_auth_method="basic",
        extra_token_headers={"Notion-Version": "2022-06-28"},
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        tok1 = await exchange_code(
            client,
            spec,
            code="c1",
            redirect_uri="http://localhost:47181/api/v1/sources/oauth/callback",
            code_verifier="verif",
        )
        tok2 = await refresh_access_token(client, spec, refresh_token="ntn_ref")
    assert tok1.access_token == "ntn_acc"
    assert tok2.refresh_token == "ntn_ref"
    assert len(seen) == 2


def test_connector_oauth_specs_declare_vendor_token_formats() -> None:
    assert ConfluenceConnector.oauth_spec().token_request_format == "json"
    assert ConfluenceConnector.oauth_spec().token_auth_method == "body"
    assert JiraConnector.oauth_spec().token_request_format == "json"
    assert JiraConnector.oauth_spec().token_auth_method == "body"
    notion_spec = NotionConnector.oauth_spec()
    assert notion_spec.token_request_format == "json"
    assert notion_spec.token_auth_method == "basic"
    assert notion_spec.extra_token_headers == {"Notion-Version": "2022-06-28"}


async def test_authenticated_pinned_client_respects_allow_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.net.egress.socket.getaddrinfo",
        lambda host, port, proto=0: [(2, 1, 6, "", ("172.18.0.9", 0))],
    )
    spec = OAuthSpec(
        authorize_url="https://api.notion.com/v1/oauth/authorize",
        token_url="https://api.notion.com/v1/oauth/token",
        scopes=("read_content",),
        client_id="c",
        client_secret="s",
        allowed_hosts=("api.notion.com",),
    )
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True}))

    async with build_authenticated_client(
        spec, access_token="tok", timeout=5.0, inner_transport=transport, allow_private=False
    ) as blocked_client:
        with pytest.raises(EgressNotAllowedError):
            await blocked_client.get("https://api.notion.com/v1/users/me")

    async with build_authenticated_client(
        spec, access_token="tok", timeout=5.0, inner_transport=transport, allow_private=True
    ) as allowed_client:
        resp = await allowed_client.get("https://api.notion.com/v1/users/me")
        assert resp.status_code == 200


# --- OpenAPI contract + wire validation for confluence / jira / notion ------


def test_openapi_contract_accepts_confluence_jira_and_notion_sources() -> None:
    spec = yaml.safe_load(_OPENAPI_PATH.read_text(encoding="utf-8"))
    source_create_schema = {
        "$ref": "#/components/schemas/SourceCreate",
        "components": spec["components"],
    }
    validator = jsonschema.Draft202012Validator(source_create_schema)

    for payload in (
        {
            "type": "confluence",
            "config": {
                "cloud_id": "8caa4fc6-a058-484a-9fb6-cf4f4db4cf39",
                "space_keys": ["KB", "CLIENTS"],
                "site_url": "https://halcyonadvisory.atlassian.net",
            },
        },
        {
            "type": "jira",
            "config": {
                "cloud_id": "8caa4fc6-a058-484a-9fb6-cf4f4db4cf39",
                "project_keys": ["OPS", "ENG"],
            },
        },
        {"type": "notion", "config": {"mode": "workspace"}},
        {"type": "notion", "config": {"mode": "page", "root_page_id": "page-1"}},
        {"type": "notion", "config": {"mode": "database", "database_id": "db-1"}},
    ):
        validator.validate(payload)

    # Negative: closed schemas reject invalid shapes.
    with pytest.raises(jsonschema.ValidationError):
        validator.validate({"type": "confluence", "config": {"cloud_id": "c1", "space_keys": []}})
    with pytest.raises(jsonschema.ValidationError):
        validator.validate({"type": "notion", "config": {"mode": "workspace", "database_id": "d1"}})
