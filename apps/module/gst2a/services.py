"""Turn parsed GSTR-2A rows into Tally vouchers.

The operator picks Purchase, Payment or Journal per invoice. Each is an
existing feed: this creates that feed's own bill and hands it to the
feed's own analysis path, so the verify screen, the round off and the sync
payload are exactly the ones the feed already had. (Journal is the expense
feed; there is no separate journal model.)
"""

from __future__ import annotations

import hashlib
import logging
from decimal import Decimal

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from apps.common.services.party_defaults import recall_party_default
from apps.common.utils import normalize_product_gst
from apps.module.tally.models import (
    Ledger,
    TallyConfig,
    TallyExpenseBill,
    TallyExpenseGstLine,
    TallyPaymentBill,
    TallyPaymentGstLine,
    TallyVendorBill,
)

from .audit_image import render_invoice_png
from .models import Gst2AImport, Gst2ARow

logger = logging.getLogger(__name__)

#: Set once per invoice, whichever of its rate lines they are edited on.
INVOICE_FIELDS = ("voucher_type", "voucher_date", "payment_ledger")

ZERO = Decimal("0.00")
LINE_LABEL = "Taxable value @ {rate}"
NOTE = "Imported from GSTR-2A"


def file_hash(uploaded_file) -> str:
    digest = hashlib.sha256()
    for chunk in uploaded_file.chunks():
        digest.update(chunk)
    uploaded_file.seek(0)
    return digest.hexdigest()


def _ledger_by_name(organization, name):
    if not name:
        return None
    return Ledger.objects.filter(organization=organization, name__iexact=name).first()


def _vendor_for(organization, invoice, sheet_name):
    """The supplier's ledger: the sheet's own pick, else matched on GSTIN.

    GSTIN before name: a 2A export carries the supplier's registration
    number, and that identifies the ledger where a trade name does not.
    """
    from apps.module.tally.views.expense_bills import find_expense_vendor_ledger

    chosen = _ledger_by_name(organization, sheet_name)
    if chosen:
        return chosen

    gstin = invoice["supplier_gstin"]
    if gstin:
        by_gstin = Ledger.objects.filter(
            organization=organization, gst_in__iexact=gstin,
        ).first()
        if by_gstin:
            return by_gstin

    try:
        return find_expense_vendor_ledger(
            invoice["supplier_name"], organization, vendor_gst=gstin,
        )
    except Exception as exc:
        logger.warning("GSTR-2A vendor match failed for %s: %s", gstin, exc)
        return None


def _half_rate(rate):
    """``"18%"`` -> ``"9%"``.

    A 2A row states the combined GST rate, but CGST and SGST are each
    half of it and a Tally chart names them that way ("CGST (Input) @ 9%").
    Looking a CGST ledger up under 18% finds no CGST ledger at all, and
    the shared matcher then widens to any input ledger carrying "18" —
    which is the IGST one. So the halves are looked up at their own rate.
    """
    from decimal import Decimal, InvalidOperation

    text = str(rate or "").strip().rstrip("%").strip()
    if not text:
        return rate
    try:
        half = (Decimal(text) / 2).normalize()
    except (InvalidOperation, ValueError):
        return rate
    return f"{half:f}%"


def _tax_ledger(organization, line, field, sheet_name):
    """The CGST/SGST/IGST ledger for one rate line."""
    from apps.module.tally.views.expense_bills import find_appropriate_expense_tax_ledger
    from apps.module.tally.views.helpers import rate_mapped_tax_ledger

    chosen = _ledger_by_name(organization, sheet_name)
    if chosen:
        return chosen
    if line[field] <= ZERO:
        return None
    try:
        # The operator's own rate mapping is keyed by the combined rate
        # and wins; only the name-based fallback needs the half.
        mapped = rate_mapped_tax_ledger(
            organization, field, line["rate"], direction="input",
        )
        if mapped:
            return mapped
        rate = line["rate"] if field == "igst" else _half_rate(line["rate"])
        return find_appropriate_expense_tax_ledger(
            organization,
            float(line["igst"]) if field == "igst" else 0,
            float(line["cgst"]) if field == "cgst" else 0,
            float(line["sgst"]) if field == "sgst" else 0,
            ledger_type="bill",
            rate=rate,
        )
    except Exception as exc:
        logger.warning("GSTR-2A %s ledger match failed: %s", field, exc)
        return None


