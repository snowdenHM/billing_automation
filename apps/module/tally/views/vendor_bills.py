# apps/module/tally/vendor_views_functional.py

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
from apps.common.services.bill_analysis import analyze_bill_file, get_vendor_bill_prompt
from apps.organizations.models import Organization
from . import invoice_common
# Re-exported: expense_bills and receipt_bills import these from here,
# and they now live in helpers alongside the other cross-feed utilities.
from .helpers import _clean_tally_text, _ledger_parent_name  # noqa: F401
from .helpers import (
    consolidated_line_extras, ledger_by_id, read_line_amounts,
)
from ..models import (
    TallyVendorBill,
    TallyVendorAnalyzedBill,
    TallyVendorAnalyzedProduct,
    TallyVendorConsolidatedProduct,
    # Import expense models for bill moving
    TallyExpenseBill,
    TallyExpenseAnalyzedBill,
    TallyExpenseAnalyzedProduct,
    TallyExpenseConsolidatedProduct,
    Ledger,
    ParentLedger,
    TallyConfig,
    StockItem
)
from ..serializers import (
    TallyVendorBillSerializer,
    TallyVendorAnalyzedBillSerializer,
    VendorBillUploadSerializer,
    BillAnalysisRequestSerializer,
    BillVerificationSerializer,
    BillSyncRequestSerializer,
    BillSyncResponseSerializer
)

# OpenAI Client – no longer used directly; AI analysis is handled by common services
logger = logging.getLogger(__name__)

# Most bills handed to the Tally bridge in a single /sync_bills/ response.
SYNC_FEED_MAX_BILLS = 100


# ============================================================================
# Helper Functions (duplicates removed – now imported from apps.common)
# Thin wrappers kept for backward-compatible call-sites
# ============================================================================

def check_duplicate_tally_vendor_bill(bill, organization):
    """Wrapper: delegates to apps.common.services.duplicate_detection.check_duplicate_bill."""
    return check_duplicate_bill(bill, organization, TallyVendorBill)



def analyze_bill_with_ai(bill, organization):
    """Analyze bill using OpenAI API — delegates to shared service."""
    return invoice_common.run_ai_analysis(
        bill, organization,
        prompt_fn=get_vendor_bill_prompt, process_fn=process_analysis_data,
    )


def validate_bill_ownership(json_data, organization):
    """Validate if the bill belongs to the organization — delegates to shared service.

    Checks the ``to`` field (bill recipient = our organization) against the
    organization. The ``from`` field is the vendor who issued the bill, not us.
    """
    from apps.common.services.ownership import validate_bill_ownership_simple
    return validate_bill_ownership_simple(
        json_data, organization, check_field='to', allow_empty=True,
        bill_type='vendor bill',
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
        ledger_type=ledger_type, rate=rate, direction="input",
    )


def find_vendor_ledger(company_name, organization, vendor_gst=None):
    """Delegates to shared find_tally_vendor_ledger in helpers."""
    from .helpers import find_tally_vendor_ledger
    return find_tally_vendor_ledger(
        company_name, organization, vendor_gst=vendor_gst,
        similarity_threshold=0.70, gst_search_scope='parents'
    )


def process_pdf_splitting(pdf_file, organization, file_type, uploaded_by):
    """Split PDF into individual pages and create separate bills"""
    return invoice_common.pdf_split(
        pdf_file, organization, file_type, uploaded_by,
        bill_model=TallyVendorBill,
    )


