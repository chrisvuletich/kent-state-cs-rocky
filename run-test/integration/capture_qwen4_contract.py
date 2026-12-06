"""Opt-in native Ollama probe. Prints sanitized JSONL; never executes a model-selected function."""

import argparse
import json
from datetime import datetime, timezone
from urllib.request import Request, urlopen


MODEL = "qwen4:35b-a3b-q4_K_M"
TOOL = {
    "type": "function",
    "function": {
        "name": "lookup_room",
        "description": "Return the room code for a fictional course.",
        "parameters": {
            "type": "object",
            "properties": {"course": {"type": "string"}},
            "required": ["course"],
            "additionalProperties": False,
        },
    },
}
QUESTION = {
    "role": "user",
    "content": "Use lookup_room once for course DEMO-101. After you receive its result, reply with only the room code.",
}
ROOM = "MAPLE-731"


def emit(case, kind, value):
    print(json.dumps({"case": case, kind: value}, separators=(",", ":")), flush=True)


def fetch(base_url, path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = Request(base_url.rstrip("/") + path, data, {"Content-Type": "application/json"})
    with urlopen(req, timeout=120) as response:
        body = response.read(1024 * 1024 + 1)
    if len(body) > 1024 * 1024:
        raise ValueError("Probe exceeded the 1 MiB response limit.")
    return body


def chat(base_url, case, messages, *, think=None, tools=False, stream=False, budget=512):
    payload = {
        "model": MODEL, "messages": messages, "stream": stream, "keep_alive": "1m",
        "options": {"num_ctx": 65536, "num_predict": budget, "temperature": 0, "seed": 17},
    }
    if think is not None:
        payload["think"] = think
    if tools:
        payload["tools"] = [TOOL]
    emit(case, "request", payload)
    body = fetch(base_url, "/api/chat", payload)
    frames = [json.loads(line) for line in body.splitlines() if line.strip()] if stream else [json.loads(body)]
    calls, text = [], []
    for frame in frames:
        # Keep wire shapes, provider IDs, counts and terminal reasons; remove
        # volatile timings and actual reasoning BEFORE anything is printed.
        message = frame["message"]
        if message.get("thinking"):
            message["thinking"] = "[redacted]"
        frame = {k: v for k, v in frame.items() if k != "created_at" and not k.endswith("_duration")}
        emit(case, "chunk" if stream else "response", frame)
        calls.extend(message.get("tool_calls", []))
        text.append(message.get("content", ""))
    if not frames or not frames[-1].get("done"):
        raise ValueError(f"{case}: incomplete transport")
    # Reconstruct the assistant message using ONLY public content + calls.
    return {"role": "assistant", "content": "".join(text), "tool_calls": calls}, frames[-1].get("done_reason")


def capture(base_url):
    installed = json.loads(fetch(base_url, "/api/tags"))["models"]
    model = next((entry for entry in installed if entry["name"] == MODEL), None)
    if model is None:
        raise SystemExit(f"Model not installed: {MODEL}. No pull was attempted.")
    details = json.loads(fetch(base_url, "/api/show", {"model": MODEL}))
    emit("environment", "metadata", {
        "captured_at_utc": datetime.now(timezone.utc).isoformat(),
        "model": MODEL, "digest": model["digest"], "details": model["details"],
        "ollama_version": json.loads(fetch(base_url, "/api/version"))["version"],
        "capabilities": details.get("capabilities", []),
    })
    simple = [{"role": "user", "content": "Reply with only the word BLUE."}]
    for label, effort in (("omitted", None), ("high", "high"), ("xhigh", "xhigh")):
        chat(base_url, "text-" + label, simple, think=effort)
    chat(base_url, "length", simple, think="high", budget=1)
    for stream in (False, True):
        for label, effort in (("off", False), ("low", "low")):
            prefix = ("stream-" if stream else "buffered-") + label
            assistant, reason = chat(base_url, prefix + "-call", [QUESTION], think=effort, tools=True, stream=stream)
            calls = assistant["tool_calls"]
            if reason != "stop" or len(calls) != 1:
                raise ValueError(f"{prefix}: expected one finished call; review partial capture.")
            call = calls[0]
            fn = call.get("function", {})
            if fn.get("name") != "lookup_room" or fn.get("arguments") != {"course": "DEMO-101"}:
                raise ValueError(f"{prefix}: unexpected function or arguments; not continuing.")
            result = {"role": "tool", "tool_name": "lookup_room", "content": ROOM}
            if call.get("id"):
                result["tool_call_id"] = call["id"]
            final, reason = chat(base_url, prefix + "-result", [QUESTION, assistant, result],
                                 think=effort, tools=True, stream=stream)
            if reason != "stop" or final["tool_calls"] or ROOM not in final["content"]:
                raise ValueError(f"{prefix}: no final answer containing the supplied result.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="Native Ollama origin; run only during an idle window.")
    capture(parser.parse_args().base_url)