def rule_ledger(organization, vendor):
    """The line ledger this supplier's bills post to, or ``None``.

    Set by hand on the suppliers screen, or learned from a verified bill.
    There is no fallback: a guess from the chart of accounts put the same
    ledger on every supplier, and a field that looks filled is not re-read.
    """
    default = recall_party_default(organization=organization, party=vendor)
    return default.ledger if default else None


def _fits_voucher_type(organization, ledger, voucher_type):
    """Whether that voucher's own line picker offers *ledger*."""
    config = TallyConfig.objects.filter(organization=organization).first()
    if config is None:
        return True
    parents = (
        config.chart_of_accounts_parents
        if voucher_type == Gst2ARow.VoucherType.PURCHASE
        else config.chart_of_accounts_expense_parents
    )
    return not parents.exists() or parents.filter(pk=ledger.parent_id).exists()


@transaction.atomic
def update_row(row, changes):
    """Apply the operator's edits to a pending row.

    Voucher type, date and bank ledger are the invoice's, so they go to
    every pending rate line of it. The line ledger follows the supplier and the voucher
    type unless this same edit sets it.
    """
    organization = row.organization
    old_rule = rule_ledger(organization, row.vendor_ledger)
    type_changed = changes.get("voucher_type", row.voucher_type) != row.voucher_type
    for field, value in changes.items():
        setattr(row, field, value)

    if "vendor_ledger" in changes and "expense_ledger" not in changes:
        # Blank, or filled by the previous supplier's rule: not a pick.
        if row.expense_ledger is None or row.expense_ledger == old_rule:
            row.expense_ledger = rule_ledger(organization, row.vendor_ledger)
    row.save()

    invoice = {f: changes[f] for f in INVOICE_FIELDS if f in changes}
    if not invoice:
        return
    lines = Gst2ARow.objects.pending().filter(
        organization=organization, invoice_key=row.invoice_key,
    )
    lines.update(**invoice)
    if type_changed and "expense_ledger" not in changes:
        for line in lines.select_related("expense_ledger", "vendor_ledger"):
            if line.expense_ledger is None or not _fits_voucher_type(
                organization, line.expense_ledger, line.voucher_type,
            ):
                line.expense_ledger = rule_ledger(organization, line.vendor_ledger)
                line.save(update_fields=["expense_ledger", "updated_at"])


@transaction.atomic
def store_invoices(import_obj, parsed):
    """Persist parsed invoices as ``Gst2ARow`` records.

    Idempotent by (organisation, invoice key, rate): a second workbook
    covering the same period refreshes those rows instead of adding a
    parallel set. Rows already turned into a voucher are left untouched —
    editing the data behind a posted entry is not a refresh.
    """
    organization = import_obj.organization
    created = updated = locked = 0

    for invoice in parsed["invoices"]:
        vendor = _vendor_for(
            organization, invoice,
            invoice["lines"][0]["vendor_ledger_name"] if invoice["lines"] else "",
        )
        # A rate line added by a later workbook joins the invoice as the
        # operator already set it up.
        choices = (
            Gst2ARow.objects.pending()
            .filter(organization=organization, invoice_key=invoice["invoice_key"])
            .values("voucher_type", "voucher_date", "payment_ledger_id").first()
        ) or {}
        for line in invoice["lines"]:
            existing = Gst2ARow.objects.filter(
                organization=organization,
                invoice_key=invoice["invoice_key"],
                rate=line["rate"],
            ).select_related("source_import").first()
            if existing and existing.bill is not None:
                locked += 1
                continue

            values = {
                "source_import": import_obj,
                "row_number": line["row_number"],
                "supplier_gstin": invoice["supplier_gstin"],
                "supplier_name": invoice["supplier_name"],
                "invoice_number": invoice["invoice_number"],
                "invoice_type": invoice["invoice_type"],
                "invoice_date": invoice["invoice_date"],
                "invoice_value": invoice["invoice_value"],
                "place_of_supply": invoice["place_of_supply"],
                "reverse_charge": invoice["reverse_charge"],
                "taxable_value": line["taxable_value"],
                "igst": line["igst"],
                "cgst": line["cgst"],
                "sgst": line["sgst"],
                "cess": line["cess"],
                "vendor_ledger": vendor,
                "expense_ledger": (
                    _ledger_by_name(organization, line["expense_ledger_name"])
                    or (existing.expense_ledger if existing else None)
                    or rule_ledger(organization, vendor)
                ),
                "igst_ledger": _tax_ledger(
                    organization, line, "igst", line["igst_ledger_name"],
                ),
                "cgst_ledger": _tax_ledger(
                    organization, line, "cgst", line["cgst_ledger_name"],
                ),
                "sgst_ledger": _tax_ledger(
                    organization, line, "sgst", line["sgst_ledger_name"],
                ),
            }

            if existing:
                # A row already in GST Transactions stays with its report,
                # or it would vanish until this one is analysed too.
                if existing.source_import.status == Gst2AImport.Status.IMPORTED:
                    del values["source_import"]
                for field, value in values.items():
                    setattr(existing, field, value)
                existing.save()
                updated += 1
            else:
                Gst2ARow.objects.create(
                    organization=organization,
                    invoice_key=invoice["invoice_key"],
                    rate=line["rate"],
                    **choices,
                    **values,
                )
                created += 1

    import_obj.invoice_count = len(parsed["invoices"])
    import_obj.line_count = parsed["line_count"]
    import_obj.subtotal_rows_skipped = parsed["subtotal_rows_skipped"]
    import_obj.checksum_mismatches = parsed["checksum_mismatches"]
    import_obj.save(update_fields=[
        "invoice_count", "line_count", "subtotal_rows_skipped",
        "checksum_mismatches",
    ])
    return {"created": created, "updated": updated, "already_imported": locked}


