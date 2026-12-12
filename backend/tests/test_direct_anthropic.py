"""Anthropic synthetic Messages checks, spec 0050."""

import json

import httpx
import pytest

from app.core.errors import AppError
from app.domain.llm import ChatMessage, Role, ToolSpec
from app.llm.gateway import LLMGateway
from tests.test_direct_models import MESSAGES, PROFILE, SONNET
from tests.test_llm_gateway import _settings


def install(monkeypatch, handler):
    import app.llm.direct_anthropic as adapter

    original = httpx.AsyncClient

    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return original(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(adapter, "_client", client)


async def test_sonnet_stream_and_tool_round_trip(monkeypatch):
    requests = []

    def handler(request):
        assert str(request.url) == "https://api.anthropic.com/v1/messages"
        assert (
            request.headers["x-api-key"] == "sk-synthetic-b"
            and "authorization" not in request.headers
        )
        body = json.loads(request.content)
        requests.append(body)
        if body["stream"]:
            events = [
                {"type": "message_start", "message": {"usage": {"input_tokens": 9}}},
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "name": "lookup",
                        "id": "toolu_123",
                        "input": {},
                    },
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": '{"x":1}'},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": {"output_tokens": 4},
                },
                {"type": "message_stop"},
            ]
            return httpx.Response(
                200, text="".join("data: " + json.dumps(e) + "\n\n" for e in events)
            )
        assert body["messages"][-2]["content"][-1]["input"] == {"x": 1}
        assert body["messages"][-1]["content"] == [
            {"type": "tool_result", "tool_use_id": "toolu_123", "content": "done"}
        ]
        return httpx.Response(
            200,
            json={
                "content": [
                    {"type": "thinking", "thinking": "hidden"},
                    {"type": "text", "text": "OK"},
                ],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 5, "output_tokens": 2},
            },
        )

    install(monkeypatch, handler)
    gw = LLMGateway(_settings(**PROFILE))
    parts = [
        p
        async for p in gw.stream_tools(
            MESSAGES,
            tools=[
                ToolSpec(
                    "lookup", "lookup", {"type": "object", "properties": {"x": {"type": "integer"}}}
                )
            ],
            model=SONNET,
            max_tokens=100,
        )
    ]
    calls = next(p.tool_calls for p in parts if p.tool_calls)
    assert len(calls) == 1 and calls[0].arguments == {"x": 1}
    assert next(p.usage for p in parts if p.usage).total_tokens == 13
    answer = await gw.chat(
        [
            *MESSAGES,
            ChatMessage(Role.ASSISTANT, "", tool_calls=calls),
            ChatMessage(Role.TOOL, "done", tool_call_id=calls[0].id),
        ],
        model=SONNET,
        max_tokens=20,
    )
    assert answer.content == "OK" and answer.usage.total_tokens == 7
    assert len(requests) == 2


@pytest.mark.parametrize("status", [200, 302, 401, 429, 503])
async def test_rejects_incomplete_stream_and_opaque_failures(monkeypatch, status):
    def handler(request):
        return httpx.Response(
            status,
            text='data: {"type":"ping"}\n\nprivate',
            headers={"location": "https://other.invalid"},
        )

    install(monkeypatch, handler)
    with pytest.raises(AppError) as raised:
        async for _ in LLMGateway(_settings(**PROFILE)).stream_tools(
            MESSAGES, model=SONNET, tools=[]
        ):
            pass
    assert "private" not in str(raised.value)


@pytest.mark.parametrize("reason", ["end_turn", "max_tokens"])
async def test_direct_tool_needs_explicit_terminal_permission(monkeypatch, reason):
    events = [
        {"type": "message_start", "message": {}},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "tool_use", "name": "lookup", "id": "t1", "input": {}},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": "{}"},
        },
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": reason}},
        {"type": "message_stop"},
    ]
    install(
        monkeypatch,
        lambda req: httpx.Response(
            200, text="".join("data: " + json.dumps(e) + "\n\n" for e in events)
        ),
    )
    with pytest.raises(AppError):
        async for item in LLMGateway(_settings(**PROFILE)).stream_tools(
            MESSAGES, model=SONNET, tools=[ToolSpec("lookup", "fixture", {"type": "object"})]
        ):
            assert not item.tool_calls
