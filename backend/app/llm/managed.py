"""Deployment-managed model routes and refreshable cloud identities."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from app.core.config import Settings
from app.core.errors import DependencyError, ValidationError
from app.core.managed_model_settings import (
    ManagedCapability,
    ManagedModelSetting,
)
from app.llm.provider_http import provider_session

if TYPE_CHECKING:
    from app.llm.direct import DirectTransport
    from app.llm.managed_vertex import VertexTransport

_VERTEX_STS_URL = "https://sts.googleapis.com/v1/token"
_VERTEX_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_AZURE_SCOPE = "https://cognitiveservices.azure.com/.default"
_AWS_WORKLOAD_METHODS = {
    "web_identity": "assume-role-with-web-identity",
    "container": "container-role",
    "instance": "iam-role",
}
_MAX_VERTEX_CONFIG_BYTES = 32_768
_LOG_SCOPE = ContextVar("managed_model_log_scope", default=False)


class _ManagedLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _LOG_SCOPE.get()


_LOG_FILTER = _ManagedLogFilter()


async def provider_await[T](call: Awaitable[T], *, managed: bool) -> T:
    """Prevent a pinned vendor SDK from logging request credentials."""
    if not managed:
        return await call
    for name in (
        "httpx",
        "httpcore.http11",
        "httpcore.http2",
        "httpcore.connection",
        "LiteLLM",
        "LiteLLM Router",
        "openai._base_client",
        "botocore.auth",
        "botocore.credentials",
        "botocore.endpoint",
        "aiobotocore.auth",
        "aiobotocore.endpoint",
        "aiobotocore.credentials",
        "google.auth.transport.requests",
        "azure.core.pipeline.policies.http_logging_policy",
    ):
        logging.getLogger(name).addFilter(_LOG_FILTER)
    token = _LOG_SCOPE.set(True)
    try:
        return await call
    finally:
        _LOG_SCOPE.reset(token)


async def provider_stream[T](stream: AsyncIterable[T], *, managed: bool) -> AsyncIterator[T]:
    if not managed:
        async for item in stream:
            yield item
        return
    source = aiter(stream)
    while True:
        try:
            item = await provider_await(anext(source), managed=True)
        except StopAsyncIteration:
            return
        yield item


def is_managed_id(model: str) -> bool:
    return model.startswith("managed-")


@dataclass(frozen=True, slots=True)
class ManagedDispatch:
    model: str
    options: dict[str, Any] = field(repr=False)
    stream_usage_flag: bool = False
    vertex: VertexTransport | None = field(default=None, repr=False)
    direct: DirectTransport | None = field(default=None, repr=False)


def provider_completion(managed: ManagedDispatch | None, **kwargs: Any) -> Awaitable[Any]:
    import litellm

    if managed is not None and managed.direct is not None:
        kwargs.pop("num_retries", None)
        kwargs.pop("logger_fn", None)
        kwargs.pop("stream_options", None)
        return managed.direct.completion(**kwargs)
    if managed is not None and managed.vertex is not None:
        kwargs.pop("num_retries", None)
        kwargs.pop("logger_fn", None)
        return managed.vertex.completion(**kwargs)
    if managed is not None:
        from app.llm.managed_logging import managed_logging

        kwargs["litellm_logging_obj"] = managed_logging(
            managed.model,
            call_type="acompletion",
            stream=kwargs["stream"],
            include_usage=managed.stream_usage_flag and kwargs["stream"],
            on_dispatch=kwargs.pop("logger_fn"),
        )
    return cast(Awaitable[Any], litellm.acompletion(**kwargs))


def provider_embedding(managed: ManagedDispatch | None, **kwargs: Any) -> Awaitable[Any]:
    import litellm

    if managed is not None and managed.vertex is not None:
        kwargs.pop("max_retries", None)
        kwargs.pop("logger_fn", None)
        return managed.vertex.embedding(**kwargs)
    if managed is not None:
        from app.llm.managed_logging import managed_logging

        kwargs["litellm_logging_obj"] = managed_logging(
            managed.model,
            call_type="aembedding",
            stream=False,
            on_dispatch=kwargs.pop("logger_fn"),
        )
    return cast(Awaitable[Any], litellm.aembedding(**kwargs))


@dataclass(frozen=True, slots=True)
class _AzureToken:
    value: str = field(repr=False)
    expires_on: int


@dataclass(frozen=True, slots=True)
class _VertexToken:
    value: str = field(repr=False)
    expires_at: datetime


class ManagedCredentials:
    """One deployment's workload credential sources, used only within the gateway."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._aws_sessions: dict[str, Any] = {}
        self._azure_token: _AzureToken | None = None
        self._azure_lock = asyncio.Lock()
        self._vertex_token: _VertexToken | None = None
        self._vertex_lock = asyncio.Lock()

    async def aws_options(self, region: str) -> dict[str, Any]:
        from aiobotocore.config import AioConfig
        from aiobotocore.session import get_session

        identity = self._settings.llm_managed_aws_identity
        if identity is None:
            raise ValueError("AWS workload identity source is missing")
        method = _AWS_WORKLOAD_METHODS[identity]
        session = self._aws_sessions.get(region)
        if session is None:
            session = get_session()
            session.set_config_variable("region", region)
            session.set_config_variable("sts_regional_endpoints", "regional")
            session.set_default_client_config(AioConfig(ignore_configured_endpoint_urls=True))
            resolver = session.get_component("credential_provider")
            resolver.providers[:] = [p for p in resolver.providers if p.METHOD == method]
            self._aws_sessions[region] = session
        credentials = await session.get_credentials()
        if credentials is None or credentials.method != method:
            raise ValueError("AWS workload identity unavailable")
        current = await credentials.get_frozen_credentials()
        if not (current.access_key and current.secret_key and current.token):
            raise ValueError("AWS workload credentials are incomplete")
        return {
            "aws_access_key_id": current.access_key,
            "aws_secret_access_key": current.secret_key,
            "aws_session_token": current.token,
            "aws_region_name": region,
            "api_base": f"https://bedrock-runtime.{region}.amazonaws.com",
        }

    async def azure_token(self) -> str:
        from azure.identity.aio import WorkloadIdentityCredential

        settings = self._settings
        tenant = settings.llm_managed_azure_tenant_id
        app = settings.llm_managed_azure_client_id
        token_file = settings.llm_managed_azure_token_file
        if tenant is None or app is None or token_file is None or not token_file.is_absolute():
            raise ValueError("Azure workload identity is incomplete")
        async with self._azure_lock:
            current = self._azure_token
            if current is not None and current.expires_on > time.time() + 60:
                return current.value
            async with WorkloadIdentityCredential(
                tenant_id=str(tenant),
                client_id=str(app),
                token_file_path=str(token_file),
                authority="login.microsoftonline.com",
                disable_instance_discovery=True,
                redirect_max=0,
            ) as credential:
                token = await credential.get_token(_AZURE_SCOPE)
            if not token.token or token.expires_on <= time.time():
                raise ValueError("Azure workload identity returned an expired token")
            self._azure_token = _AzureToken(token.token, token.expires_on)
            return token.token

    async def vertex_token(self) -> str:
        source = self._settings.llm_managed_vertex_credential_file
        if source is None or not source.is_absolute():
            raise ValueError("Vertex workload identity configuration is missing")
        async with self._vertex_lock:
            current = self._vertex_token
            if current is not None and current.expires_at > datetime.now(UTC) + timedelta(
                minutes=1
            ):
                return current.value
            self._vertex_token = await asyncio.to_thread(
                _refresh_vertex_token,
                source,
                self._settings.llm_timeout_seconds,
                asyncio.get_running_loop(),
            )
            return self._vertex_token.value


