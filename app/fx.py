"""External FX rate lookup for ExpenseFlow.

Isolated ``httpx`` client so the network dependency is mockable in tests and its
failure mode is contained (``docs/ARCHITECTURE.md`` §3). :func:`get_rate`
resolves ``currency`` to base currency (INR), returning an integer *micro-rate*
(``rate * 1_000_000``, no float) together with the ISO-8601 fetch time. On any
failure — missing config, network error, timeout, bad payload, non-positive rate
— it raises :class:`FXUnavailable`; callers map that to HTTP 503 and never write
a half-converted row (§A: convert-then-insert atomically).
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

import httpx

BASE_CURRENCY: str = "INR"
_MICROS: int = 1_000_000
_TIMEOUT_SECONDS: float = 5.0
_MAX_ATTEMPTS: int = 2  # one bounded retry


class FXUnavailable(RuntimeError):
    """Raised when a live FX rate cannot be obtained for a submit.

    The caller must not persist the expense: an FX failure means 503 and no row,
    so a base amount is never stored in a bad state.
    """


def _utcnow_iso() -> str:
    """Return the current UTC time as a timezone-aware ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def get_rate(currency: str) -> tuple[int, str]:
    """Return ``(rate_micros, fetched_at_iso)`` converting ``currency`` to INR.

    INR is the base currency, so it resolves to ``1.0`` without a network call.
    Otherwise the rate is fetched from ``FX_API_URL`` (sending ``FX_API_KEY`` as a
    bearer token when set), with a timeout and one bounded retry. Rates are parsed
    with :class:`~decimal.Decimal` and quantised to micro-units — never float.

    Raises:
        FXUnavailable: on any failure to obtain a usable positive rate.
    """
    code = currency.strip().upper()
    if code == BASE_CURRENCY:
        return _MICROS, _utcnow_iso()

    url = os.getenv("FX_API_URL")
    if not url:
        raise FXUnavailable("FX_API_URL is not configured")

    params = {"base": code, "symbols": BASE_CURRENCY}
    api_key = os.getenv("FX_API_KEY")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    last_exc: Exception | None = None
    for _ in range(_MAX_ATTEMPTS):
        try:
            resp = httpx.get(
                url, params=params, headers=headers, timeout=_TIMEOUT_SECONDS
            )
            resp.raise_for_status()
            rate = Decimal(str(resp.json()["rates"][BASE_CURRENCY]))
            if rate <= 0:
                raise ValueError(f"non-positive FX rate: {rate}")
            rate_micros = int(
                (rate * _MICROS).quantize(Decimal(1), rounding=ROUND_HALF_UP)
            )
            return rate_micros, _utcnow_iso()
        except Exception as exc:  # noqa: BLE001 — any failure collapses to FXUnavailable
            last_exc = exc

    raise FXUnavailable(f"could not fetch FX rate for {code}") from last_exc
