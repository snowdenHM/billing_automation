# apps/module/tally/views/payment_bills.py
#
# Structural clone of ``expense_bills.py`` for the Payment Voucher stack.
# Same request shape, same response shape — the only behavioural
# differences are:
#   * Payable/Paid ledger defaults to blank (user picks Bank/Cash).
#   * Sync payload emits ``"voucher_type": "Payment"`` instead of "Journal".
# Downstream Tally TCP/TDL handler must know how to route a Payment
# voucher; the XML shape and ledger structure are unchanged.

import copy
import json
import logging
import os
import random
from datetime import datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO

from PyPDF2 import PdfReader
from django.conf import settings
from django.utils import timezone
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema, OpenApiResponse
from pdf2image import convert_from_bytes
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, parser_classes
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.common.pagination import DefaultPagination
from apps.common import roles
from apps.common.services import approval as approval_service
from apps.common.permissions import HasOrgPermission, IsOrgAdmin, requires, OrganizationAPIKeyOrBearerToken
from apps.common.models import BillActivity
from apps.common.services.activity import (
    BILL_FIELD_LABELS, diff_fields, record_activity, snapshot_bill_fields,
)
from apps.common.services.suggestions import (
    remember_party_choices,
)
from apps.common.utils import (
    get_organization_from_request, calculate_string_similarity,
    safe_get_nested, parse_bill_date, normalize_company_name,
    normalize_product_gst
)
from apps.common.services.party_defaults import (
    recall_party_default,
    remember_party_ledger_only,
    resolve_line_defaults,
)
from apps.common.converters import safe_decimal, to_decimal, to_int, safe_float_convert
from apps.common.services.forex import convert_sync_payload_to_inr
from apps.common.services.duplicate_detection import check_duplicate_bill, update_bill_duplicate_metadata
from apps.common.services.pdf_processing import split_pdf_to_bills
from apps.common.services.bill_analysis import analyze_bill_file, get_expense_bill_prompt
from apps.organizations.models import Organization
from .journal_common import (
    JournalFeed,
    update_analyzed_journal_bill_data,
    learn_journal_party_default,
    update_analyzed_journal_products,
    process_journal_analysis_data,
    prepare_journal_sync_data,
    extract_journal_bill_number,
    extract_journal_line_items,
    find_journal_tax_ledger,
    process_existing_journal_analysis_data,
    classify_money_mode,
    extract_journal_lines_from_properties,
    journal_bill_analyze,
    resolve_journal_tax_ledger,
    structured_journal_bill_data,
    journal_sync_external_handler,
    sync_journal_bill_external,
    verify_journal_bill,
)
from ..models import (
    set_printed_round_off,
    TallyPaymentBill,
    TallyPaymentAnalyzedBill,
    TallyPaymentAnalyzedProduct,
    TallyPaymentConsolidatedProduct,
    TallyPaymentGstLine,
    Ledger,
    ParentLedger,
    TallyConfig,
    TallyVendorBill
)
from .vendor_bills import (
    _sync_data_to_xml, _clean_tally_text, _ledger_parent_name, SYNC_FEED_MAX_BILLS,
    PAYMENT_EMIT_LEDGER_EXTRAS,
)
from ..serializers import (
    TallyPaymentBillSerializer,
    TallyPaymentAnalyzedBillSerializer,
    PaymentBillUploadSerializer,
    PaymentBillAnalysisRequestSerializer,
    PaymentBillVerificationSerializer,
    PaymentBillSyncRequestSerializer,
    PaymentBillSyncResponseSerializer
)

# OpenAI Client – no longer used directly; AI analysis is handled by common services
from ..reverse_charge import RCM_RATE_MARKER, rcm_choices_from_payload, sync_rcm_lines

logger = logging.getLogger(__name__)


# ============================================================================
# Helper aliases (duplicates removed – now imported from apps.common)
# ============================================================================

# Backward-compatible aliases for local call-sites
_to_decimal = to_decimal
_to_int = to_int
safe_int_convert = to_int
parse_payment_bill_date = parse_bill_date


