"""Statements section of Banking — upload, list, map columns, analyse.

Stored and listed like a purchase bill: one row per uploaded file, with
its status, and an Analyze button that turns it into transactions.
"""

import logging

from django.db.models import Count
from django.http import HttpResponse
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import api_view, parser_classes, permission_classes
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.common import roles
from apps.common.permissions import HasOrgPermission, requires
from apps.common.services.content_hash import compute_file_hash, find_hash_duplicate
from apps.common.utils import get_organization_from_request
from apps.module.tally.models import Ledger

from ..models import BankStatement
from ..serializers import BankStatementSerializer
from ..services.column_mapper import (
    REQUIRED_FIELDS, header_signature, resolve_column_map,
)
from ..services.importer import StatementImportError, analyse_statement
from ..services.statement_parser import StatementParseError, preview_rows, read_table

logger = logging.getLogger(__name__)

TEMPLATE_HEADERS = ["Date", "Description", "Deposit", "Withdrawal"]


def _org_or_404(request, org_id):
    organization = get_organization_from_request(request, org_id)
    if organization:
        return organization, None
    return None, Response(
        {
            "error": "Organization Access Denied",
            "message": f"Organization with ID {org_id} not found or you do not have access to it.",
            "error_code": "ORG_NOT_FOUND",
        },
        status=status.HTTP_404_NOT_FOUND,
    )


