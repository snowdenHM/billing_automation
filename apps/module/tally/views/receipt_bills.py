"""Receipt vouchers for Tally — upload, analyse, verify and sync.

Structural mirror of ``payment_bills``. A receipt is a payment read from
the other side of the ledger, so the two modules are shaped alike on
purpose; what differs:

  * **The party is the customer who paid.** Scoped by
    ``TallyConfig.customer_parents``.

  * **The Bank/Cash ledger is debited.** Money arrives rather than
    leaves, so the Bank/Cash row defaults to DEBIT where the payment
    voucher defaults to CREDIT. Nothing is hardcoded at emit time — the
    value comes from what the verify screen stored, exactly as on the
    payment side — but the default the operator starts from is the
    opposite one.

  * **The Bank/Cash dropdown is scoped by ``receipt_parents``.**

  * **The voucher is a Receipt voucher.** The payload emits
    ``<voucher_type>Receipt</voucher_type>``; the ``<ledgers>``
    collection and every other tag is the shape the Payment feed
    already uses, so the connector side is the Payment handler with the
    voucher type changed.

The shared payload helpers come from ``vendor_bills``, so this feed's
XML cannot drift from the live ones.
"""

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
from apps.common.services.bill_analysis import analyze_bill_file, get_receipt_bill_prompt
from apps.organizations.models import Organization
from .journal_common import (
    JournalFeed,
    journal_bills_sync_list,
    sync_journal_bill,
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
    TallyReceiptBill,
    TallyReceiptAnalyzedBill,
    TallyReceiptAnalyzedProduct,
    TallyReceiptConsolidatedProduct,
    TallyReceiptGstLine,
    Ledger,
    ParentLedger,
    TallyConfig,
)
from .vendor_bills import (
    _sync_data_to_xml, _clean_tally_text, _ledger_parent_name, SYNC_FEED_MAX_BILLS,
)
from ..serializers import (
    TallyReceiptBillSerializer,
    TallyReceiptAnalyzedBillSerializer,
    ReceiptBillUploadSerializer,
    ReceiptBillAnalysisRequestSerializer,
    ReceiptBillVerificationSerializer,
    ReceiptBillSyncRequestSerializer,
    ReceiptBillSyncResponseSerializer,
)

logger = logging.getLogger(__name__)

# Same meaning as the Payment flag in ``vendor_bills``; kept separate so
# this feed can move without disturbing one running clients depend on.
RECEIPT_EMIT_LEDGER_EXTRAS = True


# ============================================================================
# Helper aliases (duplicates removed – now imported from apps.common)
# ============================================================================

# Backward-compatible aliases for local call-sites
_to_decimal = to_decimal
_to_int = to_int
safe_int_convert = to_int
parse_receipt_bill_date = parse_bill_date


# Sentinel strings the FE historically sent when a ledger slot was left blank.
# Backend guard is case-insensitive — a "no tax ledger" round-trip must not
# spawn a bogus ledger on re-verify.
_BLANK_LEDGER_SENTINELS = frozenset({
    "", "no tax ledger", "no coa ledger", "no purchase ledger", "none", "null",
})


def _classify_receipt_mode(ledger):
    """Bank/Cash category for the money ledger — see ``journal_common``."""
    return classify_money_mode(ledger)


def _is_blank_receipt_ledger(value):
    return not value or str(value).strip().lower() in _BLANK_LEDGER_SENTINELS


def _resolve_receipt_tax_ledger(entry, tax_type, organization):
    """UUID-first ledger resolve — see ``journal_common``."""
    return resolve_journal_tax_ledger(entry, tax_type, organization)


def check_duplicate_tally_receipt_bill(bill, organization):
    """Wrapper: delegates to apps.common.services.duplicate_detection.check_duplicate_bill."""
    return check_duplicate_bill(bill, organization, TallyReceiptBill)


# ---------------------------------------------------------------------------
# AI payload readers
#
# Receipt vouchers are analysed with ``get_expense_bill_prompt`` (see
# ``analyze_receipt_bill_with_ai``), so the model returns line items under
# ``expenses`` and the invoice number under ``invoiceNumber`` — the same
# shape ``expense_bills.py`` consumes.
#
# This module used to read ``receipts`` and ``billNumber``, keys the prompt
# never emits. The result was silent: analysis "succeeded", the header
# amounts came through, but every voucher landed with zero line items and an
# empty ``bill_no``. Both readers below accept the legacy spellings too, so
# anything already stored under the old keys still loads.
# ---------------------------------------------------------------------------

def extract_receipt_line_items(data):
    """The AI line items, whichever key the payload carries."""
    return extract_journal_line_items(data, alt_key="receipts")


def extract_receipt_bill_number(data):
    """The invoice number, either key spelling."""
    return extract_journal_bill_number(data)