# Sentinel strings the FE historically sent when a ledger slot was left blank.
# Backend guard is case-insensitive — a "no tax ledger" round-trip must not
# spawn a bogus ledger on re-verify.
_BLANK_LEDGER_SENTINELS = frozenset({
    "", "no tax ledger", "no coa ledger", "no purchase ledger", "none", "null",
})


def _classify_payment_mode(ledger):
    """Bank/Cash category for the money ledger — see ``journal_common``."""
    return classify_money_mode(ledger)


def _is_blank_payment_ledger(value):
    return not value or str(value).strip().lower() in _BLANK_LEDGER_SENTINELS


def _resolve_payment_tax_ledger(entry, tax_type, organization):
    """UUID-first ledger resolve — see ``journal_common``."""
    return resolve_journal_tax_ledger(entry, tax_type, organization)


def check_duplicate_tally_payment_bill(bill, organization):
    """Wrapper: delegates to apps.common.services.duplicate_detection.check_duplicate_bill."""
    return check_duplicate_bill(bill, organization, TallyPaymentBill)


# ---------------------------------------------------------------------------
# AI payload readers
#
# Payment vouchers are analysed with ``get_expense_bill_prompt`` (see
# ``analyze_payment_bill_with_ai``), so the model returns line items under
# ``expenses`` and the invoice number under ``invoiceNumber`` — the same
# shape ``expense_bills.py`` consumes.
#
# This module used to read ``payments`` and ``billNumber``, keys the prompt
# never emits. The result was silent: analysis "succeeded", the header
# amounts came through, but every voucher landed with zero line items and an
# empty ``bill_no``. Both readers below accept the legacy spellings too, so
# anything already stored under the old keys still loads.
# ---------------------------------------------------------------------------

def extract_payment_line_items(data):
    """The AI line items, whichever key the payload carries."""
    return extract_journal_line_items(data, alt_key="payments")


def extract_payment_bill_number(data):
    """The invoice number, either key spelling."""
    return extract_journal_bill_number(data)


def analyze_payment_bill_with_ai(bill, organization):
    """Analyze payment bill using OpenAI API — delegates to shared service."""
    logger.info(f"Starting AI analysis for payment bill {bill.id}, file: {bill.file.name}")

    try:
        json_data = analyze_bill_file(bill.file.path, bill.file.name, get_expense_bill_prompt(), bill=bill)
        logger.info(f"AI analysis successful for payment bill {bill.id}")
    except Exception as e:
        logger.error(f"AI analysis failed for payment bill {bill.id}: {e}")
        raise Exception(f"AI processing failed: {str(e)}")

    # Process and save extracted data
    return process_payment_analysis_data(bill, json_data, organization)


def validate_payment_bill_ownership(json_data, organization):
    """Validate if the payment bill belongs to the organization — delegates to shared service.

    Checks the ``to`` field (customer/recipient). Lenient when no customer info
    is present (common for general receipts).
    """
    from apps.common.services.ownership import validate_bill_ownership_simple
    return validate_bill_ownership_simple(
        json_data, organization, check_field='to', allow_empty=True,
        bill_type='payment bill',
    )


def process_payment_analysis_data(bill, json_data, organization):
    """A fresh AI response into an analysed voucher — see ``journal_common``."""
    return process_journal_analysis_data(bill, json_data, organization, PAYMENT_FEED)


def extract_payments_from_properties(json_data):
    """Line items out of the schema-shaped payload."""
    return extract_journal_lines_from_properties(json_data, alt_key="payments")


def find_appropriate_payment_tax_ledger(organization, igst_val, cgst_val, sgst_val,
                                        ledger_type='bill', rate=None):
    """A tax ledger off the rate table, the input-GST side of it."""
    return find_journal_tax_ledger(organization, igst_val, cgst_val, sgst_val,
                                  PAYMENT_FEED, ledger_type=ledger_type, rate=rate)


def find_payment_vendor_ledger(company_name, organization, vendor_gst=None):
    """Delegates to shared find_tally_vendor_ledger in helpers."""
    from .helpers import find_tally_vendor_ledger
    return find_tally_vendor_ledger(
        company_name, organization, vendor_gst=vendor_gst,
        use_config_threshold=True, gst_search_scope='all',
        fallback_all_ledgers=True
    )


