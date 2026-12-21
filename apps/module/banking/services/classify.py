"""Receipt, Payment or Contra — and the row identity that stops a double post.

The voucher mapping the client asked for is almost a one-liner:

    deposit  -> Receipt
    withdrawal -> Payment

with one exception that matters to the books. Moving money between two of
the org's *own* accounts is not a payment to anybody; in Tally it is a
Contra, and booking it as a Payment overstates both expenses and receipts
for the month. So the exception is decided by *what the other ledger is*,
not by the wording of the narration: if the ledger the operator picked is
itself one of the org's bank or cash accounts, the voucher is a Contra.

Which ledgers those are comes from the org's own setup — the parent groups
mapped under ``TallyConfig.payment_parents`` and ``receipt_parents``, which
is where Bank Accounts / Cash-in-Hand already live for the payment and
receipt vouchers. Nothing is guessed from ledger names.
"""

from __future__ import annotations

import hashlib
import logging

logger = logging.getLogger(__name__)


def bank_cash_ledger_ids(organization, cache=None):
    """Ids of the org's own bank/cash ledgers, as a set.

    Read from the groups the operator already mapped for the payment and
    receipt vouchers. An org that has mapped neither gets an empty set, and
    every row then classifies as Receipt/Payment — the safe direction: a
    wrong Contra silently nets two real accounts against each other, a
    wrong Payment is visible on the face of the voucher.
    """
    if organization is None:
        return set()
    if cache is not None and "bank_cash" in cache:
        return cache["bank_cash"]

    ids = set()
    try:
        from apps.module.tally.models import Ledger, TallyConfig

        config = TallyConfig.objects.filter(organization=organization).first()
        if config is not None:
            parents = list(config.payment_parents.all()) + list(config.receipt_parents.all())
            if parents:
                ids = set(
                    Ledger.objects
                    .filter(organization=organization, parent__in=parents)
                    .values_list("id", flat=True)
                )
    except Exception as exc:
        logger.warning("Could not read bank/cash ledgers (%s)", exc)
        ids = set()

    if cache is not None:
        cache["bank_cash"] = ids
    return ids


def classify_voucher_type(*, deposit, withdrawal, counter_ledger_id,
                          bank_cash_ids, statement_bank_ledger_id=None):
    """``"Receipt"`` | ``"Payment"`` | ``"Contra"`` for one row.

    *counter_ledger_id* is the ledger in the grid's Ledger column. When it
    is another of the org's own bank/cash accounts the movement is internal
    and posts as a Contra, whichever direction it went. Picking the
    statement's **own** bank account is not a transfer (it would be a
    voucher from an account to itself), so that case falls through.
    """
    if (counter_ledger_id
            and counter_ledger_id in (bank_cash_ids or set())
            and counter_ledger_id != statement_bank_ledger_id):
        return "Contra"
    return "Receipt" if deposit else "Payment"


def row_hash(*, bank_ledger_id, txn_date, description, deposit, withdrawal,
             occurrence=0):
    """A stable id for one bank movement.

    Built from the movement itself, not from where it sat in a file, so the
    same transaction arriving again in an overlapping statement hashes the
    same and is skipped. ``occurrence`` distinguishes genuinely identical
    movements on the same day — two ₹500 charges are two transactions, and
    both must survive; the occurrence counter is assigned in file order
    within a statement, so the overlapping re-import assigns the same ones.
    """
    parts = "|".join([
        str(bank_ledger_id or ""),
        txn_date.isoformat() if txn_date else "",
        " ".join(str(description or "").lower().split()),
        f"{deposit or 0:.2f}",
        f"{withdrawal or 0:.2f}",
        str(occurrence),
    ])
    return hashlib.sha256(parts.encode("utf-8")).hexdigest()


def assign_occurrences(parsed_rows):
    """Stamp each parsed row with its occurrence number among its twins."""
    seen = {}
    for row in parsed_rows:
        key = (
            row["txn_date"],
            " ".join(str(row.get("description") or "").lower().split()),
            f"{row['deposit']:.2f}",
            f"{row['withdrawal']:.2f}",
        )
        row["occurrence"] = seen.get(key, 0)
        seen[key] = row["occurrence"] + 1
    return parsed_rows
