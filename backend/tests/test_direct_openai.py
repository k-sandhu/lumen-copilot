from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from app.llm.direct_openai import OpenAIResponseError, OpenAITransport

_MODEL = "gpt-6.2-sol"
_KEY = "synthetic-openai-credential"
_INPUT: list[dict[str, Any]] = [{"role": "user", "content": "Synthetic prompt"}]
_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "lookup",
        "description": "Fixture read",
        "parameters": {
            "type": "object",
            "properties": {"value": {"type": "integer"}},
            "required": ["value"],
            "additionalProperties": False,
        },
    },
}
_REASONING = {
    "type": "reasoning",
    "id": "rs_synthetic",
    "summary": [],
    "encrypted_content": "synthetic-opaque-state",
}
_TOOL_CALL = {
    "type": "function_call",
    "id": "fc_synthetic",
    "call_id": "call_synthetic",
    "name": "lookup",
    "arguments": '{"value": 7}',
    "status": "completed",
}
_USAGE = {
    "input_tokens": 12,
    "input_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 2},
    "output_tokens": 5,
    "output_tokens_details": {"reasoning_tokens": 2},
    "total_tokens": 17,
}


def _mock_http(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> list[httpx.AsyncClient]:
    client_type = httpx.AsyncClient
    clients: list[httpx.AsyncClient] = []

    def build(**kwargs: Any) -> httpx.AsyncClient:
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        client = client_type(transport=httpx.MockTransport(handler), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", build)
    return clients


def _message(text: str) -> dict[str, Any]:
    return {
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def _response(*output: dict[str, Any], usage: Any = _USAGE, **kwargs: Any) -> dict[str, Any]:
    return {"status": "completed", "output": list(output), "usage": usage, **kwargs}


def _frame(event_type: str, **data: Any) -> bytes:
    return (
        f"event: {event_type}\r\ndata: {json.dumps({'type': event_type, **data})}\r\n\r\n".encode()
    )


def _tool_events() -> bytes:
    return b"".join(
        [
            _frame("response.output_item.added", output_index=0, item=_REASONING),
            _frame("response.reasoning_summary_text.delta", delta="synthetic hidden thought"),
            _frame("response.output_text.delta", delta="Checking."),
            _frame(
                "response.output_item.added",
                output_index=2,
                item={**_TOOL_CALL, "arguments": "", "status": "in_progress"},
            ),
            _frame(
                "response.function_call_arguments.delta",
                output_index=2,
                item_id="fc_synthetic",
                delta='{"value":',
            ),
            _frame(
                "response.function_call_arguments.delta",
                output_index=2,
                item_id="fc_synthetic",
                delta=" 7}",
            ),
            _frame(
                "response.function_call_arguments.done",
                output_index=2,
                item_id="fc_synthetic",
                arguments=_TOOL_CALL["arguments"],
            ),
            _frame("response.output_item.done", output_index=2, item=_TOOL_CALL),
            _frame(
                "response.completed",
                response=_response(_REASONING, _message("Checking."), _TOOL_CALL),
            ),
            b"data: [DONE]\r\n\r\n",
        ]
    )


def _sse(data: bytes | httpx.AsyncByteStream) -> httpx.Response:
    headers = {"Content-Type": "text/event-stream"}
    if isinstance(data, bytes):
        return httpx.Response(200, headers=headers, content=data)
    return httpx.Response(200, headers=headers, stream=data)


@pytest.mark.asyncio
async def test_openai_stateless_nonstream_uses_fixed_tls_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-key-must-not-be-used")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.openai.com/v1/responses"
        assert request.method == "POST"
        assert request.headers["Authorization"] == f"Bearer {_KEY}"
        assert json.loads(request.content) == {
            "model": _MODEL,
            "input": [{"role": "developer", "content": "Synthetic instruction"}, *_INPUT],
            "store": False,
            "stream": False,
            "max_output_tokens": 25,
        }
        assert request.extensions["timeout"]["read"] == 7
        return httpx.Response(200, json=_response(_REASONING, _message("Synthetic answer")))

    clients = _mock_http(monkeypatch, handler)
    transport = OpenAITransport(_KEY)
    output = await transport.completion(
        model=_MODEL,
        messages=[{"role": "system", "content": "Synthetic instruction"}, *_INPUT],
        stream=False,
        timeout=7,
        max_tokens=25,
    )
    assert _KEY not in repr(transport)
    assert "synthetic-opaque-state" not in repr(output)
    assert output.choices[0].message.content == "Synthetic answer"
    assert output.choices[0].finish_reason == "stop"
    assert output.usage.prompt_tokens == 12
    assert output.usage.completion_tokens == 5
    assert output.usage.total_tokens == 17
    assert output.usage.prompt_tokens_details.cached_tokens == 3
    assert output.usage.prompt_tokens_details.cache_write_tokens == 2
    assert not hasattr(output.usage, "cost")
    assert clients[0].is_closed


@pytest.mark.asyncio
async def test_openai_maps_text_and_function_stream_fragments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["tools"] == [{"type": "function", "strict": True, **_TOOL["function"]}]
        assert payload["tool_choice"] == {"type": "function", "name": "lookup"}
        assert payload["store"] is False
        return _sse(_tool_events())

    clients = _mock_http(monkeypatch, handler)
    stream = await OpenAITransport(_KEY).completion(
        model=_MODEL,
        messages=_INPUT,
        stream=True,
        timeout=7,
        tools=[_TOOL],
        tool_choice={"type": "function", "function": {"name": "lookup"}},
    )
    chunks = [part async for part in stream]
    await stream.aclose()
    assert "synthetic hidden thought" not in repr(chunks)
    assert "synthetic-opaque-state" not in repr(chunks)
    assert "".join(part.choices[0].delta.content or "" for part in chunks) == "Checking."
    fragments = [fragment for part in chunks for fragment in part.choices[0].delta.tool_calls or ()]
    assert {fragment.index for fragment in fragments} == {2}
    assert fragments[0].id == "call_synthetic"
    assert fragments[0].function.name == "lookup"
    assert (
        "".join(fragment.function.arguments or "" for fragment in fragments)
        == _TOOL_CALL["arguments"]
    )
    assert chunks[-1].choices[0].finish_reason == "tool_calls"
    assert chunks[-1].usage.prompt_tokens == 12
    assert clients[0].is_closed


@pytest.mark.asyncio
async def test_stateless_tool_roundtrip_replays_exact_prior_scope_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.llm.direct_replay import direct_answer_scope

    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            assert payload["include"] == ["reasoning.encrypted_content"]
            return _sse(_tool_events())
        return httpx.Response(200, json=_response(_message("Done")))

    _mock_http(monkeypatch, handler)
    assistant = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_synthetic",
                "type": "function",
                "function": {"name": "lookup", "arguments": '{ "value" : 7 }'},
            }
        ],
    }
    result = {"role": "tool", "name": "lookup", "tool_call_id": "call_synthetic", "content": "7"}
    with direct_answer_scope():
        provider = OpenAITransport(_KEY)
        stream = await provider.completion(
            model=_MODEL, messages=_INPUT, stream=True, timeout=7, tools=[_TOOL], tool_choice="auto"
        )
        assert [part async for part in stream]
        returned = await provider.completion(
            model=_MODEL, messages=[*_INPUT, assistant, result], stream=False, timeout=7
        )
        assert returned.choices[0].message.content == "Done"
        # Changing prior history prevents the opaque replay even inside the same answer.
        await provider.completion(
            model=_MODEL,
            messages=[{"role": "user", "content": "Edited input"}, assistant, result],
            stream=False,
            timeout=7,
        )
        # Same history and call IDs never transfer replay state between credentials.
        await OpenAITransport("synthetic-different-credential").completion(
            model=_MODEL, messages=[*_INPUT, assistant, result], stream=False, timeout=7
        )
        changed = json.loads(json.dumps(assistant))
        changed["tool_calls"][0]["function"]["arguments"] = '{"value": 8}'
        await provider.completion(
            model=_MODEL, messages=[*_INPUT, changed, result], stream=False, timeout=7
        )
    await provider.completion(
        model=_MODEL, messages=[*_INPUT, assistant, result], stream=False, timeout=7
    )
    assert all(not req["store"] and "previous_response_id" not in req for req in requests)
    assert requests[1]["input"] == [
        *_INPUT,
        _REASONING,
        _TOOL_CALL,
        {"type": "function_call_output", "call_id": "call_synthetic", "output": "7"},
    ]
    for index, request in enumerate(requests[2:], start=2):
        assert _REASONING not in request["input"]
        assert request["input"][-2] == {
            "type": "function_call",
            "call_id": "call_synthetic",
            "name": "lookup",
            "arguments": '{"value": 8}' if index == 4 else '{ "value" : 7 }',
        }


