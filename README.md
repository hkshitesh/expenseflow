# ExpenseFlow API

A small expense submission and approval API. **Proof of concept, not production.**

One user journey: submit an expense in any currency, have it converted to a base
currency (INR) on write, then approve or reject it. Free-text descriptions are
PII-masked on read, and there is a best-effort LLM-generated spending-insights
endpoint.

## What it does

- **Submit** an expense (amount in integer minor units + ISO-4217 currency). The
  FX rate is fetched first and the amount is normalised to base-currency (INR)
  minor units *on write*. If FX is unavailable the submit fails with 503 and
  **no row is written** — a half-converted expense can never persist.
- **List / fetch** expenses. Descriptions are PII-masked (emails, phone numbers,
  card/account numbers → `[EMAIL]` / `[PHONE]` / `[CARD]`) in every response.
- **Approve / reject** a pending expense. Status is a terminal state machine
  (`pending → approved | rejected`) enforced by a race-safe conditional UPDATE:
  deciding an already-decided expense returns 409.
- **Insights** — an LLM (Claude) summarises spending across all expenses into a
  short summary plus bullets. Best-effort: any failure returns a safe fallback,
  never an error.

Money is always stored and transmitted as **integer minor units** (paise/cents),
never float. FX rates are stored as integer *micro-rates* (`rate × 1_000_000`).

## Stack

- Python 3.12
- FastAPI + Uvicorn
- SQLAlchemy 2.x ORM on SQLite (file: `expenseflow.db`)
- httpx — external FX rate call
- pydantic v2 — request/response models
- anthropic — LLM spending insights
- python-dotenv — configuration
- pytest — tests

## Project layout

```
app/
  main.py        FastAPI app: env load, table creation on startup, router mounting
  db.py          engine, SessionLocal, Base, get_db dependency, init_db
  models.py      Expense ORM model + status constants and CHECK constraints
  schemas.py     pydantic v2 request/response models (ExpenseCreate, ExpenseOut)
  routes.py      HTTP endpoints (expenses + reports routers)
  fx.py          external FX rate lookup (httpx), FXUnavailable
  sanitize.py    PII masking helpers (mask_pii, mask_expense)
  insights.py    LLM-backed spending insights (Claude)
tests/
  test_api.py    API tests via FastAPI TestClient against a throwaway SQLite DB
docs/
  ARCHITECTURE.md
```

## Setup (Windows)

From a `cmd.exe` or PowerShell prompt in the project root.

**1. Create and activate a virtual environment**

```bat
python -m venv .venv
```

```bat
:: cmd.exe
.venv\Scripts\activate.bat
```

```powershell
# PowerShell
.venv\Scripts\Activate.ps1
```

> If PowerShell blocks the activation script, run
> `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass` in that session.

**2. Install dependencies**

There is no `requirements.txt` in the repo; install the runtime and test
dependencies directly:

```bat
pip install "fastapi==0.140.0" "uvicorn==0.51.0" "SQLAlchemy==2.0.51" ^
  "httpx==0.28.1" "pydantic==2.13.4" "anthropic==0.120.2" ^
  "python-dotenv==1.2.2" "pytest==9.1.1"
```