@dataclass(frozen=True, slots=True)
class _IdentityResponse:
    status: int
    data: bytes = field(repr=False)
    headers: Mapping[str, str] = field(repr=False)


async def _exchange_vertex_identity(
    method: str,
    url: str,
    body: bytes | None,
    headers: Mapping[str, str] | None,
    request_timeout: float,
) -> _IdentityResponse:
    response = await provider_session().request(
        method, url, content=body, headers=headers, follow_redirects=False, timeout=request_timeout
    )
    if response.is_redirect:
        raise ValueError("Vertex workload identity endpoint redirected")
    return _IdentityResponse(response.status_code, response.content, response.headers)


def _refresh_vertex_token(
    path: Path, timeout: float, loop: asyncio.AbstractEventLoop
) -> _VertexToken:
    from google.auth import identity_pool

    config = _vertex_external_account(path)
    impersonation = config.get("service_account_impersonation_url")

    def send(
        url: str,
        method: str = "GET",
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        **_: Any,
    ) -> _IdentityResponse:
        if method != "POST" or url not in (_VERTEX_STS_URL, impersonation):
            raise ValueError("Vertex workload identity endpoint is unavailable")
        exchange = asyncio.run_coroutine_threadsafe(
            _exchange_vertex_identity(method, url, body, headers, timeout), loop
        )
        try:
            return exchange.result(timeout)
        except TimeoutError:
            exchange.cancel()
            raise

    credentials = identity_pool.Credentials.from_info(config, scopes=[_VERTEX_SCOPE])  # type: ignore[no-untyped-call]
    credentials.refresh(send)
    expiry = credentials.expiry
    if not credentials.token or expiry is None:
        raise ValueError("Vertex workload identity returned an incomplete token")
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)
    if expiry <= datetime.now(UTC):
        raise ValueError("Vertex workload identity returned an expired token")
    return _VertexToken(credentials.token, expiry)


