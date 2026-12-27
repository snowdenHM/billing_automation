"""Send GSTR-2A invoices to Tally in bulk, straight from the grid.

One invoice is one voucher, so everything here works on whole invoices:
picking one rate line picks all of them. An invoice with no voucher yet
gets one first, then it goes through the same gates the voucher's own
Verify and Sync buttons apply, and into the same feed.
"""

from __future__ import annotations

import logging
from decimal import Decimal

from django.db import transaction

from apps.common.models import BillActivity
from apps.common.services import approval as approval_service
from apps.common.services.activity import record_activity
from apps.common.services.suggestions import remember_party_choices
from apps.module.tally.trash import purge_bill, trash_blocked_reason

from .models import Gst2ARow
from .services import create_vouchers

logger = logging.getLogger(__name__)

ZERO = Decimal("0")

#: What the purchase feed writes for an amount with no ledger behind it.
NO_LEDGER = "No Tax Ledger"

#: Row link -> the name the suggestion memory keeps that voucher under.
_MEMORY_KEYS = {"vendor_bill": "vendor", "payment_bill": "payment", "expense_bill": "expense"}


def whole_invoices(organization, row_ids):
    """The rows of every invoice *row_ids* touches, grouped by voucher."""
    keys = Gst2ARow.objects.filter(
        organization=organization, id__in=row_ids,
    ).values("invoice_key")
    rows = (
        Gst2ARow.objects
        .filter(organization=organization, invoice_key__in=keys)
        .select_related(
            "source_import", "vendor_ledger", "expense_ledger", "payment_ledger",
            "igst_ledger", "cgst_ledger", "sgst_ledger",
            "expense_bill", "vendor_bill", "payment_bill",
        )
    )
    groups = {}
    for row in rows:
        groups.setdefault((row.invoice_key, row.bill and row.bill.pk), []).append(row)
    return list(groups.values())


def missing_ledgers(rows):
    """Names of the ledgers still to be picked before this invoice can post."""
    missing = []
    for row in rows:
        wanted = [
            ("vendor ledger", row.vendor_ledger_id),
            ("expense ledger", row.expense_ledger_id),
        ]
        if row.voucher_type == Gst2ARow.VoucherType.PAYMENT:
            wanted.append(("bank ledger", row.payment_ledger_id))
        wanted += [
            (f"{tax.upper()} ledger", getattr(row, f"{tax}_ledger_id"))
            for tax in ("igst", "cgst", "sgst") if getattr(row, tax)
        ]
        missing += [name for name, ledger_id in wanted if not ledger_id]
    return list(dict.fromkeys(missing))


def blocking_reason(rows):
    """Why this invoice cannot be sent yet, or ``None``."""
    bill = rows[0].bill
    if bill is None:
        missing = missing_ledgers(rows)
        return f"Pick the {', '.join(missing)}." if missing else None
    if bill.is_deleted:
        return "Its voucher is in Trash. Restore it, or move the row to Draft."
    if bill.tally_synced:
        return "Already in Tally."
    return _voucher_problem(bill, bill.analysed_headers.first(), rows[0].organization)


def _voucher_problem(bill, analyzed_bill, organization):
    """What the voucher's own Sync would refuse it for, or ``None``."""
    if analyzed_bill is None:
        return "The voucher has not been analysed yet."
    if analyzed_bill.vendor_id is None:
        return "Pick the vendor on the voucher."

    kind = bill._meta.model_name
    try:
        if kind == "tallypaymentbill":
            from apps.module.tally.views.payment_bills import prepare_payment_sync_data
            if analyzed_bill.payment_mode_id is None:
                return "Pick the bank ledger on the voucher."
            prepared = prepare_payment_sync_data(analyzed_bill, organization)
        elif kind == "tallyexpensebill":
            from apps.module.tally.views.expense_bills import prepare_expense_sync_data
            prepared = prepare_expense_sync_data(analyzed_bill, organization)
        else:
            from apps.module.tally.reverse_charge import purchase_rcm_blockers
            from apps.module.tally.views.vendor_bills import prepare_sync_data
            reasons = purchase_rcm_blockers(analyzed_bill, organization)
            if reasons:
                return " ".join(reasons)
            prepared = prepare_sync_data(analyzed_bill, organization)
    except ValueError as exc:
        return str(exc)

    if prepared.get("dropped"):
        return "; ".join(prepared["dropped"])
    ledgers = prepared["data"]["ledgers"]
    if any(entry["ledger"] == NO_LEDGER for entry in ledgers):
        return "An amount on the voucher has no ledger. Open it and pick one."
    # The journal feed does not check this itself.
    if kind == "tallyexpensebill":
        gap = sum(
            Decimal(e["amount"]) * (1 if e["debit_or_credit"] == "debit" else -1)
            for e in ledgers
        )
        if gap:
            return f"Debit and credit differ by {abs(gap)}. Open the voucher to correct it."
    return None


