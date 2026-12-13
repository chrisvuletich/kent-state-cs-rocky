# Rocky backend baseline and release checklist

Reference: development at e95d308. This describes source defaults and the intended
rebuilt topology, not a live configuration check. Keep the public contract stable
unless a phase explicitly documents an incompatible change.

## What must continue to work

- Website: the trusted proxy forwards the Microsoft identity to the management
  backend. Keep preview login local. Registered users own settings and a hidden
  personal key. Administrators can teach, assign staff and manage courses.
  Instructors and TAs manage their rosters/groups subject to the authorization
  matrix; students see their own enrollments and can join enabled groups.
  Closed courses reject edits. Compare-and-set write conflicts return 409.
- Direct API: Bearer key, GET /v1/models and POST /v1/responses. Example body:
  `{"model":"qwen4-35b-a3b","input":"Say hello","stream":false}`.
  Preserve response ID, model, output items, status and usage. Preserve
  owner-scoped previous_response_id branching; store:false does not turn off
  institutional logging. Authenticated malformed JSON consumes rate allowance.
  Preserve x-request-id, rate headers, and {error:{message,type,param,code}}.
  Test 400 invalid inputs, 401 credentials, 404 unknown context, 413 body size,
  429 rate, 502 provider error, 503 busy/logging failure and 504 timeout.
- SSE text: response.created → in_progress → output_item.added → content_part.added
  → output_text.delta(s) → output_text.done → content_part.done → output_item.done
  → completed or incomplete (response. prefix throughout). Keepalive comments
  carry no content. After commitment send an error event on failure. For function
  items use function_call_arguments.delta/done, not text content events. Clients
  execute calls and submit matching outputs. No image/tool mixture.
- Rocky hosts the management backend, public API, standalone MongoDB and one
  queue-owning bridge worker. Granite runs Ollama. Default FIFO: one active,
  12 waiting, 64 MiB waiting payloads, 120 s queue wait, 10 s heartbeat,
  150 s provider timeout, 315 s API-to-bridge timeout. Test cancellation and
  capacity reclamation. The provider budget is a total deadline, separate
  from queue wait and downstream response delivery.
- Qwen tag qwen4:35b-a3b-q4_K_M: none disables thinking, low maps to low,
  medium (default) and high map to high, xhigh maps to xhigh. Thinking shares
  the output budget; do not interpret placeholder reasoning counts as measurements.
  Default ceilings: 8,192 text / 12,288 image output, 65,536 context. Length
  exhaustion yields incomplete, not a provider failure.
- MongoDB: users.id and email, whitelist_users, courses.id with embedded members
  and groups, api_keys by numeric course ID/owner type/owner ID/slot,
  key_id for history, hash for authentication. Rotation returns plaintext once.
  Course/account/limit changes affect authorization; manual disable and permanent
  revocation are distinct. Preserve api_history including pending course audit
  events, conversations/messages and stored responses. Telemetry interactions
  use request ID as _id and transition received → terminal; delivery status is
  separate. Preserve telemetry_current counters and telemetry_hardware samples
  under their existing retention policy. Rate windows are transient.

## Test gates

Run in a clean checkout without deployment env files or inherited production
settings. Use the project virtual environment. From the root:

```sh
PYTHONPATH=rocky-backend python -B -m unittest discover -s run-test/backend -q
(cd granite-llm-server && python -B -m unittest discover -s tests -q)
PYTHONPATH=rocky-backend python -B -m unittest discover -s run-test/integration/mongodb -v
```

The first two suites are the fast gate. The third is optional for routine edits
but **required before release**. Run on a trusted single-user machine or isolated
CI runner with mongod, mongodump and mongorestore on PATH and loopback allowed.
No running server, test URI, application secrets or data are required. It starts
a temporary local process, checks its PID before writes, uses randomized names,
pipes a synthetic archive to a separate restore namespace and stops the process.
It does not test production access control, network configuration or backups.
Missing tools fail the gate. CI runs this suite in a MongoDB container and
the loopback transport tests in the Granite job. Neither requires live credentials.

Existing queue tests cover FIFO, count/byte limits, timeouts and cancellation.
Use real query plans and classroom load measurements for tuning; these
fixtures are not benchmarks.

## Phase 9: Analytics and exports

- Verify registered accounts without a projection refresh, and open requests
  on either side of the shared unresolved cutoff. Test custom timeouts and
  invalid overrides. Neither check requires a live model.
- Count queue failures in API outcomes but exclude them from inference
  dispatches and generation latency. An admitted timeout or an interrupted
  stream after a confirmed start still counts. Check unresolved requests
  in usage, summaries, lists, details and exports, not only the snapshot.
- Check oversized exports, case-insensitive filters, the content budget and
  audit-write failures. The MongoDB suite checks the open-request query plan,
  a metadata-only limit-plus-one read, selected-ID content lookup, limited
  recent results with exact totals and batched audit enrichment.

## Phase 8: MongoDB reads and readiness

