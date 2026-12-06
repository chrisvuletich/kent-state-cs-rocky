# API Reference

Rocky exposes a response-generation endpoint and a model-list endpoint. It
supports text prompts, optional local image input, buffered JSON responses, and
optional Server-Sent Event (SSE) streaming. It uses ordinary HTTP, JSON, and
SSE, so no provider-specific client library is required.

## Endpoint and authentication

| Method | Endpoint | Authentication |
| --- | --- | --- |
| POST | `https://rocky.cs.kent.edu/v1/responses` | `Authorization: Bearer sk_kent_...` |
| GET | `https://rocky.cs.kent.edu/v1/models` | `Authorization: Bearer sk_kent_...` |

The request body must be valid JSON. API keys placed in the JSON body or URL are not accepted.

## Available models

Call `GET /v1/models` before sending a response request and use the identifier from its `data` array. The installed model can change between semesters, so examples intentionally use a placeholder instead of assuming a model name.

Rocky is the service name, not a model identifier. A request such as
`"model": "rocky"` is invalid; copy the exact `data[0].id` value returned by
your authenticated model-list request.

Rocky keeps the standard model fields and adds a Rocky-specific `metadata`
object describing the currently configured capabilities:

```json
{
  "object": "list",
  "data": [
    {
      "id": "model-id-from-v1-models",
      "object": "model",
      "created": 0,
      "owned_by": "kent-state",
      "metadata": {
        "default_reasoning_effort": "medium",
        "supported_reasoning_efforts": ["none", "low", "medium", "high", "xhigh"],
        "max_output_tokens": 8192,
        "max_image_output_tokens": 12288,
        "max_context_tokens": 65536,
        "max_context_characters": 262144,
        "supports_streaming": true,
        "supports_buffered_function_calls": true,
        "supports_streaming_function_calls": true,
        "supports_function_call_outputs": true,
        "supports_image_input": true,
        "max_images_per_request": 4,
        "max_image_bytes": 4194304,
        "max_image_total_bytes": 6291456,
        "max_image_pixels": 20000000,
        "max_image_total_pixels": 40000000,
        "supports_previous_response_id": true,
        "supports_instructions": true,
        "model_dependent_parameters": [
          "frequency_penalty",
          "presence_penalty"
        ]
      }
    }
  ]
}
```

The feature flags and limit values come from the server's active configuration
and may differ from this example. Check them at runtime instead of assuming that
streaming or image input is enabled. Clients may use this metadata to configure
their interface or ignore it when they only use buffered text. The additional
object does not change the required model-list fields.

## Request fields

When model metadata includes `supports_buffered_function_calls: true`, a buffered
text request can also include a function definition, for example
`"tools": [{"type":"function","name":"lookup_room","parameters":{"type":"object","properties":{"course":{"type":"string"}},"required":["course"]}}]`.
The model may answer normally or return one or more `function_call` items in
`output`. Each has a name, a unique `call_id`, and JSON-encoded object arguments.
Function parameters use an object schema. Supported keywords are `type` (one
type name), `properties`, `required` (distinct string names), `items`,
`additionalProperties` (boolean or schema), `title`, `description`, and
`enum`. Unsupported keywords or malformed definitions return a field-specific
400 before generation. This validates the definition, not the model’s arguments.
Rocky never executes a function. Validate its name and arguments in your own
application. Only act on calls from a completed response. Set
`parallel_tool_calls: false` to allow at most one call, or `tool_choice: "none"`
to withhold functions. Disabled definitions are still validated, but do not
consume model context or prevent an image request. Forced choices, strict mode,
and combining images with active functions or function-call history are not supported.

When model metadata advertises `supports_streaming_function_calls: true`, set
`stream: true` on the first turn or its follow-up. Text deltas may arrive
before calls. Rocky sends one complete JSON argument string as a
`response.function_call_arguments.delta` per call. Do not run a function
on that event or on `response.output_item.done`: wait for
`response.completed`, then use its `response.output` just as for buffered
calls. On `response.incomplete`, `error`, or disconnect, execute nothing.

When `supports_function_call_outputs` is true, submit one string result per
pending call, using the returned `call_id` (not the item `id`). No new user
message is needed. For a stored response, send this with the same API key:

```json
{
  "model": "model-id-from-v1-models",
  "previous_response_id": "resp_from_first_turn",
  "input": [{"type": "function_call_output", "call_id": "call_from_first_turn", "output": "MAPLE-731"}]
}
```

For stateless use, set `store: false` on both turns and omit
`previous_response_id`. Build the second input array from the original user
message, all items from the first response’s `output` in order, then the result
items. Resend `tools` only if Qwen should be able to request more calls.

