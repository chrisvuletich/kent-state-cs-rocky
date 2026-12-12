import asyncio
from contextlib import asynccontextmanager
import json
import time

import httpx

from app.config import env_float, env_http_url
from rocky_common.function_tools import ToolError, validated_calls


OLLAMA_BASE_URL = env_http_url("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
OLLAMA_TIMEOUT_SECONDS = env_float(
    "ROCKY_OLLAMA_TIMEOUT_SECONDS", 150, minimum=0, allow_minimum=False
)
OLLAMA_READY_TIMEOUT_SECONDS = env_float(
    "ROCKY_OLLAMA_READY_TIMEOUT_SECONDS", 2, minimum=0, allow_minimum=False
)

# Ollama metadata fields that contain int
_PROVIDER_INTEGER_FIELDS = (
    "prompt_eval_count",
    "eval_count",
    "total_duration",
    "load_duration",
    "prompt_eval_duration",
    "eval_duration",
)
# Max string length for Metadata fields
_MAX_PROVIDER_STRING_LENGTH = 256
_MAX_STREAM_LINE_BYTES = 1024 * 1024
_MAX_STREAM_BODY_BYTES = 16 * 1024 * 1024


class OllamaCallError(Exception):
    """A sanitized Ollama failure with safe request telemetry."""

    def __init__(self, kind, telemetry):
        super().__init__(kind)
        self.kind = kind
        self.telemetry = telemetry


def check_ollama_readiness(model, *, require_vision=False, require_thinking=False, require_tools=False):
    if require_vision or require_thinking or require_tools:
        # Check the configured model and required capabilities in one call.
        try:
            response = httpx.post(
                OLLAMA_BASE_URL + "/api/show",
                json={"model": model},
                trust_env=False,
                timeout=OLLAMA_READY_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            details = response.json()
        except (httpx.HTTPError, ValueError):
            return False
        capabilities = (
            details.get("capabilities")
            if isinstance(details, dict)
            else None
        )
        return (isinstance(capabilities, list)
                and (not require_vision or "vision" in capabilities)
                and (not require_thinking or "thinking" in capabilities)
                and (not require_tools or "tools" in capabilities))

    try:
        response = httpx.get(
            OLLAMA_BASE_URL + "/api/tags",
            trust_env=False,
            timeout=OLLAMA_READY_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError):
        return False

    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return False
    available_names = {
        candidate
        for item in models
        if isinstance(item, dict)
        for candidate in (item.get("name"), item.get("model"))
        if isinstance(candidate, str)
    }
    if model not in available_names:
        return False
    return True


def _extract_provider_telemetry(data):
    if not isinstance(data, dict):
        return {}

    provider = {}

    for source, target in (("model", "actual_model"), ("done_reason", "stop_reason"), ("stop_reason", "stop_reason")):
        if target in provider:
            continue

        value = data.get(source)

        if isinstance(value, str):
            value = value.strip()
            if value and len(value) <= _MAX_PROVIDER_STRING_LENGTH:
                provider[target] = value

    for field in _PROVIDER_INTEGER_FIELDS:
        value = data.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            provider[field] = value

    return provider


def _build_chat_request(model, messages, options, think, *, stream, tools=()):
    ollama_payload = {
        "model": model,
        "messages": messages,
        "stream": stream,
    }

    if tools:
        ollama_payload["tools"] = [
            {"type": "function", "function": {k: t[k] for k in ("name", "description", "parameters") if k in t}}
            for t in tools
        ]
    if options:
        ollama_payload["options"] = options

    if think is not None:
        ollama_payload["think"] = think

    request_body = json.dumps(
        ollama_payload,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    telemetry = {
        "model_input_bytes": len(request_body),
        "model_output_bytes": 0,
        "provider": {},
    }
    return request_body, telemetry


def _check_deadline(deadline, telemetry):
    # Also check between frames: a busy buffered socket may never yield to asyncio.
    if time.monotonic() >= deadline:
        raise OllamaCallError("timeout", telemetry)


@asynccontextmanager
async def _chat_response(body, telemetry, deadline):
    """One deadline covers connection, headers, thinking and the last byte."""
    try:
        async with httpx.AsyncClient(timeout=OLLAMA_TIMEOUT_SECONDS, trust_env=False) as client:
            async with client.stream(
                "POST", OLLAMA_BASE_URL + "/api/chat", content=body,
                headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
            ) as response:
                _check_deadline(deadline, telemetry)
                if not 200 <= response.status_code < 300:
                    kind = "timeout" if response.status_code in (408, 504) else "http_error"
                    raise OllamaCallError(kind, telemetry)
                yield response
    except httpx.TimeoutException as error:
        raise OllamaCallError("timeout", telemetry) from error
    except httpx.HTTPError as error:
        raise OllamaCallError("network_error", telemetry) from error


async def _chunks(response, telemetry, deadline):
    async for chunk in response.aiter_bytes():
        _check_deadline(deadline, telemetry)
        telemetry["model_output_bytes"] += len(chunk)
        if telemetry["model_output_bytes"] > _MAX_STREAM_BODY_BYTES:
            raise OllamaCallError("invalid_response", telemetry)
        yield chunk


async def _iter_bounded_ndjson_lines(response, telemetry, deadline):
    buffer = bytearray()
    async for chunk in _chunks(response, telemetry, deadline):
        buffer.extend(chunk)
        start = 0
        while (end := buffer.find(b"\n", start)) >= 0:
            _check_deadline(deadline, telemetry)
            line = bytes(buffer[start:end]).removesuffix(b"\r")
            if len(line) > _MAX_STREAM_LINE_BYTES:
                raise OllamaCallError("invalid_response", telemetry)
            if line.strip():
                yield line
            start = end + 1
        del buffer[:start]
        if len(buffer) > _MAX_STREAM_LINE_BYTES:
            raise OllamaCallError("invalid_response", telemetry)
    if buffer.strip():
        yield bytes(buffer)


def _decode_frame(raw, telemetry):
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as error:
        raise OllamaCallError("invalid_response", telemetry) from error
    if not isinstance(data, dict) or "error" in data or not isinstance(data.get("done"), bool):
        raise OllamaCallError("invalid_response", telemetry)
    message = data.get("message")
    if (not isinstance(message, dict) or not isinstance(message.get("content"), str)
            or (message.get("thinking") is not None and not isinstance(message["thinking"], str))):
        raise OllamaCallError("invalid_response", telemetry)
    try:
        message["content"].encode("utf-8")
    except UnicodeEncodeError as error:
        raise OllamaCallError("invalid_response", telemetry) from error
    # Never use cleaned-up telemetry as proof that a function call finished.
    # Text-only replies may omit the reason. Reject contradictory indications
    # before yielding any text from the offending frame.
    reason = data.get("done_reason", data.get("stop_reason"))
    if (("done_reason" in data or "stop_reason" in data)
            and (not data["done"] or reason not in ("stop", "length")
                 or data.get("stop_reason", reason) != reason)):
        raise OllamaCallError("invalid_response", telemetry)
    if data["done"]:
        telemetry["provider"] = _extract_provider_telemetry(data)
    return data["done"], message, data.get("done_reason")


def _final_calls(calls, tools, parallel, telemetry, native_reason):
    if telemetry["provider"].get("stop_reason") == "length":
        return []
    if calls and native_reason != "stop":
        raise OllamaCallError("invalid_response", telemetry)
    try:
        return validated_calls(calls, tools, parallel)
    except ToolError as error:
        raise OllamaCallError("invalid_response", telemetry) from error


async def _buffered_chat(body, telemetry):
    deadline = time.monotonic() + OLLAMA_TIMEOUT_SECONDS
    raw = bytearray()
    try:
        async with asyncio.timeout(OLLAMA_TIMEOUT_SECONDS):
            async with _chat_response(body, telemetry, deadline) as response:
                async for chunk in _chunks(response, telemetry, deadline):
                    raw.extend(chunk)
    except TimeoutError as error:
        raise OllamaCallError("timeout", telemetry) from error
    _check_deadline(deadline, telemetry)
    return _decode_frame(raw, telemetry)


def call_ollama_chat(model, messages, options=None, think=None, *, tools=(), parallel=False):
    body, telemetry = _build_chat_request(model, messages, options, think, stream=False, tools=tools)
    done, message, native_reason = asyncio.run(_buffered_chat(body, telemetry))
    if not done:
        raise OllamaCallError("invalid_response", telemetry)
    calls = _final_calls(message.get("tool_calls", []), tools, parallel, telemetry, native_reason)
    content = message["content"]
    if not content.strip() and not calls and telemetry["provider"].get("stop_reason") != "length":
        raise OllamaCallError("invalid_response", telemetry)
    return {
        "content": content,
        "tool_calls": calls,
        "thinking_present": bool(message.get("thinking")),
        "telemetry": telemetry,
    }


STREAM_STARTED = object()


class OllamaChatStream:
    """Drive one cancellable provider read at a time from synchronous WSGI."""

    def __init__(self, body, telemetry, tools, parallel):
        self._body = body
        self.telemetry = telemetry
        self._tools = tools
        self._parallel = parallel
        self.tool_calls = [] if tools else None
        self.thinking_present = False
        self._iterated = False

    async def _events(self, deadline):
        visible = False
        async with _chat_response(self._body, self.telemetry, deadline) as response:
            yield STREAM_STARTED
            async for line in _iter_bounded_ndjson_lines(response, self.telemetry, deadline):
                done, message, native_reason = _decode_frame(line, self.telemetry)
                calls = message.get("tool_calls", [])
                if calls != []:
                    if self.tool_calls is None or not isinstance(calls, list) or len(self.tool_calls) + len(calls) > 16:
                        raise OllamaCallError("invalid_response", self.telemetry)
                    self.tool_calls.extend(calls)
                self.thinking_present |= bool(message.get("thinking"))
                if message["content"]:
                    visible |= bool(message["content"].strip())
                    yield message["content"]
                if done:
                    if self.tool_calls:
                        self.tool_calls = _final_calls(
                            self.tool_calls, self._tools, self._parallel, self.telemetry, native_reason,
                        )
                    if not visible and not self.tool_calls and self.telemetry["provider"].get("stop_reason") != "length":
                        raise OllamaCallError("invalid_response", self.telemetry)
                    return
        raise OllamaCallError("invalid_response", self.telemetry)

    def events(self, heartbeat_seconds):
        if self._iterated:
            raise RuntimeError("An Ollama chat stream can only be consumed once.")
        self._iterated = True
        deadline = time.monotonic() + OLLAMA_TIMEOUT_SECONDS
        # Keep the same read pending across heartbeats, including the wait
        # for provider headers. Never run a detached reader after disconnect.
        with asyncio.Runner() as runner:
            events = self._events(deadline)
            pending = None
            try:
                while True:
                    _check_deadline(deadline, self.telemetry)
                    pending = runner.get_loop().create_task(anext(events))
                    while not pending.done():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise OllamaCallError("timeout", self.telemetry)
                        runner.run(asyncio.wait({pending}, timeout=min(heartbeat_seconds, remaining)))
                        if not pending.done():
                            _check_deadline(deadline, self.telemetry)
                            yield None
                    try:
                        event = pending.result()
                    except StopAsyncIteration:
                        _check_deadline(deadline, self.telemetry)
                        return
                    _check_deadline(deadline, self.telemetry)
                    yield event
            finally:
                # Unwind the outer generator first. Runner's default shutdown
                # would close nested HTTPX context managers concurrently.
                if pending is not None and not pending.done():
                    pending.cancel()
                    runner.run(asyncio.wait({pending}))
                runner.run(events.aclose())


def call_ollama_chat_stream(model, messages, options=None, think=None, *, tools=(), parallel=False):
    """Build a lazy stream: provider headers are part of the heartbeat window."""
    body, telemetry = _build_chat_request(model, messages, options, think, stream=True, tools=tools)
    return OllamaChatStream(body, telemetry, tools, parallel)
