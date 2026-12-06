# Python Example

Learn how to make your first request to the Rocky API using Python.

## Requirements

- Python 3.10 or newer
- The `requests` library
- Your Rocky API Key

## Install Dependencies

Rocky's Python examples use the `requests` library to communicate with the API. If you don't already have it installed, run:

```bash
pip install requests
```

## Authentication

Every request to the Rocky API requires an API key. Send it as a Bearer token in the `Authorization` header.

Keep your API key private. Anyone with access to your key can make requests on your behalf.

## Example Request

The example below discovers the active model and sends a request to the Rocky
API. Store only your key in the `ROCKY_API_KEY` environment variable before
running the script.

```python
import os
import requests

url = "https://rocky.cs.kent.edu/v1/responses"
headers = {
    "Authorization": f"Bearer {os.environ['ROCKY_API_KEY']}"
}

models_response = requests.get(
    "https://rocky.cs.kent.edu/v1/models",
    headers=headers,
    timeout=30,
)
models_response.raise_for_status()
model = models_response.json()["data"][0]["id"]

payload = {
    "model": model,
    "input": "Hello Rocky!",
    "store": False,
}

response = requests.post(url, headers=headers, json=payload, timeout=390)
response.raise_for_status()

data = response.json()
print(data["output_text"])
if data["status"] == "incomplete":
    print("Answer unfinished:", data["incomplete_details"]["reason"])
```

The model-list request prevents the example from depending on a model name that
may change between semesters.

Omit `max_output_tokens` for the advertised server default. This allowance covers
both thinking and the visible answer; a small value such as 300 can be exhausted
before any answer appears. An HTTP 200 can contain `status: "incomplete"`, so
check the status before treating the text as a finished answer. Rocky does not
silently increase a limit you explicitly set.

## Example Response

If the request succeeds, Rocky returns a JSON response similar to the example below.

```json
{
  "id": "resp_123...",
  "object": "response",
  "status": "completed",
  "model": "model-id-from-v1-models",
  "output": [
    {
      "type": "message",
      "role": "assistant",
      "content": [
        { "type": "output_text", "text": "Hello! How can I help you today?" }
      ]
    }
  ],
  "output_text": "Hello! How can I help you today?"
}
```

Rocky's documented Python interface uses `requests` and does not require an AI-provider SDK.

## Optional compatible client

If an assignment benefits from a higher-level client, the OpenAI Python library can be pointed at Rocky's base URL. This library is optional client-side convenience; the Rocky server does not import or depend on it.

```python
import os
from openai import OpenAI

client = OpenAI(
    api_key=os.environ["ROCKY_API_KEY"],
    base_url="https://rocky.cs.kent.edu/v1",
)

model = client.models.list().data[0].id

response = client.responses.create(
    model=model,
    input="Hello Rocky!",
    store=False,
)

print(response.output_text)
if response.status == "incomplete":
    print("Answer unfinished:", response.incomplete_details.reason)
```

## Try a local function call

Download [room_lookup.py](/examples/room_lookup.py). It asks for the room of
a fictional course. The first response can contain a function call instead of
text. Your Python program checks the function name and arguments, looks up a
room code locally, and sends it back using the call's `call_id`. Rocky never
runs your code. The second answer should contain the same room code.

With `ROCKY_API_KEY` set in your environment, run:

```sh
python -m pip install openai==2.53.0
python room_lookup.py
python room_lookup.py --stream --stateless
```

The first command after installation continues a stored response by ID. The
second replays the original input, returned items and lookup result without
storing a continuation. Each run uses two generation requests. The example
chooses reasoning effort `none` for buffered requests and `low` for streaming,
and checks model support before generating. In streaming mode it waits for
`response.completed` before acting. Tool selection is automatic: a normal
text answer on the first turn is valid API behavior but does not pass this demo.

## Next Steps

- [Generate your API key](/?frame=help&doc=apikey).
- Read the [API Reference](/?frame=help&doc=reference).
- Learn authentication [best practices](/?frame=help&doc=best-practices).
- Try the [JavaScript example](/?frame=help&doc=javascript).
- Stream text incrementally with the
  [Streaming Example](/?frame=help&doc=streaming).
- Analyze a local image with the
  [Image Input Example](/?frame=help&doc=image-input).
