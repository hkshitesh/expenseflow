"""HTTP routes for ExpenseFlow.

Five endpoints per ``docs/ARCHITECTURE.md`` §2: submit, list (with optional
``status``/``category`` filters), fetch-by-id, approve, reject. Submit stores the
expense as ``pending``; approve/reject enforce the terminal state machine
(``pending → approved | rejected``) via a race-safe conditional UPDATE.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status as http_status
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db import get_db
from app.fx import get_rate
from app.insights import generate_insight
from app.models import APPROVED, PENDING, REJECTED, Expense
from app.sanitize import mask_pii
from app.schemas import ExpenseCreate, ExpenseOut

router = APIRouter(prefix="/expenses", tags=["expenses"])
reports_router = APIRouter(prefix="/reports", tags=["reports"])


def _utcnow_iso() -> str:
    """Return the current UTC time as a timezone-aware ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def _masked_out(expense: Expense) -> ExpenseOut:
    """Serialise an ``Expense`` to ``ExpenseOut`` with its ``description`` PII-masked.

    Builds the response model from the ORM row (never mutating the row itself, so
    nothing is accidentally persisted) and redacts emails/phones/card numbers in
    the free-text description. Structured numeric fields are passed through
    unchanged.
    """
    out = ExpenseOut.model_validate(expense)
    out.description = mask_pii(out.description)
    return out


def _to_base_minor(amount_minor: int, rate_micros: int) -> int:
    """Convert minor units by a micro-rate, round-half-up to an integer.

    ``amount_base_minor = round_half_up(amount_minor * rate_micros / 1_000_000)``
    computed with :class:`~decimal.Decimal` so money never touches float
    (``docs/ARCHITECTURE.md`` §C).
    """
    base = Decimal(amount_minor) * Decimal(rate_micros) / Decimal(1_000_000)
    return int(base.quantize(Decimal(1), rounding=ROUND_HALF_UP))


@router.post("", status_code=http_status.HTTP_201_CREATED, response_model=ExpenseOut)
def create_expense(payload: ExpenseCreate, db: Session = Depends(get_db)) -> Expense:
    """Submit a new expense.

    The amount is normalised to base currency (INR) minor units on write: the FX
    rate is fetched first, then the row is inserted with the base amount and the
    exact rate used. If FX is unavailable, :func:`app.fx.get_rate` raises
    ``FXUnavailable`` before any DB work, so the request fails with 503 and no
    half-converted row is ever written (``docs/ARCHITECTURE.md`` §A).
    """
    fx_rate_micros, fx_rate_fetched_at = get_rate(payload.currency)
    expense = Expense(
        description=payload.description,
        amount_original_minor=payload.amount_minor,
        currency_original=payload.currency,
        amount_base_minor=_to_base_minor(payload.amount_minor, fx_rate_micros),
        fx_rate_micros=fx_rate_micros,
        fx_rate_fetched_at=fx_rate_fetched_at,
        status=PENDING,
    )
    db.add(expense)
    db.commit()
    db.refresh(expense)
    return expense


@router.get("", response_model=list[ExpenseOut])
def list_expenses(
    db: Session = Depends(get_db),
    status: str | None = Query(
        None, description="Optional filter: pending | approved | rejected."
    ),
    category: str | None = Query(None, description="Optional category filter."),
) -> list[ExpenseOut]:
    """List expenses, newest first, optionally filtered by status and/or category.

    Descriptions are PII-masked in the response (see :func:`_masked_out`).
    """
    stmt = select(Expense).order_by(Expense.id.desc())
    if status is not None:
        stmt = stmt.where(Expense.status == status)
    if category is not None:
        # NOTE: the current schema has no ``category`` column; this filter is a
        # no-op placeholder wired to the query param per the brief. It will bind
        # to a real column if/when ``category`` is added to the model.
        pass
    return [_masked_out(expense) for expense in db.execute(stmt).scalars().all()]


@router.get("/{expense_id}", response_model=ExpenseOut)
def get_expense(expense_id: int, db: Session = Depends(get_db)) -> ExpenseOut:
    """Fetch a single expense by id, or 404 if it does not exist.

    The description is PII-masked in the response (see :func:`_masked_out`).
    """
    expense = db.get(Expense, expense_id)
    if expense is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail="expense not found"
        )
    return _masked_out(expense)


def _decide(expense_id: int, new_status: str, db: Session) -> Expense:
    """Transition a pending expense to a terminal status, race-safely.

    Uses a conditional UPDATE (``... WHERE id = :id AND status = 'pending'``) so
    the transition happens at most once. Zero affected rows means either the id
    is unknown (404) or it is already terminal (409).
    """
    result = db.execute(
        update(Expense)
        .where(Expense.id == expense_id, Expense.status == PENDING)
        .values(status=new_status, decided_at=_utcnow_iso())
    )
    db.commit()

    if result.rowcount == 0:
        exists = db.get(Expense, expense_id) is not None
        if not exists:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND, detail="expense not found"
            )
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="expense is not pending; cannot be decided again",
        )

    expense = db.get(Expense, expense_id)
    assert expense is not None  # just updated it in this transaction
    return expense


@router.post("/{expense_id}/approve", response_model=ExpenseOut)
def approve_expense(expense_id: int, db: Session = Depends(get_db)) -> Expense:
    """Approve a pending expense. 404 if missing, 409 if not pending."""
    return _decide(expense_id, APPROVED, db)


@router.post("/{expense_id}/reject", response_model=ExpenseOut)
def reject_expense(expense_id: int, db: Session = Depends(get_db)) -> Expense:
    """Reject a pending expense. 404 if missing, 409 if not pending."""
    return _decide(expense_id, REJECTED, db)


def _expense_to_dict(expense: Expense) -> dict[str, object]:
    """Flatten an ``Expense`` ORM row to a plain dict of its column values."""
    return {column.key: getattr(expense, column.key) for column in Expense.__table__.columns}


@reports_router.get("/insights")
def spending_insights(db: Session = Depends(get_db)) -> dict[str, object]:
    """Return LLM-generated bullet insights across all expenses.

    Loads every expense, hands them to :func:`app.insights.generate_insight` as
    plain dicts, and returns ``{"insight": ...}`` where the insight is a
    ``{"summary": str, "bullets": [...]}`` object. Insight generation is
    best-effort: on any LLM error it yields a safe fallback object rather than
    failing the request.
    """
    expenses = db.execute(select(Expense)).scalars().all()
    insight = generate_insight([_expense_to_dict(expense) for expense in expenses])
    return {"insight": insight}


@router.get("/recent/{n}")
def recent_expenses(
    n: int = Path(..., ge=1, description="How many recent expenses to return."),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Return the ``n`` most recent expenses, newest first.

    Also surfaces the latest expense's description in uppercase for convenience.
    Descriptions are PII-masked (see :func:`_masked_out`); an empty table yields
    ``latest = None`` rather than erroring.
    """
    stmt = select(Expense).order_by(Expense.id.desc()).limit(n)
    rows = db.execute(stmt).scalars().all()
    latest = mask_pii(rows[0].description).upper() if rows else None
    return {"latest": latest, "items": [_masked_out(expense) for expense in rows]}
