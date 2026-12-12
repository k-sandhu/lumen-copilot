"""Direct Messages API chat transport. Provider objects stay inside llm/."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from types import SimpleNamespace as Obj
from typing import Any

import httpx

from app.llm.calls import mark_dispatched

_client = httpx.AsyncClient
_ENDPOINT = "https://api.anthropic.com/v1/messages"
_MAX_RESPONSE = 8 * 1024 * 1024


class MessagesError(Exception):
    def __init__(self, status: int = 0) -> None:
        super().__init__("Direct model response unavailable.")
        self.status_code = status


def _request(
    model: str,
    messages: list[dict[str, Any]],
    stream: bool,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    if model not in {"claude-sonnet-5-5", "claude-haiku-5-5"}:
        raise MessagesError(400)
    system = []
    turns: list[dict[str, Any]] = []
    pending: set[str] = set()
    for message in messages:
        role = message["role"]
        text = message["content"]
        if role == "system":
            if turns:
                raise MessagesError(400)
            system.append(text)
            continue
        blocks: list[dict[str, Any]] = []
        if role == "tool":
            call_id = message["tool_call_id"]
            if call_id not in pending:
                raise MessagesError(400)
            pending.remove(call_id)
            role = "user"
            blocks.append({"type": "tool_result", "tool_use_id": call_id, "content": text})
        else:
            if role not in {"user", "assistant"} or pending:
                raise MessagesError(400)
            if text:
                blocks.append({"type": "text", "text": text})
            for call in message.get("tool_calls", []):
                fn = call["function"]
                arguments = json.loads(fn["arguments"])
                if role != "assistant" or not isinstance(arguments, dict) or call["id"] in pending:
                    raise MessagesError(400)
                pending.add(call["id"])
                blocks.append(
                    {"type": "tool_use", "id": call["id"], "name": fn["name"], "input": arguments}
                )
        if not blocks:
            continue
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"].extend(blocks)
        else:
            turns.append({"role": role, "content": blocks})
    if pending or not turns:
        raise MessagesError(400)
    body: dict[str, Any] = {
        "model": model,
        "messages": turns,
        "max_tokens": max_tokens if max_tokens is not None else 4096,
        "stream": stream,
    }
    if system:
        body["system"] = "\n\n".join(system)
    if tools:
        body["tools"] = [
            {
                "name": t["function"]["name"],
                "description": t["function"]["description"],
                "input_schema": t["function"]["parameters"],
            }
            for t in tools
        ]
        if tool_choice:
            if tool_choice not in {"auto", "required"}:
                raise MessagesError(400)
            body["tool_choice"] = {"type": "any" if tool_choice == "required" else "auto"}
    return body


def _usage(tokens: dict[str, Any]) -> Obj | None:
    if not tokens:
        return None
    metrics = [
        tokens.get(k, 0)
        for k in (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        )
    ]
    if any(type(n) is not int or n < 0 for n in metrics):
        raise MessagesError()
    prompt, completion, read, written = metrics
    return Obj(
        prompt_tokens=prompt + read + written,
        completion_tokens=completion,
        cache_read_input_tokens=read,
        cache_creation_input_tokens=written,
    )


def _finish(reason: str) -> str:
    known = {
        "end_turn": "stop",
        "stop_sequence": "stop",
        "tool_use": "tool_calls",
        "max_tokens": "length",
        "model_context_window_exceeded": "length",
    }
    if reason not in known:
        raise MessagesError()
    return known[reason]


def _chunk(
    *, text: str = "", call: Obj | None = None, reason: str | None = None, tokens: Obj | None = None
) -> Obj:
    delta = Obj(content=text, tool_calls=[call] if call else [])
    return Obj(choices=[Obj(delta=delta, finish_reason=reason)], usage=tokens)


async def _stream(response: httpx.Response) -> AsyncIterator[Obj]:
    size = 0
    started = False
    has_calls = False
    block = None
    tokens: dict[str, Any] = {}
    terminal = None
    index = -1
    async for line in response.aiter_lines():
        size += len(line.encode()) + 1
        if size > _MAX_RESPONSE:
            raise MessagesError()
        if not line.startswith("data:"):
            continue
        item = json.loads(line[5:])
        event = item["type"]
        if event == "ping":
            continue
        if event == "error":
            raise MessagesError()
        if event == "message_start" and not started:
            started = True
            tokens.update(item["message"].get("usage", {}))
            continue
        if not started:
            raise MessagesError()
        if event == "message_stop" and terminal is not None:
            yield _chunk(reason=terminal, tokens=_usage(tokens))
            return
        if terminal is not None:
            raise MessagesError()
        if event == "content_block_start" and block is None:
            if item["index"] != index + 1:
                raise MessagesError()
            index += 1
            data = item["content_block"]
            block = data["type"]
            if block == "tool_use":
                has_calls = True
                yield _chunk(
                    call=Obj(
                        index=index, id=data["id"], function=Obj(name=data["name"], arguments="")
                    )
                )
            elif block == "text" and data.get("text"):
                yield _chunk(text=data["text"])
            elif block not in {"text", "thinking", "redacted_thinking"}:
                raise MessagesError()
        elif event == "content_block_delta" and block is not None and item["index"] == index:
            delta = item["delta"]
            if block == "tool_use" and delta["type"] == "input_json_delta":
                yield _chunk(call=Obj(index=index, function=Obj(arguments=delta["partial_json"])))
            elif block == "text" and delta["type"] == "text_delta":
                yield _chunk(text=delta["text"])
            elif block not in {"thinking", "redacted_thinking"}:
                raise MessagesError()
        elif event == "content_block_stop" and block is not None and item["index"] == index:
            block = None
        elif event == "message_delta" and block is None:
            terminal = _finish(item["delta"]["stop_reason"])
            if has_calls != (terminal == "tool_calls"):
                raise MessagesError()
            tokens.update(item.get("usage", {}))
        else:
            raise MessagesError()
    raise MessagesError()


class AnthropicTransport:
    def __init__(self, api_key: str) -> None:
        self._key = api_key

    async def completion(self, **kwargs: Any) -> Any:
        timeout = kwargs.pop("timeout")
        body = _request(**kwargs)
        if body["stream"]:
            return self._responses(timeout, body)
        async with _client(trust_env=False, follow_redirects=False, timeout=timeout) as client:
            mark_dispatched()
            async with client.stream(
                "POST", _ENDPOINT, headers=self._headers(), json=body
            ) as response:
                if response.status_code != 200:
                    raise MessagesError(response.status_code)
                raw = bytearray()
                async for part in response.aiter_bytes():
                    if len(raw) + len(part) > _MAX_RESPONSE:
                        raise MessagesError()
                    raw.extend(part)
                msg = json.loads(raw)
        content = "".join(c["text"] for c in msg["content"] if c["type"] == "text")
        return Obj(
            choices=[Obj(message=Obj(content=content), finish_reason=_finish(msg["stop_reason"]))],
            usage=_usage(msg.get("usage", {})),
        )

    def _headers(self) -> dict[str, str]:
        return {"x-api-key": self._key, "anthropic-version": "2023-06-01"}

    async def _responses(self, request_timeout: float, body: dict[str, Any]) -> AsyncIterator[Obj]:
        async with _client(
            trust_env=False, follow_redirects=False, timeout=request_timeout
        ) as client:
            mark_dispatched()
            async with client.stream(
                "POST", _ENDPOINT, headers=self._headers(), json=body
            ) as response:
                if response.status_code != 200:
                    raise MessagesError(response.status_code)
                async for event in _stream(response):
                    yield event