def _invoice_from_rows(rows):
    """The parsed-invoice shape, rebuilt from stored rows."""
    first = rows[0]
    return {
        "invoice_key": first.invoice_key,
        "supplier_gstin": first.supplier_gstin,
        "supplier_name": first.supplier_name,
        "invoice_number": first.invoice_number,
        "invoice_type": first.invoice_type,
        "invoice_date": first.invoice_date,
        "invoice_value": first.invoice_value,
        "place_of_supply": first.place_of_supply,
        "reverse_charge": first.reverse_charge,
        "lines": [
            {
                "rate": r.rate,
                "taxable_value": r.taxable_value,
                "igst": r.igst,
                "cgst": r.cgst,
                "sgst": r.sgst,
                "cess": r.cess,
            }
            for r in rows
        ],
    }


def _analysed_data(invoice, source_name):
    """The ``analysed_data`` blob for one 2A invoice.

    One entry per rate line — that is what makes a two-rate invoice one
    voucher with two lines. The purchase feed reads ``items`` and
    ``invoiceNumber``, the other two ``expenses`` and ``billNumber``.
    """
    return {
        "billNumber": invoice["invoice_number"],
        "invoiceNumber": invoice["invoice_number"],
        "dateIssued": (
            invoice["invoice_date"].strftime("%d-%m-%Y")
            if invoice["invoice_date"] else ""
        ),
        "from": {
            "name": invoice["supplier_name"],
            "gst_number": invoice["supplier_gstin"],
        },
        "to": {},
        "expenses": [
            {
                "description": LINE_LABEL.format(rate=line["rate"] or "-"),
                "amount": str(line["taxable_value"]),
            }
            for line in invoice["lines"]
        ],
        "items": [
            {
                "description": LINE_LABEL.format(rate=line["rate"] or "-"),
                "quantity": 1,
                "price": str(line["taxable_value"]),
                "amount": str(line["taxable_value"]),
            }
            for line in invoice["lines"]
        ],
        "igst": str(sum((line["igst"] for line in invoice["lines"]), ZERO)),
        "cgst": str(sum((line["cgst"] for line in invoice["lines"]), ZERO)),
        "sgst": str(sum((line["sgst"] for line in invoice["lines"]), ZERO)),
        "tds": "0",
        "total": str(invoice["invoice_value"]),
        "gstr2a": {
            "source": source_name,
            "invoice_key": invoice["invoice_key"],
            "place_of_supply": invoice["place_of_supply"],
            "reverse_charge": invoice["reverse_charge"],
        },
    }


