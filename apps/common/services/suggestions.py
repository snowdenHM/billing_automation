"""Suggest what this organisation picks for this party.

Correction N3. The reader proposes, the operator corrects, and the
correction was thrown away — so the same vendor's bill arrived wrong
again next month and was fixed again by hand.

Two halves. ``remember_party_choices`` runs at verify and records what
was chosen. ``suggest_party_choices`` reads it back and is what the
detail page offers.

Three deliberate limits, each of them the difference between a help and
a hazard:

* **Offered, never written.** Nothing here fills a field. The page shows
  the value with the number of times it was picked and one control to
  take it. A field filled behind the operator's back is not re-read, so
  a wrong guess posts.
* **Only where the field is empty.** A suggestion never contradicts what
  is already on the voucher, whether the reader put it there or a person
  did.
* **Twice, and clearly ahead.** One pick is a datapoint, not a habit,
  and a tie is two habits. Both stay silent.

The fields are not listed per voucher type. They are the intersection of
``LEARNABLE`` with the fields the model actually has, because a
hand-written list per type is how the Tally config save came to drop the
parent groups: the list and the model drifted and nothing failed loudly.
"""

from __future__ import annotations

import logging
import re

from django.db.models import F

from apps.common.models import PartyFieldChoice

logger = logging.getLogger(__name__)

#: Minimum times a value must have been chosen before it is offered.
MIN_SUPPORT = 2

#: The party-dependent choices worth remembering. Amounts and dates are
#: the document's, not a habit; these are the ones an operator picks the
#: same way for the same party every time.
LEARNABLE = (
    # How the money moved, and out of which account.
    "payment_mode",
    "receipt_mode",
    "voucher",
    # Withholding: the ledger only. The Dr/Cr side carries a model
    # default, so it is never empty — and a suggestion is only ever
    # offered into an empty field, so learning it would write rows
    # nothing could ever read.
    "tds_taxes",
    # The adjustment ledgers. Each is a free pick today, with nothing
    # proposing one.
    "round_off_taxes",
    "cess_taxes",
    "discount_taxes",
    "freight_taxes",
    "other_adjustment_taxes",
    # Zoho names the same choices differently, and a voucher there is a
    # different model — so the Zoho names sit in the same list rather
    # than in a second one that would have to be kept in step.
    "paid_through_account",
    # The receipt's mirror of ``paid_through_account``, and the expense's
    # bill-level account. Both were left out when the Zoho names were
    # added, so a Zoho receipt and a Zoho expense had no learnable field
    # at all and their detail pages could only ever be offered nothing.
    # Only ``ReceiptZohoBill`` and ``ExpenseZohoBill`` carry these at
    # voucher level; the Tally and Zoho ``chart_of_accounts`` on *line*
    # models is never passed here, because the callers pass the analysed
    # bill.
    "deposit_to_account",
    "chart_of_accounts",
    "discount_account",
    "tds_tcs_id",
    "vendor_coa",
)

#: Where the party sits. Purchase, journal and payment carry a vendor;
#: sales and receipt carry a customer.
PARTY_FIELDS = ("vendor", "customer")

_PUNCT = re.compile(r"[^a-z0-9]+")


def _normalise(text) -> str:
    return " ".join(_PUNCT.sub(" ", str(text or "").lower()).split())


def _safe_id(bill):
    """The bill's id for a log line, without raising from the handler.

    ``getattr(bill, "id", ...)`` can itself raise — a broken object is
    exactly the case these handlers exist for, and a handler that
    raises would fail the verify it was written to protect.
    """
    try:
        return getattr(bill, "id", "?")
    except Exception:
        return "?"


def _model_fields(bill):
    return {f.name: f for f in bill._meta.fields}


def _party_of(bill):
    """``(key, label)`` for the bill's party, or ``(None, "")``.

    Keyed on the party's primary key where there is one: a vendor
    renamed in Tally is still the same vendor, and a memory keyed on the
    name would be lost by the rename.
    """
    fields = _model_fields(bill)
    for name in PARTY_FIELDS:
        if name not in fields:
            continue
        party = getattr(bill, name, None)
        if party is None:
            continue
        label = str(getattr(party, "name", "") or party)[:255]
        key = str(getattr(party, "pk", "") or _normalise(label))
        return (key or None), label
    return None, ""