| Field | Type | Required | Description | Default |
| --- | --- | --- | --- | --- |
| `model` | string | Yes | Model identifier returned by `GET /v1/models`. | None |
| `input` | string or array | Yes | A prompt, messages with text or supported image blocks, or the function-call history/results described above. A stored call can be answered with results alone. | None |
| `tools` | array | No | Function definitions for this request only. | No tools |
| `tool_choice` | string | No | `auto` with definitions, or `none`. | `auto` with tools; otherwise `none` |
| `parallel_tool_calls` | boolean | No | Set to `false` to allow at most one proposed call. | `true` with functions enabled |
| `instructions` | string | No | System-level instructions applied before the input. | None |
| `temperature` | number | No | Sampling temperature from 0 through 2. | Model default |
| `top_p` | number | No | Nucleus sampling value from 0 through 1. | Model default |
| `max_output_tokens` | integer | No | Maximum generated tokens, shared by thinking and visible output. The text ceiling is `metadata.max_output_tokens`; requests containing an image may use `metadata.max_image_output_tokens`. | Applicable advertised ceiling |
| `reasoning` | object | No | Example: `{"effort":"low"}`. Use an effort listed in `metadata.supported_reasoning_efforts`; omit this field if the list is empty or missing. | Advertised default |
| `frequency_penalty` | number | No | Frequency penalty from -2 through 2; its effect depends on the deployed model and Ollama runtime. | Model default |
| `presence_penalty` | number | No | Presence penalty from -2 through 2; its effect depends on the deployed model and Ollama runtime. | Model default |
| `metadata` | object | No | Application metadata returned with the response, up to 16 KiB when encoded as JSON. | `{}` |
| `store` | boolean | No | Allow the response to be used for later continuation. Institutional audit logging is independent of this field. | `true` |
| `previous_response_id` | string | No | Continue from a previously stored response created by the same credential. | None |
| `stream` | boolean | No | Return SSE lifecycle and text-delta events when streaming is advertised. | `false` |

Rocky validates and forwards both penalty fields for OpenAI-compatible clients,
but some Ollama models may ignore one or both. Clients should not depend on a
specific penalty behavior unless it has been verified with the model currently
returned by `GET /v1/models`. The model metadata identifies these fields under
`model_dependent_parameters`.

The website and API use `default_reasoning_effort` (normally `medium`) when you
omit `reasoning`. An override applies only to that request, including streamed
requests. Send it again on a follow-up if you want to keep it. On the verified
Qwen 4 model, `none` disables thinking and `medium` and `high` use the same
native setting. Only the visible answer is returned; reasoning summaries and
the top-level `reasoning_effort` field are not supported. The SDK-compatible
`usage.output_tokens_details.reasoning_tokens` value of 0 is a placeholder,
not a measured thinking-token count. The Ollama context window is capped by
`max_context_tokens`, which is also server-managed rather than a request field.
`max_context_characters` is a separate application-level request and
conversation-history guard, not a tokenizer count.

The simplest request uses a string:

```json
{
  "model": "model-id-from-v1-models",
  "input": "Explain recursion in one paragraph.",
  "store": false
}
```

For multiple messages, `content` can be a string or a list of text blocks:

```json
{
  "model": "model-id-from-v1-models",
  "input": [
    { "role": "user", "content": "My name is Flash." },
    { "role": "assistant", "content": "Nice to meet you." },
    {
      "role": "user",
      "content": [{ "type": "input_text", "text": "What is my name?" }]
    }
  ],
  "store": false
}
```

Hosted tools, uploaded file IDs, remote image URLs, structured output, audio, and video
are not part of Rocky's current contract. Unsupported parameters and content
types return a 400 error instead of being silently ignored.

To continue a stored response, send its response ID:

```json
{
  "model": "model-id-from-v1-models",
  "input": "Give me another example.",
  "previous_response_id": "resp_123..."
}
```

## Image input

When the selected model advertises `supports_image_input: true`, a user message
may contain `input_text` and `input_image` blocks:

```json
{
  "model": "model-id-from-v1-models",
  "input": [
    {
      "role": "user",
      "content": [
        { "type": "input_text", "text": "What is shown in this image?" },
        {
          "type": "input_image",
          "image_url": "data:image/png;base64,iVBORw0KGgo...",
          "detail": "auto"
        }
      ]
    }
  ],
  "store": false
}
```

Rocky accepts Base64 data URLs for JPEG, PNG, and static WebP files. It rejects
remote URLs, `file_id`, GIF, SVG, animation, images in non-user messages, and
`detail` values other than `auto`. The model metadata reports the current
image-count, decoded-byte, and pixel limits. Rocky verifies the real container,
dimensions, and decoded size; a data URL's declared media type is not trusted by
itself.