def _shared_ledger(rows):
    """The line ledger of the consolidated row: the one all rows agree on."""
    ledgers = {r.expense_ledger for r in rows}
    return ledgers.pop() if len(ledgers) == 1 else None


def _apply_to_ledger_voucher(analyzed_bill, rows, gst_line_model, bill_field):
    """Push the row-level picks onto a Journal or Payment voucher."""
    by_label = {LINE_LABEL.format(rate=r.rate or "-"): r for r in rows}

    for product in analyzed_bill.products.all():
        row = by_label.get(product.item_details)
        if row:
            product.chart_of_accounts = row.expense_ledger
            product.save(update_fields=["chart_of_accounts"])
    analyzed_bill.consolidated_products.update(chart_of_accounts=_shared_ledger(rows))

    # Per-rate GST. These rows, not the bill-level columns, are what the
    # sync payload reads, so a two-rate invoice posts two CGST entries
    # rather than one lumped figure.
    gst_line_model.objects.bulk_create([
        gst_line_model(
            **{bill_field: analyzed_bill},
            organization=analyzed_bill.organization,
            rate=row.rate,
            tax_type=field.upper(),
            amount=getattr(row, field),
            ledger=getattr(row, f"{field}_ledger"),
            debit_or_credit=gst_line_model.DebitCredit.DEBIT,
        )
        for row in rows
        for field in ("igst", "cgst", "sgst")
        if getattr(row, field) > ZERO
    ])

    # The party row carries the invoice's printed total. The feed normally
    # gets this from the verify screen, so nothing fills it on an imported
    # voucher; and the round off only moves a party amount that is already
    # there, so an invoice whose lines add up exactly would have been left
    # with a 0.00 supplier credit against real debits.
    analyzed_bill.vendor_amount = rows[0].invoice_value
    analyzed_bill.vendor_debit_or_credit = analyzed_bill.DebitCredit.CREDIT


def _apply_to_purchase(analyzed_bill, rows):
    """Push the row-level picks onto a Purchase voucher.

    The 2A sheet states each line's tax, so it is written as stated and
    not left as the feed solved it from the invoice totals.
    """
    by_label = {LINE_LABEL.format(rate=r.rate or "-"): r for r in rows}

    for product in analyzed_bill.products.all():
        row = by_label.get(product.item_details)
        if not row:
            continue
        product.taxes = row.expense_ledger
        product.product_gst = normalize_product_gst(row.rate)
        for field in ("igst", "cgst", "sgst"):
            setattr(product, field, getattr(row, field))
            setattr(product, f"{field}_ledger", getattr(row, f"{field}_ledger"))
        product.save()
    analyzed_bill.consolidated_products.update(taxes=_shared_ledger(rows))

    analyzed_bill.cess = sum((r.cess for r in rows), ZERO)
    analyzed_bill.place_of_supply = rows[0].place_of_supply


def _apply_rows(analyzed_bill, rows):
    """What every voucher type takes from the 2A rows."""
    first = rows[0]
    analyzed_bill.vendor = first.vendor_ledger
    analyzed_bill.is_reverse_charge = first.reverse_charge
    analyzed_bill.igst_taxes = next((r.igst_ledger for r in rows if r.igst_ledger_id), None)
    analyzed_bill.cgst_taxes = next((r.cgst_ledger for r in rows if r.cgst_ledger_id), None)
    analyzed_bill.sgst_taxes = next((r.sgst_ledger for r in rows if r.sgst_ledger_id), None)
    analyzed_bill.note = NOTE
    analyzed_bill.voucher_date = first.voucher_date
    analyzed_bill.save(skip_validation=True)


def _create_purchase(bill, rows, organization):
    from apps.module.tally.views.vendor_bills import process_existing_analysis_data

    analyzed_bill = process_existing_analysis_data(bill, bill.analysed_data, organization)
    # The feed leaves its amounts as floats on the object; read them back
    # as the decimals that were stored.
    analyzed_bill.refresh_from_db()
    _apply_to_purchase(analyzed_bill, rows)
    return analyzed_bill


def _create_payment(bill, rows, organization):
    from apps.module.tally.views.payment_bills import process_existing_payment_analysis_data

    analyzed_bill = process_existing_payment_analysis_data(
        bill, bill.analysed_data, organization,
    )
    analyzed_bill.payment_mode = rows[0].payment_ledger
    _apply_to_ledger_voucher(analyzed_bill, rows, TallyPaymentGstLine, "payment_bill")
    return analyzed_bill


