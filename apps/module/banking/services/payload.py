"""The Tally payload for a batch of bank transactions.

Same dialect as every other feed in this product, confirmed with the
connector developer: a flat ``<ledgers>`` collection, each entry carrying a
**positive amount and an explicit ``debit_or_credit``**. The side never
comes from the sign of the number — a sign-carrying payload is the one
thing the connector does not read.

The XML serializer itself is shared and untouched: ``_sync_data_to_xml``
is imported from the purchase feed, not re-implemented. One envelope
carries N vouchers, which is what makes this a batch.

Sides, per voucher type:

* **Receipt** (money in) — bank DEBIT; the ledger that explains the money
  CREDIT, with GST credited alongside it.
* **Payment** (money out) — bank CREDIT; the expense/party ledger DEBIT,
  with GST debited alongside it.
* **Contra** (own account to own account) — the account that lost the
  money CREDIT, the one that gained it DEBIT. No GST: a transfer between
  your own accounts is not a supply, so a Contra's ``<ledgers>`` has
  exactly two entries.
"""

from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.utils import timezone

from apps.module.tally.views.vendor_bills import (
    _clean_tally_text,
    _ledger_parent_name,
)

logger = logging.getLogger(__name__)

Q2 = Decimal("0.01")


def _money(value):
    if value in (None, ""):
        return Decimal("0.00")
    try:
        return Decimal(str(value)).quantize(Q2)
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0.00")


def _fmt(value):
    return f"{_money(value):.2f}"


def _entry(amount, ledger, debit_or_credit, rate=None):
    """One ``<ledger>`` row: positive amount, explicit side."""
    row = {
        "amount": _fmt(abs(_money(amount))),
        "ledger": _clean_tally_text(getattr(ledger, "name", "") or ""),
        "parent": _ledger_parent_name(ledger),
        "debit_or_credit": debit_or_credit,
    }
    if rate:
        row["rate"] = rate
    return row


def _gst_rate_label(txn):
    rate = str(txn.gst_rate or "").strip()
    if not rate:
        return None
    return rate if rate.endswith("%") else f"{rate}%"


def prepare_transaction_sync_data(txn, organization):
    """Build one voucher's payload dict. Raises ``ValueError`` if unusable."""
    if txn.ledger_id is None:
        raise ValueError("Pick a ledger for this transaction before syncing.")

    bank = txn.bank_ledger
    counter = txn.ledger
    bank_amount = _money(txn.deposit) or _money(txn.withdrawal)
    if not bank_amount:
        raise ValueError("This transaction has no amount.")

    is_contra = txn.voucher_type == "Contra"
    into_bank = bool(_money(txn.deposit))

    ledgers = []
    if is_contra:
        # The statement's own account is the one the money moved on; the
        # picked ledger is the other side. No GST on a Contra, and so no
        # nil ``<ledgers>`` risk either — there are always exactly two.
        ledgers.append(_entry(bank_amount, bank, "debit" if into_bank else "credit"))
        ledgers.append(_entry(bank_amount, counter, "credit" if into_bank else "debit"))
    else:
        bank_side = "debit" if into_bank else "credit"
        line_side = "credit" if into_bank else "debit"
        ledgers.append(_entry(bank_amount, bank, bank_side))

        if txn.enable_gst:
            rate = _gst_rate_label(txn)
            taxable = _money(txn.taxable_value)
            gst_total = _money(txn.igst) + _money(txn.cgst) + _money(txn.sgst)
            if not taxable:
                taxable = bank_amount - gst_total
            if taxable <= 0:
                raise ValueError(
                    "Taxable value must be less than the bank amount once GST is added."
                )
            ledgers.append(_entry(taxable, counter, line_side))
            for amount, tax_ledger in (
                (txn.igst, txn.igst_ledger),
                (txn.cgst, txn.cgst_ledger),
                (txn.sgst, txn.sgst_ledger),
            ):
                if not _money(amount):
                    continue
                if tax_ledger is None:
                    raise ValueError("Pick a ledger for every GST amount before syncing.")
                ledgers.append(_entry(amount, tax_ledger, line_side, rate=rate))
        else:
            ledgers.append(_entry(bank_amount, counter, line_side))

    # Balance guard, as on the receipt and payment feeds: Tally rejects an
    # unbalanced voucher with a generic import failure that is very hard to
    # trace from its side, so it fails here instead.
    debits = sum(_money(e["amount"]) for e in ledgers if e["debit_or_credit"] == "debit")
    credits = sum(_money(e["amount"]) for e in ledgers if e["debit_or_credit"] == "credit")
    if debits != credits:
        raise ValueError(
            f"Unbalanced voucher: debits ₹{debits:.2f} vs credits ₹{credits:.2f}. "
            "Check the taxable value and the GST amounts."
        )

    base = (getattr(settings, "SITE_URL", "https://billmunshi.com") or "").rstrip("/")
    notes = f"{txn.voucher_type} voucher entered via BillMunshi {base}/tally/banking/transactions"

    return {
        "id": str(txn.id),
        "bill_no": txn.statement.statement_name or "",
        "bill_date": txn.txn_date.strftime("%d-%m-%Y") if txn.txn_date else None,
        # Queueing stamps ``voucher_date``. A row without one was queued
        # before the column existed and keeps the statement's date.
        "voucher_date": (
            txn.voucher_date or txn.txn_date or timezone.localdate()
        ).strftime("%d-%m-%Y"),
        "voucher_type": txn.voucher_type,
        "company": getattr(organization, "name", "") or str(organization.id),
        "total_amount": _fmt(bank_amount),
        "notes": notes,
        "narration": _clean_tally_text(txn.description or ""),
        "ledgers": ledgers,
    }


def build_batch_payload(transactions, organization):
    """``(xml, included, skipped)`` for a whole batch of transactions.

    One ``<data>`` envelope with one ``<bill>`` per voucher — the batch the
    connector asked for. A transaction that cannot be built is left out and
    reported rather than shipped broken.
    """
    from apps.module.tally.views.vendor_bills import _sync_data_to_xml

    bills_data = []
    included = []
    skipped = []
    for txn in transactions:
        try:
            bills_data.append(prepare_transaction_sync_data(txn, organization))
            included.append(txn)
        except ValueError as exc:
            skipped.append({"id": str(txn.id), "reason": str(exc)})
            logger.warning("Skipping bank transaction %s: %s", txn.id, exc)
    return _sync_data_to_xml(bills_data), included, skipped
