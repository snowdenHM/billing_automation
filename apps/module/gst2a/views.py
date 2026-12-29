"""GSTR-2A import endpoints.

Upload a 2A workbook, review the rows it parsed, then post them into the
Tally Journal Entry (expense) feed. The posting itself lives in
:mod:`.services`.
"""

import logging

from django.db import IntegrityError
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import api_view, parser_classes, permission_classes
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.common import roles
from apps.common.permissions import HasOrgPermission, requires
from apps.common.utils import get_organization_from_request

from .models import Gst2AImport, Gst2ARow
from .parser import Gst2AParseError, parse_gstr2a
from apps.common.services.cross_posting import bank_duplicate_notes
from .serializers import (
    Gst2AImportSerializer,
    Gst2ARowIdsSerializer,
    Gst2ARowSerializer,
    Gst2AUploadSerializer,
)
from .services import create_vouchers, file_hash, store_invoices, update_row
from .sync import check_invoices, queue_invoices, reopen_invoices
from .validators import validate_gst2a_extension, validate_gst2a_size

logger = logging.getLogger(__name__)


def _rows_queryset(organization):
    return (
        Gst2ARow.objects
        .filter(organization=organization)
        .select_related(
            "vendor_ledger", "expense_ledger", "igst_ledger", "cgst_ledger",
            "sgst_ledger", "payment_ledger", "expense_bill", "vendor_bill", "payment_bill",
            "source_import",
        )
    )


