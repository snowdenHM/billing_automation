"""Transactions section of Banking — the grid, and the batch sync to Tally."""

import logging

from django.db import transaction as db_transaction
from django.db.models import F, Q
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date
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

SYNC_RELATIONS = (
    "statement", "bank_ledger", "ledger",
    "igst_ledger", "cgst_ledger", "sgst_ledger",
)


def _is_locked(txn) -> bool:
    """True only once Tally has confirmed the voucher is posted.

    Queued (``status=Synced``, ``tally_synced=False``) stays editable, as
    every other feed in this product already decides it — see the
    re-verification rule in ``tally/views/vendor_bills.py``, which names
    that state "Synced (not posted)". The connector does not implement
    ``transactions/tally_status/`` for banking yet, so ``tally_synced``
    can stay false indefinitely; locking on the queue state would strand
    every queued row with no way back. ``transactions_unqueue`` is how a
    row leaves the feed, which is a different need from editing it.
    """
    return bool(txn.tally_synced)


def _blocking_reason(txn, organization):
    """Why this row cannot be synced yet, or ``None``.

    The single gate for Save and Sync alike: building the payload is what
    knows the rules, so asking it is the only way the two actions cannot
    drift apart.
    """
    try:
        prepare_transaction_sync_data(txn, organization)
    except ValueError as exc:
        return str(exc)
    return None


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

    # The same box the GST Transactions screen has: what the statement
    # printed, plus the ledger the operator picked, so a row can be found
    # by either.
    search = (request.query_params.get("search") or "").strip()
    if search:
        queryset = queryset.filter(
            Q(description__icontains=search)
            | Q(ledger__name__icontains=search)
            | Q(bank_ledger__name__icontains=search)
        )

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


def _parse_voucher_date(value):
    """A ``YYYY-MM-DD`` date, or ``None`` to go back to the default."""
    if not value:
        return None
    try:
        parsed = parse_date(str(value))
    except ValueError:
        parsed = None
    if parsed is None:
        raise ValueError(f"'{value}' is not a valid voucher date.")
    return parsed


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

    if "voucher_date" in patch:
        txn.voucher_date = _parse_voucher_date(patch["voucher_date"])
        changed.append("voucher_date")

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


