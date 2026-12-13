# Rocky Backend (Backend Developer Guide)

This README is for developers working in the Flask backend under `rocky-backend`.

## What this project owns

- API endpoints and authorization enforcement.
- Role-based access to users/courses/analytics data.
- Database reads/writes (Mongita for local development, MongoDB for production).
- Seeded fixture ingestion under `seed-data`.

## Prerequisites

- Python 3.11+
- pip

## Environment setup

Windows PowerShell:

```powershell
py -3 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

If activation is blocked:

```powershell
Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser
```

## Environment variables

Copy `.env.example` to `.env`, then set values for your target environment.

Configuration is validated at startup. Boolean values must be exactly `true`
or `false`; ports and hardware limits must be in range; and enabled hardware
telemetry requires an absolute HTTP(S) metrics URL without embedded
credentials. Invalid values fail immediately with the setting name.

Core variables:

- `ROCKY_APP_ENV`: `development` | `testing` | `production`
- `ROCKY_DB_BACKEND`: `mongita` | `mongodb`
- `ROCKY_MONGODB_URI`: required in production
- `ROCKY_DB_NAME`: database name
- `ROCKY_MONGITA_PATH`: local data directory shared with `api-rocky`
- `ROCKY_API_HOST` and `ROCKY_API_PORT`: backend bind settings
- `ROCKY_HIDDEN_API_KEY_SECRET`: private derivation secret used for built-in
  web-chat keys; production requires at least 32 characters
- `ROCKY_INTERNAL_PROXY_SECRET`: private secret shared with the Svelte server;
  production requires at least 32 characters

Security-related toggles:

- `ROCKY_ENABLE_DB_INSPECTOR`: should be `false` in production
- `ROCKY_ENABLE_MICROSOFT_OAUTH`: optional development override, ignored in production/testing

Auth mode behavior:

- development: preview login by default; Microsoft OAuth enabled when `ROCKY_ENABLE_MICROSOFT_OAUTH=true`
- testing: preview login only
- production: Microsoft OAuth only

Production baseline:

- `ROCKY_APP_ENV=production`
- `ROCKY_DB_BACKEND=mongodb`
- `ROCKY_MONGODB_URI` set to valid credentials
- `ROCKY_ENABLE_DB_INSPECTOR=false`
- `ROCKY_HIDDEN_API_KEY_SECRET` set to the same value used by SvelteKit
- `ROCKY_INTERNAL_PROXY_SECRET` set to the same value as the Svelte server

The management API is a server-to-server service for SvelteKit, not a browser
API, so it intentionally does not emit cross-origin CORS headers. Browser code
should use SvelteKit's `/api/backend/...` routes. In development only, a missing
`ROCKY_INTERNAL_PROXY_SECRET` permits identity headers from direct IPv4 or IPv6
loopback peers. Any shared-interface or reverse-proxy setup must configure the
same secret in the backend and SvelteKit environments.

## Run backend

```powershell
python main.py
```

Default URL: `http://127.0.0.1:5001`

Health check: `GET /health`

