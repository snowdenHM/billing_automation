"""Read a bank's own Excel/CSV/PDF export into rows.

Deliberately dumb about banks. It finds the header row, hands the caller
the header cells and the data rows, and converts dates and amounts. Which
column means what is decided by ``column_mapper``, not here.
"""

from __future__ import annotations

import csv
import io
import logging
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from .column_mapper import guess_column_map
from .pdf_table import PdfTextLayerMissing, read_pdf_rows

logger = logging.getLogger(__name__)

#: Rows scanned while looking for the header. Bank exports put an account
#: summary above the table; ten rows covers every export seen so far.
HEADER_SCAN_ROWS = 15

#: Cap on rows read out of one statement. A year of a busy current account
#: is a few thousand; this is the guard against a pathological file.
MAX_ROWS = 5000

_DATE_FORMATS = (
    "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y",
    "%Y-%m-%d", "%Y/%m/%d",
    "%d-%m-%y", "%d/%m/%y",
    "%d-%b-%Y", "%d/%b/%Y", "%d %b %Y", "%d-%b-%y", "%d %B %Y",
    "%m/%d/%Y",
)


class StatementParseError(Exception):
    """The file cannot be read as a table of transactions."""


def parse_amount(value):
    """``"1,234.50"``, ``"(500)"``, ``"₹ 90.00 Cr"`` → Decimal. Blank → 0.00."""
    if value is None or value == "":
        return Decimal("0.00")
    if isinstance(value, (int, float, Decimal)):
        try:
            return Decimal(str(value)).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            return Decimal("0.00")

    text = str(value).strip()
    negative = text.startswith("(") and text.endswith(")")
    text = re.sub(r"[^0-9.\-]", "", text)
    if not text or text in ("-", ".", "-."):
        return Decimal("0.00")
    try:
        amount = Decimal(text).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return Decimal("0.00")
    if negative:
        amount = -amount
    # The sign on a statement column is decoration — which column it is in
    # says deposit or withdrawal. A payload's side never comes from a sign.
    return abs(amount)


def parse_date(value):
    """A statement's date cell → ``date``, or ``None``."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value

    text = str(value).strip()
    # Excel sometimes hands back "2026-07-02 00:00:00".
    text = text.split(" 00:00:00")[0].strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _looks_like_header(cells):
    """True when this row names at least a date and one more field we need."""
    guess = guess_column_map(cells)
    return "date" in guess and len(guess) >= 2


def _read_xlsx(file_obj):
    from openpyxl import load_workbook

    file_obj.seek(0)
    workbook = load_workbook(
        io.BytesIO(file_obj.read()), read_only=True, data_only=True,
    )
    try:
        sheet = workbook[workbook.sheetnames[0]]
        rows = []
        for row in sheet.iter_rows(values_only=True):
            rows.append(list(row))
            if len(rows) > HEADER_SCAN_ROWS + MAX_ROWS:
                break
        return rows
    finally:
        workbook.close()


def _read_csv(file_obj):
    file_obj.seek(0)
    raw = file_obj.read()
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(raw))
    rows = []
    for row in reader:
        rows.append(list(row))
        if len(rows) > HEADER_SCAN_ROWS + MAX_ROWS:
            break
    return rows


def _read_pdf(file_obj):
    """A PDF's reconstructed grid, in the shape ``_read_xlsx`` returns.

    The whole PDF feature is this one branch: ``pdf_table`` turns glyph
    coordinates back into rows and everything downstream — header
    detection, the learned column mapping, the row hash — is the
    spreadsheet path untouched.
    """
    return read_pdf_rows(
        file_obj,
        is_header=_looks_like_header,
        guess_map=guess_column_map,
        max_rows=HEADER_SCAN_ROWS + MAX_ROWS,
    )


def read_table(file_obj, filename=""):
    """``(headers, data_rows)`` from an xlsx/xls/csv/pdf file object.

    Raises :class:`StatementParseError` when no header row can be found —
    which is the point at which the operator is offered our own template.
    """
    name = (filename or getattr(file_obj, "name", "") or "").lower()
    if name.endswith(".pdf"):
        reader, what = _read_pdf, "a PDF"
    elif name.endswith(".csv"):
        reader, what = _read_csv, "a spreadsheet"
    else:
        reader, what = _read_xlsx, "a spreadsheet"

    try:
        rows = reader(file_obj)
    except StatementParseError:
        raise
    except PdfTextLayerMissing as exc:
        raise StatementParseError(str(exc)) from exc
    except Exception as exc:
        raise StatementParseError(
            f"Could not open this file as {what} ({exc})."
        ) from exc

    header_index = None
    for index, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        if _looks_like_header(row):
            header_index = index
            break

    if header_index is None:
        raise StatementParseError(
            "Could not find a header row naming the date and amount columns. "
            "Use the Bill Munshi statement template for this bank."
        )

    headers = [str(c or "").strip() for c in rows[header_index]]
    # Trailing all-blank header cells are an artefact of merged title rows.
    while headers and not headers[-1]:
        headers.pop()

    data_rows = [r for r in rows[header_index + 1: header_index + 1 + MAX_ROWS]]
    return headers, data_rows


def _cell(row, index):
    return row[index] if index is not None and index < len(row) else None


def parse_transactions(data_rows, column_map):
    """``data_rows`` + mapping → a list of transaction dicts.

    A row with no usable date, or with nothing in either amount column, is
    dropped: that is a subtotal, a page footer or a blank separator, and
    posting it as a voucher would be a fabricated entry.
    """
    date_col = column_map.get("date")
    desc_col = column_map.get("description")
    deposit_col = column_map.get("deposit")
    withdrawal_col = column_map.get("withdrawal")

    out = []
    for index, row in enumerate(data_rows):
        if not any(str(c or "").strip() for c in row):
            continue
        txn_date = parse_date(_cell(row, date_col))
        if txn_date is None:
            continue
        deposit = parse_amount(_cell(row, deposit_col))
        withdrawal = parse_amount(_cell(row, withdrawal_col))
        if not deposit and not withdrawal:
            continue
        description = " ".join(str(_cell(row, desc_col) or "").split())
        out.append({
            "row_index": index,
            "txn_date": txn_date,
            "description": description,
            "deposit": deposit,
            "withdrawal": withdrawal,
        })
    return out


def preview_rows(data_rows, headers, limit=5):
    """The first few rows as plain strings, for the mapping dialog."""
    width = len(headers)
    out = []
    for row in data_rows[:limit]:
        cells = []
        for index in range(width):
            value = _cell(row, index)
            if isinstance(value, (datetime, date)):
                value = value.strftime("%d-%m-%Y")
            cells.append("" if value is None else str(value).strip())
        out.append(cells)
    return out
