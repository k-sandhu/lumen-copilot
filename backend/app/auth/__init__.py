"""Identity & tenant resolution — the only token validator (ADR-0004).

Single responsibility (boundary table): answer "who is asking" and "which
tenant" for every request, and own password hashing + token mint/verify.
**Nobody else may resolve a user/tenant, validate a token, or hash a password.**
The resolved :class:`Principal` keys the ``db/`` repositories and the
``retrieval/`` permission filter (mission filter #1, permissioned by default).

MVP is app-managed email+password → short-lived access JWT + rotating refresh
token (spec 0004 §2.3). The OIDC/Keycloak end-state swaps the token source
behind this same surface (the adapter rule); callers never change.
"""

from __future__ import annotations

from app.auth.errors import InvalidCredentialsError, InvalidTokenError
from app.auth.hashing import (
    dummy_verify,
    dummy_verify_async,
    hash_password,
    verify_password,
    verify_password_async,
)
from app.auth.jwks import (
    InMemoryJwksCache,
    JwksCache,
    RedisJwksCache,
    compute_jwk_thumbprint,
)
from app.auth.oidc import (
    ALLOWED_OIDC_ALGORITHMS,
    OidcAuthError,
    OidcDiscoveryDocument,
    OidcEgressError,
    OidcPkcePair,
    OidcTokenExchangeResult,
    VerifiedOidcIdentity,
    build_authorization_url,
    build_oidc_http_client,
    exchange_authorization_code,
    fetch_discovery_document,
    generate_nonce,
    generate_pkce,
    validate_oidc_provider_policy,
    validate_oidc_url,
    verify_id_token,
)
from app.auth.principal import Principal
from app.auth.scim_auth import (
    MAX_ACTIVE_SCIM_TOKENS_PER_TENANT,
    SCIM_TOKEN_PREFIX,
    MintedScimToken,
    ScimPrincipal,
    generate_scim_token,
    hash_scim_token,
    is_scim_token_format,
    validate_scim_token_record,
    verify_scim_bearer_token,
)
from app.auth.state import (
    InMemoryOidcStateStore,
    OidcFlowState,
    OidcStateStore,
    RedisOidcStateStore,
)
from app.auth.tokens import (
    MintedAccessToken,
    generate_auth_code,
    generate_refresh_token,
    hash_auth_code,
    hash_refresh_token,
    is_valid_native_redirect_uri,
    is_valid_pkce_challenge,
    mint_access_token,
    verify_access_token,
    verify_pkce_s256,
)

__all__ = [
    "ALLOWED_OIDC_ALGORITHMS",
    "MAX_ACTIVE_SCIM_TOKENS_PER_TENANT",
    "SCIM_TOKEN_PREFIX",
    "InMemoryJwksCache",
    "InMemoryOidcStateStore",
    "InvalidCredentialsError",
    "InvalidTokenError",
    "JwksCache",
    "MintedAccessToken",
    "MintedScimToken",
    "OidcAuthError",
    "OidcDiscoveryDocument",
    "OidcEgressError",
    "OidcFlowState",
    "OidcPkcePair",
    "OidcStateStore",
    "OidcTokenExchangeResult",
    "Principal",
    "RedisJwksCache",
    "RedisOidcStateStore",
    "ScimPrincipal",
    "VerifiedOidcIdentity",
    "build_authorization_url",
    "build_oidc_http_client",
    "compute_jwk_thumbprint",
    "dummy_verify",
    "dummy_verify_async",
    "exchange_authorization_code",
    "fetch_discovery_document",
    "generate_auth_code",
    "generate_nonce",
    "generate_pkce",
    "generate_refresh_token",
    "generate_scim_token",
    "hash_auth_code",
    "hash_password",
    "hash_refresh_token",
    "hash_scim_token",
    "is_scim_token_format",
    "is_valid_native_redirect_uri",
    "is_valid_pkce_challenge",
    "mint_access_token",
    "validate_oidc_provider_policy",
    "validate_oidc_url",
    "validate_scim_token_record",
    "verify_access_token",
    "verify_id_token",
    "verify_password",
    "verify_password_async",
    "verify_pkce_s256",
    "verify_scim_bearer_token",
]
