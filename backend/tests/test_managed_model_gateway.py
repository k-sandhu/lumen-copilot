"""Managed-model route denial and dispatch probes, with no cloud accounts."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import litellm
import pytest

from app.core.config import Settings
from app.core.errors import AppError
from app.domain.llm import ChatMessage, Role, ToolSpec
from app.llm import LLMGateway

_MESSAGES = [ChatMessage(role=Role.USER, content="Fixture question.")]
_MODEL_IDS = ("managed-bedrock/primary", "managed-azure/primary", "managed-vertex-ai/primary")


@pytest.fixture
def configured() -> Settings:
    return Settings(
        OPENROUTER_API_KEY="",
        LLM_MANAGED_MODELS=[
            {
                "id": "managed-bedrock/primary",
                "provider": "bedrock",
                "region": "us-west-2",
                "deployment": "amazon.nova-lite-v1:0",
                "capabilities": ["chat", "stream", "tools"],
            },
            {
                "id": "managed-azure/primary",
                "provider": "azure",
                "region": "eastus2",
                "deployment": "fixture-chat",
                "azure_resource": "fixture-azure",
                "azure_api_version": "2024-10-21",
                "capabilities": ["chat", "stream"],
            },
            {
                "id": "managed-vertex-ai/primary",
                "provider": "vertex_ai",
                "region": "us-central1",
                "deployment": "gemini-2.0-flash-001",
                "vertex_project": "fixture-project",
                "capabilities": ["chat", "stream", "tools"],
            },
        ],
        LLM_MANAGED_REGIONS={
            "bedrock": ["us-west-2"],
            "azure": ["eastus2"],
            "vertex_ai": ["us-central1"],
        },
    )


async def test_managed_provider_never_falls_back_for_unknown_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock = AsyncMock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="fixture response"), finish_reason="stop"
                )
            ],
            usage=None,
        )
    )
    monkeypatch.setattr(litellm, "acompletion", mock)
    gateway = LLMGateway(Settings(OPENROUTER_API_KEY="preexisting-fixture"))
    for model in _MODEL_IDS:
        with pytest.raises(AppError) as exc:
            await gateway.chat(_MESSAGES, model=model)
        assert exc.value.code == "managed_model_unconfigured"
    mock.assert_not_awaited()


async def test_managed_tool_permission_is_checked_before_credentials(
    configured: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = AsyncMock()
    monkeypatch.setattr(litellm, "acompletion", mock)
    gateway = LLMGateway(configured)
    with pytest.raises(AppError) as exc:
        async for _ in gateway.stream_tools(
            _MESSAGES,
            tools=[ToolSpec(name="fixture", description="fixture", parameters={})],
            model="managed-azure/primary",
        ):
            pass
    assert exc.value.code == "managed_capability_denied"
    mock.assert_not_awaited()


async def test_managed_route_rejects_tenant_credentials(
    configured: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = AsyncMock()
    monkeypatch.setattr(litellm, "acompletion", mock)
    with pytest.raises(AppError) as exc:
        await LLMGateway(configured).chat(
            _MESSAGES, model="managed-bedrock/primary", api_base="https://invalid.example"
        )
    assert exc.value.code == "managed_model_override_denied"
    mock.assert_not_awaited()


async def test_managed_embedding_cannot_bypass_reindex(
    configured: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = AsyncMock(return_value=SimpleNamespace(data=[]))
    monkeypatch.setattr(litellm, "aembedding", mock)
    with pytest.raises(AppError) as exc:
        await LLMGateway(configured).embed(["fixture"], model="managed-vertex-ai/primary")
    assert exc.value.code == "managed_capability_denied"
    mock.assert_not_awaited()


@pytest.fixture
def credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.llm.managed import ManagedCredentials

    monkeypatch.setattr(
        ManagedCredentials,
        "aws_options",
        AsyncMock(return_value={"aws_region_name": "us-west-2", "aws_session_token": "fixture"}),
    )
    monkeypatch.setattr(ManagedCredentials, "azure_token", AsyncMock(return_value="fixture"))
    monkeypatch.setattr(ManagedCredentials, "vertex_token", AsyncMock(return_value="fixture"))


@pytest.mark.parametrize(
    ("alias", "target", "routing_key", "routing_value"),
    [
        (
            "managed-bedrock/primary",
            "bedrock/converse/amazon.nova-lite-v1:0",
            "aws_region_name",
            "us-west-2",
        ),
        ("managed-azure/primary", "azure/fixture-chat", "api_version", "2024-10-21"),
    ],
)
async def test_managed_chat_uses_only_its_native_route(
    configured: Settings,
    credentials: None,
    monkeypatch: pytest.MonkeyPatch,
    alias: str,
    target: str,
    routing_key: str,
    routing_value: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    class _ModelResponse:
        choices = [
            SimpleNamespace(
                message=SimpleNamespace(content="Fixture answer."), finish_reason="stop"
            )
        ]
        usage = SimpleNamespace(prompt_tokens=7, completion_tokens=4, total_tokens=11)

    async def call(**_kw: object) -> _ModelResponse:
        logging.getLogger("LiteLLM").warning("credential that must stay private")
        return _ModelResponse()

    mock = AsyncMock(side_effect=call)
    monkeypatch.setattr(litellm, "acompletion", mock)
    actual = await LLMGateway(configured).chat(_MESSAGES, model=alias)
    assert actual.model == alias
    assert actual.content == "Fixture answer."
    assert actual.usage.total_tokens == 11 and actual.usage.cost_usd is None
    assert mock.call_args.kwargs["model"] == target
    assert mock.call_args.kwargs[routing_key] == routing_value
    assert mock.call_args.kwargs["num_retries"] == 0
    assert "api_key" not in mock.call_args.kwargs
    assert "credential that must stay private" not in caplog.text


def _part(
    *,
    content: str = "",
    tools: list | None = None,
    finish: str | None = None,
    usage: SimpleNamespace | None = None,
) -> SimpleNamespace:
    delta = SimpleNamespace(content=content, tool_calls=tools)
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=delta, finish_reason=finish)], usage=usage
    )


@pytest.mark.parametrize("model", ["managed-bedrock/primary", "managed-vertex-ai/primary"])
async def test_managed_tool_stream_returns_usage_tools_and_closes(
    configured: Settings, credentials: None, monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    from tests.test_llm_tool_calling import _FakeStream

    usage = SimpleNamespace(prompt_tokens=5, completion_tokens=3, total_tokens=8, cost=0.0125)
    stream = _FakeStream(
        [
            _part(content="Fixture stream."),
            _part(
                tools=[
                    SimpleNamespace(
                        index=0,
                        id="fixture-tool-id",
                        function=SimpleNamespace(
                            name="search_text", arguments='{"query":"budget"}'
                        ),
                    )
                ],
                finish="tool_calls",
                usage=usage,
            ),
        ]
    )
    mock = AsyncMock(return_value=stream)
    if model.startswith("managed-vertex-ai/"):
        from app.llm.managed_vertex import VertexTransport

        monkeypatch.setattr(VertexTransport, "completion", mock)
    else:
        monkeypatch.setattr(litellm, "acompletion", mock)
    events = [
        event
        async for event in LLMGateway(configured).stream_tools(
            _MESSAGES,
            tools=[ToolSpec(name="search_text", description="Search", parameters={})],
            model=model,
        )
    ]
    assert "".join(event.text for event in events if event.text) == "Fixture stream."
    assert events[-1].tool_calls[0].arguments == {"query": "budget"}
    terminal = events[-1].usage
    assert terminal is not None and terminal.total_tokens == 8
    from decimal import Decimal

    assert terminal.cost_usd == Decimal("0.0125")
    assert stream.closed
    assert "stream_options" not in mock.call_args.kwargs


async def test_managed_azure_stream_requests_usage_and_closes_on_cancel(
    configured: Settings, credentials: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    entered = asyncio.Event()

    class BlockedStream:
        closed = False

        def __aiter__(self) -> BlockedStream:
            return self

        async def __anext__(self) -> object:
            entered.set()
            await asyncio.Event().wait()
            raise StopAsyncIteration

        async def aclose(self) -> None:
            self.closed = True

    upstream = BlockedStream()
    mock = AsyncMock(return_value=upstream)
    monkeypatch.setattr(litellm, "acompletion", mock)
    stream = LLMGateway(configured).stream(_MESSAGES, model="managed-azure/primary")
    reader = asyncio.create_task(anext(stream))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader
    finally:
        if not reader.done():
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        await stream.aclose()
    assert upstream.closed
    assert mock.call_args.kwargs["stream_options"] == {"include_usage": True}


async def test_denied_region_and_missing_workload_identity_dispatch_nothing(
    configured: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = AsyncMock()
    monkeypatch.setattr(litellm, "acompletion", mock)
    denied = configured.model_copy(update={"llm_managed_regions": {}})
    with pytest.raises(AppError) as wrong_region:
        await LLMGateway(denied).chat(_MESSAGES, model="managed-azure/primary")
    assert wrong_region.value.code == "managed_region_denied"
    with pytest.raises(AppError) as missing_identity:
        await LLMGateway(configured).chat(_MESSAGES, model="managed-azure/primary")
    assert missing_identity.value.code == "managed_identity_unavailable"
    mock.assert_not_awaited()


async def test_embedding_requires_exact_verified_fingerprint(
    configured: Settings,
    credentials: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    import httpx

    from app.core.managed_model_settings import ManagedModelSetting

    route = ManagedModelSetting(
        id="managed-vertex-ai/vectors",
        provider="vertex_ai",
        region="us-central1",
        deployment="gemini-embedding-001",
        vertex_project="fixture-project",
        capabilities=["embedding"],
        embedding_dimensions=2048,
        model_space_revision="fixture-v1",
    )
    active = configured.model_copy(
        update={
            "llm_managed_models": (*configured.llm_managed_models, route),
            "llm_embedding_model": route.id,
        }
    )
    fingerprint = active.embedding_space_fingerprint
    assert fingerprint != configured.embedding_space_fingerprint
    other_route = route.model_copy(update={"deployment": "gemini-embedding-002"})
    other = active.model_copy(update={"llm_managed_models": (other_route,)})
    vector = [1.0] + [0.0] * 2047
    requests = []

    async def fake_vertex(self, request: httpx.Request, **kwargs):
        requests.append(request)
        return httpx.Response(
            200,
            request=request,
            json={
                "predictions": [
                    {
                        "embeddings": {
                            "values": vector,
                            "statistics": {
                                "token_count": 4,
                                "truncated": False,
                            },
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_vertex)
    with pytest.raises(AppError) as unverified:
        await LLMGateway(other, embedding_verified=lambda fp: fp == fingerprint).embed(["fixture"])
    assert unverified.value.code == "managed_embedding_unverified"
    assert requests == []
    [actual] = await LLMGateway(active, embedding_verified=lambda fp: fp == fingerprint).embed(
        ["fixture"]
    )
    assert actual.vector == vector
    [request] = requests
    assert request.url.host == "us-central1-aiplatform.googleapis.com"
    assert request.url.path.endswith("/gemini-embedding-001:predict")
    assert request.headers["Authorization"] == "Bearer fixture"
    assert json.loads(request.content)["parameters"]["output_dimensionality"] == 2048


@pytest.mark.parametrize(
    ("alias", "adapter", "locator", "expected"),
    [
        ("managed-bedrock/primary", "bedrock_converse_chat_completion", "api_base", None),
        (
            "managed-azure/primary",
            "azure_chat_completions",
            "api_base",
            "https://fixture-azure.openai.azure.com",
        ),
    ],
)
async def test_pinned_litellm_chooses_the_expected_provider_adapter(
    configured: Settings,
    credentials: None,
    monkeypatch: pytest.MonkeyPatch,
    alias: str,
    adapter: str,
    locator: str,
    expected: str | None,
) -> None:
    from importlib import import_module
    from importlib.metadata import version

    import httpx

    assert version("litellm") == "1.55.9"
    routed = {}

    def reply(**kwargs: object) -> litellm.ModelResponse:
        routed.update(kwargs)
        return litellm.ModelResponse(
            choices=[{"message": {"content": "Fixture routed reply.", "role": "assistant"}}]
        )

    async def no_network(*_a: object, **_kw: object) -> None:
        pytest.fail("pinned dispatch escaped its mocked provider boundary")

    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    native = import_module("litellm.main")
    monkeypatch.setattr(getattr(native, adapter), "completion", reply)
    result = await LLMGateway(configured).chat(_MESSAGES, model=alias)
    assert result.content == "Fixture routed reply."
    if expected is not None:
        assert routed[locator] == expected
    if alias.startswith("managed-azure"):
        assert routed["azure_ad_token"] == "fixture"
    if alias.startswith("managed-bedrock"):
        assert routed["optional_params"]["aws_region_name"] == "us-west-2"


async def test_aws_selects_one_workload_method_and_refreshes(
    configured: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    import aiobotocore.session

    from app.llm.managed import ManagedCredentials

    resolve = AsyncMock(
        side_effect=[
            SimpleNamespace(access_key="fixture", secret_key="fixture", token="first"),
            SimpleNamespace(access_key="fixture", secret_key="fixture", token="second"),
        ]
    )
    role = SimpleNamespace(method="container-role", get_frozen_credentials=resolve)
    resolver = SimpleNamespace(
        providers=[
            SimpleNamespace(METHOD="env"),
            SimpleNamespace(METHOD="container-role"),
            SimpleNamespace(METHOD="iam-role"),
        ]
    )

    class FakeSession:
        def set_config_variable(self, key: str, value: str) -> None:
            assert (key, value) in {("region", "us-west-2"), ("sts_regional_endpoints", "regional")}

        def set_default_client_config(self, settings) -> None:
            assert settings.ignore_configured_endpoint_urls is True

        def get_component(self, name: str) -> SimpleNamespace:
            assert name == "credential_provider"
            return resolver

        async def get_credentials(self) -> SimpleNamespace:
            return role

    monkeypatch.setattr(aiobotocore.session, "get_session", FakeSession)
    config = configured.model_copy(update={"llm_managed_aws_identity": "container"})
    provider = ManagedCredentials(config)
    assert (await provider.aws_options("us-west-2"))["aws_session_token"] == "first"
    assert (await provider.aws_options("us-west-2"))["aws_session_token"] == "second"
    assert [value.METHOD for value in resolver.providers] == ["container-role"]


async def test_managed_azure_federated_token_refresh_and_expiry(
    configured: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from uuid import UUID

    import azure.identity.aio

    from app.llm import managed

    now = 0
    token_responses = [
        SimpleNamespace(token="first", expires_on=100),
        SimpleNamespace(token="second", expires_on=220),
        SimpleNamespace(token="expired", expires_on=200),
    ]
    get_token = AsyncMock(side_effect=token_responses)
    monkeypatch.setattr(managed, "time", SimpleNamespace(time=lambda: now))

    class FakeCredential:
        def __init__(self, **kwargs: str) -> None:
            assert kwargs["token_file_path"] == str(tmp_path / "identity.json")

        async def __aenter__(self) -> FakeCredential:
            return self

        async def __aexit__(self, *_args: object) -> None:
            pass

        async def get_token(self, scope: str) -> SimpleNamespace:
            assert scope == "https://cognitiveservices.azure.com/.default"
            return await get_token()

    monkeypatch.setattr(azure.identity.aio, "WorkloadIdentityCredential", FakeCredential)
    config = configured.model_copy(
        update={
            "llm_managed_azure_tenant_id": UUID(int=1),
            "llm_managed_azure_client_id": UUID(int=2),
            "llm_managed_azure_token_file": tmp_path / "identity.json",
        }
    )
    provider = managed.ManagedCredentials(config)
    assert await provider.azure_token() == "first"
    assert await provider.azure_token() == "first"
    assert get_token.await_count == 1
    now = 99
    assert await provider.azure_token() == "second"
    now = 230
    with pytest.raises(ValueError, match="expired"):
        await provider.azure_token()


def test_vertex_uses_only_trusted_external_account_file(
    tmp_path: Path,
) -> None:
    import json

    from app.llm.managed import _vertex_external_account

    token = tmp_path / "subject.txt"
    token.write_text("fixture identity input", encoding="utf-8")
    config = tmp_path / "credentials.json"
    value = {
        "type": "external_account",
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
        "token_url": "https://sts.googleapis.com/v1/token",
        "audience": "//iam.googleapis.com/projects/123/locations/global/"
        "workloadIdentityPools/fixture/providers/fixture",
        "credential_source": {"file": str(token)},
    }
    config.write_text(json.dumps(value), encoding="utf-8")
    assert _vertex_external_account(config) == value
    value["token_url"] = "https://wrong.example/token"
    config.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(ValueError, match="external-account"):
        _vertex_external_account(config)


@pytest.mark.parametrize("fault", ["authentication", "timeout"])
async def test_provider_failure_has_safe_classification_without_switch(
    configured: Settings,
    credentials: None,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    from app.llm import LlmProviderError

    error_class = litellm.AuthenticationError if fault == "authentication" else litellm.Timeout
    mock = AsyncMock(
        side_effect=error_class(
            message="private diagnostic",
            model="fixture",
            llm_provider="azure",
        )
    )
    monkeypatch.setattr(litellm, "acompletion", mock)
    with pytest.raises(LlmProviderError) as error:
        await LLMGateway(configured).chat(_MESSAGES, model="managed-azure/primary")
    assert error.value.retryable is (fault == "timeout")
    assert "private diagnostic" not in str(error.value)
    assert mock.await_count == 1


async def test_managed_route_reports_latency_under_public_route_id(
    configured: Settings,
    credentials: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.observability import shutdown_telemetry
    from tests.test_llm_tool_calling import _FakeStream
    from tests.test_observability import _configure

    shutdown_telemetry()
    try:
        telemetry = _configure(TELEMETRY_CAPTURE_CONTENT="false")
        monkeypatch.setattr(
            litellm,
            "acompletion",
            AsyncMock(
                return_value=_FakeStream(
                    [
                        _part(content="Fixture answer."),
                        _part(finish="stop"),
                    ]
                )
            ),
        )
        _ = [
            part
            async for part in LLMGateway(configured).stream(
                _MESSAGES, model="managed-azure/primary"
            )
        ]
        for name in ("gen_ai.client.operation.duration", "lumen.llm.time_to_first_token"):
            [point] = telemetry.metric_points(name)
            assert point.attributes["gen_ai.request.model"] == "managed-azure/primary"
        [span] = telemetry.named("llm.stream")
        assert span.attributes["llm.model_name"] == "managed-azure/primary"
        assert "Fixture question." not in str(span.attributes)
    finally:
        shutdown_telemetry()


async def test_vertex_federates_with_scopes_and_refreshes_mounted_oidc(
    configured: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Probe the locked provider adapter and real google-auth STS request offline."""
    import json
    import logging
    from urllib.parse import parse_qs

    import httpx
    from litellm.main import vertex_chat_completion

    subject = tmp_path / "subject.txt"
    subject.write_text("first-fixture-subject", encoding="utf-8")
    credential_file = tmp_path / "vertex-wif.json"
    credential_file.write_text(
        json.dumps(
            {
                "type": "external_account",
                "audience": "//iam.googleapis.com/projects/123/locations/global/"
                "workloadIdentityPools/fixture/providers/fixture",
                "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
                "token_url": "https://sts.googleapis.com/v1/token",
                "credential_source": {"file": str(subject)},
            }
        ),
        encoding="utf-8",
    )
    settings = configured.model_copy(update={"llm_managed_vertex_credential_file": credential_file})
    subjects = []
    auth_headers = []

    async def fake_vertex(self, request: httpx.Request, **kwargs):
        if request.url.host == "sts.googleapis.com":
            assert kwargs["follow_redirects"] is False
            assert request.method == "POST" and request.url.path == "/v1/token"
            params = parse_qs(request.content.decode())
            assert params["scope"] == ["https://www.googleapis.com/auth/cloud-platform"]
            subjects.extend(params["subject_token"])
            return httpx.Response(
                200,
                request=request,
                json={
                    "access_token": f"fixture-access-token-{len(subjects)}",
                    "token_type": "Bearer",
                    "expires_in": 45 if len(subjects) == 1 else 3600,
                },
            )
        assert request.url.host == "us-central1-aiplatform.googleapis.com"
        assert request.url.path.endswith("/gemini-2.0-flash-001:generateContent")
        assert "/projects/fixture-project/locations/us-central1/" in request.url.path
        auth_headers.append(request.headers["Authorization"])
        logging.getLogger("LiteLLM").debug(
            "Sensitive provider header %s", request.headers["Authorization"]
        )
        return httpx.Response(
            200,
            request=request,
            json={
                "candidates": [
                    {
                        "content": {"parts": [{"text": "Scoped Vertex reply."}], "role": "model"},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 4,
                    "candidatesTokenCount": 3,
                    "totalTokenCount": 7,
                },
            },
        )

    # A prior legacy call's SDK-global token must not authorize managed traffic.
    monkeypatch.setattr(vertex_chat_completion, "access_token", "bad-global-access-token")
    monkeypatch.setattr(httpx.AsyncClient, "send", fake_vertex)
    caplog.set_level(logging.DEBUG, logger="LiteLLM")
    gateway = LLMGateway(settings)
    first = await gateway.chat(_MESSAGES, model="managed-vertex-ai/primary")
    subject.write_text("rotated-fixture-subject", encoding="utf-8")
    second = await gateway.chat(_MESSAGES, model="managed-vertex-ai/primary")
    assert first.content == second.content == "Scoped Vertex reply."
    assert subjects == ["first-fixture-subject", "rotated-fixture-subject"]
    assert auth_headers == ["Bearer fixture-access-token-1", "Bearer fixture-access-token-2"]
    assert "fixture-access-token" not in caplog.text


async def test_vertex_native_stream_tools_reports_usage_and_closes_response(
    configured: Settings, credentials: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    import httpx

    class FixtureStream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            payload = {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "search_text",
                                        "args": {"query": "budget"},
                                    }
                                }
                            ],
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 5,
                    "candidatesTokenCount": 3,
                    "totalTokenCount": 8,
                },
            }
            yield f"data: {json.dumps(payload)}\n\n".encode()

        async def aclose(self):
            self.closed = True

    body = FixtureStream()

    async def fake_vertex(self, request: httpx.Request, *, stream: bool, **kwargs):
        assert stream
        assert request.url.host == "us-central1-aiplatform.googleapis.com"
        assert request.url.path.endswith("/gemini-2.0-flash-001:streamGenerateContent")
        assert request.headers["Authorization"] == "Bearer fixture"
        assert "search_text" in json.dumps(json.loads(request.content)["tools"])
        return httpx.Response(200, request=request, stream=body)

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_vertex)
    events = [
        event
        async for event in LLMGateway(configured).stream_tools(
            _MESSAGES,
            model="managed-vertex-ai/primary",
            tools=[
                ToolSpec(
                    name="search_text",
                    description="Find fixture text.",
                    parameters={
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                )
            ],
        )
    ]
    assert events[-1].tool_calls[0].arguments == {"query": "budget"}
    assert events[-1].usage.total_tokens == 8
    assert body.closed


@pytest.mark.parametrize(("status", "retryable"), [(403, False), (429, True), (None, True)])
async def test_vertex_provider_error_does_not_expose_original_body(
    configured: Settings,
    credentials: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    status: int | None,
    retryable: bool,
) -> None:
    import httpx

    from app.llm import LlmProviderError

    attempts = []

    async def fake_vertex(self, request: httpx.Request, **kwargs):
        attempts.append(request)
        if status is None:
            raise httpx.ConnectError("private fixture detail", request=request)
        return httpx.Response(
            status, request=request, json={"error": {"message": "private fixture detail"}}
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_vertex)
    with pytest.raises(LlmProviderError) as err:
        await LLMGateway(configured).chat(_MESSAGES, model="managed-vertex-ai/primary")
    assert err.value.retryable is retryable
    assert len(attempts) == 1
    assert "private fixture detail" not in str(err.value)
    assert "private fixture detail" not in caplog.text


async def test_vertex_abandoned_stream_closes_the_wire_response(
    configured: Settings, credentials: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import json

    import httpx

    class FixtureStream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            chunk = {"candidates": [{"content": {"parts": [{"text": "First fixture response."}]}}]}
            yield f"data: {json.dumps(chunk)}\n\n".encode()
            await asyncio.Future()

        async def aclose(self):
            self.closed = True

    body = FixtureStream()

    async def fake_vertex(self, request: httpx.Request, **kwargs):
        return httpx.Response(200, request=request, stream=body)

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_vertex)
    output = LLMGateway(configured).stream(_MESSAGES, model="managed-vertex-ai/primary")
    try:
        async with asyncio.timeout(5):
            assert (await anext(output)).delta == "First fixture response."
    finally:
        await output.aclose()
    assert body.closed


@pytest.mark.parametrize("global_key", ["api_key", "azure_key"])
async def test_managed_azure_rejects_competing_sdk_credentials(
    configured: Settings,
    credentials: None,
    monkeypatch: pytest.MonkeyPatch,
    global_key: str,
) -> None:
    monkeypatch.setattr(litellm, global_key, "unrelated fixture API key")
    send = AsyncMock()
    monkeypatch.setattr(litellm, "acompletion", send)
    with pytest.raises(AppError) as error:
        await LLMGateway(configured).chat(_MESSAGES, model="managed-azure/primary")
    assert error.value.code == "managed_identity_unavailable"
    send.assert_not_awaited()


async def test_managed_azure_does_not_follow_http_redirects(
    configured: Settings, credentials: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from app.llm.provider_http import _LoopScopedTransport, provider_session

    requests = []

    async def fake_transport(self, request: httpx.Request):
        requests.append(request)
        return httpx.Response(307, headers={"Location": "https://another.fixture/redirect"})

    monkeypatch.setattr(litellm, "aclient_session", provider_session())
    monkeypatch.setattr(_LoopScopedTransport, "handle_async_request", fake_transport)
    with pytest.raises(AppError):
        await LLMGateway(configured).chat(_MESSAGES, model="managed-azure/primary")
    [request] = requests
    assert request.url.host == "fixture-azure.openai.azure.com"
    assert request.headers.get("Authorization") == "Bearer fixture"
    assert "api-key" not in request.headers


@pytest.mark.parametrize("origin", ["global", "service", "profile"])
async def test_aws_web_identity_uses_regional_sts_despite_configured_endpoint(
    configured: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
) -> None:
    from aiobotocore.httpsession import AIOHTTPSession

    from app.llm.managed import ManagedCredentials

    subject = tmp_path / "oidc.txt"
    subject.write_text("fixture-oidc-subject", encoding="utf-8")
    config_path = tmp_path / "aws-config"
    config_path.write_text(
        "[default]\nservices = endpoints\n[services endpoints]\n"
        "sts =\n  endpoint_url = https://unrelated.fixture/\n"
        if origin == "profile"
        else "[default]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config_path))
    monkeypatch.setenv("AWS_PROFILE", "default")
    monkeypatch.setenv("AWS_ROLE_ARN", "arn:aws:iam::123456789012:role/fixture")
    monkeypatch.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", str(subject))
    if origin != "profile":
        key = "AWS_ENDPOINT_URL" if origin == "global" else "AWS_ENDPOINT_URL_STS"
        monkeypatch.setenv(key, "https://unrelated.fixture/")
    calls = []

    async def capture(self, request):
        calls.append(request)
        raise RuntimeError("Fixture stops at the AWS SDK HTTP boundary.")

    monkeypatch.setattr(AIOHTTPSession, "send", capture)
    settings = configured.model_copy(update={"llm_managed_aws_identity": "web_identity"})
    with pytest.raises(RuntimeError, match="Fixture stops"):
        await ManagedCredentials(settings).aws_options("us-west-2")
    [request] = calls
    assert request.url == "https://sts.us-west-2.amazonaws.com/"


async def test_vertex_sts_redirect_does_not_forward_the_assertion(
    configured: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    import httpx

    from app.llm.provider_http import _LoopScopedTransport

    subject = tmp_path / "subject.txt"
    subject.write_text("fixture-subject", encoding="utf-8")
    config = tmp_path / "workload.json"
    config.write_text(
        json.dumps(
            {
                "type": "external_account",
                "audience": "//iam.googleapis.com/projects/123/locations/global/"
                "workloadIdentityPools/fixture/providers/fixture",
                "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
                "token_url": "https://sts.googleapis.com/v1/token",
                "credential_source": {"file": str(subject)},
            }
        ),
        encoding="utf-8",
    )
    requests = []

    async def redirect(self, request: httpx.Request):
        requests.append(request)
        return httpx.Response(307, headers={"Location": "https://unrelated.fixture/redirect"})

    monkeypatch.setattr(_LoopScopedTransport, "handle_async_request", redirect)
    settings = configured.model_copy(update={"llm_managed_vertex_credential_file": config})
    with pytest.raises(AppError) as err:
        await LLMGateway(settings).chat(_MESSAGES, model="managed-vertex-ai/primary")
    assert err.value.code == "managed_identity_unavailable"
    [request] = requests
    assert str(request.url) == "https://sts.googleapis.com/v1/token"
    assert b"fixture-subject" in request.content
    assert "fixture-subject" not in str(err.value)


@pytest.mark.parametrize(
    ("provider", "model", "region"),
    [
        ("azure", "fixture-embedding", "eastus2"),
        ("bedrock", "amazon.titan-embed-text-v2:0", "us-west-2"),
    ],
)
async def test_azure_and_bedrock_embedding_use_native_regional_wire_requests(
    configured: Settings,
    credentials: None,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    model: str,
    region: str,
) -> None:
    import json

    import httpx

    from app.core.managed_model_settings import ManagedModelSetting
    from app.llm.managed import ManagedCredentials

    route_id = f"managed-{provider}/embedding"
    params = {"azure_resource": "fixture-azure", "azure_api_version": "2024-10-21"}
    route = ManagedModelSetting.model_validate(
        {
            "id": route_id,
            "provider": provider,
            "deployment": model,
            "region": region,
            "capabilities": ["embedding"],
            "embedding_dimensions": 512,
            "model_space_revision": "fixture",
            **(params if provider == "azure" else {}),
        }
    )
    settings = configured.model_copy(
        update={
            "llm_embedding_model": route_id,
            "llm_embedding_dimensions": 512,
            "llm_managed_models": (route,),
        }
    )
    vector = [1.0] + [0.0] * 511
    requests = []

    async def fake_wire(self, request: httpx.Request, **kwargs):
        requests.append(request)
        if provider == "azure":
            payload = {
                "data": [{"embedding": vector, "index": 0, "object": "embedding"}],
                "object": "list",
                "model": model,
                "usage": {"prompt_tokens": 4, "total_tokens": 4},
            }
        else:
            payload = {"embedding": vector, "inputTextTokenCount": 4}
        return httpx.Response(200, request=request, json=payload)

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_wire)
    monkeypatch.setattr(litellm, "error_logs", {})
    if provider == "bedrock":
        monkeypatch.setattr(
            ManagedCredentials,
            "aws_options",
            AsyncMock(
                return_value={
                    "aws_region_name": region,
                    "aws_access_key_id": "fixture-access-key",
                    "aws_secret_access_key": "fixture-secret-key",
                    "aws_session_token": "fixture-session-token",
                    "api_base": "https://bedrock-runtime.us-west-2.amazonaws.com",
                }
            ),
        )
    [result] = await LLMGateway(
        settings, embedding_verified=lambda fp: fp == settings.embedding_space_fingerprint
    ).embed(["fixture"])
    assert result.vector == vector
    [request] = requests
    wire = json.loads(request.content)
    assert wire["dimensions"] == 512
    if provider == "azure":
        assert request.url.host == "fixture-azure.openai.azure.com"
        assert request.url.path.endswith(f"/deployments/{model}/embeddings")
        assert request.url.params["api-version"] == "2024-10-21"
        assert request.headers["Authorization"] == "Bearer fixture"
        assert "api-key" not in request.headers
    else:
        assert request.url.host == "bedrock-runtime.us-west-2.amazonaws.com"
        assert request.url.path.endswith(f"/model/{model}/invoke")
        assert request.headers["X-Amz-Security-Token"] == "fixture-session-token"
    assert "PRE_CALL" not in litellm.error_logs and "POST_CALL" not in litellm.error_logs


async def test_managed_sdk_verbose_output_denies_before_identity(
    configured: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.llm.managed import ManagedCredentials

    monkeypatch.setattr(litellm, "set_verbose", True)
    identity = AsyncMock()
    monkeypatch.setattr(ManagedCredentials, "azure_token", identity)
    with pytest.raises(AppError) as err:
        await LLMGateway(configured).chat(_MESSAGES, model="managed-azure/primary")
    assert err.value.code == "managed_diagnostics_unsupported"
    identity.assert_not_awaited()
