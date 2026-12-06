"""Bounded custom-function contracts. Rocky never executes a function."""
import json
import re

from rocky_common.reasoning import QWEN4_MODEL


class ToolError(ValueError):
    def __init__(self, param, message):
        self.param = param
        super().__init__(message)


def compact(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def checked_json(value, limit, param):
    try:
        encoded = compact(value)
        if len(encoded.encode("utf-8")) <= limit:
            return encoded
    except (ValueError, RecursionError):
        pass
    raise ToolError(param, f"{param} must be valid JSON within {limit} UTF-8 bytes.")


def check_bounds(node, param, depth=0):
    if depth > 8:
        raise ToolError(param, "Schema nesting exceeds 8 levels.")
    if isinstance(node, dict):
        for child in node.values():
            check_bounds(child, param, depth + 1)
    elif isinstance(node, list):
        for child in node:
            check_bounds(child, param, depth + 1)


def check_schema(schema, param):
    """Small, explicit teaching subset; never forward unknown keyword semantics."""
    if not isinstance(schema, dict):
        raise ToolError(param, "Expected a schema object.")
    if any(key in schema for key in ("$ref", "$dynamicRef", "$recursiveRef")):
        raise ToolError(param, "Schema references are not supported.")
    for key, value in schema.items():
        path = f"{param}.{key}"
        if key == "type":
            if value not in ("object", "array", "string", "integer", "number", "boolean", "null"):
                raise ToolError(path, "Expected a single JSON type name.")
        elif key == "properties":
            if not isinstance(value, dict):
                raise ToolError(path, "Expected an object mapping property names to schemas.")
            for name, child in value.items():
                check_schema(child, f"{path}.{name}")
        elif key == "required":
            if (not isinstance(value, list) or not all(isinstance(name, str) for name in value)
                    or len(set(value)) != len(value)):
                raise ToolError(path, "Expected an array of distinct property names.")
        elif key in ("items", "additionalProperties"):
            if key != "additionalProperties" or not isinstance(value, bool):
                check_schema(value, path)
        elif key in ("title", "description"):
            if not isinstance(value, str):
                raise ToolError(path, "Expected a string.")
        elif key == "enum":
            if not isinstance(value, list) or not value:
                raise ToolError(path, "Expected a nonempty array.")
        else:
            raise ToolError(path, "Unsupported schema keyword.")


def active_tools(payload, model):
    tools = payload.get("tools", [])
    if not isinstance(tools, list) or len(tools) > 16:
        raise ToolError("tools", "tools must be an array of at most 16 functions.")
    if tools and model != QWEN4_MODEL:
        raise ToolError("tools", "This model does not support functions.")
    choice = payload.get("tool_choice", "auto" if tools else "none")
    if choice not in ("auto", "none") or (choice == "auto" and not tools):
        raise ToolError("tool_choice", "Use auto with functions, or none.")
    if not isinstance(payload.get("parallel_tool_calls", False), bool):
        raise ToolError("parallel_tool_calls", "parallel_tool_calls must be boolean.")
    checked_json(tools, 32768, "tools")
    names = set()
    for i, tool in enumerate(tools):
        param = f"tools[{i}]"
        if not isinstance(tool, dict) or tool.get("type") != "function":
            raise ToolError(param, "Only custom function definitions are supported.")
        for key in tool:
            if key not in ("type", "name", "description", "parameters", "strict"):
                raise ToolError(f"{param}.{key}", "Unsupported function field.")
        name = tool.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) or name in names:
            raise ToolError(param + ".name", "Expected a unique 1–64 character function name.")
        names.add(name)
        if tool.get("strict", False) is not False:
            raise ToolError(param + ".strict", "Only non-strict functions are supported.")
        if not isinstance(tool.get("description", ""), str):
            raise ToolError(param + ".description", "Expected a string.")
        schema = tool.get("parameters")
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise ToolError(param + ".parameters", "Expected an object schema.")
        check_bounds(schema, param + ".parameters")
        check_schema(schema, param + ".parameters")
    return tools if choice == "auto" else []


def validated_calls(calls, tools, parallel):
    """Allowlist provider fields and names; arguments remain inert JSON."""
    if not isinstance(calls, list) or len(calls) > (16 if parallel else 1):
        raise ToolError("tool_calls", "Unexpected function call count.")
    names = [tool["name"] for tool in tools]
    result = []
    for call in calls:
        fn = call.get("function") if isinstance(call, dict) else None
        if not isinstance(fn, dict) or fn.get("name") not in names or not isinstance(fn.get("arguments"), dict):
            raise ToolError("tool_calls", "Invalid or undeclared provider function.")
        checked_json(fn["arguments"], 16384, "arguments")
        result.append({"function": {"name": fn["name"], "arguments": fn["arguments"]}})
    return result
