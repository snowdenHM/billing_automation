"""The same money reaching Tally twice, once from each new feed.

Four of the six invoices in the client's own GSTR-2A sample are bank
charges. Our bank charges us, so the charge is an invoice in 2A *and* a
withdrawal in the statement of the very account it was taken from. Import
both and the expense is booked twice: one journal entry from the 2A sheet,
one payment voucher from the statement. Both vouchers balance, so nothing
downstream notices — the same shape as every other bug in this area.

This does not block either side. It cannot: two identical charges on one
day are ordinary, and a feed that refuses real work is worse than one that
double-posts visibly. It marks the pair, on both screens, and leaves the
call to the operator.

A match needs the amount to agree to the paisa, the dates to fall inside
``WINDOW_DAYS`` of one another, and one positive reason to believe the two
rows are the same counterparty:

* the statement row already points at the 2A supplier's own ledger;
* the supplier's name appears in the narration;
* the supplier is the bank whose statement this is — the bank-charge case.

Amount and date alone are deliberately not enough. Round figures repeat.
"""

from __future__ import annotations

import logging
from datetime import timedelta

logger = logging.getLogger(__name__)

#: An invoice is dated when it is raised; the bank takes the money within
#: a few days either side. Wider than this and unrelated rows of the same
#: amount start pairing up.
WINDOW_DAYS = 7

#: Below this many characters a name matches by accident. Same threshold,
#: and the same reasoning, as the narration matcher next door.
MIN_NAME_LENGTH = 5


def _normalise(text):
    import re

    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", str(text or "").lower()).split())


def _reason(row_supplier, row_vendor_ledger_id, txn):
    """Why these two rows are the same money, or None."""
    supplier = _normalise(row_supplier)
    if row_vendor_ledger_id and txn.ledger_id == row_vendor_ledger_id:
        return "same supplier ledger"
    if len(supplier) >= MIN_NAME_LENGTH and supplier in _normalise(txn.description):
        return "supplier named in the narration"
    bank = _normalise(getattr(txn.bank_ledger, "name", ""))
    if len(bank) >= MIN_NAME_LENGTH and supplier and (bank in supplier or supplier in bank):
        return "charged by this bank"
    return None


def _invoices_from_rows(rows):
    """One entry per invoice: the rate lines of an invoice share a total."""
    invoices = {}
    for row in rows:
        if not row.invoice_key or not row.invoice_date or row.invoice_value <= 0:
            continue
        invoices.setdefault(row.invoice_key, {
            "date": row.invoice_date,
            "value": row.invoice_value,
            "supplier": row.supplier_name,
            "vendor_ledger_id": row.vendor_ledger_id,
            "number": row.invoice_number,
            "row_ids": [],
        })["row_ids"].append(row.id)
    return invoices


def _transactions_in_range(organization, first, last):
    from apps.module.banking.models import BankTransaction

    return list(
        BankTransaction.objects
        .filter(
            organization=organization,
            txn_date__gte=first - timedelta(days=WINDOW_DAYS),
            txn_date__lte=last + timedelta(days=WINDOW_DAYS),
            withdrawal__gt=0,
        )
        .select_related("bank_ledger", "statement")
    )


def bank_duplicate_notes(organization, rows):
    """``{gst2a_row_id: note}`` for 2A rows a statement already carries."""
    try:
        invoices = _invoices_from_rows(rows)
        if not invoices:
            return {}
        dates = [inv["date"] for inv in invoices.values()]
        transactions = _transactions_in_range(organization, min(dates), max(dates))
        if not transactions:
            return {}

        notes = {}
        for invoice in invoices.values():
            for txn in transactions:
                if txn.withdrawal != invoice["value"]:
                    continue
                if abs((txn.txn_date - invoice["date"]).days) > WINDOW_DAYS:
                    continue
                why = _reason(invoice["supplier"], invoice["vendor_ledger_id"], txn)
                if not why:
                    continue
                state = "already synced" if txn.tally_synced else "not yet synced"
                note = (
                    f"Also in the {txn.bank_ledger.name} statement on "
                    f"{txn.txn_date:%d-%m-%Y} ({why}, {state})"
                )
                for row_id in invoice["row_ids"]:
                    notes[row_id] = note
                break
        return notes
    except Exception as exc:
        logger.warning("Cross-posting check (2A side) failed: %s", exc)
        return {}


def gst2a_duplicate_notes(organization, transactions):
    """``{bank_transaction_id: note}`` for statement rows 2A already carries."""
    try:
        from apps.module.gst2a.models import Gst2ARow

        dated = [
            txn for txn in transactions
            if txn.txn_date and txn.withdrawal and txn.withdrawal > 0
        ]
        if not dated:
            return {}
        dates = [txn.txn_date for txn in dated]
        rows = list(
            Gst2ARow.objects
            .filter(
                organization=organization,
                invoice_date__gte=min(dates) - timedelta(days=WINDOW_DAYS),
                invoice_date__lte=max(dates) + timedelta(days=WINDOW_DAYS),
            )
            .select_related("vendor_ledger")
        )
        invoices = _invoices_from_rows(rows)
        if not invoices:
            return {}

        posted = set(
            Gst2ARow.objects
            .filter(organization=organization, expense_bill__isnull=False)
            .values_list("invoice_key", flat=True)
        )

        notes = {}
        for txn in dated:
            for key, invoice in invoices.items():
                if invoice["value"] != txn.withdrawal:
                    continue
                if abs((txn.txn_date - invoice["date"]).days) > WINDOW_DAYS:
                    continue
                why = _reason(invoice["supplier"], invoice["vendor_ledger_id"], txn)
                if not why:
                    continue
                state = "already a journal entry" if key in posted else "not yet posted"
                notes[txn.id] = (
                    f"Also in GSTR-2A as invoice {invoice['number']} "
                    f"({why}, {state})"
                )
                break
        return notes
    except Exception as exc:
        logger.warning("Cross-posting check (banking side) failed: %s", exc)
        return {}
