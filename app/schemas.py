"""Pydantic v2 request/response models for ExpenseFlow.

These are the wire contracts for the API and mirror the ORM in ``app/models.py``
and the table in ``docs/ARCHITECTURE.md``. Money crosses the wire as integer
minor units (paise/cents) — never float. Currency codes are validated as
ISO-4217 3-letter codes.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models import ALLOWED_STATUSES


class ExpenseCreate(BaseModel):
    """Payload to submit a new expense (amount in minor units of ``currency``).

    Maps to the ORM's ``amount_original_minor`` / ``currency_original`` columns;
    the request uses the shorter ``amount_minor`` / ``currency`` names per the
    brief in ``docs/ARCHITECTURE.md`` §2.
    """

    description: str = Field(..., min_length=1, description="Free-text description.")
    amount_minor: int = Field(
        ...,
        gt=0,
        description="Amount in integer minor units (paise/cents); must be positive.",
    )
    currency: str = Field(..., description="ISO-4217 3-letter currency code, e.g. USD.")

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        """Normalise to upper-case and require exactly three ASCII letters."""
        code = value.strip().upper()
        if len(code) != 3 or not code.isalpha() or not code.isascii():
            raise ValueError("currency must be a 3-letter ISO-4217 code, e.g. 'USD'")
        return code


class ExpenseOut(BaseModel):
    """Full representation of a stored expense (the ``expenses`` row shape)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    description: str
    amount_original_minor: int = Field(
        ..., description="Submitted amount in minor units of the original currency."
    )
    currency_original: str = Field(..., description="ISO-4217 3-letter source currency.")
    amount_base_minor: int = Field(
        ..., description="Amount normalised to base currency (INR) minor units."
    )
    fx_rate_micros: int = Field(
        ..., description="FX rate used, stored as rate * 1_000_000 (integer)."
    )
    fx_rate_fetched_at: str = Field(..., description="ISO-8601 time the rate was obtained.")
    status: str = Field(..., description=f"One of: {sorted(ALLOWED_STATUSES)}.")
    created_at: str = Field(..., description="ISO-8601 submit timestamp.")
    decided_at: str | None = Field(
        None, description="ISO-8601 decision time; null while pending."
    )
