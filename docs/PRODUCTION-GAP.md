# ExpenseFlow — Production Gap Analysis

Audit of the current PoC against a production bar. Each area states the **gap**
(grounded in the current code), a **classification** — *Blocking* (must fix before
any real/multi-tenant deployment) or *Deferrable* (acceptable to launch behind
and follow up) — and a **rough effort** estimate (S ≈ <½ day, M ≈ 1–2 days,
L ≈ 3–5 days, for one engineer).

**Summary:** this is a working single-user PoC. The blocking items below —
secrets in git, no auth, no migrations, no health/observability — must be closed
before it handles real expense data or is exposed beyond a laptop.

| # | Area | Classification | Effort |
|---|------|----------------|--------|
| 1 | Authentication & key rotation | **Blocking** | M–L |
| 2 | Input validation | Deferrable (mostly done) | S |
| 3 | Rate limiting | **Blocking** (if internet-exposed) | S–M |
| 4 | Observability & logging | **Blocking** | M |
| 5 | Error handling | Deferrable | S–M |
| 6 | DB migrations & pooling | **Blocking** | M |
| 7 | Secrets management | **Blocking** | S |
| 8 | Tests & coverage | Deferrable | M |
| 9 | Deployment & health checks | **Blocking** | M |
| 10 | Data privacy (expense data) | **Blocking** | M–L |

---

## 1) Authentication & key rotation

**Gap.** There is **no authentication or authorization** on any endpoint. Anyone
who can reach the service can submit, list, read, approve, and reject expenses —
`POST /expenses/{id}/approve` and `/reject` are completely open. There is no
concept of a user or an actor; expenses have no owner, and approvals are not tied
to an approver identity (the `Expense` model has no `submitted_by`/`approved_by`).
Outbound keys (`ANTHROPIC_API_KEY`, `FX_API_KEY`) have no rotation story — they
live in a static `.env` (see §7).

**Classification: Blocking.** An approval API with no authn/authz is not
deployable beyond a trusted single user.

**Effort: M–L.** M for a gateway/API-key or OIDC/JWT layer plus a role check that
separates submitter from approver; L if you also add per-user ownership columns,
migrations, and scoping of the list/read endpoints to the caller.

---

## 2) Input validation

**Gap.** Mostly in good shape. `ExpenseCreate` (pydantic v2) enforces
`description` min-length 1, `amount_minor > 0`, and a normalised 3-letter
ISO-4217 `currency`; DB `CHECK` constraints and a model `@validates` back the
amount and status. Remaining gaps: `currency` is validated as *shape* only, not
against a real ISO-4217 allowlist with correct minor-unit exponents (the
architecture doc flags JPY/KWD as a concern, but the code does not enforce an
exponent table); `description` has no max length (unbounded free text into the DB
and the LLM prompt); `recent/{n}` has a lower bound (`ge=1`) but **no upper
bound**, so `GET /expenses/recent/100000000` will try to load that many rows.

**Classification: Deferrable.** Core validation exists; these are hardening items.
The unbounded `n` is a mild DoS lever — promote to Blocking if the endpoint is
internet-facing.

**Effort: S.** Add a `max_length` on `description`, an upper bound / cap on `n`,
and a real currency allowlist.

---

## 3) Rate limiting

**Gap.** None. No rate limiting, throttling, or request-size limits at the app
layer (no middleware, no slowapi/limiter). Two endpoints are unusually expensive:
`POST /expenses` makes a synchronous outbound FX call (5s timeout + one retry ≈
up to ~10s), and `GET /reports/insights` loads **every** expense and makes a
synchronous LLM call. Both are trivially abusable to exhaust the outbound FX/LLM
quota (real money) or tie up the single process.

**Classification: Blocking if internet-exposed; Deferrable if strictly internal
behind a gateway that already throttles.**

**Effort: S–M.** S to drop in `slowapi` or reuse a gateway/ingress rate limit;
M if you add per-identity quotas (depends on §1) and protect the LLM endpoint
specifically.

---

## 4) Observability & logging

**Gap.** No structured logging, no request IDs, no metrics, no tracing. Logging is
ad-hoc `logging.getLogger(__name__)` at WARNING with no `basicConfig`/handler
setup, so output depends on Uvicorn defaults. Critically, `app/insights.py:151`
has a **`TEMP` `logger.warning` that logs the full LLM payload** (masked expense
descriptions) on every insights call — it is explicitly marked for removal and
leaks user text into logs. There is no way to see request rates, error rates, FX
failure counts, or LLM latency.

**Classification: Blocking.** You cannot operate a payments-adjacent service with
no metrics/error visibility, and the payload-logging line is an active privacy
leak.

**Effort: M.** Remove the TEMP log line; add structured JSON logging with request
IDs, a `/metrics` endpoint or OTel exporter, and counters for FX failures, 4xx/5xx,
and LLM outcomes.

---

## 5) Error handling

**Gap.** The happy and known-failure paths are handled well: `FXUnavailable → 503`
(no row written), `404`/`409` on the decision state machine, `422` from pydantic,
and the insights endpoint degrades to a safe fallback instead of 500ing. Gaps:
there is **no global handler for unexpected exceptions**, so an unhandled error
returns FastAPI's default 500 with a stack trace in the server log and no
correlation id; error responses are not a consistent typed shape (some
`{"detail": ...}`, some framework defaults); and the DB `CHECK`/`ValueError`
paths (e.g. an invalid status reaching the ORM) are not mapped to a clean client
error.

**Classification: Deferrable.** Behaviour is safe; this is consistency/polish.