def process_pdf_splitting_payment(pdf_file, organization, file_type, uploaded_by):
    """Split PDF into individual pages and create separate payment bills"""
    return split_pdf_to_bills(
        pdf_file=pdf_file,
        organization=organization,
        file_type=file_type,
        uploaded_by=uploaded_by,
        bill_model=TallyPaymentBill,
        filename_prefix="BM-Payment-Page"
    )


# ============================================================================
# API Views
# ✅
@extend_schema(
    summary="List Payment Bills",
    description="Get all payment bills for the organization",
    responses={200: TallyPaymentBillSerializer(many=True)},
    tags=['Tally Payment Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def payment_bills_list(request, org_id):
    """Get all payment bills for the organization."""
    from .bill_helpers import bills_list_base
    return bills_list_base(
        request, org_id,
        bill_model=TallyPaymentBill,
        serializer_class=TallyPaymentBillSerializer,
        include_ownership_filter=False,  # Payment doesn't have ownership filter
    )


# ✅
@extend_schema(
    summary="Upload Payment Bills",
    description="Upload single or multiple payment bill files (PDF, JPG, PNG). Supports both single file and multiple file uploads.",
    request=PaymentBillUploadSerializer,
    responses={201: TallyPaymentBillSerializer(many=True)},
    tags=['Tally Payment Bills']
)
@requires(roles.UPLOAD_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
@parser_classes([MultiPartParser, FormParser])
def payment_bills_upload(request, org_id):
    """Handle single or multiple payment bill file uploads with PDF splitting support"""
    from .bill_helpers import bills_upload_base
    from ..tasks import enqueue_payment_bill_processing, split_pdf_bill_payment

    return bills_upload_base(
        request=request,
        org_id=org_id,
        bill_model=TallyPaymentBill,
        upload_serializer_class=PaymentBillUploadSerializer,
        response_serializer_class=TallyPaymentBillSerializer,
        pdf_split_func=process_pdf_splitting_payment,
        enqueue_func=enqueue_payment_bill_processing,
        bill_type_label="payment",
        pdf_split_task_fn=split_pdf_bill_payment,
    )


# ✅
@extend_schema(
    summary="Check Bill Processing Status",
    description="Check the status of background processing for an payment bill",
    responses={200: "Bill processing status information"},
    tags=['Tally Payment Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def payment_bill_processing_status(request, org_id, bill_id):
    """Check the processing status of an payment bill"""
    from .bill_helpers import bill_processing_status_base
    return bill_processing_status_base(request, org_id, bill_id, TallyPaymentBill, "Payment")


# ✅
@extend_schema(
    summary="Analyze Payment Bill",
    description="Analyse a payment voucher with the AI service to extract its data",
    request=PaymentBillAnalysisRequestSerializer,
    responses={
        200: TallyPaymentAnalyzedBillSerializer,
        400: OpenApiResponse(description="Analysis failed")
    },
    tags=['Tally Payment Bills']
)
@requires(roles.ANALYSE_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def payment_bill_analyze(request, org_id):
    """Analyze a payment bill — see ``journal_common``."""
    return journal_bill_analyze(request, org_id, PAYMENT_FEED)


def process_existing_payment_analysis_data(bill, existing_data, organization):
    """Rebuild from a stored payload — see ``journal_common``."""
    return process_existing_journal_analysis_data(
        bill, existing_data, organization, PAYMENT_FEED,
    )


# ============================================================================
# Get Payment Bill Detail
# ✅
@extend_schema(
    summary="Get Payment Bill Detail",
    description="Get detailed information about a specific payment bill including analysis data",
    responses={200: "TallyPaymentBillDetailSerializer"},
    tags=['Tally Payment Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def payment_bill_detail(request, org_id, bill_id):
    """Get payment bill detail including analysis data using proper serializer"""
    from ..serializers import TallyPaymentBillDetailSerializer
    from .bill_helpers import bill_detail_base
    return bill_detail_base(request, org_id, bill_id, TallyPaymentBill, TallyPaymentBillDetailSerializer)


# ===========================================================================
# Payment Bill Verify View
# ✅
@extend_schema(
    summary="Verify Payment Bill",
    description="Verify analyzed payment bill data and mark as verified",
    request=PaymentBillVerificationSerializer,
    responses={200: TallyPaymentAnalyzedBillSerializer},
    tags=['Tally Payment Bills']
)
@requires(roles.VERIFY_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def payment_bill_verify(request, org_id):
    """Verify analyzed payment bill with user modifications"""
    return verify_journal_bill(request, org_id, PAYMENT_FEED)


def update_analyzed_payment_bill_data(analyzed_bill, analyzed_data, organization):
    """The verify screen's corrections — see ``journal_common``."""
    return update_analyzed_journal_bill_data(
        analyzed_bill, analyzed_data, organization, PAYMENT_FEED,
    )


def find_or_create_payment_chart_of_accounts_ledger(coa_name, organization):
    """Delegates to shared find_coa_ledger in helpers."""
    from .helpers import find_coa_ledger
    return find_coa_ledger(coa_name, organization)


def find_or_create_payment_vendor_ledger(vendor_name, vendor_data, organization):
    """Delegates to shared find_or_create_tally_vendor_ledger in helpers."""
    from .helpers import find_or_create_tally_vendor_ledger
    return find_or_create_tally_vendor_ledger(
        vendor_name, vendor_data, organization,
        default_parent_name=None, create_default_parent=False
    )


def find_or_create_payment_tax_ledger(ledger_name, tax_type, organization):
    """Delegates to shared find_or_create_tally_tax_ledger in helpers."""
    from .helpers import find_or_create_tally_tax_ledger
    return find_or_create_tally_tax_ledger(ledger_name, tax_type, organization)


def update_analyzed_payment_products(analyzed_bill, payment_items, organization):
    """The voucher's lines from the verify payload — see ``journal_common``."""
    return update_analyzed_journal_products(
        analyzed_bill, payment_items, organization, PAYMENT_FEED,
    )


def _learn_party_default(analyzed_bill, organization):
    """What this party's vouchers post to — see ``journal_common``."""
    return learn_journal_party_default(analyzed_bill, organization, PAYMENT_FEED)


def get_structured_payment_bill_data(analyzed_bill, organization):
    """The detail page's reload body — see ``journal_common``."""
    return structured_journal_bill_data(analyzed_bill, organization, PAYMENT_FEED)


# ============================================================================
# Payment Bill Sync View
# ✅
@extend_schema(
    summary="Sync Payment Bill",
    description="Sync verified payment bill with Tally system",
    request=PaymentBillSyncRequestSerializer,
    responses={200: PaymentBillSyncResponseSerializer},
    tags=['Tally Payment Bills']
)
@requires(roles.SYNC_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def payment_bill_sync(request, org_id):
    """Sync verified payment bill with Tally"""
    serializer = PaymentBillSyncRequestSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({
            'error': 'Invalid Sync Request',
            'message': 'The payment bill sync request data is invalid. Please ensure the bill_id is provided and valid.',
            'details': serializer.errors,
            'error_code': 'INVALID_EXPENSE_SYNC_REQUEST'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    bill_id = serializer.validated_data['bill_id']
    organization = get_organization_from_request(request, org_id)

    try:
        bill = TallyPaymentBill.objects.alive().get(id=bill_id, organization=organization)

        blocked = approval_service.gate_sync(bill, organization)
        if blocked:
            message, code = blocked
            return Response({
                'error': 'Approval Required',
                'message': message,
                'error_code': code,
            }, status=status.HTTP_409_CONFLICT)
        analyzed_bill = TallyPaymentAnalyzedBill.objects.get(selected_bill=bill)
    except (TallyPaymentBill.DoesNotExist, TallyPaymentAnalyzedBill.DoesNotExist):
        return Response({
            'error': 'Payment Bill or Analysis Data Not Found',
            'message': f'Payment bill with ID {bill_id} or its analyzed data not found. Please ensure the payment bill exists and has been analyzed.',
            'error_code': 'EXPENSE_BILL_OR_ANALYSIS_NOT_FOUND'
        }, status=status.HTTP_404_NOT_FOUND)

    if bill.status != TallyPaymentBill.BillStatus.VERIFIED:
        return Response({
            'error': 'Payment Bill Not Ready for Sync',
            'message': f'Payment bill must be in "Verified" status to sync with Tally. Current status: {bill.status}. Please verify the payment bill first.',
            'current_status': bill.status,
            'required_status': 'Verified',
            'error_code': 'EXPENSE_BILL_NOT_VERIFIED'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # Payment voucher needs a Vendor ledger picked before it can be synced.
    if analyzed_bill.vendor is None:
        return Response({
            'error': 'Vendor Not Selected',
            'message': 'This payment has no Vendor ledger picked. Select one before syncing to Tally.',
            'error_code': 'VENDOR_MISSING',
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # Payment Mode (the actual Bank/Cash ledger) is required too — the
    # sync XML posts its Bank/Cash entry using this ledger (Correction 26).
    if analyzed_bill.payment_mode is None:
        return Response({
            'error': 'Payment Mode Not Selected',
            'message': 'This payment has no Payment Mode (Bank/Cash) ledger picked. Select one before syncing to Tally.',
            'error_code': 'PAYMENT_MODE_MISSING',
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # Master-sync check is advisory (see vendor_bills.py note).
    from .bill_sync_guard import find_pending_masters
    pending_masters = find_pending_masters(analyzed_bill)

    # Pre-flight the feed's own builder before anything is marked Synced.
    #
    # Two builders exist per voucher type and they do not validate the
    # same things: this endpoint uses ``get_structured_payment_bill_data`` while the
    # ``sync_bills`` feed Tally actually collects uses ``payment_sync_payload``,
    # and only the latter refuses an unbalanced voucher. So a voucher
    # could be marked Synced here, show as Synced on screen for ever,
    # and be silently dropped from every feed the TCP bridge read —
    # the skip is logged server-side and says nothing to the operator.
    # Observed on a payment and a receipt voucher whose debits and
    # credits did not agree.
    #
    # Running it here changes no payload: it is the same function the
    # feed calls, and its result is discarded. It only moves the
    # refusal to the moment the person clicks Sync.
    try:
        payment_sync_payload(analyzed_bill, organization)
    except ValueError as ve:
        return Response({
            'error': 'Voucher Cannot Be Posted',
            'message': str(ve),
            'error_code': 'SYNC_PAYLOAD_INVALID',
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    try:
        sync_data = get_structured_payment_bill_data(analyzed_bill, organization)

        # Reset sync flags on every fresh attempt so the Tally Sync Status
        # modal doesn't show a stale error from the previous try.
        bill.status = TallyPaymentBill.BillStatus.SYNCED
        bill.tally_synced = False
        bill.tally_sync_message = ""
        bill.save(update_fields=['status', 'tally_synced', 'tally_sync_message'])

        # Queued, not posted. The POSTED event is written later by Tally's
        # own status callback, which is the only thing that knows.
        record_activity(
            bill, BillActivity.Action.SYNC_REQUESTED,
            actor=request.user, summary="Sent to Tally",
        )

        tally_state = "confirmed" if bill.tally_synced else "pending_tally"

        try:
            sync_response = payment_bill_sync_external_handler(sync_data, org_id, organization)
            return Response({
                "message": (
                    "Payment bill queued for Tally sync"
                    if tally_state == "pending_tally"
                    else "Payment bill synced to Tally"
                ),
                "bill_id": str(bill_id),
                "status": "Synced",
                "tally_sync_status": tally_state,
                "pending_masters": pending_masters,
                "pending_masters_count": len(pending_masters),
                "sync_data": sync_data,
                "external_sync": sync_response
            }, status=status.HTTP_200_OK)

        except Exception as sync_error:
            logger.warning(f"External payment sync failed but bill status updated: {str(sync_error)}")
            return Response({
                "message": "Payment bill queued for Tally sync (external handler failed)",
                "bill_id": str(bill_id),
                "status": "Synced",
                "tally_sync_status": tally_state,
                "pending_masters": pending_masters,
                "pending_masters_count": len(pending_masters),
                "sync_data": sync_data,
                "external_sync_error": str(sync_error)
            }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Payment bill sync failed: {str(e)}")
        return Response({
            'error': 'Payment Bill Sync Failed',
            'message': 'The payment bill sync process encountered an error. This could be due to Tally system connectivity issues or invalid payment data. Please verify your data and try again.',
            'details': str(e),
            'error_code': 'EXPENSE_SYNC_FAILED'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def payment_bill_sync_external_handler(sync_data, org_id, organization):
    """Handle external sync with the provided payload"""
    return journal_sync_external_handler(sync_data, org_id, organization, PAYMENT_FEED)


# ============================================================================
# Delete Payment Bill
# ✅
@extend_schema(
    summary="Delete Payment Bill",
    description="Delete an payment bill and its associated file",
    responses={204: None},
    tags=['Tally Payment Bills']
)
@requires(roles.TRASH_BILLS)
@api_view(['DELETE'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def payment_bill_delete(request, org_id, bill_id):
    """Delete payment bill."""
    from .bill_helpers import bill_delete_base
    return bill_delete_base(request, org_id, bill_id, TallyPaymentBill)


# ============================================================================
# Get Bills by Status
# ✅
@extend_schema(
    summary="Get Bills by Status",
    description="Get payment bills filtered by status",
    responses={200: TallyPaymentBillSerializer(many=True)},
    tags=['Tally Payment Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def payment_bills_by_status(request, org_id):
    """Get bills filtered by status."""
    from .bill_helpers import bills_by_status_base
    return bills_by_status_base(request, org_id, TallyPaymentBill, TallyPaymentBillSerializer)


# ============================================================================
# Tally TCP Integration Views
# ✅
@extend_schema(
    summary="Get All Synced Payment Bills",
    description="Get all synced payment bills with their products for the organization",
    responses={200: PaymentBillSyncResponseSerializer(many=True)},
    tags=['Tally TCP']
)
@api_view(['GET'])
@permission_classes([OrganizationAPIKeyOrBearerToken])
def payment_bills_sync_list(request, org_id):
    """Get all synced payment bills with their products"""
    organization = get_organization_from_request(request, org_id)

    if not organization:
        return Response(
            {
                'error': 'Organization Access Denied',
                'message': f'Organization with ID {org_id} not found or you do not have access to it. Please check the organization ID and your API key permissions.',
                'error_code': 'ORG_NOT_FOUND'
            },
            status=status.HTTP_404_NOT_FOUND
        )

    # Get all analyzed bills where the main bill status is "Synced" and tally_synced status is False
    analyzed_bills = TallyPaymentAnalyzedBill.objects.filter(
        organization=organization,
        selected_bill__status=TallyPaymentBill.BillStatus.SYNCED,
        selected_bill__tally_synced=False,
        # Never hand a trashed bill to the Tally TCP bridge.
        selected_bill__is_deleted=False,
    ).select_related(
        'selected_bill', 'vendor', 'payment_mode', 'igst_taxes', 'cgst_taxes', 'sgst_taxes'
    ).prefetch_related(
        'products__chart_of_accounts',
        'consolidated_products__chart_of_accounts',
        'gst_lines__ledger',
    ).order_by('-created_at')[:SYNC_FEED_MAX_BILLS]

    bills_data = []
    skipped = []
    for analyzed_bill in analyzed_bills:
        try:
            sync_data = payment_sync_payload(analyzed_bill, organization)
        except ValueError as ve:
            # Bill has a missing-COA balancing issue. Skip it — the FE
            # detail page for that bill will surface the same error on
            # its manual sync attempt.
            skipped.append({"bill_no": analyzed_bill.bill_no, "reason": str(ve)})
            logger.warning(
                "Skipping payment bill %s from sync-list: %s",
                analyzed_bill.bill_no, ve,
            )
            continue
        # Amounts are stored in the currency written on the document;
        # Tally's connector only speaks INR. Convert here, at the edge,
        # using the rate frozen on the bill rather than a fresh one —
        # re-fetching would silently restate a voucher that has already
        # been posted. Pure value substitution: no tag is added, removed
        # or reordered, and an INR bill (rate 1) passes through untouched.
        convert_sync_payload_to_inr(sync_data["data"], analyzed_bill.exchange_rate)
        bills_data.append(sync_data["data"])
    if skipped:
        logger.info("Payment sync-list skipped %d bill(s): %s", len(skipped), skipped)

    # Tally TCP/TDL consumes XML natively (see vendor_bills.py for the
    # reasoning). Payment voucher payload has the SAME shape as journal
    # voucher — only ``voucher_type`` value differs ("Payment" instead
    # of "Journal"), so the downstream TCP just needs a Payment-voucher
    # handler routing the same ``<ledgers>`` collection.
    xml_payload = _sync_data_to_xml(bills_data)
    return HttpResponse(xml_payload, content_type='application/xml; charset=utf-8')




def payment_sync_payload(analyzed_bill, organization):
    """The payload Tally gets: ``prepare_payment_sync_data``, minding TCS.

    That function works out what the bank paid as the invoice total less or
    plus the TDS. TCS is charged by the supplier, so it is already in the
    invoice total and must not move it again. It is taken out of the total
    going in, and the bank line comes out as exactly the invoice total.
    """
    if analyzed_bill.tds_tcs_type != "TCS" or not analyzed_bill.tds:
        return prepare_payment_sync_data(analyzed_bill, organization)

    same_side = (
        (analyzed_bill.tds_debit_or_credit or "credit")
        == (analyzed_bill.vendor_debit_or_credit or "credit")
    )
    bill = copy.copy(analyzed_bill)
    bill.total = (bill.total or Decimal("0")) + (bill.tds if same_side else -bill.tds)
    prepared = prepare_payment_sync_data(bill, organization)
    prepared["data"]["total_amount"] = f"{analyzed_bill.total or 0:.2f}"
    return prepared


def prepare_payment_sync_data(analyzed_bill, organization):
    """The Tally TCP payload — see ``journal_common``."""
    return prepare_journal_sync_data(analyzed_bill, organization, PAYMENT_FEED)


@extend_schema(
    summary="Sync Payment Bill to External System",
    description="Accept payment bill data payload for external system sync",
    responses={
        200: OpenApiResponse(description="Payload accepted successfully"),
        400: OpenApiResponse(description="Invalid payload")
    },
    tags=['Tally TCP']
)
@requires(roles.SYNC_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def payment_bill_sync_external(request, org_id):
    """Accept payment bill payload for external system sync"""
    return sync_journal_bill_external(request, org_id, PAYMENT_FEED)


# One descriptor, built once: what this feed is, for the shared journal
# views in ``journal_common``.
PAYMENT_FEED = JournalFeed(
    kind="payment",
    label="Payment",
    code="PAYMENT",
    bill_model=TallyPaymentBill,
    analysed_model=TallyPaymentAnalyzedBill,
    update_analysed=lambda *a: update_analyzed_payment_bill_data(*a),
    structured_data=lambda *a: get_structured_payment_bill_data(*a),
    party_attr="vendor",
    mode_attr="payment_mode",
    items_key="payment_items",
    request_serializer=PaymentBillAnalysisRequestSerializer,
    analysed_serializer=TallyPaymentAnalyzedBillSerializer,
    process_existing=process_existing_payment_analysis_data,
    analyze_with_ai=analyze_payment_bill_with_ai,
    check_duplicate=check_duplicate_tally_payment_bill,
    product_model=TallyPaymentAnalyzedProduct,
    consolidated_model=TallyPaymentConsolidatedProduct,
    fk_name="payment_bill",
    coa_ledger_type="payment_coa",
    gst_direction="input",
    line_side="debit",
    party_side="credit",
    sales_side=False,
    route="payment-voucher",
    emit_ledger_extras=PAYMENT_EMIT_LEDGER_EXTRAS,
    tds_side="credit",
    has_tcs=True,
    ownership_field="to",
    category_default="General Payments",
    line_ledger_type="COA",
    has_reverse_charge=True,
    gst_line_model=TallyPaymentGstLine,
)
