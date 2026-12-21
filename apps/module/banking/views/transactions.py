"""Transactions section of Banking — the grid, and the batch sync to Tally."""

import logging

from django.db import transaction as db_transaction
from django.http import HttpResponse
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.common import roles
from apps.common.permissions import (
    HasOrgPermission, OrganizationAPIKeyOrBearerToken, requires,
)
from apps.module.tally.models import Ledger

from ..models import BankTransaction
from apps.common.services.cross_posting import gst2a_duplicate_notes
from ..serializers import BankTransactionSerializer
from ..services.classify import bank_cash_ledger_ids, classify_voucher_type
from ..services.gst import split_inclusive
from ..services.payload import build_batch_payload, prepare_transaction_sync_data
from .statements import _org_or_404

logger = logging.getLogger(__name__)

#: One batch handed to the Tally bridge. Same reasoning as the bill feeds:
#: a backlog built in one request is what times the connector out, and the
#: bridge polls repeatedly so it drains.
SYNC_FEED_MAX_TRANSACTIONS = 200

LEDGER_FIELDS = ("ledger", "igst_ledger", "cgst_ledger", "sgst_ledger")
MONEY_FIELDS = ("taxable_value", "igst", "cgst", "sgst")


@extend_schema(summary="List bank transactions", tags=["Banking"])
@requires(roles.VIEW_BILLS)
@api_view(["GET"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def transactions_list(request, org_id):
    organization, error = _org_or_404(request, org_id)
    if error:
        return error

    queryset = (
        BankTransaction.objects
        .filter(organization=organization)
        .select_related("statement", "bank_ledger", "ledger")
    )
    for param, field in (
        ("statement", "statement_id"),
        ("bank_ledger", "bank_ledger_id"),
    ):
        value = request.query_params.get(param)
        if value:
            queryset = queryset.filter(**{field: value})
    state = (request.query_params.get("status") or "").strip()
    if state:
        queryset = queryset.filter(status__iexact=state)
    voucher_type = (request.query_params.get("voucher_type") or "").strip()
    if voucher_type:
        queryset = queryset.filter(voucher_type__iexact=voucher_type)

    rows = list(queryset)
    # A bank charge is also an invoice in GSTR-2A. Mark the overlap on
    # both screens; posting is still the operator's call.
    notes = gst2a_duplicate_notes(organization, rows)
    data = BankTransactionSerializer(
        rows, many=True, context={"duplicate_notes": notes},
    ).data
    return Response({"count": len(data), "results": data})


def _resolve_ledger(organization, value, cache):
    """A Ledger in this org by id, or ``None``. Raises on a foreign id."""
    if value in (None, "", "null"):
        return None
    if value in cache:
        return cache[value]
    ledger = Ledger.objects.filter(organization=organization, id=value).first()
    if ledger is None:
        raise ValueError("Ledger not found in this organization.")
    cache[value] = ledger
    return ledger


def _apply_patch(txn, patch, organization, bank_cash_ids, ledger_cache):
    """Apply one row's edits. Returns the changed field names."""
    changed = []

    for field in LEDGER_FIELDS:
        if field not in patch:
            continue
        ledger = _resolve_ledger(organization, patch[field], ledger_cache)
        setattr(txn, field, ledger)
        changed.append(field)

    if "voucher_type" in patch:
        value = str(patch["voucher_type"] or "").strip().title()
        if value not in BankTransaction.VoucherType.values:
            raise ValueError(f"Unknown voucher type '{patch['voucher_type']}'.")
        txn.voucher_type = value
        txn.voucher_type_locked = True
        changed += ["voucher_type", "voucher_type_locked"]
    elif "ledger" in changed and not txn.voucher_type_locked:
        # Re-classify on a ledger change: picking another of the org's own
        # bank accounts is what makes a row a Contra, and the operator
        # should not have to say so twice. An operator who set the type by
        # hand is never overruled.
        txn.voucher_type = classify_voucher_type(
            deposit=txn.deposit,
            withdrawal=txn.withdrawal,
            counter_ledger_id=txn.ledger_id,
            bank_cash_ids=bank_cash_ids,
            statement_bank_ledger_id=txn.bank_ledger_id,
        )
        changed.append("voucher_type")

    if "enable_gst" in patch:
        txn.enable_gst = bool(patch["enable_gst"])
        changed.append("enable_gst")
    if "gst_rate" in patch:
        txn.gst_rate = str(patch["gst_rate"] or "").strip()
        changed.append("gst_rate")

    explicit_money = [f for f in MONEY_FIELDS if f in patch]
    for field in explicit_money:
        setattr(txn, field, patch[field] or 0)
        changed.append(field)

    # A Contra carries no GST — a transfer between your own accounts is
    # not a supply. Clearing it here rather than refusing the edit keeps
    # the grid honest when a row is re-classified after GST was filled.
    if txn.voucher_type == BankTransaction.VoucherType.CONTRA and txn.enable_gst:
        txn.enable_gst = False
        changed.append("enable_gst")

    needs_split = (
        txn.enable_gst
        and txn.gst_rate
        and not explicit_money
        and ({"enable_gst", "gst_rate", "igst_ledger"} & set(changed))
    )
    if needs_split:
        taxable, igst, cgst, sgst = split_inclusive(
            txn.amount, txn.gst_rate, interstate=bool(txn.igst_ledger_id),
        )
        txn.taxable_value, txn.igst, txn.cgst, txn.sgst = taxable, igst, cgst, sgst
        changed += list(MONEY_FIELDS)
    elif "enable_gst" in changed and not txn.enable_gst:
        txn.taxable_value = txn.igst = txn.cgst = txn.sgst = 0
        txn.gst_rate = ""
        changed += list(MONEY_FIELDS) + ["gst_rate"]

    return changed


@extend_schema(
    summary="Update bank transactions",
    description="Patch one or many rows: ledger, voucher type, GST.",
    tags=["Banking"],
)
@requires(roles.EDIT_BILLS)
@api_view(["POST"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def transactions_update(request, org_id):
    organization, error = _org_or_404(request, org_id)
    if error:
        return error

    patches = request.data.get("transactions")
    if not isinstance(patches, list) or not patches:
        return Response(
            {"error": "Nothing to update",
             "message": "Send a transactions list.",
             "error_code": "NO_TRANSACTIONS"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    ids = [p.get("id") for p in patches if p.get("id")]
    rows = {
        str(t.id): t
        for t in BankTransaction.objects.filter(organization=organization, id__in=ids)
    }
    bank_cash_ids = bank_cash_ledger_ids(organization)
    ledger_cache = {}

    updated = []
    with db_transaction.atomic():
        for patch in patches:
            txn = rows.get(str(patch.get("id")))
            if txn is None:
                continue
            if txn.tally_synced:
                # A posted voucher is Tally's record now; editing the row
                # here would only make the two disagree.
                continue
            try:
                changed = _apply_patch(txn, patch, organization, bank_cash_ids, ledger_cache)
            except ValueError as exc:
                return Response(
                    {"error": "Invalid update", "message": str(exc),
                     "error_code": "INVALID_TRANSACTION_UPDATE"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if changed:
                txn.save(update_fields=sorted(set(changed)) + ["updated_at"])
            updated.append(txn)

    return Response({
        "count": len(updated),
        "results": BankTransactionSerializer(updated, many=True).data,
    })


@extend_schema(summary="Delete a bank transaction", tags=["Banking"])
@requires(roles.DELETE_BILLS)
@api_view(["DELETE"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def transaction_delete(request, org_id, transaction_id):
    organization, error = _org_or_404(request, org_id)
    if error:
        return error

    txn = BankTransaction.objects.filter(
        organization=organization, id=transaction_id,
    ).first()
    if txn is None:
        return Response(
            {"error": "Not found", "message": "Transaction not found.",
             "error_code": "TRANSACTION_NOT_FOUND"},
            status=status.HTTP_404_NOT_FOUND,
        )
    if txn.tally_synced:
        return Response(
            {"error": "Already posted",
             "message": "This transaction is already in Tally.",
             "error_code": "TRANSACTION_SYNCED"},
            status=status.HTTP_409_CONFLICT,
        )

    txn.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema(
    summary="Queue bank transactions for Tally",
    description="Mark the selected rows Synced so the bridge picks them up.",
    tags=["Banking"],
)
@requires(roles.SYNC_BILLS)
@api_view(["POST"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def transactions_sync(request, org_id):
    organization, error = _org_or_404(request, org_id)
    if error:
        return error

    ids = request.data.get("transaction_ids") or []
    if not isinstance(ids, list) or not ids:
        return Response(
            {"error": "Nothing selected",
             "message": "Select the transactions to sync.",
             "error_code": "NO_TRANSACTIONS"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    rows = list(
        BankTransaction.objects
        .filter(organization=organization, id__in=ids, tally_synced=False)
        .select_related("statement", "bank_ledger", "ledger",
                        "igst_ledger", "cgst_ledger", "sgst_ledger")
    )

    queued, blocked = [], []
    for txn in rows:
        try:
            # Built and thrown away: the point is to refuse a row the
            # bridge would choke on while the operator is still looking
            # at it, rather than at poll time when nobody is.
            prepare_transaction_sync_data(txn, organization)
        except ValueError as exc:
            blocked.append({"id": str(txn.id), "reason": str(exc)})
            continue
        queued.append(txn)

    if queued:
        BankTransaction.objects.filter(id__in=[t.id for t in queued]).update(
            status=BankTransaction.Status.SYNCED,
            tally_sync_message=None,
            updated_at=timezone.now(),
        )

    return Response({
        "queued": len(queued),
        "blocked": blocked,
        "results": BankTransactionSerializer(
            BankTransaction.objects.filter(id__in=[t.id for t in queued]), many=True,
        ).data,
    })


@extend_schema(
    summary="Bank transaction batch for the Tally bridge",
    description="XML envelope of Receipt / Payment / Contra vouchers.",
    tags=["Tally TCP"],
)
@api_view(["GET"])
@permission_classes([OrganizationAPIKeyOrBearerToken])
def transactions_sync_list(request, org_id):
    organization, error = _org_or_404(request, org_id)
    if error:
        return error

    rows = (
        BankTransaction.objects
        .filter(
            organization=organization,
            status=BankTransaction.Status.SYNCED,
            tally_synced=False,
        )
        .select_related("statement", "bank_ledger", "bank_ledger__parent",
                        "ledger", "ledger__parent",
                        "igst_ledger", "igst_ledger__parent",
                        "cgst_ledger", "cgst_ledger__parent",
                        "sgst_ledger", "sgst_ledger__parent")
        .order_by("txn_date", "row_index")[:SYNC_FEED_MAX_TRANSACTIONS]
    )

    xml_payload, _included, skipped = build_batch_payload(rows, organization)
    for entry in skipped:
        BankTransaction.objects.filter(id=entry["id"]).update(
            tally_sync_message=f"Not sent to Tally — {entry['reason']}",
        )
    return HttpResponse(xml_payload, content_type="application/xml; charset=utf-8")


@extend_schema(
    summary="Tally callback for bank transactions",
    description="The bridge reports which vouchers it posted.",
    tags=["Tally TCP"],
)
@api_view(["POST"])
@permission_classes([OrganizationAPIKeyOrBearerToken])
def transactions_tally_status(request, org_id):
    organization, error = _org_or_404(request, org_id)
    if error:
        return error

    payload = request.data if isinstance(request.data, dict) else {}
    updated = 0
    for txn_id, result in payload.items():
        txn = BankTransaction.objects.filter(
            organization=organization, id=txn_id,
        ).first()
        if txn is None:
            continue
        if isinstance(result, dict):
            synced = bool(result.get("status") in (True, "true", "True", "success"))
            message = result.get("message") or None
        else:
            synced = bool(result)
            message = None
        txn.tally_synced = synced
        txn.tally_sync_message = message
        txn.save(update_fields=["tally_synced", "tally_sync_message", "updated_at"])
        updated += 1

    return Response({"updated": updated})
