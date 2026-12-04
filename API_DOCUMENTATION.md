# HeatShield – API Documentation

## Overview

The HeatShield API provides endpoints for managing support
requests and retrieving information about cooling centres
and bookings.

The API uses JSON for data exchange.

Base URL: http://127.0.0.1:5000

## OpenAPI / Swagger

Machine-readable API documentation is published as OpenAPI 3:

| URL | Purpose |
|-----|---------|
| `/api/docs/` | Interactive Swagger UI |
| `/api/openapi.json` | OpenAPI document (JSON) |
| `/api/openapi.yaml` | OpenAPI document (YAML) |

The source file is `openapi.yaml` at the repository root. It covers health,
support requests, cooling centres and bookings (including Bearer auth).
The OpenAPI `servers` entry uses a relative URL (`/`) so Swagger UI works on
whatever host/port Flask is using (for example 5000 or 5001).

Run the thorough API suite with:

```bash
python -m pytest tests/test_api_thorough.py -v
```

## 1. Health Check

Endpoint: GET /api/health

Purpose:
Check whether the Flask API is responding.

Successful response (200 OK):

```json
{
  "status": "ok"
}
```

## 2. List and Filter Support Requests

Endpoint: GET /api/requests

Authentication:
Requires staff Bearer authentication (`Authorization: Bearer <token>`).

Purpose:
Retrieve support requests, optionally filtered by
category, status, priority, area or free-text query.

Supported query parameters:

| Parameter | Description | Example |
|-----------|-------------|---------|
| category | Support request category | welfare |
| status | Current request status | new |
| priority | Request priority | high |
| area | Geographical area | Bolton |
| q | Free-text search (description substring or exact request id) | water |

Example:

GET /api/requests?category=welfare&priority=high&area=Bolton&q=water

Successful response (200 OK):

[
  {
    "id": 1,
    "description": "Water assistance needed",
    "category": "welfare",
    "area": "Bolton",
    "priority": "high",
    "status": "new"
  }
]

When no records match, the API returns an empty JSON list.

Area filtering is case-insensitive.

## 3. Create a Support Request

Endpoint: POST /api/requests

Required JSON fields:
- description
- category
- area
- captcha_token (from `GET /api/captcha`)
- captcha_answer (solution to the challenge question)

Optional fields:
- priority (default: medium)

Status is always set to `new` on create. Clients cannot supply `status`
(staff update status later with `PATCH /api/requests/{id}`).

CAPTCHA:
1. Call `GET /api/captcha` to receive `{ captcha_token, question, expires_in }`.
2. Include `captcha_token` and `captcha_answer` on `POST /api/requests`.
3. Tokens are single-use (persisted nonce claim), expire after about 10 minutes,
   and expired claims are purged from storage.
4. Failed or missing captcha responses return HTTP 400 with a JSON `error`.
5. Challenge minting is rate-limited per client IP (HTTP 429 when exceeded).

Limitation: the challenge is simple arithmetic and can be solved by
automation. It is a lightweight bot friction control, not a full anti-abuse
system. Production deployments should set a strong
`HEATSHIELD_CAPTCHA_SECRET` and may add a stronger CAPTCHA provider later.

Configuration:
- `HEATSHIELD_CAPTCHA_SECRET` — required outside development/test.
- Development/test may use a process-local ephemeral secret (no shared
  predictable default string).
- In automated tests (`TESTING=true`), captcha fields may be omitted unless
  `CAPTCHA_REQUIRED` / `HEATSHIELD_CAPTCHA_REQUIRED` forces enforcement.

Optional US11 field `requester_name` remains compatible with CAPTCHA-protected
public create.

OpenAPI/Swagger (`openapi.yaml`, `/api/docs/`) documents `GET /api/captcha`
and the required `captcha_token` / `captcha_answer` fields on
`POST /api/requests`.

Example request:

{
  "description": "Water assistance needed",
  "category": "welfare",
  "area": "Bolton",
  "priority": "high",
  "captcha_token": "<token from /api/captcha>",
  "captcha_answer": 7
}

Successful response:
201 Created – Returns the newly created support request.

Invalid request:
400 Bad Request – Returns a JSON error message.

## 4. Retrieve a Support Request

Endpoint: GET /api/requests/{id}

Authentication:
Requires staff Bearer authentication (`Authorization: Bearer <token>`).

200 OK – Returns the matching support request.

404 Not Found – Request does not exist.

## 5. Update a Support Request

Endpoint: PATCH /api/requests/{id}

Purpose:
Update one or more fields of an existing request.

Example JSON body:

{
  "priority": "high",
  "status": "in progress"
}

