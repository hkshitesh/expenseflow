"""Streamlit front-end for the ExpenseFlow API.

A thin UI over the FastAPI service: submit an expense, browse existing expenses
in a table with clear status labels and rupee-formatted amounts, and generate
LLM spending insights. The API base URL is read from the ``API_BASE`` environment
variable (default ``http://127.0.0.1:8000``). Every call goes through ``httpx``;
connection failures and API errors are shown as a friendly message instead of a
traceback.

Run with::

    API_BASE=http://127.0.0.1:8000 streamlit run ui/app.py
"""

from __future__ import annotations

import os

import httpx
import streamlit as st

API_BASE: str = os.getenv("API_BASE", "http://127.0.0.1:8000")
TIMEOUT_SECONDS: float = 10.0
CURRENCIES: list[str] = ["INR", "USD", "EUR", "GBP", "JPY"]

# Human-friendly labels for the terminal state machine (pending -> approved|rejected).
STATUS_LABELS: dict[str, str] = {
    "pending": "🟡 Pending",
    "approved": "🟢 Approved",
    "rejected": "🔴 Rejected",
}


def status_label(status: str) -> str:
    """Map a raw API status to a clear, human-readable label."""
    return STATUS_LABELS.get(status, status.capitalize())


def format_rupees(minor: int) -> str:
    """Format integer minor units (paise) as rupees with two decimals.

    Display only — the stored/wire value stays an integer count of minor units;
    this affects presentation, not the data.
    """
    return f"₹{minor / 100:,.2f}"


def format_amount(minor: int, currency: str) -> str:
    """Format an original-currency amount (minor units) as two decimals + code."""
    return f"{minor / 100:,.2f} {currency}"


def _error_detail(resp: httpx.Response) -> str:
    """Best-effort human-readable message from a non-2xx API response."""
    try:
        detail = resp.json().get("detail", resp.text)
    except ValueError:
        return resp.text or resp.reason_phrase
    if isinstance(detail, list):  # 422 validation errors
        return "; ".join(
            f"{'.'.join(str(p) for p in item.get('loc', []))}: {item.get('msg', '')}"
            for item in detail
        )
    return str(detail)


def call_api(method: str, path: str, **kwargs: object) -> tuple[bool, object]:
    """Call the API and return ``(ok, data_or_error_message)``.

    Never raises and never renders — the caller decides how to show the result,
    so it works both for inline error display and for the submit flow that stashes
    a message across a rerun. On a connection failure or 4xx/5xx response, ``ok``
    is ``False`` and the second item is a friendly message string.
    """
    try:
        with httpx.Client(base_url=API_BASE, timeout=TIMEOUT_SECONDS) as client:
            resp = client.request(method, path, **kwargs)
    except httpx.RequestError:
        return False, (
            f"Couldn't reach the ExpenseFlow API at {API_BASE}. Is the server "
            "running? Start it with `python -m uvicorn app.main:app --reload`."
        )
    if resp.is_error:
        return False, f"API returned {resp.status_code}: {_error_detail(resp)}"
    try:
        return True, resp.json()
    except ValueError:
        return True, None


def _show_flash() -> None:
    """Display and clear a one-shot message stashed before a rerun."""
    flash = st.session_state.pop("flash", None)
    if flash:
        level, text = flash
        getattr(st, level)(text)


def render_submit_form() -> None:
    """Render the 'new expense' form; POST on submit, disabling the button in flight.

    Two-phase pattern so the disabled state is actually visible: the click flips a
    ``submit_in_flight`` flag and reruns, so the button re-renders disabled; the
    next run performs the request while that disabled button is on screen, then
    reruns to re-enable it and flash the result.
    """
    st.header("Submit an expense")
    in_flight: bool = st.session_state.get("submit_in_flight", False)

    with st.form("submit_expense"):
        amount = st.number_input(
            "Amount (₹)", min_value=0.0, value=0.0, step=1.0, format="%.2f", key="amount"
        )
        currency = st.selectbox("Currency", CURRENCIES, key="currency")
        category = st.text_input("Category", placeholder="e.g. travel", key="category")
        description = st.text_input(
            "Description", placeholder="What was it for?", key="description"
        )
        submitted = st.form_submit_button(
            "Submitting…" if in_flight else "Submit expense", disabled=in_flight
        )

    # Phase 1: validate the click, then flip to in-flight and rerun to show disabled.
    if submitted and not in_flight:
        if amount <= 0:
            st.warning("Amount must be greater than zero.")
            return
        if not description.strip():
            st.warning("Please enter a description.")
            return
        st.session_state.submit_in_flight = True
        st.rerun()

    # Phase 2: the button is disabled above — perform the request, then rerun.
    if in_flight:
        payload = {
            "description": description.strip(),
            "amount_minor": int(round(amount * 100)),  # rupees -> paise
            "currency": currency,
            # NOTE: the API has no category column yet, so this is accepted but
            # not stored. Kept so the UI is ready when the field is added.
            "category": category.strip(),
        }
        ok, data = call_api("POST", "/expenses", json=payload)
        st.session_state.submit_in_flight = False
        if ok:
            st.session_state.flash = (
                "success",
                f"Created expense #{data['id']} — {status_label(data['status'])}.",
            )
        else:
            st.session_state.flash = ("error", data)
        st.rerun()


def render_expense_list() -> None:
    """Fetch ``/expenses`` and render the results as a table."""
    st.header("Expenses")
    st.button("Refresh")  # any click reruns the script, re-fetching below

    ok, expenses = call_api("GET", "/expenses")
    if not ok:
        st.error(expenses)
        return
    if not expenses:
        st.info("No expenses yet. Submit one above to get started.")
        return

    table = [
        {
            "ID": e["id"],
            "Description": e["description"],
            "Amount": format_amount(e["amount_original_minor"], e["currency_original"]),
            "Base": format_rupees(e["amount_base_minor"]),
            "Status": status_label(e["status"]),
            "Submitted": e["created_at"],
        }
        for e in expenses
    ]
    st.dataframe(table, width="stretch", hide_index=True)


def render_insights() -> None:
    """Render a button that calls ``/reports/insights`` and shows the result."""
    st.header("Insights")
    if not st.button("Generate insights"):
        return

    with st.spinner("Asking the model for insights…"):
        ok, result = call_api("GET", "/reports/insights")
    if not ok:
        st.error(result)
        return

    insight = result.get("insight", {}) if isinstance(result, dict) else {}
    summary = insight.get("summary", "")
    bullets = insight.get("bullets", [])

    if summary:
        st.subheader("Summary")
        st.write(summary)
    if bullets:
        st.subheader("Highlights")
        for bullet in bullets:
            st.markdown(f"- {bullet}")
    if not summary and not bullets:
        st.info("No insights were returned.")


def main() -> None:
    """Compose the page: title, caption, submit form, expense table, insights."""
    st.set_page_config(page_title="ExpenseFlow", page_icon="💸")
    st.title("💸 ExpenseFlow")
    st.caption(
        f"Submit expenses, track approvals, and generate spending insights "
        f"· connected to {API_BASE}"
    )

    _show_flash()
    render_submit_form()
    st.divider()
    render_expense_list()
    st.divider()
    render_insights()


main()
