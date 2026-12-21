"""A GSTR-2A workbook shaped like the portal's own export.

Two header rows, data from the third, and the five ledger columns the
operator fills in on the right.
"""

from io import BytesIO

from openpyxl import Workbook

TOP_HEADERS = {
    1: "GSTIN of supplier",
    2: "Trade/Legal name of the Supplier",
    3: "Invoice details",
    7: "Place of supply",
    8: "Supply Attract Reverse Charge",
    9: "Rate (%)",
    10: "Taxable Value (\u20b9)",
    11: "Tax Amount",
    15: "GSTR-1/IFF/GSTR-1A/5 Filing Status",
}

SUB_HEADERS = {
    3: "Invoice number",
    4: "Invoice type",
    5: "Invoice Date",
    6: "Invoice Value (\u20b9)",
    11: "Integrated Tax  (\u20b9)",
    12: "Central Tax (\u20b9)",
    13: "State/UT tax (\u20b9)",
    14: "Cess  (\u20b9)",
    25: "Vendor Ledger (Option to create new)",
    26: "Expense / Purchase Ledger",
    27: "IGST Ledger",
    28: "CGST Ledger",
    29: "SGST Ledger",
}

# (column index, key) for the values a test row supplies.
ROW_COLUMNS = (
    (1, "gstin"), (2, "name"), (3, "invoice_number"), (4, "invoice_type"),
    (5, "invoice_date"), (6, "invoice_value"), (7, "place_of_supply"),
    (8, "reverse_charge"), (9, "rate"), (10, "taxable_value"), (11, "igst"),
    (12, "cgst"), (13, "sgst"), (14, "cess"),
    (25, "vendor_ledger"), (26, "expense_ledger"), (27, "igst_ledger"),
    (28, "cgst_ledger"), (29, "sgst_ledger"),
)

DEFAULTS = {
    "gstin": "06AAHCT0310N1ZG",
    "name": "TRUETECH SERVICES PRIVATE LIMITED",
    "invoice_number": "TTSPL/26-27/0735",
    "invoice_type": "R",
    "invoice_date": "02-07-2026",
    "invoice_value": 63809,
    "place_of_supply": "Haryana",
    "reverse_charge": "N",
    "rate": 18,
    "taxable_value": 54075,
    "igst": 0,
    "cgst": 4866.75,
    "sgst": 4866.75,
    "cess": 0,
}


def row(**overrides):
    return {**DEFAULTS, **overrides}


def total_row(base, **overrides):
    """The portal's per-invoice subtotal row for *base*."""
    return {
        **base,
        "invoice_number": f"{base['invoice_number']}-Total",
        "rate": "-",
        **overrides,
    }


def workbook_bytes(rows, sheet_title="GST"):
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title

    for column, text in TOP_HEADERS.items():
        ws.cell(row=3, column=column, value=text)
    for column, text in SUB_HEADERS.items():
        ws.cell(row=4, column=column, value=text)

    for index, data in enumerate(rows, start=5):
        for column, key in ROW_COLUMNS:
            if key in data and data[key] is not None:
                ws.cell(row=index, column=column, value=data[key])

    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return buffer.getvalue()