@pytest.mark.asyncio
async def test_openai_refuses_excessive_replay_without_retaining_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.llm import direct_openai
    from app.llm.direct_replay import direct_answer_scope, replay_items

    monkeypatch.setattr(direct_openai, "_MAX_REPLAY", 128)
    _mock_http(monkeypatch, lambda _: _sse(_tool_events()))
    with direct_answer_scope():
        stream = await OpenAITransport(_KEY).completion(
            model=_MODEL, messages=_INPUT, stream=True, timeout=7, tools=[_TOOL]
        )
        with pytest.raises(OpenAIResponseError, match="OpenAI Responses request failed"):
            _ = [part async for part in stream]
        assert replay_items(_MODEL) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [307, 401, 429, 500])
async def test_openai_rejects_redirects_and_sanitizes_provider_errors(
    monkeypatch: pytest.MonkeyPatch, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return httpx.Response(
            status,
            headers={"Location": "https://wrong-destination.invalid"},
            json={"error": {"message": f"Provider diagnostic with {_KEY} and synthetic prompt"}},
        )

    clients = _mock_http(monkeypatch, handler)
    with pytest.raises(OpenAIResponseError) as raised:
        await OpenAITransport(_KEY).completion(
            model=_MODEL, messages=_INPUT, stream=False, timeout=7
        )
    assert raised.value.status_code == status
    assert _KEY not in str(raised.value)
    assert _KEY not in caplog.text
    assert "diagnostic" not in str(raised.value)
    assert urls == ["https://api.openai.com/v1/responses"]
    assert clients[0].is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [{"api_key": "shadow"}, {"api_base": "https://wrong.invalid"}])
