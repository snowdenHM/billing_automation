"""Read a GSTR-2A workbook into invoices and their rate lines.

Three things about a real portal export drive the whole of this module:

1. **Every invoice appears twice.** The second row repeats it with the
   invoice number suffixed ``-Total`` and the rate column set to ``-``.
   That is the portal's per-invoice subtotal, present because one invoice
   can carry several rate lines. Importing it as an invoice double-counts
   every single document, so it is never an invoice here — it is used as a
   checksum against the rate lines it subtotals, and a disagreement is
   reported rather than silently dropped.

2. **The numbers carry float noise.** A taxable value lands in the sheet
   as ``143193.54999999999``. Money is therefore built with ``Decimal``
   from the cell's text and quantised to two places; no float arithmetic
   touches an amount anywhere in this file.

3. **One invoice can be several rate lines**, which is one voucher with
   several lines, not several vouchers. Rows are grouped by
   (supplier GSTIN, invoice number, invoice date).
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from openpyxl import load_workbook

TWO_PLACES = Decimal("0.01")
ZERO = Decimal("0.00")

TOTAL_SUFFIX = "-total"

_DATE_FORMATS = (
    "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y", "%d-%b-%y",
    "%Y-%m-%d", "%d.%m.%Y",
)

# header keyword -> field. Checked in order, so "igst ledger" is matched
# before the laxer "vendor ledger"-style keys can claim it.
_COLUMN_KEYS = (
    ("gstin of supplier", "supplier_gstin"),
    ("trade/legal name", "supplier_name"),
    ("invoice number", "invoice_number"),
    ("invoice type", "invoice_type"),
    ("invoice date", "invoice_date"),
    ("invoice value", "invoice_value"),
    ("place of supply", "place_of_supply"),
    ("reverse charge", "reverse_charge"),
    ("rate (%)", "rate"),
    ("taxable value", "taxable_value"),
    ("integrated tax", "igst"),
    ("central tax", "cgst"),
    ("state/ut tax", "sgst"),
    ("vendor ledger", "vendor_ledger_name"),
    ("purchase ledger", "expense_ledger_name"),
    ("igst ledger", "igst_ledger_name"),
    ("cgst ledger", "cgst_ledger_name"),
    ("sgst ledger", "sgst_ledger_name"),
    ("cess", "cess"),
)

REQUIRED_COLUMNS = (
    "supplier_gstin", "invoice_number", "invoice_date",
    "taxable_value", "cgst", "sgst", "igst",
)

MONEY_FIELDS = ("invoice_value", "taxable_value", "igst", "cgst", "sgst", "cess")


class Gst2AParseError(Exception):
    """The workbook is not a GSTR-2A export we can read."""


def money(value) -> Decimal:
    """A cell's amount as an exact 2dp ``Decimal``.

    ``str(value)`` rather than ``float(value)``: openpyxl hands back the
    cell's number, and routing it through ``Decimal`` from its text is what
    keeps ``143193.54999999999`` from drifting once it is quantised.
    """
    if value is None:
        return ZERO
    if isinstance(value, Decimal):
        return value.quantize(TWO_PLACES)
    text = str(value).strip().replace(",", "").replace("\u20b9", "")
    if text in ("", "-", "NA", "na"):
        return ZERO
    try:
        return Decimal(text).quantize(TWO_PLACES)
    except (InvalidOperation, ValueError):
        return ZERO


def parse_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _text(value) -> str:
    return re.sub(r"\s+", " ", str(value).strip()) if value is not None else ""


def _rate_label(value) -> str:
    """``18`` / ``18.0`` / ``'18%'`` -> ``'18%'``; the subtotal dash -> ``''``."""
    text = _text(value).rstrip("%")
    if text in ("", "-"):
        return ""
    try:
        number = Decimal(text).normalize()
    except (InvalidOperation, ValueError):
        return text + "%"
    return f"{number:f}%"


def _find_header(ws, scan_rows=12):
    """``(column map, first data row)`` for the GSTR-2A block on *ws*.

    The portal splits its headings over two rows ("Invoice details" above
    "Invoice number"), so a column's heading is both rows joined. Matching
    on the text rather than on fixed letters means a column added to the
    left of the sheet does not shift every amount by one.
    """
    max_row = min(ws.max_row or 0, scan_rows)
    for top in range(1, max_row + 1):
        row_text = " ".join(_text(c.value).lower() for c in ws[top])
        if "gstin of supplier" not in row_text:
            continue

        header_rows = [r for r in (top, top + 1) if r <= (ws.max_row or 0)]
        columns = {}
        for col in range(1, (ws.max_column or 0) + 1):
            heading = " ".join(
                _text(ws.cell(row=r, column=col).value) for r in header_rows
            ).strip().lower()
            if not heading:
                continue
            for keyword, field in _COLUMN_KEYS:
                if keyword in heading and field not in columns:
                    columns[field] = col
                    break

        missing = [f for f in REQUIRED_COLUMNS if f not in columns]
        if missing:
            raise Gst2AParseError(
                "Workbook is missing these GSTR-2A columns: " + ", ".join(missing)
            )
        return columns, top + len(header_rows)

    return None, None


def _pick_sheet(wb):
    for ws in wb.worksheets:
        try:
            columns, first_row = _find_header(ws)
        except Gst2AParseError:
            continue
        if columns:
            return ws, columns, first_row
    raise Gst2AParseError(
        "No GSTR-2A sheet found — expected a 'GSTIN of supplier' heading."
    )


def _read_row(ws, row_number, columns):
    raw = {}
    for field, col in columns.items():
        raw[field] = ws.cell(row=row_number, column=col).value
    return raw


def _checksum(invoice, subtotal):
    """Fields where the sheet's own subtotal disagrees with its rate lines."""
    gaps = []
    for field in ("taxable_value", "igst", "cgst", "sgst"):
        summed = sum((line[field] for line in invoice["lines"]), ZERO)
        stated = subtotal[field]
        if summed != stated:
            gaps.append({
                "invoice_number": invoice["invoice_number"],
                "supplier_gstin": invoice["supplier_gstin"],
                "field": field,
                "lines_total": str(summed),
                "sheet_total": str(stated),
            })
    return gaps


