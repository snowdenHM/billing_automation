"""Bank-statement PDFs built byte by byte, for the PDF parser's tests.

There is no PDF *writer* in this project's dependencies (pdfplumber only
reads), and adding reportlab to ship one test fixture is not worth a
dependency. A statement PDF is a handful of strings at known coordinates
plus optional ruling lines, so this writes the PDF directly — which has
the better property anyway: the tests state the exact x positions the
column reconstruction is supposed to cope with, instead of hoping a
layout engine produced them.
"""

from __future__ import annotations

#: Landscape A4, as every Indian bank's statement export is.
PAGE_WIDTH = 842
PAGE_HEIGHT = 595

#: ``(x, header, right_aligned)`` — an ICICI-shaped layout: the narration
#: is wide and left-aligned, the money columns are right-aligned, and
#: Withdrawal comes before Deposit.
COLUMNS = [
    (40, "Txn Date", False),
    (110, "Transaction Remarks", False),
    (430, "Withdrawal Amt (INR)", True),
    (560, "Deposit Amt (INR)", True),
    (680, "Balance (INR)", True),
]

ROWS = [
    ["01-07-2026", "NEFT DR-AGGARWAL TRADE LINK-PAYMENT", "5,000.00", "", "45,000.00"],
    ["02-07-2026", "UPI/CR/SPECTRUM CUSTOMER/INV", "", "12,500.00", "57,500.00"],
    ["03-07-2026", "TRF TO HDFC CURRENT A/C", "1,43,193.55", "", "37,500.00"],
    ["03-07-2026", "BANK CHARGES GST", "590.00", "", "36,910.00"],
]

_FONT_SIZE = 8
#: Helvetica's average advance at 1pt, close enough to place a
#: right-aligned number under its header.
_CHAR_WIDTH = 0.5


def _escape(text):
    return str(text).replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")


def build_pdf(pages, *, with_text=True):
    """``pages`` → PDF bytes.

    Each page is ``{"texts": [(x, y, size, string)], "lines": [(x0,y0,x1,y1)]}``
    with y measured from the bottom, as PDF user space does. ``with_text``
    False writes the ruling lines only — a page with no text layer, which
    is what a scanned statement looks like to pdfplumber.
    """
    objects = {}
    count = len(pages)
    page_ids = [3 + 2 * i for i in range(count)]
    content_ids = [4 + 2 * i for i in range(count)]
    font_id = 3 + 2 * count

    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[2] = f"<< /Type /Pages /Kids [{kids}] /Count {count} >>".encode()

    for index, page in enumerate(pages):
        objects[page_ids[index]] = (
            f"<< /Type /Page /Parent 2 0 R "
            f"/MediaBox [0 0 {PAGE_WIDTH} {PAGE_HEIGHT}] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> "
            f"/Contents {content_ids[index]} 0 R >>"
        ).encode()

        ops = [f"0.5 w {x0} {y0} m {x1} {y1} l S"
               for x0, y0, x1, y1 in page.get("lines", ())]
        if with_text:
            ops += [
                f"BT /F1 {size} Tf 1 0 0 1 {x} {y} Tm ({_escape(text)}) Tj ET"
                for x, y, size, text in page.get("texts", ())
            ]
        stream = "\n".join(ops).encode("latin-1")
        objects[content_ids[index]] = (
            f"<< /Length {len(stream)} >>".encode()
            + b"\nstream\n" + stream + b"\nendstream"
        )

    objects[font_id] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"

    out = bytearray(b"%PDF-1.4\n")
    offsets = {}
    for num in sorted(objects):
        offsets[num] = len(out)
        out += f"{num} 0 obj\n".encode() + objects[num] + b"\nendobj\n"

    xref_at = len(out)
    size = max(objects) + 1
    out += f"xref\n0 {size}\n".encode() + b"0000000000 65535 f \n"
    for num in range(1, size):
        out += f"{offsets.get(num, 0):010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {size} /Root 1 0 R >>\n"
        f"startxref\n{xref_at}\n%%EOF\n"
    ).encode()
    return bytes(out)


