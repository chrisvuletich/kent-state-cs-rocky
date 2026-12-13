# Rocky Chat API

This Flask service exposes Rocky's student-facing `POST /v1/responses` and
`GET /v1/models` endpoints and proxies valid generation requests to the
internal model bridge.

## Local configuration

Copy `.env.example` to `.env`, or set the values in the repository-root `.env`. Both the backend and this service must use the same `ROCKY_DB_BACKEND`, `ROCKY_DB_NAME`, and `ROCKY_MONGITA_PATH` so generated and revoked keys take effect immediately.

The service validates environment names, booleans, URLs, ports, limits, and
timeouts at startup. Invalid values fail immediately with the setting name;
omitted optional values use the defaults in `.env.example`.
The Granite client timeout must cover Granite's queue wait plus Ollama request
timeout and at least 15 seconds of transport margin. `/ready` remains unhealthy
when Granite reports different timeout settings, preventing partial rollout.

Start the complete local stack from the repository root:

```sh
python run-dev.py --mode both
```

Use `--seed` only when you intentionally want to load the fixture data.

## Request

```sh
curl http://127.0.0.1:5003/v1/responses \
  -H "Authorization: Bearer $ROCKY_API_KEY" \
  -H "Content-Type: application/json" \
  -d "{\"model\":\"$ROCKY_MODEL\",\"input\":\"Hello!\",\"store\":false}"
```

The plaintext API key is never stored by this service; it is SHA-256 hashed for
lookup. Course keys are also checked against the current course status and
owner's key-slot limit on each authenticated request, using the same
`rocky_common/course_keys.py` policy as the management backend. Missing courses
or policy storage do not grant access. Manual disabling, revocation, expiry,
and account suspension still apply. This avoids stale copied key flags after
simultaneous course changes. Keep the repository-root `rocky_common` package
with this service. Changes govern new requests, not generation already admitted.

Production `/ready` checks MongoDB connectivity and the API's required
indexes, including the shared course and account policy indexes. It does
not require a website installation. Successful index checks are reused for
up to 30 seconds per worker. This does not cache authorization decisions.

`ROCKY_PUBLIC_MODEL` defines the one model identifier students may
request and defaults to `OLLAMA_MODEL`.
Set `ROCKY_MODEL` to the identifier returned by an authenticated `GET /v1/models` request.
Each listed model also includes a Rocky-specific `metadata` object populated
from the active server configuration. It reports the context and output limits
plus support for streaming, instructions, and `previous_response_id`. Clients
that only need the standard model fields can ignore this additional object.

## Streaming and image input

Rocky supports opt-in OpenAI-style Responses SSE and bounded base64
JPEG/PNG/static-WebP input for buffered or streamed text responses. The built-in
web chat consumes the same stream, provides local image previews, and renders
owned conversation history without changing the public API contract.
Capability-aware deployment smoke checks, student examples, the local release
gate, and SDK compatibility tests cover each advertised inference path. See
[`STREAMING_AND_IMAGE_CONTRACT.md`](STREAMING_AND_IMAGE_CONTRACT.md). Both Rocky
and Granite must enable the corresponding rollout flag. Both features remain
disabled by default.

Per-request reasoning is enabled for the verified Qwen 4 inference tag. With
either transport, pass e.g. `"reasoning": {"effort": "low"}` or omit the object
to use the configured default. Discover supported efforts in
`/v1/models` metadata. When `supports_buffered_function_calls` is true,
buffered text requests may supply custom functions. Rocky returns proposed
calls; it does not execute them. When `supports_function_call_outputs` is true,
send results with the same key and `previous_response_id`, or replay the full
exchange for stateless calls. If `supports_streaming_function_calls` is true,
either turn can stream. Dispatch functions only from the final
`response.completed` output. For the mapping, wire contract and measured Granite fixtures, see
[`FUNCTION_CALLING_AND_REASONING_CONTRACT.md`](FUNCTION_CALLING_AND_REASONING_CONTRACT.md).

## Classroom queue

By default a person can have two generations active or waiting across their
website chats and personal API keys. A key issued to an email address shares
the registered account's allowance even while roster linking is pending.
Each course group shares its own allowance.
Buffered and streaming calls use the same FIFO. Excess submissions receive
HTTP 503 (`model_busy`) with `Retry-After`; wait before retrying. This is
separate from per-key requests per minute (HTTP 429). No new public header
or request parameter is needed.

## Website turns and continuation history

One website conversation accepts one generation at a time. Overlapping sends
return HTTP 409 (`conversation_busy`) before saving a second prompt or calling
Granite. Other conversations and direct API branches using
`previous_response_id` are independent. The owner-scoped claim lives on the
conversation document. Rocky releases it after finalization or disconnect;
if a worker dies, the next send can reclaim it after the Granite client timeout
plus 60 seconds (375 seconds by default). Active streams refresh the claim.

Website model context uses at most the latest 20 eligible messages. Only
complete prompt/answer pairs are replayed. New pairs share a turn ID; older
messages are paired by adjacency. Viewing and exporting history still includes
failed, pending and older messages. Both website and API history are trimmed
by whole user turns, including any associated function calls and results.
The current input and instructions take priority over stored history.
Text-block separators count against the same character budget as history.
If a valid function result and its required pending turn cannot fit together,
Rocky returns 400 `input_too_large` before inference. Shorten the results or
start a new request. Unknown call IDs remain validation errors.