200 OK – Returns the updated support request.

400 Bad Request – Invalid update information.

404 Not Found – Request does not exist.

## 6. Delete a Support Request

Endpoint: DELETE /api/requests/{id}

204 No Content – Request deleted successfully.

404 Not Found – Request does not exist.

## 7. Cooling Centre Endpoints

### 7.1 Create a Cooling Centre

Endpoint: POST /api/centres

Required fields:
- name: Name of the cooling centre.
- area: Geographical location.
- capacity: Positive integer representing total capacity.

Optional fields:
- opening_hours: Opening hours (defaults to an empty string).
- status: Centre status (defaults to open).

Successful response:
201 Created – Returns the newly created cooling centre.

Invalid request:
400 Bad Request – Returns a JSON error message.

### 7.2 Retrieve All Cooling Centres

Endpoint: GET /api/centres

Authentication:
Requires staff Bearer authentication (`Authorization: Bearer <token>`).

Successful response:
200 OK – Returns a JSON list of cooling centres.

An empty list is returned when no centres exist.

### 7.3 Retrieve a Cooling Centre by ID

Endpoint: GET /api/centres/{id}

Authentication:
Requires staff Bearer authentication (`Authorization: Bearer <token>`).

Successful response:
200 OK – Returns the requested cooling centre.

Not found:
404 Not Found – Returns a JSON error message.

## 8. Booking Endpoints

POST /api/bookings
Create a booking (201 Created). Requires staff Bearer authentication.

GET /api/bookings/{id}
Retrieve a booking (200 OK or 404 Not Found). Requires staff Bearer authentication.

Booking requests include:
- request_id
- centre_id
- booking_date
- booking_time
- spaces_required

Create responses also include `mode`:
- `normal` when the LLM adapter is live and currently available
- `manual` otherwise (mock/not configured, unavailable, or status check failed)

Bookings are always staff-managed and do not call the LLM. `mode` is an
adapter-status hint for dashboards and tooling (US10).

The API returns 409 Conflict when the centre is closed
or insufficient spaces are available.

## 9. Validation and Filtering Rules

### Supported Values

Category:
- welfare
- cooling
- practical-assistance
- medical

Priority:
- low
- medium
- high
- critical

Status:
- new
- in progress
- completed

### Field Constraints

- Description: required, maximum 500 characters.
- Area: required, maximum 80 characters.
- Category: required and must use a supported value.
- Priority: optional when creating a request;
  defaults to medium.
- Status: optional when creating a request;
  defaults to new.

### Filtering Behaviour

- Multiple filters are combined using AND logic.
- Area filtering is case-insensitive.
- Category, status and priority matching is
  case-sensitive.
- Free-text ``q`` matches case-insensitively against
  the request description (substring) or the exact
  request id. Descriptions are decrypted before
  matching when encryption at rest is enabled.
- Results are ordered by request ID.
- Searches with no matches return 200 OK and [].
- Unrecognised query parameters are ignored.
- Unsupported filter values currently return
  an empty list rather than a validation error.
- Empty filter values are ignored.

### Health-Check Limitations

GET /api/health returns:

{
  "status": "ok"
}

This confirms that the Flask application responds.

It does not verify database connectivity,
database integrity or external service availability.

## 10. LLM Adapter (US13 – Sprint 1 attempt)

Configurable adapter for mock or OpenAI-compatible providers.
Credentials are read from environment variables and are never
returned in API responses.

**Privacy:** Only fictional Heat Shield case text may be sent to an
external LLM. Do not submit real personal or confidential records.
Live external calls also require `HEATSHIELD_LLM_ALLOW_EXTERNAL=true`.

Environment variables:

| Variable | Purpose | Default |
|----------|---------|---------|
| HEATSHIELD_LLM_PROVIDER | `mock` or `openai` | `mock` |
| HEATSHIELD_LLM_API_KEY | Provider API key (keep secret) | empty |
| HEATSHIELD_LLM_MODEL | Model name for live provider | `gpt-4o-mini` |
| HEATSHIELD_LLM_BASE_URL | OpenAI-compatible base URL | `https://api.openai.com/v1` |
| HEATSHIELD_LLM_ALLOW_EXTERNAL | Must be `true` to enable live provider calls | `false` |

### Status

Endpoint: GET /api/llm/status

Successful response (200 OK):

```json
{
  "provider": "mock",
  "model": "mock",
  "configured": true,
  "mode": "mock",
  "availability": "not_configured",
  "allow_external": false,
  "privacy_note": "Only fictional Heat Shield case text may be sent to external LLM providers. Set HEATSHIELD_LLM_ALLOW_EXTERNAL=true to enable live calls."
}
```

