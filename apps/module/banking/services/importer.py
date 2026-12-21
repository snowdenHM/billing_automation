"""Turn an uploaded statement into BankTransaction rows."""

from __future__ import annotations

import logging

from django.db import transaction as db_transaction

from .classify import assign_occurrences, bank_cash_ledger_ids, classify_voucher_type, row_hash
from .column_mapper import (
    clean_column_map, header_signature, remember_column_map, validate_column_map,
)
from .ledger_match import match_narration, party_ledger_candidates
from .statement_parser import StatementParseError, parse_transactions, read_table

logger = logging.getLogger(__name__)


class StatementImportError(Exception):
    """The statement cannot be analysed as asked."""


def analyse_statement(statement, column_map=None, *, learn=True):
    """Read *statement* and create its transactions.

    Returns ``{"created": n, "duplicates": n, "parsed": n}``.

    Re-running on a statement that was already analysed is safe and is the
    second half of duplicate protection: every row is keyed by what the
    movement *is*, so the rows that already exist are counted as
    duplicates rather than inserted again. (The first half is the file's
    content hash, which stops the re-upload before it gets here.)
    """
    from ..models import BankStatement, BankTransaction

    organization = statement.organization
    try:
        with statement.file.open("rb") as handle:
            headers, data_rows = read_table(handle, statement.file.name)
    except StatementParseError as exc:
        raise StatementImportError(str(exc)) from exc
    except Exception as exc:
        logger.exception("Could not read statement %s", statement.id)
        raise StatementImportError(f"Could not read the uploaded file ({exc}).") from exc

    signature = header_signature(headers)
    resolved = clean_column_map(column_map)
    error = validate_column_map(resolved, len(headers))
    if error:
        raise StatementImportError(error)

    parsed = assign_occurrences(parse_transactions(data_rows, resolved))
    if not parsed:
        raise StatementImportError(
            "No transactions found. Check that the right columns are mapped."
        )

    bank_cash_ids = bank_cash_ledger_ids(organization)
    candidates = party_ledger_candidates(organization)

    existing_hashes = set(
        BankTransaction.objects
        .filter(organization=organization)
        .values_list("row_hash", flat=True)
    )

    to_create = []
    duplicates = 0
    for row in parsed:
        digest = row_hash(
            bank_ledger_id=statement.bank_ledger_id,
            txn_date=row["txn_date"],
            description=row["description"],
            deposit=row["deposit"],
            withdrawal=row["withdrawal"],
            occurrence=row["occurrence"],
        )
        if digest in existing_hashes:
            duplicates += 1
            continue
        existing_hashes.add(digest)

        ledger = match_narration(row["description"], candidates)
        to_create.append(BankTransaction(
            organization=organization,
            statement=statement,
            bank_ledger_id=statement.bank_ledger_id,
            row_index=row["row_index"],
            txn_date=row["txn_date"],
            description=row["description"],
            deposit=row["deposit"],
            withdrawal=row["withdrawal"],
            ledger=ledger,
            voucher_type=classify_voucher_type(
                deposit=row["deposit"],
                withdrawal=row["withdrawal"],
                counter_ledger_id=getattr(ledger, "id", None),
                bank_cash_ids=bank_cash_ids,
                statement_bank_ledger_id=statement.bank_ledger_id,
            ),
            row_hash=digest,
        ))

    dates = [r["txn_date"] for r in parsed if r["txn_date"]]
    with db_transaction.atomic():
        if to_create:
            BankTransaction.objects.bulk_create(to_create, ignore_conflicts=True)
        statement.status = BankStatement.Status.ANALYSED
        statement.header_signature = signature
        statement.column_map = resolved
        statement.row_count = len(parsed)
        statement.duplicate_row_count = duplicates
        statement.period_start = min(dates) if dates else None
        statement.period_end = max(dates) if dates else None
        statement.processing_error = None
        statement.save(update_fields=[
            "status", "header_signature", "column_map", "row_count",
            "duplicate_row_count", "period_start", "period_end",
            "processing_error", "updated_at",
        ])

    if learn:
        remember_column_map(
            organization=organization,
            signature=signature,
            headers=headers,
            column_map=resolved,
            bank_ledger=statement.bank_ledger,
        )

    return {"created": len(to_create), "duplicates": duplicates, "parsed": len(parsed)}