MongoDB history reads fetch image metadata first and only retrieve the images
retained for inference. The private conversation list, detail and export routes
return JSON 503 on storage outages. A failed sidebar timestamp refresh does not
invalidate an already saved message.

The private website POST to `/conversations/<conversation_id>` with
`{"page": true}` returns the latest 30 messages in chronological order,
without image bytes. Pass the returned `before` cursor for an older page
(null means no more pages), or pass a message's `attachment_id` instead
to retrieve its images. Both references must belong to the same account
and conversation. Full detail and export requests remain unpaged.

The output ceiling applies to the final model input. An image retained from
history qualifies for the image limit even if the follow-up is text. If the
last image is dropped, the text limit applies. An explicit budget above that
limit returns a 400 on `max_output_tokens`; it is never silently reduced.

## Request rate limits

Rocky applies separate per-key, fixed-minute request limits to
`POST /v1/responses` and `GET /v1/models`. Configure them with
`ROCKY_RESPONSES_RATE_LIMIT_PER_MINUTE` and
`ROCKY_MODELS_RATE_LIMIT_PER_MINUTE`; the example defaults are 10 and 120.

Once a request is authenticated and its limit is consumed, the response
includes:

- `x-ratelimit-limit-requests`: the configured requests-per-minute limit
- `x-ratelimit-remaining-requests`: requests remaining in the current window
- `x-ratelimit-reset-requests`: time until the window resets, such as `17s`

An exhausted key receives HTTP `429`, error code `rate_limit_exceeded`, the
same three request-limit headers, and `Retry-After` in whole seconds. Invalid
credentials and health/readiness checks do not consume these limits. Authenticated
requests count even for malformed JSON, oversized bodies handled by Rocky, and
validation failures. Rocky does not
enforce token-per-minute limits, so it does not emit token-limit headers.

## Request errors

Both public routes include `x-request-id` and `X-Rocky-Request-Id` on errors.
Before streaming begins the response is JSON: `{error: {message, type, param, code}}`.
After streaming begins, check for a final `error` event even when HTTP status is 200.

- A non-string content block type returns 400 `invalid_type` with the field path.
  Requests must be JSON objects with valid Unicode, no NUL in field names,
  finite numbers, signed 64-bit integers and at most 64 levels of nesting.
  Unrepresentable bodies follow the 400 `invalid_json` path.
- Missing or invalid credentials return 401. If key or access-policy lookup
  fails, Rocky returns 503 `authentication_unavailable` without running the model.
- Missing or differently owned previous responses return 404 `response_not_found`.
  A failed context read or write returns 503 `response_storage_unavailable` or
  the corresponding stream error. A write failure can occur after generation;
  don't treat partial output as a saved continuation. When audit storage is
  available, Rocky retains generated text separately from the public error.

Generation-token exhaustion is separate from rate limiting. When the provider
reports `stop_reason: length`, buffered responses return HTTP 200 with
`status: incomplete` and `incomplete_details.reason: max_output_tokens`; streams
terminate with `response.incomplete`. Partial or empty output and usage are
preserved. Explicit budgets are never silently raised or retried. Public stored
context omits empty assistant messages. Web-chat partial turns use the existing
failed-message state so they remain visible but are excluded from automatic
history. Audit telemetry records outcome `failed`, HTTP 200, error stage
`generation`, and error type `max_output_tokens` (not a network failure).

## Permanent request records

When telemetry is enabled, every `GET /v1/models` or `POST /v1/responses` attempt receives an
`x-request-id` (also available as `X-Rocky-Request-Id`) and is written to
`telemetry_interactions`. Records include the complete parsed request and public response, credential
ownership, trustworthy user attribution when available, course/group context,
outcome, token counts, model timing, and bounded queue admission details.
Queue details include only status, initial position, depth, wait duration,
capacity, and queued bytes on arrival. Authorization headers, plaintext API
keys, key hashes, cookies, service secrets, and arbitrary Granite telemetry are
not recorded.
Valid prompt, instruction, and response text is recorded verbatim. Malformed
JSON bodies are represented by their byte length and digest because the service
cannot reliably distinguish content from accidentally included credentials in
an unparseable body.

Sending a request to the bridge does not prove it reached inference. Rocky
records the bridge dispatch time in `inference_dispatched_at` on finalization
when admission is confirmed or a legacy result confirms generation. A stream
that disconnects after a validated start still counts, even without a final
event. Queue declines and disconnects before a confirmed start remain in
API traffic and error counts but not inference metrics.
The optional telemetry refresh and website backend use the same unresolved
threshold (375 seconds by default); keep their timeout settings in sync.

Production defaults to `ROCKY_REQUIRE_REQUEST_LOGGING=true`. If the initial
audit insert or any required pre-inference request, identity, or model-input
update fails, Rocky returns `503` without invoking the model. A required final
write failure prevents a success response (`request_logging_unavailable`).
When storage itself is unavailable a record may be missing or remain in
`received`; correlate by request ID when investigating. Set the variable
explicitly to `false` only when unlogged inference is acceptable.