def _apply_patches(request, organization):
    """Apply a request's ``transactions`` list.

    Returns ``(updated, locked, error_response)``; exactly one of the
    first pair and the last is meaningful. Shared by update and save so
    the two cannot disagree about what an edit means.
    """
    patches = request.data.get("transactions")
    if not isinstance(patches, list) or not patches:
        return None, None, Response(
            {"error": "Nothing to update",
             "message": "Send a transactions list.",
             "error_code": "NO_TRANSACTIONS"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    ids = [p.get("id") for p in patches if p.get("id")]
    rows = {
        str(t.id): t
        for t in BankTransaction.objects
        .filter(organization=organization, id__in=ids)
        .select_related(*SYNC_RELATIONS)
    }
    bank_cash_ids = bank_cash_ledger_ids(organization)
    ledger_cache = {}

    updated, locked = [], []
    with db_transaction.atomic():
        for patch in patches:
            txn = rows.get(str(patch.get("id")))
            if txn is None:
                continue
            if _is_locked(txn):
                # A posted voucher is Tally's record now; editing the
                # row here would only make the two disagree.
                locked.append(str(txn.id))
                continue
            try:
                changed = _apply_patch(txn, patch, organization, bank_cash_ids, ledger_cache)
            except ValueError as exc:
                return None, None, Response(
                    {"error": "Invalid update", "message": str(exc),
                     "error_code": "INVALID_TRANSACTION_UPDATE"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if changed:
                txn.save(update_fields=sorted(set(changed)) + ["updated_at"])
            updated.append(txn)

    return updated, locked, None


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

    updated, locked, failed = _apply_patches(request, organization)
    if failed is not None:
        return failed

    return Response({
        "count": len(updated),
        "locked": locked,
        "results": BankTransactionSerializer(updated, many=True).data,
    })


@extend_schema(
    summary="Save bank transactions",
    description="Persist edits and run the sync gate, without queueing.",
    tags=["Banking"],
)
@requires(roles.EDIT_BILLS)
@api_view(["POST"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def transactions_save(request, org_id):
    """Save = update + the sync gate, and nothing is queued.

    The Verify button on the bill screens, for this grid: it writes what
    the operator typed and then tells them which rows Tally would refuse,
    while they are still looking at them. ``transactions_sync`` runs the
    same gate, so a clean Save means a Sync that queues everything.
    """
    organization, error = _org_or_404(request, org_id)
    if error:
        return error

    updated, locked, failed = _apply_patches(request, organization)
    if failed is not None:
        return failed

    blocked = []
    for txn in updated:
        reason = _blocking_reason(txn, organization)
        if reason:
            blocked.append({"id": str(txn.id), "reason": reason})

    return Response({
        "saved": len(updated),
        "blocked": blocked,
        "locked": locked,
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
        .select_related(*SYNC_RELATIONS)
    )

    queued, blocked = [], []
    for txn in rows:
        # The same gate Save runs: refuse a row the bridge would choke on
        # while the operator is still looking at it, rather than at poll
        # time when nobody is.
        reason = _blocking_reason(txn, organization)
        if reason:
            blocked.append({"id": str(txn.id), "reason": reason})
            continue
        queued.append(txn)

    if queued:
        # Clearing the hand-over stamp is what makes a deliberate re-send
        # work: the feed serves a voucher once, and queueing it again is
        # the operator saying to send it again.
        BankTransaction.objects.filter(id__in=[t.id for t in queued]).update(
            status=BankTransaction.Status.SYNCED,
            tally_sync_message=None,
            handed_over_at=None,
            # Today unless the operator chose another date.
            voucher_date=Coalesce(F("voucher_date"), timezone.localdate()),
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
    summary="Pull queued bank transactions back to Draft",
    description="Reopen a row that is queued but not yet posted in Tally.",
    tags=["Banking"],
)
@requires(roles.SYNC_BILLS)
@api_view(["POST"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def transactions_unqueue(request, org_id):
    """The way back out of ``status=Synced``.

    Queueing locks the row, but ``tally_synced`` only becomes true when
    the bridge calls ``transactions/tally_status/`` — which the connector
    does not implement for banking yet. Without this, a row queued by
    mistake would be uneditable forever. A row the bridge *has* confirmed
    is Tally's record and is refused here.
    """
    organization, error = _org_or_404(request, org_id)
    if error:
        return error

    ids = request.data.get("transaction_ids") or []
    if not isinstance(ids, list) or not ids:
        return Response(
            {"error": "Nothing selected",
             "message": "Select the transactions to reopen.",
             "error_code": "NO_TRANSACTIONS"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    rows = list(
        BankTransaction.objects
        .filter(organization=organization, id__in=ids)
        .select_related(*SYNC_RELATIONS)
    )
    reopen = [t for t in rows if not t.tally_synced]
    blocked = [
        {"id": str(t.id), "reason": "Already posted to Tally."}
        for t in rows if t.tally_synced
    ]

    if reopen:
        BankTransaction.objects.filter(id__in=[t.id for t in reopen]).update(
            status=BankTransaction.Status.DRAFT,
            tally_sync_message=None,
            handed_over_at=None,
            updated_at=timezone.now(),
        )

    return Response({
        "unqueued": len(reopen),
        "blocked": blocked,
        "results": BankTransactionSerializer(
            BankTransaction.objects.filter(id__in=[t.id for t in reopen])
            .select_related(*SYNC_RELATIONS),
            many=True,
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
            # Served once. See ``BankTransaction.handed_over_at``.
            handed_over_at__isnull=True,
        )
        .select_related("statement", "bank_ledger", "bank_ledger__parent",
                        "ledger", "ledger__parent",
                        "igst_ledger", "igst_ledger__parent",
                        "cgst_ledger", "cgst_ledger__parent",
                        "sgst_ledger", "sgst_ledger__parent")
        .order_by("txn_date", "row_index")[:SYNC_FEED_MAX_TRANSACTIONS]
    )

    xml_payload, included, skipped = build_batch_payload(rows, organization)
    for entry in skipped:
        BankTransaction.objects.filter(id=entry["id"]).update(
            tally_sync_message=f"Not sent to Tally — {entry['reason']}",
        )
    # Only what is actually in the envelope is marked as handed over. A
    # row left out for being unbuildable stays in the feed, because the
    # operator can still fix it.
    if included:
        BankTransaction.objects.filter(id__in=[t.id for t in included]).update(
            handed_over_at=timezone.now(),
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