def analyze_receipt_bill_with_ai(bill, organization):
    """Analyze receipt bill using OpenAI API — delegates to shared service."""
    logger.info(f"Starting AI analysis for receipt bill {bill.id}, file: {bill.file.name}")

    try:
        json_data = analyze_bill_file(bill.file.path, bill.file.name, get_receipt_bill_prompt(), bill=bill)
        logger.info(f"AI analysis successful for receipt bill {bill.id}")
    except Exception as e:
        logger.error(f"AI analysis failed for receipt bill {bill.id}: {e}")
        raise Exception(f"AI processing failed: {str(e)}")

    # Process and save extracted data
    return process_receipt_analysis_data(bill, json_data, organization)


def validate_receipt_bill_ownership(json_data, organization):
    """Validate if the receipt bill belongs to the organization — delegates to shared service.

    Checks the ``to`` field, like the purchase, payment and Journal Entry
    feeds, and unlike sales.

    Accounting theory says the opposite: a receipt is issued BY the
    organisation, so the organisation should be the ``from``. The production
    data says otherwise, and it is not close. Of 22 analysed receipts, **none**
    had the organisation under ``from`` and **17** had it under ``to`` — what
    operators actually attach to a receipt voucher is a document addressed to
    them, not a receipt they issued. Checking ``from`` marked all 22 External,
    which lit the red badge and blocked every receipt record.

    (Purchase scores 196 of 227 on ``to`` and sales 16 of 29 on ``from``, so
    those rules are right and the measurement is sound.)

    If the intent is that a receipt voucher should carry the organisation's own
    issued receipt, then the documents in this feed are the thing to fix, not
    this check.

    Lenient when the ``to`` party is absent.
    """
    from apps.common.services.ownership import validate_bill_ownership_simple
    return validate_bill_ownership_simple(
        json_data, organization, check_field='to', allow_empty=True,
        bill_type='receipt bill',
    )


def process_receipt_analysis_data(bill, json_data, organization):
    """A fresh AI response into an analysed voucher — see ``journal_common``."""
    return process_journal_analysis_data(bill, json_data, organization, RECEIPT_FEED)


def extract_receipts_from_properties(json_data):
    """Line items out of the schema-shaped payload."""
    return extract_journal_lines_from_properties(json_data, alt_key="receipts")


def find_appropriate_receipt_tax_ledger(organization, igst_val, cgst_val, sgst_val,
                                        ledger_type='bill', rate=None):
    """A tax ledger off the rate table, the output-GST side of it."""
    return find_journal_tax_ledger(organization, igst_val, cgst_val, sgst_val,
                                  RECEIPT_FEED, ledger_type=ledger_type, rate=rate)


def find_receipt_customer_ledger(company_name, organization, customer_gst=None):
    """Delegates to shared find_tally_customer_ledger in helpers."""
    from .helpers import find_tally_customer_ledger
    return find_tally_customer_ledger(
        company_name, organization, customer_gst=customer_gst,
        use_config_threshold=True, gst_search_scope='all',
        fallback_all_ledgers=True
    )


def process_pdf_splitting_receipt(pdf_file, organization, file_type, uploaded_by):
    """Split PDF into individual pages and create separate receipt bills"""
    return split_pdf_to_bills(
        pdf_file=pdf_file,
        organization=organization,
        file_type=file_type,
        uploaded_by=uploaded_by,
        bill_model=TallyReceiptBill,
        filename_prefix="BM-Receipt-Page"
    )


