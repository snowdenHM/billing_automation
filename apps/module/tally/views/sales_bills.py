"""Sales invoices for Tally — upload, analyse, verify and sync.

Structural mirror of ``vendor_bills`` (Purchase). The two stacks do the
same work on opposite sides of the ledger, so keeping them shaped alike
is deliberate: a fix that applies to one almost always applies to the
other, and a reader who knows one can read the other.

What actually differs, and nothing else does:

  * **The party is a customer.** ``TallySalesAnalyzedBill.customer``
    points at a Ledger under a Sundry Debtors group, scoped by
    ``TallyConfig.customer_parents``.

  * **The party comes from the other half of the document.** On a
    purchase bill the organisation is the recipient (``to``) and the
    vendor is the issuer (``from``). A sales invoice is the same
    document read from the other end: the organisation issued it, so
    ownership is checked against ``from`` and the party is taken from
    ``to``.

  * **The voucher is a Sales voucher.** The sync payload emits
    ``<voucher_type>Sales</voucher_type>`` and names the party
    ``<customer_name>``. Everything else in the XML — ``<ledgers>``,
    ``<items>``, the adjustment rows, the inline-master extras — is the
    shape the Purchase feed already uses, so the connector side is the
    Purchase handler with the voucher type changed.

  * **GST is output tax.** Nothing here enforces it; which ledger is the
    right one is the organisation's own chart of accounts, and the
    config groups scope what an operator can pick.

The shared payload helpers (``_sync_data_to_xml`` and friends) are
imported from ``vendor_bills`` rather than copied, so the XML this feed
emits and the XML the live feeds emit cannot drift apart.
"""

import json
import logging
import os
import random
from datetime import datetime
from io import BytesIO

from PyPDF2 import PdfReader
from django.conf import settings
from django.utils import timezone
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
from apps.common.services.line_gst import (
    assign_line_gst,
    line_rate_from_payload,
    normalize_hsn,
)
from apps.common.services.item_memory import (
    normalise_description,
    recall_item_choices,
    remember_item_choice,
)
from apps.common.services.party_defaults import (
    recall_party_default,
    remember_party_default,
    remember_party_inventory,
    resolve_line_defaults,
)
from apps.common.utils import (
    get_organization_from_request,
    calculate_string_similarity,
    safe_get_nested,
    parse_bill_date,
    normalize_company_name,
    normalize_product_gst,
)
from apps.common.converters import safe_float_convert, safe_int_convert
from apps.common.services.forex import convert_sync_payload_to_inr
from apps.common.services.duplicate_detection import check_duplicate_bill, update_bill_duplicate_metadata
from apps.common.services.pdf_processing import split_pdf_to_bills
from apps.common.services.bill_analysis import analyze_bill_file, get_sales_bill_prompt
from apps.organizations.models import Organization
from . import invoice_common
from .helpers import (
    consolidated_line_extras, ledger_by_id, read_line_amounts,
)
from ..models import (
    TallySalesBill,
    TallySalesAnalyzedBill,
    TallySalesAnalyzedProduct,
    TallySalesConsolidatedProduct,
    Ledger,
    ParentLedger,
    TallyConfig,
    StockItem,
)
from ..serializers import (
    TallySalesBillSerializer,
    TallySalesAnalyzedBillSerializer,
    SalesBillUploadSerializer,
    BillAnalysisRequestSerializer,
    SalesBillVerificationSerializer,
    BillSyncRequestSerializer,
    SalesBillSyncResponseSerializer,
)
from .vendor_bills import (
    SYNC_FEED_MAX_BILLS,
    _clean_tally_text,
    _emit_literal_ampersands,
    _ledger_parent_name,
    _resolve_ledger_by_name,
    _sync_data_to_xml,
    get_client_ip,
)

logger = logging.getLogger(__name__)

# Inline-master extras for this feed. Same meaning as the Purchase flags
# in ``vendor_bills``; kept separate so the Sales feed can move without
# disturbing a feed that running clients depend on.
SALES_BILL_EMIT_CUSTOMER_EXTRAS = True
SALES_BILL_EMIT_LEDGER_EXTRAS = True
SALES_BILL_EMIT_ITEM_EXTRAS = True
SALES_BILL_EMIT_ITEM_PARENT = False




# ============================================================================
# Helper Functions (duplicates removed – now imported from apps.common)
# Thin wrappers kept for backward-compatible call-sites
# ============================================================================

def check_duplicate_tally_sales_bill(bill, organization):
    """Wrapper: delegates to apps.common.services.duplicate_detection.check_duplicate_bill."""
    return check_duplicate_bill(bill, organization, TallySalesBill)



def analyze_bill_with_ai(bill, organization):
    """Analyze bill using OpenAI API — delegates to shared service."""
    return invoice_common.run_ai_analysis(
        bill, organization,
        prompt_fn=get_sales_bill_prompt, process_fn=process_analysis_data,
    )


def validate_bill_ownership(json_data, organization):
    """Validate if the bill belongs to the organization — delegates to shared service.

    Checks the ``to`` field (bill recipient = our organization) against the
    organization. The ``from`` field is the customer who issued the bill, not us.
    """
    from apps.common.services.ownership import validate_bill_ownership_simple
    return validate_bill_ownership_simple(
        json_data, organization, check_field='from', allow_empty=True,
        bill_type='sales invoice',
    )


def process_analysis_data(bill, json_data, organization):
    """Store an extraction payload as an analysed bill.

    Shared with the other invoice feed — see invoice_common.
    """
    return invoice_common.process_analysis(
        bill, json_data, organization, feed=FEED,
    )


def extract_items_from_properties(json_data):
    """Safely extract items from properties format"""
    return invoice_common.extract_items_from_properties(json_data)


def find_appropriate_tax_ledger(organization, igst_val, cgst_val, sgst_val,
                                ledger_type='bill', rate=None):
    """Delegates to shared find_tally_tax_ledger in helpers."""
    return invoice_common.tax_ledger_for(
        organization, igst_val, cgst_val, sgst_val,
        ledger_type=ledger_type, rate=rate, direction="output",
    )


def find_customer_ledger(company_name, organization, customer_gst=None):
    """Find the customer ledger for a sales invoice.

    The shared finder, scoped to ``customer_parents`` instead of
    ``vendor_parents`` — the same lookup against the other side of the
    ledger.
    """
    from .helpers import find_tally_vendor_ledger
    return find_tally_vendor_ledger(
        company_name, organization, vendor_gst=customer_gst,
        similarity_threshold=0.70, gst_search_scope='parents',
        party_parents_field='customer_parents',
    )


def process_pdf_splitting(pdf_file, organization, file_type, uploaded_by):
    """Split PDF into individual pages and create separate bills"""
    return invoice_common.pdf_split(
        pdf_file, organization, file_type, uploaded_by,
        bill_model=TallySalesBill,
    )


