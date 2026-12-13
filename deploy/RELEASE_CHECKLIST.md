# Rocky release checklist

Use this checklist for a candidate that has already been reviewed and is ready
for the Rocky and Granite hosts. It keeps the normal path short while preserving
the checks needed for a safe streaming or image-input rollout.

## Function calling and reasoning

Keep the model tag unchanged and schedule a coordinated maintenance window.
The old Rocky API compares the entire generation policy for equality, so its
`/ready` is expected to return 503 **between** these two upgrades.

1. Record both previous revisions. Deploy the shared code and bridge on Granite
   first. Check **Granite's authenticated `/ready` directly** for HTTP 200,
   the expected model, and the new generation capabilities. If Granite fails,
   stop and restore its previous revision; do not upgrade Rocky.
2. Upgrade Rocky immediately after Granite passes. Require **both** readiness
   endpoints to return 200 and run the doctor before the checks below. A
   continued mismatch is not the expected transition: keep traffic out and
   correct it or restore the previously working pair.
3. Verify discovery with a regular key. For Qwen, `/v1/models` shares one
   in-flight probe per Rocky worker and reuses success for up to five seconds;
   failures are not cached. Use `/ready`, which always probes directly, for
   restart and rollback decisions. Only reopen traffic after live sign-off.

From the candidate checkout with the test dependencies installed and a regular
deployment-test key in `ROCKY_API_KEY`, run the actual student example:

```sh
python rocky-interface/static/examples/room_lookup.py
python rocky-interface/static/examples/room_lookup.py --stream --stateless
```

These target the public Rocky URL by default. Each run must print a fresh
`MAPLE-…` code after two generations. Record the revision and which checks
passed, never the key. In a signed-in website session also send an ordinary
text prompt, ask a follow-up that relies on its answer, then attach a small
local image and ask about a visible detail. Confirm each turn finishes with a
visible answer. No tool picker or API key should be necessary for website chat.
Do not sign off using mocked SDK tests or a direct Ollama request alone.

## 1. Verify the candidate locally

From an activated project environment at the candidate revision:

```sh
python run-test/test_all.py
```

Do not use `--skip-browser` for the final candidate. Record the revision being
deployed and keep the successful test output with the release notes.

## 2. Check configuration before changing services

- Keep `ROCKY_ENABLE_STREAMING` and `ROCKY_ENABLE_IMAGE_INPUT` set to `false`
  while initially copying a new release.
- Keep the public model identifier aligned across Rocky, Granite, and the web
  frontend.
- Before enabling image input, configure the same image count, byte, and pixel
  limits in Rocky and Granite, set `BODY_SIZE_LIMIT=10M` in the frontend
  environment, and use the documented larger request ceilings.
- Back up MongoDB before any release that includes a data migration.

Run the non-network configuration checks on the Rocky host:

```sh
python manage.py doctor \
  --skip-network \
  --deployment-files \
  --deployment-host rocky \
  --env-file /etc/rocky/backend.env \
  --env-file /etc/rocky/frontend.env
```

On Granite, load `/etc/rocky/granite.env` and run the installed-unit check:

```sh
python manage.py doctor \
  --deployment-files-only \
  --deployment-host granite \
  --env-file /etc/rocky/granite.env
```

## 3. Restart in dependency order

1. Restart Granite and wait for its authenticated `/ready` check to pass.
2. Restart the Rocky chat API and verify `/ready`.
3. Restart the backend and web frontend.
4. Run the full doctor without `--skip-network`.

For the course-key policy update, include the repository-root `rocky_common`
package and restart the chat API **before** the management backend, as above.
Do not leave an older chat API running with the newer backend: the backend no
longer copies course status/limits into every key record. No forward database
migration or extra worker is required. A rollback to the old key evaluator
requires reconciling stored key flags against current course policy before
serving API traffic; merely rolling back both binaries is not sufficient.
Likewise, drain any `_pending_audit_events` through the current Audit Logs
endpoint before reverting to a version without audit recovery.

Group pause/resume also uses the shared live course policy: restart the chat API
with the version that understands `groups[].is_active` **before** exposing the
new group controls. Existing groups default to active; no migration is needed.
Do not roll back to a version that ignores group pause while paused groups
exist, unless their shared keys have first been explicitly disabled/revoked.
Group deletion retains usage/audit records and permanently invalidates keys by
removing their owner; new groups use unique IDs rather than recycling name-based
IDs. Restart the frontend too for the unified Groups tab.