async def test_openai_rejects_transport_overrides_before_dispatch(
    monkeypatch: pytest.MonkeyPatch, override: dict[str, Any]
) -> None:
    def fail(_: httpx.Request) -> httpx.Response:
        pytest.fail("unexpected dispatch")

    _mock_http(monkeypatch, fail)
    with pytest.raises(OpenAIResponseError) as raised:
        await OpenAITransport(_KEY).completion(
            model=_MODEL, messages=_INPUT, stream=True, timeout=7, **override
        )
    assert raised.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        b"data: {malformed synthetic payload}\r\n\r\n",
        _frame("response.output_text.delta", delta="prior text") + b"data: [DONE]\r\n\r\n",
        _frame(
            "response.function_call_arguments.delta",
            output_index=2,
            item_id="fc_unbound",
            delta="{}",
        ),
        _frame("response.failed", response={"error": {"message": "synthetic diagnostic"}}),
    ],
)
async def test_openai_refuses_a_malformed_or_unsettled_stream(
    monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
    clients = _mock_http(monkeypatch, lambda _: _sse(data))
    stream = await OpenAITransport(_KEY).completion(
        model=_MODEL, messages=_INPUT, stream=True, timeout=7
    )
    with pytest.raises(OpenAIResponseError) as raised:
        _ = [part async for part in stream]
    assert raised.value.status_code == 502
    assert "synthetic" not in str(raised.value)
    assert clients[0].is_closed


@pytest.mark.asyncio
async def test_openai_keeps_missing_usage_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_http(
        monkeypatch, lambda _: httpx.Response(200, json=_response(_message("Done"), usage=None))
    )
    result = await OpenAITransport(_KEY).completion(
        model=_MODEL, messages=_INPUT, stream=False, timeout=7
    )
    assert result.usage is None


@pytest.mark.asyncio
async def test_openai_stream_maps_token_incompletion_to_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = _frame("response.output_text.delta", delta="Bounded") + _frame(
        "response.incomplete",
        response=_response(
            _message("Bounded"),
            status="incomplete",
            incomplete_details={"reason": "max_output_tokens"},
        ),
    )
    _mock_http(monkeypatch, lambda _: _sse(body))
    stream = await OpenAITransport(_KEY).completion(
        model=_MODEL, messages=_INPUT, stream=True, timeout=7
    )
    output = [part async for part in stream]
    assert output[0].choices[0].delta.content == "Bounded"
    assert output[-1].choices[0].finish_reason == "length"
    assert output[-1].usage.total_tokens == 17


@pytest.mark.asyncio
async def test_openai_closes_transport_during_mid_stream_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waiting = asyncio.Event()

    class Parked(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield _frame("response.output_text.delta", delta="First text")
            waiting.set()
            await asyncio.Future()

        async def aclose(self) -> None:
            self.closed = True

    body = Parked()
    clients = _mock_http(monkeypatch, lambda _: _sse(body))
    stream = await OpenAITransport(_KEY).completion(
        model=_MODEL, messages=_INPUT, stream=True, timeout=7
    )
    assert (await anext(aiter(stream))).choices[0].delta.content == "First text"
    next_event = asyncio.create_task(anext(aiter(stream)))
    await asyncio.wait_for(waiting.wait(), timeout=2)
    next_event.cancel()
    with pytest.raises(asyncio.CancelledError):
        await next_event
    assert body.closed
    assert clients[0].is_closed
    await stream.aclose()


async def test_remapped_web_call_restores_native_id_and_encrypted_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.domain.llm import ChatMessage, Role, ToolSpec
    from app.llm.direct_replay import direct_answer_scope
    from app.llm.gateway import LLMGateway
    from tests.test_llm_gateway import _settings

    model = "direct/openai/" + _MODEL
    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content)["input"])
        if len(captured) == 1:
            return _sse(_tool_events().replace(b"lookup", b"web_search"))
        return httpx.Response(200, json=_response(_message("OK")))

    _mock_http(monkeypatch, handler)
    gw = LLMGateway(_settings(LUMEN_DIRECT_OPENAI_KEY=_KEY, LUMEN_DIRECT_CHAT_MODELS=[model]))
    messages = [ChatMessage(Role.USER, "Synthetic prompt")]
    with direct_answer_scope():
        events = [
            e
            async for e in gw.stream_tools(
                messages,
                model=model,
                tools=[ToolSpec("web_search", "fixture", _TOOL["function"]["parameters"])],
            )
        ]
        [call] = events[-1].tool_calls
        assert call.id == "call_1_0"
        await gw.chat(
            [
                *messages,
                ChatMessage(Role.ASSISTANT, "", tool_calls=(call,)),
                ChatMessage(Role.TOOL, "result", name=call.name, tool_call_id=call.id),
            ],
            model=model,
        )
    assert _REASONING in captured[1]
    assert captured[1][-1]["call_id"] == captured[1][-2]["call_id"] == "call_synthetic"
