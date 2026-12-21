"""Turn parsed GSTR-2A rows into Tally Journal Entries.

"Enter it as a Journal Entry" means the Tally expense feed: there is no
separate journal model, and ``tally/journal-entry`` routes to the expense
screen. So this creates ``TallyExpenseBill`` rows and hands them to the
expense feed's own analysis path — the verify screen, the round off and
the sync payload are then exactly the ones the feed already had.
"""

from __future__ import annotations

import hashlib
import logging
from decimal import Decimal

from django.core.files.base import ContentFile
from django.db import transaction

from apps.common.services.party_defaults import recall_party_default, resolve_line_defaults
from apps.module.tally.models import (
    Ledger,
    TallyExpenseAnalyzedBill,
    TallyExpenseBill,
    TallyExpenseGstLine,
)

from .audit_image import render_invoice_png
from .models import Gst2AImport, Gst2ARow

logger = logging.getLogger(__name__)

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


def _expense_ledger(organization, vendor, sheet_name):
    """The purchase/expense ledger: the sheet's pick, else the party default.

    Falls through to ``resolve_line_defaults`` so this agrees with what the
    verify screen would have pre-filled for the same supplier.
    """
    from apps.module.tally.views.expense_bills import find_appropriate_expense_tax_ledger

    chosen = _ledger_by_name(organization, sheet_name)
    if chosen:
        return chosen
    try:
        rate_based = find_appropriate_expense_tax_ledger(
            organization, 0, 0, 0, ledger_type="expense_coa",
        )
    except Exception:
        rate_based = None
    ledger, _ = resolve_line_defaults(
        mapped=None,
        party_default=recall_party_default(organization=organization, party=vendor),
        rate_based_ledger=rate_based,
    )
    return ledger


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
        for line in invoice["lines"]:
            existing = Gst2ARow.objects.filter(
                organization=organization,
                invoice_key=invoice["invoice_key"],
                rate=line["rate"],
            ).first()
            if existing and existing.expense_bill_id:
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
                "expense_ledger": _expense_ledger(
                    organization, vendor, line["expense_ledger_name"],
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
                for field, value in values.items():
                    setattr(existing, field, value)
                existing.save()
                updated += 1
            else:
                Gst2ARow.objects.create(
                    organization=organization,
                    invoice_key=invoice["invoice_key"],
                    rate=line["rate"],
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
    """The expense feed's ``analysed_data`` blob for one 2A invoice.

    One ``expenses`` entry per rate line — that is what makes a two-rate
    invoice one voucher with two lines.
    """
    return {
        "billNumber": invoice["invoice_number"],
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


def _apply_sheet_ledgers(analyzed_bill, rows, organization):
    """Push the row-level ledger picks onto the voucher the feed just built."""
    by_label = {LINE_LABEL.format(rate=r.rate or "-"): r for r in rows}

    for product in analyzed_bill.products.all():
        row = by_label.get(product.item_details)
        if row and row.expense_ledger_id:
            product.chart_of_accounts = row.expense_ledger
            product.save(update_fields=["chart_of_accounts"])

    # Per-rate GST. These rows, not the bill-level columns, are what the
    # expense sync payload reads, so a two-rate invoice posts two CGST
    # entries rather than one lumped figure.
    gst_lines = []
    for row in rows:
        for field, tax_type, ledger in (
            ("igst", TallyExpenseGstLine.TaxType.IGST, row.igst_ledger),
            ("cgst", TallyExpenseGstLine.TaxType.CGST, row.cgst_ledger),
            ("sgst", TallyExpenseGstLine.TaxType.SGST, row.sgst_ledger),
        ):
            amount = getattr(row, field)
            if amount and amount > ZERO:
                gst_lines.append(TallyExpenseGstLine(
                    organization=organization,
                    expense_bill=analyzed_bill,
                    rate=row.rate,
                    tax_type=tax_type,
                    amount=amount,
                    ledger=ledger,
                    debit_or_credit=TallyExpenseGstLine.DebitCredit.DEBIT,
                ))
    if gst_lines:
        TallyExpenseGstLine.objects.bulk_create(gst_lines)

    first = rows[0]
    analyzed_bill.vendor = first.vendor_ledger
    # The party row carries the invoice's printed total. The expense feed
    # normally gets this from the verify screen, so nothing fills it on an
    # imported voucher; and the round off only moves a party amount that is
    # already there, so an invoice whose lines add up exactly would have
    # been left with a 0.00 supplier credit against real debits.
    analyzed_bill.vendor_amount = first.invoice_value
    analyzed_bill.vendor_debit_or_credit = TallyExpenseAnalyzedBill.DebitCredit.CREDIT
    analyzed_bill.is_reverse_charge = first.reverse_charge
    analyzed_bill.igst_taxes = next((r.igst_ledger for r in rows if r.igst_ledger_id), None)
    analyzed_bill.cgst_taxes = next((r.cgst_ledger for r in rows if r.cgst_ledger_id), None)
    analyzed_bill.sgst_taxes = next((r.sgst_ledger for r in rows if r.sgst_ledger_id), None)
    analyzed_bill.note = NOTE
    analyzed_bill.save(skip_validation=True)


def create_journal_entries(organization, rows, user=None):
    """Create one Journal Entry per 2A invoice in *rows*.

    Rows already linked to a voucher are skipped, which is what stops a
    re-import — or a second click — from posting an invoice twice.
    """
    from apps.module.tally.views.expense_bills import process_existing_expense_analysis_data

    groups = {}
    for row in rows:
        if row.expense_bill_id:
            continue
        groups.setdefault(row.invoice_key, []).append(row)

    created, failed = [], []
    for key, group in groups.items():
        group.sort(key=lambda r: (r.rate, r.row_number))
        invoice = _invoice_from_rows(group)
        source_name = group[0].source_import.original_name
        try:
            with transaction.atomic():
                bill = TallyExpenseBill(
                    organization=organization,
                    uploaded_by=user if user and user.is_authenticated else None,
                    analysed_data=_analysed_data(invoice, source_name),
                    file_type=TallyExpenseBill.BillType.SINGLE,
                    description=f"{NOTE} ({source_name})",
                )
                bill.file.save(
                    f"gstr2a-{invoice['invoice_key'].replace('/', '_')}.png",
                    ContentFile(render_invoice_png(invoice, source_name)),
                    save=False,
                )
                bill.save()

                analyzed_bill = process_existing_expense_analysis_data(
                    bill, bill.analysed_data, organization,
                )
                _apply_sheet_ledgers(analyzed_bill, group, organization)
                # Re-run now the party row and the GST are in place: the
                # feed computed it against a voucher that had neither.
                analyzed_bill.compute_round_off()

                Gst2ARow.objects.filter(
                    pk__in=[r.pk for r in group],
                ).update(expense_bill=bill)
            created.append({
                "invoice_key": key,
                "bill_id": str(bill.id),
                "bill_name": bill.bill_munshi_name,
            })
        except Exception as exc:
            logger.exception("GSTR-2A voucher creation failed for %s", key)
            failed.append({"invoice_key": key, "error": str(exc)})

    if created:
        Gst2AImport.objects.filter(
            pk__in={r.source_import_id for r in rows},
        ).update(status=Gst2AImport.Status.IMPORTED)

    return {"created": created, "failed": failed}