**Effort: S–M.** Add a catch-all exception handler that returns a correlation id,
standardise the error envelope, and map ORM validation errors to 4xx.

---

## 6) Database migrations & connection pooling

**Gap.** Schema is created with `Base.metadata.create_all` on startup — **there
are no migrations** (no Alembic). Any change to the `Expense` table after data
exists requires manual intervention; `create_all` never alters existing tables.
The store is **SQLite** on a local file (`expenseflow.db`) with
`check_same_thread=False` and the default (non-pooling for SQLite) engine — a
single-writer database that does not support concurrent writers or horizontal
scaling. No pool sizing, no read replicas, no connection recycling config.

**Classification: Blocking.** No migration path = no safe schema evolution; SQLite
= no real concurrency or multi-instance deployment.

**Effort: M.** Move `DATABASE_URL` to Postgres, introduce Alembic with an initial
migration, and configure a pool (`pool_size`, `max_overflow`, `pool_pre_ping`).
The env is already parameterised (`DATABASE_URL`), so the app change is small; the
work is the migration tooling and ops.

---

## 7) Secrets management

**Gap.** **`.env` is committed to git and contains a real-looking
`ANTHROPIC_API_KEY`.** There is **no `.gitignore`**, and the entire `.venv/` is
also committed. Secrets are loaded from a static file via python-dotenv with no
vault, no rotation, and no separation between config and secrets. The key must be
treated as compromised.

**Classification: Blocking.** A live credential in version control is a
must-fix-now item.

**Effort: S** (the code change) **plus incident hygiene.** Rotate the exposed key
immediately; add a `.gitignore` for `.env`/`.venv`; purge them from history
(e.g. `git filter-repo`); move secrets to the platform secret store / a vault;
commit a `.env.example` with placeholders only. Note: the code already reads all
secrets from env vars, so no app changes are needed — this is process + git
hygiene.

---

## 8) Tests & coverage

**Gap.** `tests/test_api.py` covers the important paths well: submit→201,
status filtering, 404, approve flips + `decided_at`, 409 on double-decide, and the
503/no-row FX-failure case — all against an isolated temp DB with FX stubbed. But
coverage is **narrow**: no tests for `reject`, `GET /expenses/{id}` happy path,
`recent/{n}`, or `/reports/insights`; no unit tests for `app/fx.py` (retry,
timeout, non-positive rate, INR shortcut), the `_to_base_minor` rounding math, or
`app/sanitize.py` PII masking (the security-relevant regexes are untested); no
concurrency test for the race-safe UPDATE; no coverage measurement wired up
(no `pytest-cov` / threshold), and no CI to run any of it.

**Classification: Deferrable.** The critical journey is tested; expanding coverage
and adding CI is important but not launch-blocking on its own.

**Effort: M.** Add unit tests for fx/rounding/masking, endpoint tests for the
uncovered routes, wire `pytest-cov` with a threshold, and add a CI workflow.

---

## 9) Deployment & health checks

**Gap.** No deployment artifacts at all: no `Dockerfile`, no `requirements.txt` /
lockfile (deps only exist in the committed `.venv`), no CI/CD, no process manager
config. There is **no health/readiness endpoint** — nothing for a load balancer or
orchestrator to probe (a check would want to confirm DB connectivity and, for
readiness, FX/LLM reachability). Tables are created in-process on startup, which
does not compose with multiple replicas or migrations (§6). Config for host/port/
workers is undocumented.

**Classification: Blocking.** Not shippable to a real platform without a build
artifact, a dependency manifest, and health probes.

**Effort: M.** Add a pinned `requirements.txt` (or `pyproject` + lock), a
`Dockerfile`, a `/healthz` (liveness) and `/readyz` (DB check) endpoint, and a
minimal CI pipeline.

---

## 10) Data privacy (expense data)

**Gap.** Expense descriptions are free text and can carry PII (emails, phones,
card/account numbers). The app does apply best-effort `mask_pii` on read paths and
before sending text to the LLM, which is a real positive — but:

- **The raw, unmasked text is persisted** in `expenses.description` (masking is
  only applied to response copies). The database holds unredacted PII.
- **Data leaves the boundary:** every description is sent to the **Anthropic API**
  for insights. That is a third-party data-processing flow that needs a DPA,
  disclosure, and ideally opt-in — none of which is documented.
- The masking is **heuristic regex**, not a guarantee (its own docstring says so),
  and it is **untested** (§8), so card/phone leakage through the LLM path is
  plausible.
- The `TEMP` payload log (§4) writes descriptions to logs.
- No encryption-at-rest posture, no retention/deletion policy, no audit trail of
  who viewed expense data (ties to §1).

**Classification: Blocking.** Storing and third-party-transmitting personal/
financial data without a retention policy, DPA, encryption posture, or tested
redaction is a compliance and privacy risk.

**Effort: M–L.** M to remove the payload log, add encryption-at-rest + a retention/
deletion policy, and make the LLM data-sharing explicit/opt-in with a DPA; L if
you additionally redact-at-rest, harden and test the masking, and add access
auditing.

---

## Suggested order

1. **Now (hours):** rotate the leaked key, add `.gitignore`, purge `.env`/`.venv`
   from history, delete the TEMP payload log. (§7, §4)
2. **Before any exposure:** authn/authz + approver identity (§1), health checks +
   deploy artifacts (§9), Postgres + Alembic (§6).
3. **Before real data:** privacy controls — retention, DPA/disclosure for the LLM
   flow, encryption at rest (§10); observability (§4); rate limiting (§3).
4. **Fast-follow:** input hardening (§2), error envelope (§5), test/CI expansion
   (§8).
</content>