# ============================================================================
# API Views
# ✅
@extend_schema(
    summary="List Receipt Bills",
    description="Get all receipt bills for the organization",
    responses={200: TallyReceiptBillSerializer(many=True)},
    tags=['Tally Receipt Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def receipt_bills_list(request, org_id):
    """Get all receipt bills for the organization."""
    from .bill_helpers import bills_list_base
    return bills_list_base(
        request, org_id,
        bill_model=TallyReceiptBill,
        serializer_class=TallyReceiptBillSerializer,
        include_ownership_filter=False,  # Receipt doesn't have ownership filter
    )


# ✅
@extend_schema(
    summary="Upload Receipt Bills",
    description="Upload single or multiple receipt bill files (PDF, JPG, PNG). Supports both single file and multiple file uploads.",
    request=ReceiptBillUploadSerializer,
    responses={201: TallyReceiptBillSerializer(many=True)},
    tags=['Tally Receipt Bills']
)
@requires(roles.UPLOAD_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
@parser_classes([MultiPartParser, FormParser])
def receipt_bills_upload(request, org_id):
    """Handle single or multiple receipt bill file uploads with PDF splitting support"""
    from .bill_helpers import bills_upload_base
    from ..tasks import enqueue_receipt_bill_processing, split_pdf_bill_receipt

    return bills_upload_base(
        request=request,
        org_id=org_id,
        bill_model=TallyReceiptBill,
        upload_serializer_class=ReceiptBillUploadSerializer,
        response_serializer_class=TallyReceiptBillSerializer,
        pdf_split_func=process_pdf_splitting_receipt,
        enqueue_func=enqueue_receipt_bill_processing,
        bill_type_label="receipt",
        pdf_split_task_fn=split_pdf_bill_receipt,
    )


# ✅
@extend_schema(
    summary="Check Bill Processing Status",
    description="Check the status of background processing for an receipt bill",
    responses={200: "Bill processing status information"},
    tags=['Tally Receipt Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def receipt_bill_processing_status(request, org_id, bill_id):
    """Check the processing status of an receipt bill"""
    from .bill_helpers import bill_processing_status_base
    return bill_processing_status_base(request, org_id, bill_id, TallyReceiptBill, "Receipt")


# ✅
@extend_schema(
    summary="Analyze Receipt Bill",
    description="Analyse a receipt voucher with the AI service to extract its data",
    request=ReceiptBillAnalysisRequestSerializer,
    responses={
        200: TallyReceiptAnalyzedBillSerializer,
        400: OpenApiResponse(description="Analysis failed")
    },
    tags=['Tally Receipt Bills']
)
@requires(roles.ANALYSE_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def receipt_bill_analyze(request, org_id):
    """Analyze a receipt bill — see ``journal_common``."""
    return journal_bill_analyze(request, org_id, RECEIPT_FEED)


def process_existing_receipt_analysis_data(bill, existing_data, organization):
    """Rebuild from a stored payload — see ``journal_common``."""
    return process_existing_journal_analysis_data(
        bill, existing_data, organization, RECEIPT_FEED,
    )


# ============================================================================
# Get Receipt Bill Detail
# ✅
@extend_schema(
    summary="Get Receipt Bill Detail",
    description="Get detailed information about a specific receipt bill including analysis data",
    responses={200: "TallyReceiptBillDetailSerializer"},
    tags=['Tally Receipt Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def receipt_bill_detail(request, org_id, bill_id):
    """Get receipt bill detail including analysis data using proper serializer"""
    from ..serializers import TallyReceiptBillDetailSerializer
    from .bill_helpers import bill_detail_base
    return bill_detail_base(request, org_id, bill_id, TallyReceiptBill, TallyReceiptBillDetailSerializer)


# ===========================================================================
# Receipt Bill Verify View
# ✅
@extend_schema(
    summary="Verify Receipt Bill",
    description="Verify analyzed receipt bill data and mark as verified",
    request=ReceiptBillVerificationSerializer,
    responses={200: TallyReceiptAnalyzedBillSerializer},
    tags=['Tally Receipt Bills']
)
@requires(roles.VERIFY_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def receipt_bill_verify(request, org_id):
    """Verify analyzed receipt bill with user modifications"""
    return verify_journal_bill(request, org_id, RECEIPT_FEED)


def update_analyzed_receipt_bill_data(analyzed_bill, analyzed_data, organization):
    """The verify screen's corrections — see ``journal_common``."""
    return update_analyzed_journal_bill_data(
        analyzed_bill, analyzed_data, organization, RECEIPT_FEED,
    )


def find_or_create_receipt_chart_of_accounts_ledger(coa_name, organization):
    """Delegates to shared find_coa_ledger in helpers."""
    from .helpers import find_coa_ledger
    return find_coa_ledger(coa_name, organization)


def find_or_create_receipt_customer_ledger(customer_name, customer_data, organization):
    """Delegates to shared find_or_create_tally_customer_ledger in helpers."""
    from .helpers import find_or_create_tally_customer_ledger
    return find_or_create_tally_customer_ledger(
        customer_name, customer_data, organization,
        default_parent_name=None, create_default_parent=False
    )


def find_or_create_receipt_tax_ledger(ledger_name, tax_type, organization):
    """Delegates to shared find_or_create_tally_tax_ledger in helpers."""
    from .helpers import find_or_create_tally_tax_ledger
    return find_or_create_tally_tax_ledger(ledger_name, tax_type, organization)


def update_analyzed_receipt_products(analyzed_bill, receipt_items, organization):
    """The voucher's lines from the verify payload — see ``journal_common``."""
    return update_analyzed_journal_products(
        analyzed_bill, receipt_items, organization, RECEIPT_FEED,
    )


def _learn_party_default(analyzed_bill, organization):
    """What this party's vouchers post to — see ``journal_common``."""
    return learn_journal_party_default(analyzed_bill, organization, RECEIPT_FEED)


def get_structured_receipt_bill_data(analyzed_bill, organization):
    """The detail page's reload body — see ``journal_common``."""
    return structured_journal_bill_data(analyzed_bill, organization, RECEIPT_FEED)


# ============================================================================
# Receipt Bill Sync View
# ✅
@extend_schema(
    summary="Sync Receipt Bill",
    description="Sync verified receipt bill with Tally system",
    request=ReceiptBillSyncRequestSerializer,
    responses={200: ReceiptBillSyncResponseSerializer},
    tags=['Tally Receipt Bills']
)
@requires(roles.SYNC_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def receipt_bill_sync(request, org_id):
    """Mark the verified voucher as sent to Tally — see ``journal_common``."""
    return sync_journal_bill(request, org_id, RECEIPT_FEED)


def receipt_bill_sync_external_handler(sync_data, org_id, organization):
    """Handle external sync with the provided payload"""
    return journal_sync_external_handler(sync_data, org_id, organization, RECEIPT_FEED)


# ============================================================================
# Delete Receipt Bill
# ✅
@extend_schema(
    summary="Delete Receipt Bill",
    description="Delete an receipt bill and its associated file",
    responses={204: None},
    tags=['Tally Receipt Bills']
)
@requires(roles.TRASH_BILLS)
@api_view(['DELETE'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def receipt_bill_delete(request, org_id, bill_id):
    """Delete receipt bill."""
    from .bill_helpers import bill_delete_base
    return bill_delete_base(request, org_id, bill_id, TallyReceiptBill)


# ============================================================================
# Get Bills by Status
# ✅
@extend_schema(
    summary="Get Bills by Status",
    description="Get receipt bills filtered by status",
    responses={200: TallyReceiptBillSerializer(many=True)},
    tags=['Tally Receipt Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def receipt_bills_by_status(request, org_id):
    """Get bills filtered by status."""
    from .bill_helpers import bills_by_status_base
    return bills_by_status_base(request, org_id, TallyReceiptBill, TallyReceiptBillSerializer)


# ============================================================================
# Tally TCP Integration Views
# ✅
@extend_schema(
    summary="Get All Synced Receipt Bills",
    description="Get all synced receipt bills with their products for the organization",
    responses={200: ReceiptBillSyncResponseSerializer(many=True)},
    tags=['Tally TCP']
)
@api_view(['GET'])
@permission_classes([OrganizationAPIKeyOrBearerToken])
def receipt_bills_sync_list(request, org_id):
    """The XML feed the Tally bridge collects — see ``journal_common``."""
    return journal_bills_sync_list(request, org_id, RECEIPT_FEED)




def prepare_receipt_sync_data(analyzed_bill, organization):
    """The Tally TCP payload — see ``journal_common``."""
    return prepare_journal_sync_data(analyzed_bill, organization, RECEIPT_FEED)


@extend_schema(
    summary="Sync Receipt Bill to External System",
    description="Accept receipt bill data payload for external system sync",
    responses={
        200: OpenApiResponse(description="Payload accepted successfully"),
        400: OpenApiResponse(description="Invalid payload")
    },
    tags=['Tally TCP']
)
@requires(roles.SYNC_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def receipt_bill_sync_external(request, org_id):
    """Accept receipt bill payload for external system sync"""
    return sync_journal_bill_external(request, org_id, RECEIPT_FEED)


# One descriptor, built once: what this feed is, for the shared journal
# views in ``journal_common``.
RECEIPT_FEED = JournalFeed(
    kind="receipt",
    label="Receipt",
    code="RECEIPT",
    bill_model=TallyReceiptBill,
    analysed_model=TallyReceiptAnalyzedBill,
    update_analysed=lambda *a: update_analyzed_receipt_bill_data(*a),
    structured_data=lambda *a: get_structured_receipt_bill_data(*a),
    party_attr="customer",
    mode_attr="receipt_mode",
    items_key="receipt_items",
    request_serializer=ReceiptBillAnalysisRequestSerializer,
    analysed_serializer=TallyReceiptAnalyzedBillSerializer,
    process_existing=process_existing_receipt_analysis_data,
    analyze_with_ai=analyze_receipt_bill_with_ai,
    check_duplicate=check_duplicate_tally_receipt_bill,
    product_model=TallyReceiptAnalyzedProduct,
    consolidated_model=TallyReceiptConsolidatedProduct,
    fk_name="receipt_bill",
    coa_ledger_type="receipt_coa",
    gst_direction="output",
    line_side="credit",
    party_side="debit",
    sales_side=True,
    route="receipt-voucher",
    emit_ledger_extras=RECEIPT_EMIT_LEDGER_EXTRAS,
    tds_side="debit",
    has_tcs=False,
    # See validate_receipt_bill_ownership above for why this is "to".
    ownership_field="to",
    category_default="General Receipts",
    line_ledger_type="SALES",
    has_reverse_charge=False,
    gst_line_model=TallyReceiptGstLine,
    sync_request_serializer=ReceiptBillSyncRequestSerializer,
    sync_payload=lambda *a: prepare_receipt_sync_data(*a),
)