@extend_schema(summary="List bank statements", tags=["Banking"])
@requires(roles.VIEW_BILLS)
@api_view(["GET"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def statements_list(request, org_id):
    organization, error = _org_or_404(request, org_id)
    if error:
        return error

    queryset = (
        BankStatement.objects
        .filter(organization=organization)
        .select_related("bank_ledger", "uploaded_by")
        .annotate(transaction_count=Count("transactions"))
    )
    bank_ledger = request.query_params.get("bank_ledger")
    if bank_ledger:
        queryset = queryset.filter(bank_ledger_id=bank_ledger)
    state = (request.query_params.get("status") or "").strip()
    if state:
        queryset = queryset.filter(status__iexact=state)

    data = BankStatementSerializer(queryset, many=True).data
    return Response({"count": len(data), "results": data})


@extend_schema(summary="Upload a bank statement", tags=["Banking"])
@requires(roles.UPLOAD_BILLS)
@api_view(["POST"])
@permission_classes([IsAuthenticated, HasOrgPermission])
@parser_classes([MultiPartParser, FormParser])
def statements_upload(request, org_id):
    organization, error = _org_or_404(request, org_id)
    if error:
        return error

    upload = request.FILES.get("file")
    if upload is None:
        return Response(
            {"error": "No file", "message": "Attach the statement file.",
             "error_code": "NO_FILE"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    bank_ledger_id = request.data.get("bank_ledger")
    bank_ledger = Ledger.objects.filter(
        organization=organization, id=bank_ledger_id,
    ).first() if bank_ledger_id else None
    if bank_ledger is None:
        return Response(
            {"error": "Bank account required",
             "message": "Pick the bank or cash account this statement belongs to.",
             "error_code": "BANK_LEDGER_REQUIRED"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Statements are NOT metered against the monthly bill quota. The
    # quota counts bills, and a bill is one AI analysis: that is the cost
    # the plan prices. A statement runs no model at all — it is a sheet
    # read with openpyxl, or a PDF grid rebuilt from glyph positions with
    # pdfplumber, neither of which costs a token — and one upload can carry three
    # hundred transactions, so counting it as one bill would undercharge
    # while counting its rows as bills would make a month's banking
    # consume an entire plan. Neither is what the plan sells.
    content_hash = compute_file_hash(upload)
    existing = find_hash_duplicate(BankStatement, organization, content_hash)

    statement = BankStatement(
        organization=organization,
        bank_ledger=bank_ledger,
        file=upload,
        original_filename=getattr(upload, "name", "")[:255],
        content_hash=content_hash,
        uploaded_by=request.user if request.user.is_authenticated else None,
    )
    if existing is not None:
        statement.is_duplicate = True
        statement.duplicate_description = (
            f"Same file as {existing.statement_name}, uploaded "
            f"{existing.created_at:%d-%m-%Y}."
        )
    try:
        statement.full_clean(exclude=["statement_name", "organization", "bank_ledger"])
    except Exception as exc:
        return Response(
            {"error": "Invalid file", "message": str(exc), "error_code": "INVALID_FILE"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    statement.save()

    data = BankStatementSerializer(statement).data
    data["transaction_count"] = 0
    return Response(data, status=status.HTTP_201_CREATED)


@extend_schema(
    summary="Preview a statement's columns",
    description="Header row, first rows, and the column mapping to offer.",
    tags=["Banking"],
)
@requires(roles.VIEW_BILLS)
@api_view(["GET"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def statement_preview(request, org_id, statement_id):
    organization, error = _org_or_404(request, org_id)
    if error:
        return error

    statement = BankStatement.objects.filter(
        organization=organization, id=statement_id,
    ).select_related("bank_ledger").first()
    if statement is None:
        return Response(
            {"error": "Not found", "message": "Statement not found.",
             "error_code": "STATEMENT_NOT_FOUND"},
            status=status.HTTP_404_NOT_FOUND,
        )

    try:
        with statement.file.open("rb") as handle:
            headers, data_rows = read_table(handle, statement.file.name)
    except StatementParseError as exc:
        return Response(
            {"error": "Unreadable statement", "message": str(exc),
             "error_code": "STATEMENT_UNREADABLE"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    except Exception as exc:
        logger.exception("Preview failed for statement %s", statement.id)
        return Response(
            {"error": "Unreadable statement", "message": str(exc),
             "error_code": "STATEMENT_UNREADABLE"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    column_map, origin = resolve_column_map(
        organization=organization,
        headers=headers,
        supplied=statement.column_map or None,
    )[:2]

    return Response({
        "statement": str(statement.id),
        "headers": headers,
        "rows": preview_rows(data_rows, headers),
        "column_map": column_map,
        # "remembered" is what the FE uses to skip the mapping step: this
        # bank's export has been mapped before and needs no second answer.
        "column_map_source": origin,
        "header_signature": header_signature(headers),
        "required_fields": list(REQUIRED_FIELDS),
    })


def _already_analysed(message):
    """Analyze closes once a statement is analysed; re-running it would
    duplicate every transaction. Delete stays open."""
    return Response(
        {"error": "Already analysed", "message": message,
         "error_code": "STATEMENT_ALREADY_ANALYSED"},
        status=status.HTTP_409_CONFLICT,
    )


@extend_schema(
    summary="Analyze a statement's transactions",
    description="Create BankTransaction rows from the statement.",
    tags=["Banking"],
)
@requires(roles.ANALYSE_BILLS)
@api_view(["POST"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def statement_analyze(request, org_id, statement_id):
    organization, error = _org_or_404(request, org_id)
    if error:
        return error

    statement = BankStatement.objects.filter(
        organization=organization, id=statement_id,
    ).select_related("bank_ledger").first()
    if statement is None:
        return Response(
            {"error": "Not found", "message": "Statement not found.",
             "error_code": "STATEMENT_NOT_FOUND"},
            status=status.HTTP_404_NOT_FOUND,
        )

    if statement.status == BankStatement.Status.ANALYSED:
        return _already_analysed("This statement is already analysed.")

    supplied = request.data.get("column_map")
    if not supplied:
        try:
            with statement.file.open("rb") as handle:
                headers, _ = read_table(handle, statement.file.name)
        except Exception as exc:
            return Response(
                {"error": "Unreadable statement", "message": str(exc),
                 "error_code": "STATEMENT_UNREADABLE"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        supplied = resolve_column_map(organization=organization, headers=headers)[0]

    try:
        result = analyse_statement(statement, supplied)
    except StatementImportError as exc:
        statement.processing_error = str(exc)
        statement.save(update_fields=["processing_error", "updated_at"])
        return Response(
            {"error": "Analysis failed", "message": str(exc),
             "error_code": "STATEMENT_ANALYSIS_FAILED"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    statement.refresh_from_db()
    data = BankStatementSerializer(statement).data
    data["transaction_count"] = statement.transactions.count()
    data.update(result)
    return Response(data)


@extend_schema(summary="Delete a bank statement", tags=["Banking"])
@requires(roles.DELETE_BILLS)
@api_view(["DELETE"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def statement_delete(request, org_id, statement_id):
    organization, error = _org_or_404(request, org_id)
    if error:
        return error

    statement = BankStatement.objects.filter(
        organization=organization, id=statement_id,
    ).first()
    if statement is None:
        return Response(
            {"error": "Not found", "message": "Statement not found.",
             "error_code": "STATEMENT_NOT_FOUND"},
            status=status.HTTP_404_NOT_FOUND,
        )

    posted = statement.transactions.filter(tally_synced=True).count()
    if posted:
        return Response(
            {"error": "Already posted",
             "message": f"{posted} transaction(s) from this statement are already in Tally.",
             "error_code": "STATEMENT_HAS_SYNCED_ROWS"},
            status=status.HTTP_409_CONFLICT,
        )

    # An analysed statement used to be undeletable. A wrongly analysed
    # file then stayed for ever with no way out. The guard that matters is
    # the one above: rows already in Tally cannot be taken back. Anything
    # short of that goes, transactions included.
    statement.file.delete(save=False)
    statement.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema(
    summary="Download the statement template",
    description="Fallback for a bank export the column mapper cannot read.",
    tags=["Banking"],
)
@requires(roles.VIEW_BILLS)
@api_view(["GET"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def statement_template(request, org_id):
    organization, error = _org_or_404(request, org_id)
    if error:
        return error

    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Statement"
    sheet.append(TEMPLATE_HEADERS)
    for index, width in enumerate((14, 60, 16, 16), start=1):
        sheet.column_dimensions[chr(64 + index)].width = width

    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = 'attachment; filename="bank-statement-template.xlsx"'
    workbook.save(response)
    return response
