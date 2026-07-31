# ExpenseFlow — Handoff

Handoff notes for whoever runs, deploys, or extends this service. For the API
contract see `../README.md`; for design rationale see `ARCHITECTURE.md` and the
ADRs under `adr/`.

**Status: proof of concept.** SQLite file DB, no auth, single process. Read the
"What a deployment engineer needs to know" section before putting this anywhere
shared.

---

## 1) What it does

A small expense submission and approval API. One journey:

1. **Submit** an expense (amount in integer minor units + an ISO-4217 currency).
2. The service **converts** it to base currency (INR) on write, using a live FX
   rate, and stores it as `pending`.
3. Someone **approves or rejects** it — exactly once.

Alongside that: list/fetch endpoints (with PII masking on read), a "recent N"
convenience endpoint, and a best-effort LLM spending-insights endpoint.

Endpoints (full detail in `../README.md`):

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/expenses` | Submit; converts to INR on write. 503 if FX is down. |
| `GET`  | `/expenses` | List, newest first; `?status=` filter (`?category=` is a no-op). |
| `GET`  | `/expenses/{id}` | Fetch one; 404 if missing. |
| `POST` | `/expenses/{id}/approve` | `pending → approved`; 409 if already decided. |
| `POST` | `/expenses/{id}/reject` | `pending → rejected`; 409 if already decided. |
| `GET`  | `/expenses/recent/{n}` | The `n` newest expenses + latest description upper-cased. |
| `GET`  | `/reports/insights` | LLM (Claude) spending summary; safe fallback on any error. |

---

## 2) How it works

### Two load-bearing invariants

- **Convert-then-insert atomically.** `amount_base_minor` is `NOT NULL`. On
  `POST /expenses` the FX rate is fetched *before* any DB write (`app/fx.get_rate`).
  If it fails, `FXUnavailable` is raised before the row is built, the request
  returns **503**, and nothing is committed. There is never a half-converted row.
  (`app/routes.py:create_expense`, `app/main.py` exception handler.)
- **Status is a terminal state machine** (`pending → approved | rejected`). The
  decision uses a race-safe conditional UPDATE
  (`... WHERE id = :id AND status = 'pending'`). `rowcount == 0` means either the
  id is unknown (**404**) or already terminal (**409**). Enforced twice: this
  UPDATE plus a DB `CHECK` constraint and a Python `@validates` guard on the
  model. (`app/routes.py:_decide`, `app/models.py`.)

### Money

Stored and transmitted as **integer minor units** (paise/cents), never float. FX
rates are stored as integer **micro-rates** (`rate × 1_000_000`). Conversion is
`round_half_up(amount_minor × rate_micros / 1_000_000)` using `decimal.Decimal`.
Each row keeps the original amount, the exact rate used, and the fetch time, so a
base amount is fully reproducible after the fact. See ADR `0001`.

### Component map

| File | Responsibility |
|---|---|
| `app/main.py` | App wiring: `load_dotenv()`, lifespan creates tables (`init_db`), mounts routers, maps `FXUnavailable → 503`. |
| `app/db.py` | Engine, `SessionLocal`, `Base`, `get_db` dependency, `init_db`. Reads `DATABASE_URL`. |
| `app/models.py` | `Expense` ORM model + status constants + CHECK constraints. |
| `app/schemas.py` | pydantic v2 `ExpenseCreate` / `ExpenseOut`; validates amount `> 0`, 3-letter currency. |
| `app/routes.py` | Endpoints; orchestrates FX + DB; enforces the state machine. |
| `app/fx.py` | httpx FX lookup with timeout + one retry; `FXUnavailable` on failure. |
| `app/sanitize.py` | PII masking (`[EMAIL]`/`[PHONE]`/`[CARD]`) applied on read and before the LLM. |
| `app/insights.py` | Claude call for `/reports/insights`; strict-JSON parse, one retry, safe fallback. |

### FX lookup

`get_rate(currency)` returns `(rate_micros, fetched_at_iso)`. INR resolves to
`1.0` with **no network call**. Any other currency calls `FX_API_URL` with
`?base=<CUR>&symbols=INR` (Bearer `FX_API_KEY` if set), 5s timeout, one bounded
retry, expecting `{"rates": {"INR": <number>}}`. Any failure → `FXUnavailable` →
503, no row.

### PII masking

Descriptions are free text and may contain emails/phones/card numbers. `mask_pii`
redacts them (regex, best-effort — not a de-identification guarantee) on every
read path (`GET` list/fetch/recent) and before any text is sent to the LLM. The
stored row is **not** mutated; masking happens on the response copy only.

### Insights (LLM)

`/reports/insights` sends masked expense fields to Claude and asks for a strict
JSON `{summary, bullets[3]}`. User text is passed inside an `<expense_data>` block
with a system prompt that treats it as inert data (prompt-injection defence). Any
API/parse/shape error retries once then returns a fixed fallback object — the
endpoint **never** 500s on LLM failure. Model: `claude-sonnet-4-6`.

---

## 3) What a deployment engineer needs to know

### Runtime

- **Python 3.12.** Entry point: `python -m uvicorn app.main:app`. Tables are
  created automatically on startup (`create_all` — idempotent, no migrations).
- **No `requirements.txt` in the repo.** Pinned versions are in `../README.md`;
  the current venv has FastAPI 0.140.0, Uvicorn 0.51.0, SQLAlchemy 2.0.51,
  httpx 0.28.1, pydantic 2.13.4, anthropic 0.120.2, python-dotenv 1.2.2,
  pytest 9.1.1. Generate a lockfile before deploying.

### Configuration (env / `.env`)

| Variable | Required | Default | Notes |
|---|---|---|---|
| `ANTHROPIC_API_KEY` | For insights | — | Without it, `/reports/insights` returns the fallback. |
| `FX_API_URL` | For non-INR submits | — | Unset ⇒ any non-INR `POST /expenses` returns 503. |
| `FX_API_KEY` | No | — | Sent as `Authorization: Bearer` when present. |
| `DATABASE_URL` | No | `sqlite:///expenseflow.db` | SQLAlchemy URL. |