`availability` reflects runtime adapter health after live generate attempts:
- `not_configured` — mock provider or live credentials/allow-external not ready
- `unknown` — live-ready but no successful/failed generate recorded yet
- `available` — last live generate succeeded
- `unavailable` — last live generate failed (staff should use manual workflows)

### Generate

Endpoint: POST /api/llm/generate

Requires staff Bearer authentication (`Authorization: Bearer <token>`).

Required JSON field: `prompt` (non-empty, maximum 2000 characters).

Example:

```json
{ "prompt": "What advice should staff give during a heatwave?" }
```

Successful response (200 OK) returns `provider`, `mode`, `model`,
`simulated`, `is_live` and `text`.

On rate limits, timeouts, provider errors, or when external calls are
disabled, the adapter falls back to mock mode. Fallback responses set
`simulated` to true, include `fallback_reason`, and prefix `text` with
`[SIMULATED / MOCK FALLBACK]` so mock output is never mistaken for a
live model reply.

US20 medical-advice filter: prompts that ask for a diagnosis, prescription,
dosage or personalised treatment are **not** sent to the adapter. The API
returns HTTP **422** with `blocked: true`, a `disclaimer`, `redirects`
(NHS 111 / 999 / NHS website / GP), `request_type` and `reason`. General
heat-health prompts remain allowed. If model output still contains clinical
instructions, `text` is replaced with the disclaimer and `blocked: true`
is set on the 200 response. Blocks are audited as `MEDICAL_ADVICE_BLOCKED`.
Detection is regex/keyword based (not clinical NLP) and may miss heavy
paraphrase; it is a safeguard, not a guarantee.

## 11. AI Triage Draft (US08a)

Endpoint: POST /api/requests/{id}/triage

Requires staff Bearer authentication (`Authorization: Bearer <token>`).

Generates a structured **draft** suggestion for staff review via the
US13 LLM adapter (mock by default):

- `summary`
- `category`
- `priority`
- `rationale`
- `support_option`

The response always sets `draft: true`, `applied: false` and
`status: "pending_review"`. Triage **does not** change the stored
support request. Incomplete or very short descriptions are flagged with
`suggestion.incomplete: true` and do not invent missing personal details.

US20: if the support-request description seeks clinical diagnosis,
prescription or treatment advice, triage returns HTTP **422** with the same
blocked payload shape as `/api/llm/generate` (disclaimer + healthcare
redirects) and does not create a draft. When a draft is generated, every
text field (`summary`, `rationale`, `support_option`) is scanned; unsafe
fields are redacted before persistence (no early exit after the first hit).

`provider`, `mode`, `model`, `simulated` and `is_live` reflect the
adapter call that produced the draft. `generation_path` explains whether
the structured fields came from adapter JSON (`llm_adapter_json`), a
structured fallback after a non-JSON adapter reply
(`llm_adapter_structured_fallback`), or the incomplete-input guard
(`incomplete_guard`).

Example successful response (200 OK):

```json
{
  "request_id": 1,
  "draft_id": 12,
  "draft": true,
  "status": "pending_review",
  "applied": false,
  "request_unchanged": true,
  "bookings_unchanged": true,
  "suggestion": {
    "summary": "Heat Shield case in Bolton: ...",
    "category": "cooling",
    "priority": "high",
    "rationale": "...",
    "support_option": "Offer booking at a nearby cooling centre",
    "incomplete": false,
    "missing_fields": [],
    "draft": true,
    "status": "pending_review",
    "applied": false
  },
  "provider": "mock",
  "mode": "mock",
  "model": "mock",
  "simulated": true,
  "is_live": false,
  "generation_path": "llm_adapter_json",
  "review_note": "Draft only — staff must review before any category, priority, or support action is confirmed."
}
```

### Draft isolation (US08b)

Triage suggestions are stored in a separate `triage_draft` table. Confirmed
support requests and bookings are never updated by generate / reject /
abandon.

| Method | Endpoint | Purpose |
|--------|----------|---------|
| GET | `/api/requests/{id}/triage/drafts` | List drafts for a request |
| GET | `/api/triage-drafts/{draft_id}` | Fetch one draft |
| POST | `/api/triage-drafts/{draft_id}/reject` | Mark draft rejected |
| POST | `/api/triage-drafts/{draft_id}/abandon` | Mark draft abandoned |

All require staff Bearer authentication. Reject/abandon responses include
`request_unchanged`, `bookings_unchanged` and `centres_unchanged` so callers
can verify live records were left alone.

### Staff review and override (US08c)