@extend_schema(
    summary="List GSTR-2A imports",
    responses={200: Gst2AImportSerializer(many=True)},
    tags=["GST 2A"],
)
@requires(roles.VIEW_BILLS)
@api_view(["GET"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def gst2a_imports_list(request, org_id):
    organization = get_organization_from_request(request, org_id)
    imports = Gst2AImport.objects.filter(
        organization=organization,
    ).select_related("uploaded_by")
    return Response(Gst2AImportSerializer(imports, many=True).data)


@extend_schema(
    summary="Upload a GSTR-2A workbook",
    request=Gst2AUploadSerializer,
    responses={201: Gst2AImportSerializer},
    tags=["GST 2A"],
)
@requires(roles.UPLOAD_BILLS)
@api_view(["POST"])
@permission_classes([IsAuthenticated, HasOrgPermission])
@parser_classes([MultiPartParser, FormParser])
def gst2a_import_upload(request, org_id):
    organization = get_organization_from_request(request, org_id)
    serializer = Gst2AUploadSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    upload = serializer.validated_data["file"]

    from django.core.exceptions import ValidationError as DjangoValidationError
    try:
        validate_gst2a_extension(upload)
        validate_gst2a_size(upload)
    except DjangoValidationError as exc:
        return Response({"error": "; ".join(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)

    digest = file_hash(upload)
    existing = Gst2AImport.objects.filter(
        organization=organization, content_hash=digest,
    ).first()
    if existing:
        # Same bytes, same import. Re-uploading must not create a second
        # set of rows, and must not re-post what was already posted.
        return Response(
            {"already_uploaded": True, **Gst2AImportSerializer(existing).data},
            status=status.HTTP_200_OK,
        )

    import_obj = Gst2AImport(
        organization=organization,
        original_name=upload.name,
        content_hash=digest,
        uploaded_by=request.user if request.user.is_authenticated else None,
    )
    import_obj.file = upload
    try:
        import_obj.save()
    except IntegrityError:
        existing = Gst2AImport.objects.filter(
            organization=organization, content_hash=digest,
        ).first()
        if existing:
            return Response(
                {"already_uploaded": True, **Gst2AImportSerializer(existing).data},
                status=status.HTTP_200_OK,
            )
        raise

    try:
        parsed = parse_gstr2a(import_obj.file.path)
    except Gst2AParseError as exc:
        import_obj.status = Gst2AImport.Status.FAILED
        import_obj.parse_error = str(exc)
        import_obj.save(update_fields=["status", "parse_error"])
        return Response(
            {"error": str(exc), **Gst2AImportSerializer(import_obj).data},
            status=status.HTTP_400_BAD_REQUEST,
        )

    counts = store_invoices(import_obj, parsed)
    import_obj.refresh_from_db()
    return Response(
        {**Gst2AImportSerializer(import_obj).data, "rows": counts},
        status=status.HTTP_201_CREATED,
    )


@extend_schema(
    summary="GSTR-2A import detail with its rows",
    responses={200: Gst2AImportSerializer},
    tags=["GST 2A"],
)
@requires(roles.VIEW_BILLS)
@api_view(["GET"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def gst2a_import_detail(request, org_id, import_id):
    organization = get_organization_from_request(request, org_id)
    import_obj = get_object_or_404(
        Gst2AImport, id=import_id, organization=organization,
    )
    rows = _rows_queryset(organization).filter(source_import=import_obj)
    return Response({
        **Gst2AImportSerializer(import_obj).data,
        "rows": Gst2ARowSerializer(rows, many=True).data,
    })


@extend_schema(
    summary="Analyze a GST report: list its rows in GST Transactions",
    request=None,
    responses={200: Gst2AImportSerializer},
    tags=["GST 2A"],
)
@requires(roles.ANALYSE_BILLS)
@api_view(["POST"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def gst2a_import_analyze(request, org_id, import_id):
    organization = get_organization_from_request(request, org_id)
    import_obj = get_object_or_404(
        Gst2AImport, id=import_id, organization=organization,
    )
    if import_obj.status != Gst2AImport.Status.PARSED:
        failed = import_obj.status == Gst2AImport.Status.FAILED
        return Response(
            {"error": (
                import_obj.parse_error or "This report could not be read."
                if failed else "This report is already analysed."
            )},
            status=status.HTTP_409_CONFLICT,
        )
    import_obj.status = Gst2AImport.Status.IMPORTED
    import_obj.save(update_fields=["status"])
    return Response({
        **Gst2AImportSerializer(import_obj).data,
        "created": import_obj.rows.count(),
    })


@extend_schema(
    summary="Delete a GSTR-2A import",
    tags=["GST 2A"],
)
@requires(roles.TRASH_BILLS)
@api_view(["DELETE"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def gst2a_import_delete(request, org_id, import_id):
    organization = get_organization_from_request(request, org_id)
    import_obj = get_object_or_404(
        Gst2AImport, id=import_id, organization=organization,
    )
    posted = import_obj.rows.posted().count()
    if posted:
        return Response(
            {"error": f"{posted} row(s) already posted as vouchers."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if import_obj.status == Gst2AImport.Status.IMPORTED:
        return Response(
            {"error": "An analysed report cannot be deleted."},
            status=status.HTTP_409_CONFLICT,
        )
    # Django drops the row but not the stored file.
    if import_obj.file:
        import_obj.file.delete(save=False)
    import_obj.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema(
    summary="List parsed GSTR-2A rows",
    responses={200: Gst2ARowSerializer(many=True)},
    tags=["GST 2A"],
)
@requires(roles.VIEW_BILLS)
@api_view(["GET"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def gst2a_rows_list(request, org_id):
    organization = get_organization_from_request(request, org_id)
    # As with bank statements, a report's rows are listed once it is analysed.
    rows = _rows_queryset(organization).exclude(
        source_import__status=Gst2AImport.Status.PARSED,
    )

    import_id = request.query_params.get("import_id")
    if import_id:
        rows = rows.filter(source_import_id=import_id)

    state = request.query_params.get("status")
    if state == "pending":
        rows = rows.pending()
    elif state == "imported":
        rows = rows.posted()

    search = (request.query_params.get("search") or "").strip()
    if search:
        from django.db.models import Q
        rows = rows.filter(
            Q(invoice_number__icontains=search)
            | Q(supplier_name__icontains=search)
            | Q(supplier_gstin__icontains=search)
        )

    rows = list(rows)
    # The same bank charge can arrive here and in a bank statement. Mark
    # the overlap on both screens; posting is still the operator's call.
    notes = bank_duplicate_notes(organization, rows)
    return Response(
        Gst2ARowSerializer(
            rows, many=True, context={"duplicate_notes": notes},
        ).data
    )


@extend_schema(
    summary="Update the ledgers, voucher type and date of a GSTR-2A row",
    request=Gst2ARowSerializer,
    responses={200: Gst2ARowSerializer},
    tags=["GST 2A"],
)
@requires(roles.EDIT_BILLS)
@api_view(["PATCH"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def gst2a_row_update(request, org_id, row_id):
    organization = get_organization_from_request(request, org_id)
    row = get_object_or_404(Gst2ARow, id=row_id, organization=organization)
    if row.bill is not None:
        return Response(
            {"error": "This row has already been posted as a voucher."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    serializer = Gst2ARowSerializer(row, data=request.data, partial=True)
    serializer.is_valid(raise_exception=True)

    # Ledger ids must belong to this organisation — the serializer only
    # knows they are Ledger rows.
    from apps.module.tally.models import Ledger
    for field in ("vendor_ledger", "expense_ledger", "igst_ledger", "cgst_ledger", "sgst_ledger", "payment_ledger"):
        ledger = serializer.validated_data.get(field)
        if ledger and not Ledger.objects.filter(
            pk=ledger.pk, organization=organization,
        ).exists():
            return Response(
                {"error": f"{field} does not belong to this organization."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    update_row(row, serializer.validated_data)
    row.refresh_from_db()
    return Response(Gst2ARowSerializer(row).data)


@extend_schema(
    summary="Create Purchase, Payment or Journal vouchers from GSTR-2A rows",
    tags=["GST 2A"],
)
@requires(roles.ANALYSE_BILLS)
@api_view(["POST"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def gst2a_create_journal_entries(request, org_id):
    organization = get_organization_from_request(request, org_id)
    rows = _rows_queryset(organization).pending()

    import_id = request.data.get("import_id")
    if import_id:
        rows = rows.filter(source_import_id=import_id)
    row_ids = request.data.get("row_ids")
    if row_ids:
        rows = rows.filter(id__in=row_ids)

    rows = list(rows)
    if not rows:
        return Response(
            {"error": "No rows left to import."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # An invoice still missing a ledger waits; it does not hold back the
    # ones that are ready.
    missing = {
        r.invoice_key: r.invoice_number for r in rows
        if not r.vendor_ledger_id or not r.expense_ledger_id
    }
    ready = [r for r in rows if r.invoice_key not in missing]
    if not ready:
        return Response(
            {
                "error": "Pick a vendor and expense ledger first.",
                "invoices": sorted(set(missing.values())),
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    result = create_vouchers(organization, ready, user=request.user)
    result["skipped"] = sorted(set(missing.values()))
    http_status = (
        status.HTTP_201_CREATED if result["created"] else status.HTTP_400_BAD_REQUEST
    )
    return Response(result, status=http_status)


def _selected_rows(request, org_id):
    """The workspace and the row ids a bulk action was sent."""
    organization = get_organization_from_request(request, org_id)
    serializer = Gst2ARowIdsSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    return organization, serializer.validated_data["row_ids"]


@extend_schema(
    summary="Check GSTR-2A invoices before syncing",
    description="Runs the sync gate on the selected invoices, without queueing.",
    request=Gst2ARowIdsSerializer,
    tags=["GST 2A"],
)
@requires(roles.EDIT_BILLS)
@api_view(["POST"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def gst2a_rows_save(request, org_id):
    organization, row_ids = _selected_rows(request, org_id)
    ready, blocked = check_invoices(organization, row_ids)
    return Response({"saved": ready, "blocked": blocked})


@extend_schema(
    summary="Queue GSTR-2A invoices for Tally",
    description="Creates the vouchers still missing and queues them all.",
    request=Gst2ARowIdsSerializer,
    tags=["GST 2A"],
)
@requires(roles.SYNC_BILLS)
@api_view(["POST"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def gst2a_rows_sync(request, org_id):
    organization, row_ids = _selected_rows(request, org_id)
    queued, blocked = queue_invoices(organization, row_ids, request.user)
    return Response({"queued": queued, "blocked": blocked})


@extend_schema(
    summary="Move GSTR-2A invoices back to Draft",
    description="Removes vouchers Tally has not confirmed, so the rows can be edited.",
    request=Gst2ARowIdsSerializer,
    tags=["GST 2A"],
)
@requires(roles.SYNC_BILLS)
@api_view(["POST"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def gst2a_rows_unqueue(request, org_id):
    organization, row_ids = _selected_rows(request, org_id)
    reopened, blocked = reopen_invoices(organization, row_ids, request.user)
    return Response({"unqueued": reopened, "blocked": blocked})