def learnable_fields(bill):
    """The subset of ``LEARNABLE`` this model actually has."""
    fields = _model_fields(bill)
    # A TCS ledger sits in the same column; learning it would offer it
    # for TDS on the party's next bill.
    skip = "tds_taxes" if getattr(bill, "tds_tcs_type", "") == "TCS" else None
    return tuple(name for name in LEARNABLE if name in fields and name != skip)


def _read(bill, name):
    """``(value, label)`` as stored, or ``(None, "")`` when empty.

    A relation is read by its id column so the related row is not
    fetched to find out whether it is set.
    """
    field = _model_fields(bill).get(name)
    if field is None:
        return None, ""
    if field.is_relation:
        related_id = getattr(bill, field.attname, None)
        if related_id in (None, ""):
            return None, ""
        related = getattr(bill, name, None)
        label = str(getattr(related, "name", "") or related or "")[:255]
        return str(related_id), label
    raw = getattr(bill, name, None)
    if raw in (None, ""):
        return None, ""
    return str(raw)[:255], str(raw)[:255]


# ---------------------------------------------------------------------------
# Write
# ---------------------------------------------------------------------------

def remember_party_choices(bill, *, module, bill_type):
    """Record this voucher's party-dependent picks. Best effort.

    Called at verify, where the values are the operator's own: anything
    the reader proposed has either been accepted by them or replaced.

    Never allowed to fail a verify. A verify that went through must not
    be reported as failed because a memory write did, and the memory is
    an optimisation — the next verify records the same thing again.
    """
    try:
        party_key, party_label = _party_of(bill)
        if not party_key:
            return 0

        written = 0
        for name in learnable_fields(bill):
            value, label = _read(bill, name)
            if value is None:
                continue
            row, created = PartyFieldChoice.objects.get_or_create(
                organization=bill.organization,
                module=module,
                bill_type=bill_type,
                party_key=party_key,
                field=name,
                value=value,
                defaults={
                    "party_label": party_label,
                    "value_label": label,
                    "times_chosen": 1,
                },
            )
            if not created:
                # ``times_chosen`` is counted in the database rather than
                # read-then-written: two operators verifying at once
                # would otherwise each save the same count.
                PartyFieldChoice.objects.filter(pk=row.pk).update(
                    times_chosen=F("times_chosen") + 1,
                    party_label=party_label,
                    value_label=label,
                )
            written += 1
        return written
    except Exception as exc:  # pragma: no cover - never block a verify
        logger.warning(
            "Could not record party choices for %s (%s: %s)",
            _safe_id(bill), type(exc).__name__, exc,
        )
        return 0


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------

def suggest_party_choices(bill, *, module, bill_type):
    """What to offer on this voucher: ``{field: {...}}``.

    Empty when there is no party, nothing learned, or nothing learned
    clearly enough. Only fields that are empty on this voucher appear,
    so a suggestion can never argue with a value already there.
    """
    try:
        party_key, _ = _party_of(bill)
        if not party_key:
            return {}

        empty = [
            name for name in learnable_fields(bill)
            if _read(bill, name)[0] is None
        ]
        if not empty:
            return {}

        rows = PartyFieldChoice.objects.filter(
            organization=bill.organization,
            module=module,
            bill_type=bill_type,
            party_key=party_key,
            field__in=empty,
        ).order_by("field", "-times_chosen", "-last_chosen_at")

        by_field = {}
        for row in rows:
            by_field.setdefault(row.field, []).append(row)

        out = {}
        for field, candidates in by_field.items():
            best = candidates[0]
            if best.times_chosen < MIN_SUPPORT:
                continue
            runner_up = candidates[1].times_chosen if len(candidates) > 1 else 0
            if best.times_chosen <= runner_up:
                # Two habits, not one. Guessing between them is how a
                # suggestion becomes a liability.
                continue
            out[field] = {
                "value": best.value,
                "label": best.value_label or best.value,
                "times": best.times_chosen,
                "party": best.party_label,
            }
        return out
    except Exception as exc:  # pragma: no cover - a suggestion is optional
        logger.warning(
            "Could not read party choices for %s (%s: %s)",
            _safe_id(bill), type(exc).__name__, exc,
        )
        return {}