| Method | Endpoint | Purpose |
|--------|----------|---------|
| PATCH | `/api/triage-drafts/{draft_id}` | Edit a pending draft (no apply) |
| POST | `/api/triage-drafts/{draft_id}/approve` | Apply category/priority to the request |

Approve requires a non-incomplete pending draft. It updates the support
request category/priority, marks the draft `approved` / `applied: true`, and
writes an `AuditLog` row (`triage_approve`) for the staff member. Reject and
abandon also record `decided_by_staff_id` plus audit actions
(`triage_rejected` / `triage_abandoned`). Bookings are never changed by these
endpoints.

## 12. Running Automated Tests

Install dependencies:

python -m pip install -r requirements.txt

Run all automated tests:

python -m pytest tests/ -v

Run US05 tests only:

python -m pytest tests/test_us05.py -v

Run US13 tests only:

python -m pytest tests/test_us13.py -v

Run US08a tests only:

python -m pytest tests/test_us08a.py -v

Run US08b tests only:

python -m pytest tests/test_us08b.py -v

Run US08c tests only:

python -m pytest tests/test_us08c.py -v

## 13. Limitations

This is a local development API.

Only fictional information should be used.
The LLM adapter defaults to mock mode for local demos;
live providers require a secret API key in the environment.

Further validation, integration and security testing
will be required before production deployment.

## 13. US12 historical waiting-time estimates

The request API includes the read-only `first_started_at` field when callers
pass `?include=first_started_at`. The default response schema is unchanged. It is
`null` until an authorised update moves a request from `new` to
`in progress` with no earlier recorded start. The value is an ISO 8601 UTC
timestamp saved in the same transaction as the status and US06 audit record.
Later edits or reopening preserve it. Requests already in progress at rollout,
requests created in progress, and requests completed without a start remain
unobserved unless a later `new` to `in progress` transition is recorded.

`python app.py` and `./start.sh` run the same transactional SQLite upgrade as
`python -m flask --app app init-db`. Prefer starting Flask (or `./start.sh`)
before `seed_data.py` so new columns exist.
against its configured database before starting the new version. The upgrade
adds a nullable column and can be rerun. Existing rows and timestamps remain
intact, with no inferred starts. Back up the SQLite database before rollout.

The staff dashboard reports estimates for areas with requests still marked
`new`. For each area it groups names case-insensitively and calculates
`(first_started_at - created_at).total_seconds() / 60` per observed request.
Legacy creation timestamps without an offset are interpreted as UTC, matching
the original writer. Missing, malformed, reversed or future observations are
excluded. The estimate is the median of at least five valid observations,
shown to at most one decimal place with its sample count. Smaller samples
display **Insufficient data**. The dashboard shows area-level aggregates.

The median describes time to first processing, rather than time to a booking
or completed service. It combines categories and priorities, uses the recorded
area at dashboard read time, and includes all valid retained history. It does
not model current staffing, queue size, or changes in demand. Recent rollout,
reopened legacy requests, and changes in service patterns can affect how
representative the estimate is.

## 14. US11 duplicate detection and review

`POST /api/requests` accepts an optional `requester_name` string of 1–120
characters after trimming, with at least one letter or number and no control
characters. Omission and JSON `null` keep the request eligible
for ordinary intake without generating name-based matches. The public intake
response and staff-authenticated ordinary request reads omit requester names. A potential match requires the same
normalised name, area and category. Normalisation applies Unicode canonical
normalisation, case folding, and whitespace collapsing, preserving punctuation
and literal entity text. A match requires staff review before any merge.

The following endpoints require the existing staff or supervisor Bearer token.
Successful responses containing review data use `Cache-Control: no-store`.

| Method and path | Purpose |
|---|---|
| `GET /api/duplicate-flags` | List pending, currently valid flags with justification, compared submissions, and a review token. |
| `GET /api/duplicate-flags/{id}` | Read a flag and its decision, including the reason and staff ID when recorded. |
| `POST /api/duplicate-flags/{id}/accept` | Accept with `canonical_id` and the comparison's `review_token`. The canonical request retains its operational status and priority. |
| `POST /api/duplicate-flags/{id}/reject` | Keep both requests separate with a required `reason` of 1–500 characters after trimming. |
| `GET /api/requests/{id}/duplicate-history` | Read the active request and original submissions, bookings and triage drafts, from either request ID. |
| `POST /api/requests/{canonical_id}/duplicate-history/bookings/{booking_id}/cancel` | Cancel a specific redundant confirmed booking with a required `reason` of 1–500 characters. |