Secrets are read from the environment via python-dotenv; nothing is hardcoded.

### Things to fix before this is more than a PoC

- **Secret in the tree.** The committed `.env` contains a real-looking
  `ANTHROPIC_API_KEY`. **Rotate it**, keep `.env` out of version control, and
  inject secrets via the platform's secret store.
- **Debug log leaks the full LLM prompt.** `app/insights.py` has a `TEMP`
  `logger.warning("TEMP payload sent to Anthropic:\n%s", prompt)` that logs the
  entire (PII-masked) payload on every insights call. Marked for removal —
  **delete it before production** so descriptions don't land in logs.
- **No authentication / authorization.** Every endpoint is open, including
  approve/reject. Put it behind a gateway or add auth before exposing it.
- **SQLite, single file, single writer.** `check_same_thread=False` is set, but
  SQLite does not handle concurrent writers or horizontal scaling. Point
  `DATABASE_URL` at Postgres (or similar) and add a migration tool (e.g. Alembic)
  — `create_all` does not migrate existing schemas.
- **`expenseflow.db` is local, ephemeral, and must not be edited by hand.** On
  containerized deploys it lives in the container's writable layer and is lost on
  redeploy. Use a managed DB, or at minimum a mounted volume.
- **Outbound dependencies.** The FX provider and the Anthropic API must be
  reachable from the runtime; allow egress accordingly. FX has a 5s timeout + one
  retry (worst case ~10s added latency on submit before a 503). Insights makes a
  synchronous Claude call — expect multi-second latency on that endpoint.
- **`GET /reports/insights` loads every expense** into memory on each call and
  makes an LLM call. Fine for a PoC; will not scale. No caching, no pagination.

### Operational quick facts

- Health/inspection: interactive docs at `/docs`, OpenAPI at `/openapi.json`.
- Logs: standard library `logging` at WARNING (FX/insight failures, plus the TEMP
  line above). No structured logging or request IDs.
- Tests: `python -m pytest -q`. They use a throwaway temp SQLite DB per test and
  stub FX, so no network or API keys are needed to run them.
- The `category` query param on `GET /expenses` is accepted but does nothing —
  there is no `category` column yet.
</content>