def _row_texts(y, values, size=_FONT_SIZE):
    """One statement line placed under ``COLUMNS``."""
    out = []
    for (x, header, right_aligned), value in zip(COLUMNS, values):
        if not value:
            continue
        if right_aligned:
            width = len(header) * size * _CHAR_WIDTH
            x = x + width - len(str(value)) * size * _CHAR_WIDTH
        out.append((x, y, size, value))
    return out


def statement_page(rows, *, header=True, preamble=False, footer=True,
                   wrapped_after=None, top=510, junk_lines=0):
    """A page's ``texts``, plus the y each row was drawn at.

    ``wrapped_after`` is the index of the row whose description continues
    onto the next line — the case that must fold into the row above
    rather than become a row with a date and no amounts.
    """
    texts = []
    y = top
    # A bank's PDF can carry a whole page of address block and notices
    # above the table — more lines than read_table's header scan looks at,
    # which is why the PDF branch drops them itself.
    for line in range(junk_lines):
        texts.append((40, top + 60 + 11 * line, 7,
                      f"Branch notice line {line + 1} - not part of the table"))
    if preamble:
        texts += [
            (40, y + 50, 11, "Spectrum Poly Pack - Account Statement"),
            (40, y + 35, 8, "Account Number 001234567890"),
            (40, y + 20, 8, "Period 01-07-2026 to 31-07-2026"),
        ]
    if header:
        texts += [(x, y, _FONT_SIZE, name) for x, name, _ in COLUMNS]
        y -= 20
    for index, values in enumerate(rows):
        texts += _row_texts(y, values)
        y -= 16
        if wrapped_after == index:
            texts.append((110, y, _FONT_SIZE, "REF 9988776655 BRANCH MUMBAI ANDHERI"))
            y -= 16
    if footer:
        texts.append((40, 40, 7, "Page 1 of 1 - computer generated statement"))
    return texts


def ruling_lines(row_count, *, header=True, top=510):
    """Horizontal and vertical rules boxing the table in."""
    first = top + 10
    last = top + 10 - (20 if header else 0) - 16 * row_count
    lines = []
    y = first
    lines.append((30, y, 780, y))
    if header:
        y -= 20
        lines.append((30, y, 780, y))
    for _ in range(row_count):
        y -= 16
        lines.append((30, y, 780, y))
    edges = [30] + [x - 10 for x, _, _ in COLUMNS[1:]] + [780]
    lines += [(x, first, x, last) for x in edges]
    return lines


def whitespace_statement(rows=None, *, wrapped_after=None, preamble=True,
                         junk_lines=0):
    """A statement held together by alignment alone — no rules drawn."""
    rows = ROWS if rows is None else rows
    return build_pdf([{
        "texts": statement_page(rows, preamble=preamble, junk_lines=junk_lines,
                                wrapped_after=wrapped_after),
    }])


def ruled_statement(rows=None):
    """A statement that draws its own table."""
    rows = ROWS if rows is None else rows
    return build_pdf([{
        "texts": statement_page(rows, footer=False),
        "lines": ruling_lines(len(rows)),
    }])


def two_page_statement(first=None, second=None, *, header_on_page_two=True):
    """Two pages; the second repeats the column header, as banks do."""
    first = ROWS[:2] if first is None else first
    second = ROWS[2:] if second is None else second
    return build_pdf([
        {"texts": statement_page(first, preamble=True)},
        {"texts": statement_page(second, header=header_on_page_two)},
    ])


def scanned_statement():
    """A page with ruling lines and no text layer at all."""
    return build_pdf([{
        "texts": statement_page(ROWS),
        "lines": ruling_lines(len(ROWS)),
    }], with_text=False)
