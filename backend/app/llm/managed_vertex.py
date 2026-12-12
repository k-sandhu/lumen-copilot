"""Request-local Vertex transport using the pinned LiteLLM adapters."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

import httpx
from litellm.litellm_core_utils.default_encoding import encoding
from litellm.litellm_core_utils.litellm_logging import Logging
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from litellm.llms.vertex_ai.common_utils import VertexAIError as VertexChatError
from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import VertexLLM
from litellm.llms.vertex_ai.vertex_ai_non_gemini import VertexAIError as VertexEmbeddingError
from litellm.llms.vertex_ai.vertex_embeddings.embedding_handler import VertexEmbedding
from litellm.types.utils import EmbeddingResponse, ModelResponse
from litellm.utils import get_optional_params, get_optional_params_embeddings

from app.llm.calls import mark_dispatched
from app.llm.provider_http import provider_session


def vertex_response_status(exc: Exception) -> int | None:
    if isinstance(exc, VertexChatError | VertexEmbeddingError):
        status = exc.status_code
        return status if isinstance(status, int) else None
    if isinstance(exc, httpx.TransportError):
        return 408
    return None


class _VertexLogging(Logging):
    """Keep SDK payloads and exception text out of its logging callbacks."""

    def pre_call(self, *args: Any, **kwargs: Any) -> None:
        pass

    def post_call(self, *args: Any, **kwargs: Any) -> None:
        pass

    def success_handler(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def async_success_handler(self, *args: Any, **kwargs: Any) -> None:
        pass

    def failure_handler(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def async_failure_handler(self, *args: Any, **kwargs: Any) -> None:
        pass


class _VertexHttp(AsyncHTTPHandler):
    """One request on the shared pool, with no implicit retry or redirect."""

    def __init__(self, request_timeout: float) -> None:
        self._request_timeout = request_timeout
        self._response: httpx.Response | None = None

    async def post(
        self,
        url: str,
        data: dict[str, Any] | str | None = None,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
        timeout: float | httpx.Timeout | None = None,  # noqa: ASYNC109
        stream: bool = False,
    ) -> httpx.Response:
        client = provider_session()
        request = client.build_request(
            "POST",
            url,
            content=data if isinstance(data, str) else None,
            data=data if isinstance(data, dict) else None,
            json=json,
            params=params,
            headers=headers,
            timeout=timeout if timeout is not None else self._request_timeout,
        )
        mark_dispatched()
        self._response = await client.send(request, stream=stream, follow_redirects=False)
        return self._response

    async def aclose(self) -> None:
        if self._response is not None:
            await self._response.aclose()


@dataclass(frozen=True, slots=True)
class _VertexStream:
    iterator: AsyncIterator[Any]
    http: _VertexHttp

    def __aiter__(self) -> AsyncIterator[Any]:
        return self.iterator

    async def aclose(self) -> None:
        await self.http.aclose()


def _logging(
    model: str,
    *,
    stream: bool,
    call_type: str,
) -> _VertexLogging:
    identifier = str(uuid4())
    logging = _VertexLogging(
        model=model,
        messages=[],
        stream=stream,
        call_type=call_type,
        start_time=datetime.now(UTC),
        litellm_call_id=identifier,
        function_id=identifier,
    )
    logging.update_environment_variables(  # type: ignore[no-untyped-call]
        model=model,
        user=None,
        optional_params={},
        litellm_params={},
    )
    if stream:
        logging.stream_options = {"include_usage": True}
    return logging


@dataclass(frozen=True, slots=True)
class VertexTransport:
    project: str
    region: str
    token: str = field(repr=False)

    async def completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        stream: bool,
        timeout: float,  # noqa: ASYNC109 — passed to the SDK transport
        **parameters: Any,
    ) -> Any:
        deployment = model.removeprefix("vertex_ai/")
        optional_params = get_optional_params(
            model=deployment,
            stream=stream,
            messages=cast(Any, messages),
            custom_llm_provider="vertex_ai",
            **parameters,
        )
        logging = _logging(
            deployment,
            stream=stream,
            call_type="acompletion",
        )
        http = _VertexHttp(timeout)
        adapter = VertexLLM()
        adapter.access_token = self.token
        try:
            result = await cast(
                Awaitable[Any],
                adapter.completion(
                    model=deployment,
                    messages=messages,
                    model_response=ModelResponse(),
                    print_verbose=lambda _: None,
                    custom_llm_provider="vertex_ai",
                    encoding=encoding,
                    logging_obj=logging,
                    optional_params=optional_params,
                    acompletion=True,
                    timeout=timeout,
                    vertex_project=self.project,
                    vertex_location=self.region,
                    vertex_credentials=None,
                    gemini_api_key=None,
                    litellm_params={},
                    client=http,
                ),
            )
            if not stream:
                return result
            # The locked SDK supplies its global client when opening a lazy stream.
            # Keep the request-local transport so it owns the actual response.
            open_stream = result.make_call

            async def open_managed_stream(**_: Any) -> Any:
                return await open_stream(client=http)

            result.make_call = open_managed_stream
            return _VertexStream(aiter(result), http)
        finally:
            if not stream:
                await http.aclose()

    async def embedding(
        self,
        *,
        model: str,
        input: list[str],
        dimensions: int,
        timeout: float,  # noqa: ASYNC109 — passed to the SDK transport
    ) -> Any:
        deployment = model.removeprefix("vertex_ai/")
        optional_params = get_optional_params_embeddings(
            model=deployment,
            dimensions=dimensions,
            custom_llm_provider="vertex_ai",
        )
        logging = _logging(
            deployment,
            stream=False,
            call_type="aembedding",
        )
        http = _VertexHttp(timeout)
        adapter = VertexEmbedding()
        adapter.access_token = self.token
        try:
            return await adapter.async_embedding(
                model=deployment,
                input=input,
                model_response=EmbeddingResponse(),
                logging_obj=logging,
                optional_params=optional_params,
                custom_llm_provider="vertex_ai",
                timeout=timeout,
                vertex_project=self.project,
                vertex_location=self.region,
                client=http,
            )
        finally:
            await http.aclose()
