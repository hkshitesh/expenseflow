# 0001 — Money as integer minor units

- **Status:** Accepted
- **Date:** 2026-07-31
- **Context area:** data model, currency conversion (`app/models.py`, `app/fx.py`, `app/routes.py`)

## Context

ExpenseFlow stores expense amounts and converts them from a source currency to a
base currency (INR) on write. We need a representation for money that:

- never loses or invents fractional currency through rounding drift,
- compares and sums exactly,
- makes each stored conversion reproducible and auditable,
- does not assume every currency has two decimal places (JPY has 0; KWD/BHD have 3).

The naive choice — a floating-point number of major units (e.g. `45.00`) — fails
the first two points: binary floats cannot represent most decimal fractions
exactly, so sums and conversions drift, and `==` on money becomes unsafe.

## Decision

Store and transmit all monetary amounts as **integer minor units** (paise/cents)
of their currency. Never use `float` for money.

- `amount_original_minor` — the submitted amount, in minor units of `currency_original`.
- `amount_base_minor` — the amount normalised to INR minor units, `NOT NULL`,
  computed on write.
- FX rates are stored as integer **micro-rates**: `fx_rate_micros = rate × 1_000_000`.
- Conversion is done with `decimal.Decimal` and quantised round-half-up to an integer:

  ```
  amount_base_minor = round_half_up(amount_original_minor × fx_rate_micros / 1_000_000)
  ```

Each row also keeps `fx_rate_micros` and `fx_rate_fetched_at`, so the base amount
is fully explainable after the fact and does not silently change when rates move.

Because minor-unit exponents vary by currency, we do **not** hardcode a `×100`
conversion between major and minor units anywhere; the minor-unit value is the
canonical form and callers supply it directly.

## Alternatives considered

1. **Float major units (`45.00`).** Simplest to read, but binary floating point
   cannot represent most decimal amounts exactly; addition and conversion drift,
   and equality is unreliable. Rejected — unacceptable for money.
2. **`Decimal` major units, persisted as text/NUMERIC.** Exact arithmetic, and
   arguably the "correct" general answer. Rejected for this PoC: SQLite has no
   native decimal type (values round-trip through float or text), it invites
   accidental float coercion at the ORM/JSON boundary, and integers are simpler
   to validate (`CHECK > 0`), index, and reason about. `Decimal` is still used
   transiently *during* the conversion math, just not as the stored/wire type.
3. **Integer minor units with a hardcoded `×100` major↔minor rule.** Rejected:
   wrong for JPY (0 decimals) and KWD/BHD (3). The minor-unit exponent is not
   universally 2.
4. **Store a float FX rate instead of an integer micro-rate.** Rejected for the
   same float-drift reason; the micro-rate keeps the whole pipeline integer and
   makes conversions reproducible.

## Consequences

**Positive**

- Exact arithmetic: sums, filters, and equality on amounts are precise.
- Conversions are reproducible and auditable — original amount, exact rate, and
  fetch time are all persisted.
- The `NOT NULL` base column plus convert-then-insert means no half-converted row
  can exist (see `ARCHITECTURE.md` §A).
- Integer columns are cheap to index and easy to constrain (`CHECK > 0`).

**Negative / trade-offs**

- Clients must send and interpret minor units (`4500`, not `45.00`) — a common
  source of off-by-100 mistakes; documented in the README and enforced by schema
  validation (`amount_minor > 0`).
- The API does not currently return a human-formatted major-unit string;
  presentation-layer formatting is the caller's job.
- Correct major↔minor formatting requires knowing each currency's exponent. The
  minor-unit values are always exact, but any UI that formats them must carry an
  exponent table.
- Micro-rates cap FX precision at 6 decimal places, and the round-half-up step
  means base amounts are correct to the nearest minor unit but not infinitely
  precise — acceptable and intended for money.

## References

- `docs/ARCHITECTURE.md` §1 (schema), §4C (rounding & minor-unit assumptions)
- `app/models.py` (`Expense` columns, CHECK constraints)
- `app/fx.py` (`get_rate`, micro-rate), `app/routes.py` (`_to_base_minor`)
</content>