See the [Image Input Example](/?frame=help&doc=image-input) for complete Python
and JavaScript examples.

## Streaming response

When the selected model advertises `supports_streaming: true`, add
`"stream": true`. A successful request returns `text/event-stream` instead of
one JSON document. Every frame contains matching `event` and `data.type` values:

```text
event: response.output_text.delta
data: {"type":"response.output_text.delta","sequence_number":4,"delta":"Hello",...}

```

Rocky's text stream starts with `response.created`, sends one or more
`response.output_text.delta` events, and ends successfully with
`response.completed`. Sequence numbers start at zero and increase by one. There
is no `[DONE]` sentinel. Concatenate delta strings for live display, but treat
the request as successful only after validating `response.completed`.

If the generation allowance is exhausted, the stream ends with
`response.incomplete` instead. Its response has `status: "incomplete"` and
`incomplete_details: {"reason": "max_output_tokens"}`. It may contain partial
text or no text deltas at all if thinking consumed the entire allowance.
The output item's status is also `incomplete`; usage is retained. This is a
reported generation limit, not a connection failure.

Validation failures that occur before streaming begins remain ordinary JSON
errors with their normal non-200 HTTP status. If generation fails after the SSE
response begins, Rocky sends a terminal `error` event; the already-sent HTTP
status remains 200. See the
[Streaming Example](/?frame=help&doc=streaming) for parsers that handle chunk
boundaries and terminal errors.

## Successful response

```json
{
  "id": "resp_123...",
  "object": "response",
  "created_at": 1786032000,
  "status": "completed",
  "model": "model-id-from-v1-models",
  "output": [
    {
      "id": "msg_123...",
      "type": "message",
      "status": "completed",
      "role": "assistant",
      "content": [
        {
          "type": "output_text",
          "text": "Recursion is ...",
          "annotations": []
        }
      ]
    }
  ],
  "output_text": "Recursion is ...",
  "usage": {
    "input_tokens": 8,
    "output_tokens": 24,
    "total_tokens": 32
  }
}
```

Use `output_text` when you only need the generated text. The structured
`output` array is available for students practicing a familiar response-envelope
pattern. The built-in website uses a private conversation extension that is not
part of the public student contract.

## Incomplete response

Buffered requests also return HTTP 200 when the model reaches its output limit.
The response uses the same envelope as above, but `status` (including the
assistant output item's status) is `incomplete`, and `incomplete_details` is
`{"reason": "max_output_tokens"}`. `output_text` contains any partial answer,
possibly an empty string. Check the response status before using the answer as
finished data; HTTP status alone is not sufficient.

Omit `max_output_tokens` to use the advertised server default. An explicitly
smaller limit is honored without automatic increases or hidden retries. Thinking
and the visible answer share the allowance. With `store: true`, the input and
any nonempty partial answer can be used through `previous_response_id`; private
thinking is not continuation context, and a new request does not resume that
internal thinking exactly where it stopped.

## Error response

```json
{
  "error": {
    "message": "temperature must be between 0 and 2.",
    "type": "invalid_request_error",
    "param": "temperature",
    "code": "invalid_value"
  }
}
```

Responses generated by the Rocky application include an `x-request-id` header
that can be used to find the matching audit record when troubleshooting. An
ingress-level `413` or `429` can be returned by Nginx before the request reaches
Rocky and therefore may not have a Rocky request ID. Authenticated requests that
reach application rate-limit enforcement also include `x-ratelimit-limit-requests`,
`x-ratelimit-remaining-requests`, and `x-ratelimit-reset-requests`. The reset
value is a duration such as `17s`.

The **Errors and Troubleshooting** guide lists the current error codes, explains
when a retry is appropriate, and includes a Python `requests` example.

## Status codes

| Status | Meaning |
| --- | --- |
| 200 | A buffered response is available, or SSE began. Check `status` or the terminal SSE event: token-limited output is `incomplete`, not `completed`. |
| 400 | The JSON, model, input, or generation settings are invalid. |
| 401 | The Bearer key is missing, invalid, inactive, revoked, or expired. |
| 404 | The requested previous response does not exist or is not owned by this credential. |
| 413 | The request body is too large. |
| 429 | The API key exhausted its request limit, or the ingress network-address limit was reached. |
| 502 | Rocky could not reach the model service or received an unusable response. |
| 503 | The finite model queue was full or its wait expired, or a required internal service is unavailable. |
| 504 | Model generation timed out. |