# ============================================================================
# API Views
# ✅
@extend_schema(
    summary="List Customer Bills",
    description="Get all customer bills for the organization",
    responses={200: TallySalesBillSerializer(many=True)},
    tags=['Tally Customer Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def sales_bills_list(request, org_id):
    """Get all customer bills for the organization."""
    from .bill_helpers import bills_list_base
    return bills_list_base(
        request, org_id,
        bill_model=TallySalesBill,
        serializer_class=TallySalesBillSerializer,
        include_ownership_filter=True,
    )


# ✅
@extend_schema(
    summary="Upload Customer Bills",
    description="Upload single or multiple customer bill files (PDF, JPG, PNG). Supports both single file and multiple file uploads.",
    request=SalesBillUploadSerializer,
    responses={201: TallySalesBillSerializer(many=True)},
    tags=['Tally Customer Bills']
)
@requires(roles.UPLOAD_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
@parser_classes([MultiPartParser, FormParser])
def sales_bills_upload(request, org_id):
    """Handle single or multiple customer bill file uploads with PDF splitting support"""
    from .bill_helpers import bills_upload_base
    from ..tasks import enqueue_sales_bill_processing, split_pdf_bill_sales

    return bills_upload_base(
        request=request,
        org_id=org_id,
        bill_model=TallySalesBill,
        upload_serializer_class=SalesBillUploadSerializer,
        response_serializer_class=TallySalesBillSerializer,
        pdf_split_func=process_pdf_splitting,
        enqueue_func=enqueue_sales_bill_processing,
        bill_type_label="customer",
        pdf_split_task_fn=split_pdf_bill_sales,
    )


# ✅
@extend_schema(
    summary="Check Bill Processing Status",
    description="Check the status of background processing for a customer bill",
    responses={200: "Bill processing status information"},
    tags=['Tally Customer Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def sales_bill_processing_status(request, org_id, bill_id):
    """Check the processing status of a customer bill"""
    from .bill_helpers import bill_processing_status_base
    return bill_processing_status_base(request, org_id, bill_id, TallySalesBill, "Customer")


# ✅
@extend_schema(
    summary="Analyze Customer Bill",
    description="Analyse a sales invoice with the AI service to extract its invoice data",
    request=BillAnalysisRequestSerializer,
    responses={
        200: TallySalesAnalyzedBillSerializer,
        400: OpenApiResponse(description="Analysis failed")
    },
    tags=['Tally Customer Bills']
)
@requires(roles.ANALYSE_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def sales_bill_analyze(request, org_id):
    """Analyze customer bill using OpenAI"""
    serializer = BillAnalysisRequestSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({
            'error': 'Invalid Analysis Request',
            'message': 'The analysis request data is invalid. Please ensure the bill_id is provided and valid.',
            'details': serializer.errors,
            'error_code': 'INVALID_ANALYSIS_REQUEST'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    bill_id = serializer.validated_data['bill_id']
    organization = get_organization_from_request(request, org_id)

    try:
        bill = TallySalesBill.objects.alive().get(
            id=bill_id,
            organization=organization
        )
    except TallySalesBill.DoesNotExist:
        return Response(
            {'error': 'Bill not found'},
            status=status.HTTP_404_NOT_FOUND
        )

    if bill.process:
        # Re-validate ownership using stored analysed_data so that bills processed
        # before the check_field fix get their description/flag corrected automatically.
        if bill.analysed_data:
            try:
                bill_belongs_to_org, ownership_description = validate_bill_ownership(bill.analysed_data, organization)
                if (bill.bill_belong_your_org != bill_belongs_to_org or
                        bill.description != ownership_description):
                    bill.bill_belong_your_org = bill_belongs_to_org
                    bill.description = ownership_description
                    bill.save(update_fields=['bill_belong_your_org', 'description'])
                    logger.info(
                        "Re-validated ownership for already-processed bill %s: %s",
                        bill.id, bill_belongs_to_org,
                    )
            except Exception as exc:
                logger.warning("Ownership re-validation failed for bill %s: %s", bill.id, exc)
        return Response({
            'message': 'Bill Already Analyzed',
            'data': 'This bill has already been processed and analyzed. Use the verification endpoint to modify the analyzed data.',
            'error_code': 'BILL_ALREADY_PROCESSED'
        }, status=status.HTTP_200_OK)

    try:
        # Check if bill already has analyzed data
        logger.info(f"🔍 Checking if bill {bill_id} already has analyzed data...")
        
        if bill.analysed_data:
            logger.info(f"📊 Bill has existing analyzed data, using process_existing_analysis_data()")
            analyzed_bill = process_existing_analysis_data(bill, bill.analysed_data, organization)
            logger.info(f"✅ process_existing_analysis_data completed successfully")
        else:
            logger.info(f"🚀 No existing data found, running new OpenAI analysis for bill {bill_id}")
            analysis_result = analyze_bill_with_ai(bill, organization)
            
            logger.info(f"📋 analyze_bill_with_ai result: success={analysis_result.get('success', 'unknown')}")
            
            if not analysis_result.get('success'):
                logger.error(f"❌ Analysis failed: {analysis_result.get('error', 'Unknown error')}")
                return Response({
                    'error': 'Bill Analysis Failed',
                    'message': 'The bill analysis could not be completed. This might be due to poor image quality, unsupported file format, or AI service issues.',
                    'details': analysis_result.get('error', 'Unknown error'),
                    'error_code': 'ANALYSIS_FAILED'
                }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
            
            analyzed_bill = analysis_result.get('analyzed_bill')
            logger.info(f"✅ Got analyzed_bill from analysis_result: {analyzed_bill}")

        logger.info(f"🔎 Starting duplicate check for bill {bill.bill_munshi_name}...")
        # Check for duplicate bills after analysis
        is_duplicate, duplicate_bills, max_similarity = check_duplicate_tally_sales_bill(bill, organization)
        logger.info(f"🔍 Duplicate check complete - is_duplicate: {is_duplicate}, count: {len(duplicate_bills) if duplicate_bills else 0}")

        # Persist duplicate metadata on the bill row so the list page's
        # duplicate badge + detail modal have data to render. Was
        # previously imported but never called — badge stayed empty.
        try:
            update_bill_duplicate_metadata(
                bill, duplicate_bills or [], max_similarity or 0,
            )
        except Exception as meta_err:
            logger.warning(
                "Failed to persist duplicate metadata for bill %s: %s",
                bill.id, meta_err,
            )

        response_data = {
            "detail": "Tally customer bill analyzed successfully",
            "analyzed_bill": TallySalesAnalyzedBillSerializer(analyzed_bill).data
        }
        
        logger.info(f"📝 Created response_data with analyzed_bill serialized")

        # Add duplicate warnings if found
        if is_duplicate:
            logger.warning(f"⚠️  Processing duplicate warnings for {len(duplicate_bills)} duplicates")
            duplicate_warnings = []
            for dup in duplicate_bills:
                duplicate_warnings.append({
                    "duplicate_bill_id": str(dup['bill'].id),
                    "duplicate_bill_name": dup['bill'].bill_munshi_name,
                    "similarity_score": round(dup['similarity_score'], 2),
                    "match_reasons": dup['match_reasons'],
                    "invoice_number": dup['invoice_number'],
                    "customer_name": dup['customer_name'],
                    "total": dup['total'],
                    "date": dup['date'],
                    "status": dup['bill'].status
                })

            response_data.update({
                "duplicate_warning": True,
                "duplicate_count": len(duplicate_bills),
                "max_similarity": round(max_similarity, 2),
                "duplicate_bills": duplicate_warnings,
                "warning_message": f"{round(max_similarity, 1)}% similar to "
                                  f"{len(duplicate_bills)} existing bill(s)."
            })

            logger.warning(f"Duplicate Tally customer bill detected for {bill.bill_munshi_name} - {len(duplicate_bills)} similar bills found")

        logger.info(f"🎉 API Response ready - sending success response with status 200")
        return Response(response_data, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"💥 CRITICAL ERROR in sales_bill_analyze: {str(e)}")
        import traceback
        logger.error(f"Traceback: {traceback.format_exc()}")
        return Response({
            'error': 'Bill Analysis Failed',
            'message': 'The bill analysis could not be completed. This might be due to poor image quality, unsupported file format, or AI service issues.',
            'details': str(e),
            'error_code': 'ANALYSIS_FAILED'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def process_existing_analysis_data(bill, existing_data, organization):
    """Build the analysed bill from analysis output already on the bill."""
    return invoice_common.process_existing(
        bill, existing_data, organization, FEED,
    )


# ============================================================================
# Get Customer Bill Detail
# ✅
@extend_schema(
    summary="Get Customer Bill Details",
    description="Get customer bill detail including analysis data and next bill to process",
    responses={200: "TallySalesBillDetailSerializer"},
    tags=['Tally Customer Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def sales_bill_detail(request, org_id, bill_id):
    """Get customer bill detail including analysis data using proper serializer"""
    from ..serializers import TallySalesBillDetailSerializer
    from .bill_helpers import bill_detail_base
    return bill_detail_base(request, org_id, bill_id, TallySalesBill, TallySalesBillDetailSerializer)


# ===========================================================================
# Bill Verify View
from decimal import Decimal, InvalidOperation
from apps.common.converters import to_decimal as _to_decimal, to_int as _to_int  # noqa: E402


def calculate_product_gst(amount, product_gst_str, gst_type):
    """A line's IGST/CGST/SGST from its amount and its rate."""
    return invoice_common.product_gst(
        amount, product_gst_str, gst_type, TallySalesAnalyzedBill,
    )


def _split_gst_total(total, gst_type, model):
    """Put a line's GST total on the heads the bill actually uses."""
    return invoice_common.split_gst_total(total, gst_type, model)


def line_tax_from_payload(item, amount, product_gst_str, gst_type, model):
    """A line's GST, preferring what the verify screen actually showed."""
    return invoice_common.line_tax_from_payload(
        item, amount, product_gst_str, gst_type, model,
    )


# ✅
@extend_schema(
    summary="Verify Customer Bill",
    description="Verify analyzed customer bill data and mark as verified",
    request=SalesBillVerificationSerializer,
    responses={200: TallySalesAnalyzedBillSerializer},
    tags=['Tally Customer Bills']
)
@requires(roles.VERIFY_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def sales_bill_verify(request, org_id):
    bill_id = request.data.get('bill_id')
    analyzed_bill_id = request.data.get('analyzed_bill')  # OPTIONAL in your payload
    analyzed_data = request.data.get('analyzed_data')

    organization = get_organization_from_request(request, org_id)
    if not organization:
        return Response({
            'error': 'Organization Access Denied',
            'message': f'Organization with ID {org_id} not found or you do not have access to it. Please check the organization ID and your permissions.',
            'error_code': 'ORG_NOT_FOUND'
        }, status=status.HTTP_404_NOT_FOUND)

    if not bill_id:
        return Response({
            'error': 'Missing Bill ID',
            'message': 'The bill_id parameter is required for verification. Please provide a valid bill ID.',
            'error_code': 'BILL_ID_REQUIRED'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    try:
        bill = TallySalesBill.objects.alive().get(id=bill_id, organization=organization)

        # Handle potential multiple analyzed bills - use the most recent one
        try:
            analyzed_bill = TallySalesAnalyzedBill.objects.get(selected_bill=bill, organization=organization)
        except TallySalesAnalyzedBill.MultipleObjectsReturned:
            # Multiple analyzed bills exist - use the most recent one and log warning
            logger.warning(f"Multiple TallySalesAnalyzedBill found for bill {bill_id}, using the most recent one")
            analyzed_bill = TallySalesAnalyzedBill.objects.filter(
                selected_bill=bill,
                organization=organization
            ).order_by('-created_at').first()

            # Optionally clean up duplicate records (keep only the most recent)
            duplicate_bills = TallySalesAnalyzedBill.objects.filter(
                selected_bill=bill,
                organization=organization
            ).exclude(id=analyzed_bill.id)

            if duplicate_bills.exists():
                duplicate_count = duplicate_bills.count()
                duplicate_bills.delete()
                logger.info(f"Cleaned up {duplicate_count} duplicate TallySalesAnalyzedBill records for bill {bill_id}")

    except (TallySalesBill.DoesNotExist, TallySalesAnalyzedBill.DoesNotExist):
        return Response({
            'error': 'Bill or Analysis Data Not Found',
            'message': f'Bill with ID {bill_id} or its analyzed data not found. Please ensure the bill exists and has been analyzed.',
            'error_code': 'BILL_OR_ANALYSIS_NOT_FOUND'
        }, status=status.HTTP_404_NOT_FOUND)

    # Optional: ensure client-sent analyzed_bill matches what we resolved from bill
    if analyzed_bill_id and str(analyzed_bill.id) != str(analyzed_bill_id):
        return Response({
            'error': 'Mismatched Analysis Data',
            'message': 'The provided analyzed_bill ID does not match the bill_id. Please ensure the correct analyzed bill data is being referenced.',
            'error_code': 'ANALYSIS_MISMATCH'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # Allow re-verification of Synced bills only if tally_synced is still False
    allowed_statuses = [TallySalesBill.BillStatus.ANALYSED, TallySalesBill.BillStatus.VERIFIED]
    if bill.status == TallySalesBill.BillStatus.SYNCED and not bill.tally_synced:
        allowed_statuses.append(TallySalesBill.BillStatus.SYNCED)

    if bill.status not in allowed_statuses:
        return Response({
            'error': 'Invalid Bill Status',
            'message': f'Bill must be in "Analysed", "Verified", or "Synced" (not yet posted to Tally) status to perform verification. Current status: {bill.status}',
            'current_status': bill.status,
            'required_status': ['Analysed', 'Verified', 'Synced (not posted)'],
            'error_code': 'INVALID_BILL_STATUS'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    try:
        with transaction.atomic():
            # Consolidation flag: root level wins, else analyzed_data.
            # ``.get(k, default)`` evaluates the default eagerly, so the
            # fallback must tolerate analyzed_data being None/not a dict.
            _ad = analyzed_data if isinstance(analyzed_data, dict) else {}
            consolidate_flag = request.data.get('consolidate', _ad.get('consolidate', False))
            analyzed_bill.consolidate = consolidate_flag

            # Correction 44: the voucher's own inventory choice, read the
            # same way. Absent from the request means "unchanged" — not
            # "off" — so a client that does not send the key keeps
            # whatever the bill already held.
            _inventory_flag = request.data.get(
                'enable_inventory', _ad.get('enable_inventory', '__absent__'),
            )
            _update_fields = ['consolidate']
            if _inventory_flag != '__absent__':
                analyzed_bill.enable_inventory = (
                    None if _inventory_flag is None else bool(_inventory_flag)
                )
                _update_fields.append('enable_inventory')
            analyzed_bill.save(update_fields=_update_fields)

            _before_verify = snapshot_bill_fields(analyzed_bill)
            verified_bill = update_analyzed_bill_data(analyzed_bill, analyzed_data, organization)

            # Correction 44: the switch the operator just set becomes the
            # rule for this party, so their next bill arrives already
            # right. After ``update_analyzed_bill_data`` because the party
            # itself may have been corrected in the same request.
            if _inventory_flag != '__absent__':
                remember_party_inventory(
                    organization=organization,
                    party=_verify_party(verified_bill),
                    enable_inventory=verified_bill.enable_inventory,
                )

            # Tax reconciliation: Σ(per-line tax) vs bill-level tax. Used to be a
            # hard 422 block, but the UI now keeps line totals and bill-level
            # totals in lock-step (the bill-level fields are derived from the
            # line items), so any residual gap is almost always sub-paisa
            # floating-point noise. Per product feedback the OCR/line mismatch
            # must be informational only — the user should always be able to
            # verify. Downgraded to a logged warning here.
            TOL = TallySalesAnalyzedBill.ROUND_OFF_THRESHOLD  # Decimal('1.00')

            def _to_decimal(value):
                if value is None:
                    return Decimal('0')
                if isinstance(value, Decimal):
                    return value
                try:
                    return Decimal(str(value))
                except (InvalidOperation, ValueError, TypeError):
                    return Decimal('0')

            product_qs = list(verified_bill.products.all())
            line_cgst = sum((_to_decimal(p.cgst) for p in product_qs), Decimal('0'))
            line_sgst = sum((_to_decimal(p.sgst) for p in product_qs), Decimal('0'))
            line_igst = sum((_to_decimal(p.igst) for p in product_qs), Decimal('0'))
            bill_cgst = _to_decimal(verified_bill.cgst)
            bill_sgst = _to_decimal(verified_bill.sgst)
            bill_igst = _to_decimal(verified_bill.igst)
            diffs = {
                'cgst': abs(line_cgst - bill_cgst),
                'sgst': abs(line_sgst - bill_sgst),
                'igst': abs(line_igst - bill_igst),
            }
            breaches = {k: float(v) for k, v in diffs.items() if v >= TOL}
            if breaches:
                logger.warning(
                    "Tax reconciliation drift on bill %s (>= ₹%s) — clamping bill-level "
                    "taxes to Σ(line). diffs=%s line_totals={cgst:%s, sgst:%s, igst:%s} "
                    "bill_totals={cgst:%s, sgst:%s, igst:%s}",
                    verified_bill.id, TOL, breaches,
                    line_cgst, line_sgst, line_igst,
                    bill_cgst, bill_sgst, bill_igst,
                )
                # Clamp bill-level taxes to the line-sum so the sync payload is
                # self-consistent — otherwise the Tally XML's ledger totals
                # won't tie back to <total_amount> and Tally rejects it.
                # Only clamp axes that actually breach; leave clean ones alone.
                clamp_fields = []
                if 'cgst' in breaches:
                    verified_bill.cgst = line_cgst
                    clamp_fields.append('cgst')
                if 'sgst' in breaches:
                    verified_bill.sgst = line_sgst
                    clamp_fields.append('sgst')
                if 'igst' in breaches:
                    verified_bill.igst = line_igst
                    clamp_fields.append('igst')
                if clamp_fields:
                    verified_bill.save(update_fields=clamp_fields)

            # Recompute round-off after products & tax fields are persisted so the
            # XML sync payload can carry an accurate Round Off entry.
            try:
                verified_bill.compute_round_off()
            except Exception as round_off_err:
                logger.warning(
                    f"Round-off computation failed for bill {verified_bill.id}: {round_off_err}"
                )

            bill.status = TallySalesBill.BillStatus.VERIFIED
            bill.save(update_fields=['status'])
            # Correction N3: what the operator picked for this party is
            # kept, so the next bill from them can offer it instead of
            # asking again. Best effort by design — see the service.
            remember_party_choices(
                verified_bill, module="tally", bill_type="sales",
            )
            _verify_changes = diff_fields(
                _before_verify,
                snapshot_bill_fields(verified_bill),
                labels=BILL_FIELD_LABELS,
            )
            record_activity(
                bill, BillActivity.Action.VERIFIED,
                actor=request.user,
                summary=(
                    f"Verified with {len(_verify_changes)} change(s)"
                    if _verify_changes else "Verified with no changes"
                ),
                changes=_verify_changes,
            )

            response_data = get_structured_bill_data(verified_bill, organization)
            return Response({
                "message": "Bill verified successfully",
                "analyzed_data": response_data
            }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Bill verification failed: {str(e)}")
        return Response({
            'error': 'Bill Verification Failed',
            'message': 'The bill verification process encountered an error. This could be due to invalid data or system issues. Please check your entries and try again.',
            'details': str(e),
            'error_code': 'VERIFICATION_FAILED'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def update_analyzed_bill_data(analyzed_bill, analyzed_data, organization):
    """Update analyzed bill with user modifications"""

    if not analyzed_data:
        return analyzed_bill

    # Add defensive check to ensure analyzed_bill is the correct type
    from ..models import TallySalesAnalyzedBill
    if not isinstance(analyzed_bill, TallySalesAnalyzedBill):
        logger.error(f"Expected TallySalesAnalyzedBill, got {type(analyzed_bill)}")
        raise ValueError(f"Invalid analyzed_bill type: {type(analyzed_bill)}")

    # Coerce JSON numbers (may arrive as int/float/str) to Decimal at the model
    # boundary. Storing floats on Decimal model fields and then reading them
    # back without `refresh_from_db()` returns the raw float — which then
    # blows up any Decimal arithmetic later in the request (e.g. the verify
    # reconciliation block).
    _Q2 = Decimal('0.01')

    def _money(value):
        if value is None or value == '':
            return Decimal('0.00')
        try:
            return Decimal(str(value)).quantize(_Q2)
        except (InvalidOperation, ValueError, TypeError):
            return Decimal('0.00')

    from ..models import Ledger as _Ledger

    def _resolve_tax_ledger(payload, tax_type):
        """Return a Ledger — prefer ``ledger_id`` UUID over ``ledger`` name.
        Name-only lookups can silently pick a duplicate ledger from a
        different parent group; UUID from the frontend dropdown is
        authoritative.
        """
        if not isinstance(payload, dict):
            return None
        ledger_id = payload.get('ledger_id') or payload.get('id')
        if ledger_id:
            try:
                return _Ledger.objects.get(id=ledger_id, organization=organization)
            except (_Ledger.DoesNotExist, ValueError):
                logger.warning(
                    "Verify: ledger_id %s not in org %s — falling back to name",
                    ledger_id, organization.id,
                )
        name = (payload.get('ledger') or "").strip()
        # Case-insensitive sentinel guard — matches ``_BLANK_LEDGER_SENTINELS``
        # used in the product tax-ledger path below. Prevents accidental
        # creation of a bogus ledger literally named "no tax ledger".
        if name and name.lower() not in {
            "", "no tax ledger", "no sales ledger", "no purchase ledger", "none", "null",
        }:
            return find_or_create_tax_ledger(name, tax_type, organization)
        return None

    with transaction.atomic():
        # Handle consolidate flag if present in analyzed_data
        if 'consolidate' in analyzed_data:
            consolidate_value = analyzed_data['consolidate']
            logger.info(f"Updating consolidate flag in analyzed_data to: {consolidate_value}")
            try:
                analyzed_bill.consolidate = consolidate_value
                logger.info(f"Set analyzed_bill.consolidate to: {consolidate_value}")
            except AttributeError:
                logger.warning("Consolidate field not available in analyzed_bill model")

        # Update customer information. Prefer explicit ``customer_id`` UUID
        # sent by the frontend dropdown — name-based fuzzy match can
        # silently pick a wrong customer when two ledgers share a name
        # across parent groups. Falls back to name lookup only when
        # the frontend didn't send an ID (legacy shape).
        customer_data = analyzed_data.get('customer', {})
        if customer_data:
            customer_id = customer_data.get('customer_id') or customer_data.get('id')
            if customer_id:
                try:
                    from ..models import Ledger as _Ledger
                    analyzed_bill.customer = _Ledger.objects.get(
                        id=customer_id, organization=organization,
                    )
                except (_Ledger.DoesNotExist, ValueError):
                    logger.warning(
                        "Verify: customer_id %s not found in org %s — "
                        "falling back to name match",
                        customer_id, organization.id,
                    )
                    customer_id = None
            if not customer_id and customer_data.get('customer_name') != "No Ledger":
                customer_name = customer_data.get('customer_name')
                if customer_name:
                    current_customer = analyzed_bill.customer
                    # Case- and whitespace-insensitive compare — a differently-cased
                    # or whitespace-padded name from the FE previously triggered a
                    # find-or-create round-trip that duplicated the customer ledger.
                    current_name_norm = (current_customer.name or "").strip().lower() if current_customer else ""
                    submitted_name_norm = customer_name.strip().lower()
                    if not current_customer or current_name_norm != submitted_name_norm:
                        customer = find_or_create_customer_ledger(customer_name, customer_data, organization)
                        if customer:
                            analyzed_bill.customer = customer
                    else:
                        if customer_data.get('master_id') and customer_data['master_id'] != "No Ledger":
                            current_customer.master_id = customer_data['master_id']
                        if customer_data.get('gst_in') and customer_data['gst_in'] != "No Ledger":
                            current_customer.gst_in = customer_data['gst_in']
                        if customer_data.get('company') and customer_data['company'] != "No Ledger":
                            current_customer.company = customer_data['company']
                        current_customer.save()

        # Update bill details
        if 'bill_no' in analyzed_data:
            analyzed_bill.bill_no = analyzed_data['bill_no']
        if 'bill_date' in analyzed_data:
            # Parse date string (format: "08-03-2021")
            bill_date = parse_bill_date(analyzed_data['bill_date'])
            if bill_date:
                analyzed_bill.bill_date = bill_date
        # Correction 2: the date Tally posts the voucher under, saved
        # beside the date printed on the document.
        if 'voucher_date' in analyzed_data:
            voucher_date = parse_bill_date(analyzed_data['voucher_date'])
            if voucher_date:
                analyzed_bill.voucher_date = voucher_date
        if 'due_date' in analyzed_data:
            # Parse due date string (format: "08-03-2021" or ISO "YYYY-MM-DD").
            # An empty string / null is an explicit clear from the FE — before,
            # the field could never be unset once set.
            raw_due = analyzed_data['due_date']
            if raw_due in (None, ''):
                analyzed_bill.due_date = None
            else:
                due_date = parse_bill_date(raw_due)
                if due_date:
                    analyzed_bill.due_date = due_date
        if 'total_amount' in analyzed_data:
            analyzed_bill.total = _money(analyzed_data['total_amount'])

        # Update tax information. All 7 fields (igst/cgst/sgst/discount/
        # cess/freight/round_off) share the same shape → single loop.
        # Ledger FK cleared when amount is zero so stale references
        # don't leak into the sync XML.
        taxes_data = analyzed_data.get('taxes', {})
        if taxes_data:
            _TAX_FIELDS = (
                ('igst',      'igst',      'igst_taxes',      'IGST'),
                ('cgst',      'cgst',      'cgst_taxes',      'CGST'),
                ('sgst',      'sgst',      'sgst_taxes',      'SGST'),
                ('discount',  'discount',  'discount_taxes',  'DISCOUNT'),
                ('cess',      'cess',      'cess_taxes',      'CESS'),
                ('freight',   'freight',   'freight_taxes',   'FREIGHT'),
                ('round_off', 'round_off', 'round_off_taxes', 'ROUND_OFF'),
            )
            for payload_key, amount_field, ledger_field, tax_type in _TAX_FIELDS:
                block = taxes_data.get(payload_key)
                if not isinstance(block, dict):
                    continue
                if 'amount' in block:
                    setattr(analyzed_bill, amount_field, _money(block['amount']))
                # Resolve the ledger for every block (not only rows with a
                # non-zero amount). A user can change the picked ledger
                # while leaving the amount at 0 during editing; the FK
                # still needs to update so a subsequent amount edit uses
                # the new pick.
                if 'ledger' in block or 'ledger_id' in block:
                    resolved = _resolve_tax_ledger(block, tax_type)
                    if resolved is not None:
                        setattr(analyzed_bill, ledger_field, resolved)
                # Final-state rule: if the resulting amount is 0/empty,
                # drop the FK — the sync XML must not emit a ghost ledger
                # row. This runs after resolve so an explicit clear
                # (amount=0 + ledger_id=X) still wipes the FK.
                final_amt = getattr(analyzed_bill, amount_field, None)
                if not final_amt or final_amt == 0:
                    setattr(analyzed_bill, ledger_field, None)

        # Whether the discount comes off before GST, and whether freight
        # is taxable. Both change the value GST is charged on, so a wrong
        # one misstates input credit — s.15(3)(a) excludes a trade
        # discount from taxable value, s.15(2)(c) includes invoice
        # freight in it.
        #
        # Analysis sets these from what the bill says. Verify has to
        # accept them too: until it did, the operator could see the two
        # readings were wrong and had no way to save a correction, which
        # is the same as not having the fields at all.
        for _flag in ('discount_before_tax', 'freight_taxable',
                      'lines_include_gst', 'is_reverse_charge'):
            if _flag in analyzed_data:
                setattr(analyzed_bill, _flag, bool(analyzed_data[_flag]))

        # The GST heads, as corrected on the voucher.
        #
        # Analysis decides this from the figures it read and gets it
        # wrong whenever OCR drops a value into the wrong column: a bill
        # printing CGST and SGST comes back as a single IGST row. The
        # split was described here as a server decision, which left the
        # operator looking at the mistake with no way to say so.
        #
        # Validated against the model's own choices, so a stale or
        # malformed client cannot write a head that does not exist.
        _head = analyzed_data.get('gst_type')
        if _head in {c for c, _ in TallySalesAnalyzedBill.GSTType.choices}:
            analyzed_bill.gst_type = _head

        # Place of supply, IRN and Ack No. Extraction has written these
        # since e-invoicing went in and nothing ever returned them, so
        # a misread place of supply — the field that decides IGST vs
        # CGST+SGST — could not be corrected by the person looking at
        # the invoice.
        for _field, _limit in (
            ('place_of_supply', 120), ('irn', 64), ('ack_no', 32),
        ):
            if _field in analyzed_data:
                setattr(
                    analyzed_bill, _field,
                    str(analyzed_data[_field] or '').strip()[:_limit],
                )

        # Determine GST type — bill-level fields first, then per-line sum
        # as a fallback. A mixed-rate bill can zero-out its bill-level
        # summary (the source of truth is per-line) but still carry real
        # tax on the lines; without this fallback, gst_type flips to
        # UNKNOWN and calculate_product_gst then zeros every line.
        _bill_igst = analyzed_bill.igst or 0
        _bill_cgst = analyzed_bill.cgst or 0
        _bill_sgst = analyzed_bill.sgst or 0
        if _bill_igst > 0:
            analyzed_bill.gst_type = TallySalesAnalyzedBill.GSTType.IGST
        elif _bill_cgst > 0 or _bill_sgst > 0:
            analyzed_bill.gst_type = TallySalesAnalyzedBill.GSTType.CGST_SGST
        else:
            try:
                _line_igst = sum(
                    (p.igst or Decimal('0')) for p in analyzed_bill.products.all()
                )
                _line_cgst = sum(
                    (p.cgst or Decimal('0')) for p in analyzed_bill.products.all()
                )
                _line_sgst = sum(
                    (p.sgst or Decimal('0')) for p in analyzed_bill.products.all()
                )
            except Exception:
                _line_igst = _line_cgst = _line_sgst = Decimal('0')
            if _line_igst > 0:
                analyzed_bill.gst_type = TallySalesAnalyzedBill.GSTType.IGST
            elif _line_cgst > 0 or _line_sgst > 0:
                analyzed_bill.gst_type = TallySalesAnalyzedBill.GSTType.CGST_SGST
            else:
                analyzed_bill.gst_type = TallySalesAnalyzedBill.GSTType.UNKNOWN

        # Save the analyzed bill
        # Persist optional note field if provided
        if 'note' in analyzed_data:
            # Ensure note is a string and trim whitespace
            note_val = analyzed_data.get('note') or ''
            try:
                analyzed_bill.note = str(note_val).strip()
            except Exception:
                analyzed_bill.note = ''

        analyzed_bill.save(skip_validation=True)

        # Update line items (products) and handle consolidated products
        consolidate_flag = analyzed_data.get('consolidate', False)

        logger.info(f"Processing products with consolidate flag: {consolidate_flag}")

        if consolidate_flag:
            # Handle consolidation mode - use consolidate_prod array
            logger.info("Processing in consolidation mode - looking for consolidate_prod array")

            consolidate_prod_array = analyzed_data.get('consolidate_prod', [])
            if consolidate_prod_array:
                logger.info(f"Found {len(consolidate_prod_array)} items in consolidate_prod array")

                try:
                    # 🔄 FIRST: Clear existing consolidated products to prevent duplicates (like Zoho)
                    existing_consolidated = TallySalesConsolidatedProduct.objects.filter(sales_bill_analyzed=analyzed_bill)
                    if existing_consolidated.exists():
                        existing_count = existing_consolidated.count()
                        existing_consolidated.delete()
                        logger.info(f"Deleted {existing_count} existing consolidated products before creating new ones")

                    # Handle consolidated product creation (always create new after clearing)
                    for idx, consolidated_product_data in enumerate(consolidate_prod_array):
                        item_id = consolidated_product_data.get('item_id')
                        item_name = consolidated_product_data.get('item_name', 'Unnamed')
                        logger.info(f"Creating consolidated product {idx + 1}: {item_name} (item_id: {item_id}, type: {type(item_id)})")

                        try:
                            # Find or create tax ledger with better logging
                            tax_ledger = ledger_by_id(
                                consolidated_product_data.get('tax_ledger_id'), organization)
                            tax_ledger_name = consolidated_product_data.get('tax_ledger')
                            logger.info(f"Processing tax_ledger: '{tax_ledger_name}' for item {idx + 1}")

                            if tax_ledger is not None:
                                logger.info(f"Using picked tax ledger: {tax_ledger.name} (ID: {tax_ledger.id})")
                            elif tax_ledger_name and tax_ledger_name not in [None, '', 'No Tax Ledger']:
                                tax_ledger = find_or_create_tax_ledger(tax_ledger_name, 'sales', organization)
                                if tax_ledger:
                                    logger.info(f"Found/created tax ledger: {tax_ledger.name} (ID: {tax_ledger.id})")
                                    # Validate that the tax ledger belongs to the same organization
                                    if tax_ledger.organization != organization:
                                        logger.error(f"Tax ledger organization mismatch! Ledger org: {tax_ledger.organization.id}, Expected org: {organization.id}")
                                        tax_ledger = None
                                else:
                                    logger.warning(f"Failed to find/create tax ledger: {tax_ledger_name}")
                            else:
                                logger.info(f"No tax ledger specified or invalid value: '{tax_ledger_name}'")

                            # Create new consolidated product (Tally now uses ForeignKey, multiple supported)
                            consolidated_product = TallySalesConsolidatedProduct.objects.create(
                                sales_bill_analyzed=analyzed_bill,
                                organization=organization,
                                item_name=consolidated_product_data.get('item_name') or f'Consolidated Item {idx + 1}',
                                item_details=consolidated_product_data.get('item_details') or '',
                                quantity=max(_to_int(consolidated_product_data.get('quantity'), 1), 0),
                                price=safe_float_convert(consolidated_product_data.get('price') or consolidated_product_data.get('rate'), 0.0),
                                amount=safe_float_convert(consolidated_product_data.get('amount'), 0.0),
                                taxes=tax_ledger,  # This should save the tax ledger
                                product_gst=consolidated_product_data.get('product_gst') or '',
                                igst=safe_float_convert(consolidated_product_data.get('igst'), 0.0),
                                cgst=safe_float_convert(consolidated_product_data.get('cgst'), 0.0),
                                sgst=safe_float_convert(consolidated_product_data.get('sgst'), 0.0),
                                original_items_count=consolidated_product_data.get('original_items_count', 1),
                                consolidation_notes='Created from frontend verification',
                                **consolidated_line_extras(consolidated_product_data, organization),
                            )

                            # Log the saved tax ledger info
                            logger.info(f"Created consolidated product {consolidated_product.id} with:")
                            logger.info(f"  - Item: {consolidated_product.item_name}")
                            logger.info(f"  - Tax Ledger: {consolidated_product.taxes.name if consolidated_product.taxes else 'None'}")
                            logger.info(f"  - Tax Ledger ID: {consolidated_product.taxes.id if consolidated_product.taxes else 'None'}")

                            # Double-check by re-fetching from database to ensure tax ledger was saved
                            saved_product = TallySalesConsolidatedProduct.objects.get(id=consolidated_product.id)
                            if saved_product.taxes:
                                logger.info(f"✅ VERIFIED: Tax ledger saved correctly - {saved_product.taxes.name}")
                            else:
                                logger.error(f"❌ ERROR: Tax ledger not saved to database for product {consolidated_product.id}")

                            # Since Tally now uses ForeignKey, multiple consolidated products are supported
                            # We can create each consolidated product from the array

                        except Exception as consolidate_item_error:
                            logger.error(f"Error creating consolidated product {idx + 1}: {consolidate_item_error}")
                            # Skipping the row saved the voucher without it. Fail the
                            # whole save instead, which keeps the stored rows.
                            raise

                except Exception as consolidate_error:
                    # The old rows were deleted a few lines up. Swallowing
                    # the failure committed that delete with nothing to
                    # replace it: the operator was told the voucher saved
                    # and reopened it with every line ledger blank. The
                    # whole verify is one transaction, so raising here
                    # rolls the delete back and the save fails visibly.
                    logger.error(f"Error processing consolidate_prod array: {consolidate_error}")
                    raise

                # Keep individual products intact since users might switch between layouts
                existing_individual_products = analyzed_bill.products.all()
                if existing_individual_products.exists() and len(consolidate_prod_array) > 0:
                    logger.info(f"Keeping {existing_individual_products.count()} individual products (layout switching support)")
                    # Individual products are preserved for layout flexibility
                elif len(consolidate_prod_array) == 0:
                    logger.warning("No consolidated products provided - keeping existing individual products")

            else:
                logger.warning("Consolidate=true but no consolidate_prod array found in payload")

                # Fallback: Check if consolidated product exists in regular products array
                line_items = analyzed_data.get('products', [])
                if line_items:
                    logger.info("Attempting to find consolidated product in products array as fallback")

                    consolidated_product_from_payload = None
                    for item in line_items:
                        # Check if this is a consolidated product (has consolidated item details)
                        if (item.get('item_details') and
                            'Consolidated' in str(item.get('item_details')) and
                            'items:' in str(item.get('item_details'))):
                            consolidated_product_from_payload = item
                            logger.info(f"Found consolidated product in products array: {item.get('item_name')}")
                            break

                    if consolidated_product_from_payload:
                        # Process consolidated product from products array fallback
                        try:
                            # Find or create tax ledger with logging
                            tax_ledger = ledger_by_id(
                                consolidated_product_from_payload.get('tax_ledger_id'), organization)
                            tax_ledger_name = consolidated_product_from_payload.get('tax_ledger')
                            logger.info(f"Processing fallback tax_ledger: '{tax_ledger_name}'")

                            if tax_ledger is None and tax_ledger_name and tax_ledger_name not in [None, '', "No Tax Ledger"]:
                                tax_ledger = find_or_create_tax_ledger(tax_ledger_name, 'sales', organization)
                                if tax_ledger:
                                    logger.info(f"Found/created tax ledger for fallback: {tax_ledger.name} (ID: {tax_ledger.id})")
                                else:
                                    logger.warning(f"Failed to find/create tax ledger for fallback: {tax_ledger_name}")

                            # Create new consolidated product (since we allow multiple now)
                            consolidated_data = {
                                'sales_bill_analyzed': analyzed_bill,
                                'organization': organization,
                                'item_name': consolidated_product_from_payload.get('item_name', 'Consolidated Items'),
                                'item_details': consolidated_product_from_payload.get('item_details', ''),
                                'quantity': max(_to_int(consolidated_product_from_payload.get('quantity'), 1), 0),
                                'price': safe_float_convert(consolidated_product_from_payload.get('price') or consolidated_product_from_payload.get('rate'), 0.0),
                                'amount': safe_float_convert(consolidated_product_from_payload.get('amount'), 0.0),
                                'taxes': tax_ledger,
                                'product_gst': consolidated_product_from_payload.get('product_gst', ''),
                                'igst': safe_float_convert(consolidated_product_from_payload.get('igst'), 0.0),
                                'cgst': safe_float_convert(consolidated_product_from_payload.get('cgst'), 0.0),
                                'sgst': safe_float_convert(consolidated_product_from_payload.get('sgst'), 0.0),
                                'original_items_count': consolidated_product_from_payload.get('original_items_count', 1),
                                'consolidation_notes': "Updated via verification (fallback from products array)",
                                **consolidated_line_extras(consolidated_product_from_payload, organization),
                            }

                            # Create new consolidated product (since we allow multiple now)
                            consolidated_product = TallySalesConsolidatedProduct.objects.create(**consolidated_data)
                            logger.info(f"Created new consolidated product (fallback): {consolidated_product.id}")

                            # Keep individual products intact for layout switching support
                            existing_individual_products = analyzed_bill.products.all()
                            if existing_individual_products.exists() and consolidated_product:
                                logger.info(f"Keeping {existing_individual_products.count()} individual products (layout switching support)")
                                # Individual products are preserved for layout flexibility

                        except Exception as e:
                            # The row comes from the operator's payload; losing
                            # it answered 200 with a consolidated voucher that
                            # has no consolidated line. Verify is one
                            # transaction, so raising fails the save visibly.
                            logger.error(f"Error processing consolidated product (fallback): {str(e)}")
                            raise
                    else:
                        logger.warning("No consolidated product found in payload, but consolidate=true. Keeping existing state.")

        else:
            # Handle individual products mode - use products array
            logger.info("Processing in individual products mode")
            line_items = analyzed_data.get('products', [])

            if line_items:
                logger.info(f"Processing {len(line_items)} individual products")
                update_analyzed_products(analyzed_bill, line_items, organization)

                # Keep any existing consolidated products for layout switching support
                existing_consolidated = TallySalesConsolidatedProduct.objects.filter(sales_bill_analyzed=analyzed_bill)
                if existing_consolidated.exists():
                    logger.info(f"Keeping {existing_consolidated.count()} consolidated products (layout switching support)")
                    # Consolidated products are preserved for layout flexibility

        return analyzed_bill


def find_or_create_customer_ledger(customer_name, customer_data, organization):
    """Find or create the customer ledger, filed under Sundry Debtors."""
    from .helpers import find_or_create_tally_vendor_ledger
    return find_or_create_tally_vendor_ledger(
        customer_name, customer_data, organization,
        default_parent_name="Sundry Debtors", create_default_parent=True,
        party_parents_field='customer_parents',
    )


def find_or_create_tax_ledger(ledger_name, tax_type, organization):
    """Delegates to shared find_or_create_tally_tax_ledger in helpers."""
    return invoice_common.find_or_create_tax_ledger(
        ledger_name, tax_type, organization,
    )


def update_analyzed_products(analyzed_bill, line_items, organization):
    """Update existing products by item_id, or create new ones."""
    return invoice_common.update_products(
        analyzed_bill, line_items, organization, FEED,
    )


def _learn_item_choices(analyzed_bill, organization):
    """Remember which stock item this customer's wording turned out to mean.

    The sales twin of the purchase-side function of the same name. The
    operator has just answered, on this invoice, the question item
    auto-match could not — and the next invoice to the same customer
    arrives with its items already picked.

    The same verify also teaches the party-level default — the ledger
    and item this customer's bills post to — but only from a bill that
    gives one unambiguous answer. See
    ``apps/common/services/party_defaults.py``.

    Only the pairs the operator actually resolved are learned: a line
    with no stock item chosen teaches nothing. Never raises — failing to
    learn must not fail the verify the user asked for.
    """
    try:
        from types import SimpleNamespace

        from ..models import StockItem

        customer = getattr(analyzed_bill, "customer", None)
        if customer is None:
            return

        items_by_name = {}
        learned = 0
        products = list(analyzed_bill.products.all())

        def _stock_item_for(product):
            name = (product.item_name or "").strip()
            if not name:
                return None
            if name not in items_by_name:
                items_by_name[name] = StockItem.objects.filter(
                    organization=organization, name=name
                ).first()
            return items_by_name[name]

        for product in products:
            description = (product.item_details or "").strip()
            if not description:
                continue

            # Either half is worth remembering on its own. Requiring the
            # stock item taught nothing from the common case where
            # inventory sync is off and the operator only ever picks the
            # line ledger — which is the pick they then had to repeat on
            # every bill, for ever.
            stock_item = _stock_item_for(product)
            ledger = getattr(product, "taxes", None)
            if stock_item is None and ledger is None:
                continue

            remember_item_choice(
                organization=organization, party=customer,
                description=description, stock_item=stock_item,
                ledger=ledger,
            )
            learned += 1

        if learned:
            logger.info(
                "Learned %d item mapping(s) for customer %s", learned, customer
            )

        # The party-level default, once for the whole bill. Only an
        # unambiguous bill teaches one — see the service.
        remember_party_default(
            organization=organization, party=customer,
            products=[
                SimpleNamespace(
                    taxes=getattr(p, "taxes", None),
                    stock_item=_stock_item_for(p),
                )
                for p in products
            ],
        )
    except Exception as exc:
        logger.warning("Item-mapping learning skipped (%s)", exc)


def get_structured_bill_data(analyzed_bill, organization):
    return invoice_common.structured_bill_data(
        analyzed_bill, organization,
        party_attr="customer", party_key="customer",
        emit_decimal=TALLY_EMIT_DECIMAL_QUANTITY,
    )


# ============================================================================
# Bill Sync View
# ✅
@extend_schema(
    summary="Sync Customer Bill",
    description="Sync verified customer bill with Tally system",
    request=BillSyncRequestSerializer,
    responses={200: SalesBillSyncResponseSerializer},
    tags=['Tally Customer Bills']
)
@requires(roles.SYNC_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def sales_bill_sync(request, org_id):
    """Sync verified customer bill with Tally"""
    serializer = BillSyncRequestSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({
            'error': 'Invalid Sync Request',
            'message': 'The sync request data is invalid. Please ensure the bill_id is provided and valid.',
            'details': serializer.errors,
            'error_code': 'INVALID_SYNC_REQUEST'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    bill_id = serializer.validated_data['bill_id']
    organization = get_organization_from_request(request, org_id)

    try:
        bill = TallySalesBill.objects.alive().get(id=bill_id, organization=organization)

        blocked = approval_service.gate_sync(bill, organization)
        if blocked:
            message, code = blocked
            return Response({
                'error': 'Approval Required',
                'message': message,
                'error_code': code,
            }, status=status.HTTP_409_CONFLICT)

        # Handle potential multiple analyzed bills - use the most recent one
        try:
            analyzed_bill = TallySalesAnalyzedBill.objects.get(selected_bill=bill)
        except TallySalesAnalyzedBill.MultipleObjectsReturned:
            # Multiple analyzed bills exist - use the most recent one and log warning
            logger.warning(f"Multiple TallySalesAnalyzedBill found for bill {bill_id} in sync, using the most recent one")
            analyzed_bill = TallySalesAnalyzedBill.objects.filter(
                selected_bill=bill
            ).order_by('-created_at').first()

            # Optionally clean up duplicate records (keep only the most recent)
            duplicate_bills = TallySalesAnalyzedBill.objects.filter(
                selected_bill=bill
            ).exclude(id=analyzed_bill.id)

            if duplicate_bills.exists():
                duplicate_count = duplicate_bills.count()
                duplicate_bills.delete()
                logger.info(f"Cleaned up {duplicate_count} duplicate TallySalesAnalyzedBill records for bill {bill_id} during sync")

    except (TallySalesBill.DoesNotExist, TallySalesAnalyzedBill.DoesNotExist):
        return Response({
            'error': 'Bill or Analysis Data Not Found',
            'message': f'Bill with ID {bill_id} or its analyzed data not found. Please ensure the bill exists and has been analyzed.',
            'error_code': 'BILL_OR_ANALYSIS_NOT_FOUND'
        }, status=status.HTTP_404_NOT_FOUND)

    if bill.status != TallySalesBill.BillStatus.VERIFIED:
        return Response({
            'error': 'Bill Not Ready for Sync',
            'message': f'Bill must be in "Verified" status to sync with Tally. Current status: {bill.status}. Please verify the bill first.',
            'current_status': bill.status,
            'required_status': 'Verified',
            'error_code': 'BILL_NOT_VERIFIED'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # A sale marked reverse charge that still carries output GST is
    # stating two incompatible things. The purchase side has had this
    # check since RCM landed; the sales side stored the flag and did
    # nothing with it, so such an invoice synced with its output tax
    # intact and overstated the client's liability.
    from ..reverse_charge import sales_rcm_blockers

    rcm_reasons = sales_rcm_blockers(analyzed_bill, organization)
    if rcm_reasons:
        return Response({
            'error': 'Reverse Charge Conflict',
            'message': ' '.join(rcm_reasons),
            'reasons': rcm_reasons,
            'error_code': 'SALES_RCM_CONFLICT',
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # Sync XML falls back to "Unknown Customer" when customer is null —
    # posting that would create a ledger literally named "Unknown Customer"
    # in Tally. Block the sync until the operator picks or creates a customer.
    if analyzed_bill.customer is None:
        return Response({
            'error': 'Customer Not Selected',
            'message': 'This bill has no customer picked. Select an existing customer or create a new one before syncing to Tally.',
            'error_code': 'CUSTOMER_MISSING',
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # Master-sync check is now ADVISORY, not a hard block.
    # Old behavior: 409 refused sync until every BM-created ledger was
    # confirmed by Tally callback. That left users stuck when Tally TCP
    # was offline or slow. New behavior: always accept the sync into
    # BillMunshi's queue, mark bill status=SYNCED but keep
    # tally_synced=False. The Tally TCP polls both master + bill
    # queues; the callback flips tally_synced=True on success or writes
    # an error message on failure. Frontend reads bill.tally_synced +
    # bill.tally_sync_message to show the final state.
    from .bill_sync_guard import find_pending_masters
    pending_masters = find_pending_masters(analyzed_bill)

    # Pre-flight the feed's own builder before anything is marked Synced.
    #
    # Two builders exist per voucher type and they do not validate the
    # same things: this endpoint uses ``get_structured_bill_data`` while the
    # ``sync_bills`` feed Tally actually collects uses ``prepare_sync_data``,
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
        prepare_sync_data(analyzed_bill, organization)
    except ValueError as ve:
        return Response({
            'error': 'Voucher Cannot Be Posted',
            'message': str(ve),
            'error_code': 'SYNC_PAYLOAD_INVALID',
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    try:
        sync_data = get_structured_bill_data(analyzed_bill, organization)

        # Reset the sync flags on every fresh attempt so the Tally
        # Sync Status modal doesn't show a stale error from the previous
        # try. Tally's callback will populate the message when it responds.
        bill.status = TallySalesBill.BillStatus.SYNCED
        bill.tally_synced = False
        bill.tally_sync_message = ""
        bill.save(update_fields=['status', 'tally_synced', 'tally_sync_message'])

        # Queued, not posted. The POSTED event is written later by Tally's
        # own status callback, which is the only thing that knows.
        record_activity(
            bill, BillActivity.Action.SYNC_REQUESTED,
            actor=request.user, summary="Sent to Tally",
        )

        # Compose a human-friendly status the FE surfaces:
        #   "pending_tally"  → BillMunshi has queued the bill; Tally has not
        #                      yet confirmed it (either masters pending or
        #                      Tally TCP hasn't polled yet).
        #   "confirmed"      → callback already fired (rare on the sync
        #                      request itself; usually applies on later
        #                      reads).
        tally_state = "confirmed" if bill.tally_synced else "pending_tally"

        try:
            sync_response = sales_bill_sync_external_handler(sync_data, org_id, organization)
            return Response({
                "message": (
                    "Bill queued for Tally sync"
                    if tally_state == "pending_tally"
                    else "Bill synced to Tally"
                ),
                "bill_id": str(bill_id),
                "status": "Synced",
                "tally_sync_status": tally_state,
                "pending_masters": pending_masters,
                "pending_masters_count": len(pending_masters),
                "data": sync_response
            }, status=status.HTTP_200_OK)

        except Exception as sync_error:
            logger.warning(f"External sync failed but bill status updated: {str(sync_error)}")
            return Response({
                "message": "Bill queued for Tally sync (external handler failed)",
                "bill_id": str(bill_id),
                "status": "Synced",
                "tally_sync_status": tally_state,
                "pending_masters": pending_masters,
                "pending_masters_count": len(pending_masters),
                "sync_data": sync_data,
                "external_sync_error": str(sync_error)
            }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Bill sync failed: {str(e)}")
        return Response({
            'error': 'Bill Sync Failed',
            'message': 'The bill sync process encountered an error. This could be due to Tally system connectivity issues or invalid bill data. Please verify your data and try again.',
            'details': str(e),
            'error_code': 'SYNC_FAILED'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def sales_bill_sync_external_handler(sync_data, org_id, organization):
    """Handle external sync with the provided payload"""
    try:
        # Log the sync attempt
        logger.info(f"External sync handler called for organization {organization.id}")
        # logger.info(f"Sync data: {json.dumps(sync_data, indent=2)}")

        # Here you can add any external API calls or processing
        # For now, we'll just return a success response
        return sync_data

    except Exception as e:
        logger.error(f"External sync handler failed: {str(e)}")
        raise Exception(f"External sync failed: {str(e)}")


# ============================================================================
# Delete Customer Bill
# ✅
@extend_schema(
    summary="Delete Customer Bill",
    description="Delete a customer bill and its associated file",
    responses={204: None},
    tags=['Tally Customer Bills']
)
@requires(roles.TRASH_BILLS)
@api_view(['DELETE'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def sales_bill_delete(request, org_id, bill_id):
    """Delete customer bill."""
    from .bill_helpers import bill_delete_base
    return bill_delete_base(request, org_id, bill_id, TallySalesBill)


# ============================================================================
# Tally TCP Integration Views
# ✅
@extend_schema(
    summary="Get All Synced Bills",
    description="Get all synced bills with their products for the organization",
    responses={200: SalesBillSyncResponseSerializer(many=True)},
    tags=['Tally TCP']
)
@api_view(['GET'])
@permission_classes([OrganizationAPIKeyOrBearerToken])
def sales_bills_sync_list(request, org_id):
    """Get all synced bills with their products"""
    logger.info("sales_bills_sync_list called")
    # 🔹 Log caller info & headers
    try:
        logger.info(
            "sales_bills_sync_list called",
            extra={
                "path": request.get_full_path(),
                "method": request.method,
                "ip": get_client_ip(request),
                "headers": dict(request.headers),  # DRF >=3.12
            }
        )
    except Exception as e:
        logger.warning(f"Failed to log request headers: {e}")

    # Enhanced debug logging
    logger.info(f"Processing org_id from URL: {org_id}")

    # For API Key auth, organization might be in request.organization
    if hasattr(request, 'organization'):
        organization = request.organization
        logger.info(f"Using organization from API Key: {organization.id}")
    else:
        # Fallback to getting organization from org_id
        organization = get_organization_from_request(request, org_id)
        logger.info(f"Using organization from request: {organization.id if organization else None}")

    if not organization:
        logger.error("Organization not found")
        return Response({
            'error': 'Organization Access Denied',
            'message': f'Organization with ID {org_id} not found or you do not have access to it. Please check the organization ID and your API key permissions.',
            'error_code': 'ORG_NOT_FOUND'
        }, status=status.HTTP_404_NOT_FOUND)

    # Modified organization validation for API Key authentication
    # Always trust the organization from API Key or token auth and skip validation
    # This avoids string comparison issues with UUIDs
    logger.info(f"Proceeding with organization {organization.id}")

    logger.info(f"Querying bills for organization: {organization.id}")
    analyzed_bills = (
        TallySalesAnalyzedBill.objects.filter(
            organization=organization,
            selected_bill__status=TallySalesBill.BillStatus.SYNCED,
            selected_bill__tally_synced=False,
            # Never hand a trashed bill to the Tally TCP bridge.
            selected_bill__is_deleted=False,
        )
        .select_related('selected_bill', 'customer', 'igst_taxes', 'cgst_taxes', 'sgst_taxes')
        .prefetch_related(
            'products__taxes',
            'products__cgst_ledger',
            'products__sgst_ledger',
            'products__igst_ledger',
            # ``TallySalesConsolidatedProduct`` only has a single
            # ``taxes`` FK (the sales account); it has NO per-line CGST/SGST/
            # IGST ledgers. Consolidated products fall back to bill-level
            # tax ledgers at emit time (see prepare_sync_data). Adding
            # non-existent FKs here would crash Django prefetch validation.
            'consolidated_products__taxes',
            # Parent groups are read per ledger when building <ledgers>;
            # without these the feed fired a query per tax line.
            'products__cgst_ledger__parent',
            'products__sgst_ledger__parent',
            'products__igst_ledger__parent',
            'products__taxes__parent',
        )
        .order_by('-created_at')
    )

    # Bounded batch. If the Tally bridge has been offline the backlog can be
    # arbitrarily large, and building all of it in one request is what times
    # the connector out. The bridge polls repeatedly, so it drains.
    analyzed_bills = analyzed_bills[:SYNC_FEED_MAX_BILLS]

    bills_data = []
    # Shared across the batch: the org's TallyConfig and stock-item lookups
    # are identical for every bill in it.
    sync_cache = {}
    for analyzed_bill in analyzed_bills:
        sync_data = prepare_sync_data(analyzed_bill, organization, cache=sync_cache)
        dropped = sync_data.get("dropped") or []
        if dropped:
            # Don't hand Tally a voucher whose <ledgers> don't add up to
            # <total_amount> — it either fails the import or books a wrong
            # figure while we report "Synced". Hold the bill back and say why.
            reason = (
                "Not sent to Tally — unmapped ledger(s): "
                + "; ".join(dropped[:5])
                + ("; …" if len(dropped) > 5 else "")
            )
            logger.error("Withholding bill %s from sync: %s", analyzed_bill.bill_no, reason)
            bill = analyzed_bill.selected_bill
            if bill and bill.tally_sync_message != reason:
                bill.tally_sync_message = reason
                bill.save(update_fields=["tally_sync_message"])
            continue
        # Amounts are stored in the currency written on the document;
        # Tally's connector only speaks INR. Convert here, at the edge,
        # using the rate frozen on the bill rather than a fresh one —
        # re-fetching would silently restate a voucher that has already
        # been posted. Pure value substitution: no tag is added, removed
        # or reordered, and an INR bill (rate 1) passes through untouched.
        convert_sync_payload_to_inr(sync_data["data"], analyzed_bill.exchange_rate)
        bills_data.append(sync_data["data"])

    # Tally's TDL/TCP connector consumes XML natively and its text parser
    # choked on JSON (the `\"` escape for `"` inside item names broke ingestion).
    # XML sidesteps the issue: `"` is a normal character inside element
    # content, no escaping needed.
    xml_payload = _sync_data_to_xml(bills_data)
    return HttpResponse(xml_payload, content_type='application/xml; charset=utf-8')

#: Emit the line quantity with its decimal places.
#:
#: The quantity columns became DecimalField in migration 0058, so a
#: "2.5 kg" line is now STORED correctly. What reaches Tally is still
#: int()-ed, because changing it changes a value inside the sync
#: payload and the connector's TDL is not ours to test. Flip this to
#: True once the Tally dev confirms <quantity> takes a decimal; until
#: then every existing bill emits exactly the bytes it emits today.
TALLY_EMIT_DECIMAL_QUANTITY = invoice_common.EMIT_DECIMAL_QUANTITY


def _fmt_quantity(value):
    """The quantity as the payload should carry it."""
    return invoice_common.fmt_quantity(value, TALLY_EMIT_DECIMAL_QUANTITY)


def prepare_sync_data(analyzed_bill, organization, cache=None):
    """Build the sales sync payload for Tally TCP.

    The body is shared with the purchase feed — see
    ``invoice_common.sync_payload``. What is sales-specific is in
    ``FEED`` at the foot of this module.

    The party tag is ``customer_name``: the Sales importer on the Tally
    side reads ``$customer_name`` where the Purchase one reads
    ``$vendor_name``. That rename is the contract difference between
    the two handlers; everything else is the same shape.
    """
    return invoice_common.sync_payload(
        analyzed_bill, organization, cache, feed=FEED,
    )


# ============================================================================
# Bill Moving Between Modules Functionality (Tally)
# ============================================================================

@extend_schema(
    summary="Sync Bill to External System",
    description="Accept bill data payload for external system sync",
    responses={
        200: OpenApiResponse(description="Payload accepted successfully"),
        400: OpenApiResponse(description="Invalid payload")
    },
    tags=['Tally TCP']
)
@requires(roles.SYNC_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def sales_bill_sync_external(request, org_id):
    """Accept bill payload for external system sync"""
    organization = get_organization_from_request(request, org_id)
    if not organization:
        return Response(
            {
                'error': 'Organization Access Denied',
                'message': f'Organization with ID {org_id} not found or you do not have access to it. Please check the organization ID and your permissions.',
                'error_code': 'ORG_NOT_FOUND'
            },
            status=status.HTTP_404_NOT_FOUND
        )

    # Get the payload from request data
    payload = request.data

    if not payload:
        return Response(
            {
                'error': 'Missing Payload',
                'message': 'No payload data provided for external sync. Please provide the bill data to be processed.',
                'error_code': 'NO_PAYLOAD_PROVIDED'
            },
            status=status.HTTP_422_UNPROCESSABLE_ENTITY
        )

    try:
        # Log the received payload
        logger.info(f"External sync received payload for organization {organization.id}")
        logger.info(f"Payload: {json.dumps(payload, indent=2)}")

        # Here you can process the payload as needed
        # For now, we'll just acknowledge receipt

        return Response({
            'message': 'Payload received and processed successfully',
            'organization_id': str(organization.id),
            'payload_received': True,
            'timestamp': datetime.now().isoformat()
        }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"External sync failed: {str(e)}")
        return Response({
            'error': 'External Sync Processing Failed',
            'message': 'There was an error processing the external sync payload. This could be due to invalid data format or system issues.',
            'details': str(e),
            'error_code': 'EXTERNAL_SYNC_FAILED'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)




def _verify_party(bill):
    """The party a verified bill belongs to — its customer ledger."""
    return getattr(bill, "customer", None)


# What this feed is, stated once. Everything shared with the other
# invoice feed lives in ``invoice_common`` and is handed this object.
FEED = invoice_common.InvoiceFeed(
    party_attr="customer",
    payload_party_key="to",
    fk="sales_bill_analyzed",
    direction="output",
    bill_model=TallySalesBill,
    analysed_model=TallySalesAnalyzedBill,
    product_model=TallySalesAnalyzedProduct,
    consolidated_model=TallySalesConsolidatedProduct,
    blank_ledgers=frozenset({"", "no tax ledger", "no sales ledger", "no purchase ledger", "none", "null"}),
    find_party=find_customer_ledger,
    validate_ownership=validate_bill_ownership,
    learn_item_choices=_learn_item_choices,
    voucher_type="Sales",
    notes_opening="Sales invoice to",
    party_tag="customer_name",
    line_ledger_tag="sales_ledger",
    url_segment="sales-bill",
    unknown_party="Unknown Customer",
    party_parent_default="Sundry Debtors",
    coa_default_parent="Sales Accounts",
    no_line_ledger_label="No Sales Ledger",
    line_ledger_label="sales ledger",
    sync_blank_ledgers=frozenset(
        {"", "no sales ledger", "no purchase ledger", "no tax ledger", "none"}
    ),
    # No rcm_rows: reverse charge is the buyer paying tax the supplier
    # did not charge, so it has no place on a sales voucher.
)
