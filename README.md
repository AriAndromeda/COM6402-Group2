[![codecov](https://codecov.io/gh/AriAndromeda/COM6402-Group2/branch/main/graph/badge.svg?token=RQ4IYSLJM8)](https://codecov.io/gh/AriAndromeda/COM6402-Group2)
# Heat Shield – COM6402 Group 2

A staff dashboard for managing cooling-centre support requests. The application consists of a **Flask REST API** that serves data and a **Django web dashboard** that displays live metrics to staff.

## Architecture

```
┌──────────────┐        HTTP GET         ┌──────────────┐
│  Django      │ ──────────────────────► │  Flask       │
│  Dashboard   │                         │  REST API    │
│  (:8000)     │                         │  (:5000)     │
└──────────────┘                         └──────────────┘
```

- **Flask API** – SQLite-backed CRUD for support requests, cooling centres, and bookings. Runs on port `5000` (falls back to `5001` if occupied).
- **Django Dashboard** – Fetches live data from the Flask API via HTTP and renders metric cards, request tables, and centre availability with utilisation bars. Runs on port `8000`.

## Features

### Flask REST API (`app.py`)

| Endpoint | Method | Description |
|---|---|---|
| `/api/health` | GET | Health check – returns `{"status": "ok"}` (public) |
| `/api/requests` | GET | Staff-only list of support requests (filterable by `category`, `area`, `priority`, `status`, free-text `q`) |
| `/api/requests` | POST | Public create of a support request (requires CAPTCHA from `GET /api/captcha`) |
| `/api/captcha` | GET | Issue a short-lived math CAPTCHA for public submissions (rate-limited; set `HEATSHIELD_CAPTCHA_SECRET` outside development) |
| `/api/requests/<id>` | GET / PATCH / DELETE | Staff-only get/update/delete of a single request |
| `/api/centres` | GET / POST | Staff-only list or create centres |
| `/api/centres/<id>` | GET | Staff-only get of a single centre |
| `/api/bookings` | POST | Staff-only book spaces at a centre (reduces `spaces_available`) |
| `/api/bookings/<id>` | GET | Staff-only get of a booking by ID |
| `/api/llm/status` | GET | LLM adapter status (provider/mode; never returns API keys) |
| `/api/llm/generate` | POST | Staff-only advice generation via mock or OpenAI-compatible provider |
| `/api/requests/<id>/triage` | POST | Staff-only AI triage **draft** (persisted separately; does not auto-apply) |
| `/api/requests/<id>/triage/drafts` | GET | List isolated triage drafts for a request (US08b) |
| `/api/triage-drafts/<id>` | GET | Fetch one triage draft |
| `/api/triage-drafts/<id>` | PATCH | Staff edit of a pending draft (does not apply) |
| `/api/triage-drafts/<id>/approve` | POST | Approve draft; save category/priority on the request |
| `/api/triage-drafts/<id>/reject` | POST | Reject a draft without changing confirmed records |
| `/api/triage-drafts/<id>/abandon` | POST | Abandon a draft without changing confirmed records |

**LLM adapter (US13):** defaults to safe **mock** mode. Optional live provider via `HEATSHIELD_LLM_*` env vars (requires `HEATSHIELD_LLM_ALLOW_EXTERNAL=true`). `/api/llm/generate` needs staff Bearer auth. Prompts max 2000 chars; fictional case text only. Rate limits / errors fall back to clearly labelled mock output. See `API_DOCUMENTATION.md`.

**AI triage (US08a/US08b/US08c):** `POST /api/requests/<id>/triage` returns a structured draft for staff review and stores it in a separate `triage_draft` table. Staff can edit pending drafts, then **approve** (applies category/priority to the live request) or **reject/abandon** (leave confirmed records unchanged). Incomplete drafts cannot be approved until edited. Decisions are audit-logged to the responsible staff member. US20 also blocks triage when the request description seeks clinical advice.

**Medical advice filter (US20):** diagnosis, prescription/dosage and personalised treatment requests are blocked before AI runs (`422` with disclaimer + NHS 111 / 999 redirects). General heat-health guidance remains allowed. AI output is scanned and redacted if clinical instructions appear (every triage text field is checked). Blocks are written to `SecurityAuditLog` as `MEDICAL_ADVICE_BLOCKED`. Matching is regex-based, not clinical NLP — paraphrases can be missed; staff judgement still applies.

**Models:**

- **SupportRequest** – `description`, `category`, `area`, `priority`, `status`, timestamps (`created_at`, `updated_at`). Statuses: `new`, `in progress`, `completed`.
- **CoolingCentre** – `name`, `area`, `capacity`, `spaces_available`, `opening_hours`, `status` (open/closed).
- **Booking** – Links a request to a centre with date, time, and spaces required.
- **TriageDraft** – Isolated AI suggestion (`pending_review` / `rejected` / `abandoned` / `approved`); applies only after staff approval.

### Django Dashboard (`dashboard/`)

The dashboard view fetches live data from the Flask API on every page load:

1. **Request metrics** – Total requests, outstanding count (new + in progress), completed count, in-progress count displayed as metric cards.
2. **Support request table** – Full breakdown of each request with ID, description, category, area, priority, and status badges.
3. **Cooling centre availability table** – Name, area, status, opening hours, capacity vs available spaces, and a visual utilisation bar (green/yellow/red). A summary row shows totals across all centres.

All figures reflect the latest data saved to the Flask API database.

### Automated Launch Script (`start.sh`)

The `./start.sh` script starts both services with one command:

- Activates the virtual environment automatically
- Starts Flask on port 5000 (or 5001 if occupied)
- Applies Django migrations
- Starts Django dashboard on port 8000
- Handles Ctrl+C to cleanly shut down both servers

## Getting Started

### Prerequisites

- Python 3.12+
- `curl` (used by the launch script for health checks)

### Quick Start – One Command

```bash
./start.sh
```

This starts **both** the Flask API and Django dashboard. Open:

- Dashboard: http://127.0.0.1:8000/
- API docs (try in browser): http://127.0.0.1:5000/api/health

### Manual Setup

If you prefer to start services individually:

#### 1. Install dependencies

```bash
python -m pip install flask flask-sqlalchemy flask-swagger-ui PyYAML pytest django requests cryptography
```

Or use the project's virtual environment (recommended):

```bash
python -m venv .env
source .env/bin/activate
pip install -r requirements.txt
```

#### 2. Start Flask API

```bash
# Default port 5000:
python app.py

# Custom port:
PORT=5001 python app.py
```

Flask serves on `http://127.0.0.1:<port>` with debug mode enabled. The database (`heatshield.db`) is created automatically on first run.

Interactive API docs (Swagger UI) are at `http://127.0.0.1:<port>/api/docs/`
(OpenAPI source: `openapi.yaml`, also served at `/api/openapi.json`).

#### 3. Start Django Dashboard

Set the API URL and start the server:

```bash
# Default (Flask on port 5000):
DJANGO_FLASK_API_URL=http://127.0.0.1:5000/api python manage.py migrate --noinput
DJANGO_FLASK_API_URL=http://127.0.0.1:5000/api python manage.py runserver 8000

# If Flask is on port 5001:
DJANGO_FLASK_API_URL=http://127.0.0.1:5001/api python manage.py migrate --noinput
DJANGO_FLASK_API_URL=http://127.0.0.1:5001/api python manage.py runserver 8000
```

The `DJANGO_FLASK_API_URL` environment variable tells Django where to fetch data from the Flask API. Default is `http://127.0.0.1:5000/api`.

The staff dashboard refreshes its metrics, request queue, and centre availability
every 30 seconds by default. Set `DASHBOARD_REFRESH_SECONDS` to an integer from
5 to 3600 before starting Django. Invalid values fall back to 30 seconds.
Refresh uses the filters already applied to the page. Use **Pause auto-refresh**
to stop automatic updates or **Refresh now** to request an update. If an update
fails or times out after 10 seconds, the dashboard keeps the previous data and
displays a status message.

## Testing

Run `node --test tests/test_us22_refresh.cjs` for the dashboard refresh script
tests. These use Node.js's built-in test runner.

### Run all tests

```bash
python -m pytest tests/ dashboard/tests.py -v
```

### Test suites

| File | Coverage |
|---|---|
| `tests/test_bookings.py` | Flask API – CRUD, validation, filtering, error handling (82 assertions) |
| `tests/test_api_thorough.py` | OpenAPI/Swagger docs + end-to-end API flows, auth matrix, contract shapes |
| `dashboard/tests.py` | Django dashboard – metric counts, centre utilisation, empty data, API failure handling (7 tests) |
| `tests/test_us19.py` | Security testing – input sanitisation, generic errors, encryption at rest, security event logging (22 tests) |

Tests use an in-memory SQLite database for the Flask side and mocked HTTP responses for the Django side.

## Project Structure

```
├── app.py                  # Flask API – models, routes, CRUD endpoints, security (US19)
├── manage.py               # Django CLI utility
├── start.sh                # Launch script (Flask + Django)
├── requirements.txt        # pip dependencies
├── db.sqlite3              # Django database (ignored in git)
│                           # security_events.log – US19 security audit log (not committed)
│
├── dashboard/              # Django app
│   ├── __init__.py
│   ├── urls.py             # App-level URL routing → views.index
│   ├── tests.py            # Dashboard metric & availability tests
│   └── views.py            # index() view – fetches from Flask API, computes metrics
│
├── dashboard_project/      # Django project config
│   ├── settings.py         # INSTALLED_APPS, templates dir, DB config
│   ├── urls.py             # Root URL routing (includes dashboard app)
│   └── wsgi.py             # WSGI entry point
│
├── templates/dashboard/    # HTML template
│   └── index.html          # Staff dashboard UI – metric cards + tables
│
└── tests/                  # Flask API tests
    └── test_bookings.py    # Full CRUD, validation, filtering, error handling
```

## Configuration

| Variable | Default | Description |
|---|---|---|
| `PORT` (Flask) | `5000` | Port for the Flask API server |
| `DJANGO_FLASK_API_URL` | `http://127.0.0.1:5000/api` | Base URL Django uses to fetch data from Flask |
| `FLASK_DEBUG` | `false` | Enable debug mode (disables generic error handling when true) |
| `HEATSHIELD_ENCRYPTION_KEY` | *(none)* | Fernet encryption key for encrypting sensitive fields at rest. When set, request descriptions are encrypted before storage and decrypted on read. Generate with: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |

## Notes

- **Authentication** – Flask **read** routes for requests, centres and bookings require US06 staff Bearer tokens (as do writes except public `POST /api/requests`). Django dashboard staff pages send the per-user `HEATSHIELD_API_TOKEN_<USERNAME>` when calling Flask. Dashboard UI access still requires membership in the `Heat Shield Staff` group.
- **Data persistence** – Both services use SQLite databases (`heatshield.db` for Flask, `db.sqlite3` for Django). These are ignored in `.gitignore`.
- **Port fallback** – If port 5000 is occupied by another application, `start.sh` automatically starts Flask on port 5001 and updates the Django API URL accordingly.
- **Security (US19)** – User strings are trimmed; SQL injection is blocked by parameterised queries and enum validation. API JSON returns plain text (Django templates HTML-escape on render). Error messages are generic and never expose system internals or stack traces. Sensitive data can be encrypted at rest via `HEATSHIELD_ENCRYPTION_KEY`. Failed auth attempts, access denials, and rejected inputs are logged to `security_events.log` for audit purposes.


## US24 – Public Account Creation

After running `python manage.py migrate`, visit `/accounts/register/` to create
a public account, then sign in at `/accounts/login/`. The account page at
`/accounts/` includes a Sign out button. Django validates the username and
password and stores a password hash. Public registration grants no staff or
admin permissions. Staff continue to sign in at `/login/`. The staff dashboard
header includes a Sign out control that ends the session and returns to
`/login/`.

Staff dashboard access also requires membership in the Django group
`Heat Shield Staff` and a matching env token
`HEATSHIELD_API_TOKEN_<USERNAME>` (same secret Flask uses for that staff
user). Without those, the UI shows a clear access-denied page with Sign out
instead of a blank 403.

Run `python -m pytest tests/test_us24.py tests/test_us07c.py` to verify
public authentication and staff access controls.

## US06 – Staff Authentication and Access Control

US06 introduces Bearer-token authentication, role-based
authorisation and audit logging for protected API operations.

### Protected Endpoints

The following operations require an authorised staff account:

- GET `/api/requests` and GET `/api/requests/<id>`
- PATCH `/api/requests/<id>`
- DELETE `/api/requests/<id>`
- GET/POST `/api/centres` and GET `/api/centres/<id>`
- POST `/api/bookings` and GET `/api/bookings/<id>`
- POST `/api/requests/<id>/triage` (AI draft generation)
- PATCH `/api/triage-drafts/<id>` and approve/reject/abandon

Supported roles are `staff` and `supervisor`.

Requests without valid authentication return HTTP 401.
Authenticated users without sufficient permissions receive HTTP 403.

AI triage approve/reject is staff-only and writes an audit
record with staff identity, action, resource and timestamp.

### Authentication Header

Protected API requests must include:

`Authorization: Bearer <staff_access_token>`

Staff tokens are generated using the internal `provision_staff()`
function. Only token hashes are stored in the database.

Access tokens must remain confidential and must never be
committed to GitHub.

Public support-request submission remains available through
POST `/api/requests`, and requires a solved CAPTCHA from
`GET /api/captcha` (`captcha_token` + `captcha_answer`).

### Audit Logging

Successful protected operations record the responsible staff
member, action, affected resource and timestamp.

For implementation details, testing evidence and limitations,
see `US06_SECURITY_DOCUMENTATION.md`.


## US19 – Security Testing

The API is hardened against common web threats:

- **Input sanitisation** — User strings are trimmed; SQL injection prevented by parameterised queries and enum validation. API JSON keeps plain text; the Django dashboard HTML-escapes once at template render (avoids double-encoding with API `html.escape`).
- **Generic error messages** — Global handlers return plain JSON errors. No stack traces or system internals leak to clients (debug mode off by default).
- **Encryption at rest** — Request descriptions encrypted with Fernet when `HEATSHIELD_ENCRYPTION_KEY` is set; falls back to plain text in dev.
- **Security event logging** — Failed auth, access denied, and rejected inputs are logged to `security_events.log`.

22 new tests cover all four ACs (`python -m pytest tests/test_us19.py`).