def _vertex_external_account(path: Path) -> dict[str, Any]:
    # Use only the mounted configuration and Google's identity endpoints.
    with path.open("rb") as file:
        raw = file.read(_MAX_VERTEX_CONFIG_BYTES + 1)
    if len(raw) > _MAX_VERTEX_CONFIG_BYTES:
        raise ValueError("Vertex workload configuration exceeds its size limit")
    content = json.loads(raw)
    if not isinstance(content, dict):
        raise ValueError("Vertex workload configuration is invalid")
    reference = content.get("credential_source")
    if not isinstance(reference, dict):
        raise ValueError("Vertex workload credential source is invalid")
    subject_path = reference.get("file")
    if (
        content.get("type") != "external_account"
        or content.get("subject_token_type") != "urn:ietf:params:oauth:token-type:jwt"
        or not re.fullmatch(
            r"//iam\.googleapis\.com/projects/\d+/locations/global/workloadIdentityPools/"
            r"[A-Za-z0-9_-]+/providers/[A-Za-z0-9_-]+",
            str(content.get("audience") or ""),
        )
        or content.get("token_url") != _VERTEX_STS_URL
        or not isinstance(subject_path, str)
        or not Path(subject_path).is_absolute()
        or not Path(subject_path).is_file()
        or set(reference) - {"file", "format"}
    ):
        raise ValueError("Vertex requires a mounted external-account OIDC identity")
    impersonation = content.get("service_account_impersonation_url")
    if impersonation is not None:
        destination = urlsplit(str(impersonation))
        if (
            destination.scheme != "https"
            or destination.netloc != "iamcredentials.googleapis.com"
            or destination.query
            or destination.fragment
            or not re.fullmatch(
                r"/v1/projects/-/serviceAccounts/[^/]+:generateAccessToken", destination.path
            )
        ):
            raise ValueError("Vertex service-account impersonation URL is invalid")
    if (
        set(content)
        - {
            "type",
            "audience",
            "subject_token_type",
            "token_url",
            "credential_source",
            "service_account_impersonation_url",
            "service_account_impersonation",
            "universe_domain",
        }
        or content.get("universe_domain", "googleapis.com") != "googleapis.com"
    ):
        raise ValueError("Vertex workload configuration contains unsupported fields")
    return content