A stale review, a conflicting decision, or an attempt to change a merged source
returns HTTP 409. The request list excludes merged sources, but an existing
request detail URL can still retrieve the original submission with a staff or
supervisor Bearer token. History rejects a corrupt link to an inactive canonical
record with HTTP 409.
Staff history shows the original data, including conflicting priorities and
statuses. It retains the canonical request fields from before its first merge
even after later edits. Merging keeps each booking and draft attached to its original request
and leaves centre capacity unchanged. Archived triage drafts remain readable.
Explicit cancellation retains the booking and restores its reserved spaces once.
Seeded demo bookings do not count as reservations. The last confirmed reservation
in a merged group is protected by this workflow. Staff decisions and cancellations produce
US06 audit entries. Requests with duplicate review history are protected from
ordinary deletion and supervisor bulk purge.

The standard Flask startup and `python -m flask --app app init-db` apply a
transactional, repeatable SQLite upgrade. It adds nullable request and booking
fields and the duplicate-flag table without backfilling names or changing
existing records. In deployments with `HEATSHIELD_ENCRYPTION_KEY`, names,
pre-merge snapshots and decision reasons use the existing Fernet helpers. Use fictional data in local
development without encryption. The staff dashboard exposes the workflow under
**Review potential duplicates**.

The US11 columns and duplicate-pair table are initialised by the same
transactional SQLite `init-db` upgrade as US08c and US12. Restarting the
initialisation preserves existing requests, bookings and triage records.

Merged original requests remain readable in the staff duplicate and triage
history. Operational writes to a merged original, including new triage
generation, draft editing, approval, rejection and abandonment, return
`409 Conflict`. Staff must use the active canonical request for new work.
A draft or booking change on either submission invalidates the duplicate
merge's review token and requires staff to reload the comparison.

## US21 staff triage review and transparency

The staff request detail links to a protected triage review page. Staff can
generate a recommendation, compare the original with the working assessment,
or write an assessment without making an AI call. Review pages and protected
triage responses use `Cache-Control: no-store`.

`POST /api/requests/{request_id}/triage/assessments` requires a staff or
supervisor Bearer token. Submit `summary`, `category`, `priority`, `rationale`
and `support_option`. It returns a staff-origin pending draft and records
`triage_assessment_created` in the same transaction. It does not change the
request. Use the existing US08c edit, approve, reject and abandon operations to
continue review. Approval changes request category and priority only.

Draft read responses include an `origin`, a `revision`, and an immutable
`original_recommendation` where available. The snapshot contains the validated
recommendation, original incomplete and missing-field indicators, actual
recommendation source, and any recognised fallback reason or attempted provider.
The snapshot is encrypted when the existing encryption key is configured.
The `original_snapshot_state` is `available`, `missing`, or `unreadable`.
Staff-authored and legacy drafts have no captured original. Unreadable
snapshots expose no stored content and block approval. Staff can reject or
abandon the draft and write a new assessment.

Every draft PATCH and POST to approve, reject or abandon requires a JSON
object with the non-negative integer `revision` from the reviewed draft.
For example, `{"revision": 2}` approves revision 2. Missing, null,
Boolean, fractional, negative or otherwise invalid revisions return `400`.
An outdated revision or a conflicting decision returns `409`. An unsuccessful
mutation leaves the draft, confirmed request, bookings and decision audit
unchanged.

Approval also compares the confirmed request's update timestamp captured
when the draft was generated or the manual assessment was saved. A changed
request or a legacy draft without a captured version returns `409` with
`code: "request_review_stale"`. Staff must review the current request and
save a new assessment before applying a decision. Editing the old draft
does not refresh its captured version. The draft list supplies
`request_review_current` for the review page. Approval applies category
and priority and records the decision in one transaction.

For an incomplete AI placeholder, staff must supply their own summary,
rationale and support option and resolve the missing-information indicators.
Case, whitespace and punctuation alone do not count as a replacement.
This check cannot establish clinical or operational correctness. The manual
form remains available if AI is blocked or unavailable. Generation and
saving a draft leave the confirmed request unchanged.

The transactional `init-db` upgrade adds origin, snapshot, revision and
reviewed-request timestamp columns. Existing records remain intact and
original recommendations or review versions are not inferred for them.

When US20 blocks AI generation, the dashboard presents the medical-advice
disclaimer and healthcare links from the application. No AI draft is created.
An authorised staff member can still save a manual welfare assessment.
US20 scans all three free-text recommendation fields before snapshot capture.
The original snapshot records `medical_content_redacted` and contains only
the sanitised recommendation. Clearing the incomplete flags alone cannot
approve a redacted draft. Staff must supply their own assessment text.
Merged originals remain readable in staff history. AI generation, manual
assessment creation and draft mutations on a merged original return `409`.