In production this checks MongoDB access and required backend indexes. Index
definitions live in `rocky_common/indexes.py`; MongoDB startup errors do not
switch storage engines. See the [database release checks](../run-test/backend-baseline.md#phase-8-mongodb-reads-and-readiness).

Microsoft sign-in provisions the hidden chat key and links pending course
memberships. Creating a registered account also links its pending rosters.
Routine `/auth/session-user` calls read current role and activation without
repeating setup. Concurrent first logins update individual student entries
without replacing the rest of the roster. If a conflicting edit persists
after three attempts, retry sign-in. Local preview accounts refresh their
key on first use and after a secret change. In production, have users sign
in again after changing the hidden-key secret.

## Course key access and membership audit recovery

`rocky_common/course_keys.py` is the shared policy used by this backend and
`api-rocky`. Course open/closed state, group pause state, and owner key-slot limits
are read from the course document, not copied into every key. API-key summaries report effective
access; the stored key's `is_active` flag describes manual/account disabling.
Revoked, deleted, expired, manually disabled, and suspended keys remain denied.
Existing `course`/`limit` disable markers are evaluated against current policy,
so this change needs no key migration. Default web-chat and service keys are not
course-scoped. Keep the repository-root `rocky_common` package with both services.

Group creation, settings, deletion, bulk assignments, and student self-joins save their
audit events in the same compare-and-set as the course update. These private
`_pending_audit_events` retain the original actor, timestamp, and unique event
ID until copied to `api_history`. They are never returned in course responses.
Delivery retries on group requests and administrative/course audit reads; no
background worker is required. Duplicate delivery and lost acknowledgements
are safe. Check backend warnings named `audit.course_delivery_pending` if an
audit entry is delayed. After storage recovers, opening Audit Logs retries
delivery for all courses, including after a process restart.

A backlog of 100 events blocks further audited group changes with `503` until
delivery succeeds. Course deletion is blocked while events remain undelivered.
Do not manually clear the pending field: it is the durable audit record during
an audit-storage outage. The normal membership `409` response still means a
concurrent course edit won; reload and retry.

## Group management

Groups remain embedded in their course document. Instructors, assigned teaching
assistants, and admins can manage them while the course is open. Browser clients
use the same paths below under `/api/backend` with their signed-in session.

- `POST /courses/<course_id>/groups`: create a group using `{ "name": "Team A" }`.
- `PATCH /courses/<course_id>/groups/<group_id>`: update any nonempty subset of
  `name`, `self_join_enabled`, `max_members`, `key_limit`, and `is_active` in one
  atomic edit. Names contain 1–120 characters, capacities are positive integers
  or `null`, and key allowances are nonnegative integers within the course cap.
- `DELETE /courses/<course_id>/groups/<group_id>`: delete the group, including
  memberships, without deleting course enrollment or usage/audit history.

Closing joining (`self_join_enabled: false`) leaves shared keys usable. Pausing
(`is_active: false`) denies shared-key access and new self-joins but leaves the
group editable by staff. Missing `is_active` means active for existing groups.
Resuming does not clear manual disable or revocation flags on individual keys.
None of these group controls changes personal keys or normal web-chat access.

New groups use random UUID-based IDs; renaming does not change their identity,
and deleting/recreating a name never revives its old keys. Deletion denies keys
through live policy before best-effort removal of their stored hashes, so a
cleanup failure or an overlapping key-generation request cannot restore access.
Concurrent course changes return `409`, and invalid settings return `400` without
partially changing the group. See `deploy/RELEASE_CHECKLIST.md` before rollout.

## Telemetry analytics

Analytics are calculated from the permanent `telemetry_interactions` records
written by `api-rocky`. The Svelte server proxy supplies the authenticated user
headers together with the private proxy secret, and every analytics endpoint
enforces administrator access in Flask.

Available endpoints:

- `GET /analytics/current`: active requests and lifetime counters.
- `GET /analytics/summary?window=24h`: outcomes, token usage, RPM/TPM,
  latency percentiles, model timing/throughput, and rate-limit incidents.
- `GET /analytics/timeseries?window=24h&bucket=hour`: zero-filled time buckets.
- `GET /analytics/hardware?window=24h&bucket=hour`: bounded Granite hardware
  history aligned with workload, latency, model-load time, and generation speed.
- `GET /analytics/breakdown?window=24h&dimension=user`: grouped metrics for
  `user`, `course`, `key`, `group`, `model`, `source`, or `outcome`.
- `GET /analytics/requests?window=24h&limit=50`: filtered recent-request index.
- `GET /analytics/requests/<request_id>`: the complete stored request record,
  including the recorded prompt and response text.
- `PATCH /analytics/requests/<request_id>/review`: update an administrative
  review and append its change history.
- `GET /analytics/export?format=json&window=24h`: download up to 10,000
  filtered request records, including the stored prompt and response.
- `GET /audit/export?format=csv&date_from=2026-08-01`: download filtered
  administrative audit events.

Analytics summary, time-series, hardware-workload, breakdown, request-list,
and export routes share the `user_id`, `course_id`, `key_id`, `model`,
`operation`, `outcome`, `source`, `error_type`, `flagged`, and `review_status`
filters. Rate-limit enforcement records use `rate_limit_exceeded`; limiter
storage or identity failures remain separate and are reported as unavailable.
Review status is one of `unreviewed`, `in_review`, or `resolved`. A review
update accepts `flagged`, `flag_reasons`, `status`, and `notes`; flagged
requests require at least one reason. Supported reasons are
`academic_integrity`, `harmful_content`, `security_abuse`, `policy_violation`,
`system_quality`, and `other`, and notes are limited to 4,000 characters.

Each update records the administrator and timestamp, appends the previous and
new values to the telemetry record's `review_history`, and writes a metadata-only
`telemetry-review` audit event. The audit event records the review transition
but does not make another copy of the stored prompt or response.

Review updates use a version number. If another administrator saves the same
review first, the stale update receives `409 Conflict` and must be reloaded
instead of silently overwriting the newer review.

The current snapshot counts registered users directly (including inactive
accounts, excluding pending approvals) and reads open interactions without
requiring a scheduled projection refresh. An open request becomes unresolved
after 375 seconds by default: the larger of the Granite client timeout and
queue wait + Ollama timeout + 15 seconds, rounded up, plus 60 seconds.
`ROCKY_TELEMETRY_UNRESOLVED_AFTER_SECONDS` may override this with an integer
above the full request budget. Share custom timeouts across the backend and API.
Usage, request lists, details and exports all apply this cutoff. Filter by
`outcome=unresolved` to inspect stale open requests. The classification
does not rewrite their audit records or count them as terminal failures.

Queue declines count as API traffic, not inference attempts. API latency
includes queue wait; generation latency subtracts reported wait. Provider
timings are separate. These rules also apply to older tagged queue failures.

Aggregate and request-list queries exclude prompt and response content.
MongoDB limits recent results directly for exact filters. Text and alias
matches may still require checking candidates to return the correct total.
Analytics exports check metadata first and load content only for selected IDs.
Audit exports resolve account names in batches. Both export types have
a record budget of 32 MiB of UTF-8 JSON before download formatting, for
both CSV and JSON. Narrow the window or filters after a 413. Both analytics
and audit exports stop after the first match above their row limit, and
return 503 without a download if recording the export audit event fails.

Valid prompt, instruction, and model-response text is retained verbatim. API
keys, authorization headers, cookies, internal service tokens, and stored key
hashes remain excluded because they are authentication material rather than
conversation content.

Supported windows are `15m`, `1h`, `6h`, `24h`, `7d`, and `30d`. Time-series
buckets are `minute`, `hour`, and `day`; combinations producing more than 1,000
rows are rejected. Breakdown results are capped at 100 rows and request indexes
at 200 rows.

Exports are administrator-only, generated directly in memory, and never left
as files on the server. JSON preserves stored content exactly. CSV protects
spreadsheet programs from formula execution by prefixing cells beginning with
`=`, `+`, `-`, or `@`; this changes only the downloaded CSV representation.
Every successful export appends a metadata-only audit event.

### Hardware sampler

Hardware history uses one small standalone pull sampler rather than a scheduler
inside each Gunicorn worker. Enable it with the `ROCKY_HARDWARE_*` variables in
`.env.example`, then run:

```sh
python sample_hardware.py
```

`run-dev.py --mode both` starts it automatically when enabled. Production uses
`rocky-hardware-sampler.service`. Snapshots expire independently after 90 days
by default; permanent request records are unaffected. The configured metrics
URL must point to the endpoint running on Granite if Granite is the host being
measured. Production requires a shared metrics token.

## Seed data and seeding flow

Seed fixtures are backend-owned in `seed-data`:

- `seed-data/account/users.json`
- `seed-data/courses/courses.json`
- `seed-data/api_history.json`

Seeding code lives in:

- `seed-data/seed_data.py` (shared seeding logic)
- `seed_from_backend.py` (shared seeding script entrypoint)

Run seeding:

```powershell
python seed_from_backend.py
```

## Tests

From repository root:

macOS/Linux:

```sh
PYTHONPATH=rocky-backend python -m unittest discover -s run-test/backend -p "test_*.py" -v
```

Windows PowerShell:

```powershell
$env:PYTHONPATH = "rocky-backend"
python -m unittest discover -s run-test/backend -p "test_*.py" -v
```

## Development guardrails

- Keep authorization checks in backend routes, not only frontend.
- Treat frontend-provided role/email headers as session-context data from trusted proxy routes.
- Add validation in `backend/validation.py` for any new mutable endpoint payloads.
- Keep private data access in backend code paths only.