def managed_route(
    settings: Settings,
    model: str,
    capability: ManagedCapability,
    *,
    tools: bool,
    credentials_override: bool,
    embedding_verified: Callable[[str], bool] | None,
) -> ManagedModelSetting:
    """Reject forbidden routing and operations before touching credential providers."""
    route = settings.managed_model(model)
    if route is None:
        raise ValidationError("Managed model is unavailable.", code="managed_model_unconfigured")
    if credentials_override:
        raise ValidationError(
            "Managed model routes cannot use caller credentials.",
            code="managed_model_override_denied",
        )
    if route.region not in settings.llm_managed_regions.get(route.provider, ()):
        raise ValidationError("Managed model region is not approved.", code="managed_region_denied")
    if capability not in route.capabilities or (tools and "tools" not in route.capabilities):
        raise ValidationError(
            "Managed model does not support this operation.", code="managed_capability_denied"
        )
    if capability == "embedding" and (
        settings.llm_embedding_model != model
        or settings.llm_embedding_dimensions != route.embedding_dimensions
        or embedding_verified is None
        or not embedding_verified(settings.embedding_space_fingerprint)
    ):
        raise DependencyError(
            "Managed embedding space requires a verified reindex.",
            code="managed_embedding_unverified",
        )
    return route


async def managed_dispatch(
    settings: Settings,
    credentials: ManagedCredentials,
    route: ManagedModelSetting,
    capability: ManagedCapability,
) -> ManagedDispatch:
    """Resolve credentials on demand and construct only the configured provider request."""
    import litellm

    if settings.managed_identity_has_ambient_override(route.provider) or (
        route.provider == "azure" and (litellm.api_key or litellm.azure_key or litellm.headers)
    ):
        raise DependencyError(
            "Managed identity conflicts with ambient provider overrides.",
            code="managed_identity_unavailable",
        )
    if getattr(litellm, "set_verbose", False):
        raise DependencyError(
            "Managed model transport requires private SDK diagnostics.",
            code="managed_diagnostics_unsupported",
        )
    try:
        async with asyncio.timeout(settings.llm_timeout_seconds):
            if route.provider == "bedrock":
                aws = await credentials.aws_options(route.region)
                prefix = "bedrock" if capability == "embedding" else "bedrock/converse"
                result = ManagedDispatch(f"{prefix}/{route.deployment}", aws)
            elif route.provider == "azure":
                from app.llm.managed_azure import azure_workload_client

                if route.azure_api_version is None:
                    raise ValueError("Azure API version is required")
                endpoint = f"https://{route.azure_resource}.openai.azure.com"
                token = await credentials.azure_token()
                azure = {
                    "api_base": endpoint,
                    "api_version": route.azure_api_version,
                    "azure_ad_token": token,
                    "max_retries": 0,
                    "client": azure_workload_client(
                        endpoint=endpoint,
                        deployment=route.deployment,
                        api_version=route.azure_api_version,
                        token=token,
                        timeout=settings.llm_timeout_seconds,
                    ),
                }
                result = ManagedDispatch(f"azure/{route.deployment}", azure, stream_usage_flag=True)
            else:
                from app.llm.managed_vertex import VertexTransport

                if route.vertex_project is None:
                    raise ValueError("Vertex project is required")
                vertex = VertexTransport(
                    route.vertex_project, route.region, await credentials.vertex_token()
                )
                result = ManagedDispatch(f"vertex_ai/{route.deployment}", {}, vertex=vertex)
    except Exception:  # noqa: BLE001 — provider identity errors can include credentials
        raise DependencyError(
            "Managed workload identity is unavailable.", code="managed_identity_unavailable"
        ) from None

    if capability == "embedding" and (
        route.provider != "bedrock" or route.deployment == "amazon.titan-embed-text-v2:0"
    ):
        result.options["dimensions"] = route.embedding_dimensions
    return result