def _queue(rows, organization, user):
    """Put one invoice in Tally's queue. Returns why not, or ``None``."""
    # Locked and read again: a second click must find the voucher the
    # first one made.
    rows = list(
        Gst2ARow.objects.select_for_update(of=("self",))
        .filter(pk__in=[r.pk for r in rows]).order_by("rate")
    )
    reason = blocking_reason(rows)
    if reason:
        return reason

    if rows[0].bill is None:
        failed = create_vouchers(organization, rows, user=user)["failed"]
        if failed:
            return f"Could not create the voucher: {failed[0]['error']}"
        for row in rows:
            row.refresh_from_db()
        # A voucher with a problem is kept: that is where it is corrected.
        reason = blocking_reason(rows)
        if reason:
            return reason

    bill = rows[0].bill
    status = type(bill).BillStatus
    if bill.status not in (status.VERIFIED, status.SYNCED):
        bill.status = status.VERIFIED
        bill.save(update_fields=["status"])
        link = next(name for name in _MEMORY_KEYS if getattr(rows[0], f"{name}_id"))
        remember_party_choices(
            bill.analysed_headers.first(), module="tally", bill_type=_MEMORY_KEYS[link],
        )
        record_activity(
            bill, BillActivity.Action.VERIFIED,
            actor=user, summary="Verified from GST Transactions",
        )

    blocked = approval_service.gate_sync(bill, organization)
    if blocked:
        return blocked[0]

    bill.status = status.SYNCED
    bill.tally_synced = False
    bill.tally_sync_message = ""
    bill.save(update_fields=["status", "tally_synced", "tally_sync_message"])
    record_activity(
        bill, BillActivity.Action.SYNC_REQUESTED, actor=user, summary="Sent to Tally",
    )
    return None


def _each_invoice(organization, row_ids, action):
    """Run *action* per invoice. One that fails does not stop the rest."""
    done, blocked = 0, []
    for rows in whole_invoices(organization, row_ids):
        try:
            with transaction.atomic():
                reason = action(rows)
        except Exception:
            logger.exception("GSTR-2A bulk action failed for %s", rows[0].invoice_key)
            reason = "Something went wrong. Try again."
        if reason:
            blocked.append({
                "invoice_key": rows[0].invoice_key,
                "invoice_number": rows[0].invoice_number,
                "reason": reason,
            })
        else:
            done += 1
    return done, blocked


def check_invoices(organization, row_ids):
    """Run the sync gate and change nothing. Returns ``(ready, blocked)``."""
    return _each_invoice(organization, row_ids, blocking_reason)


def queue_invoices(organization, row_ids, user):
    """Queue the selected invoices for Tally. Returns ``(queued, blocked)``."""
    return _each_invoice(
        organization, row_ids, lambda rows: _queue(rows, organization, user),
    )


def reopen_invoices(organization, row_ids, user):
    """Back to Draft: the voucher goes, the row can be edited again.

    The voucher is destroyed rather than trashed. One restored from Trash
    beside a row that has since been posted again would be the same
    invoice in the books twice.
    """
    def reopen(rows):
        bill = rows[0].bill
        if bill is None:
            return None
        reason = trash_blocked_reason(bill)
        if reason:
            return reason
        record_activity(
            bill, BillActivity.Action.DELETED,
            actor=user, summary="GST transaction moved back to Draft",
        )
        purge_bill(bill)
        return None

    return _each_invoice(organization, row_ids, reopen)
