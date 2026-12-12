"""Offline Gemini Developer API transport checks for spec 0050."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from app.llm import direct_google
from app.llm.direct_google import GoogleResponseError, GoogleTransport
from app.llm.direct_replay import direct_answer_scope

_MODEL = "gemini-3.8-flash"
_KEY = "synthetic-google-only"
_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{_MODEL}"
_PROMPT = [{"role": "user", "content": "Synthetic lookup"}]
_TOOL = {
    "type": "function",
    "function": {
        "name": "lookup",
        "description": "Synthetic read",
        "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}},
    },
}
_TOKENS = {
    "promptTokenCount": 14,
    "toolUsePromptTokenCount": 2,
    "cachedContentTokenCount": 4,
    "candidatesTokenCount": 5,
    "thoughtsTokenCount": 3,
    "totalTokenCount": 24,
}


def _install(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> list[httpx.AsyncClient]:
    clients: list[httpx.AsyncClient] = []

    def client(**kwargs: Any) -> httpx.AsyncClient:
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        instance = httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)
        clients.append(instance)
        return instance

    monkeypatch.setattr(direct_google, "_client", client)
    return clients


def _answer(*parts: dict[str, Any], reason: str = "STOP", **extra: Any) -> dict[str, Any]:
    return {
        "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": reason}],
        **extra,
    }


def _data(body: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(body)}\r\n\r\n".encode()


async def _call(**options: Any) -> Any:
    return await GoogleTransport(_KEY).completion(
        **{"model": _MODEL, "messages": _PROMPT, "timeout": 2, **options}
    )


async def test_exact_target_system_prompt_named_tool_and_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and str(request.url) == _URL + ":generateContent"
        assert request.headers["x-goog-api-key"] == _KEY
        assert "authorization" not in request.headers and _KEY not in str(request.url)
        body = json.loads(request.content)
        assert body["systemInstruction"] == {"parts": [{"text": "Use synthetic inputs only."}]}
        assert body["contents"] == [{"role": "user", "parts": [{"text": "Synthetic lookup"}]}]
        assert body["generationConfig"]["maxOutputTokens"] == 128
        assert body["tools"] == [
            {
                "functionDeclarations": [
                    {
                        "name": "lookup",
                        "description": "Synthetic read",
                        "parametersJsonSchema": _TOOL["function"]["parameters"],
                    }
                ]
            }
        ]
        assert body["toolConfig"]["functionCallingConfig"] == {
            "mode": "ANY",
            "allowedFunctionNames": ["lookup"],
        }
        return httpx.Response(
            200,
            json=_answer(
                {"thought": True, "text": "private-thought"},
                {"text": "Fixture reply", "thoughtSignature": "opaque-text-signature"},
                reason="MAX_TOKENS",
                usageMetadata=_TOKENS,
            ),
        )

    clients = _install(monkeypatch, handler)
    reply = await _call(
        messages=[{"role": "system", "content": "Use synthetic inputs only."}, *_PROMPT],
        tools=[_TOOL],
        tool_choice={"type": "function", "function": {"name": "lookup"}},
        max_tokens=128,
    )
    assert reply.choices[0].message.content == "Fixture reply"
    assert reply.choices[0].finish_reason == "length"
    assert reply.usage.prompt_tokens == 16 and reply.usage.completion_tokens == 8
    assert reply.usage.total_tokens == 24 and reply.usage.prompt_tokens_details.cached_tokens == 4
    assert "opaque" not in repr(reply) and "private-thought" not in repr(reply)
    assert clients[0].is_closed


async def test_parallel_calls_replay_same_parts_and_responses_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = [
        {
            "functionCall": {"id": "native-first", "name": "lookup", "args": {"n": 2}},
            "thoughtSignature": "opaque-first",
        },
        {"functionCall": {"id": "native-second", "name": "lookup", "args": {"n": 3}}},
    ]
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if request.url.params.get("alt") == "sse":
            assert str(request.url) == _URL + ":streamGenerateContent?alt=sse"
            frames = [
                {"candidates": [{"content": {"parts": [{"thought": True, "text": "hidden"}]}}]},
                {"candidates": [{"content": {"parts": [calls[0]]}}]},
                _answer(calls[1]),
                {"usageMetadata": _TOKENS},
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"".join(map(_data, frames)),
            )
        return httpx.Response(200, json=_answer({"text": "Finished"}))

    clients = _install(monkeypatch, handler)
    with direct_answer_scope():
        stream = await _call(stream=True, tools=[_TOOL], tool_choice="auto")
        frames = [frame async for frame in stream]
        assert frames[-1].choices[0].finish_reason == "tool_calls"
        assert frames[-1].usage.total_tokens == 24
        assert "opaque-first" not in repr(frames) and "hidden" not in repr(frames)
        fragments = [
            f for frame in frames for choice in frame.choices for f in choice.delta.tool_calls
        ]
        assert [f.index for f in fragments] == [0, 1]
        assert len({f.id for f in fragments}) == 2
        history = [
            *_PROMPT,
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": fragment.id, "type": "function", "function": vars(fragment.function)}
                    for fragment in fragments
                ],
            },
            {"role": "tool", "tool_call_id": fragments[1].id, "content": "second result"},
            {"role": "tool", "tool_call_id": fragments[0].id, "content": "first result"},
        ]
        await _call(messages=history, tools=[_TOOL], tool_choice="none")
        assert requests[1]["contents"][-2]["parts"] == calls
        assert requests[1]["contents"][-1] == {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "id": "native-first",
                        "name": "lookup",
                        "response": {"output": "first result"},
                    }
                },
                {
                    "functionResponse": {
                        "id": "native-second",
                        "name": "lookup",
                        "response": {"output": "second result"},
                    }
                },
            ],
        }
        assert requests[1]["toolConfig"]["functionCallingConfig"]["mode"] == "NONE"
        await _call(
            messages=[{"role": "user", "content": "Changed scope"}, *history[1:]],
            tools=[_TOOL],
        )
        assert "opaque-first" not in repr(requests[2])
        assert "native-first" not in repr(requests[2])
        changed = json.loads(json.dumps(history))
        changed[1]["tool_calls"][0]["function"]["arguments"] = '{"n":3}'
        await _call(messages=changed, tools=[_TOOL])
        assert "opaque-first" not in repr(requests[3])
        await GoogleTransport("synthetic-rotated-key").completion(
            model=_MODEL, messages=history, timeout=2, tools=[_TOOL]
        )
        assert "opaque-first" not in repr(requests[4])

        omitted = [
            history[0],
            {**history[1], "tool_calls": history[1]["tool_calls"][:1]},
            history[-1],
        ]
        reordered = [
            history[0],
            {**history[1], "tool_calls": list(reversed(history[1]["tool_calls"]))},
            *history[2:],
        ]
        changed_sibling = json.loads(json.dumps(history))
        changed_sibling[1]["tool_calls"][1]["function"]["arguments"] = '{"n":4}'
        for changed_group in (omitted, reordered, changed_sibling):
            await _call(messages=changed_group, tools=[_TOOL])
        assert all("opaque-first" not in repr(request) for request in requests[5:8])

    with direct_answer_scope():
        reply = await _call(messages=history, tools=[_TOOL])
    assert reply.usage is None
    assert "opaque-first" not in repr(requests[-1])
    assert all(client.is_closed for client in clients)


async def test_gateway_replays_web_search_under_its_remapped_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.domain.llm import ChatMessage, Role, ToolSpec
    from app.llm.gateway import LLMGateway
    from tests.test_llm_gateway import _settings

    direct_model = f"direct/google/{_MODEL}"
    requests: list[dict[str, Any]] = []
    original = {
        "functionCall": {"id": "native-web", "name": "web_search", "args": {"query": "fixture"}},
        "thoughtSignature": "opaque-web-state",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        frame = _answer(original) if len(requests) == 1 else _answer({"text": "Fixture complete."})
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_data(frame)
        )

    _install(monkeypatch, handler)
    gateway = LLMGateway(
        _settings(LUMEN_DIRECT_CHAT_MODELS=json.dumps([direct_model]), LUMEN_DIRECT_GOOGLE_KEY=_KEY)
    )
    messages = [ChatMessage(role=Role.USER, content="Synthetic lookup")]
    tools = [ToolSpec(name="web_search", description="Fixture", parameters={"type": "object"})]

    with direct_answer_scope():
        first = [
            event async for event in gateway.stream_tools(messages, tools=tools, model=direct_model)
        ]
        [call] = first[-1].tool_calls
        assert call.id == "call_1_0" and call.name == "web_search"
        continuation = [
            *messages,
            ChatMessage(role=Role.ASSISTANT, content="", tool_calls=(call,)),
            ChatMessage(
                role=Role.TOOL, content="Offline result", tool_call_id=call.id, name=call.name
            ),
        ]
        second = [
            event
            async for event in gateway.stream_tools(continuation, tools=tools, model=direct_model)
        ]

    assert "opaque-web-state" not in repr(first) + repr(second)
    assert requests[1]["contents"][-2]["parts"] == [original]
    assert requests[1]["contents"][-1]["parts"][0]["functionResponse"]["id"] == "native-web"
    assert "".join(event.text for event in second) == "Fixture complete."


@pytest.mark.parametrize(
    "overrides",
    [
        {"model": "gemini-unsupported"},
        {"model": "../unexpected"},
        {"api_base": "https://external.invalid"},
        {"api_key": "other-key"},
        {"tool_choice": "required"},
    ],
)
async def test_rejects_unconfigured_model_override_or_missing_tool(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any]
) -> None:
    def unused(_: httpx.Request) -> httpx.Response:
        pytest.fail("Invalid request reached the network boundary")

    _install(monkeypatch, unused)
    with pytest.raises(GoogleResponseError, match="Google Gemini") as exc:
        await _call(**overrides)
    assert exc.value.status_code == 400


@pytest.mark.parametrize(("status", "expected"), [(302, 302), (429, 429), (200, 502)])
async def test_safe_http_and_truncated_stream_failures(
    monkeypatch: pytest.MonkeyPatch, status: int, expected: int
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            headers={"content-type": "text/event-stream", "location": "https://external.invalid"},
            content=b'data: {"provider_secret_body": "do-not-copy"}\n\n',
        )

    clients = _install(monkeypatch, handler)
    with pytest.raises(GoogleResponseError) as exc:
        stream = await _call(stream=True)
        async for _ in stream:
            pass
    assert exc.value.status_code == expected
    assert "do-not-copy" not in str(exc.value)
    assert len(clients) == 1 and clients[0].is_closed


class _Stalled(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.started.set()
        await asyncio.Event().wait()
        yield b""

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.parametrize("started", [False, True])
async def test_closes_on_cancel_or_before_iteration(
    monkeypatch: pytest.MonkeyPatch, started: bool
) -> None:
    stalled = _Stalled()
    clients = _install(
        monkeypatch,
        lambda _: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=stalled
        ),
    )
    stream = await _call(stream=True)
    if started:
        pending = asyncio.create_task(anext(stream))
        await asyncio.wait_for(stalled.started.wait(), timeout=5)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    await stream.aclose()
    assert stalled.closed and clients[0].is_closed


async def test_block_after_function_cannot_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.errors import AppError
    from app.domain.llm import ChatMessage, Role, ToolSpec
    from app.llm.gateway import LLMGateway
    from tests.test_llm_gateway import _settings

    model = "direct/google/" + _MODEL
    frame = {
        "candidates": [{"content": {"parts": [{"functionCall": {"name": "lookup", "args": {}}}]}}]
    }
    blocked = {"promptFeedback": {"blockReason": "SAFETY"}}
    clients = _install(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_data(frame) + _data(blocked),
        ),
    )
    gw = LLMGateway(
        _settings(LUMEN_DIRECT_GOOGLE_KEY=_KEY, LUMEN_DIRECT_CHAT_MODELS=json.dumps([model]))
    )
    started = False
    with pytest.raises(AppError):
        async for event in gw.stream_tools(
            [ChatMessage(Role.USER, "Synthetic")],
            model=model,
            tools=[ToolSpec("lookup", "fixture", {"type": "object"})],
        ):
            started |= event.tool_call_started
            assert not event.tool_calls
    assert started and len(clients) == 1 and clients[0].is_closed