def _create_journal(bill, rows, organization):
    from apps.module.tally.views.expense_bills import process_existing_expense_analysis_data

    analyzed_bill = process_existing_expense_analysis_data(
        bill, bill.analysed_data, organization,
    )
    _apply_to_ledger_voucher(analyzed_bill, rows, TallyExpenseGstLine, "expense_bill")
    return analyzed_bill


#: Voucher type -> (bill model, builder, the ``Gst2ARow`` link to the bill).
_FEEDS = {
    Gst2ARow.VoucherType.PURCHASE: (TallyVendorBill, _create_purchase, "vendor_bill"),
    Gst2ARow.VoucherType.PAYMENT: (TallyPaymentBill, _create_payment, "payment_bill"),
    Gst2ARow.VoucherType.JOURNAL: (TallyExpenseBill, _create_journal, "expense_bill"),
}


def follow_moved_bill(old_bill, new_bill):
    """Point the 2A rows at the voucher their bill was moved into.

    Without it they read as not posted, and the invoice can be posted
    twice. Sales and Receipt have no 2A link, so those rows are let go.
    """
    links = {model: (link, kind) for kind, (model, _, link) in _FEEDS.items()}
    if type(old_bill) not in links or type(new_bill) not in links:
        return
    old_link, _ = links[type(old_bill)]
    new_link, voucher_type = links[type(new_bill)]
    Gst2ARow.objects.filter(**{old_link: old_bill}).update(
        **{old_link: None, new_link: new_bill, "voucher_type": voucher_type},
    )


def create_vouchers(organization, rows, user=None):
    """Create one voucher per 2A invoice in *rows*, of the type picked for it.

    Rows already linked to a voucher are skipped, which is what stops a
    re-import — or a second click — from posting an invoice twice.
    """
    groups = {}
    for row in rows:
        if row.bill is not None:
            continue
        groups.setdefault(row.invoice_key, []).append(row)

    created, failed = [], []
    for key, group in groups.items():
        group.sort(key=lambda r: (r.rate, r.row_number))
        invoice = _invoice_from_rows(group)
        source_name = group[0].source_import.original_name
        bill_model, build, link = _FEEDS[group[0].voucher_type]
        # The grid shows today for a blank date, so that is the date kept.
        voucher_date = group[0].voucher_date or timezone.localdate()
        for row in group:
            row.voucher_date = voucher_date
        description = f"{NOTE} ({source_name})"
        try:
            with transaction.atomic():
                bill = bill_model(
                    organization=organization,
                    uploaded_by=user if user and user.is_authenticated else None,
                    analysed_data=_analysed_data(invoice, source_name),
                    file_type=bill_model.BillType.SINGLE,
                    description=description,
                )
                bill.file.save(
                    f"gstr2a-{invoice['invoice_key'].replace('/', '_')}.png",
                    ContentFile(render_invoice_png(invoice, source_name)),
                    save=False,
                )
                bill.save()

                analyzed_bill = build(bill, group, organization)
                _apply_rows(analyzed_bill, group)
                # Re-run now the party row and the GST are in place: the
                # feed computed it against a voucher that had neither.
                analyzed_bill.compute_round_off()

                # 2A lists what suppliers billed to this GSTIN, so the
                # invoice is this organisation's without checking its name.
                bill.bill_belong_your_org = True
                bill.description = description
                bill.save(update_fields=["bill_belong_your_org", "description"])

                Gst2ARow.objects.filter(
                    pk__in=[r.pk for r in group],
                ).update(**{link: bill, "voucher_date": voucher_date})
            created.append({
                "invoice_key": key,
                "bill_id": str(bill.id),
                "bill_name": bill.bill_munshi_name,
                "voucher_type": group[0].voucher_type,
            })
        except Exception as exc:
            logger.exception("GSTR-2A voucher creation failed for %s", key)
            failed.append({"invoice_key": key, "error": str(exc)})

    if created:
        Gst2AImport.objects.filter(
            pk__in={r.source_import_id for r in rows},
        ).update(status=Gst2AImport.Status.IMPORTED)

    return {"created": created, "failed": failed}
