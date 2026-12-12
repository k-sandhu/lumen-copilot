"""Gemini Developer API transport owned by the chat model gateway."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from types import SimpleNamespace as Reply
from typing import Any
from uuid import uuid4

import httpx

from app.core.config import DIRECT_CHAT_CATALOG
from app.llm.calls import mark_dispatched
from app.llm.direct_replay import replay_items

_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models"
_MAX_FRAME = 4 * 1024 * 1024
_client = httpx.AsyncClient


class GoogleResponseError(Exception):
    """Provider status without response bodies, request details or credentials."""

    def __init__(self, status_code: int) -> None:
        super().__init__("Google Gemini request failed.")
        self.status_code = status_code


def _object(value: Any, status: int = 502) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise GoogleResponseError(status)
    return value


def _array(value: Any, status: int = 502) -> list[Any]:
    if not isinstance(value, list):
        raise GoogleResponseError(status)
    return value


def _name(value: Any, status: int = 502) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GoogleResponseError(status)
    return value


def _wire(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(value: object) -> bytes:
    return hashlib.sha256(_wire(value)).digest()


@dataclass(frozen=True)
class _RecordedCall:
    credential: bytes = field(repr=False)
    prior_messages: bytes = field(repr=False)
    turn_calls: bytes = field(repr=False)
    part: dict[str, Any] = field(repr=False)

    def reusable(self, credential: bytes, prefix: bytes, turn_calls: bytes) -> bool:
        return (
            self.credential == credential
            and self.prior_messages == prefix
            and self.turn_calls == turn_calls
        )


def _history(
    messages: list[dict[str, Any]], replay: dict[str, Any], credential: bytes
) -> dict[str, Any]:
    system: list[dict[str, Any]] = []
    contents: list[dict[str, Any]] = []
    index = 0
    while index < len(messages):
        message = _object(messages[index], 400)
        role = message.get("role")
        content = message.get("content")
        if role == "system":
            system.append({"text": _name(content, 400)})
        elif role == "user":
            contents.append({"role": "user", "parts": [{"text": _name(content, 400)}]})
        elif role == "assistant":
            index = _assistant_history(messages, index, contents, replay, credential)
        else:
            raise GoogleResponseError(400)
        index += 1
    result: dict[str, Any] = {"contents": contents}
    if system:
        result["systemInstruction"] = {"parts": system}
    return result


def _tool_identity(tool: Any) -> tuple[str, str, dict[str, Any]]:
    item = _object(tool, 400)
    function = _object(item.get("function"), 400)
    return (
        _name(item.get("id"), 400),
        _name(function.get("name"), 400),
        _object(json.loads(_name(function.get("arguments"), 400)), 400),
    )


def _assistant_history(
    messages: list[dict[str, Any]],
    index: int,
    contents: list[dict[str, Any]],
    replay: dict[str, Any],
    credential: bytes,
) -> int:
    message = messages[index]
    content = message.get("content")
    parts: list[dict[str, Any]] = [{"text": _name(content, 400)}] if content else []
    calls: dict[str, tuple[str, str | None]] = {}
    tool_calls = [_tool_identity(tool) for tool in _array(message.get("tool_calls", []), 400)]
    prefix = _digest(messages[:index]) if tool_calls else b""
    turn_calls = _digest(tool_calls) if tool_calls else b""
    for call_id, name, args in tool_calls:
        if call_id in calls:
            raise GoogleResponseError(400)
        prior = replay.get(call_id)
        if isinstance(prior, _RecordedCall) and prior.reusable(credential, prefix, turn_calls):
            part = prior.part
        else:
            part = {"functionCall": {"name": name, "args": args}}
        parts.append(part)
        calls[call_id] = (name, part["functionCall"].get("id"))
    if parts:
        contents.append({"role": "model", "parts": parts})
    if not calls:
        return index

    results: dict[str, str] = {}
    while index + 1 < len(messages) and _object(messages[index + 1], 400).get("role") == "tool":
        index += 1
        result = messages[index]
        call_id = _name(result.get("tool_call_id"), 400)
        if call_id not in calls or call_id in results or not isinstance(result.get("content"), str):
            raise GoogleResponseError(400)
        if "name" in result and result["name"] != calls[call_id][0]:
            raise GoogleResponseError(400)
        results[call_id] = result["content"]
    if results.keys() != calls.keys():
        raise GoogleResponseError(400)
    replies = []
    for call_id, (name, native_id) in calls.items():
        response: dict[str, Any] = {"name": name, "response": {"output": results[call_id]}}
        if native_id is not None:
            response["id"] = native_id
        replies.append({"functionResponse": response})
    contents.append({"role": "user", "parts": replies})
    return index


def _attach_tools(body: dict[str, Any], tools: list[dict[str, Any]] | None, choice: Any) -> None:
    declarations = []
    for tool in tools or []:
        function = _object(_object(tool, 400).get("function"), 400)
        definition: dict[str, Any] = {"name": _name(function.get("name"), 400)}
        if isinstance(function.get("description"), str):
            definition["description"] = function["description"]
        if "parameters" in function:
            definition["parametersJsonSchema"] = _object(function["parameters"], 400)
        declarations.append(definition)
    if declarations:
        body["tools"] = [{"functionDeclarations": declarations}]
    if choice is None:
        return
    config: dict[str, Any]
    if isinstance(choice, dict):
        function = _object(choice.get("function"), 400)
        name = _name(function.get("name"), 400)
        if choice.get("type") != "function" or name not in {d["name"] for d in declarations}:
            raise GoogleResponseError(400)
        config = {"mode": "ANY", "allowedFunctionNames": [name]}
    else:
        modes = {"auto": "AUTO", "required": "ANY", "none": "NONE"}
        if not isinstance(choice, str) or choice not in modes:
            raise GoogleResponseError(400)
        config = {"mode": modes[choice]}
    if not declarations:
        if config["mode"] == "ANY":
            raise GoogleResponseError(400)
        return
    body["toolConfig"] = {"functionCallingConfig": config}


def _count(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


def _usage(value: Any) -> Reply | None:
    if not isinstance(value, dict):
        return None
    prompt = _count(value.get("promptTokenCount")) + _count(value.get("toolUsePromptTokenCount"))
    output = _count(value.get("candidatesTokenCount")) + _count(value.get("thoughtsTokenCount"))
    total = _count(value.get("totalTokenCount")) or prompt + output
    if not any(
        type(value.get(key)) is int
        for key in (
            "promptTokenCount",
            "candidatesTokenCount",
            "totalTokenCount",
            "thoughtsTokenCount",
            "cachedContentTokenCount",
            "toolUsePromptTokenCount",
        )
    ):
        return None
    return Reply(
        prompt_tokens=prompt,
        completion_tokens=output,
        total_tokens=total,
        prompt_tokens_details=Reply(cached_tokens=_count(value.get("cachedContentTokenCount"))),
    )


class _Response:
    def __init__(
        self, messages: list[dict[str, Any]], replay: dict[str, Any], credential: bytes
    ) -> None:
        self._prior = _digest(messages)
        self._message_count = len(messages)
        self._used_ids = {
            call["id"] for message in messages for call in message.get("tool_calls", [])
        }
        self._used_ids.update(m["tool_call_id"] for m in messages if "tool_call_id" in m)
        self._replay = replay
        self._credential = credential
        self.calls: dict[str, dict[str, Any]] = {}
        self._native_ids: set[str] = set()
        self.reason: str | None = None
        self.usage: Reply | None = None

    def chunk(self, envelope: Any) -> Reply:
        body = _object(envelope)
        if "error" in body:
            code = _object(body["error"]).get("code")
            raise GoogleResponseError(code if type(code) is int and 400 <= code < 600 else 502)
        self.usage = _usage(body.get("usageMetadata")) or self.usage
        candidates = _array(body.get("candidates", []))
        feedback = _object(body.get("promptFeedback", {}))
        if feedback.get("blockReason") not in (None, "BLOCK_REASON_UNSPECIFIED"):
            if self.calls or candidates:
                raise GoogleResponseError(502)
            self.reason = "content_filter"
        if not candidates:
            return Reply(content="", tool_calls=[])
        candidate = _object(candidates[0])
        content = _object(candidate.get("content", {}))
        parts = _array(content.get("parts", []))
        if self.reason is not None and parts:
            raise GoogleResponseError(502)
        text: list[str] = []
        calls: list[Reply] = []
        for value in parts:
            part = _object(value)
            if part.get("thought"):
                continue
            if "text" in part:
                if not isinstance(part["text"], str):
                    raise GoogleResponseError(502)
                text.append(part["text"])
            if "functionCall" in part:
                calls.append(self._record_call(part))
        reason = candidate.get("finishReason")
        if reason == "STOP":
            self.reason = "tool_calls" if self.calls else "stop"
        elif reason == "MAX_TOKENS":
            if self.calls:
                raise GoogleResponseError(502)
            self.reason = "length"
        elif reason in (
            "SAFETY",
            "RECITATION",
            "BLOCKLIST",
            "PROHIBITED_CONTENT",
            "SPII",
            "IMAGE_SAFETY",
        ):
            if self.calls:
                raise GoogleResponseError(502)
            self.reason = "content_filter"
        elif reason not in (None, "FINISH_REASON_UNSPECIFIED"):
            raise GoogleResponseError(502)
        return Reply(content="".join(text), tool_calls=calls)

    def _record_call(self, part: dict[str, Any]) -> Reply:
        call = _object(part["functionCall"])
        # This transport does not request incremental function arguments.
        # A partial call must never become an executable tool invocation.
        if call.get("willContinue") or call.get("partialArgs"):
            raise GoogleResponseError(502)
        name = _name(call.get("name"))
        args = _object(call.get("args", {}))
        native_id = call.get("id")
        if native_id is not None:
            native_id = _name(native_id)
            if native_id in self._native_ids:
                raise GoogleResponseError(502)
            self._native_ids.add(native_id)
        signature = part.get("thoughtSignature")
        if signature is not None:
            _name(signature)
        index = len(self.calls)
        call_id = f"gemini_{uuid4().hex}"
        emitted_id: str | None = call_id
        if name == "web_search":
            # The gateway assigns this name a deterministic local ID.
            emitted_id = None
            call_id = f"call_{self._message_count}_{index}"
            while call_id in self._used_ids:
                call_id += "_"
        self._used_ids.add(call_id)
        entry: dict[str, Any] = {"functionCall": dict(call)}
        if signature is not None:
            entry["thoughtSignature"] = signature
        self.calls[call_id] = entry
        return Reply(
            index=index, id=emitted_id, function=Reply(name=name, arguments=_wire(args).decode())
        )

    def complete(self) -> str:
        if self.reason is None:
            raise GoogleResponseError(502)
        if self.calls:
            turn_calls = _digest(
                [
                    (call_id, part["functionCall"]["name"], part["functionCall"].get("args", {}))
                    for call_id, part in self.calls.items()
                ]
            )
            self._replay.update(
                {
                    call_id: _RecordedCall(self._credential, self._prior, turn_calls, part)
                    for call_id, part in self.calls.items()
                }
            )
        return self.reason


async def _events(response: httpx.Response) -> AsyncIterator[bytes]:
    pending = bytearray()
    data = bytearray()
    async for packet in response.aiter_bytes():
        lines = packet.split(b"\n")
        for index, fragment in enumerate(lines):
            if len(pending) + len(fragment) > _MAX_FRAME:
                raise GoogleResponseError(502)
            pending.extend(fragment)
            if index == len(lines) - 1:
                break
            line = bytes(pending).rstrip(b"\r")
            pending.clear()
            if not line and data:
                yield bytes(data)
                data.clear()
            elif line.startswith(b"data:"):
                value = line[5:].removeprefix(b" ")
                if len(data) + len(value) + 1 > _MAX_FRAME:
                    raise GoogleResponseError(502)
                if data:
                    data.extend(b"\n")
                data.extend(value)
    if pending.strip() or data:
        raise GoogleResponseError(502)


class _GoogleStream:
    def __init__(
        self, response: httpx.Response, candidate: _Response, resources: AsyncExitStack
    ) -> None:
        self._resources = resources
        self._iterator = self._read(response, candidate)

    def __aiter__(self) -> AsyncIterator[Reply]:
        return self

    async def __anext__(self) -> Reply:
        return await anext(self._iterator)

    async def aclose(self) -> None:
        try:
            await self._iterator.aclose()
        finally:
            await self._resources.aclose()

    async def _read(
        self, response: httpx.Response, candidate: _Response
    ) -> AsyncGenerator[Reply, None]:
        try:
            async for event in _events(response):
                if event == b"[DONE]":
                    break
                value = candidate.chunk(json.loads(event))
                if value.content or value.tool_calls:
                    yield Reply(choices=[Reply(delta=value, finish_reason=None)], usage=None)
            yield Reply(
                choices=[
                    Reply(
                        delta=Reply(content="", tool_calls=[]), finish_reason=candidate.complete()
                    )
                ],
                usage=candidate.usage,
            )
        except httpx.TimeoutException:
            raise GoogleResponseError(408) from None
        except (ValueError, httpx.HTTPError):
            raise GoogleResponseError(502) from None
        finally:
            await self._resources.aclose()


@dataclass(frozen=True)
class GoogleTransport:
    api_key: str = field(repr=False)

    async def completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        timeout: float,  # noqa: ASYNC109 — passed to the HTTP client
        stream: bool = False,
        max_tokens: int | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        **unsupported: Any,
    ) -> Any:
        if unsupported or f"direct/google/{model}" not in DIRECT_CHAT_CATALOG:
            raise GoogleResponseError(400)
        if not self.api_key.strip():
            raise GoogleResponseError(401)
        replay = replay_items(model)
        credential = hashlib.sha256(self.api_key.encode()).digest()
        try:
            body = _history(messages, replay, credential)
            _attach_tools(body, tools, tool_choice)
            candidate = _Response(messages, replay, credential)
        except (ValueError, TypeError):
            raise GoogleResponseError(400) from None
        if max_tokens is not None:
            body["generationConfig"] = {"maxOutputTokens": max_tokens}

        method = "streamGenerateContent" if stream else "generateContent"
        accept = "text/event-stream" if stream else "application/json"
        async with AsyncExitStack() as resources:
            try:
                client = await resources.enter_async_context(
                    _client(trust_env=False, follow_redirects=False, timeout=timeout)
                )
                mark_dispatched()
                response = await resources.enter_async_context(
                    client.stream(
                        "POST",
                        f"{_ENDPOINT}/{model}:{method}",
                        params={"alt": "sse"} if stream else None,
                        headers={"x-goog-api-key": self.api_key, "Accept": accept},
                        json=body,
                    )
                )
                if not response.is_success:
                    raise GoogleResponseError(response.status_code)
                if stream:
                    if not response.headers.get("content-type", "").startswith(accept):
                        raise GoogleResponseError(502)
                    return _GoogleStream(response, candidate, resources.pop_all())
                raw = bytearray()
                async for block in response.aiter_bytes():
                    if len(raw) + len(block) > _MAX_FRAME:
                        raise GoogleResponseError(502)
                    raw.extend(block)
                result = candidate.chunk(json.loads(raw))
                return Reply(
                    choices=[Reply(message=result, finish_reason=candidate.complete())],
                    usage=candidate.usage,
                )
            except httpx.TimeoutException:
                raise GoogleResponseError(408) from None
            except (ValueError, httpx.HTTPError):
                raise GoogleResponseError(502) from None
