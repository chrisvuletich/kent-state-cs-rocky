# Rocky Model Bridge

This is an authenticated internal Flask bridge between the Rocky chat API and
Ollama. It is not a public student API and should bind to loopback or an
interface restricted to Rocky.

Copy `.env.example` to `.env`, ensure Ollama is running with the configured `OLLAMA_MODEL`, and start it from this directory:

```sh
python -m app.main
```

The bridge validates environment names, service URLs, ports, limits, and
timeouts at startup. Invalid values fail immediately with the setting name;
omitted optional values use the defaults in `.env.example`.

The bounded FIFO admission behavior for classroom request bursts is defined in
[`INFERENCE_QUEUE_CONTRACT.md`](INFERENCE_QUEUE_CONTRACT.md). Buffered requests
now use the process-local queue, bounded by request count and raw request-body
bytes. Streaming requests share the same admission authority and use blank
NDJSON heartbeat lines while waiting and whenever an active provider stream is
temporarily silent. A queued disconnect cancels its ticket; a queue timeout
becomes a terminal private `model_busy` event. Heartbeat intervals must be at
least 0.1 seconds. The queue stays inside the single Granite process and does
not require Redis or a durable job service.

`ROCKY_ENABLE_STREAMING` is a disabled-by-default rollout gate for Granite's
internal text stream. When enabled, `POST /generate` accepts `"stream": true`,
requests Ollama's chat stream, and returns provider-neutral NDJSON. The regular
JSON response remains the default. `ROCKY_ENABLE_IMAGE_INPUT` gates Rocky's
strictly normalized private image blocks and maps them to
Ollama's per-message `images` array. Both JSON and streaming generation support
them. The complete contract is documented in
[`../api-rocky/STREAMING_AND_IMAGE_CONTRACT.md`](../api-rocky/STREAMING_AND_IMAGE_CONTRACT.md)
and enforced by `app/stream_contract.py` tests. This direct example is for
local development only. Test production generation through Rocky's public API.

```sh
curl -N http://127.0.0.1:5002/generate \
  -H "Content-Type: application/json" \
  -H "X-Rocky-Granite-Token: $ROCKY_GRANITE_TOKEN" \
  -d '{
    "input": [{
      "role": "user",
      "content": [{"type": "input_text", "text": "Hello"}]
    }],
    "stream": true
  }'
```

Install the updated `requirements.txt` before restarting the bridge. Readiness
and generation use HTTPX directly to `OLLAMA_BASE_URL` (no environment proxy).
The existing `ROCKY_OLLAMA_TIMEOUT_SECONDS` (default 150) is one elapsed-time
budget for connection, headers and response, separate from queue wait. Receiving
thinking or output does not reset it. Both transports require boolean
`done: true` and bound provider bodies to 16 MiB; NDJSON lines are capped at
1 MiB. An unfinished buffered response is not a successful answer.
Explicit completion reasons must agree and be `stop` or `length`. A text
response may omit the reason, but proposed function calls require the native
`done_reason: "stop"`. A fallback telemetry field alone cannot release a call.

Accepted streams send a blank keepalive before opening Ollama. Further
keepalives cover the wait for headers as well as gaps in visible text.
On stream closure, Granite cancels any pending read, closes the upstream
connection and releases the slot. Buffered timeouts return HTTP 504; after
the stream opens, timeouts use a terminal `model_timeout` error event.

Rocky consumes this private stream and translates it into public Responses SSE.
With active function definitions the private completed frame also carries
`tool_calls`: complete validated calls in provider order, or an empty array.
Text still streams independently. Calls from earlier native frames are not
released until the provider finishes, and token-limited turns publish no calls.

The internal `completed` event means the provider finished generating, including
when its token allowance ran out. In that case `telemetry.provider.stop_reason`
is `length`, and zero visible text deltas are valid (thinking shares the output
budget). Buffered replies likewise allow an empty string only for this stop
reason. Rocky translates this into public `status: incomplete` /
`response.incomplete`, preserving usage and partial output. Other empty or
malformed model responses remain errors (`invalid_model_response`).
Granite performs defense-in-depth image verification before contacting Ollama.
Public rollout for either feature requires its matching flag in both services,
and Granite readiness verifies the installed Ollama model advertises `vision`
before image input can be ready.

For the verified Qwen 4 quant, `/ready` also requires Ollama's `thinking`
capability. Rocky and Granite share the model-specific effort mapping in
[`rocky_common/reasoning.py`](../rocky_common/reasoning.py); deploy that
package with both services. For overrides, `/generate` accepts only
`"reasoning": {"effort": "..."}`. Native thinking is never sent back; only
its presence is reported. An answer without thinking text is still valid.

Set the same `ROCKY_GRANITE_TOKEN` here and on the Rocky chat API. The public
model identifier is configured with `ROCKY_PUBLIC_MODEL`; the bridge sends the
server-controlled `OLLAMA_MODEL` to Ollama. `/ready` verifies that Ollama is
reachable and that the configured model is installed. When the bridge token is
configured, both `/generate` and `/ready` require it in
`X-Rocky-Granite-Token`. Production generation also requires the opaque
`X-Rocky-Queue-Owner` header generated by the Rocky API. The default
`ROCKY_GRANITE_QUEUE_MAX_PER_OWNER=2` counts both active and waiting tickets.
Set it to zero on both services to disable only the owner limit.

The authenticated `/ready` response includes an aggregate `queue` snapshot:
active requests, waiting requests, queued bytes, and each configured maximum.
It also reports the Ollama request, queue-wait, and heartbeat settings so Rocky
can reject a partially applied timeout rollout.
This is operational context only; normal queue occupancy does not make the
service unhealthy. Each private generation result also includes bounded queue
admission telemetry for Rocky's permanent interaction record.

```sh
curl http://127.0.0.1:5002/ready \
  -H "X-Rocky-Granite-Token: $ROCKY_GRANITE_TOKEN"
```

## Private hardware snapshot

`GET /hardware` returns a bounded snapshot of local CPU/RAM, NVIDIA GPU/VRAM,
loaded Ollama models, and active bridge inference requests. Production requires
`ROCKY_HARDWARE_METRICS_TOKEN`; callers send the same value in
`X-Rocky-Metrics-Token`. Missing `nvidia-smi` or Ollama data is marked partial.

The snapshot describes the host running this process. To measure Granite rather
than Rocky, run the metrics-only app on Granite:

```sh
python -m app.hardware_main
```

The metrics-only app exposes `/health` and `/hardware`, but no generation route.
Bind it to a private address, restrict its port to Rocky at the firewall, and
use the tracked `granite-hardware-metrics.service.example` for systemd.