def parse_gstr2a(path_or_file):
    """Parse a GSTR-2A workbook.

    Returns ``{"invoices": [...], "checksum_mismatches": [...],
    "subtotal_rows_skipped": int, "line_count": int}``. Each invoice holds
    its rate lines under ``lines``.
    """
    try:
        # Not read_only: the headings are read by random access, which a
        # read-only worksheet does not support. A 2A export is small.
        wb = load_workbook(path_or_file, data_only=True)
    except Exception as exc:
        raise Gst2AParseError(f"Could not open the workbook: {exc}") from exc

    try:
        ws, columns, first_row = _pick_sheet(wb)

        invoices = {}
        order = []
        subtotals = {}
        skipped = 0

        for row_number in range(first_row, (ws.max_row or 0) + 1):
            raw = _read_row(ws, row_number, columns)
            gstin = _text(raw.get("supplier_gstin")).upper()
            invoice_number = _text(raw.get("invoice_number"))
            if not gstin or not invoice_number:
                continue

            invoice_date = parse_date(raw.get("invoice_date"))
            amounts = {f: money(raw.get(f)) for f in MONEY_FIELDS}

            # Trap 1: the portal's per-invoice subtotal row.
            if invoice_number.lower().endswith(TOTAL_SUFFIX):
                skipped += 1
                base = invoice_number[: -len(TOTAL_SUFFIX)]
                subtotals[(gstin, base, invoice_date)] = amounts
                continue

            key = (gstin, invoice_number, invoice_date)
            if key not in invoices:
                invoices[key] = {
                    "invoice_key": "|".join([
                        gstin, invoice_number,
                        invoice_date.isoformat() if invoice_date else "",
                    ]),
                    "supplier_gstin": gstin,
                    "supplier_name": _text(raw.get("supplier_name")),
                    "invoice_number": invoice_number,
                    "invoice_type": _text(raw.get("invoice_type")),
                    "invoice_date": invoice_date,
                    "invoice_value": amounts["invoice_value"],
                    "place_of_supply": _text(raw.get("place_of_supply")),
                    "reverse_charge": _text(raw.get("reverse_charge")).upper() == "Y",
                    "lines": [],
                }
                order.append(key)

            # Trap 3: another rate on an invoice already seen is another
            # line on the same voucher.
            invoices[key]["lines"].append({
                "row_number": row_number,
                "rate": _rate_label(raw.get("rate")),
                "taxable_value": amounts["taxable_value"],
                "igst": amounts["igst"],
                "cgst": amounts["cgst"],
                "sgst": amounts["sgst"],
                "cess": amounts["cess"],
                "vendor_ledger_name": _text(raw.get("vendor_ledger_name")),
                "expense_ledger_name": _text(raw.get("expense_ledger_name")),
                "igst_ledger_name": _text(raw.get("igst_ledger_name")),
                "cgst_ledger_name": _text(raw.get("cgst_ledger_name")),
                "sgst_ledger_name": _text(raw.get("sgst_ledger_name")),
            })
    finally:
        wb.close()

    mismatches = []
    for key in order:
        subtotal = subtotals.get(key)
        if subtotal:
            mismatches.extend(_checksum(invoices[key], subtotal))

    ordered = [invoices[k] for k in order]
    return {
        "invoices": ordered,
        "checksum_mismatches": mismatches,
        "subtotal_rows_skipped": skipped,
        "line_count": sum(len(inv["lines"]) for inv in ordered),
    }
