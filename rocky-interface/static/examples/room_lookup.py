"""Two-turn Rocky function calling demo. Run with --help for options."""

import argparse
import json
import os
import secrets
from urllib.parse import urlsplit

import httpx
from openai import OpenAI


PROMPT = ("Use lookup_room once for course DEMO-101. After you receive its result, "
          "reply with only the room code.")
TOOL = {
    "type": "function", "name": "lookup_room",
    "description": "Return the room code for a fictional course.",
    "parameters": {
        "type": "object", "properties": {"course": {"type": "string"}},
        "required": ["course"], "additionalProperties": False,
    },
}


def completed_turn(client, stream, **body):
    if stream:
        with client.responses.create(stream=True, **body) as events:
            for event in events:
                if event.type == "response.completed":
                    return event.response
                if event.type in {"response.incomplete", "response.failed", "error"}:
                    raise ValueError(f"Unsuccessful stream: {event.type}")
        raise ValueError("Stream closed without response.completed.")
    response = client.responses.create(**body)
    if response.status != "completed":
        raise ValueError(f"Unsuccessful response: {response.status}")
    return response


def run_demo(client, *, stream=False, stateless=False):
    model = client.models.list().data[0]
    mode = "streaming" if stream else "buffered"
    effort = "low" if stream else "none"
    caps = model.metadata
    if not (caps.get(f"supports_{mode}_function_calls") and caps.get("supports_function_call_outputs")
            and effort in caps.get("supported_reasoning_efforts", [])):
        raise ValueError(f"{model.id} does not advertise the {mode} demo capabilities.")

    user = {"role": "user", "content": PROMPT}
    options = dict(model=model.id, store=not stateless, reasoning={"effort": effort})
    first = completed_turn(client, stream, input=[user], tools=[TOOL],
                           parallel_tool_calls=False, **options)
    calls = [item for item in first.output if item.type == "function_call"]
    if len(calls) != 1 or calls[0].name != "lookup_room":
        raise ValueError("Expected one lookup_room call; no function was run.")
    call = calls[0]
    args = json.loads(call.arguments)
    if args != {"course": "DEMO-101"}:
        raise ValueError("Unknown course or unexpected arguments; no function was run.")

    # Only this local lookup is allowed. Never run a model-provided command.
    # A fresh code proves the answer came from this result, not the prompt.
    rooms = {"DEMO-101": "MAPLE-" + secrets.token_hex(4).upper()}
    room = rooms[args["course"]]
    result = {"type": "function_call_output", "call_id": call.call_id, "output": room}
    if stateless:
        history = [user, *(item.model_dump(exclude_none=True) for item in first.output), result]
        final = completed_turn(client, stream, input=history, **options)
    else:
        final = completed_turn(client, stream, previous_response_id=first.id, input=[result], **options)
    for turn in (first, final):
        if turn.reasoning is None or turn.reasoning.effort != effort:
            raise ValueError(f"The response did not confirm the requested {effort} reasoning effort.")
    if final.output_text.strip() != room:
        raise ValueError("The follow-up did not return the exact room code supplied by the lookup.")
    return final.output_text.strip()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stream", action="store_true", help="stream both turns")
    parser.add_argument("--stateless", action="store_true", help="replay history instead of storing it")
    parser.add_argument("--base-url", default="https://rocky.cs.kent.edu/v1", help="trusted Rocky API base URL")
    args = parser.parse_args()
    url = urlsplit(args.base_url)
    if not (url.scheme == "https" or (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"})):
        parser.error("Use HTTPS for a remote API.")
    if not os.getenv("ROCKY_API_KEY"):
        parser.error("Set ROCKY_API_KEY to your regular Rocky API key first.")
    with OpenAI(api_key=os.environ["ROCKY_API_KEY"], base_url=args.base_url,
                max_retries=0, http_client=httpx.Client(timeout=390, follow_redirects=False)) as client:
        print(run_demo(client, stream=args.stream, stateless=args.stateless))