# ============================================================================
# API Views
# ✅
@extend_schema(
    summary="List Vendor Bills",
    description="Get all vendor bills for the organization",
    responses={200: TallyVendorBillSerializer(many=True)},
    tags=['Tally Vendor Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def vendor_bills_list(request, org_id):
    """Get all vendor bills for the organization."""
    from .bill_helpers import bills_list_base
    return bills_list_base(
        request, org_id,
        bill_model=TallyVendorBill,
        serializer_class=TallyVendorBillSerializer,
        include_ownership_filter=True,
    )


# ✅
@extend_schema(
    summary="Upload Vendor Bills",
    description="Upload single or multiple vendor bill files (PDF, JPG, PNG). Supports both single file and multiple file uploads.",
    request=VendorBillUploadSerializer,
    responses={201: TallyVendorBillSerializer(many=True)},
    tags=['Tally Vendor Bills']
)
@requires(roles.UPLOAD_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
@parser_classes([MultiPartParser, FormParser])
def vendor_bills_upload(request, org_id):
    """Handle single or multiple vendor bill file uploads with PDF splitting support"""
    from .bill_helpers import bills_upload_base
    from ..tasks import enqueue_vendor_bill_processing, split_pdf_bill_vendor

    return bills_upload_base(
        request=request,
        org_id=org_id,
        bill_model=TallyVendorBill,
        upload_serializer_class=VendorBillUploadSerializer,
        response_serializer_class=TallyVendorBillSerializer,
        pdf_split_func=process_pdf_splitting,
        enqueue_func=enqueue_vendor_bill_processing,
        bill_type_label="vendor",
        pdf_split_task_fn=split_pdf_bill_vendor,
    )


# ✅
@extend_schema(
    summary="Check Bill Processing Status",
    description="Check the status of background processing for a vendor bill",
    responses={200: "Bill processing status information"},
    tags=['Tally Vendor Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def vendor_bill_processing_status(request, org_id, bill_id):
    """Check the processing status of a vendor bill"""
    from .bill_helpers import bill_processing_status_base
    return bill_processing_status_base(request, org_id, bill_id, TallyVendorBill, "Vendor")


# ✅
@extend_schema(
    summary="Analyze Vendor Bill",
    description="Analyse a purchase bill with the AI service to extract its invoice data",
    request=BillAnalysisRequestSerializer,
    responses={
        200: TallyVendorAnalyzedBillSerializer,
        400: OpenApiResponse(description="Analysis failed")
    },
    tags=['Tally Vendor Bills']
)
@requires(roles.ANALYSE_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def vendor_bill_analyze(request, org_id):
    """Analyze vendor bill using OpenAI"""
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
        bill = TallyVendorBill.objects.alive().get(
            id=bill_id,
            organization=organization
        )
    except TallyVendorBill.DoesNotExist:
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
        is_duplicate, duplicate_bills, max_similarity = check_duplicate_tally_vendor_bill(bill, organization)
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
            "detail": "Tally vendor bill analyzed successfully",
            "analyzed_bill": TallyVendorAnalyzedBillSerializer(analyzed_bill).data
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
                    "vendor_name": dup['vendor_name'],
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

            logger.warning(f"Duplicate Tally vendor bill detected for {bill.bill_munshi_name} - {len(duplicate_bills)} similar bills found")

        logger.info(f"🎉 API Response ready - sending success response with status 200")
        return Response(response_data, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"💥 CRITICAL ERROR in vendor_bill_analyze: {str(e)}")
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
# Get Vendor Bill Detail
# ✅
@extend_schema(
    summary="Get Vendor Bill Details",
    description="Get vendor bill detail including analysis data and next bill to process",
    responses={200: "TallyVendorBillDetailSerializer"},
    tags=['Tally Vendor Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def vendor_bill_detail(request, org_id, bill_id):
    """Get vendor bill detail including analysis data using proper serializer"""
    from ..serializers import TallyVendorBillDetailSerializer
    from .bill_helpers import bill_detail_base
    return bill_detail_base(request, org_id, bill_id, TallyVendorBill, TallyVendorBillDetailSerializer)


# ===========================================================================
# Bill Verify View
from decimal import Decimal, InvalidOperation
from apps.common.converters import to_decimal as _to_decimal, to_int as _to_int  # noqa: E402


def calculate_product_gst(amount, product_gst_str, gst_type):
    """A line's IGST/CGST/SGST from its amount and its rate."""
    return invoice_common.product_gst(
        amount, product_gst_str, gst_type, TallyVendorAnalyzedBill,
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
    summary="Verify Vendor Bill",
    description="Verify analyzed vendor bill data and mark as verified",
    request=BillVerificationSerializer,
    responses={200: TallyVendorAnalyzedBillSerializer},
    tags=['Tally Vendor Bills']
)
@requires(roles.VERIFY_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def vendor_bill_verify(request, org_id):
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
        bill = TallyVendorBill.objects.alive().get(id=bill_id, organization=organization)

        # Handle potential multiple analyzed bills - use the most recent one
        try:
            analyzed_bill = TallyVendorAnalyzedBill.objects.get(selected_bill=bill, organization=organization)
        except TallyVendorAnalyzedBill.MultipleObjectsReturned:
            # Multiple analyzed bills exist - use the most recent one and log warning
            logger.warning(f"Multiple TallyVendorAnalyzedBill found for bill {bill_id}, using the most recent one")
            analyzed_bill = TallyVendorAnalyzedBill.objects.filter(
                selected_bill=bill,
                organization=organization
            ).order_by('-created_at').first()

            # Optionally clean up duplicate records (keep only the most recent)
            duplicate_bills = TallyVendorAnalyzedBill.objects.filter(
                selected_bill=bill,
                organization=organization
            ).exclude(id=analyzed_bill.id)

            if duplicate_bills.exists():
                duplicate_count = duplicate_bills.count()
                duplicate_bills.delete()
                logger.info(f"Cleaned up {duplicate_count} duplicate TallyVendorAnalyzedBill records for bill {bill_id}")

    except (TallyVendorBill.DoesNotExist, TallyVendorAnalyzedBill.DoesNotExist):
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
    allowed_statuses = [TallyVendorBill.BillStatus.ANALYSED, TallyVendorBill.BillStatus.VERIFIED]
    if bill.status == TallyVendorBill.BillStatus.SYNCED and not bill.tally_synced:
        allowed_statuses.append(TallyVendorBill.BillStatus.SYNCED)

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
            TOL = TallyVendorAnalyzedBill.ROUND_OFF_THRESHOLD  # Decimal('1.00')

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

            bill.status = TallyVendorBill.BillStatus.VERIFIED
            bill.save(update_fields=['status'])
            # Correction N3: what the operator picked for this party is
            # kept, so the next bill from them can offer it instead of
            # asking again. Best effort by design — see the service.
            remember_party_choices(
                verified_bill, module="tally", bill_type="vendor",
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
    from ..models import TallyVendorAnalyzedBill
    if not isinstance(analyzed_bill, TallyVendorAnalyzedBill):
        logger.error(f"Expected TallyVendorAnalyzedBill, got {type(analyzed_bill)}")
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
            "", "no tax ledger", "no purchase ledger", "none", "null",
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

        # Update vendor information. Prefer explicit ``vendor_id`` UUID
        # sent by the frontend dropdown — name-based fuzzy match can
        # silently pick a wrong vendor when two ledgers share a name
        # across parent groups. Falls back to name lookup only when
        # the frontend didn't send an ID (legacy shape).
        vendor_data = analyzed_data.get('vendor', {})
        if vendor_data:
            vendor_id = vendor_data.get('vendor_id') or vendor_data.get('id')
            if vendor_id:
                try:
                    from ..models import Ledger as _Ledger
                    analyzed_bill.vendor = _Ledger.objects.get(
                        id=vendor_id, organization=organization,
                    )
                except (_Ledger.DoesNotExist, ValueError):
                    logger.warning(
                        "Verify: vendor_id %s not found in org %s — "
                        "falling back to name match",
                        vendor_id, organization.id,
                    )
                    vendor_id = None
            if not vendor_id and vendor_data.get('vendor_name') != "No Ledger":
                vendor_name = vendor_data.get('vendor_name')
                if vendor_name:
                    current_vendor = analyzed_bill.vendor
                    # Case- and whitespace-insensitive compare — a differently-cased
                    # or whitespace-padded name from the FE previously triggered a
                    # find-or-create round-trip that duplicated the vendor ledger.
                    current_name_norm = (current_vendor.name or "").strip().lower() if current_vendor else ""
                    submitted_name_norm = vendor_name.strip().lower()
                    if not current_vendor or current_name_norm != submitted_name_norm:
                        vendor = find_or_create_vendor_ledger(vendor_name, vendor_data, organization)
                        if vendor:
                            analyzed_bill.vendor = vendor
                    else:
                        if vendor_data.get('master_id') and vendor_data['master_id'] != "No Ledger":
                            current_vendor.master_id = vendor_data['master_id']
                        if vendor_data.get('gst_in') and vendor_data['gst_in'] != "No Ledger":
                            current_vendor.gst_in = vendor_data['gst_in']
                        if vendor_data.get('company') and vendor_data['company'] != "No Ledger":
                            current_vendor.company = vendor_data['company']
                        current_vendor.save()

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
        # Reverse charge: the liability ledger the operator picked on
        # the voucher's mirror row. Sent flat, beside `taxes`, because
        # it carries no amount of its own — the amount is the input
        # row's, by definition.
        from ..models import Ledger as _Ledger
        for _head in ('igst', 'cgst', 'sgst'):
            _key = f'{_head}_rcm_taxes'
            if _key not in analyzed_data:
                continue
            _val = analyzed_data.get(_key)
            if not _val:
                setattr(analyzed_bill, _key, None)
                continue
            _ledger = _Ledger.objects.filter(
                id=_val, organization=organization,
            ).first()
            if _ledger is None:
                logger.warning(
                    "Ignoring %s=%s — no such Ledger in org %s",
                    _key, _val, organization.id,
                )
                continue
            setattr(analyzed_bill, _key, _ledger)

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
                      'lines_include_gst', 'is_reverse_charge',
                      'input_not_eligible'):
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
        if _head in {c for c, _ in TallyVendorAnalyzedBill.GSTType.choices}:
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
            analyzed_bill.gst_type = TallyVendorAnalyzedBill.GSTType.IGST
        elif _bill_cgst > 0 or _bill_sgst > 0:
            analyzed_bill.gst_type = TallyVendorAnalyzedBill.GSTType.CGST_SGST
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
                analyzed_bill.gst_type = TallyVendorAnalyzedBill.GSTType.IGST
            elif _line_cgst > 0 or _line_sgst > 0:
                analyzed_bill.gst_type = TallyVendorAnalyzedBill.GSTType.CGST_SGST
            else:
                analyzed_bill.gst_type = TallyVendorAnalyzedBill.GSTType.UNKNOWN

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
                    existing_consolidated = TallyVendorConsolidatedProduct.objects.filter(vendor_bill_analyzed=analyzed_bill)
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
                                tax_ledger = find_or_create_tax_ledger(tax_ledger_name, 'purchase', organization)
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
                            consolidated_product = TallyVendorConsolidatedProduct.objects.create(
                                vendor_bill_analyzed=analyzed_bill,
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
                            saved_product = TallyVendorConsolidatedProduct.objects.get(id=consolidated_product.id)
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
                                tax_ledger = find_or_create_tax_ledger(tax_ledger_name, 'purchase', organization)
                                if tax_ledger:
                                    logger.info(f"Found/created tax ledger for fallback: {tax_ledger.name} (ID: {tax_ledger.id})")
                                else:
                                    logger.warning(f"Failed to find/create tax ledger for fallback: {tax_ledger_name}")

                            # Create new consolidated product (since we allow multiple now)
                            consolidated_data = {
                                'vendor_bill_analyzed': analyzed_bill,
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
                            consolidated_product = TallyVendorConsolidatedProduct.objects.create(**consolidated_data)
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
                existing_consolidated = TallyVendorConsolidatedProduct.objects.filter(vendor_bill_analyzed=analyzed_bill)
                if existing_consolidated.exists():
                    logger.info(f"Keeping {existing_consolidated.count()} consolidated products (layout switching support)")
                    # Consolidated products are preserved for layout flexibility

        return analyzed_bill


def find_or_create_vendor_ledger(vendor_name, vendor_data, organization):
    """Delegates to shared find_or_create_tally_vendor_ledger in helpers."""
    from .helpers import find_or_create_tally_vendor_ledger
    return find_or_create_tally_vendor_ledger(
        vendor_name, vendor_data, organization,
        default_parent_name="Sundry Creditors", create_default_parent=True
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
    """Remember which stock item this vendor's wording turned out to mean.

    The operator has just answered, on this bill, the question that item
    auto-match could not: that "Sadabahar Soyabadi 20 Kg" from this
    supplier is "FORTUNE SOYA 15LTR". Storing it means the next bill
    from the same vendor arrives with its items already picked.

    The same verify also teaches the party-level default — the ledger
    and item this vendor's bills post to — but only from a bill that
    gives one unambiguous answer. See
    ``apps/common/services/party_defaults.py``.

    Only the pairs the operator actually resolved are learned — a line
    with no stock item chosen teaches nothing. Never raises: failing to
    learn must not fail the verify the user asked for.
    """
    try:
        from types import SimpleNamespace

        from ..models import StockItem

        vendor = getattr(analyzed_bill, "vendor", None)
        if vendor is None:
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
                organization=organization, party=vendor,
                description=description, stock_item=stock_item,
                ledger=ledger,
            )
            learned += 1

        if learned:
            logger.info(
                "Learned %d item mapping(s) for vendor %s", learned, vendor
            )

        # The party-level default, once for the whole bill. Only an
        # unambiguous bill teaches one — see the service.
        remember_party_default(
            organization=organization, party=vendor,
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
        party_attr="vendor", party_key="vendor",
        emit_decimal=TALLY_EMIT_DECIMAL_QUANTITY,
    )


# ============================================================================
# Bill Sync View
# ✅
@extend_schema(
    summary="Sync Vendor Bill",
    description="Sync verified vendor bill with Tally system",
    request=BillSyncRequestSerializer,
    responses={200: BillSyncResponseSerializer},
    tags=['Tally Vendor Bills']
)
@requires(roles.SYNC_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def vendor_bill_sync(request, org_id):
    """Sync verified vendor bill with Tally"""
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
        bill = TallyVendorBill.objects.alive().get(id=bill_id, organization=organization)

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
            analyzed_bill = TallyVendorAnalyzedBill.objects.get(selected_bill=bill)
        except TallyVendorAnalyzedBill.MultipleObjectsReturned:
            # Multiple analyzed bills exist - use the most recent one and log warning
            logger.warning(f"Multiple TallyVendorAnalyzedBill found for bill {bill_id} in sync, using the most recent one")
            analyzed_bill = TallyVendorAnalyzedBill.objects.filter(
                selected_bill=bill
            ).order_by('-created_at').first()

            # Optionally clean up duplicate records (keep only the most recent)
            duplicate_bills = TallyVendorAnalyzedBill.objects.filter(
                selected_bill=bill
            ).exclude(id=analyzed_bill.id)

            if duplicate_bills.exists():
                duplicate_count = duplicate_bills.count()
                duplicate_bills.delete()
                logger.info(f"Cleaned up {duplicate_count} duplicate TallyVendorAnalyzedBill records for bill {bill_id} during sync")

    except (TallyVendorBill.DoesNotExist, TallyVendorAnalyzedBill.DoesNotExist):
        return Response({
            'error': 'Bill or Analysis Data Not Found',
            'message': f'Bill with ID {bill_id} or its analyzed data not found. Please ensure the bill exists and has been analyzed.',
            'error_code': 'BILL_OR_ANALYSIS_NOT_FOUND'
        }, status=status.HTTP_404_NOT_FOUND)

    if bill.status != TallyVendorBill.BillStatus.VERIFIED:
        return Response({
            'error': 'Bill Not Ready for Sync',
            'message': f'Bill must be in "Verified" status to sync with Tally. Current status: {bill.status}. Please verify the bill first.',
            'current_status': bill.status,
            'required_status': 'Verified',
            'error_code': 'BILL_NOT_VERIFIED'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # Sync XML falls back to "Unknown Vendor" when vendor is null —
    # posting that would create a ledger literally named "Unknown Vendor"
    # in Tally. Block the sync until the operator picks or creates a vendor.
    if analyzed_bill.vendor is None:
        return Response({
            'error': 'Vendor Not Selected',
            'message': 'This bill has no vendor picked. Select an existing vendor or create a new one before syncing to Tally.',
            'error_code': 'VENDOR_MISSING',
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # Reverse charge: refuse rather than post a half-right voucher.
    #
    # Posting the input credit without the matching liability leaves the
    # voucher balanced against the party total and the GST position
    # wrong by the whole tax amount. Nothing would look broken, which is
    # exactly why it has to be refused here.
    from ..reverse_charge import purchase_rcm_blockers

    rcm_reasons = purchase_rcm_blockers(analyzed_bill, organization)
    if not rcm_reasons and analyzed_bill.is_reverse_charge and not VENDOR_BILL_EMIT_RCM_ROWS:
        rcm_reasons = [
            "Reverse charge is on, but this deployment is not yet emitting "
            "RCM liability rows on the purchase feed. Your Tally developer "
            "needs to confirm the purchase importer reads "
            "'debit_or_credit'; until then this bill would post its input "
            "credit without the matching liability."
        ]
    if rcm_reasons:
        return Response({
            'error': 'Reverse Charge Not Ready',
            'message': ' '.join(rcm_reasons),
            'error_code': 'RCM_NOT_READY',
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
        bill.status = TallyVendorBill.BillStatus.SYNCED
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
            sync_response = vendor_bill_sync_external_handler(sync_data, org_id, organization)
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


def vendor_bill_sync_external_handler(sync_data, org_id, organization):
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
# Delete Vendor Bill
# ✅
@extend_schema(
    summary="Delete Vendor Bill",
    description="Delete a vendor bill and its associated file",
    responses={204: None},
    tags=['Tally Vendor Bills']
)
@requires(roles.TRASH_BILLS)
@api_view(['DELETE'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def vendor_bill_delete(request, org_id, bill_id):
    """Delete vendor bill."""
    from .bill_helpers import bill_delete_base
    return bill_delete_base(request, org_id, bill_id, TallyVendorBill)


# ============================================================================
# Tally TCP Integration Views
# ✅
@extend_schema(
    summary="Get All Synced Bills",
    description="Get all synced bills with their products for the organization",
    responses={200: BillSyncResponseSerializer(many=True)},
    tags=['Tally TCP']
)
@api_view(['GET'])
@permission_classes([OrganizationAPIKeyOrBearerToken])
def vendor_bills_sync_list(request, org_id):
    """Get all synced bills with their products"""
    logger.info("vendor_bills_sync_list called")
    # 🔹 Log caller info & headers
    try:
        logger.info(
            "vendor_bills_sync_list called",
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
        TallyVendorAnalyzedBill.objects.filter(
            organization=organization,
            selected_bill__status=TallyVendorBill.BillStatus.SYNCED,
            selected_bill__tally_synced=False,
            # Never hand a trashed bill to the Tally TCP bridge.
            selected_bill__is_deleted=False,
        )
        .select_related('selected_bill', 'vendor', 'igst_taxes', 'cgst_taxes', 'sgst_taxes')
        .prefetch_related(
            'products__taxes',
            'products__cgst_ledger',
            'products__sgst_ledger',
            'products__igst_ledger',
            # ``TallyVendorConsolidatedProduct`` only has a single
            # ``taxes`` FK (purchase-side); it has NO per-line CGST/SGST/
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


def get_client_ip(request):
    """Extract client IP (supports reverse proxy headers)."""
    x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
    if x_forwarded_for:
        return x_forwarded_for.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")






def _resolve_ledger_by_name(organization, name):
    """Look up an existing ``Ledger`` by (organization, name). Returns None
    when not found. Used to pull the parent-group name for purchase ledgers
    that are referenced by name only inside the payload build."""
    if not name:
        return None
    try:
        return Ledger.objects.select_related('parent').filter(
            organization=organization, name=name
        ).first()
    except Exception:
        return None




def _sync_data_to_xml(bills_data):
    """Convert the list of sync-bill dicts built by ``prepare_sync_data`` into a
    Tally-compatible XML payload.

    Schema (``<ENVELOPE>`` root per Tally convention, then a single flat
    ``<ledgers>`` collection, each child a ``<ledger>`` entry — Tally TDL
    just iterates):

        <ENVELOPE>
         <data>
          <bill>
            <bill_no>MS/2025-26/3054</bill_no>
            <bill_date>20-12-2025</bill_date>
            <vendor_name>AGGARWAL TRADE LINK</vendor_name>
            <company>Spectrum Poly Pack and Packaging</company>
            <total_amount>3776.00</total_amount>
            <notes>...</notes>
            <ledgers>
              <ledger>
                <amount>288.00</amount>
                <ledger>CGST (ITC) @ 9%</ledger>
                <rate>18%</rate>
              </ledger>
              <ledger>
                <amount>288.00</amount>
                <ledger>SGST (ITC) @ 9%</ledger>
                <rate>18%</rate>
              </ledger>
              <!-- IGST / discount / cess / freight / round_off entries
                   share the same shape. ``<rate>`` is present only on
                   the GST entries (CGST/SGST/IGST). -->
            </ledgers>
            <items>
              <item>
                <name>1" SELF ADHESIVE TAPE</name>
                <details>Trophies 9502 Medium</details>
                <purchase_ledger>PURCHASE ACCOUNTS @18%</purchase_ledger>
                <price>400.00</price>
                <quantity>8</quantity>
                <amount>3200.00</amount>
              </item>
            </items>
          </bill>
         </data>
        </ENVELOPE>

    Mixed-rate bills produce multiple ``<ledger>`` entries — one per
    distinct ledger. Tally TDL iterates and posts each as its own voucher
    line, classifying it by the ``<ledger>`` name.

    ElementTree handles XML escaping of ``<``, ``>``, ``&``. Inner
    double-quotes stay literal inside element content (XML spec) so values
    like ``1" SELF ADHESIVE TAPE`` are preserved as-is.
    """
    from xml.etree import ElementTree as ET

    def _set_scalar(parent_elem, key, value):
        child = ET.SubElement(parent_elem, key)
        child.text = '' if value is None else str(value)

    def _emit_ledger_entry(parent_elem, entry):
        """Emit ONE ``<ledger>`` row. ``entry`` shape:
            {"amount": "288.00", "ledger": "...",
             "rate": "18%", "debit_or_credit": "debit"}
        ``rate`` is optional — only present on GST (cgst/sgst/igst) entries.
        ``debit_or_credit`` is optional — only present on journal-style
        bills (expense) where each ledger needs an explicit DR/CR.
        Purchase-voucher bills (vendor) omit it (DR/CR is implicit).
        """
        ledger_elem = ET.SubElement(parent_elem, "ledger")
        _set_scalar(ledger_elem, "amount", entry.get("amount"))
        _set_scalar(ledger_elem, "ledger", entry.get("ledger"))
        # Inline-master extra — parent group name, used by Tally only when
        # the ledger has to be created. Emitted whenever the caller put it in
        # the entry; whether to include it is decided per module in the
        # payload builder, NOT here (this emitter is shared by vendor,
        # expense and payment).
        if entry.get("parent"):
            _set_scalar(ledger_elem, "parent", entry["parent"])
        if entry.get("rate"):
            _set_scalar(ledger_elem, "rate", entry["rate"])
        if entry.get("debit_or_credit"):
            _set_scalar(ledger_elem, "debit_or_credit", entry["debit_or_credit"])

    # ``<data>`` is the document root — the shape the deployed TCP was built
    # against (``XML Object Path : "data:1"``).
    #
    # A ``<ENVELOPE>`` wrapper was tried and reverted. It is Tally's own
    # convention, but ``XML Object Path`` is absolute from the document root,
    # so adding a wrapper means every connector collection must change to
    # ``"ENVELOPE.data:1"`` and be recompiled in the SAME release. A mismatch
    # fails silently: the GET returns 200 and the bills appear in Tally's
    # request log, but the lookup matches nothing, no voucher is created, and
    # the status callback posts an empty ``{}``.
    root = ET.Element('data')
    for bill in bills_data:
        bill_elem = ET.SubElement(root, 'bill')
        for key, value in bill.items():
            if key == 'ledgers' and isinstance(value, list):
                # Emit <ledgers> only when there IS a ledger to put in it,
                # mirroring <items> below. An Item-Invoice bill with no GST
                # charged leaves this list empty, and Tally refuses a nil
                # collection outright — it does not merely ignore it the way
                # it ignores an empty <items>. Client-reported.
                if not value:
                    continue
                ledgers_elem = ET.SubElement(bill_elem, 'ledgers')
                for entry in value:
                    _emit_ledger_entry(ledgers_elem, entry)
            elif key == 'items' and isinstance(value, list):
                # Emit <items> only when there IS something to put in it.
                # In Accounting-Invoice mode (Inventory Sync = OFF) the
                # list is empty; Tally ignores an empty <items></items>
                # anyway, so we drop the tag entirely for a cleaner
                # payload — the presence of <items> alone is what tells
                # the TDL to switch to Item-Invoice mode.
                if not value:
                    continue
                items_elem = ET.SubElement(bill_elem, 'items')
                for item in value:
                    item_elem = ET.SubElement(items_elem, 'item')
                    for ik, iv in item.items():
                        _set_scalar(item_elem, ik, iv)
            else:
                _set_scalar(bill_elem, key, value)

    # ``xml_declaration=False`` drops the ``<?xml version='1.0' encoding='utf-8'?>``
    # prolog. Tally's TDL/TCP parser doesn't need it, and the client asked for
    # the response to start directly with ``<data>``.
    #
    # Empty values are left in ElementTree's default self-closing form
    # (``<hsn_code />``), matching the payload the deployed TCP was built
    # against. ``short_empty_elements=False`` would emit
    # ``<hsn_code></hsn_code>`` instead — identical to any XML parser, and
    # friendlier to a connector that scans for an opening/closing tag pair,
    # but it is a shape change and is being held back so the TCP can be
    # debugged against a known baseline.
    payload = ET.tostring(
        root, encoding='utf-8', xml_declaration=False
    ).decode('utf-8')
    return _emit_literal_ampersands(payload)


# ---------------------------------------------------------------------------
# Inline-master extras
# ---------------------------------------------------------------------------
# These control whether the payload carries, next to every master NAME, the
# fields Tally needs to CREATE that master when it doesn't already have it.
# The connector ignores an extra it wasn't built for, so each can be rolled
# out on its own.
#
# Scoped per feed so one can move without disturbing the others.
#
#   VENDOR extras -> <vendor_gst_in>, <vendor_parent>
#                    alongside <vendor_name>, so a party that only exists in
#                    BillMunshi can be created in Tally with its GSTIN and
#                    the right group.
#
#   LEDGER extras -> <parent> on every <ledgers>/<ledger> row, plus
#                    <purchase_ledger_parent> inside each <item> (the
#                    purchase account is a ledger too and needs a group to be
#                    created under).
#
#   ITEM extras   -> <unit>, <gst_rate>, <hsn_code> inside <item>, so a stock
#                    item that only exists in BillMunshi can be created in
#                    Tally with its unit and tax details.
#
#   ITEM PARENT   -> <parent> (the stock GROUP) inside <item>. Split out from
#                    the rest because it is optional: with no <parent> Tally
#                    files a new item under "Primary", which is usually what
#                    is wanted. Turn on to preserve a real stock group.
#
# The connector side that consumes these is written but not yet compiled into
# the live TCP — see BM MASTERS.txt (BMEnsureLedger / BMEnsureStockItem).
# Until that ships Tally simply ignores the extra tags.

# --- Vendor Bill (Purchase) ---
VENDOR_BILL_EMIT_VENDOR_EXTRAS = True
VENDOR_BILL_EMIT_LEDGER_EXTRAS = True
VENDOR_BILL_EMIT_ITEM_EXTRAS = True
VENDOR_BILL_EMIT_ITEM_PARENT = False

# --- Expense Bill (Journal) ---
# No item extras: a Journal voucher has no <items> block at all, every line
# is a <ledger> row, so ledger extras cover the whole payload.
EXPENSE_BILL_EMIT_VENDOR_EXTRAS = True
EXPENSE_BILL_EMIT_LEDGER_EXTRAS = True
# --- Reverse charge on a Purchase Voucher ---
# Whether the RCM liability rows are emitted on the purchase feed.
#
# OFF until the Tally side is confirmed, and that is not caution for its
# own sake. The liability rows are ordinary <ledger> rows carrying
# ``debit_or_credit: credit`` — a field the shared emitter already
# supports, but which the PURCHASE importer has never been sent. The
# docstring on _emit_ledger_entry records why: purchase vouchers omit it
# because DR/CR is implicit there.
#
# If the deployed TDL ignores the field, those rows post as further
# DEBITS: the input credit doubles and the liability never appears. The
# voucher would still balance against the party total, so nothing would
# look wrong — it would just be wrong, by the whole tax amount, on a
# GST return.
#
# The user settled this on 2026-11-11: the Tally developer owns their
# own importer, and our job is to send the payload. So the rows go out.
#
# What this adds, and ONLY for a bill whose ``is_reverse_charge`` is
# set: one extra <ledger> row per GST line, carrying a
# <debit_or_credit>credit</debit_or_credit> child. Every bill without
# the flag — which is every bill that exists today, the field defaults
# to False — produces byte-identical XML to before.
#
# One line to revert if the importer turns out not to read it.
VENDOR_BILL_EMIT_RCM_ROWS = True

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




# --- Payment Voucher ---
# No vendor extras: <vendor> is deliberately emitted empty on this feed
# (Client Correction 26 — the picked party is identification only and its
# name/GST is never sent), so there is no vendor master to describe. The
# party, bank/cash and GST ledgers all arrive as <ledger> rows, which the
# ledger extras cover.
PAYMENT_EMIT_LEDGER_EXTRAS = True


# ---------------------------------------------------------------------------
# Ampersand handling for the Tally TCP payload
# ---------------------------------------------------------------------------
# ``&`` is legal in XML *only* as the entity ``&amp;``, and that is what
# ElementTree emits. A conformant parser decodes it straight back to ``&``,
# and Tally's own XML export writes group names the same way
# (``Duties &amp; Taxes``).
#
# Emitting a bare ``&`` was tried in production and broke the sync. Keeping
# the finding here so it is not tried a third time.
#
# The connector reads this feed with ``Data Source: HTTP XML`` — Tally's own
# XML reader. A bare ``&`` is not well-formed XML, so the parse fails for the
# WHOLE document, not just the records containing ``&``. Observed symptoms:
#
#   * The HTTP GET succeeded and the bills were visible in Tally's own
#     request log, so it looked like the data had arrived.
#   * The collection was empty all the same, so the importer's
#     ``If : Not $$IsEmpty:$bill[1].voucher_type`` guard skipped every bill
#     silently — no voucher, no error file.
#   * The status callback posted a literal ``{}``, leaving every bill
#     pending and re-sent on the next poll.
#
# Note that a bare ``&`` still *renders* fine in Postman: its pretty-printer
# is lenient, so the response looks healthy while real parsers reject it.
# Tally's own XML export writes ``Duties &amp; Taxes``.
#
# Leave this ``False``. It exists only as a documented escape hatch.
# ``<`` and ``>`` stay escaped either way — those break tag structure itself.
EMIT_LITERAL_AMPERSAND = False


def _emit_literal_ampersands(xml_text):
    """Turn ``&amp;`` back into a bare ``&`` in the serialized payload.

    Deliberately narrow: only the ``&amp;`` entity is reverted, so ``&lt;``
    and ``&gt;`` keep protecting the tag structure. A value that literally
    contained the seven characters ``&amp;`` would round-trip differently
    after this, which is not a case that arises in Tally master names.
    """
    if not EMIT_LITERAL_AMPERSAND:
        return xml_text
    return xml_text.replace('&amp;', '&')


def prepare_sync_data(analyzed_bill, organization, cache=None):
    """Build the purchase sync payload for Tally TCP.

    The body is shared with the sales feed — see
    ``invoice_common.sync_payload``. What is purchase-specific is in
    ``FEED`` at the foot of this module.

    The party tag is ``vendor_name``, and it is the only one the
    connector reads on this feed:

        PURCHASE IN TALLY.txt:296   Compute : PRT : $vendor_name
        import_purchase_new.txt:57  Set : party : $vendor_name

    A duplicate ``vendor`` tag carrying the identical value used to be
    emitted alongside it. Nothing consumed it — neither purchase
    importer references ``$vendor`` — so it was dropped to keep the
    payload at the shape the deployed TCP was built against. The
    Journal and Payment feeds do still carry ``<vendor>``; that is
    their own contract and is unaffected.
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
def vendor_bill_sync_external(request, org_id):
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
    """The party a verified bill belongs to — its vendor ledger."""
    return getattr(bill, "vendor", None)


# What this feed is, stated once. Everything shared with the other
# invoice feed lives in ``invoice_common`` and is handed this object.
def _purchase_rcm_rows(analyzed_bill, organization):
    """The reverse-charge liability mirroring the input credit.

    Imported lazily: apps.module.tally.reverse_charge imports from this
    module, so naming it at import time is a cycle.
    """
    from ..reverse_charge import purchase_rcm_rows

    return purchase_rcm_rows(analyzed_bill, organization)


FEED = invoice_common.InvoiceFeed(
    party_attr="vendor",
    payload_party_key="from",
    fk="vendor_bill_analyzed",
    direction="input",
    bill_model=TallyVendorBill,
    analysed_model=TallyVendorAnalyzedBill,
    product_model=TallyVendorAnalyzedProduct,
    consolidated_model=TallyVendorConsolidatedProduct,
    blank_ledgers=frozenset({"", "no tax ledger", "no purchase ledger", "none", "null"}),
    find_party=find_vendor_ledger,
    validate_ownership=validate_bill_ownership,
    learn_item_choices=_learn_item_choices,
    voucher_type="Purchase",
    notes_opening="Bill from",
    party_tag="vendor_name",
    line_ledger_tag="purchase_ledger",
    url_segment="vendor-bill",
    unknown_party="Unknown Vendor",
    party_parent_default="Sundry Creditors",
    coa_default_parent="Purchase Accounts",
    no_line_ledger_label="No Purchase Ledger",
    line_ledger_label="purchase ledger",
    sync_blank_ledgers=frozenset(
        {"", "no purchase ledger", "no tax ledger", "none"}
    ),
    rcm_rows=_purchase_rcm_rows,
)
