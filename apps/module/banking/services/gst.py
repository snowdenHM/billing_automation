"""Split a bank amount into taxable value and GST.

The client's grid calls the column "Taxable Value (Bank amount less GST)",
so the bank amount is tax-INCLUSIVE: a ₹590 bank charge at 18% is ₹500 of
service and ₹90 of GST, not ₹590 plus ₹90. Getting that backwards
overstates the expense by the tax, which is also the amount being claimed
as credit, so it shows up twice.

Intra-state (CGST+SGST) against inter-state (IGST) is not guessable from a
narration, so it follows the ledgers the operator picked: an IGST ledger
on the row means inter-state, otherwise the tax halves.
"""

from __future__ import annotations

import re
from decimal import Decimal, ROUND_HALF_UP

Q2 = Decimal("0.01")


def rate_fraction(gst_rate):
    """``"18%"`` / ``18`` → ``Decimal("0.18")``. Unparseable → 0."""
    match = re.match(r"^\s*([\d.]+)\s*%?\s*$", str(gst_rate or ""))
    if not match:
        return Decimal("0")
    try:
        return Decimal(match.group(1)) / Decimal("100")
    except Exception:
        return Decimal("0")


def _q(value):
    return Decimal(value).quantize(Q2, rounding=ROUND_HALF_UP)


def split_inclusive(bank_amount, gst_rate, *, interstate):
    """``(taxable, igst, cgst, sgst)`` for a tax-inclusive *bank_amount*."""
    amount = _q(bank_amount or 0)
    fraction = rate_fraction(gst_rate)
    if amount <= 0 or fraction <= 0:
        return amount, Decimal("0.00"), Decimal("0.00"), Decimal("0.00")

    taxable = _q(amount / (Decimal("1") + fraction))
    tax = _q(amount - taxable)
    if interstate:
        return taxable, tax, Decimal("0.00"), Decimal("0.00")
    half = _q(tax / 2)
    # The odd paisa goes to CGST so the two halves still add to the tax.
    return taxable, Decimal("0.00"), _q(tax - half), half
