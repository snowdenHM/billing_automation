"""Render an imported 2A invoice as a PNG, to hang on the bill's ``file``.

``TallyExpenseBill.file`` is not nullable and its validator accepts only
pdf/png/jpg, so the source workbook cannot be attached to the voucher
itself (it hangs off the ``Gst2AImport`` instead). What the operator
opening a journal entry needs to see is the 2A rows that produced it, so
those rows are drawn as the document.

Pillow is already a dependency; nothing new is pulled in for this.
"""

from PIL import Image, ImageDraw, ImageFont

_FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
_WIDTH = 1000
_MARGIN = 28
_LINE_HEIGHT = 26


def _font(size, bold=False):
    path = _FONT_PATH.replace("DejaVuSans.ttf", "DejaVuSans-Bold.ttf") if bold else _FONT_PATH
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default(size=size)


def render_invoice_png(invoice, source_name=""):
    """PNG bytes showing one invoice's GSTR-2A rows.

    *invoice* is a parsed invoice dict from :mod:`.parser`.
    """
    header = [
        ("Supplier", invoice["supplier_name"] or "-"),
        ("GSTIN", invoice["supplier_gstin"]),
        ("Invoice no.", invoice["invoice_number"]),
        ("Invoice date", invoice["invoice_date"].strftime("%d-%m-%Y") if invoice["invoice_date"] else "-"),
        ("Invoice value", f"{invoice['invoice_value']:.2f}"),
        ("Place of supply", invoice.get("place_of_supply") or "-"),
        ("Reverse charge", "Yes" if invoice.get("reverse_charge") else "No"),
    ]
    columns = ("Rate", "Taxable value", "IGST", "CGST", "SGST", "Cess")
    offsets = (_MARGIN, 160, 400, 550, 700, 850)

    rows = [
        (
            line["rate"] or "-",
            f"{line['taxable_value']:.2f}",
            f"{line['igst']:.2f}",
            f"{line['cgst']:.2f}",
            f"{line['sgst']:.2f}",
            f"{line['cess']:.2f}",
        )
        for line in invoice["lines"]
    ]

    height = (
        _MARGIN * 2 + _LINE_HEIGHT * (len(header) + len(rows) + 5) + 40
    )
    image = Image.new("RGB", (_WIDTH, height), "white")
    draw = ImageDraw.Draw(image)

    title_font = _font(22, bold=True)
    label_font = _font(15, bold=True)
    body_font = _font(15)

    y = _MARGIN
    draw.text((_MARGIN, y), "GSTR-2A invoice", font=title_font, fill="black")
    y += _LINE_HEIGHT + 8
    if source_name:
        draw.text((_MARGIN, y), f"Source: {source_name}", font=body_font, fill="#555555")
        y += _LINE_HEIGHT

    for label, value in header:
        draw.text((_MARGIN, y), f"{label}", font=label_font, fill="#333333")
        draw.text((220, y), str(value), font=body_font, fill="black")
        y += _LINE_HEIGHT

    y += 10
    draw.line([(_MARGIN, y), (_WIDTH - _MARGIN, y)], fill="#999999")
    y += 10

    for column, x in zip(columns, offsets):
        draw.text((x, y), column, font=label_font, fill="#333333")
    y += _LINE_HEIGHT

    for row in rows:
        for cell, x in zip(row, offsets):
            draw.text((x, y), cell, font=body_font, fill="black")
        y += _LINE_HEIGHT

    from io import BytesIO

    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()
