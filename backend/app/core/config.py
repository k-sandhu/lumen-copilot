"""Application configuration — the single source of runtime config.

This module is the **only** place in the backend that reads the environment
(ADR-0004 boundary table: "Config & secrets -> core/config.py"). Everything
else receives a ``Settings`` instance via dependency injection. No
``os.environ`` reads, no hardcoded config, no secrets in code (AGENTS.md §6 /
backend/AGENTS.md).

Settings fail fast: a missing required value raises at construction, so the
process refuses to boot misconfigured rather than failing deep in a request.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, Field, SecretStr, StrictInt, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app import __version__ as _APP_VERSION
from app.core.database_catalog_settings import DatabaseCatalogPolicy
from app.core.direct_postgres_settings import DirectPostgresTarget, QueryCeiling
from app.core.managed_model_settings import ManagedModelSetting, ManagedProvider
from app.core.warehouse_settings import DirectWarehouseTarget
from app.domain.models import ModelTier
from app.domain.tools import ApprovalMode

# Embedding storage is a schema contract, not a deploy-time guess (#346).  Keep
# these literals beside Settings so the provider adapter, ORM readiness check,
# migration, and operator documentation all name the same native vector width.
CANONICAL_EMBEDDING_MODEL = "openai/nvidia/nemotron-3-embed-1b:free"
CANONICAL_EMBEDDING_DIMENSIONS = 2048
LEGACY_EMBEDDING_DIMENSIONS = 1024
EMBEDDING_SPACE_REVISION = "lumen-native-2048-v1"


class ChatModelSetting(BaseModel):
    """One entry in the curated chat-model registry (issue #47, AC-2).

    A typed config row, not a router constant: the picker registry is config so
    adding/removing a model is an env change. Field-for-field the domain
    :class:`~app.domain.models.ChatModel`; ``core`` keeps no dependency on
    ``services``, so the service maps this to the domain type. ``tier`` is the
    contract enum (frontier/fast/oss) and is validated on construction.
    """

    model_config = {"extra": "forbid", "frozen": True}

    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    tier: ModelTier
    is_default: bool = False
    description: str | None = None


# Routes in this opt-in profile have explicit gateway and context support.
DIRECT_CHAT_CATALOG = {
    "direct/openai/gpt-6-luna": ("GPT-6 Luna", ModelTier.FAST),
    "direct/openai/gpt-6.2-sol": ("GPT-6.2 Sol", ModelTier.FRONTIER),
    "direct/openai/gpt-6.3-astra": ("GPT-6.3 Astra", ModelTier.FRONTIER),
    "direct/openai/gpt-6.2-astra": ("GPT-6.2 Astra", ModelTier.FRONTIER),
    "direct/anthropic/claude-sonnet-5-5": ("Claude Sonnet 5.5", ModelTier.FRONTIER),
    "direct/anthropic/claude-haiku-5-5": ("Claude Haiku 5.5", ModelTier.FAST),
    "direct/google/gemini-3.8-flash": ("Gemini 3.8 Flash", ModelTier.FAST),
}

# Seed registry (issue #47 AC-2): curated, config-driven, exactly one default.
# Ids are provider-qualified as the chat runtime expects (and as listed on
# OpenRouter). Override wholesale via the CHAT_MODEL_REGISTRY env var (JSON).
_DEFAULT_CHAT_MODEL_REGISTRY: tuple[ChatModelSetting, ...] = (
    # ``id`` is the LiteLLM routing id: the OpenRouter gateway routes via the
    # ``openrouter/`` prefix (matching the LLM_MODEL default). Without it LiteLLM
    # would treat e.g. ``anthropic/...`` as a direct Anthropic call (no key →
    # AuthenticationError). ``label`` is the clean display name for the picker.
    ChatModelSetting(
        id="openrouter/anthropic/claude-opus-4.8",
        label="Claude Opus 4.8",
        provider="anthropic",
        tier=ModelTier.FRONTIER,
    ),
    ChatModelSetting(
        id="openrouter/openai/gpt-5.5",
        label="GPT-5.5",
        provider="openai",
        tier=ModelTier.FRONTIER,
    ),
    ChatModelSetting(
        id="openrouter/google/gemini-3.5-flash",
        label="Gemini 3.5 Flash",
        provider="google",
        tier=ModelTier.FAST,
    ),
    # The shipped chat default (#490 / #486). A FAST-tier model, deliberately not
    # frontier: the answer is buffered whole before the user sees any of it, so
    # token-generation time is the floor for perceived chat speed. Chosen over
    # the sibling FAST entry (gemini-3.5-flash) on two merits — (1) it stays in
    # the Anthropic family the prior frontier default and the grounded system
    # prompt were tuned against, minimising answer-quality/instruction-following
    # drift, and (2) only the anthropic/openai families earn prompt-cache
    # directives (ADR-0016 §2; gateway._cache_family), so keeping the default on
    # an anthropic route preserves the cache-first latency win that a google
    # route would forfeit. Frontier stays selectable per session / per tenant.
    ChatModelSetting(
        id="openrouter/anthropic/claude-haiku-4.5",
        label="Claude Haiku 4.5",
        provider="anthropic",
        tier=ModelTier.FAST,
        is_default=True,
    ),
    ChatModelSetting(
        id="openrouter/deepseek/deepseek-v3.2",
        label="DeepSeek V3.2",
        provider="deepseek",
        tier=ModelTier.OSS,
    ),
    ChatModelSetting(
        id="openrouter/qwen/qwen3.7-max",
        label="Qwen3.7 Max",
        provider="qwen",
        tier=ModelTier.OSS,
    ),
)


# Interactive-answer worst-case bound (#489 AC-4, BE-7 / R2-8). A live chat answer
# must surface a typed terminal within this ceiling when the provider is
# unreachable. The interactive per-turn deadline is the load-bearing part of that
# budget, but publishing the terminal (and settling) costs a little MORE on top —
# so the accepted per-turn deadline must reserve a margin, or a deadline set right
# at the ceiling would overshoot once the terminal publish is added. The maximum
# accepted ``LLM_INTERACTIVE_TIMEOUT_SECONDS`` is therefore the ceiling minus that
# margin. Round-1 stopped there — but the margin was only a *reservation*: nothing
# actually bounded terminal publication, which awaits a Redis pipeline that can
# stall unbounded (``realtime/backplane.py``), so the true worst case was
# unbounded (R2-8). The margin is now BOTH the reservation AND the runtime budget
# the answer producer bounds the terminal publish by
# (``ChatRuntime._publish_terminal``), and a cross-field validator keeps
# ``interactive_deadline + margin <= ceiling`` an enforced invariant even when the
# margin is overridden — so a config that could let the producer→terminal path
# exceed the ceiling fails fast at boot instead of silently overshooting.
_INTERACTIVE_WORST_CASE_CEILING_SECONDS = 30.0
_INTERACTIVE_TERMINAL_PUBLISH_MARGIN_SECONDS = 3.0
_MAX_INTERACTIVE_TIMEOUT_SECONDS = (
    _INTERACTIVE_WORST_CASE_CEILING_SECONDS - _INTERACTIVE_TERMINAL_PUBLISH_MARGIN_SECONDS
)

# The exact, version-pinned closure the sandbox EXECUTION image ships (issue #504).
# It is a literal copy of ``sandbox_exec/requirements.txt`` — that file is the build
# input, this tuple is what the admission path treats as "already installed, no
# fetch needed", and ``backend/tests/test_sandbox_exec_image.py`` fails if they
# drift. It cannot simply READ that file: the backend image is built from
# ``backend/`` alone and never contains it.
_DEFAULT_SANDBOX_PREINSTALLED_PACKAGES: tuple[str, ...] = (
    "contourpy==1.3.3",
    "cycler==0.12.1",
    "et_xmlfile==2.0.0",
    "fonttools==4.63.0",
    "kiwisolver==1.5.0",
    "matplotlib==3.11.1",
    "numpy==2.5.1",
    "openpyxl==3.1.5",
    "packaging==26.2",
    "pandas==3.0.5",
    "pillow==12.3.0",
    "pyparsing==3.3.2",
    "python-dateutil==2.9.0.post0",
    "six==1.17.0",
)

# An OCI content digest as it appears in an image reference (``name@sha256:<hex>``).
# Only this form makes ``SANDBOX_IMAGE`` immutable: a tag can be repointed on the
# daemon between two sessions of the same deploy.
_SANDBOX_IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")

# The reference GRAMMAR, transcribed from `distribution/reference` (#520). Rejecting
# `:latest` and requiring a digest says nothing about whether the rest of the string
# is a reference at all: `@sha256:<hex>`, `repo name:tag`, `:tag`, `repo:tag:extra`
# and `name:-badtag` all passed the earlier checks. Each of those fails closed later
# — the runner cannot resolve them — but "the daemon will reject it eventually" is a
# worse error than "your config is malformed", and it fails at first EXECUTION rather
# than at boot.
_REF_DOMAIN_COMPONENT = r"(?:[a-zA-Z0-9]|[a-zA-Z0-9][a-zA-Z0-9-]*[a-zA-Z0-9])"
# A leading component is a REGISTRY HOST only if it looks like one — it contains a
# `.` or a `:port`, or it is exactly `localhost`. Otherwise Docker reads it as a
# path component, which must be lowercase. Without this, `UPPER/name:1.0` parses as
# host `UPPER` and is wrongly accepted; a real daemon rejects it.
#
# A bracketed IPv6 literal (`[::1]:5000/name`) is a host by its shape alone, and is
# transcribed from the reference grammar's `ipv6address` (#563): hex digits and
# colons between brackets, with an optional port. An unbracketed IPv6 host is not
# part of the grammar and stays refused.
_REF_IPV6_HOST = r"\[[a-fA-F0-9:]+\]"
_REF_DOMAIN = (
    rf"(?:{_REF_DOMAIN_COMPONENT}(?:\.{_REF_DOMAIN_COMPONENT})+(?::[0-9]+)?"
    rf"|{_REF_DOMAIN_COMPONENT}:[0-9]+"
    rf"|{_REF_IPV6_HOST}(?::[0-9]+)?"
    r"|localhost(?::[0-9]+)?)"
)
#: Lowercase only, with `.`/`_`/`__`/`-` separators between alphanumeric runs.
_REF_PATH_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*"
_REF_NAME = rf"(?:{_REF_DOMAIN}/)?{_REF_PATH_COMPONENT}(?:/{_REF_PATH_COMPONENT})*"
#: A tag starts with a word character — `:-badtag` is not a tag — and is ≤128 chars.
#: "Word character" is Go's ASCII `\w`, spelled out (#563): Python's `\w` is
#: Unicode-aware, so `name:café` passed boot and then failed at the daemon.
_REF_TAG = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}"
_SANDBOX_IMAGE_NAME = re.compile(_REF_NAME)
_SANDBOX_IMAGE_TAG = re.compile(_REF_TAG)


def _string_set(value: object) -> object:
    """Parse a set-valued setting from an env string — BOTH the comma and JSON forms.

    ``NoDecode`` (#511) hands the raw string here instead of letting
    ``pydantic-settings`` JSON-decode it first, which is what made the documented
    comma form work. But the JSON form was the only form that worked BEFORE that
    change, so a deploy already setting ``'["application/pdf", "text/plain"]'`` would
    have had it split on commas into ``{'["application/pdf"', '"text/plain"]'}`` —
    boot succeeds, `Settings` looks valid, and every upload is then rejected because
    no real content type matches the garbage (#554 review). A silent corruption of a
    working configuration is a worse failure than the one #511 fixed.

    So: a value that looks like a JSON array is parsed as one, anything else splits on
    commas. Both forms are supported deliberately and permanently — there is no reason
    to break either, and a deploy should not have to know which release it is on.
    """
    if not isinstance(value, str):
        return value
    text = value.strip()
    if text.startswith("["):
        try:
            decoded = json.loads(text)
        except ValueError:
            # Not valid JSON after all. Fall through to the comma split rather than
            # raising: a value like `[weird` is more likely a typo in a comma list
            # than a broken JSON document, and the field validators below reject
            # anything genuinely unusable with a message naming the setting.
            pass
        else:
            if isinstance(decoded, list):
                return frozenset(str(item).strip() for item in decoded if str(item).strip())
    return frozenset(item.strip() for item in text.split(",") if item.strip())


class PasswordHashingSettings(BaseSettings):
    """Import-time hashing policy, independent of service configuration (#655).

    Full Settings inherits these fields and their gate so auth imports and
    application startup use identical environment/dotenv parsing and validation.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        hide_input_in_errors=True,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    environment: str = Field(default="local", alias="ENVIRONMENT")
    # None selects fast cost only in the explicit test environment. An explicit
    # true outside test is a configuration error; false always keeps real cost.
    test_fast_password_hashing: bool | None = Field(
        default=None, alias="TEST_FAST_PASSWORD_HASHING"
    )

    @model_validator(mode="after")
    def _gate_test_password_hashing(self) -> Self:
        if self.test_fast_password_hashing and self.environment != "test":
            raise ValueError("TEST_FAST_PASSWORD_HASHING is allowed only in ENVIRONMENT=test")
        if self.test_fast_password_hashing is None:
            self.test_fast_password_hashing = self.environment == "test"
        return self


def get_password_hashing_settings() -> PasswordHashingSettings:
    """Resolve only hashing policy; never construct/cache application Settings."""
    return PasswordHashingSettings()


class Settings(PasswordHashingSettings):
    """Strongly-typed runtime configuration, sourced from the environment.

    Field names map to the env vars defined in the repo-root ``.env.example``
    and consumed by ``docker-compose.yml``. Defaults exist only for values that
    are genuinely optional for the skeleton to boot (e.g. a blank LLM key);
    infrastructure URLs are required so misconfiguration fails fast.
    """

    # --- Service identity (surfaced by /health) ---
    service_name: str = "lumen-copilot-backend"
    # Sourced once from the package version (app.__version__, mirroring
    # pyproject.toml) so the value served by /health and the OpenAPI title cannot
    # drift from the package when someone bumps the release — not a re-typed
    # literal. Override per-deploy via the VERSION env var if needed.
    version: str = _APP_VERSION

    # --- Observability (environment is inherited with the hashing policy) ---
    log_level: str = Field(default="info", alias="LOG_LEVEL")
    # OpenTelemetry export (ADR-0027, #817): turn traces → Arize Phoenix, metrics →
    # Prometheus's OTLP receiver, both OTLP/HTTP. OFF by default: no exporter, no
    # socket, every helper a no-op. The defaults name the `observability` compose
    # profile's services; a blank endpoint disables that signal alone.
    telemetry_enabled: bool = Field(default=False, alias="TELEMETRY_ENABLED")
    telemetry_traces_endpoint: str = Field(
        default="http://phoenix:6006/v1/traces", alias="TELEMETRY_TRACES_ENDPOINT"
    )
    telemetry_metrics_endpoint: str = Field(
        default="http://prometheus:9090/api/v1/otlp/v1/metrics",
        alias="TELEMETRY_METRICS_ENDPOINT",
    )
    # Bearer key for an authenticated Phoenix (PHOENIX_ENABLE_AUTH). Required
    # outside local development, because traces carry tenant content (below).
    telemetry_traces_api_key: str = Field(default="", alias="TELEMETRY_TRACES_API_KEY")
    # Prompts, completions, tool I/O and retrieved passages in spans (sponsor
    # decision: on). False keeps ids, counts, names, status and timing only.
    telemetry_capture_content: bool = Field(default=True, alias="TELEMETRY_CAPTURE_CONTENT")
    # The Phoenix project the traces are filed under.
    telemetry_project_name: str = Field(default="lumen-copilot", alias="TELEMETRY_PROJECT_NAME")
    telemetry_metrics_export_interval_seconds: float = Field(
        default=15.0, gt=0, alias="TELEMETRY_METRICS_EXPORT_INTERVAL_SECONDS"
    )
    # Longest string a span attribute keeps; longer values are truncated in the
    # trace (never in the request).
    telemetry_max_attribute_chars: int = Field(
        default=65_536, ge=1_024, alias="TELEMETRY_MAX_ATTRIBUTE_CHARS"
    )

    # --- Identity & auth (CC-3 / spec 0004 §2.3) ---
    # Symmetric signing secret for the access JWT. A dev default is provided so
    # the skeleton boots; production MUST override it (a deploy with the default
    # in a non-local environment fails fast — see the validator below). The
    # refresh token is opaque/random, not signed, so it has no separate secret.
    jwt_secret: str = Field(default="dev-only-insecure-jwt-secret-change-me", alias="JWT_SECRET")
    # HS256 keeps key management to one symmetric secret for the app-managed MVP;
    # the OIDC end-state (Keycloak, spec 0004 §2.3) swaps this for asymmetric
    # verification inside auth/ without touching callers.
    jwt_algorithm: str = Field(default="HS256", alias="JWT_ALGORITHM")
    jwt_issuer: str = Field(default="lumen-copilot", alias="JWT_ISSUER")
    # Short-lived access token (spec 0004 §2.3: <= 15 min).
    access_token_ttl_seconds: int = Field(default=900, alias="ACCESS_TOKEN_TTL_SECONDS")
    # Rotating refresh token lifetime (default 14 days). Each use rotates it.
    refresh_token_ttl_seconds: int = Field(
        default=14 * 24 * 3600, alias="REFRESH_TOKEN_TTL_SECONDS"
    )
    # --- Enterprise OIDC SSO (ADR-0043 §2, issue #1111) ---
    # Single-use server-side OIDC flow state TTL (seconds), bounded [1, 600].
    oidc_state_ttl_seconds: int = Field(default=600, ge=1, le=600, alias="OIDC_STATE_TTL_SECONDS")
    # Externally reachable API base URL for OIDC callback URI construction.
    # When unset, falls back to ``connector_oauth_redirect_base_url``.
    oidc_redirect_base_url: str | None = Field(default=None, alias="OIDC_REDIRECT_BASE_URL")
    # Bounded HTTP timeout for OIDC discovery, JWKS, and token exchange calls.
    oidc_http_timeout_seconds: float = Field(
        default=10.0, gt=0, le=30.0, alias="OIDC_HTTP_TIMEOUT_SECONDS"
    )
    # Local-only opt-in hostnames allowed over private DNS / HTTP for local
    # Compose Keycloak (ADR-0043 §2). Refused non-empty outside ``local``.
    oidc_allow_private_egress_hosts: Annotated[frozenset[str], NoDecode] = Field(
        default=frozenset(), alias="OIDC_ALLOW_PRIVATE_EGRESS_HOSTS"
    )

    @field_validator("oidc_allow_private_egress_hosts", mode="before")
    @classmethod
    def _split_oidc_private_hosts(cls, value: object) -> object:
        return _string_set(value)

    @property
    def effective_oidc_redirect_base_url(self) -> str:
        """Resolved API base URL for OIDC callback URIs."""
        base = self.oidc_redirect_base_url or self.connector_oauth_redirect_base_url
        return base.rstrip("/")

    # --- Secrets vault master key (CC / issue #209, spec 0004 "deny by default") ---
    # Base64 of a 32-byte (AES-256) master key for the per-tenant secrets vault's
    # envelope encryption (``app.core.crypto``). A dev default lets the skeleton
    # boot locally; OUTSIDE ``local`` the app refuses to start unless this is
    # overridden — the same fail-fast rule as ``JWT_SECRET`` (validator below), so
    # a deployed vault never encrypts under a publicly-known key. The value is
    # validated to be base64 of exactly 32 bytes at construction (fail fast) rather
    # than deep in a store/retrieve call.
    secrets_encryption_key: str = Field(
        default="bHVtZW4tbG9jYWwtZGV2LXNlY3JldHMta2V5LTAwMDA=",
        alias="SECRETS_ENCRYPTION_KEY",
    )

    # --- Managed-connector OAuth (ADR-0019 §1, issue #452) ---
    # TTL of the server-side single-use state record. Bounded [1, 600]: the ADR
    # caps the flow at 10 minutes — the record holds the PKCE verifier, so an
    # overlong TTL retains it beyond the decided window, and a non-positive TTL
    # would fail deep in Redis instead of at boot (fail fast, INV-8).
    connector_oauth_state_ttl_seconds: int = Field(
        default=600, ge=1, le=600, alias="CONNECTOR_OAUTH_STATE_TTL_SECONDS"
    )
    # Externally-reachable base of THIS API — the provider redirects the browser
    # to ``{base}/api/v1/sources/oauth/callback``, so it must be the URL the
    # browser (and the provider's allowlist) sees, not an in-network address.
    # Default = the local compose host port (ADR-0005).
    connector_oauth_redirect_base_url: str = Field(
        default="http://localhost:47181", alias="CONNECTOR_OAUTH_REDIRECT_BASE_URL"
    )
    # The SPA sources route the callback 302s back to (the contract's frozen
    # ``{return_url}?connect=...`` target). Default = the local compose SPA.
    connector_oauth_frontend_return_url: str = Field(
        default="http://localhost:47180/sources",
        alias="CONNECTOR_OAUTH_FRONTEND_RETURN_URL",
    )

    # --- Google Drive connector (ADR-0019 §5, issue #453) ---
    # The platform's Google OAuth app registration (deployment-level config —
    # per-tenant bring-your-own-client is a recorded follow-up, not v1). Blank
    # defaults let the skeleton boot locally without a Google registration;
    # OUTSIDE ``local`` a blank value refuses to start (validator below) — the
    # JWT/vault-key fail-fast rule applied to the connector's client secret.
    gdrive_oauth_client_id: str = Field(default="", alias="GDRIVE_OAUTH_CLIENT_ID")
    gdrive_oauth_client_secret: str = Field(default="", alias="GDRIVE_OAUTH_CLIENT_SECRET")
    # --- Linear connector (ADR-0019, issue #1150) ---
    # Optional deployment-level Linear OAuth 2.0 app registration. Blank defaults
    # allow deployments that do not enable Linear to boot cleanly.
    linear_oauth_client_id: str = Field(default="", alias="LINEAR_OAUTH_CLIENT_ID")
    linear_oauth_client_secret: str = Field(default="", alias="LINEAR_OAUTH_CLIENT_SECRET")
    # --- Intercom connector (ADR-0019, issue #1159) ---
    # Optional deployment-level Intercom OAuth 2.0 app registration. Blank defaults
    # allow deployments that do not enable Intercom to boot cleanly.
    intercom_oauth_client_id: str = Field(default="", alias="INTERCOM_OAUTH_CLIENT_ID")
    intercom_oauth_client_secret: str = Field(default="", alias="INTERCOM_OAUTH_CLIENT_SECRET")
    # Per-file download/export size cap for the Drive connector (bytes). Files
    # over the cap are skipped and counted in sync health, never truncated.
    gdrive_fetch_max_bytes: int = Field(
        default=20 * 1024 * 1024, ge=1, alias="GDRIVE_FETCH_MAX_BYTES"
    )
    # --- Confluence Cloud connector (Issue #1127, ADR-0019) ---
    # Optional deployment-level Atlassian OAuth 2.0 (3LO) app registration.
    confluence_oauth_client_id: str = Field(default="", alias="CONFLUENCE_OAUTH_CLIENT_ID")
    confluence_oauth_client_secret: str = Field(default="", alias="CONFLUENCE_OAUTH_CLIENT_SECRET")
    # Per-attachment download size cap for the Confluence connector (bytes).
    confluence_fetch_max_bytes: int = Field(
        default=20 * 1024 * 1024, ge=1, alias="CONFLUENCE_FETCH_MAX_BYTES"
    )
    # --- Gmail connector (Issue #1147, ADR-0019) ---
    # Optional deployment-level Google OAuth 2.0 app registration for Gmail.
    gmail_oauth_client_id: str = Field(default="", alias="GMAIL_OAUTH_CLIENT_ID")
    gmail_oauth_client_secret: str = Field(default="", alias="GMAIL_OAUTH_CLIENT_SECRET")
    # Per-attachment download size cap for the Gmail connector (bytes).
    gmail_fetch_max_bytes: int = Field(
        default=20 * 1024 * 1024, ge=1, alias="GMAIL_FETCH_MAX_BYTES"
    )
    # --- Microsoft Teams connector (Issue #1149, ADR-0019) ---
    # Optional deployment-level Microsoft Entra ID OAuth 2.0 app registration.
    msteams_oauth_client_id: str = Field(default="", alias="MSTEAMS_OAUTH_CLIENT_ID")
    msteams_oauth_client_secret: str = Field(default="", alias="MSTEAMS_OAUTH_CLIENT_SECRET")
    # Per-file download size cap for the Microsoft Teams connector (bytes).
    msteams_fetch_max_bytes: int = Field(
        default=20 * 1024 * 1024, ge=1, alias="MSTEAMS_FETCH_MAX_BYTES"
    )
    # --- SharePoint Online connector (Issue #956, ADR-0019) ---
    # Optional deployment-level Microsoft Entra ID OAuth 2.0 app registration.
    sharepoint_oauth_client_id: str = Field(default="", alias="SHAREPOINT_OAUTH_CLIENT_ID")
    sharepoint_oauth_client_secret: str = Field(default="", alias="SHAREPOINT_OAUTH_CLIENT_SECRET")
    # Per-file download size cap for the SharePoint Online connector (bytes).
    sharepoint_fetch_max_bytes: int = Field(
        default=20 * 1024 * 1024, ge=1, alias="SHAREPOINT_FETCH_MAX_BYTES"
    )
    # --- Outlook Mail & Calendar connector (Issue #957, ADR-0019) ---
    # Optional deployment-level Microsoft Entra ID OAuth 2.0 app registration for
    # delegated read-only Outlook Mail and Calendar access.
    outlook_oauth_client_id: str = Field(default="", alias="OUTLOOK_OAUTH_CLIENT_ID")
    outlook_oauth_client_secret: str = Field(default="", alias="OUTLOOK_OAUTH_CLIENT_SECRET")
    # --- Microsoft OneDrive connector (Issue #955, ADR-0019) ---
    # Optional deployment-level Microsoft Entra ID OAuth 2.0 app registration.
    onedrive_oauth_client_id: str = Field(default="", alias="ONEDRIVE_OAUTH_CLIENT_ID")
    onedrive_oauth_client_secret: str = Field(default="", alias="ONEDRIVE_OAUTH_CLIENT_SECRET")
    # Per-file download size cap for the OneDrive connector (bytes). Files over
    # the cap are skipped and counted in sync health, never truncated.
    onedrive_fetch_max_bytes: int = Field(
        default=20 * 1024 * 1024, ge=1, alias="ONEDRIVE_FETCH_MAX_BYTES"
    )
    # --- Cloud Object Storage connector (Issue #1161, ADR-0019) ---
    # Per-object download size cap for the S3-compatible bucket connector (bytes).
    s3_bucket_fetch_max_bytes: int = Field(
        default=20 * 1024 * 1024, ge=1, alias="S3_BUCKET_FETCH_MAX_BYTES"
    )
    # Upper bound on objects examined per single S3 bucket sync/replay run.
    s3_bucket_max_objects_per_run: int = Field(
        default=5000, ge=1, alias="S3_BUCKET_MAX_OBJECTS_PER_RUN"
    )
    # --- Google Calendar connector (Issue #1148, ADR-0019) ---
    # Optional deployment-level Google OAuth 2.0 app registration for Calendar.
    gcal_oauth_client_id: str = Field(default="", alias="GCAL_OAUTH_CLIENT_ID")
    gcal_oauth_client_secret: str = Field(default="", alias="GCAL_OAUTH_CLIENT_SECRET")
    # --- Salesforce connector (Issue #1152, ADR-0019) ---
    # Optional deployment-level Salesforce Connected App OAuth 2.0 registration.
    salesforce_oauth_client_id: str = Field(default="", alias="SALESFORCE_OAUTH_CLIENT_ID")
    salesforce_oauth_client_secret: str = Field(default="", alias="SALESFORCE_OAUTH_CLIENT_SECRET")
    # Optional pinned Salesforce org My Domain / instance host (bare lowercase
    # hostname ending in ``.salesforce.com``, e.g. ``acme.my.salesforce.com``)
    # added to the connector's pinned egress allowlist alongside
    # ``login.salesforce.com``.
    salesforce_instance_host: str = Field(default="", alias="SALESFORCE_INSTANCE_HOST")
    # Per-record body/payload size cap for the Salesforce connector (bytes).
    salesforce_fetch_max_bytes: int = Field(
        default=20 * 1024 * 1024, ge=1, alias="SALESFORCE_FETCH_MAX_BYTES"
    )
    # --- GitLab connector (Issue #1151, ADR-0019) ---
    # Optional deployment-level GitLab OAuth 2.0 app registration.
    gitlab_oauth_client_id: str = Field(default="", alias="GITLAB_OAUTH_CLIENT_ID")
    gitlab_oauth_client_secret: str = Field(default="", alias="GITLAB_OAUTH_CLIENT_SECRET")
    # Per-file download size cap for GitLab repository docs/text files (bytes).
    gitlab_fetch_max_bytes: int = Field(
        default=5 * 1024 * 1024, ge=1, alias="GITLAB_FETCH_MAX_BYTES"
    )
    # --- Zendesk connector (Issue #1153, ADR-0019) ---
    # Optional deployment-level Zendesk OAuth 2.0 app registration and pinned
    # Zendesk subdomain (e.g. ``acme`` -> ``acme.zendesk.com``).
    zendesk_oauth_subdomain: str = Field(default="", alias="ZENDESK_OAUTH_SUBDOMAIN")
    zendesk_oauth_client_id: str = Field(default="", alias="ZENDESK_OAUTH_CLIENT_ID")
    zendesk_oauth_client_secret: str = Field(default="", alias="ZENDESK_OAUTH_CLIENT_SECRET")
    # Per-payload/attachment safety cap for the Zendesk connector (bytes).
    zendesk_fetch_max_bytes: int = Field(
        default=20 * 1024 * 1024, ge=1, alias="ZENDESK_FETCH_MAX_BYTES"
    )

    @field_validator("zendesk_oauth_subdomain")
    @classmethod
    def _validate_zendesk_oauth_subdomain(cls, value: str) -> str:
        cleaned = value.strip().casefold()
        if not cleaned:
            return ""
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", cleaned):
            raise ValueError(
                "ZENDESK_OAUTH_SUBDOMAIN must be a single lowercase Zendesk subdomain label"
            )
        return cleaned

    # --- Notion connector (ADR-0019 §4, issue #1129) ---
    # Optional platform OAuth registration for Notion public integrations.
    # Blank defaults let local/deployed stacks without Notion configured boot cleanly.
    notion_oauth_client_id: str = Field(default="", alias="NOTION_OAUTH_CLIENT_ID")
    notion_oauth_client_secret: str = Field(default="", alias="NOTION_OAUTH_CLIENT_SECRET")
    # --- Jira Cloud connector (issue #1128, ADR-0019) ---
    # Optional deployment-level Atlassian OAuth 2.0 (3LO) app registration.
    jira_oauth_client_id: str = Field(default="", alias="JIRA_OAUTH_CLIENT_ID")
    jira_oauth_client_secret: str = Field(default="", alias="JIRA_OAUTH_CLIENT_SECRET")
    # --- HubSpot connector (issue #1154, ADR-0019) ---
    # Optional deployment-level HubSpot OAuth 2.0 app registration.
    hubspot_oauth_client_id: str = Field(default="", alias="HUBSPOT_OAUTH_CLIENT_ID")
    hubspot_oauth_client_secret: str = Field(default="", alias="HUBSPOT_OAUTH_CLIENT_SECRET")
    # --- Box connector (issue #1155, ADR-0019) ---
    # Optional deployment-level Box OAuth 2.0 app registration.
    box_oauth_client_id: str = Field(default="", alias="BOX_OAUTH_CLIENT_ID")
    box_oauth_client_secret: str = Field(default="", alias="BOX_OAUTH_CLIENT_SECRET")
    # Per-file download size cap for the Box connector (bytes). Files over the
    # cap are skipped and counted in sync health, never truncated.
    box_fetch_max_bytes: int = Field(default=20 * 1024 * 1024, ge=1, alias="BOX_FETCH_MAX_BYTES")
    # --- Asana connector (issue #1157, ADR-0019) ---
    # Optional deployment-level Asana OAuth 2.0 app registration. Blank defaults
    # allow deployments without Asana enabled to boot cleanly.
    asana_oauth_client_id: str = Field(default="", alias="ASANA_OAUTH_CLIENT_ID")
    asana_oauth_client_secret: str = Field(default="", alias="ASANA_OAUTH_CLIENT_SECRET")
    # Per-attachment download size cap for the Asana connector (bytes).
    asana_fetch_max_bytes: int = Field(
        default=20 * 1024 * 1024, ge=1, alias="ASANA_FETCH_MAX_BYTES"
    )
    # --- Figma connector (Issue #1162, ADR-0019) ---
    # Optional deployment-level Figma OAuth 2.0 app registration. Blank defaults
    # allow deployments without Figma enabled to boot cleanly.
    figma_oauth_client_id: str = Field(default="", alias="FIGMA_OAUTH_CLIENT_ID")
    figma_oauth_client_secret: str = Field(default="", alias="FIGMA_OAUTH_CLIENT_SECRET")
    # --- GitHub connector (issue #1126, ADR-0019) ---
    # Optional deployment-level GitHub OAuth app registration. Blank defaults
    # allow deployments without GitHub enabled to boot cleanly.
    github_oauth_client_id: str = Field(default="", alias="GITHUB_OAUTH_CLIENT_ID")
    github_oauth_client_secret: str = Field(default="", alias="GITHUB_OAUTH_CLIENT_SECRET")
    # Per-file blob size cap for the GitHub connector (bytes). Oversized or
    # binary files are skipped and counted in sync health, never truncated.
    github_fetch_max_bytes: int = Field(
        default=1 * 1024 * 1024, ge=1, alias="GITHUB_FETCH_MAX_BYTES"
    )
    # --- Bitbucket Cloud connector (issue #1160, ADR-0019) ---
    # Optional deployment-level Bitbucket OAuth 2.0 consumer registration.
    # Blank defaults allow deployments without Bitbucket enabled to boot cleanly.
    bitbucket_oauth_client_id: str = Field(default="", alias="BITBUCKET_OAUTH_CLIENT_ID")
    bitbucket_oauth_client_secret: str = Field(default="", alias="BITBUCKET_OAUTH_CLIENT_SECRET")
    # Per-file source download size cap for the Bitbucket connector (bytes).
    # Oversized or binary files are skipped and counted in sync health.
    bitbucket_fetch_max_bytes: int = Field(
        default=1 * 1024 * 1024, ge=1, alias="BITBUCKET_FETCH_MAX_BYTES"
    )
    # --- Dropbox Business connector (issue #1156, ADR-0019) ---
    # Optional deployment-level Dropbox OAuth 2.0 app registration. Blank
    # defaults allow deployments without Dropbox enabled to boot cleanly.
    dropbox_oauth_client_id: str = Field(default="", alias="DROPBOX_OAUTH_CLIENT_ID")
    dropbox_oauth_client_secret: str = Field(default="", alias="DROPBOX_OAUTH_CLIENT_SECRET")
    # Per-file download/export size cap for the Dropbox connector (bytes).
    # Oversized files are skipped and counted in sync health, never truncated.
    dropbox_fetch_max_bytes: int = Field(
        default=20 * 1024 * 1024, ge=1, alias="DROPBOX_FETCH_MAX_BYTES"
    )
    # --- Slack connector (ADR-0019, issue #1125) ---
    # Optional deployment-level Slack OAuth app registration (blank defaults let
    # deployments without Slack enabled boot without credentials).
    slack_oauth_client_id: str = Field(default="", alias="SLACK_OAUTH_CLIENT_ID")
    slack_oauth_client_secret: str = Field(default="", alias="SLACK_OAUTH_CLIENT_SECRET")
    # Per-attachment download size cap for the Slack connector (bytes). Files
    # over the cap are skipped and counted in sync health, never truncated.
    slack_fetch_max_bytes: int = Field(
        default=20 * 1024 * 1024, ge=1, alias="SLACK_FETCH_MAX_BYTES"
    )
    # --- ServiceNow connector (issue #1158, ADR-0019) ---
    # Optional deployment-level ServiceNow instance host (<instance>.service-now.com)
    # and OAuth 2.0 app registration. Blank defaults allow deployments without
    # ServiceNow enabled to boot cleanly.
    servicenow_instance_host: str = Field(default="", alias="SERVICENOW_INSTANCE_HOST")
    servicenow_oauth_client_id: str = Field(default="", alias="SERVICENOW_OAUTH_CLIENT_ID")
    servicenow_oauth_client_secret: str = Field(default="", alias="SERVICENOW_OAUTH_CLIENT_SECRET")
    # Mirrored-ACL freshness window (ADR-0019 §2, spec 0004 §2.2): a mirrored
    # ACL older than this is DENIED at retrieval — a stalled sync progressively
    # hides connector content rather than serving stale rights. This is also the
    # recorded worst-case revocation-to-enforcement bound.
    connector_acl_max_age_hours: int = Field(default=24, ge=1, alias="CONNECTOR_ACL_MAX_AGE_HOURS")
    # Periodic connector sync-poll interval (ADR-0019 §3 cadence): the Beat
    # enqueues a sync for every connected managed source this often, through
    # the existing per-tenant rate-limited enqueue seam.
    connector_sync_interval_minutes: int = Field(
        default=60, ge=1, alias="CONNECTOR_SYNC_INTERVAL_MINUTES"
    )
    # How long a connector document may sit pending/processing before the sync
    # poll re-drives its ingestion (ADR-0019 §3 recovery): a worker that dies
    # between a page's commit and its post-commit ingestion leaves a `pending`
    # row with no chunks that the advanced cursor will never revisit. Must
    # comfortably exceed a normal ingestion run so an in-flight document is
    # never re-driven needlessly (the task is idempotent either way).
    connector_ingest_recovery_minutes: int = Field(
        default=30, ge=1, alias="CONNECTOR_INGEST_RECOVERY_MINUTES"
    )
    # Upper bound on documents one recovery sweep re-drives (bounded fan-out).
    connector_ingest_recovery_batch: int = Field(
        default=200, ge=1, alias="CONNECTOR_INGEST_RECOVERY_BATCH"
    )
    # The per-source sync lease (#476): one run owns a source at a time. A live
    # run renews it every third of this interval, so it only has to outlast a
    # stalled event loop, not a whole sync; a crashed worker's lease lapses
    # after it and the next run takes the source over. Must comfortably exceed
    # worker clock skew (expiry is compared on the claimer's clock).
    connector_sync_lease_seconds: int = Field(
        default=900, ge=30, alias="CONNECTOR_SYNC_LEASE_SECONDS"
    )

    @field_validator("access_token_ttl_seconds")
    @classmethod
    def _cap_access_ttl(cls, value: int) -> int:
        """Enforce the spec 0004 §2.3 ceiling: access tokens are <= 15 minutes."""
        if value <= 0 or value > 900:
            raise ValueError("ACCESS_TOKEN_TTL_SECONDS must be in (0, 900] (spec 0004 §2.3)")
        return value

    # --- Datastores / infra (required: misconfig should fail fast) ---
    database_url: str = Field(alias="DATABASE_URL")
    # Privileged schema-owner DSN used ONLY by Alembic migrations and role
    # bootstrap (#131). Kept optional so offline tests and runtime-only pods
    # (which should never hold owner credentials) omit it; when unset, Alembic
    # falls back to ``database_url`` via :attr:`effective_migration_database_url`.
    migration_database_url: str | None = Field(
        default=None, alias="MIGRATION_DATABASE_URL", repr=False
    )

    @field_validator("migration_database_url", mode="before")
    @classmethod
    def _normalize_migration_database_url(cls, value: object) -> object:
        """Treat a blank env override (e.g. worker compose env) as unset."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @property
    def effective_migration_database_url(self) -> str:
        """Database URL for DDL/migrations (owner DSN if configured, else runtime DSN)."""
        return self.migration_database_url or self.database_url

    direct_query_actor: QueryCeiling = QueryCeiling()
    direct_query_tenant: QueryCeiling = QueryCeiling(concurrency=8, queue=16)
    direct_query_actor_daily: int = Field(default=500, ge=1, le=100000)
    direct_query_tenant_daily: int = Field(default=10000, ge=1, le=100000)
    direct_postgres_targets: tuple[DirectPostgresTarget, ...] = Field(
        default=(), alias="DIRECT_POSTGRES_TARGETS", repr=False
    )
    direct_warehouse_targets: tuple[DirectWarehouseTarget, ...] = Field(
        default=(), alias="DIRECT_WAREHOUSE_TARGETS", max_length=100, repr=False
    )
    warehouse_allowed_regions: dict[str, tuple[str, ...]] = Field(
        default_factory=dict, alias="WAREHOUSE_ALLOWED_REGIONS", repr=False
    )
    database_catalog_policies: tuple[DatabaseCatalogPolicy, ...] = Field(
        default=(), alias="DATABASE_CATALOG_POLICIES", max_length=100, repr=False
    )

    @model_validator(mode="after")
    def _database_catalog_aliases(self) -> Self:
        aliases = [target.alias for target in self.direct_postgres_targets]
        aliases.extend(target.alias for target in self.direct_warehouse_targets)
        aliases.extend(policy.policy_alias for policy in self.database_catalog_policies)
        if len(set(aliases)) != len(aliases):
            raise ValueError("Database source and catalog policy aliases must be distinct.")
        return self

    @field_validator("direct_postgres_targets")
    @classmethod
    def _direct_postgres_target_aliases(
        cls, targets: tuple[DirectPostgresTarget, ...]
    ) -> tuple[DirectPostgresTarget, ...]:
        if len({target.alias for target in targets}) != len(targets):
            raise ValueError("Direct PostgreSQL target aliases must be unique.")
        return targets

    @field_validator("direct_warehouse_targets")
    @classmethod
    def _direct_warehouse_target_aliases(
        cls, targets: tuple[DirectWarehouseTarget, ...]
    ) -> tuple[DirectWarehouseTarget, ...]:
        if len({target.alias for target in targets}) != len(targets):
            raise ValueError("Direct cloud warehouse target aliases must be unique.")
        return targets

    # Authenticated denials must survive the request rollback without ever
    # re-entering/committing the caller's pool transaction (#579, R1-001).  The
    # durable-audit engine therefore owns a small bounded pool over the same
    # database.  Pool acquisition and the complete bind/write/commit operation
    # are independently bounded so a degraded audit store fails closed promptly.
    audit_db_pool_size: int = Field(default=4, ge=1, le=64, alias="AUDIT_DB_POOL_SIZE")
    audit_db_pool_timeout_seconds: float = Field(
        default=2.0, gt=0, le=30, alias="AUDIT_DB_POOL_TIMEOUT_SECONDS"
    )
    audit_db_operation_timeout_seconds: float = Field(
        default=5.0, gt=0, le=60, alias="AUDIT_DB_OPERATION_TIMEOUT_SECONDS"
    )
    redis_url: str = Field(alias="REDIS_URL")
    celery_broker_url: str = Field(alias="CELERY_BROKER_URL")
    celery_result_backend: str = Field(alias="CELERY_RESULT_BACKEND")

    # --- Object storage (S3 / MinIO) ---
    s3_endpoint_url: str = Field(alias="S3_ENDPOINT_URL")
    s3_access_key: str = Field(alias="S3_ACCESS_KEY")
    s3_secret_key: str = Field(alias="S3_SECRET_KEY")
    s3_bucket: str = Field(alias="S3_BUCKET")
    # Browser-reachable base URL used ONLY for minting presigned URLs (#241).
    # SigV4 binds the signature to the Host header, so presigning must happen
    # against the URL the client will actually fetch — inside compose that
    # differs from the in-network S3_ENDPOINT_URL (http://minio:9000 internally
    # vs the published host port from a browser). Unset ⇒ presign against
    # S3_ENDPOINT_URL (single-network deployments where one URL serves both).
    s3_public_endpoint_url: str | None = Field(default=None, alias="S3_PUBLIC_ENDPOINT_URL")

    # --- Upload sandbox (CC-12 / issue #22) ---
    # TTL for presigned PUT/GET URLs. Short by design: a leaked URL expires fast,
    # and the actual transfer still goes directly to/from storage, not through
    # the API process (AC-3).
    s3_presign_ttl_seconds: int = Field(default=900, alias="S3_PRESIGN_TTL_SECONDS")
    # Browser/storage data-plane CORS. Credentials are never sent to storage.
    # S3 providers normally accept PutBucketCors at bootstrap. OSS MinIO uses a
    # process-level allow-list instead, so Compose explicitly marks that setting
    # externally managed after wiring the same origin set into the MinIO service.
    s3_cors_allowed_origins: Annotated[frozenset[str], NoDecode] = Field(
        default=frozenset({"http://localhost:47180", "http://127.0.0.1:47180"}),
        alias="S3_CORS_ALLOWED_ORIGINS",
    )
    s3_cors_managed_externally: bool = Field(default=False, alias="S3_CORS_MANAGED_EXTERNALLY")
    # AWS-compatible stores install AbortIncompleteMultipartUpload through the
    # bucket lifecycle API. Community MinIO does not implement that lifecycle
    # action, so Compose runs a pinned ``mc rm --incomplete --older-than``
    # reaper and explicitly declares the cleanup mechanism external here.
    s3_incomplete_multipart_cleanup_managed_externally: bool = Field(
        default=False,
        alias="S3_INCOMPLETE_MULTIPART_CLEANUP_MANAGED_EXTERNALLY",
    )
    upload_part_size_bytes: int = Field(
        default=8 * 1024 * 1024,
        ge=5 * 1024 * 1024,
        alias="UPLOAD_PART_SIZE_BYTES",
    )
    upload_max_parts: int = Field(default=10_000, ge=1, le=10_000, alias="UPLOAD_MAX_PARTS")
    upload_sign_batch_size: int = Field(
        # Frozen wire contract + browser uploader both page at 100. This cannot
        # be deploy-tuned lower without advertising the value on the session.
        default=100,
        ge=100,
        le=100,
        alias="UPLOAD_SIGN_BATCH_SIZE",
    )
    upload_session_ttl_seconds: int = Field(
        default=24 * 60 * 60, ge=60, alias="UPLOAD_SESSION_TTL_SECONDS"
    )
    upload_incomplete_lifecycle_days: int = Field(
        default=2,
        ge=1,
        le=365,
        alias="UPLOAD_INCOMPLETE_LIFECYCLE_DAYS",
    )
    upload_janitor_interval_seconds: int = Field(
        default=15 * 60, ge=60, alias="UPLOAD_JANITOR_INTERVAL_SECONDS"
    )
    upload_janitor_batch_size: int = Field(
        default=100, ge=1, le=1000, alias="UPLOAD_JANITOR_BATCH_SIZE"
    )
    # Hard upper bound on a single uploaded object (bytes). Default 50 MiB.
    # Validated before storing so an over-limit upload is a typed 4xx, never a
    # silent drop or a 500 (AC-4 / AC-6).
    max_upload_bytes: int = Field(default=50 * 1024 * 1024, alias="MAX_UPLOAD_BYTES")
    max_media_upload_bytes: int = Field(
        default=5 * 1024 * 1024 * 1024, ge=1, alias="MAX_MEDIA_UPLOAD_BYTES"
    )
    # Allowlisted upload content-types (AC-4). The declared type is checked
    # against this set before storing. NOTE: a client-declared content-type is
    # not a security guarantee — sniffing/parsing-sandbox hardening is CC-5/OD-4,
    # fenced OUT of #22. Comma-separated override via UPLOAD_ALLOWED_CONTENT_TYPES.
    upload_allowed_content_types: Annotated[frozenset[str], NoDecode] = Field(
        default=frozenset(
            {
                "application/pdf",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",  # docx
                "application/vnd.openxmlformats-officedocument.presentationml.presentation",  # pptx
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",  # xlsx
                "text/plain",
                "text/markdown",
                "audio/wav",
                "audio/x-wav",
                "audio/mpeg",
                "audio/mp4",
                "audio/aac",
                "audio/flac",
                "audio/ogg",
                "audio/webm",
                "video/mp4",
                "video/webm",
            }
        ),
        alias="UPLOAD_ALLOWED_CONTENT_TYPES",
    )

    @field_validator("upload_allowed_content_types", mode="before")
    @classmethod
    def _split_content_types(cls, value: object) -> object:
        """Accept a comma-separated env string as the content-type allowlist."""
        return _string_set(value)

    @field_validator("s3_cors_allowed_origins", mode="before")
    @classmethod
    def _split_s3_cors_origins(cls, value: object) -> object:
        return _string_set(value)

    # --- Artifact store (CC-12 / issue #208) --------------------------------
    # Files agents/runs *produce* (distinct from uploaded documents): stored via
    # the same ObjectStore under an ``artifacts/`` prefix, but with their own cap
    # and a distinct allowlist (agent output includes formats that are not
    # ingestible documents, while document uploads now also include media).
    # Hard upper bound on a single produced artifact (bytes). Default 50 MiB.
    # Validated before storing so an over-cap artifact is a typed 422, never a
    # silent drop or a 500 (#208 AC-2).
    max_artifact_bytes: int = Field(default=50 * 1024 * 1024, alias="MAX_ARTIFACT_BYTES")
    # Allowlisted artifact content-types (#208 AC-2):
    # csv/json/png/svg/xlsx/docx/pptx/md/txt/html — the formats a file-writing
    # tool or code sandbox typically emits. The declared type is checked against
    # this set before storing (a client-declared type is a usability/allowlist
    # check, not a security guarantee — sniffing is fenced OUT, OD-4). Comma-
    # separated override via ARTIFACT_ALLOWED_CONTENT_TYPES.
    artifact_allowed_content_types: Annotated[frozenset[str], NoDecode] = Field(
        default=frozenset(
            {
                "text/csv",
                "application/json",
                "image/png",
                "image/svg+xml",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",  # xlsx
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",  # docx
                "application/vnd.openxmlformats-officedocument.presentationml.presentation",  # pptx
                "text/markdown",
                "text/plain",
                "text/html",
            }
        ),
        alias="ARTIFACT_ALLOWED_CONTENT_TYPES",
    )
    # Default retention window for a produced artifact, in days. NULL/absent (the
    # default) ⇒ **keep** (no expiry); a positive value stamps
    # ``retention_expires_at = created_at + N days`` at creation, and the retention
    # janitor (``app.tasks.artifact_retention``) may purge rows past it. Kept
    # config, not a literal at the call site (backend/AGENTS.md).
    artifact_retention_days: int | None = Field(default=None, alias="ARTIFACT_RETENTION_DAYS")

    @field_validator("artifact_allowed_content_types", mode="before")
    @classmethod
    def _split_artifact_content_types(cls, value: object) -> object:
        """Accept a comma-separated env string as the artifact content-type allowlist."""
        return _string_set(value)

    # --- Per-tenant application logo (admin branding) -----------------------
    # A tenant ADMIN uploads a brand mark that replaces the default "Lumen /
    # Copilot" wordmark in the app shell for every user of that tenant. Stored via
    # the same ObjectStore as uploads/artifacts (its own small cap + a tight
    # image-only allowlist), the object key persisted on the ``tenants`` row. A
    # logo is chrome, not a document, so it gets a much smaller cap. The declared
    # type is checked against this set before storing (a client-declared type is a
    # usability/allowlist check, not a security guarantee — sniffing is fenced OUT,
    # OD-4). Hard upper bound on a single logo (bytes). Default 1 MiB.
    max_logo_bytes: int = Field(default=1 * 1024 * 1024, alias="MAX_LOGO_BYTES")
    # Allowlisted logo content-types: the raster + vector marks a browser renders
    # inline. Comma-separated override via LOGO_ALLOWED_CONTENT_TYPES.
    logo_allowed_content_types: Annotated[frozenset[str], NoDecode] = Field(
        default=frozenset({"image/png", "image/jpeg", "image/svg+xml"}),
        alias="LOGO_ALLOWED_CONTENT_TYPES",
    )

    @field_validator("logo_allowed_content_types", mode="before")
    @classmethod
    def _split_logo_content_types(cls, value: object) -> object:
        """Accept a comma-separated env string as the logo content-type allowlist."""
        return _string_set(value)

    @field_validator("artifact_retention_days")
    @classmethod
    def _artifact_retention_days_positive(cls, value: int | None) -> int | None:
        """A retention window must be positive when set; ``None`` = keep forever.

        A zero/negative window would either purge every artifact immediately or be
        meaningless, so a misconfiguration fails fast at startup rather than
        silently deleting agent output (#208).
        """
        if value is not None and value <= 0:
            raise ValueError("ARTIFACT_RETENTION_DAYS must be a positive number of days, or unset")
        return value

    # Legacy produced-artifact delivery knob only (#208/#242). Uploaded document
    # content is retired from v1 and uses the v2 signed-capability endpoint.
    # True redirects artifact bytes to storage; false streams artifacts inline.
    document_content_redirect: bool = Field(default=True, alias="DOCUMENT_CONTENT_REDIRECT")
    # Cap on the extracted text served by GET /documents/{id}/text (#244), in
    # UTF-8 bytes. The viewer needs readable text, not an unbounded payload —
    # an over-cap document is cut at a character boundary and flagged
    # ``truncated`` so the UI says so honestly. Default 2 MiB.
    document_text_max_bytes: int = Field(default=2 * 1024 * 1024, alias="DOCUMENT_TEXT_MAX_BYTES")
    # Bounded full-read summaries of one document (spec 0057, #981). The model
    # reads ordered chunks in windows of at most WINDOW_CHARS characters; reading
    # stops at MAX_CHUNKS chunks, MAX_WINDOWS map calls or TIMEOUT_SECONDS for the
    # whole request, and everything unread is reported as uncovered — never
    # claimed. MAX_TOKENS caps each model output; CONCURRENCY caps parallel calls.
    document_summary_max_chunks: int = Field(
        default=400, ge=1, le=5000, alias="DOCUMENT_SUMMARY_MAX_CHUNKS"
    )
    document_summary_window_chars: int = Field(
        default=12_000, ge=500, le=200_000, alias="DOCUMENT_SUMMARY_WINDOW_CHARS"
    )
    document_summary_max_windows: int = Field(
        default=12, ge=1, le=100, alias="DOCUMENT_SUMMARY_MAX_WINDOWS"
    )
    document_summary_max_tokens: int = Field(
        default=800, ge=1, le=8000, alias="DOCUMENT_SUMMARY_MAX_TOKENS"
    )
    document_summary_timeout_seconds: float = Field(
        default=90.0, gt=0, le=600.0, alias="DOCUMENT_SUMMARY_TIMEOUT_SECONDS"
    )
    document_summary_concurrency: int = Field(
        default=4, ge=1, le=16, alias="DOCUMENT_SUMMARY_CONCURRENCY"
    )

    # --- OpenSearch — the single retrieval store (ADR-0010) ---
    # BM25 lexical + kNN vectors in one engine behind ``app/search/``. Inside
    # compose the URL is the service name (``.env``); the default targets the
    # compose-mapped HOST port so dev/tests outside the containers reach the same
    # engine. An unreachable engine fails retrieval CLOSED (503), never an
    # unfiltered fallback.
    opensearch_url: str = Field(default="http://localhost:47186", alias="OPENSEARCH_URL")
    # A vector field's dimension cannot be changed in-place.  The v2 index is a
    # lossless cut-over target; the old lumen-chunks index remains available for
    # rollback until the controlled re-embedding run is verified.
    opensearch_index: str = Field(default="lumen-chunks-v2", alias="OPENSEARCH_INDEX")
    # 30s default (#258): bulk writes carry ~20KB-per-chunk embedding payloads
    # and kNN graph insertion is not instant; 10s proved too tight for real
    # batches on a laptop-sized single node. Queries stay far below this.
    opensearch_timeout_seconds: float = Field(default=30.0, alias="OPENSEARCH_TIMEOUT_SECONDS")
    # Basic-auth credentials for secured deployments; blank (the local default,
    # security plugin disabled) sends no Authorization header.
    opensearch_username: str = Field(default="", alias="OPENSEARCH_USERNAME")
    opensearch_password: str = Field(default="", alias="OPENSEARCH_PASSWORD")

    # --- LLM gateway (LiteLLM -> OpenRouter first; key may be blank) ---
    direct_promote: bool = Field(default=False, alias="LUMEN_DIRECT_PROMOTE")
    direct_openai_key: SecretStr = Field(
        default=SecretStr(""), alias="LUMEN_DIRECT_OPENAI_KEY", repr=False, exclude=True
    )
    direct_anthropic_key: SecretStr = Field(
        default=SecretStr(""), alias="LUMEN_DIRECT_ANTHROPIC_KEY", repr=False, exclude=True
    )
    direct_google_key: SecretStr = Field(
        default=SecretStr(""), alias="LUMEN_DIRECT_GOOGLE_KEY", repr=False, exclude=True
    )
    direct_chat_models: Annotated[tuple[str, ...], NoDecode] = Field(
        default=(), alias="LUMEN_DIRECT_CHAT_MODELS"
    )

    @field_validator("direct_chat_models", mode="before")
    @classmethod
    def _parse_direct_chat(cls, value: object) -> object:
        if isinstance(value, str):
            return json.loads(value) if value.strip() else ()
        return value

    def direct_key(self, vendor: str) -> SecretStr:
        return {
            "openai": self.direct_openai_key,
            "anthropic": self.direct_anthropic_key,
            "google": self.direct_google_key,
        }[vendor]

    @model_validator(mode="after")
    def _check_direct_models(self) -> Self:
        if self.llm_embedding_model.lower().startswith("direct/"):
            raise ValueError("A direct chat route cannot provide embeddings.")
        if len(set(self.direct_chat_models)) != len(self.direct_chat_models):
            raise ValueError("Duplicate direct chat route.")
        direct: list[ChatModelSetting] = []
        for route in self.direct_chat_models:
            if route not in DIRECT_CHAT_CATALOG:
                raise ValueError("Unsupported direct chat route.")
            vendor = route.split("/")[1]
            key = self.direct_key(vendor).get_secret_value()
            if not key.strip() or not key.isascii() or not key.isprintable() or key.strip() != key:
                raise ValueError("A selected direct chat provider requires a dedicated credential.")
            label, tier = DIRECT_CHAT_CATALOG[route]
            direct.append(
                ChatModelSetting(
                    id=route,
                    label=label,
                    provider=vendor,
                    tier=tier,
                    is_default=not direct,
                    description="Direct API",
                )
            )
        for name in [self.llm_model, *(m.id for m in self.chat_model_registry)]:
            if name.lower().startswith("direct/") and name not in self.direct_chat_models:
                raise ValueError("Direct model is missing from the active deployment profile.")
        if direct and (
            self.direct_promote or self.chat_model_registry == _DEFAULT_CHAT_MODEL_REGISTRY
        ):
            carry = [
                m.model_copy(update={"is_default": False})
                for m in self.chat_model_registry
                if m.id not in self.direct_chat_models
                and (self.openrouter_api_key.strip() or not m.id.startswith("openrouter/"))
            ]
            prior = next(m.id for m in self.chat_model_registry if m.is_default)
            if not self.chat_summary_model and any(m.id == prior for m in carry):
                # Do not opt background compaction into a paid chat experiment.
                self.chat_summary_model = prior
            self.chat_model_registry = tuple(direct + carry)
        return self

    openrouter_api_key: str = Field(default="", alias="OPENROUTER_API_KEY")
    # OpenRouter speech-to-text adapter (ADR-0023's narrow LiteLLM exception).
    transcription_model: str = Field(default="x-ai/grok-stt-1.0", alias="TRANSCRIPTION_MODEL")
    transcription_base_url: str = Field(
        default="https://openrouter.ai/api/v1", alias="TRANSCRIPTION_BASE_URL"
    )
    transcription_timeout_seconds: float = Field(
        default=60.0, gt=0, le=300, alias="TRANSCRIPTION_TIMEOUT_SECONDS"
    )
    transcription_chunk_seconds: int = Field(
        default=600, ge=1, le=600, alias="TRANSCRIPTION_CHUNK_SECONDS"
    )
    transcription_chunk_overlap_seconds: int = Field(
        default=1, ge=1, le=60, alias="TRANSCRIPTION_CHUNK_OVERLAP_SECONDS"
    )
    transcription_provider_options_json: dict[str, object] = Field(
        default_factory=lambda: dict[str, object](diarize=True),
        alias="TRANSCRIPTION_PROVIDER_OPTIONS_JSON",
    )
    transcription_require_diarization: bool = Field(
        default=True, alias="TRANSCRIPTION_REQUIRE_DIARIZATION"
    )
    media_max_duration_seconds: int = Field(
        default=8 * 60 * 60, ge=1, alias="MEDIA_MAX_DURATION_SECONDS"
    )
    ffmpeg_path: str = Field(default="ffmpeg", min_length=1, alias="FFMPEG_PATH")
    ffprobe_path: str = Field(default="ffprobe", min_length=1, alias="FFPROBE_PATH")

    @model_validator(mode="after")
    def _validate_transcription_chunk_overlap(self) -> Settings:
        if self.transcription_chunk_overlap_seconds >= self.transcription_chunk_seconds:
            raise ValueError(
                "TRANSCRIPTION_CHUNK_OVERLAP_SECONDS must be smaller than "
                "TRANSCRIPTION_CHUNK_SECONDS"
            )
        return self

    # The gateway FALLBACK model for callers that pass ``model=None`` to
    # ``LLMGateway`` (in practice only ``SearchService._direct_answer``, the
    # optional cited direct answer on /search). This is NOT the chat default and
    # tuning it does NOT speed up chat: the grounded chat answer resolves its
    # model from the picker registry's ``is_default`` entry
    # (``ChatService._default_model`` -> ``_DEFAULT_CHAT_MODEL_REGISTRY``, a
    # FAST-tier model since #490), never from ``llm_model``. Kept a distinct
    # value deliberately so the two do not silently conflate (#490 AC-5).
    llm_model: str = Field(default="openrouter/openai/gpt-4o-mini", alias="LLM_MODEL")

    llm_managed_models: tuple[ManagedModelSetting, ...] = Field(
        default=(), alias="LLM_MANAGED_MODELS"
    )
    llm_managed_regions: dict[ManagedProvider, frozenset[str]] = Field(
        default_factory=dict, alias="LLM_MANAGED_REGIONS"
    )
    llm_managed_aws_identity: Literal["web_identity", "container", "instance"] | None = Field(
        default=None, alias="LLM_MANAGED_AWS_IDENTITY"
    )
    llm_managed_azure_tenant_id: UUID | None = Field(
        default=None, alias="LLM_MANAGED_AZURE_TENANT_ID"
    )
    llm_managed_azure_client_id: UUID | None = Field(
        default=None, alias="LLM_MANAGED_AZURE_CLIENT_ID"
    )
    llm_managed_azure_token_file: Path | None = Field(
        default=None, alias="LLM_MANAGED_AZURE_TOKEN_FILE"
    )
    llm_managed_vertex_credential_file: Path | None = Field(
        default=None, alias="LLM_MANAGED_VERTEX_CREDENTIAL_FILE"
    )

    @model_validator(mode="after")
    def _validate_managed_model_ids(self) -> Self:
        if len({route.id for route in self.llm_managed_models}) != len(self.llm_managed_models):
            raise ValueError("LLM_MANAGED_MODELS contains duplicate model IDs")
        return self

    def managed_model(self, model_id: str) -> ManagedModelSetting | None:
        """Return the explicitly registered model or let the gateway deny it."""
        return next((route for route in self.llm_managed_models if route.id == model_id), None)

    @staticmethod
    def managed_identity_has_ambient_override(provider: ManagedProvider) -> bool:
        """Guard pinned LiteLLM's own environment fallbacks before dispatch."""
        keys = {
            "bedrock": (
                "AWS_BEDROCK_RUNTIME_ENDPOINT",
                "AWS_PROFILE_NAME",
                "AWS_ROLE_NAME",
                "AWS_SESSION_NAME",
                "AWS_WEB_IDENTITY_TOKEN",
                "AWS_STS_ENDPOINT",
            ),
            "azure": ("AZURE_API_KEY", "AZURE_OPENAI_API_KEY", "AZURE_AD_TOKEN", "AZURE_API_TYPE"),
            "vertex_ai": (),
        }[provider]
        return any(key in os.environ for key in keys)

    # Embedding model id (issue #32). OpenRouter serves embeddings on an
    # OpenAI-compatible endpoint; LiteLLM's native ``openrouter/`` route for
    # embeddings is unreliable (BerriAI/litellm#17773), so embeddings go through
    # LiteLLM's OpenAI-compatible client pointed at ``llm_embedding_api_base``
    # with the OpenRouter key — chat keeps the native ``openrouter/`` route.
    # Hence the ``openai/<author>/<model>`` form: LiteLLM strips ``openai/`` and
    # sends the provider/model suffix to the configured base.
    llm_embedding_model: str = Field(
        default=CANONICAL_EMBEDDING_MODEL,
        alias="LLM_EMBEDDING_MODEL",
    )
    # Base URL embeddings are sent to (OpenRouter's OpenAI-compatible endpoint).
    # Blank disables the override — use only with a model LiteLLM routes natively.
    llm_embedding_api_base: str = Field(
        default="https://openrouter.ai/api/v1",
        alias="LLM_EMBEDDING_API_BASE",
    )
    # Native output dimension of the canonical model.  The schema remains fixed
    # at this width; a runtime override is allowed only so readiness can reject a
    # mismatched deployment explicitly instead of failing on an insert later.
    llm_embedding_dimensions: int = Field(
        default=CANONICAL_EMBEDDING_DIMENSIONS,
        ge=1,
        alias="LLM_EMBEDDING_DIMENSIONS",
    )
    # --- Local / Air-Gapped LLM profiles (issue #1134) ------------------------
    # When True, refuses unintended external SaaS model/reranker/STT calls fail-
    # closed: only local/private/allowlisted endpoints (Ollama, vLLM, TEI, LAN)
    # may be dispatched. Off by default for cloud/OpenRouter deployments.
    air_gapped_mode: bool = Field(default=False, alias="AIR_GAPPED_MODE")
    air_gapped_allowed_hosts: Annotated[frozenset[str], NoDecode] = Field(
        default=frozenset(
            {
                "localhost",
                "127.0.0.1",
                "::1",
                "ollama",
                "vllm",
                "tei-reranker",
                "host.docker.internal",
            }
        ),
        alias="AIR_GAPPED_ALLOWED_HOSTS",
    )
    # First-class local OpenAI-compatible provider preset (`ollama` | `vllm`).
    # `"none"` preserves the existing OpenRouter/managed/direct routing defaults.
    llm_local_provider: Literal["none", "ollama", "vllm"] = Field(
        default="none", alias="LLM_LOCAL_PROVIDER"
    )
    # Optional base URL override for the local provider (defaults to preset's
    # local endpoint, e.g. http://localhost:11434/v1 for Ollama).
    llm_local_api_base: str = Field(default="", alias="LLM_LOCAL_API_BASE")
    # Optional Bearer API key for an authenticated local Ollama/vLLM gateway.
    llm_local_api_key: SecretStr = Field(
        default=SecretStr(""), alias="LLM_LOCAL_API_KEY", repr=False, exclude=True
    )

    @field_validator("air_gapped_allowed_hosts", mode="before")
    @classmethod
    def _split_air_gapped_allowed_hosts(cls, value: object) -> object:
        return _string_set(value)

    # --- Post-filter cross-encoder retrieval reranker (issue #1134) -----------
    # Applied strictly AFTER INV-2 permission-filtered OpenSearch retrieval +
    # Postgres hydration (can only reorder permitted candidates, never widen).
    # Defaults to `"none"` (`NoopReranker`) — zero network overhead unless opted in.
    reranker_provider: Literal["none", "tei", "cohere", "jina"] = Field(
        default="none", alias="RERANKER_PROVIDER"
    )
    reranker_endpoint: str = Field(default="", alias="RERANKER_ENDPOINT")
    reranker_model: str = Field(default="", alias="RERANKER_MODEL")
    reranker_api_key: SecretStr = Field(
        default=SecretStr(""), alias="RERANKER_API_KEY", repr=False, exclude=True
    )
    reranker_timeout_seconds: float = Field(
        default=2.0, gt=0, le=30.0, alias="RERANKER_TIMEOUT_SECONDS"
    )
    reranker_max_candidates: int = Field(default=20, ge=2, le=100, alias="RERANKER_MAX_CANDIDATES")
    # Opt-in for self-hosted private/loopback/Compose reranker endpoints (e.g.
    # http://tei-reranker:80/rerank). Cloud metadata/link-local remain blocked.
    reranker_allow_private_egress: bool = Field(
        default=False, alias="RERANKER_ALLOW_PRIVATE_EGRESS"
    )
    # Per-request wall-clock budget handed to LiteLLM so a stalled provider
    # surfaces as a typed timeout rather than hanging the caller (AC-4, AC-7).
    # This is the BATCH budget — ingestion, summarisation, headless runs — where a
    # human is not waiting; 60s tolerates a slow-but-alive provider.
    llm_timeout_seconds: float = Field(default=60.0, alias="LLM_TIMEOUT_SECONDS")
    # How long API startup waits for the LiteLLM import warm-up (#845). The
    # lifespan imports LiteLLM once in a worker thread before serving, so no
    # request handler pays the multi-second import on the event loop. Past this
    # bound startup proceeds anyway (the import finishes in the background); a
    # failed import never blocks boot. 0 disables the warm-up (lazy import only).
    llm_warmup_timeout_seconds: float = Field(
        default=60.0, ge=0, alias="LLM_WARMUP_TIMEOUT_SECONDS"
    )
    # The INTERACTIVE per-turn deadline for a live chat answer (#489). A human is
    # waiting, so a single model turn (one streamed completion, including its
    # bounded same-route retries and backoffs) is capped here — a hung/unreachable
    # provider surfaces a typed 503 within this budget instead of stacking the
    # 60s batch timeout across every retry (the ~182s cliff). Enforced at the
    # runtime as an asyncio deadline around the whole resilient turn, so it also
    # catches a provider that connects then stalls mid-stream (which the LiteLLM
    # request timeout does not). Worst case to a typed terminal on an unreachable
    # provider is this budget + the terminal-publish margin, which must stay <= 30s
    # (#489 AC-4). Enforced (BE-7 / R2-8): the accepted maximum is the 30s ceiling
    # MINUS the margin (``_MAX_INTERACTIVE_TIMEOUT_SECONDS`` = 27s), so a deadline
    # set at the boundary still lands the typed terminal under 30s; the runtime then
    # bounds the terminal publish itself by that margin (R2-8), so a stalled Redis
    # pipeline can no longer push the real worst case past the ceiling.
    llm_interactive_timeout_seconds: float = Field(
        default=25.0,
        gt=0,
        le=_MAX_INTERACTIVE_TIMEOUT_SECONDS,
        alias="LLM_INTERACTIVE_TIMEOUT_SECONDS",
    )
    # How many attempts a single interactive turn makes before failing over /
    # terminating (#489): 2 = one retry. The batch/headless path keeps the fuller
    # ladder (3 attempts). Bounded [1, 3]: 1 disables the same-route retry, >3
    # risks stacking beyond the interactive budget.
    llm_interactive_max_attempts: int = Field(
        default=2, ge=1, le=3, alias="LLM_INTERACTIVE_MAX_ATTEMPTS"
    )
    # The wall-clock budget the answer producer bounds TERMINAL publication by on the
    # interactive path (R2-8, #489 AC-4). Publishing the terminal awaits a Redis
    # pipeline (``realtime/backplane.py``) that can stall unbounded; round-1 only
    # RESERVED this margin on top of the per-turn deadline without bounding the
    # publish, so the real worst case to a typed terminal was still unbounded. The
    # runtime now bounds the terminal publish by the time actually left in the
    # producer→terminal budget (``turn deadline + this margin``), degrading to a
    # bounded best-effort re-attempt if it stalls — so the client still gets a typed
    # terminal and the producer never hangs. Defaults to the module constant used
    # for the interactive-deadline ceiling above; the validator below keeps
    # ``interactive_deadline + margin <= 30s`` honest even if this is overridden.
    llm_terminal_publish_margin_seconds: float = Field(
        default=_INTERACTIVE_TERMINAL_PUBLISH_MARGIN_SECONDS,
        gt=0,
        alias="LLM_TERMINAL_PUBLISH_MARGIN_SECONDS",
    )

    @model_validator(mode="after")
    def _interactive_budget_within_worst_case_ceiling(self) -> Settings:
        """Interactive turn budget + terminal-publish margin must fit the ceiling (R2-8).

        The per-turn field bound above already caps the deadline at ``ceiling −
        default margin`` (27s), but the margin is now its own (overridable) setting.
        This cross-field check keeps the <=30s worst-case invariant real even when the
        margin is raised: a config whose ``interactive_deadline + margin`` would let
        the producer→terminal path exceed the 30s ceiling fails fast at boot rather
        than silently overshooting the bound the whole feature promises (#489 AC-4).
        """
        if (
            self.llm_interactive_timeout_seconds + self.llm_terminal_publish_margin_seconds
            > _INTERACTIVE_WORST_CASE_CEILING_SECONDS
        ):
            raise ValueError(
                "LLM_INTERACTIVE_TIMEOUT_SECONDS + LLM_TERMINAL_PUBLISH_MARGIN_SECONDS "
                f"must be <= {_INTERACTIVE_WORST_CASE_CEILING_SECONDS:g}s (#489 AC-4 / "
                "R2-8): the whole producer→terminal path must land a typed terminal "
                "within the interactive worst-case ceiling."
            )
        return self

    # #395 — operational/cost controls for the search path (config-driven per
    # backend/AGENTS.md: limits are never hardcoded at call sites).
    # Query-embedding cache (single-text, default-credential, namespaced calls).
    llm_embed_cache_max_entries: int = Field(default=512, gt=0, alias="LLM_EMBED_CACHE_MAX_ENTRIES")
    llm_embed_cache_ttl_seconds: float = Field(
        default=900.0, gt=0, alias="LLM_EMBED_CACHE_TTL_SECONDS"
    )
    # Output ceiling for the short cited direct answer on /search.
    search_direct_answer_max_tokens: int = Field(
        default=300, gt=0, alias="SEARCH_DIRECT_ANSWER_MAX_TOKENS"
    )
    # Wall-clock latency budgets for GET /api/v1/search (#347). Bounding
    # retrieval + enrichment keeps a stalled embedding/OpenSearch call from
    # hanging the UI indefinitely (fails closed with 503 search_timeout);
    # bounding the optional direct answer independently ensures a slow LLM
    # synthesis degrades gracefully to ranked results rather than blocking them.
    search_timeout_seconds: float = Field(
        default=15.0, gt=0, le=60.0, alias="SEARCH_TIMEOUT_SECONDS"
    )
    search_direct_answer_timeout_seconds: float = Field(
        default=8.0, gt=0, le=30.0, alias="SEARCH_DIRECT_ANSWER_TIMEOUT_SECONDS"
    )
    # How many tool-calling turns the grounded answer runtime may take before it
    # forces a final, tool-free synthesis (issue #148 — the agent loop bound; a
    # "turn" is one streamed completion that may request tools). This is the
    # SYSTEM default; a tenant admin may override it per tenant (``Tenant``
    # ``max_tool_turns``). Kept config, not a literal (backend/AGENTS.md: LLM
    # limits are config). Bounded to the same 1–50 band as the per-tenant
    # override so neither path can disable bounding or explode answer cost.
    chat_max_tool_turns: int = Field(default=20, alias="CHAT_MAX_TOOL_TURNS")
    builtin_skill_versions: dict[str, StrictInt | None] = Field(
        default_factory=dict, alias="BUILTIN_SKILL_VERSIONS"
    )

    @field_validator("chat_max_tool_turns")
    @classmethod
    def _chat_max_tool_turns_in_band(cls, value: int) -> int:
        """Reject a budget outside 1–50: 0/negative disables bounding, >50 risks cost."""
        if not 1 <= value <= 50:
            raise ValueError("CHAT_MAX_TOOL_TURNS must be between 1 and 50 (issue #148)")
        return value

    # Per-request output ceiling for answer and synthesis (#488/#833).
    # A normal length continuation remains inside the cumulative phase ceiling;
    # forced synthesis is one request with no continuation (spec 0028). Zero
    # selects the finite legacy fallback of 1536 rather than disabling bounds.
    chat_answer_max_tokens: int = Field(default=1536, ge=0, alias="CHAT_ANSWER_MAX_TOKENS")

    # Shared per-answer budgets (#574, spec 0028): applied identically to live
    # chat, assistant Test, and headless runs via ``AnswerBudgets``. The wall
    # clock cancels the entire answer, including an in-flight tool/provider;
    # the external cap bounds web+MCP calls
    # per answer (underneath it, the per-tenant rate limits still apply).
    chat_answer_wall_clock_seconds: float = Field(
        default=600.0, gt=0, le=3600, alias="CHAT_ANSWER_WALL_CLOCK_SECONDS"
    )
    chat_cancel_timeout_seconds: float = Field(
        default=30.0, gt=0, le=120, alias="CHAT_CANCEL_TIMEOUT_SECONDS"
    )
    # Configurable approval posture (ADR-0044, #501): defaults to minimum
    # friction (`auto_approve`) while allowing deployment/tenant/user/turn
    # tightening to `confirm_writes` or `confirm_all` at any time.
    approval_mode: ApprovalMode = Field(
        default=ApprovalMode.AUTO_APPROVE,
        alias="APPROVAL_MODE",
    )
    approval_interactive_ttl_seconds: int = Field(
        default=300,
        ge=30,
        le=900,
        alias="APPROVAL_INTERACTIVE_TTL_SECONDS",
    )
    # Knowledge Factory governance posture floor & proposal TTL (ADR-0046 §4.2, #1099).
    knowledge_min_approval_posture: ApprovalMode = Field(
        default=ApprovalMode.AUTO_APPROVE,
        alias="KNOWLEDGE_MIN_APPROVAL_POSTURE",
    )
    knowledge_proposal_ttl_seconds: int = Field(
        default=86_400,
        ge=300,
        le=604_800,
        alias="KNOWLEDGE_PROPOSAL_TTL_SECONDS",
    )
    chat_max_model_calls_per_answer: int = Field(
        default=23, ge=1, le=200, alias="CHAT_MAX_MODEL_CALLS_PER_ANSWER"
    )
    chat_max_external_calls_per_answer: int = Field(
        default=30, ge=1, le=200, alias="CHAT_MAX_EXTERNAL_CALLS_PER_ANSWER"
    )

    # Tool-loop ceilings (#833); one bounded synthesis remains outside these.
    chat_max_tool_calls_per_answer: int = Field(
        default=60, ge=0, alias="CHAT_MAX_TOOL_CALLS_PER_ANSWER"
    )
    chat_max_calls_per_round: int = Field(default=8, ge=1, alias="CHAT_MAX_CALLS_PER_ROUND")
    chat_max_input_tokens_per_answer: int = Field(
        default=500_000, ge=0, alias="CHAT_MAX_INPUT_TOKENS_PER_ANSWER"
    )
    chat_max_output_tokens_per_answer: int = Field(
        default=16_000, ge=0, alias="CHAT_MAX_OUTPUT_TOKENS_PER_ANSWER"
    )
    chat_max_cost_usd_per_answer: Decimal | None = Field(
        default=None, ge=0, allow_inf_nan=False, alias="CHAT_MAX_COST_USD_PER_ANSWER"
    )

    @field_validator(
        "chat_max_tool_calls_per_answer",
        "chat_max_calls_per_round",
        "chat_max_input_tokens_per_answer",
        "chat_max_output_tokens_per_answer",
        mode="before",
    )
    @classmethod
    def _ceiling_is_not_boolean(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Answer ceilings must be numbers, not booleans")
        return value

    # Follow-up suggestions after an answer (spec 0006, #429): one cheap extra
    # completion on the session's resolved route, emitted as event:suggestions.
    # A nicety, so it is config-gated and time-bounded; any failure is a silent
    # skip — an answer never degrades because suggestions did. Count is capped
    # at the contract's ChatSuggestions maxItems (5).
    chat_suggestions_enabled: bool = Field(default=True, alias="CHAT_SUGGESTIONS_ENABLED")
    chat_suggestions_count: int = Field(default=3, ge=1, le=5, alias="CHAT_SUGGESTIONS_COUNT")
    chat_suggestions_timeout_seconds: float = Field(
        default=8.0, gt=0, le=60, alias="CHAT_SUGGESTIONS_TIMEOUT_SECONDS"
    )
    # The model the suggestions completion runs on (#490). A DEDICATED FAST-tier
    # id, not the answer's route: a <=400-token nicety on the critical path must
    # not ride the session's (possibly frontier) model. Empty ⇒ inherit the
    # answer route (the pre-#490 behaviour). Routed like any config id (default
    # OpenRouter credentials); a per-tenant ``provider:`` id is resolved through
    # the same seam chat uses.
    chat_suggestions_model: str = Field(
        default="openrouter/anthropic/claude-haiku-4.5", alias="CHAT_SUGGESTIONS_MODEL"
    )
    # Post-terminal grace window the WS consumer holds a subscription open for a
    # `done(pendingSuggestions=true)` (#489): suggestions are generated AFTER the
    # terminal, so the backplane/relay keep relaying for this bounded window and
    # stop at the first `event:suggestions` OR at grace expiry, whichever comes
    # first. Derived from the suggestions timeout plus a small margin (the extra
    # covers scheduling + the one publish after the completion returns) — it must
    # comfortably outlast a suggestions attempt that runs to its full timeout, or
    # a slow-but-succeeding suggestion would be cut off. Validated below.
    chat_suggestions_grace_seconds: float = Field(
        default=10.0, gt=0, le=90, alias="CHAT_SUGGESTIONS_GRACE_SECONDS"
    )

    @model_validator(mode="after")
    def _suggestions_grace_outlasts_timeout(self) -> Settings:
        """The post-terminal grace must exceed the suggestions timeout (#489).

        A grace shorter than the generation timeout could close the subscription
        before a slow-but-successful suggestion is published — silently dropping
        it. Fail fast at boot rather than lose suggestions intermittently.
        """
        if self.chat_suggestions_grace_seconds <= self.chat_suggestions_timeout_seconds:
            raise ValueError(
                "CHAT_SUGGESTIONS_GRACE_SECONDS must exceed "
                "CHAT_SUGGESTIONS_TIMEOUT_SECONDS (#489): the post-terminal window "
                "has to outlast a suggestions attempt that runs to its full timeout."
            )
        return self

    # Rolling session summary (#416, ADR-0016 §3.2): the async post-answer
    # summarizer. ``keep_messages`` is the verbatim tail never summarized (the
    # last M turns stay word-for-word); ``min_batch`` is how many messages
    # beyond that tail must accumulate before a summarize call is worth its
    # cost (the task no-ops below it). ``summary_model`` pins the summarizer's
    # model. Empty (the default) ⇒ the summarizer uses the DEDICATED FAST-tier
    # default (the registry ``is_default`` id, now FAST — #490) for a config
    # session, so a background compaction task never inherits a frontier answer
    # route; a per-tenant ``provider:`` session still summarizes through its own
    # provider (#446 finding 6). A non-empty value is an explicit override used
    # with config credentials.
    chat_summary_enabled: bool = Field(default=True, alias="CHAT_SUMMARY_ENABLED")
    # #491: summarise EARLIER. The task first folds turns into the summary once
    # ``keep + min_batch`` messages have accumulated. The old 8 + 4 meant the
    # first compaction only fired at >=12 uncovered messages (~turn 7 of a 2-msg
    # /turn session) — by then turn-5 input was already ~2.5x turn-1. Retuned to
    # 4 + 2: the first compaction now fires at >=6 messages (~turn 3), while the
    # verbatim tail still keeps the last 2 full turns (4 messages) word-for-word
    # — the immediate context the model most needs — and older turns roll into
    # the <300-word rolling summary + IDs-only evidence carry-forward. The
    # summariser runs on the dedicated FAST model (#490), so the earlier/smaller
    # batches cost little. Groundedness under this tail is guarded by the
    # compression-regression eval (ADR-0016 §3.2, live).
    chat_summary_keep_messages: int = Field(
        default=4, ge=2, le=50, alias="CHAT_SUMMARY_KEEP_MESSAGES"
    )
    chat_summary_min_batch: int = Field(default=2, ge=1, le=50, alias="CHAT_SUMMARY_MIN_BATCH")
    chat_summary_model: str = Field(default="", alias="CHAT_SUMMARY_MODEL")

    # Prompt caching (ADR-0016 §2, #411): provider cache directives on the
    # answer loop's repeated prefixes (Anthropic cache_control breakpoints /
    # OpenAI prompt_cache_key). A kill-switch, not a tuning knob — off means
    # the exact pre-#411 wire shape everywhere.
    chat_prompt_cache_enabled: bool = Field(default=True, alias="CHAT_PROMPT_CACHE_ENABLED")
    # Dedicated HMAC material; independent of the vault master key (ADR-0016/#763).
    chat_prompt_cache_scope_secret: str = Field(
        default="bHVtZW4tbG9jYWwtZGV2LWNhY2hlLXNjb3BlLTAwMDA=",
        alias="CHAT_PROMPT_CACHE_SCOPE_SECRET",
        repr=False,
    )

    @field_validator("chat_prompt_cache_scope_secret")
    @classmethod
    def _cache_scope_key_is_valid(cls, value: str) -> str:
        try:
            material = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError(
                "CHAT_PROMPT_CACHE_SCOPE_SECRET must be standard padded base64"
            ) from None
        # validate=True permits alternate pad bits. Enforce one spelling so
        # public dev material cannot evade the outside-local equality guard.
        if base64.b64encode(material).decode("ascii") != value:
            raise ValueError("CHAT_PROMPT_CACHE_SCOPE_SECRET must be canonical padded base64")
        if len(material) < 32:
            raise ValueError("CHAT_PROMPT_CACHE_SCOPE_SECRET must decode to at least 32 bytes")
        return value

    @model_validator(mode="after")
    def _cache_scope_dev_key_is_local(self) -> Settings:
        if self.environment != "local" and self.chat_prompt_cache_scope_secret == (
            "bHVtZW4tbG9jYWwtZGV2LWNhY2hlLXNjb3BlLTAwMDA="
        ):
            raise ValueError("CHAT_PROMPT_CACHE_SCOPE_SECRET must be overridden outside local")
        return self

    # Context-assembler budget knobs (ADR-0016 §1, issue #410). The conservative
    # input-window used when the model is unknown to the local model map, and the
    # tokens reserved for the completion. Config, not literals (backend/AGENTS.md).
    # Bounded so a bad value fails at startup, not as a silent guard bypass (#424
    # review, finding 6): a non-positive fallback would floor the budget to a
    # confusing 1-token refusal, and a NEGATIVE headroom would INFLATE the input
    # budget beyond the model's real window — defeating the overflow guard.
    context_fallback_max_input_tokens: int = Field(
        default=100_000, gt=0, alias="CONTEXT_FALLBACK_MAX_INPUT_TOKENS"
    )
    context_output_headroom_tokens: int = Field(
        default=8_000, ge=0, alias="CONTEXT_OUTPUT_HEADROOM_TOKENS"
    )
    # In-answer tool-result compaction knobs (ADR-0016 §3.1, issue #415): the
    # chars of a tool result's real content the digest keeps, and how many results
    # one compaction pass clears (a chunk, so cache invalidation is amortized).
    # Both positive so a bad value fails at startup rather than degrading silently.
    context_compaction_digest_chars: int = Field(
        default=1200, gt=0, alias="CONTEXT_COMPACTION_DIGEST_CHARS"
    )
    context_compaction_chunk_size: int = Field(
        default=4, gt=0, alias="CONTEXT_COMPACTION_CHUNK_SIZE"
    )
    # Proactive compaction is opt-in for deployments whose routes DO NOT cache
    # (ADR-0016 §3.1 amendment #760 / #764). Rewriting superseded results breaks
    # the cached prefix; the saved raw tokens cost more than their cache reads.
    # The budget-threshold reactive path is unchanged. If explicitly enabled,
    # only superseded, cited results may shrink, with every cited snippet kept
    # verbatim and the newest tool group protected (INV-3 / #491).
    context_proactive_compaction_enabled: bool = Field(
        default=False, alias="CONTEXT_PROACTIVE_COMPACTION_ENABLED"
    )
    # How many of one turn's read-only tool calls execute at once (#412,
    # ADR-0016 §5). Each concurrently EXECUTING call briefly opens its own DB
    # session (released before it queues to persist), so this bounds the
    # per-answer draw on the engine pool — keep it under the pool size, and
    # remember concurrent answers each get their own batch. Validated to
    # [1, 16]: 0 would deadlock the batch semaphore, an unbounded value could
    # exhaust the pool; 1 disables fan-out entirely (the genuinely serial
    # pre-#412 path — no batch, no extra sessions, per-call event order).
    chat_tool_concurrency: int = Field(default=4, gt=0, le=16, alias="CHAT_TOOL_CONCURRENCY")

    # Streamed-text coalescing (issue #487). The runtime used to mint ONE
    # envelope per provider chunk, so a long answer's envelope count tracked the
    # provider's tokenisation — each one a backplane round-trip out and a React
    # state commit in. The producer now buffers adjacent chunks of the same kind
    # (answer ``delta`` / ``event:narration``) and flushes on whichever comes
    # first: the character budget or the elapsed-time deadline. It ALWAYS flushes
    # before any other envelope is minted, so ``seq`` stays monotonic on the wire
    # and nothing is reordered behind a terminal. Coalescing changes envelope
    # COUNT, never TEXT: the concatenation of the published deltas is identical
    # to the concatenation of the provider chunks (#148), so the replay list and
    # the live channel still carry byte-identical envelopes (#153).
    #
    # The time budget governs genuinely live streaming (chunks arriving tens of
    # ms apart); the character budget governs a burst (today's answer turn is
    # buffered until it is classified, then replayed at once). ``0`` characters
    # is the kill switch — it restores the exact pre-#487 one-envelope-per-chunk
    # wire shape without a code change. Once an answer has completed a tool
    # round, the first visible answer text of each speculative turn is never
    # held for the deadline (#846). It flushes on arrival, and only the chunks
    # after it coalesce.
    chat_text_coalesce_chars: int = Field(default=160, ge=0, alias="CHAT_TEXT_COALESCE_CHARS")
    chat_text_coalesce_seconds: float = Field(
        default=0.04, ge=0, le=1.0, alias="CHAT_TEXT_COALESCE_SECONDS"
    )

    @model_validator(mode="after")
    def _context_budget_leaves_room(self) -> Settings:
        """The fallback window must leave positive input room after headroom + margin.

        The assembler computes ``budget = fallback − headroom − safety_margin``
        (the margin absorbs tokenizer drift). This rejects a config where that
        derived budget is not strictly positive — e.g. fallback 1025 + headroom
        1024, which passes the field bounds yet floors the budget to 1 and refuses
        even an empty prompt (#424 re-review). The margin is mirrored from
        ``app.llm.context._SAFETY_MARGIN_TOKENS`` (kept in lockstep — both are the
        same 1024-token drift allowance).
        """
        _context_safety_margin = 1024
        derived_budget = (
            self.context_fallback_max_input_tokens
            - self.context_output_headroom_tokens
            - _context_safety_margin
        )
        if derived_budget <= 0:
            raise ValueError(
                "CONTEXT_FALLBACK_MAX_INPUT_TOKENS must exceed "
                "CONTEXT_OUTPUT_HEADROOM_TOKENS by more than the 1024-token safety "
                "margin so a positive input budget remains (issue #410)"
            )
        return self

    # How long (seconds) the app lifespan waits for in-flight answer producers to
    # cancel and drain on shutdown before it stops waiting and proceeds to engine
    # disposal (issue #156). The answer runtime runs off the request as a tracked
    # ``asyncio.Task``; on SIGTERM the lifespan cancels those tasks and awaits them
    # bounded by this budget so a hung/slow answer can no longer block uvicorn's
    # graceful shutdown. Kept config, not a literal at the call site
    # (backend/AGENTS.md). A non-positive value would disable the bound — rejected.
    chat_shutdown_grace_seconds: float = Field(default=10.0, alias="CHAT_SHUTDOWN_GRACE_SECONDS")

    @field_validator("chat_shutdown_grace_seconds")
    @classmethod
    def _chat_shutdown_grace_positive(cls, value: float) -> float:
        """Reject a non-positive grace: 0/negative would disable the shutdown bound."""
        if value <= 0:
            raise ValueError("CHAT_SHUTDOWN_GRACE_SECONDS must be positive (issue #156)")
        return value

    # --- Ingestion (CC-5 / issue #21) ---------------------------------------
    # Chunking is config, not a literal at the call site (backend/AGENTS.md): the
    # target chunk window and the overlap adjacent chunks share, both in
    # characters. Defaults are a reasonable passage size for retrieval; tune per
    # corpus without a code change. Invariant: 0 <= overlap < size (validated).
    ingestion_chunk_size: int = Field(default=1200, alias="INGESTION_CHUNK_SIZE")
    ingestion_chunk_overlap: int = Field(default=200, alias="INGESTION_CHUNK_OVERLAP")
    # How many chunks are embedded per gateway ``embed()`` call. Batching keeps
    # the provider round-trips down (one call per batch instead of per chunk);
    # the gateway sends each batch as a single request preserving order.
    ingestion_embed_batch_size: int = Field(default=64, alias="INGESTION_EMBED_BATCH_SIZE")
    # How many of one document's embed batches may be in flight at once (#848).
    # Batch size stays the provider's batch limit; this only overlaps round-trips
    # (wall-clock ~ batches / concurrency x latency instead of batches x latency).
    # ``1`` = strictly sequential. Lower it for a provider with a tight
    # requests-per-minute quota; it multiplies with worker concurrency.
    ingestion_embed_concurrency: int = Field(
        default=4, ge=1, le=16, alias="INGESTION_EMBED_CONCURRENCY"
    )
    # Celery retry policy for the ingestion task (idempotent, backed off,
    # dead-lettered — backend/AGENTS.md). Max attempts and the base backoff (the
    # task uses exponential backoff capped by Celery's retry_backoff_max).
    ingestion_max_retries: int = Field(default=3, alias="INGESTION_MAX_RETRIES")
    ingestion_retry_backoff_seconds: int = Field(default=5, alias="INGESTION_RETRY_BACKOFF_SECONDS")

    @field_validator("ingestion_chunk_size")
    @classmethod
    def _chunk_size_positive(cls, value: int) -> int:
        """A non-positive chunk window would make ingestion loop/empty — reject."""
        if value <= 0:
            raise ValueError("INGESTION_CHUNK_SIZE must be positive")
        return value

    # --- Connector sync rate limit (ADR-0009 §3, issue #20) -----------------
    # Per-tenant fetch rate limit, enforced at the sync-enqueue boundary
    # (Redis-backed fixed window) so a single tenant cannot make the server fan
    # out unbounded outbound fetches. A sync that would exceed the window is
    # **deferred** (re-enqueued with backoff), never dropped and never surfaced
    # as an HTTP error (the /sources contract is frozen — no 429). The window is
    # ``source_sync_rate_max_per_window`` syncs per ``source_sync_rate_window_seconds``
    # seconds per tenant; a deferred sync re-enqueues after
    # ``source_sync_rate_backoff_seconds`` (bounded by the window).
    source_sync_rate_max_per_window: int = Field(
        default=30, alias="SOURCE_SYNC_RATE_MAX_PER_WINDOW"
    )
    source_sync_rate_window_seconds: int = Field(
        default=60, alias="SOURCE_SYNC_RATE_WINDOW_SECONDS"
    )
    source_sync_rate_backoff_seconds: int = Field(
        default=30, alias="SOURCE_SYNC_RATE_BACKOFF_SECONDS"
    )

    @field_validator(
        "source_sync_rate_max_per_window",
        "source_sync_rate_window_seconds",
        "source_sync_rate_backoff_seconds",
    )
    @classmethod
    def _source_sync_rate_positive(cls, value: int) -> int:
        """A non-positive rate window/limit/backoff would disable bounding — reject.

        The per-tenant fetch rate limit is load-bearing (ADR-0009 §3); a zero or
        negative value would either divide-by-window-zero or make every sync
        defer forever, so misconfiguration must fail fast at startup.
        """
        if value <= 0:
            raise ValueError(
                "SOURCE_SYNC_RATE_* (max/window/backoff) must be positive (ADR-0009 §3)"
            )
        return value

    # --- Web connector outbound identity (ADR-0009 §3, issue #138) -----------
    # Descriptive User-Agent sent on EVERY outbound web-connector fetch. Many
    # sites (e.g. Wikimedia) reject a request that announces no descriptive
    # client with a 4xx error *page*; without a real UA the connector would index
    # that rejection page as if it were the article. Left blank it is filled in
    # below with a version-stamped token + contact URL; override the whole string
    # via WEB_USER_AGENT (e.g. to carry an ops contact for a specific deployment).
    web_user_agent: str = Field(default="", alias="WEB_USER_AGENT")

    @model_validator(mode="after")
    def _default_web_user_agent(self) -> Settings:
        """Fill a descriptive, version-stamped default UA when none is configured.

        A blank ``WEB_USER_AGENT`` (the default) becomes
        ``LumenCopilot/<version> (+<repo-url>)`` so a fresh deploy is already a
        well-behaved client; an explicitly configured value is preserved verbatim.
        """
        if not self.web_user_agent.strip():
            self.web_user_agent = (
                f"LumenCopilot/{self.version} (+https://github.com/k-sandhu/lumen-copilot)"
            )
        return self

    # --- Bounded, goal-directed web imports (spec 0054, issue #958) -----------
    # Deployment hard ceilings for bounded web-import discovery & commit. Any
    # request exceeding these ceilings is rejected fail-closed with 422 (INV-8).
    web_import_max_depth: int = Field(default=3, ge=0, le=5, alias="WEB_IMPORT_MAX_DEPTH")
    web_import_max_pages: int = Field(default=50, ge=1, le=200, alias="WEB_IMPORT_MAX_PAGES")
    web_import_max_bytes_per_page: int = Field(
        default=5 * 1024 * 1024, ge=1024, alias="WEB_IMPORT_MAX_BYTES_PER_PAGE"
    )
    web_import_max_total_bytes: int = Field(
        default=25 * 1024 * 1024, ge=1024, alias="WEB_IMPORT_MAX_TOTAL_BYTES"
    )
    web_import_timeout_seconds: float = Field(
        default=15.0, gt=0, le=60.0, alias="WEB_IMPORT_TIMEOUT_SECONDS"
    )

    # --- Web search (the ``web_search`` agent tool — ADR-0014, issue #219) ----
    # Backs the ``web_search`` tool with self-hosted SearXNG (OSS, no per-query
    # key; ADR-0014 §1) run as a compose service. **Off by default** (governance,
    # ADR-0014 §5): the tool fails closed unless a tenant/deploy explicitly enables
    # web mode here — a disabled deploy returns a tool *result* error, never a
    # crash. The endpoint is an internal service address, so the query leg is a
    # trusted internal hop (distinct from the untrusted result-page fetch, which
    # always goes through the ``connectors/web/fetch.py`` SSRF chokepoint).
    web_search_enabled: bool = Field(default=False, alias="WEB_SEARCH_ENABLED")
    # SearXNG JSON endpoint the adapter queries. Inside compose this is the service
    # name; on the host (tests/dev outside compose) the default targets the
    # compose-mapped host port so a live probe reaches the same engine.
    web_search_endpoint: str = Field(default="http://localhost:47187", alias="WEB_SEARCH_ENDPOINT")
    # Per-request wall-clock budget for the query leg (adapter -> SearXNG). A
    # stalled provider surfaces as a tool timeout, never a hung run.
    web_search_timeout_seconds: float = Field(default=10.0, alias="WEB_SEARCH_TIMEOUT_SECONDS")
    # Default number of results returned when the model does not specify ``k``.
    web_search_default_k: int = Field(default=5, alias="WEB_SEARCH_DEFAULT_K")
    # Hard cap on the requested ``k`` (a hostile/large value is clamped to this).
    web_search_max_k: int = Field(default=10, alias="WEB_SEARCH_MAX_K")
    # How many top result pages to fetch + extract through the SSRF chokepoint for
    # passage-level, cite-worthy text (ADR-0014 §4). ``0`` disables page fetching
    # (snippets only). Each fetched page counts against the per-tenant rate limit.
    web_search_fetch_top_n: int = Field(default=3, alias="WEB_SEARCH_FETCH_TOP_N")
    # Per-tenant rate limit for web search, reusing the Redis fixed-window limiter
    # (``tasks/rate_limit.py``; ADR-0014 §3). Bounds how many search calls one
    # tenant may make per window so a single tenant cannot fan out unbounded
    # outbound requests (search calls + result-page fetches) — a DoS/amplification
    # pivot. An over-budget search is refused as a tool result (throttled), not an
    # HTTP error. Distinct keyspace from the connector-sync limiter.
    web_search_rate_max_per_window: int = Field(default=20, alias="WEB_SEARCH_RATE_MAX_PER_WINDOW")
    web_search_rate_window_seconds: int = Field(default=60, alias="WEB_SEARCH_RATE_WINDOW_SECONDS")

    @field_validator(
        "web_search_default_k",
        "web_search_max_k",
        "web_search_rate_max_per_window",
        "web_search_rate_window_seconds",
    )
    @classmethod
    def _web_search_counts_positive(cls, value: int) -> int:
        """A non-positive k/window/limit would disable bounding — reject (fail fast).

        The per-tenant web-search rate limit is load-bearing (ADR-0014 §3); a zero
        or negative window/limit would make the limiter admit everything or divide
        by a zero window, and a non-positive ``k`` would make a search return
        nothing, so a misconfiguration must fail fast at startup.
        """
        if value <= 0:
            raise ValueError(
                "WEB_SEARCH_* (default_k/max_k/rate max/window) must be positive (ADR-0014)"
            )
        return value

    @field_validator("web_search_fetch_top_n")
    @classmethod
    def _web_search_fetch_top_n_non_negative(cls, value: int) -> int:
        """Result-page fetch count must be >= 0 (``0`` = snippets only, no fetch)."""
        if value < 0:
            raise ValueError("WEB_SEARCH_FETCH_TOP_N must be >= 0 (0 disables page fetching)")
        return value

    # --- MCP client adapter + egress (ADR-0012, issue #225) ------------------
    # The remote MCP client (``app/mcp/``) connects to user-supplied MCP server
    # endpoints, so — like the web connector — every outbound connection is
    # SSRF-guarded and per-tenant rate-limited (ADR-0012 §4). ALL knobs are config,
    # never a literal at the call site (backend/AGENTS.md).
    #
    # Which remote transports the adapter will open. Only the remote transports
    # ship in v1 (ADR-0012 §1); stdio/local-process is deferred behind the
    # code-execution sandbox and is not even a valid value. Comma-separated
    # override; an unknown transport name fails fast at startup.
    mcp_allowed_transports: Annotated[frozenset[str], NoDecode] = Field(
        default=frozenset({"streamable_http", "sse"}),
        alias="MCP_ALLOWED_TRANSPORTS",
    )
    # Per-connect wall-clock budget (adapter -> MCP server). A stalled server
    # surfaces as a contained ``mcp_timeout`` result, never a hung run.
    mcp_connect_timeout_seconds: float = Field(default=15.0, alias="MCP_CONNECT_TIMEOUT_SECONDS")
    # Per-call wall-clock budget for one tool invocation / discovery / probe.
    mcp_call_timeout_seconds: float = Field(default=30.0, alias="MCP_CALL_TIMEOUT_SECONDS")
    # Per-tenant MCP egress rate limit, reusing the Redis fixed-window limiter
    # (``tasks/rate_limit.py``; ADR-0012 §4). Bounds how many MCP connections one
    # tenant may open per window so a single tenant cannot fan out unbounded
    # outbound requests. Over-budget → a contained ``mcp_rate_limited`` result,
    # never an HTTP error. Distinct keyspace from the connector-sync / web-search
    # / run limiters.
    mcp_rate_max_per_window: int = Field(default=30, alias="MCP_RATE_MAX_PER_WINDOW")
    mcp_rate_window_seconds: int = Field(default=60, alias="MCP_RATE_WINDOW_SECONDS")
    # Optional admin endpoint allowlist (ADR-0012 §4 — defence-in-depth). A
    # comma-separated set of permitted MCP endpoint hosts; **empty = no allowlist**
    # (the SSRF guard is the mandatory control). An allowlist only *narrows*
    # (deny-by-default on top of SSRF), never widens — an allowlisted host still
    # passes the full range check. Not required for v1.
    mcp_endpoint_allowlist: Annotated[frozenset[str], NoDecode] = Field(
        default=frozenset(), alias="MCP_ENDPOINT_ALLOWLIST"
    )
    # --- Lumen MCP Server (issue #1131) --------------------------------------
    # Deployment-level kill-switch for exposing Lumen Copilot as a governed
    # read-only remote Streamable-HTTP MCP server (POST /api/v1/mcp). Enabled
    # by default so authenticated users can connect Claude/Cursor/VS Code;
    # set MCP_SERVER_ENABLED=false to refuse all MCP server requests fail-closed.
    mcp_server_enabled: bool = Field(default=True, alias="MCP_SERVER_ENABLED")

    # --- Slack & Microsoft Teams Bot Surface (issue #1132, spec 0054) --------
    # Deployment-level kill-switches, webhook verification material, and
    # workspace-to-tenant bindings for @lumen Slack & Teams bot endpoints.
    slack_bot_enabled: bool = Field(default=True, alias="SLACK_BOT_ENABLED")
    slack_bot_signing_secret: str = Field(default="", alias="SLACK_BOT_SIGNING_SECRET", repr=False)
    slack_bot_replay_window_seconds: int = Field(
        default=300, ge=1, le=300, alias="SLACK_BOT_REPLAY_WINDOW_SECONDS"
    )
    slack_bot_tenant_bindings: Annotated[dict[str, str], NoDecode] = Field(
        default_factory=dict, alias="SLACK_BOT_TENANT_BINDINGS"
    )
    teams_bot_enabled: bool = Field(default=True, alias="TEAMS_BOT_ENABLED")
    teams_bot_app_id: str = Field(default="", alias="TEAMS_BOT_APP_ID")
    teams_bot_jwks_url: str = Field(
        default="https://login.botframework.com/v1/.well-known/keys",
        alias="TEAMS_BOT_JWKS_URL",
    )
    teams_bot_tenant_bindings: Annotated[dict[str, str], NoDecode] = Field(
        default_factory=dict, alias="TEAMS_BOT_TENANT_BINDINGS"
    )
    bot_app_base_url: str = Field(default="", alias="BOT_APP_BASE_URL")

    @field_validator("slack_bot_tenant_bindings", "teams_bot_tenant_bindings", mode="before")
    @classmethod
    def _parse_bot_tenant_bindings(cls, value: object) -> object:
        """Accept a JSON object mapping external workspace/tenant id -> Lumen tenant UUID."""
        if value is None:
            return {}
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return {}
            decoded = json.loads(stripped)
            if not isinstance(decoded, dict):
                raise ValueError("Bot tenant bindings must be a JSON object mapping id -> uuid")
            value = decoded
        if isinstance(value, dict):
            normalized: dict[str, str] = {}
            for ext_id, tenant_raw in value.items():
                key = str(ext_id).strip()
                if not key:
                    raise ValueError("Bot tenant binding key must be non-empty")
                # Validate tenant UUID fail-fast at startup.
                normalized[key] = str(UUID(str(tenant_raw).strip()))
            return normalized
        raise ValueError("Bot tenant bindings must be a mapping of external id -> tenant UUID")

    @property
    def effective_bot_app_base_url(self) -> str:
        """Base UI URL used to construct deep links back to Lumen documents."""
        explicit = self.bot_app_base_url.strip().rstrip("/")
        if explicit:
            return explicit
        parts = urlsplit(self.connector_oauth_frontend_return_url)
        if parts.scheme and parts.netloc:
            return f"{parts.scheme}://{parts.netloc}"
        return self.connector_oauth_frontend_return_url.rstrip("/")

    @field_validator("mcp_allowed_transports", "mcp_endpoint_allowlist", mode="before")
    @classmethod
    def _split_mcp_sets(cls, value: object) -> object:
        """Accept a comma-separated env string for the MCP transport/allowlist sets."""
        return _string_set(value)

    @field_validator("mcp_allowed_transports")
    @classmethod
    def _mcp_transports_known(cls, value: frozenset[str]) -> frozenset[str]:
        """Reject any transport that is not a shipped remote transport (ADR-0012 §1).

        Only ``streamable_http`` / ``sse`` are valid; ``stdio`` (or anything else)
        is deferred and must not be configurable — a misconfiguration fails fast at
        startup rather than letting an unshippable transport be requested.
        """
        allowed = {"streamable_http", "sse"}
        unknown = value - allowed
        if unknown:
            raise ValueError(
                f"MCP_ALLOWED_TRANSPORTS may only contain {sorted(allowed)} "
                f"(remote only, ADR-0012 §1); rejected: {sorted(unknown)}"
            )
        if not value:
            raise ValueError("MCP_ALLOWED_TRANSPORTS must list at least one transport")
        return value

    @field_validator(
        "mcp_connect_timeout_seconds",
        "mcp_call_timeout_seconds",
        "mcp_rate_max_per_window",
        "mcp_rate_window_seconds",
    )
    @classmethod
    def _mcp_bounds_positive(cls, value: float) -> float:
        """A non-positive MCP timeout/rate would disable a bound — reject (fail fast).

        The per-call timeouts and the per-tenant egress rate limit are load-bearing
        (ADR-0012 §4/§7); a zero or negative value would let a call run unbounded or
        make the limiter admit everything, so a misconfiguration fails fast.
        """
        if value <= 0:
            raise ValueError(
                "MCP_CONNECT_TIMEOUT_SECONDS / MCP_CALL_TIMEOUT_SECONDS / MCP_RATE_* "
                "must be positive (ADR-0012 §4/§7)"
            )
        return value

    # --- Dynamic per-tenant scheduler (ADR-0015 §7, issue #236) -------------
    # celery-redbeat rides the EXISTING Redis broker (no new infra): the derived
    # live schedule entries live under this key prefix, and Beat holds a leader lock
    # so only one Beat process fires (safe to run a single ``beat`` service). All
    # config, never a literal at the call site (backend/AGENTS.md).
    redbeat_key_prefix: str = Field(default="lumen:redbeat:", alias="REDBEAT_KEY_PREFIX")
    redbeat_lock_timeout_seconds: int = Field(default=90, alias="REDBEAT_LOCK_TIMEOUT_SECONDS")
    # Per-tenant run enqueue rate cap (ADR-0015 §5) — reuses the Redis fixed-window
    # limiter pattern (``tasks/rate_limit.py``). A tenant cannot flood the worker
    # pool with scheduled/run-now runs: the first N enqueues per window are admitted;
    # beyond the cap a fire is deferred with backoff (never dropped). Distinct
    # keyspace from the connector-sync + web-search limiters.
    run_rate_max_per_window: int = Field(default=60, alias="RUN_RATE_MAX_PER_WINDOW")
    run_rate_window_seconds: int = Field(default=60, alias="RUN_RATE_WINDOW_SECONDS")
    run_rate_backoff_seconds: int = Field(default=30, alias="RUN_RATE_BACKOFF_SECONDS")
    # Per-tenant simultaneous in-flight run cap (ADR-0015 §5): bounds how many runs a
    # single tenant may have ``queued``/``running`` at once so one tenant cannot
    # monopolize the worker pool. A fire that would exceed it is deferred, not
    # dropped. 0 would disable the cap → rejected (fail fast).
    run_max_in_flight_per_tenant: int = Field(default=20, alias="RUN_MAX_IN_FLIGHT_PER_TENANT")
    # How often the digest beat rolls pending low-urgency run deliveries into an
    # in-app digest (ADR-0015 §6, issue #238). A completed run whose schedule opted
    # into a digest lands as a ``pending`` delivery; the periodic sweep marks the
    # batch ``delivered`` so the owner is notified once per window, not per fire. The
    # default is hourly (3600s) — the sweep is idempotent and cheap; the *cadence*
    # (daily/weekly) the schedule opted into is a product notion, this is just how
    # often the beat drains the pending batch. Non-positive would disable batching.
    run_digest_interval_seconds: int = Field(default=3600, alias="RUN_DIGEST_INTERVAL_SECONDS")
    # Bounded retry-with-backoff for a **transient** run fault (model/db/storage
    # briefly unavailable) before the run reaches a terminal (ADR-0015 §5, E7-5 #239).
    # A transient failure is re-driven up to ``run_max_retries`` times with exponential
    # backoff (``run_retry_backoff_seconds * 2**attempt``); on exhaustion the run
    # reaches a queryable ``failed`` terminal, never a silent drop. A *permanent* /
    # escalation-worthy failure (ambiguity / restricted data / tool failure) is never
    # retried — it escalates to a human immediately. Mirrors ``ingestion_*``.
    run_max_retries: int = Field(default=3, alias="RUN_MAX_RETRIES")
    run_retry_backoff_seconds: int = Field(default=5, alias="RUN_RETRY_BACKOFF_SECONDS")
    # Stale-run reaper (#578): a worker that dies after claiming a run can leave
    # it ``running`` forever (redelivery sees a non-queued run and no-ops), and
    # a stuck run blocks later fires of its schedule via the overlap skip. The
    # Beat reaper (``lumen.reap_stale_runs``) fails running claims/queued retries
    # longer than ``run_stale_after_seconds``. Six hours leaves headroom above
    # the shared 600s answer budget (#574, spec 0028), retries and persistence.
    # Pending cleanup/persistence can outlive that deadline: this is an age
    # policy, not a proven runtime maximum, and reaping does not kill tools.
    # Raise it for longer configured budgets, cleanup or retry workloads
    # (ADR-0015 §5).
    run_stale_after_seconds: int = Field(default=21600, alias="RUN_STALE_AFTER_SECONDS")
    run_reaper_interval_seconds: int = Field(default=900, alias="RUN_REAPER_INTERVAL_SECONDS")
    run_queue_timeout_seconds: int = Field(default=120, gt=0, alias="RUN_QUEUE_TIMEOUT_SECONDS")

    @field_validator(
        "redbeat_lock_timeout_seconds",
        "run_rate_max_per_window",
        "run_rate_window_seconds",
        "run_rate_backoff_seconds",
        "run_max_in_flight_per_tenant",
        "run_digest_interval_seconds",
        "run_stale_after_seconds",
        "run_reaper_interval_seconds",
    )
    @classmethod
    def _scheduler_counts_positive(cls, value: int) -> int:
        """A non-positive lock/rate/concurrency value would disable bounding — reject.

        The per-tenant run rate + concurrency caps are load-bearing availability
        controls (ADR-0015 §5); a zero or negative window/limit/lock would either
        admit everything, divide by a zero window, or disable the Beat lock, so a
        misconfiguration must fail fast at startup.
        """
        if value <= 0:
            raise ValueError(
                "REDBEAT_LOCK_TIMEOUT_SECONDS / RUN_RATE_* / RUN_MAX_IN_FLIGHT_PER_TENANT "
                "/ RUN_DIGEST_INTERVAL_SECONDS / RUN_STALE_AFTER_SECONDS "
                "/ RUN_REAPER_INTERVAL_SECONDS must be positive (ADR-0015 §5/§6/§7)"
            )
        return value

    @model_validator(mode="after")
    def _validate_chunk_overlap(self) -> Settings:
        """Enforce ``0 <= overlap < size`` so chunking always makes progress."""
        if self.ingestion_chunk_overlap < 0:
            raise ValueError("INGESTION_CHUNK_OVERLAP must be >= 0")
        if self.ingestion_chunk_overlap >= self.ingestion_chunk_size:
            raise ValueError("INGESTION_CHUNK_OVERLAP must be < INGESTION_CHUNK_SIZE")
        return self

    # --- Sandbox code execution (ADR-0020, issue #457) -----------------------
    # The isolated Python code-execution sandbox — the HIGHEST-RISK capability in
    # the program (adversarial-by-assumption model-authored code). ALL settings are
    # config, never a literal at the call site (backend/AGENTS.md).
    #
    # **Default OFF per tenant (ADR-0013 §6, the kill-switch).** Code execution is
    # disabled for every tenant until an admin explicitly enables it. The system flag
    # below is the deploy-wide master switch (default False): with it off, EVERY run
    # is refused (``status=denied``, audited) — the sandbox never launches. The
    # per-tenant admin enable (#233) layers on top; this issue ships the master switch
    # and defaults them closed.
    sandbox_enabled: bool = Field(default=False, alias="SANDBOX_ENABLED")
    # The internal HTTP API the worker calls the dedicated ``sandbox-runner`` service
    # on (ADR-0013 §1). Inside compose this is the service name on the internal
    # network, never a published host port. The worker holds NO Docker socket — this
    # hop is the entire container-engine surface.
    sandbox_runner_url: str = Field(
        default="http://sandbox-runner:8000", alias="SANDBOX_RUNNER_URL"
    )
    # The shared secret the API/worker present to that runner (#508). The runner holds
    # the Docker socket — host-root-equivalent authority — and its API was previously
    # UNAUTHENTICATED on the shared compose network, so an SSRF here or a compromised
    # sibling container could have it execute arbitrary code. Empty by default so the
    # offline suite and a sandbox-less deploy need no secret; the validator below
    # requires one exactly when code execution is actually switched on, which is the
    # only moment the credential can matter.
    sandbox_runner_token: str = Field(default="", alias="SANDBOX_RUNNER_TOKEN")
    # The pinned image model-authored code EXECUTES in (curated Python + scientific
    # stack, ADR-0013 §3), built by ``sandbox_exec/Dockerfile``. Recorded per run for
    # reproducibility (E3-7).
    #
    # Issue #503: this defaulted to ``lumen-sandbox-runner:0.2.0`` — the RUNNER's own
    # control-plane image (python-slim + fastapi/docker/pydantic). Every run therefore
    # executed with no pandas, numpy, or matplotlib, so "run Python" could not do the
    # data work the capability exists for, and tenant code ran in the image of the one
    # service that holds the Docker socket. The execution image is a separate artifact
    # from the runner and must stay one.
    #
    # The runner launches this on the HOST daemon, so the image has to EXIST there:
    # ``docker compose --profile sandbox build sandbox-exec-image`` (see the runbook,
    # docs/runbooks/sandbox-code-execution.md).
    #
    # PINNED AT LAUNCH TIME, not only at build time. ``sandbox_exec/Dockerfile``
    # pins its BASE by digest, but that is a fact about a layer at build time; this
    # value is the reference the runner resolves per session. It was previously
    # unvalidated, so ``:latest`` or a tagless name — either of which can change
    # what tenant code executes in without any deploy — was accepted while
    # ADR-0013 §3 claimed a digest pin. The validators below require an exact tag
    # (never ``latest``), and require the ``name@sha256:<64 hex>`` digest form once
    # code execution is enabled outside local development. In local dev a tag is
    # trust-on-first-build: you built the image yourself, on this daemon.
    sandbox_image: str = Field(
        default="lumen-sandbox-exec:0.1.1",
        alias="SANDBOX_IMAGE",
    )

    @field_validator("sandbox_image")
    @classmethod
    def _sandbox_image_is_pinned(cls, value: str) -> str:
        """Refuse a mutable or unparseable execution-image reference (ADR-0013 §3)."""
        reference = value.strip()
        if not reference:
            raise ValueError("SANDBOX_IMAGE must name the sandbox execution image")
        name_and_tag, _, digest = reference.partition("@")
        if digest and not _SANDBOX_IMAGE_DIGEST.fullmatch(digest):
            raise ValueError("SANDBOX_IMAGE digest must be 'sha256:<64 hex chars>' (ADR-0013 §3)")
        # Docker allows a port in the registry host (``host:5000/name``), so the tag
        # is only the colon inside the FINAL path segment.
        head, slash, last = name_and_tag.rpartition("/")
        component, colon, tag = last.partition(":")
        name = f"{head}{slash}{component}"
        if not _SANDBOX_IMAGE_NAME.fullmatch(name):
            raise ValueError(
                f"SANDBOX_IMAGE is not a valid image reference: {name!r} is not a "
                "well-formed name (lowercase path components, optional registry host)"
            )
        if colon and not _SANDBOX_IMAGE_TAG.fullmatch(tag):
            raise ValueError(
                f"SANDBOX_IMAGE is not a valid image reference: {tag!r} is not a " "well-formed tag"
            )
        if not digest and not tag:
            raise ValueError(
                "SANDBOX_IMAGE must be pinned to an exact tag or digest, not a bare "
                "image name (ADR-0013 §3, ADR-0005: no floating references)"
            )
        # `:latest` is only mutable when it is what resolves the image. With a digest
        # present the daemon resolves BY digest and the tag is a human-readable label,
        # so `name:latest@sha256:…` is exactly as immutable as `name@sha256:…` — and
        # it is the form `docker pull` prints, so rejecting it punished the most
        # explicit possible pin (#520).
        if tag == "latest" and not digest:
            raise ValueError("SANDBOX_IMAGE must not use the ':latest' tag (ADR-0013 §3)")
        return reference

    # What the execution image above ALREADY SHIPS — the exact, version-pinned closure
    # in ``sandbox_exec/requirements.txt`` (the drift guard in
    # ``backend/tests/test_sandbox_exec_image.py`` fails if the two diverge).
    #
    # Issue #504: a tenant's ``allowed_packages`` starts EMPTY and the sandbox has no
    # network, so every ``packages=[...]`` request was refused with no install path to
    # offer. A distribution that is already in the image needs no install at all, so
    # the admission path admits it against this list without asking the runner to
    # fetch anything — the offline-correct answer. Anything NOT here is a genuine
    # install: it needs the admin allow-list AND the runner's own outbound network.
    # Override only when running a custom execution image (comma-separated pins).
    #
    # ``NoDecode`` is load-bearing, not decoration. ``pydantic-settings`` JSON-decodes
    # a complex-typed field's env value inside ``EnvSettingsSource`` — BEFORE any
    # validator runs — so the ``mode="before"`` splitter below was dead code for env
    # input and every documented comma form raised ``SettingsError`` at import. The
    # empty form shipped on the commented ``.env.example`` line was the worst case: an
    # operator who copied the file and uncommented that line broke BOTH the API and
    # the worker at boot. ``NoDecode`` hands the raw string to the validator instead,
    # which is what makes the documented form actually work.
    #
    # An explicitly EMPTY value therefore now means what it says — "this image ships
    # nothing" — and refuses every ``packages=[...]`` request rather than crashing the
    # process. Leave the variable UNSET unless you run a custom execution image.
    sandbox_preinstalled_packages: Annotated[tuple[str, ...], NoDecode] = Field(
        default=_DEFAULT_SANDBOX_PREINSTALLED_PACKAGES,
        alias="SANDBOX_PREINSTALLED_PACKAGES",
    )

    @field_validator("sandbox_preinstalled_packages", mode="before")
    @classmethod
    def _split_sandbox_preinstalled_packages(cls, value: object) -> object:
        """Accept a comma-separated env string as the image's package manifest."""
        if isinstance(value, str):
            return tuple(item.strip() for item in value.split(",") if item.strip())
        return value

    # The OCI runtime: ``runc`` (hardened Docker baseline, laptop-viable) or ``runsc``
    # (gVisor — the recommended production hardening; a config swap, no code change,
    # ADR-0013 §2). Anything else is rejected fail-fast.
    sandbox_runtime: str = Field(default="runc", alias="SANDBOX_RUNTIME")
    sandbox_profile: Literal["compatibility", "hardened"] = Field(
        default="compatibility", alias="SANDBOX_PROFILE"
    )
    # Curated, hash-verified Python runtime profile (#1067, ADR-0038 §5):
    # ``base`` (default scientific stack) or ``python-data-science`` (alias ``analytics``;
    # immutable Arrow/Parquet/DuckDB/Polars/SciPy closure with zero runtime installs).
    sandbox_runtime_profile: str = Field(default="base", alias="SANDBOX_RUNTIME_PROFILE")
    # ADR-0029 (Proposed), #589: deployment ceilings, narrowed by tenant policy.
    # The explicit emergency opt-out disables container bounds only; deadlines,
    # output budgets and tenant accounting always apply.
    sandbox_cpus: float = Field(default=1.0, ge=1e-9, allow_inf_nan=False, alias="SANDBOX_CPUS")
    sandbox_memory_bytes: int = Field(
        default=512 * 1024 * 1024, ge=6 * 1024 * 1024, alias="SANDBOX_MEMORY_BYTES"
    )
    sandbox_pids_limit: int = Field(default=128, alias="SANDBOX_PIDS_LIMIT")
    sandbox_wall_clock_seconds: int = Field(default=30, alias="SANDBOX_WALL_CLOCK_SECONDS")
    # #589 / ADR-0029 (Proposed): bounded by default. The explicit opt-out
    # remains for a deploy that deliberately re-accepts ADR-0020's unbounded
    # posture; it must be set to ``false`` on purpose, never inherited.
    sandbox_session_limits_enabled: bool = Field(
        default=True, alias="SANDBOX_SESSION_LIMITS_ENABLED"
    )
    # Output collection: how many bytes of ONE
    # execution's output directory the runner will read into its own memory before it
    # stops and reports partial collection. This protects the RUNNER, not the run —
    # the runner is the single Docker-socket holder, so an unbounded collection let one
    # chat turn's 4GB file OOM the process every tenant's code execution depends on
    # (the field was previously sent as ``None`` and read by nothing).
    #
    # 32 MiB: comfortably above a real analysis turn (a matplotlib PNG is tens of KB, a
    # generated spreadsheet a few MB) and far below the runner's own container memory
    # limit even after base64 expansion. The runner clamps anything larger to its own
    # ceiling; lowering this only narrows collection.
    sandbox_output_bytes_cap: int = Field(
        default=32 * 1024 * 1024, le=64 * 1024 * 1024, alias="SANDBOX_OUTPUT_BYTES_CAP"
    )
    sandbox_scratch_bytes: int = Field(default=256 * 1024 * 1024, alias="SANDBOX_SCRATCH_BYTES")
    # Per-tenant quota CEILINGS (#589): enforced by the Redis lease/daily
    # accounting in ``app.sandbox.accounting``; a tenant policy may only narrow.
    sandbox_max_concurrent_per_tenant: int = Field(
        default=2, alias="SANDBOX_MAX_CONCURRENT_PER_TENANT"
    )
    sandbox_daily_runtime_seconds_per_tenant: int = Field(
        default=3600, alias="SANDBOX_DAILY_RUNTIME_SECONDS_PER_TENANT"
    )

    @field_validator(
        "sandbox_cpus",
        "sandbox_memory_bytes",
        "sandbox_pids_limit",
        "sandbox_wall_clock_seconds",
        "sandbox_output_bytes_cap",
        "sandbox_scratch_bytes",
        "sandbox_max_concurrent_per_tenant",
        "sandbox_daily_runtime_seconds_per_tenant",
        mode="before",
    )
    @classmethod
    def _sandbox_limits_positive(cls, value: object) -> object:
        """Reject caps that would remove an isolation control."""
        if isinstance(value, str | int | float) and float(value) <= 0:
            raise ValueError("SANDBOX_* resource caps and quotas must be positive (ADR-0013 §2/§6)")
        return value

    @field_validator("sandbox_runtime")
    @classmethod
    def _sandbox_runtime_known(cls, value: str) -> str:
        """Only ``runc`` (Docker baseline) or ``runsc`` (gVisor) are valid runtimes."""
        if value not in ("runc", "runsc"):
            raise ValueError("SANDBOX_RUNTIME must be 'runc' or 'runsc' (ADR-0013 §2)")
        return value

    @field_validator("sandbox_runtime_profile")
    @classmethod
    def _sandbox_runtime_profile_known(cls, value: str) -> str:
        """Fail fast on an unknown or tampered Python runtime profile (#1067)."""
        from app.sandbox.profiles import RuntimeProfileError, resolve_runtime_profile

        try:
            return resolve_runtime_profile(value).profile_id
        except RuntimeProfileError as exc:
            raise ValueError(f"SANDBOX_RUNTIME_PROFILE is invalid: {exc}") from exc

    @model_validator(mode="after")
    def _sandbox_hardened_controls(self) -> Settings:
        if self.sandbox_profile == "hardened":
            if self.sandbox_runtime != "runsc":
                raise ValueError("the hardened sandbox requires SANDBOX_RUNTIME=runsc")
            if "@sha256:" not in self.sandbox_image:
                raise ValueError("the hardened sandbox requires a digest-pinned SANDBOX_IMAGE")
            if not self.sandbox_session_limits_enabled:
                raise ValueError("the hardened sandbox requires session limits")
        return self

    @model_validator(mode="after")
    def _sandbox_requires_gvisor_outside_local(self) -> Settings:
        """Root-capable reusable sandboxes require gVisor outside local development."""
        if self.sandbox_enabled and self.environment != "local" and self.sandbox_runtime != "runsc":
            raise ValueError(
                "SANDBOX_RUNTIME must be 'runsc' when SANDBOX_ENABLED=true outside local "
                "development (ADR-0020)"
            )
        return self

    @model_validator(mode="after")
    def _sandbox_image_digest_outside_local(self) -> Settings:
        """An enabled sandbox outside local development runs a digest-pinned image.

        A tag is mutable on the daemon: whoever can push/retag it chooses what
        model-authored code executes in, with no deploy and no audit trail. Local dev
        may keep the tag (you built it there yourself, from this checkout); anywhere
        else the digest is the pin ADR-0013 §3 promises. Gated on ``sandbox_enabled``
        so a deploy that launches nothing is not held hostage to a reference it never
        resolves.
        """
        if (
            self.sandbox_enabled
            and self.environment != "local"
            and "@sha256:" not in self.sandbox_image
        ):
            raise ValueError(
                "SANDBOX_IMAGE must be digest-pinned ('name@sha256:<64 hex chars>') when "
                "SANDBOX_ENABLED=true outside local development (ADR-0013 §3)"
            )
        return self

    @model_validator(mode="after")
    def _sandbox_runner_token_when_enabled(self) -> Settings:
        """An enabled sandbox must authenticate to the runner (#508).

        Gated on ``sandbox_enabled`` — and on that alone, including local development.
        The digest rule above exempts local because you built the image yourself on
        your own daemon, which is a real reduction in risk. There is no equivalent
        argument here: the runner holds the Docker socket on whatever machine it runs
        on, and an unauthenticated API on a shared network is the same open command
        channel in dev as in production. Exempting local would also mean the path
        every developer exercises is the one path never tested.

        Absent, this fails at STARTUP rather than at the first run — the runner
        refuses to boot without the same secret, so a mismatch should surface at
        `docker compose up`, where both halves are visible together.
        """
        if self.sandbox_enabled and not self.sandbox_runner_token.strip():
            raise ValueError(
                "SANDBOX_RUNNER_TOKEN must be set when SANDBOX_ENABLED=true: the "
                "sandbox runner holds the Docker socket and authenticates every "
                "request (#508). Use the SAME value on the API, the worker and the "
                "sandbox-runner service."
            )
        if self.sandbox_enabled and len(self.sandbox_runner_token.strip()) < 32:
            raise ValueError("SANDBOX_RUNNER_TOKEN must be at least 32 characters")
        return self

    # --- Chat-model picker registry (issue #47) ---
    # The curated set the picker offers (GET /models), grouped by tier. Config,
    # not a router constant (AC-2): the default seed lives in code as the typed
    # _DEFAULT_CHAT_MODEL_REGISTRY; override the whole list via the
    # CHAT_MODEL_REGISTRY env var as a JSON array of objects matching
    # ChatModelSetting. Invariant (AC-1): non-empty, with EXACTLY ONE is_default.
    chat_model_registry: Annotated[tuple[ChatModelSetting, ...], NoDecode] = Field(
        default=_DEFAULT_CHAT_MODEL_REGISTRY,
        alias="CHAT_MODEL_REGISTRY",
    )

    @field_validator("chat_model_registry", mode="before")
    @classmethod
    def _parse_chat_model_registry(cls, value: object) -> object:
        """Accept a JSON-array env string as the registry override.

        pydantic-settings hands complex env values through as raw strings; parse
        a ``CHAT_MODEL_REGISTRY`` JSON array here so each element is then
        validated against :class:`ChatModelSetting`. A blank string falls back to
        the default seed (treated as "unset").
        """
        if isinstance(value, str):
            if not value.strip():
                return _DEFAULT_CHAT_MODEL_REGISTRY
            return json.loads(value)
        return value

    @field_validator("chat_model_registry")
    @classmethod
    def _registry_has_exactly_one_default(
        cls, value: tuple[ChatModelSetting, ...]
    ) -> tuple[ChatModelSetting, ...]:
        """Enforce the registry invariants (issue #47 AC-1).

        Non-empty, unique ids, and **exactly one** ``is_default`` — so the picker
        always has a well-defined default and the contract's "exactly one
        ``is_default``" holds for any (mis)configuration. A bad override fails at
        startup, not deep in a request.
        """
        if not value:
            raise ValueError("CHAT_MODEL_REGISTRY must list at least one model")
        ids = [m.id for m in value]
        if len(ids) != len(set(ids)):
            raise ValueError("CHAT_MODEL_REGISTRY must not contain duplicate model ids")
        defaults = [m for m in value if m.is_default]
        if len(defaults) != 1:
            raise ValueError(
                "CHAT_MODEL_REGISTRY must mark EXACTLY ONE model is_default "
                f"(found {len(defaults)})"
            )
        return value

    @property
    def llm_enabled(self) -> bool:
        """True when an LLM provider key or local provider preset is configured.

        The gateway no-ops gracefully when this is False so the skeleton boots
        and runs without any model provider (per the compose contract — the key
        may be left blank in ``.env``).
        """
        return bool(self.openrouter_api_key.strip()) or self.llm_local_provider != "none"

    @property
    def embedding_space_fingerprint(self) -> str:
        """Stable, credential-free identity of the configured coordinate space.

        Width alone does not identify an embedding space.  Model, provider/base,
        native dimension, and Lumen's normalization contract are hashed together
        so persisted/indexed vectors and query vectors can fail closed when any
        coordinate-defining input changes. URL credentials/query/fragment are
        deliberately excluded from the persisted fingerprint.
        """

        managed = self.managed_model(self.llm_embedding_model)
        if managed is not None:
            managed_payload = json.dumps(
                {
                    **managed.embedding_identity(),
                    "dimensions": self.llm_embedding_dimensions,
                    "revision": EMBEDDING_SPACE_REVISION,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            return hashlib.sha256(managed_payload.encode("utf-8")).hexdigest()

        raw_base = self.llm_embedding_api_base.strip()
        parsed = urlsplit(raw_base)
        host = (parsed.hostname or "").lower()
        if parsed.port is not None:
            host = f"{host}:{parsed.port}"
        normalized_base = (
            f"{parsed.scheme.lower()}://{host}{parsed.path.rstrip('/')}"
            if parsed.scheme and host
            else raw_base.rstrip("/")
        )
        payload = json.dumps(
            {
                "api_base": normalized_base,
                "dimensions": self.llm_embedding_dimensions,
                "model": self.llm_embedding_model.strip(),
                "revision": EMBEDDING_SPACE_REVISION,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    _DEV_JWT_SECRET = "dev-only-insecure-jwt-secret-change-me"
    # The base64 dev vault key baked into the ``secrets_encryption_key`` default —
    # obviously insecure and refused outside ``local`` (mirrors the JWT rule).
    _DEV_SECRETS_KEY = "bHVtZW4tbG9jYWwtZGV2LXNlY3JldHMta2V5LTAwMDA="

    @model_validator(mode="after")
    def _reject_dev_jwt_secret_in_prod(self) -> Settings:
        """Fail fast if the insecure dev JWT secret leaks into a deployed env.

        The dev default lets the skeleton boot locally; any non-``local``
        environment that still carries it is a misconfiguration that must refuse
        to start rather than mint forgeable tokens (spec 0004 §2.3).
        """
        if self.environment != "local" and self.jwt_secret == self._DEV_JWT_SECRET:
            raise ValueError(
                "JWT_SECRET must be overridden outside the local environment (spec 0004 §2.3)"
            )
        return self

    @model_validator(mode="after")
    def _require_authenticated_trace_export_in_prod(self) -> Settings:
        """Refuse unauthenticated trace export outside ``local`` (ADR-0027 §4).

        Traces carry tenant content when capture is on, so a deployed trace store
        must be operator-only: Phoenix with authentication, reached with a key.
        """
        if (
            self.environment != "local"
            and self.telemetry_enabled
            and self.telemetry_traces_endpoint
            and self.telemetry_capture_content
            and not self.telemetry_traces_api_key
        ):
            raise ValueError(
                "TELEMETRY_TRACES_API_KEY is required to export traces with content "
                "outside the local environment (ADR-0027 §4)"
            )
        return self

    @field_validator("secrets_encryption_key")
    @classmethod
    def _secrets_key_is_valid_material(cls, value: str) -> str:
        """Reject a vault key that is not base64 of exactly 32 bytes (fail fast).

        The secrets vault (issue #209) encrypts with AES-256, which needs a 32-byte
        key. Validating the shape here means a malformed ``SECRETS_ENCRYPTION_KEY``
        refuses to boot rather than failing the first store/retrieve — the same
        fail-fast posture as every other required config value. Delegates to the
        crypto module's loader so the one definition of "valid key material" is not
        duplicated.
        """
        # Local import avoids a core→core import cycle at module load and keeps the
        # cipher's key rules the single source of truth for validity.
        from app.core.crypto import SecretsCryptoError, load_master_key

        try:
            load_master_key(value)
        except SecretsCryptoError as exc:
            raise ValueError(str(exc)) from exc
        return value

    @model_validator(mode="after")
    def _reject_dev_secrets_key_in_prod(self) -> Settings:
        """Fail fast if the insecure dev vault key leaks into a deployed env.

        Mirrors the ``JWT_SECRET`` rule (issue #209 AC-5): the dev default lets the
        skeleton boot locally, but any non-``local`` environment still carrying it
        is a misconfiguration that must refuse to start rather than encrypt tenant
        credentials under a publicly-known key.
        """
        if self.environment != "local" and self.secrets_encryption_key == self._DEV_SECRETS_KEY:
            raise ValueError(
                "SECRETS_ENCRYPTION_KEY must be overridden outside the local environment "
                "(issue #209)"
            )
        return self

    @field_validator("servicenow_instance_host")
    @classmethod
    def _validate_servicenow_instance_host(cls, value: str) -> str:
        cleaned = value.strip().casefold()
        if not cleaned:
            return ""
        if not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.service-now\.com",
            cleaned,
        ):
            raise ValueError(
                "SERVICENOW_INSTANCE_HOST must be a bare <instance>.service-now.com hostname"
            )
        return cleaned

    @model_validator(mode="after")
    def _require_gdrive_oauth_client_in_prod(self) -> Settings:
        """Blank Google OAuth client config is refused outside local (ADR-0019 §1).

        The blank defaults exist only so the local skeleton boots without a
        Google Cloud registration; a deployed environment shipping without a
        client id/secret would fail deep inside the first connect flow instead
        of at boot — fail fast like ``JWT_SECRET``/``SECRETS_ENCRYPTION_KEY``.
        """
        if self.environment != "local":
            for value, name in (
                (self.gdrive_oauth_client_id, "GDRIVE_OAUTH_CLIENT_ID"),
                (self.gdrive_oauth_client_secret, "GDRIVE_OAUTH_CLIENT_SECRET"),
            ):
                if not value:
                    raise ValueError(
                        f"{name} must be set outside the local environment (ADR-0019 §1)"
                    )
        return self

    @model_validator(mode="after")
    def _require_https_oauth_urls_in_prod(self) -> Settings:
        """OAuth state/code must never transit cleartext outside local dev.

        ADR-0019 §1: the callback URL carries the opaque state handle and the
        provider's authorization code. The http defaults exist only for the
        local compose stack; a deployed environment must serve both the
        callback base and the SPA return target over https — refuse to boot
        otherwise (fail fast, the JWT/vault-key rule applied to OAuth).
        """
        if self.environment != "local":
            for value, name in (
                (self.connector_oauth_redirect_base_url, "CONNECTOR_OAUTH_REDIRECT_BASE_URL"),
                (self.connector_oauth_frontend_return_url, "CONNECTOR_OAUTH_FRONTEND_RETURN_URL"),
            ):
                if not value.startswith("https://"):
                    raise ValueError(
                        f"{name} must be https outside the local environment (ADR-0019 §1)"
                    )
            if (
                self.oidc_redirect_base_url is not None
                and not self.oidc_redirect_base_url.startswith("https://")
            ):
                raise ValueError(
                    "OIDC_REDIRECT_BASE_URL must be https outside the local environment "
                    "(ADR-0043 §2)"
                )
            if self.oidc_allow_private_egress_hosts:
                raise ValueError(
                    "OIDC_ALLOW_PRIVATE_EGRESS_HOSTS is permitted only in ENVIRONMENT=local "
                    "(ADR-0043 §2)"
                )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings singleton.

    Cached so the environment is parsed once. Tests can clear the cache via
    ``get_settings.cache_clear()`` to inject a different environment.
    """
    return Settings()  # values come from env/.env (pydantic-settings)
