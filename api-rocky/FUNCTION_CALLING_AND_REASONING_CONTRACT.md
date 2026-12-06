# Function calling and reasoning

**Implementation:** per-request reasoning and buffered/streamed function calls
with stored or stateless text continuation. The native model recording below is
not evidence of a public deployment. Check live model metadata and run the
[release checks](../deploy/RELEASE_CHECKLIST.md#function-calling-and-reasoning) before sign-off.

## What Granite actually returned

On December 5, 2026 (Kent time), we sent 12 synthetic requests directly to
Ollama 0.40.21 on Granite's 32 GiB V100. The tag was
`qwen4:35b-a3b-q4_K_M`, digest prefix `2590105c1e3f`; the full digest and
capture time are in the [native recording](../run-test/fixtures/qwen4/ollama-granite.jsonl).
The model advertised completion, vision, tools and thinking. We requested a
65,536-token context, temperature 0, seed 17, and 512 output tokens unless
noted. This is a compatibility check, not a speed benchmark or a 64K-input test.

| Native request | Observation |
| --- | --- |
| Text only; omit `think`, send `"high"`, or send `"xhigh"` | All three returned visible `BLUE`, nonempty thinking and `done_reason: "stop"`. This does not establish how much effort the model spent. |
| Same prompt, high, one output token | Empty content, nonempty thinking, `eval_count: 1`, `done_reason: "length"`. This is an incomplete answer, not a gateway failure. |
| Buffered tool call; `think: false` and `think: "low"` | Each returned empty content and one structured `lookup_room` call with object arguments, a provider ID and function index 0. Both ended with **stop**, not a special tool finish reason. Only low returned thinking. |
| Streamed tool call; same two settings | Each produced a nonterminal NDJSON frame holding the whole structured call, followed by a separate terminal stop frame without the call. Low also emitted thinking-only frames. Don't read only the last frame or require a text delta. |
| Four follow-ups (one per call above) | Replayed user, assistant content/call, and a tool message containing the fixed synthetic result and matching provider ID. **No prior thinking was replayed.** Every final answer was exactly `MAPLE-731`, with no additional call. |

This verifies one function, in this quant/runtime, for these prompts. It does
**not** verify provider-enforced strict schemas, forced choices, multiple calls,
mixed text and calls, longer chains, or tool+image input. Do not advertise those
combinations on the basis of this capture. Ollama [documents its native tool
format](https://docs.ollama.com/capabilities/tool-calling); the public shape
below follows the [Responses function calling guide](https://developers.openai.com/api/docs/guides/function-calling).

## Public contract: reasoning (Phase 1)

- Accept `reasoning: {"effort":"low"}`; omitting the entire field uses the
  configured Rocky default (currently medium) for that request alone. Reject
  missing/unknown effort, non-objects, summaries and unsupported keys with a
  field-specific 400. Do not require the private bridge's legacy detailed summary.
- Qwen 4 mapping: `none → false`, `low → "low"`, `medium → "high"`,
  `high → "high"`, `xhigh → "xhigh"`. This is Rocky policy, not five native
  levels. Do not send raw `"medium"` or assume these mappings on another model.
  Advertise the configured model's supported public values and default.
  [Qwen's native levels](https://huggingface.co/Qwen/Qwen4-35B-A3B#thinking-control).
- No thinking-text output, streaming, history or audit storage. Track requested
  and effective efforts and whether any thinking was observed; absence of
  thinking is not an error on an otherwise valid reply. Don't infer a reasoning
  token count from frames. Keep the existing generation budgets and incomplete
  behavior. No public per-request context-window override.
- `GET /v1/models` reports `metadata.supported_reasoning_efforts` and
  `default_reasoning_effort`. An empty list means no overrides. Qwen discovery
  returns 503 if the matching Granite policy or an advertised streaming/image
  capability cannot be confirmed. Discovery shares concurrent checks within
  each worker and caches only success for five seconds; readiness is uncached. Deploy Granite
  and the shared policy before upgrading Rocky. If a bridge does not confirm the
  selected effort, Rocky fails the request (or sends a terminal stream error)
  instead of reporting a successful response.
- On Qwen, the buffered response and SSE response objects report the effective
  **public** setting in `reasoning.effort`. Audit metadata distinguishes the
  requested effort (null when omitted), effective public effort, native Ollama
  setting and observed thinking boolean. No thinking text is retained.
  The required SDK usage breakdown keeps its existing 0 placeholder; only
  total generation tokens are measured by Ollama.

## Buffered function loop (Phases 2–3)

1. A client provides a flat Responses function definition in `tools` (name,
   optional description, object parameters). The bridge nests it under
   `function` for Ollama. Accept omitted/false `strict` only; no guarantee of
   schema-constrained decoding. No hosted tools, external schema fetching, or
   server-side execution. Absence of tools and `tools: []` are equivalent.
2. Default to `auto` with tools, otherwise `none`. Explicit `none` withholds
   definitions from Ollama. Disabled definitions are still validated and audited,
   but do not consume model context or prevent an otherwise valid image turn.
   Actual tool history remains text-only. Reject `required` and forced/named choices.
   With calls enabled, preserve multiple valid calls in order; a
   `parallel_tool_calls: false` request must never yield multiple executable
   calls. If the provider violates that constraint, fail visibly, never drop a
   call. This policy doesn't run anything in parallel on the server.
3. A successful turn can contain text, calls, or both. Use one ordered output
   list. Each complete `function_call` has an item `id`, a distinct opaque
   `call_id`, a declared function `name`, and `arguments` as a JSON **string**
   encoding an object. Keep IDs stable across events and continuation; do not
   use the function name or provider index as identity. Translate IDs on the
   provider side consistently for both stored and replayed turns.
4. The **client** selects its own allowlisted implementation, validates arguments,
   executes locally, and sends `{"type":"function_call_output","call_id":"…","output":"…"}`.
   String results only. No new user message is required when resolving pending
   calls. No queue slot stays allocated between requests.
5. Stored: resolve the ID in the existing credential-scoped `previous_response_id`
   history. Stateless: replay original user input, assistant calls, and results
   in order. Requests with multiple pending calls must supply one result for
   each before resuming generation; reject unknown, duplicate, missing or
   already-resolved IDs within the supplied history. No cross-key lookup or
   audit-log fallback. Resend definitions if new calls should be available.
   Keep calls/results together when trimming history; don't drop an unresolved
   call needed for the current input. Existing text-only histories remain valid.

**Bounds and errors.** For the first implementation, start with at most 16
unique named definitions and 16 calls per turn, names of 1–64 ASCII letters,
digits, underscores or hyphens, 32 KiB for all definitions and 16 KiB per
argument object or result (UTF-8). Count them towards existing body/context
limits as well. Bound schema nesting (e.g. 8 levels); reject references rather
than resolving them. Invalid client fields get a param-specific 400 before
inference; malformed/undeclared provider calls produce a sanitized upstream
error, not a 400 attributed to the student. Never treat truncated argument JSON
as actionable. `length` remains incomplete, no implicit retries. Maintain
per-request auth, rate limiting, queueing and institutional request/response
auditing independently of `store`. Only completed calls in a completed turn
are eligible for execution.

## Streaming contract (Phase 4)

Keep the existing plain-text SSE contract. On a tool-enabled request, send
`response.created` and `response.in_progress` but defer opening the first
output item until its type is known. A call gets `response.output_item.added`,
`response.function_call_arguments.delta` (one complete JSON string is fine),
`response.function_call_arguments.done`, then `response.output_item.done`.
Use consistent item IDs, output indexes and contiguous sequence numbers.
Do not manufacture a text item for a call-only turn. The terminal response's
output must equal the buffered representation. A client waits for
`response.completed` before dispatch; incomplete, error or disconnected
streams authorize no calls. Preserve existing keepalives, cancellation and
single-terminal semantics. Granite accumulates complete native calls across
frames. Its private completed event includes `tool_calls` (possibly empty)
when definitions were enabled. A length stop discards proposals; a normal
stop validates the entire batch before Rocky emits any argument events.

## Fixtures and sign-off

- **Measured:** [ollama-granite.jsonl](../run-test/fixtures/qwen4/ollama-granite.jsonl)
  is one capture envelope per line. `case` groups the native request and its
  buffered `response` or ordered native NDJSON `chunk` objects. Nonempty
  thinking is replaced with `[redacted]` before printing; timestamps on frames
  and durations are removed. Provider IDs and token counts are from this run,
  not constants to expect from future generations.
- **Designed, not captured from Rocky:** [target-round-trip.json](../run-test/fixtures/qwen4/target-round-trip.json)
  and [target-tool-stream.sse](../run-test/fixtures/qwen4/target-tool-stream.sse)
  illustrate the thinking-off exchange with synthetic public IDs. For the
  stateless exercise send the first request with `store: false`, then replay
  its output; for stored continuation leave the first request stored. Usage
  details in the public example are fixture values, not a provider breakdown.
- The [fixture tests](../run-test/backend/test_qwen4_contract_fixtures.py)
  verify the recording and SDK shapes offline. They do **not** establish that
  the public route implements the proposed features.
- The [SDK compatibility suite](../run-test/backend/test_openai_sdk_compat.py)
  runs the downloadable student example through Rocky's public routes with an
  in-memory response store and simulated Granite replies, including both
  call-only and mixed text/call proposals. Verify the real bridge separately.
