"""First-party OpenAI Responses transport for direct chat routes."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any

import httpx

from app.llm.calls import mark_dispatched
from app.llm.direct_replay import replay_items
from app.llm.tool_ids import turn_ids

_ENDPOINT = "https://api.openai.com/v1/responses"
_MAX_EVENT = 4 * 1024 * 1024
_MAX_REPLAY = 1024 * 1024


class OpenAIResponseError(Exception):
    """A content-free provider error for gateway status mapping."""

    def __init__(self, status_code: int) -> None:
        super().__init__("OpenAI Responses request failed.")
        self.status_code = status_code


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _object(value: Any, status: int = 502) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise OpenAIResponseError(status)
    return value


def _array(value: Any, status: int = 502) -> list[Any]:
    if not isinstance(value, list):
        raise OpenAIResponseError(status)
    return value


def _text(value: Any, status: int = 502) -> str:
    if not isinstance(value, str):
        raise OpenAIResponseError(status)
    return value


@dataclass(frozen=True, slots=True, repr=False)
class _Function:
    call_id: str
    name: str
    arguments: str
    item_id: str | None = None

    def signature(self) -> tuple[str, str, bytes] | None:
        try:
            decoded = json.loads(self.arguments)
            if isinstance(decoded, dict):
                return self.call_id, self.name, _json_bytes(decoded)
        except ValueError:
            pass
        return None

    def input_item(self) -> dict[str, Any]:
        return {
            "type": "function_call",
            "call_id": self.call_id,
            "name": self.name,
            "arguments": self.arguments,
        }

    def fragment(self, index: int, *, start: bool, arguments: str | None) -> SimpleNamespace:
        return SimpleNamespace(
            index=index,
            id=self.call_id if start else None,
            function=SimpleNamespace(name=self.name if start else None, arguments=arguments),
        )


def _wire_function(item: dict[str, Any]) -> _Function:
    if item.get("type") != "function":
        raise OpenAIResponseError(400)
    details = _object(item.get("function"), 400)
    return _Function(
        _text(item.get("id"), 400),
        _text(details.get("name"), 400),
        _text(details.get("arguments"), 400),
    )


def _output_function(item: dict[str, Any]) -> _Function:
    item_id = item.get("id")
    return _Function(
        _text(item.get("call_id")),
        _text(item.get("name")),
        _text(item.get("arguments")),
        _text(item_id) if item_id is not None else None,
    )


@dataclass(frozen=True, slots=True, repr=False)
class _ReplayTurn:
    prefix: bytes
    credential: bytes
    calls: tuple[tuple[str, str, bytes] | None, ...]
    native_ids: tuple[str, ...]
    items: list[dict[str, Any]]
    text: str
    size: int

    def matches(
        self, prefix: bytes, credential: bytes, calls: list[_Function], content: str
    ) -> bool:
        return (
            self.prefix == prefix
            and self.credential == credential
            and self.calls == tuple(call.signature() for call in calls)
            and None not in self.calls
            and (content == "" or content == self.text)
        )


def _digest(messages: list[dict[str, Any]]) -> bytes:
    return hashlib.sha256(_json_bytes(messages)).digest()


@dataclass(frozen=True, slots=True, repr=False)
class _Replay:
    history: dict[str, Any]
    credential: bytes
    prefix: bytes
    count: int
    used: set[str]

    def record(self, answer: _Answer) -> None:
        calls = list(answer.calls.values())
        if not calls:
            return
        local = turn_ids(self.count, self.used, [(c.call_id, c.name) for c in calls])
        signatures = tuple(
            replace(c, call_id=k).signature() for c, k in zip(calls, local, strict=True)
        )
        key = local[0]
        if None in signatures or key in self.history:
            return
        items = []
        for item in answer.output:
            if item["type"] != "reasoning":
                items.append(item)
            elif isinstance(item.get("encrypted_content"), str):
                # Keep only opaque reasoning replay state. Never extract reasoning prose.
                items.append(
                    {
                        "type": "reasoning",
                        "id": _text(item.get("id")),
                        "summary": [],
                        "encrypted_content": item["encrypted_content"],
                    }
                )
        size = len(_json_bytes(items))
        retained = sum(turn.size for turn in self.history.values() if isinstance(turn, _ReplayTurn))
        if retained + size > _MAX_REPLAY:
            raise OpenAIResponseError(502)
        self.history[key] = _ReplayTurn(
            self.prefix,
            self.credential,
            signatures,
            tuple(c.call_id for c in calls),
            items,
            answer.text,
            size,
        )


def _input_items(messages: list[dict[str, Any]], replay: _Replay) -> list[dict[str, Any]]:
    inputs: list[dict[str, Any]] = []
    pending: dict[str, tuple[str, str]] = {}
    seen: set[str] = set()
    for index, message in enumerate(messages):
        role = _text(message.get("role"), 400)
        content = _text(message.get("content"), 400)
        if role == "tool":
            call_id = _text(message.get("tool_call_id"), 400)
            binding = pending.pop(call_id, None)
            if binding is None or message.get("name", binding[0]) != binding[0]:
                raise OpenAIResponseError(400)
            inputs.append(
                {"type": "function_call_output", "call_id": binding[1], "output": content}
            )
            continue
        if pending or role not in {"assistant", "developer", "system", "user"}:
            raise OpenAIResponseError(400)
        calls = [
            _wire_function(_object(tool, 400))
            for tool in _array(message.get("tool_calls", []), 400)
        ]
        if not calls:
            inputs.append({"role": "developer" if role == "system" else role, "content": content})
            continue
        if role != "assistant":
            raise OpenAIResponseError(400)
        for call in calls:
            if not call.call_id or not call.name or call.call_id in seen:
                raise OpenAIResponseError(400)
            seen.add(call.call_id)
            pending[call.call_id] = (call.name, call.call_id)
        previous = replay.history.get(calls[0].call_id)
        if isinstance(previous, _ReplayTurn) and previous.matches(
            _digest(messages[:index]), replay.credential, calls, content
        ):
            for call, native in zip(calls, previous.native_ids, strict=True):
                pending[call.call_id] = (call.name, native)
            # The chat runtime drops transient narration from its transcript.
            # Replay message items only when that text is still present.
            inputs.extend(item for item in previous.items if item["type"] != "message" or content)
        else:
            if content:
                inputs.append({"role": "assistant", "content": content})
            inputs.extend(call.input_item() for call in calls)
    if pending:
        raise OpenAIResponseError(400)
    return inputs


def _tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    flattened = []
    for tool in tools:
        if tool.get("type") != "function":
            raise OpenAIResponseError(400)
        function = _object(tool.get("function"), 400)
        flattened.append(
            {
                "type": "function",
                "name": _text(function.get("name"), 400),
                "description": _text(function.get("description", ""), 400),
                "parameters": _object(function.get("parameters"), 400),
                "strict": True,
            }
        )
    return flattened


def _tool_choice(choice: Any) -> str | dict[str, str]:
    if isinstance(choice, str) and choice in {"auto", "required", "none"}:
        return choice
    selection = _object(choice, 400)
    if selection.get("type") != "function":
        raise OpenAIResponseError(400)
    return {
        "type": "function",
        "name": _text(_object(selection.get("function"), 400).get("name"), 400),
    }


def _usage(value: Any) -> SimpleNamespace | None:
    if not isinstance(value, dict):
        return None
    details = value.get("input_tokens_details")
    details = details if isinstance(details, dict) else {}
    return SimpleNamespace(
        prompt_tokens=value.get("input_tokens"),
        completion_tokens=value.get("output_tokens"),
        total_tokens=value.get("total_tokens"),
        prompt_tokens_details=SimpleNamespace(
            cached_tokens=details.get("cached_tokens"),
            cache_write_tokens=details.get("cache_write_tokens"),
        ),
    )


@dataclass(frozen=True, slots=True, repr=False)
class _Answer:
    output: list[dict[str, Any]]
    text: str
    calls: dict[int, _Function]
    finish_reason: str
    usage: SimpleNamespace | None


def _answer(value: Any) -> _Answer:
    response = _object(value)
    status = response.get("status")
    output = [_object(item) for item in _array(response.get("output"))]
    text = []
    calls: dict[int, _Function] = {}
    for index, item in enumerate(output):
        kind = item.get("type")
        if kind == "message" and item.get("role") == "assistant":
            for part in _array(item.get("content")):
                content = _object(part)
                if content.get("type") == "output_text":
                    text.append(_text(content.get("text")))
                elif content.get("type") == "refusal":
                    text.append(_text(content.get("refusal")))
        elif kind == "function_call":
            function = _output_function(item)
            if (
                not function.name
                or not function.call_id
                or item.get("status", "completed") != "completed"
                or any(call.call_id == function.call_id for call in calls.values())
            ):
                raise OpenAIResponseError(502)
            calls[index] = function
        elif kind != "reasoning":
            raise OpenAIResponseError(502)
    if status == "completed":
        reason = "tool_calls" if calls else "stop"
    elif status == "incomplete" and not calls:
        details = _object(response.get("incomplete_details"))
        match details.get("reason"):
            case "max_output_tokens":
                reason = "length"
            case "content_filter":
                reason = "content_filter"
            case _:
                raise OpenAIResponseError(502)
    else:
        raise OpenAIResponseError(502)
    return _Answer(output, "".join(text), calls, reason, _usage(response.get("usage")))


def _chunk(
    *,
    content: str | None = None,
    tool_calls: list[SimpleNamespace] | None = None,
    finish_reason: str | None = None,
    usage: SimpleNamespace | None = None,
) -> SimpleNamespace:
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)], usage=usage
    )


async def _events(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    lines: list[str] = []
    size = 0
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            data = line[5:].removeprefix(" ")
            size += len(data) + 1
            if size > _MAX_EVENT:
                raise OpenAIResponseError(502)
            lines.append(data)
        elif not line and lines:
            encoded = "\n".join(lines)
            lines.clear()
            size = 0
            if encoded == "[DONE]":
                return
            event = _object(json.loads(encoded))
            _text(event.get("type"))
            yield event


@dataclass(slots=True, repr=False)
class _StreamFunction:
    call: _Function
    parts: list[str]
    size: int
    final: str | None = None

    def append(self, arguments: str) -> None:
        self.size += len(arguments)
        if self.size > _MAX_REPLAY:
            raise OpenAIResponseError(502)
        self.parts.append(arguments)

    def tail(self, call: _Function) -> str:
        sent = "".join(self.parts)
        if (
            (self.call.call_id, self.call.item_id, self.call.name)
            != (call.call_id, call.item_id, call.name)
            or self.final not in {None, call.arguments}
            or not call.arguments.startswith(sent)
        ):
            raise OpenAIResponseError(502)
        return call.arguments[len(sent) :]


def _index(event: dict[str, Any]) -> int:
    index = event.get("output_index")
    if not isinstance(index, int) or isinstance(index, bool) or index < 0:
        raise OpenAIResponseError(502)
    return index


async def _project_stream(
    response: httpx.Response, replay: _Replay
) -> AsyncIterator[SimpleNamespace]:
    calls: dict[int, _StreamFunction] = {}
    text: list[str] = []
    text_size = 0
    async for event in _events(response):
        match event["type"]:
            case "response.output_text.delta" | "response.refusal.delta":
                delta = _text(event.get("delta"))
                text_size += len(delta)
                if text_size > _MAX_EVENT:
                    raise OpenAIResponseError(502)
                text.append(delta)
                yield _chunk(content=delta)
            case "response.output_item.added":
                item = _object(event.get("item"))
                if item.get("type") != "function_call":
                    continue
                call = _output_function(item)
                index = _index(event)
                if not call.item_id or not call.call_id or not call.name or index in calls:
                    raise OpenAIResponseError(502)
                state = _StreamFunction(call, [], 0)
                state.append(call.arguments)
                calls[index] = state
                yield _chunk(
                    tool_calls=[call.fragment(index, start=True, arguments=call.arguments)]
                )
            case "response.function_call_arguments.delta" | "response.function_call_arguments.done":
                index = _index(event)
                current = calls.get(index)
                if (
                    current is None
                    or current.call.item_id != event.get("item_id")
                    or current.final is not None
                ):
                    raise OpenAIResponseError(502)
                if event["type"] == "response.function_call_arguments.done":
                    current.final = _text(event.get("arguments"))
                else:
                    part = _text(event.get("delta"))
                    current.append(part)
                    yield _chunk(
                        tool_calls=[current.call.fragment(index, start=False, arguments=part)]
                    )
            case "response.completed" | "response.incomplete":
                terminal = _object(event.get("response"))
                if terminal.get("status") != event["type"].removeprefix("response."):
                    raise OpenAIResponseError(502)
                answer = _answer(terminal)
                sent_text = "".join(text)
                if set(answer.calls) != set(calls) or not answer.text.startswith(sent_text):
                    raise OpenAIResponseError(502)
                tails = [
                    (index, call, calls[index].tail(call)) for index, call in answer.calls.items()
                ]
                replay.record(answer)
                text_tail = answer.text[len(sent_text) :]
                if text_tail:
                    yield _chunk(content=text_tail)
                for index, call, tail in tails:
                    if tail:
                        yield _chunk(tool_calls=[call.fragment(index, start=False, arguments=tail)])
                yield _chunk(finish_reason=answer.finish_reason, usage=answer.usage)
                return
            case "response.failed" | "error":
                raise OpenAIResponseError(502)
    raise OpenAIResponseError(502)


class _OpenAIStream:
    def __init__(
        self, response: httpx.Response, replay: _Replay, resources: AsyncExitStack
    ) -> None:
        self._resources = resources
        self._iterator = self._read(response, replay)

    async def _read(
        self, response: httpx.Response, replay: _Replay
    ) -> AsyncGenerator[SimpleNamespace, None]:
        try:
            async for item in _project_stream(response, replay):
                yield item
        except httpx.TimeoutException:
            raise OpenAIResponseError(408) from None
        except (ValueError, httpx.HTTPError):
            raise OpenAIResponseError(502) from None
        finally:
            await self._resources.aclose()

    def __aiter__(self) -> AsyncIterator[SimpleNamespace]:
        return self._iterator

    async def aclose(self) -> None:
        try:
            await self._iterator.aclose()
        finally:
            await self._resources.aclose()


@dataclass(frozen=True, slots=True)
class OpenAITransport:
    api_key: str = field(repr=False)

    async def completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        stream: bool,
        timeout: float,  # noqa: ASYNC109 — passed to the HTTP transport
        max_tokens: int | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        **unsupported: Any,
    ) -> Any:
        if unsupported:
            raise OpenAIResponseError(400)
        if not self.api_key.strip():
            raise OpenAIResponseError(401)
        replay = _Replay(
            replay_items(model),
            hashlib.sha256(self.api_key.encode()).digest(),
            _digest(messages),
            len(messages),
            {tool["id"] for message in messages for tool in message.get("tool_calls", [])}
            | {message["tool_call_id"] for message in messages if "tool_call_id" in message},
        )
        payload: dict[str, Any] = {
            "model": model,
            "input": _input_items(messages, replay),
            "store": False,
            "stream": stream,
        }
        if max_tokens is not None:
            payload["max_output_tokens"] = max_tokens
        if tools:
            payload["tools"] = _tools(tools)
            payload["include"] = ["reasoning.encrypted_content"]
        if tool_choice is not None:
            choice = _tool_choice(tool_choice)
            if tools:
                payload["tool_choice"] = choice
            elif choice != "auto" and choice != "none":
                raise OpenAIResponseError(400)

        async with AsyncExitStack() as resources:
            try:
                client = await resources.enter_async_context(
                    httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=timeout)
                )
                mark_dispatched()
                response = await resources.enter_async_context(
                    client.stream(
                        "POST",
                        _ENDPOINT,
                        headers={
                            "Authorization": f"Bearer {self.api_key}",
                            "Accept": "text/event-stream" if stream else "application/json",
                        },
                        json=payload,
                    )
                )
                if not response.is_success:
                    raise OpenAIResponseError(response.status_code)
                if stream:
                    if not response.headers.get("content-type", "").startswith("text/event-stream"):
                        raise OpenAIResponseError(502)
                    return _OpenAIStream(response, replay, resources.pop_all())
                response_bytes = bytearray()
                async for part in response.aiter_bytes():
                    if len(response_bytes) + len(part) > _MAX_EVENT:
                        raise OpenAIResponseError(502)
                    response_bytes.extend(part)
                answer = _answer(json.loads(response_bytes))
                replay.record(answer)
                returned_tools = [
                    call.fragment(index, start=True, arguments=call.arguments)
                    for index, call in answer.calls.items()
                ]
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content=answer.text, tool_calls=returned_tools),
                            finish_reason=answer.finish_reason,
                        )
                    ],
                    usage=answer.usage,
                )
            except httpx.TimeoutException:
                raise OpenAIResponseError(408) from None
            except (ValueError, httpx.HTTPError):
                raise OpenAIResponseError(502) from None