- Deploy `rocky_common/indexes.py` with both services. Run the candidate
  `manage.py check-data` before and after upgrade. Startup adds indexes on
  `whitelist_users.id`, `telemetry_interactions.actor.email`, and
  `messages(conversation_id, user_id, status, created_at, _id)`. Also expect
  two audit history indexes (time and event type/time) and four partial
  pending-delivery indexes on courses, users, whitelist and keys. Allow time
  for index creation; never drop the chronological transcript index. No
  account backfill or environment change is required.
- Verify backend `/health` and API `/ready` in production. They probe MongoDB
  on every check and reuse successful index inspections for up to 30 seconds
  per worker. Missing or incompatible required indexes fail the relevant
  probe. Use `check-data` to inspect the full installation without the cache.
- The disposable MongoDB suite uses execution plans for sessions, repeat
  login, course listing, roster imports, telemetry and recent messages.
  Check for unbounded reads and blocking sorts, not exact index names.
  The course gate expects one account read plus a candidate course query,
  key batch and account batch. Full history display and export still return
  all owned messages; only generation uses the bounded context query.
- The synchronized login test starts eight students from the same roster
  snapshot. All eight should see their course immediately and retain their
  issued handouts. Persistent conflicts require a retry, not silent success.

## Phase 7: classroom queue fairness

- Deploy the API and bridge together with identical
  `ROCKY_GRANITE_QUEUE_MAX_PER_OWNER` values (default 2; 0 disables the cap).
  Drain old workers first. Production generation requires the new private owner
  header; verify `queue.max_per_owner` and `queue_configuration_matches` on
  the API's `/ready`. No database migration or Ollama changes are needed.
- Check concurrent requests from the same owner and FIFO across owners.
  The local tests cover both transports, cancellation, expiry, promotion,
  global bounds and safe rejection telemetry. Repeat the opt-in six-client
  deployment check with six different test owners, not six keys for one user.
  With the default cap, optionally run `--include-owner-limit` to verify an
  owner-specific rejection followed by successful recovery.

## Phase 6: provider completion, deadlines and cancellation

- Update the bridge environment with `granite-llm-server/requirements.txt`
  (or the combined `deploy/api-only/rocky-chat-api.txt`) before restart.
  HTTPX is required. Verify the direct route from the bridge to Ollama.
- From the root, run `python -B run-test/integration/test_ollama_transport.py -v`
  with loopback enabled. It uses an ephemeral local HTTP server, synthetic
  prompts and no installed model. Verify a clean run without asyncio errors.
- Check that the first keepalive precedes provider headers. Timeouts should
  release capacity, produce HTTP 504 for buffered calls or a terminal error
  after stream commitment, and never report a false completion. In live
  smoke tests time long reasoning/image requests against the 150 s default.
  Use a deployment-test key, wait for an idle queue, and compare buffered and
  streamed runs with representative text and image prompts. Check terminal
  status, token counts, generation duration and queue wait separately. A
  timeout is not token exhaustion. Do not raise the deadline without checking
  the downstream timeout ladder and impact on students waiting in the queue.

## Phase 5: website turns and continuation budgets

- Drain old chat API workers before switching versions: they do not honor
  conversation claims. No backfill or new environment settings are required.
  Startup adds the messages index on `conversation_id, user_id, created_at, _id`
  (all ascending). Check it with the existing preflight after startup. The
  previous index is not removed automatically.
- Verify one winner when two workers post to the same owned conversation,
  release on failure/disconnect, and successful retry after the first turn.
  The MongoDB gate exercises contention and checks the bounded history query.
- Test both stored API and website follow-ups. The larger output limit applies
  only while the model input still contains an image. Check that history
  trimming preserves whole exchanges and does not alter the exported transcript.

## Phase 4: public API error handling

- Both public endpoints share authentication, attribution and rate limiting.
  Preserve 401 for a bad key and 404 for an absent or foreign continuation.
  Test 503 for unavailable key/policy or response storage, and a terminal
  stream error if context persistence fails after headers are sent.