(The `^` is the cmd.exe line-continuation character; on PowerShell put it all on
one line or use a backtick `` ` `` instead.)

## Configuration (`.env`)

Configuration is read from environment variables via python-dotenv, loaded from a
`.env` file in the project root. **Never commit real secrets.** Create `.env`
with:

```dotenv
# Required for the /reports/insights endpoint (LLM). Without it, insights fall
# back to a safe placeholder object.
ANTHROPIC_API_KEY=sk-ant-your-key-here

# FX rate service. Required to submit any non-INR expense; INR needs no network
# call. If FX_API_URL is unset, submitting a non-INR expense returns 503.
FX_API_URL=https://your-fx-provider.example/latest
FX_API_KEY=your-fx-key-here          # optional; sent as a Bearer token when set

# Database. Optional; defaults to the local SQLite file below when unset.
DATABASE_URL=sqlite:///expenseflow.db
```

| Variable            | Required | Default                    | Purpose |
|---------------------|----------|----------------------------|---------|
| `ANTHROPIC_API_KEY` | For insights | *(none)*               | Auth for the Claude call in `/reports/insights`. |
| `FX_API_URL`        | For non-INR submits | *(none)*        | FX provider endpoint; called with `?base=<CUR>&symbols=INR`. |
| `FX_API_KEY`        | No       | *(none)*                   | Bearer token sent to the FX provider when present. |
| `DATABASE_URL`      | No       | `sqlite:///expenseflow.db` | SQLAlchemy connection URL. |

The FX provider is expected to return JSON of the shape
`{"rates": {"INR": <number>}}`.

## Run

```bat
python -m uvicorn app.main:app --reload
```

The database file and tables are created automatically on startup. The API is
served at `http://127.0.0.1:8000`. Interactive docs: `http://127.0.0.1:8000/docs`.

## Test

```bat
python -m pytest -q
```

Tests run against a fresh temporary SQLite database per test (the real
`expenseflow.db` is never touched) and stub the FX call, so no network or API
keys are required to run them.

## Endpoint reference

Base URL: `http://127.0.0.1:8000`. All request/response bodies are JSON.

### The expense object (`ExpenseOut`)

Returned by most endpoints:

```json
{
  "id": 1,
  "description": "Taxi to airport",
  "amount_original_minor": 4500,
  "currency_original": "USD",
  "amount_base_minor": 374250,
  "fx_rate_micros": 83166666,
  "fx_rate_fetched_at": "2026-07-31T10:15:00+00:00",
  "status": "pending",
  "created_at": "2026-07-31T10:15:00+00:00",
  "decided_at": null
}
```

| Field                   | Type          | Notes |
|-------------------------|---------------|-------|
| `id`                    | int           | Primary key. |
| `description`           | str           | **PII-masked** on read (`[EMAIL]`/`[PHONE]`/`[CARD]`). |
| `amount_original_minor` | int           | Amount as submitted, minor units of the source currency. |
| `currency_original`     | str           | ISO-4217 3-letter source currency. |
| `amount_base_minor`     | int           | Amount normalised to base (INR) minor units. |
| `fx_rate_micros`        | int           | FX rate used, `rate × 1_000_000`. |
| `fx_rate_fetched_at`    | str           | ISO-8601 time the rate was obtained. |
| `status`                | str           | `pending` \| `approved` \| `rejected`. |
| `created_at`            | str           | ISO-8601 submit time. |
| `decided_at`            | str \| null   | ISO-8601 decision time; `null` while pending. |

---

### `POST /expenses` — submit an expense

Fetches the FX rate for `currency`, converts the amount to INR minor units, and
stores the row as `pending`.

**Request body (`ExpenseCreate`)**

| Field         | Type | Rules |
|---------------|------|-------|
| `description` | str  | Required, min length 1. |
| `amount_minor`| int  | Required, must be `> 0`. Integer minor units. |
| `currency`    | str  | Required. ISO-4217 3-letter code; normalised to upper-case. |

```json
{ "description": "Taxi to airport", "amount_minor": 4500, "currency": "USD" }
```

**Responses**

- `201 Created` — the created `ExpenseOut` (`status: "pending"`, `decided_at: null`).
- `422 Unprocessable Entity` — validation failure (bad amount, non-3-letter currency, empty description).
- `503 Service Unavailable` — FX rate could not be obtained; **no row is written**.
  Body: `{"detail": "FX rate unavailable; expense not recorded"}`.

> INR submits skip the network and use a rate of `1.0`. Non-INR submits require
> `FX_API_URL` to be configured, or they return 503.

---

### `GET /expenses` — list expenses

Returns all expenses, **newest first**, descriptions PII-masked.

**Query parameters**

| Param      | Type | Notes |
|------------|------|-------|
| `status`   | str  | Optional filter: `pending` \| `approved` \| `rejected`. |
| `category` | str  | Optional. **Accepted but currently a no-op** — there is no `category` column yet; the param is wired for forward compatibility. |

**Response**

- `200 OK` — JSON array of `ExpenseOut` (may be empty).

---

### `GET /expenses/{expense_id}` — fetch one expense

**Responses**

- `200 OK` — the `ExpenseOut` (description PII-masked).
- `404 Not Found` — `{"detail": "expense not found"}`.

---

### `POST /expenses/{expense_id}/approve` — approve a pending expense

Transitions `pending → approved` and stamps `decided_at`. Race-safe.

**Responses**

- `200 OK` — the updated `ExpenseOut` (`status: "approved"`).
- `404 Not Found` — id does not exist.
- `409 Conflict` — expense is not pending; cannot be decided again.
  Body: `{"detail": "expense is not pending; cannot be decided again"}`.

---

### `POST /expenses/{expense_id}/reject` — reject a pending expense

Transitions `pending → rejected` and stamps `decided_at`. Same response codes as
approve (`200` / `404` / `409`).

---

### `GET /expenses/recent/{n}` — most recent expenses

Returns the `n` most recent expenses (newest first) plus the latest
description in upper-case for convenience.

**Path parameter**

| Param | Type | Rules |
|-------|------|-------|
| `n`   | int  | Required, `>= 1`. |

**Response** (`200 OK`)

```json
{
  "latest": "TAXI TO AIRPORT",
  "items": [ { "...": "ExpenseOut objects, PII-masked" } ]
}
```

`latest` is `null` when there are no expenses. Invalid `n` (`< 1`) → `422`.

---

### `GET /reports/insights` — LLM spending insights

Loads every expense and asks Claude for a structured spending summary. PII is
masked before any text reaches the model. Best-effort: on any LLM/config error a
safe fallback object is returned with `200`.

**Response** (`200 OK`)

```json
{
  "insight": {
    "summary": "Short one-sentence spending summary.",
    "bullets": ["Insight one.", "Insight two.", "Insight three."]
  }
}
```

- With no expenses: `{"insight": {"summary": "No expenses to analyse yet.", "bullets": []}}`.
- On LLM/config failure: a fixed fallback object (still `200`).

Requires `ANTHROPIC_API_KEY` to produce real insights; without it the fallback is
returned.

## Notes & conventions

- Base currency is **INR**; all amounts are normalised to base on write.
- Money is stored as integer minor units, never float. FX conversion uses
  `Decimal` with round-half-up.
- Do not edit `.venv`, `.git`, or `expenseflow.db` directly.
</content>
</invoke>
