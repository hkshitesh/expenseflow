"""SQLAlchemy ORM models for ExpenseFlow.

Defines the ``Expense`` table exactly as specified in ``docs/ARCHITECTURE.md``:
money is stored as integer minor units (paise), amounts are normalised to a base
currency on write, and ``status`` is a terminal state machine backed by a DB-level
CHECK constraint.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, validates

from app.db import Base

# The only legal values for ``Expense.status``. Kept here so routes and schemas
# can import a single source of truth.
PENDING: str = "pending"
APPROVED: str = "approved"
REJECTED: str = "rejected"
ALLOWED_STATUSES: frozenset[str] = frozenset({PENDING, APPROVED, REJECTED})


def _utcnow_iso() -> str:
    """Return the current UTC time as an ISO-8601 string (timezone-aware)."""
    return datetime.now(timezone.utc).isoformat()


class Expense(Base):
    """A single submitted expense, converted to base currency on write.

    Invariants (enforced at the DB layer via ``__table_args__``):

    * ``amount_original_minor`` is a positive integer count of minor units.
    * ``amount_base_minor`` is never null — a row cannot exist unconverted.
    * ``status`` is one of :data:`ALLOWED_STATUSES`, defaulting to ``pending``.
    """

    __tablename__ = "expenses"

    __table_args__ = (
        CheckConstraint(
            "amount_original_minor > 0",
            name="ck_expenses_amount_original_positive",
        ),
        CheckConstraint(
            "amount_base_minor >= 0",
            name="ck_expenses_amount_base_nonnegative",
        ),
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected')",
            name="ck_expenses_status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    description: Mapped[str] = mapped_column(String, nullable=False)

    # Amount as submitted, in minor units (paise/cents) of the original currency.
    amount_original_minor: Mapped[int] = mapped_column(Integer, nullable=False)

    # ISO-4217 3-letter code of the submitted currency (e.g. "USD").
    currency_original: Mapped[str] = mapped_column(String(3), nullable=False)

    # Amount normalised to base (INR) minor units, computed on write. NOT NULL:
    # a half-converted row can never persist.
    amount_base_minor: Mapped[int] = mapped_column(Integer, nullable=False)

    # The exact FX rate used, stored as rate * 1_000_000 (integer, no float).
    fx_rate_micros: Mapped[int] = mapped_column(Integer, nullable=False)

    # When that rate was obtained (ISO-8601 string).
    fx_rate_fetched_at: Mapped[str] = mapped_column(String, nullable=False)

    # Terminal state machine: pending -> approved | rejected.
    status: Mapped[str] = mapped_column(
        String,
        nullable=False,
        default=PENDING,
        server_default=PENDING,
    )

    # Submit timestamp; defaults to now (ISO-8601 string).
    created_at: Mapped[str] = mapped_column(
        String,
        nullable=False,
        default=_utcnow_iso,
    )

    # Set once when approved/rejected; null while pending.
    decided_at: Mapped[str | None] = mapped_column(String, nullable=True)

    @validates("status")
    def _validate_status(self, key: str, value: str) -> str:
        """Reject illegal status values in Python before they reach the DB.

        The DB CHECK constraint is the ultimate backstop; this gives a clearer,
        earlier error (and works even against backends without CHECK support).
        """
        if value not in ALLOWED_STATUSES:
            raise ValueError(
                f"invalid status {value!r}; must be one of {sorted(ALLOWED_STATUSES)}"
            )
        return value

    def __repr__(self) -> str:
        return (
            f"<Expense id={self.id} status={self.status!r} "
            f"amount_base_minor={self.amount_base_minor} "
            f"currency_original={self.currency_original!r}>"
        )
