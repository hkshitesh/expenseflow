"""PII redaction helpers for ExpenseFlow.

Free-text fields (notably an expense ``description``) can carry personal data —
email addresses, phone numbers, card/account numbers. :func:`mask_pii` replaces
those with typed placeholders (``[EMAIL]``, ``[PHONE]``, ``[CARD]``) using
compiled regular expressions, and :func:`mask_expense` applies that masking to
an expense record's ``description`` only, leaving structured numeric fields such
as ``amount_base_minor`` untouched.

The redaction is heuristic and best-effort — appropriate for logs and for the
untrusted text handed to the LLM in :mod:`app.insights`, not a guarantee of
complete de-identification.
"""

from __future__ import annotations

import re

# Order matters: emails are masked first (they may embed digits), then long
# card/account runs (>=13 digits), then shorter phone-like sequences. Masking
# cards before phones stops a 16-digit card being mis-tagged as a phone number.

# Standard email shape: local-part @ domain . tld.
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

# 13-19 digits, optionally split into groups by a single space or hyphen —
# the length range that looks like a payment card or long account number.
_CARD_RE = re.compile(r"\b\d(?:[ -]?\d){12,18}\b")

# Phone-like run: optional leading + and/or parenthesised group, then 6+ more
# digit/separator characters ending in a digit. Bounded by non-digits so it
# won't grab a fragment of a longer number.
_PHONE_RE = re.compile(r"(?<!\d)\+?\(?\d[\d\s.\-()]{5,20}\d(?!\d)")


def mask_pii(text: str) -> str:
    """Return ``text`` with emails, phone numbers, and card/account numbers redacted.

    Each match is replaced by a typed placeholder: ``[EMAIL]``, ``[CARD]``, or
    ``[PHONE]``. Substitutions run in that fixed order so overlapping patterns
    resolve to the most specific tag.
    """
    text = _EMAIL_RE.sub("[EMAIL]", text)
    text = _CARD_RE.sub("[CARD]", text)
    text = _PHONE_RE.sub("[PHONE]", text)
    return text


def mask_expense(expense: dict) -> dict:
    """Return a shallow copy of ``expense`` with its ``description`` PII-masked.

    Only the free-text ``description`` is masked; structured numeric fields such
    as ``amount_base_minor`` are copied through unchanged. A missing or
    non-string ``description`` is left as-is.
    """
    masked = dict(expense)
    description = masked.get("description")
    if isinstance(description, str):
        masked["description"] = mask_pii(description)
    return masked
