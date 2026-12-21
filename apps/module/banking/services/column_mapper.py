"""Which column of a bank's export is which — guessed, then remembered.

No bank's export is hardcoded here and the operator is never asked to
retype their statement into our template. Instead: read whatever the bank
gave them, guess the four columns we need, let the operator correct the
guess once, and remember the correction against the *header signature* so
the next file with the same header row needs no mapping step.

Same two rules as ``party_defaults`` and ``item_memory``, which this is the
fourth instance of: scoped to the organisation, and a hand-made answer
(``source="manual"``) beats a learned one.
"""

from __future__ import annotations

import hashlib
import logging
import re

logger = logging.getLogger(__name__)

#: The four things a voucher cannot be built without.
REQUIRED_FIELDS = ("date", "description")
#: …plus at least one of these.
AMOUNT_FIELDS = ("deposit", "withdrawal")
FIELDS = ("date", "description", "deposit", "withdrawal")

#: Header wordings seen on Indian bank exports, most specific first. Matched
#: as substrings of the normalised header, so "Withdrawal Amt." hits
#: "withdrawal" and "Deposit Amt (INR)" hits "deposit".
_HINTS = {
    "date": ("transaction date", "txn date", "value date", "post date", "date"),
    "description": (
        "narration", "description", "particulars", "transaction remarks",
        "remarks", "details", "transaction particulars",
    ),
    "deposit": ("deposit", "credit amount", "credit amt", "cr amount", "credit", "cr"),
    "withdrawal": (
        "withdrawal", "debit amount", "debit amt", "dr amount", "withdrawl",
        "debit", "dr", "payment",
    ),
}

#: Headers that look like an amount column but are a running total.
_BALANCE = ("balance", "closing bal", "available bal")


def normalise_header(value) -> str:
    """A header cell reduced to comparable words: lowercase, no punctuation."""
    text = re.sub(r"[^a-z0-9 ]+", " ", str(value or "").lower())
    return " ".join(text.split())


def header_signature(headers) -> str:
    """A stable id for *this export shape*.

    Only the header wordings go in, in order — not the bank name, not the
    account number, not the row count. Two downloads from the same bank a
    month apart therefore carry the same signature, which is the whole
    point: the second one re-uses the first one's mapping.
    """
    joined = "|".join(normalise_header(h) for h in (headers or []))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def guess_column_map(headers) -> dict:
    """Best guess at ``{field: column_index}`` from the header row.

    A field is left out when nothing matched — the caller shows the
    operator an empty dropdown rather than a confident wrong answer.
    """
    normalised = [normalise_header(h) for h in (headers or [])]
    guess: dict[str, int] = {}
    taken: set[int] = set()

    for field in FIELDS:
        for hint in _HINTS[field]:
            for index, header in enumerate(normalised):
                if index in taken or not header:
                    continue
                if any(b in header for b in _BALANCE):
                    continue
                if hint in header:
                    guess[field] = index
                    taken.add(index)
                    break
            if field in guess:
                break
    return guess


def validate_column_map(column_map, header_count):
    """Return an error string, or ``None`` when the mapping is usable."""
    if not isinstance(column_map, dict):
        return "Column mapping must be an object of field -> column index."

    cleaned = {}
    for field in FIELDS:
        raw = column_map.get(field)
        if raw is None or raw == "":
            continue
        try:
            index = int(raw)
        except (TypeError, ValueError):
            return f"Column for '{field}' is not a column number."
        if not (0 <= index < header_count):
            return f"Column for '{field}' is outside the statement's columns."
        cleaned[field] = index

    missing = [f for f in REQUIRED_FIELDS if f not in cleaned]
    if missing:
        return f"Tell us which column is the {' and the '.join(missing)}."
    if not any(f in cleaned for f in AMOUNT_FIELDS):
        return "Tell us which column is the Deposit or the Withdrawal."
    return None


def clean_column_map(column_map) -> dict:
    """``column_map`` with only known fields and integer indexes."""
    out = {}
    for field in FIELDS:
        raw = (column_map or {}).get(field)
        if raw is None or raw == "":
            continue
        try:
            out[field] = int(raw)
        except (TypeError, ValueError):
            continue
    return out


def recall_column_map(*, organization, signature):
    """The remembered ``BankColumnMapping`` for this export shape, or None."""
    if not (organization and signature):
        return None
    try:
        from ..models import BankColumnMapping

        return (
            BankColumnMapping.objects
            .filter(organization=organization, header_signature=signature)
            .select_related("bank_ledger")
            .first()
        )
    except Exception as exc:
        logger.warning("Could not recall bank column mapping (%s)", exc)
        return None


def remember_column_map(*, organization, signature, headers, column_map,
                        bank_ledger=None, source=None):
    """Record what this export shape's columns mean. Never raises.

    Failing to learn is not a reason to fail an analysis the operator
    asked for, so every path here swallows and logs — the mapping the
    caller just used is already on the statement either way.
    """
    if not (organization and signature and column_map):
        return None
    try:
        from django.db.models import F
        from ..models import BankColumnMapping

        source = source or BankColumnMapping.Source.MANUAL
        cleaned = clean_column_map(column_map)
        sample = " | ".join(str(h or "") for h in (headers or []))[:2000]

        existing = BankColumnMapping.objects.filter(
            organization=organization, header_signature=signature,
        ).first()

        if existing is None:
            return BankColumnMapping.objects.create(
                organization=organization,
                header_signature=signature,
                header_sample=sample,
                bank_ledger=bank_ledger,
                column_map=cleaned,
                source=source,
            )

        # A learned answer never overwrites one the operator set by hand.
        if (existing.source == BankColumnMapping.Source.MANUAL
                and source != BankColumnMapping.Source.MANUAL):
            BankColumnMapping.objects.filter(pk=existing.pk).update(
                hit_count=F("hit_count") + 1,
            )
            existing.refresh_from_db()
            return existing

        updates = {"hit_count": F("hit_count") + 1, "header_sample": sample}
        if cleaned != existing.column_map:
            updates["column_map"] = cleaned
        if bank_ledger is not None:
            updates["bank_ledger"] = bank_ledger
        if source == BankColumnMapping.Source.MANUAL:
            updates["source"] = source
        BankColumnMapping.objects.filter(pk=existing.pk).update(**updates)
        existing.refresh_from_db()
        return existing
    except Exception as exc:
        logger.warning("Could not remember bank column mapping (%s)", exc)
        return None


def resolve_column_map(*, organization, headers, supplied=None):
    """The mapping to read a statement with, and where it came from.

    Precedence, which is the whole feature: what the operator just said,
    then what they said last time about this export shape, then a guess.
    """
    signature = header_signature(headers)
    if supplied:
        cleaned = clean_column_map(supplied)
        if cleaned:
            return cleaned, "supplied", signature

    remembered = recall_column_map(organization=organization, signature=signature)
    if remembered is not None and remembered.column_map:
        return clean_column_map(remembered.column_map), "remembered", signature

    return guess_column_map(headers), "guessed", signature
