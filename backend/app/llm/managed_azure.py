"""Bounded HTTP transport for managed Azure OpenAI routes."""

from __future__ import annotations

import httpx
from openai import AsyncAzureOpenAI
from openai.lib.azure import API_KEY_SENTINEL

from app.llm.provider_http import provider_session


class _AzureHttp(httpx.AsyncClient):
    """Pin the configured HTTPS resource and allow only the Entra auth header."""

    def __init__(self, *, endpoint: str, access_token: str) -> None:
        super().__init__(follow_redirects=False, trust_env=False)
        self._resource = httpx.URL(endpoint)
        self._authorization = f"Bearer {access_token}"

    async def send(
        self,
        request: httpx.Request,
        *,
        stream: bool = False,
        auth: object = None,
        follow_redirects: object = None,
    ) -> httpx.Response:
        if (
            request.url.scheme != "https"
            or request.url.netloc != self._resource.netloc
            or request.headers.get("Authorization") != self._authorization
            or "api-key" in request.headers
        ):
            raise ValueError("Azure managed request does not match its route and identity")
        return await provider_session().send(request, stream=stream, follow_redirects=False)


def azure_workload_client(
    *, endpoint: str, deployment: str, api_version: str, token: str, timeout: float
) -> AsyncAzureOpenAI:
    return AsyncAzureOpenAI(
        azure_endpoint=endpoint,
        azure_deployment=deployment,
        api_version=api_version,
        api_key=API_KEY_SENTINEL,
        azure_ad_token=token,
        http_client=_AzureHttp(endpoint=endpoint, access_token=token),
        max_retries=0,
        timeout=timeout,
    )