For streaming, enable Granite first, then Rocky, then the frontend. For image
input, enable Granite first and Rocky second. Run the full doctor after the
flags are aligned; it fails when rollout state or image limits differ.

For the token-limit response fix, deploy the bridge, chat API, and frontend as
one coordinated release (bridge first, API second, frontend last). An old bridge
still turns empty token-limited output into 502; an old frontend cannot interpret
`response.incomplete`. No database migration or new service is needed. Verify
both buffered and streaming requests with an intentionally small allowance:
expect HTTP 200 / `response.incomplete` with reason `max_output_tokens` if the
limit is reached, and retained usage/partial output rather than a gateway error.
The normal generation smoke checks omit an explicit budget, using the advertised
default so that thinking models are not inadvertently capped at 32 tokens. They
still require a finished answer and report token exhaustion distinctly.

## 4. Verify the deployed public surface

Use a dedicated instructor or deployment-test key. The command tests buffered
generation plus every optional inference path advertised by the selected
model:

```sh
export ROCKY_BASE_URL=https://rocky.cs.kent.edu
export ROCKY_EXPECTED_MODEL=qwen4-35b-a3b
printf 'Rocky deployment test API key: '
IFS= read -r -s ROCKY_API_KEY
printf '\n'
export ROCKY_API_KEY
python run-test/integration/deployment_smoke.py \
  --timeout 390 \
  --include-advertised
```

Every inference request, including the embedded one-pixel image, is retained in
institutional audit telemetry. Run this once per deployment rather than as a
frequent health poll.

Verify the API and bridge are on the same release and agree on the queue
owner limit. Use six different test owners for the six-client acceptance
burst: the existing test key plus five more with one request available each.

```sh
export ROCKY_LIVE_DB_NAME=rocky_db
printf 'Five additional deployment-test keys, space-separated: '
IFS= read -r -s ROCKY_QUEUE_EXTRA_KEYS
printf '\n'
export ROCKY_QUEUE_EXTRA_KEYS
printf 'Production MongoDB URI: '
IFS= read -r -s ROCKY_LIVE_MONGODB_URI
printf '\n'
export ROCKY_LIVE_MONGODB_URI ROCKY_LIVE_DB_NAME
python run-test/integration/deployment_smoke.py \
  --timeout 390 \
  --include-queue-burst
unset ROCKY_QUEUE_EXTRA_KEYS
```

Require `PASS` for both queue-burst results. The first result now correlates all
six request IDs with permanent telemetry and requires six distinct owners
and at least five queued requests. With the default cap of two and an idle
queue, optionally verify owner rejection and recovery with four more requests
on the primary test key (see [smoke instructions](../run-test/README.md)):

```sh
python run-test/integration/deployment_smoke.py --timeout 390 --include-owner-limit
```

Run the opt-in live telemetry check once from the deployed revision with a
dedicated test key and production database access. It verifies that an exact
correlated request retains the safe queue schema and updates aggregate counters;
see `run-test/README.md` for its required environment values.

```sh
export ROCKY_LIVE_API_URL="$ROCKY_BASE_URL"
export ROCKY_LIVE_API_KEY="$ROCKY_API_KEY"
ROCKY_RUN_LIVE_TELEMETRY_SMOKE=1 \
ROCKY_LIVE_TIMEOUT_SECONDS=390 \
  python run-test/integration/live_telemetry_smoke.py
```

```sh
unset ROCKY_API_KEY ROCKY_LIVE_API_KEY ROCKY_LIVE_API_URL \
  ROCKY_LIVE_MONGODB_URI ROCKY_LIVE_DB_NAME
```

Finally, verify the built-in chat in a student account:

- Text appears incrementally when streaming is advertised.
- Stop leaves the conversation recoverable from durable history.
- A local JPEG, PNG, or WebP can be attached and remains visible after reopening
  the conversation.
- Buffered text chat remains usable when streaming is disabled.

## 5. Roll back safely

If the public verification fails, stop enabling features and retain the doctor
and smoke output for diagnosis. Disable streaming in the frontend first, then
Rocky, then Granite. Disable image input in Rocky first and Granite second.
After image rollback, restore Rocky's smaller request-body ceiling. Restart the
affected services and rerun the doctor plus the default non-generating smoke
test.

Record the candidate and deployed revisions, doctor result, advertised-feature
smoke result, queue-burst result and request IDs, live telemetry result, whether
each optional feature remained enabled, and whether rollback was needed. Never
copy an API key, database URI, prompt, or response into release notes or logs.
