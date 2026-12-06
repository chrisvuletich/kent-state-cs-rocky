"""Validate inert Responses replay items and translate them only at the Ollama boundary."""
import json
import re

from rocky_common.function_tools import ToolError, checked_json


def is_tool_item(item):
    return isinstance(item, dict) and item.get("type") in ("function_call", "function_call_output")


def validate_item(item, param):
    call = item["type"] == "function_call"
    allowed = {"type", "call_id", "id", "status"} | ({"name", "arguments"} if call else {"output"})
    if call:
        # The Python SDK emits these optional fields even when absent on the wire.
        allowed.update(k for k in ("caller", "namespace") if item.get(k) is None)
    if set(item) - allowed or item.get("status", "completed") != "completed":
        raise ToolError(param, "Only completed function items with supported fields may be replayed.")
    for key in ("call_id", "id"):
        if key == "id" and key not in item:
            continue
        if not isinstance(item.get(key), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", item[key]):
            raise ToolError(param + "." + key, "Expected a bounded opaque identifier.")
    key = "arguments" if call else "output"
    value = item.get(key)
    try:
        if not isinstance(value, str) or len(value.encode("utf-8")) > 16384:
            raise ValueError
        if call:
            args = json.loads(value)
            if not isinstance(args, dict):
                raise ValueError
            checked_json(args, 16384, param)
    except (ValueError, RecursionError):
        raise ToolError(param + "." + key, "Expected a string within 16 KiB; function arguments must encode an object.") from None
    if call and (not isinstance(item.get("name"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", item["name"])):
        raise ToolError(param + ".name", "Invalid function name.")


def validate_sequence(items):
    seen = set()
    pending = {}
    user_seen = resolving = False
    for item in items:
        if not is_tool_item(item):
            if pending:
                raise ToolError("input", "Supply every pending function result before another message.")
            user_seen = user_seen or item.get("role") == "user"
            continue
        validate_item(item, "input")
        cid = item["call_id"]
        if item["type"] == "function_call":
            if not user_seen or cid in seen or (pending and resolving) or len(pending) >= 16:
                raise ToolError("input", "Invalid, duplicate, or out-of-order function call.")
            resolving = False
            seen.add(cid)
            pending[cid] = item["name"]
        else:
            if cid not in pending:
                raise ToolError("input", "Unknown or already resolved call_id.")
            resolving = True
            del pending[cid]
    if pending:
        raise ToolError("input", "Missing result for a pending function call.")


def append_native(messages, item, names):
    """Use the same public call ID on both sides of the replayed exchange."""
    cid = item["call_id"]
    if item["type"] == "function_call_output":
        messages.append({"role": "tool", "tool_name": names[cid], "tool_call_id": cid, "content": item["output"]})
        return
    if not messages or messages[-1]["role"] != "assistant":
        messages.append({"role": "assistant", "content": ""})
    calls = messages[-1].setdefault("tool_calls", [])
    names[cid] = item["name"]
    calls.append({"id": cid, "function": {"name": item["name"], "arguments": json.loads(item["arguments"]), "index": len(calls)}})