- Confirm malformed requests never reach inference, public JSON errors have
  request IDs, and received records transition to terminal exactly once when
  storage is writable. Incomplete generation can still have completed delivery.
  See [the API contract](../api-rocky/README.md#request-errors) for details.
- No data migration or new configuration. The MongoDB gate checks real terminal
  records and active counters for malformed requests and missing context.

## Phases 1–3: behavior and rollout

- Key slots are identified by course, owner type, owner ID and slot number.
  A label is not an ID. Deleting and regenerating the same slot does not bypass
  cooldown. Rotation keeps the public key ID for reporting, but starts a fresh
  direct-API conversation scope. Existing credentials keep their old scope
  until rotation. Website conversations remain user-scoped.
- Legacy keys identified only by course code no longer authenticate. Review
  `legacy_course_keys` before cutover and reissue affected keys against verified
  numeric course IDs; never infer identity from a potentially reused code.
- Pending rotations cannot authenticate. If policy changes before finalization,
  retry issuance once permitted. No previous secret is restored. A lost HTTP
  response after finalization is still subject to the normal cooldown.
- Account suspension invalidates personal course keys even if cleanup fails.
  Reactivation restores the website default, not course keys. Explicitly
  re-enable or rotate individual course keys. Readmitting an external account
  applies its newly approved role but preserves independent suspensions.
- Student and group slots cannot exceed the course handout limit, including
  zero. Removing a member invalidates that enrollment and affected group keys
  in the roster write. Re-enrollment does not restore old access. Old documents
  without a revision start at zero. Regenerate affected shared keys and
  redistribute them to remaining members. Pausing a group is reversible.
- Management API: DELETE /courses/{id}/api-key requires ownerType, ownerId
  (or groupId for a group) and slotIndex. DELETE /courses/{id}/api-keys is
  admin-only and requires exactly `{"confirm":"DELETE ALL KEYS"}`. Bulk operations
  commit one item at a time; on interruption inspect current state before retrying.
- Logins link pending email owners to registered IDs without rotating credentials.
  A concurrent edit can defer linking until the next sign-in. Investigate conflicting
  identifiers instead of merging accounts. Course IDs are reserved before insertion;
  gaps are expected. Explicit IDs must exceed the high-water mark. Preserve the
  counters collection in backups and restores.
- Before release complete the backup gate below. Run the candidate check-data
  before starting writers. Resolve duplicate IDs, noncanonical or duplicate
  emails, and ambiguous owner slots manually. Missing new indexes are expected
  before upgrade. MongoDB startup must create the required unique indexes.
  With traffic drained, upgrade the shared policy and public API before enabling
  backend and CLI writes. Do not mix old authorization readers with new writers.
  Rerun check-data and test sign-in, generation, removal and rotation before
  reopening access.

### Recovering audit delivery

Course, account, whitelist and course-key management writes stage audit events
on the changed document. If history delivery fails, the mutation can still
succeed. Audit reads and subsequent writes retry delivery; an undeliverable
backlog of 100 events blocks further audited changes on that document.

```sh
python manage.py check-audit --env-file /etc/rocky/backend.env
python manage.py repair-audit --env-file /etc/rocky/backend.env
# Only after verifying the database and resolving any storage errors:
python manage.py repair-audit --env-file /etc/rocky/backend.env --apply
```

Both inspection commands are read-only without --apply. Exit 0 means no pending
events, 1 means events remain, and 2 means the inspection failed. Replay copies
existing events by ID and verifies duplicates before clearing the source batch.
It never reruns the original mutations, recreates missing history or purges data.
Investigate persistent conflicts. Interrupted deletes can leave inactive records
or unreachable keys for separate operator review even after delivery succeeds.

## Read-only preflight and backup gate

From a trusted checkout with a protected backend environment file and read access:

```sh
python manage.py database-counts --env-file /etc/rocky/backend.env
python manage.py check-data --env-file /etc/rocky/backend.env
```

Both accept --database NAME for a separate restored database. Counts also work
on an existing local Mongita store. check-data requires MongoDB and permission
to list collections and indexes. It reads account/course/key metadata and counts
stale work; run off-peak. No repairs or index creation. Exit 0 means no findings,
1 means investigate counts, 2 means incomplete inspection or configuration error.
An empty or missing database is not a successful verification. A missing
counter is expected on first upgrade; the first course reservation initializes it.
A stale counter after restore is a discrepancy to investigate, even though
the allocator also checks the highest surviving ID before each reservation.
Review duplicate enrollments, historical slot conflicts and unfinished rotations
separately from live keys. A historical conflict never authorizes an old key.

Duplicates count extra records, not affected individuals. Email aliases resolve
to registered IDs for logical slots; never merge automatically. Missing references
and unlinked aliases are review items, not proof of unauthorized access. Deleted
and revoked keys are excluded from live slot checks. The handout warning counts
non-staff keys that would otherwise be usable without the course handout cap. Pending website messages and
received telemetry older than ten minutes are review candidates, not proof of a
crash. Index checks cover current ordered fields, uniqueness, partial filters,
TTL and hidden/sparse flags, not proposed future constraints. No output includes
student records, credentials, messages or images. A clean report cannot prove
there are no historical ID collisions or missing audit events.

**Production gate still requires operator sign-off** before any data migration:

1. Confirm destination, encryption, access, retention and restore permissions
   with Kent IT. Record the release and maintenance window, not credentials.
2. Drain requests and pause all writers (including background jobs) for a
   consistent standalone MongoDB snapshot. Record counts and preflight findings.
3. Follow the [backup runbook](../deploy/README.md) with verified paths for the
   rebuilt host. Check the archive checksum and copy to approved off-host storage.
4. Restore to an empty isolated namespace, never over the source. Compare every
   durable collection count (database name differs), rerun check-data and verify
   representative relationships and audit continuity. Account for any TTL expiry.
5. Record archive ID, checksum verification, restore time, discrepancies and
   reviewer. Stop on unexplained differences or unresolved identity conflicts.
   A synthetic restore, dry run or on-host archive alone does not clear this gate.
