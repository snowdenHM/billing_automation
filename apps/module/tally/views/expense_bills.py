# apps/module/tally/expense_views_functional.py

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
    extract_journal_line_items,
    find_journal_tax_ledger,
    process_existing_journal_analysis_data,
    extract_journal_bill_number,
    journal_sync_external_handler,
    sync_journal_bill_external,
    verify_journal_bill,
)
from .helpers import ledger_by_id
from ..models import (
    set_printed_round_off,
    TallyExpenseBill,
    TallyExpenseAnalyzedBill,
    TallyExpenseAnalyzedProduct,
    TallyExpenseConsolidatedProduct,
    TallyExpenseGstLine,
    Ledger,
    ParentLedger,
    TallyConfig,
    TallyVendorBill
)
from .vendor_bills import (
    _sync_data_to_xml, _clean_tally_text, _ledger_parent_name, SYNC_FEED_MAX_BILLS,
    _resolve_ledger_by_name,
    EXPENSE_BILL_EMIT_VENDOR_EXTRAS, EXPENSE_BILL_EMIT_LEDGER_EXTRAS,
)
from ..serializers import (
    TallyExpenseBillSerializer,
    TallyExpenseAnalyzedBillSerializer,
    ExpenseBillUploadSerializer,
    ExpenseBillAnalysisRequestSerializer,
    ExpenseBillVerificationSerializer,
    ExpenseBillSyncRequestSerializer,
    ExpenseBillSyncResponseSerializer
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
parse_expense_bill_date = parse_bill_date


def check_duplicate_tally_expense_bill(bill, organization):
    """Wrapper: delegates to apps.common.services.duplicate_detection.check_duplicate_bill."""
    return check_duplicate_bill(bill, organization, TallyExpenseBill)


def analyze_expense_bill_with_ai(bill, organization):
    """Analyze expense bill using OpenAI API — delegates to shared service."""
    logger.info(f"Starting AI analysis for expense bill {bill.id}, file: {bill.file.name}")

    try:
        json_data = analyze_bill_file(bill.file.path, bill.file.name, get_expense_bill_prompt(), bill=bill)
        logger.info(f"AI analysis successful for expense bill {bill.id}")
    except Exception as e:
        logger.error(f"AI analysis failed for expense bill {bill.id}: {e}")
        raise Exception(f"AI processing failed: {str(e)}")

    # Process and save extracted data
    return process_expense_analysis_data(bill, json_data, organization)


def validate_expense_bill_ownership(json_data, organization):
    """Validate if the expense bill belongs to the organization — delegates to shared service.

    Checks the ``to`` field (customer/recipient). Lenient when no customer info
    is present (common for general receipts).
    """
    from apps.common.services.ownership import validate_bill_ownership_simple
    return validate_bill_ownership_simple(
        json_data, organization, check_field='to', allow_empty=True,
        bill_type='expense bill',
    )


def process_expense_analysis_data(bill, json_data, organization):
    """A fresh AI response into an analysed voucher — see ``journal_common``."""
    return process_journal_analysis_data(bill, json_data, organization, EXPENSE_FEED)


def extract_expenses_from_properties(json_data):
    """Safely extract expenses from properties format"""
    try:
        expenses_data = safe_get_nested(json_data, ["properties", "expenses", "items"], [])
        if isinstance(expenses_data, list):
            extracted_expenses = []
            for expense in expenses_data:
                if isinstance(expense, dict):
                    extracted_expense = {
                        "description": safe_get_nested(expense, ["description", "const"], ""),
                        "category": safe_get_nested(expense, ["category", "const"], ""),
                        "amount": safe_get_nested(expense, ["amount", "const"], 0)
                    }
                    extracted_expenses.append(extracted_expense)
            return extracted_expenses
        return []
    except Exception:
        return []


def find_appropriate_expense_tax_ledger(organization, igst_val, cgst_val, sgst_val,
                                        ledger_type='bill', rate=None):
    """Delegates to shared find_tally_tax_ledger in helpers."""
    from .helpers import find_tally_tax_ledger
    # A expense voucher carries input GST.
    return find_tally_tax_ledger(organization, igst_val, cgst_val, sgst_val,
                                 ledger_type=ledger_type, rate=rate,
                                 direction="input")


def find_expense_vendor_ledger(company_name, organization, vendor_gst=None):
    """Delegates to shared find_tally_vendor_ledger in helpers."""
    from .helpers import find_tally_vendor_ledger
    return find_tally_vendor_ledger(
        company_name, organization, vendor_gst=vendor_gst,
        use_config_threshold=True, gst_search_scope='all',
        fallback_all_ledgers=True
    )


def process_pdf_splitting_expense(pdf_file, organization, file_type, uploaded_by):
    """Split PDF into individual pages and create separate expense bills"""
    return split_pdf_to_bills(
        pdf_file=pdf_file,
        organization=organization,
        file_type=file_type,
        uploaded_by=uploaded_by,
        bill_model=TallyExpenseBill,
        filename_prefix="BM-Expense-Page"
    )


# ============================================================================
# API Views
# ✅
@extend_schema(
    summary="List Expense Bills",
    description="Get all expense bills for the organization",
    responses={200: TallyExpenseBillSerializer(many=True)},
    tags=['Tally Expense Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def expense_bills_list(request, org_id):
    """Get all expense bills for the organization."""
    from .bill_helpers import bills_list_base
    return bills_list_base(
        request, org_id,
        bill_model=TallyExpenseBill,
        serializer_class=TallyExpenseBillSerializer,
        include_ownership_filter=False,  # Expense doesn't have ownership filter
    )


# ✅
@extend_schema(
    summary="Upload Expense Bills",
    description="Upload single or multiple expense bill files (PDF, JPG, PNG). Supports both single file and multiple file uploads.",
    request=ExpenseBillUploadSerializer,
    responses={201: TallyExpenseBillSerializer(many=True)},
    tags=['Tally Expense Bills']
)
@requires(roles.UPLOAD_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
@parser_classes([MultiPartParser, FormParser])
def expense_bills_upload(request, org_id):
    """Handle single or multiple expense bill file uploads with PDF splitting support"""
    from .bill_helpers import bills_upload_base
    from ..tasks import enqueue_expense_bill_processing, split_pdf_bill_expense

    return bills_upload_base(
        request=request,
        org_id=org_id,
        bill_model=TallyExpenseBill,
        upload_serializer_class=ExpenseBillUploadSerializer,
        response_serializer_class=TallyExpenseBillSerializer,
        pdf_split_func=process_pdf_splitting_expense,
        enqueue_func=enqueue_expense_bill_processing,
        bill_type_label="expense",
        pdf_split_task_fn=split_pdf_bill_expense,
    )


# ✅
@extend_schema(
    summary="Check Bill Processing Status",
    description="Check the status of background processing for an expense bill",
    responses={200: "Bill processing status information"},
    tags=['Tally Expense Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def expense_bill_processing_status(request, org_id, bill_id):
    """Check the processing status of an expense bill"""
    from .bill_helpers import bill_processing_status_base
    return bill_processing_status_base(request, org_id, bill_id, TallyExpenseBill, "Expense")


# ✅
@extend_schema(
    summary="Analyze Expense Bill",
    description="Analyse an expense bill with the AI service to extract its expense data",
    request=ExpenseBillAnalysisRequestSerializer,
    responses={
        200: TallyExpenseAnalyzedBillSerializer,
        400: OpenApiResponse(description="Analysis failed")
    },
    tags=['Tally Expense Bills']
)
@requires(roles.ANALYSE_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def expense_bill_analyze(request, org_id):
    """Analyze expense bill using OpenAI"""
    serializer = ExpenseBillAnalysisRequestSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({
            'error': 'Invalid Analysis Request',
            'message': 'The expense bill analysis request data is invalid. Please ensure the bill_id is provided and valid.',
            'details': serializer.errors,
            'error_code': 'INVALID_ANALYSIS_REQUEST'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    bill_id = serializer.validated_data['bill_id']
    organization = get_organization_from_request(request, org_id)

    try:
        bill = TallyExpenseBill.objects.alive().get(
            id=bill_id,
            organization=organization
        )
    except TallyExpenseBill.DoesNotExist:
        return Response(
            {'error': 'Bill not found'},
            status=status.HTTP_404_NOT_FOUND
        )

    if bill.process:
        return Response({
            'message': 'Expense Bill Already Analyzed',
            'data': 'This expense bill has already been processed and analyzed. Use the verification endpoint to modify the analyzed data.',
            'error_code': 'EXPENSE_BILL_ALREADY_PROCESSED'
        }, status=status.HTTP_200_OK)

    try:
        # Check if bill already has analyzed data
        if bill.analysed_data:
            logger.info(f"Using existing analyzed data for expense bill {bill_id}")
            analyzed_bill = process_existing_expense_analysis_data(bill, bill.analysed_data, organization)
        else:
            logger.info(f"Running new OpenAI analysis for expense bill {bill_id}")
            analysis_result = analyze_expense_bill_with_ai(bill, organization)
            if isinstance(analysis_result, dict) and not analysis_result.get('success'):
                return Response({
                    'error': 'Expense Bill Analysis Failed',
                    'message': 'The expense bill analysis could not be completed. This might be due to poor image quality, unsupported file format, or AI service issues.',
                    'details': analysis_result.get('error', 'Unknown error'),
                    'error_code': 'EXPENSE_ANALYSIS_FAILED'
                }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
            analyzed_bill = analysis_result if not isinstance(analysis_result, dict) else analysis_result.get('analyzed_bill')

        # Check for duplicate bills after analysis
        is_duplicate, duplicate_bills, max_similarity = check_duplicate_tally_expense_bill(bill, organization)

        # Persist duplicate metadata (was imported but never called;
        # duplicate badge on list stayed empty). Mirror of vendor bill fix.
        try:
            update_bill_duplicate_metadata(bill, duplicate_bills or [], max_similarity or 0)
        except Exception as meta_err:
            logger.warning(
                "Failed to persist duplicate metadata for expense bill %s: %s",
                bill.id, meta_err,
            )

        response_data = {
            "detail": "Tally expense bill analyzed successfully",
            "analyzed_bill": TallyExpenseAnalyzedBillSerializer(analyzed_bill).data
        }

        # Add duplicate warnings if found
        if is_duplicate:
            duplicate_warnings = []
            from apps.common.views import generate_signed_bill_file_url
            for dup in duplicate_bills:
                duplicate_bill = dup['bill']
                # Build bill URL — signed so the frontend viewer can load
                # it even though the media endpoint requires auth.
                bill_url = None
                if duplicate_bill.file:
                    try:
                        bill_url = generate_signed_bill_file_url(
                            duplicate_bill.file, request=request,
                        )
                    except Exception:
                        bill_url = None

                duplicate_warnings.append({
                    "duplicate_bill_id": str(duplicate_bill.id),
                    "duplicate_bill_name": duplicate_bill.bill_munshi_name,
                    "duplicate_bill_url": bill_url,
                    "similarity_score": round(dup['similarity_score'], 2),
                    "match_reasons": dup['match_reasons'],
                    "invoice_number": dup['invoice_number'],
                    "vendor_name": dup['vendor_name'],
                    "total": dup['total'],
                    "date": dup['date'],
                    "status": duplicate_bill.status
                })

            response_data.update({
                "duplicate_warning": True,
                "duplicate_count": len(duplicate_bills),
                "max_similarity": round(max_similarity, 2),
                "duplicate_bills": duplicate_warnings,
                "warning_message": f"{round(max_similarity, 1)}% similar to "
                                  f"{len(duplicate_bills)} existing bill(s)."
            })

            logger.warning(f"Duplicate Tally expense bill detected for {bill.bill_munshi_name} - {len(duplicate_bills)} similar bills found")

        return Response(response_data, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Expense bill analysis failed: {str(e)}")
        return Response({
            'error': 'Expense Bill Analysis Failed',
            'message': 'The expense bill analysis could not be completed. This might be due to poor image quality, unsupported file format, or AI service issues.',
            'details': str(e),
            'error_code': 'EXPENSE_ANALYSIS_FAILED'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def process_existing_expense_analysis_data(bill, existing_data, organization):
    """Rebuild from a stored payload — see ``journal_common``."""
    return process_existing_journal_analysis_data(
        bill, existing_data, organization, EXPENSE_FEED,
    )


# ============================================================================
# Get Expense Bill Detail
# ✅
@extend_schema(
    summary="Get Expense Bill Detail",
    description="Get detailed information about a specific expense bill including analysis data",
    responses={200: "TallyExpenseBillDetailSerializer"},
    tags=['Tally Expense Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def expense_bill_detail(request, org_id, bill_id):
    """Get expense bill detail including analysis data using proper serializer"""
    from ..serializers import TallyExpenseBillDetailSerializer
    from .bill_helpers import bill_detail_base
    return bill_detail_base(request, org_id, bill_id, TallyExpenseBill, TallyExpenseBillDetailSerializer)


# ===========================================================================
# Expense Bill Verify View
# ✅
@extend_schema(
    summary="Verify Expense Bill",
    description="Verify analyzed expense bill data and mark as verified",
    request=ExpenseBillVerificationSerializer,
    responses={200: TallyExpenseAnalyzedBillSerializer},
    tags=['Tally Expense Bills']
)
@requires(roles.VERIFY_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def expense_bill_verify(request, org_id):
    """Verify analyzed expense bill with user modifications"""
    return verify_journal_bill(request, org_id, EXPENSE_FEED)


def update_analyzed_expense_bill_data(analyzed_bill, analyzed_data, organization):
    """The verify screen's corrections — see ``journal_common``."""
    return update_analyzed_journal_bill_data(
        analyzed_bill, analyzed_data, organization, EXPENSE_FEED,
    )


def find_or_create_expense_chart_of_accounts_ledger(coa_name, organization):
    """Delegates to shared find_coa_ledger in helpers."""
    from .helpers import find_coa_ledger
    return find_coa_ledger(coa_name, organization)


def find_or_create_expense_vendor_ledger(vendor_name, vendor_data, organization):
    """Delegates to shared find_or_create_tally_vendor_ledger in helpers."""
    from .helpers import find_or_create_tally_vendor_ledger
    return find_or_create_tally_vendor_ledger(
        vendor_name, vendor_data, organization,
        default_parent_name=None, create_default_parent=False
    )


def find_or_create_expense_tax_ledger(ledger_name, tax_type, organization):
    """Delegates to shared find_or_create_tally_tax_ledger in helpers."""
    from .helpers import find_or_create_tally_tax_ledger
    return find_or_create_tally_tax_ledger(ledger_name, tax_type, organization)


def update_analyzed_expense_products(analyzed_bill, expense_items, organization):
    """The voucher's lines from the verify payload — see ``journal_common``."""
    return update_analyzed_journal_products(
        analyzed_bill, expense_items, organization, EXPENSE_FEED,
    )


def _learn_party_default(analyzed_bill, organization):
    """What this party's vouchers post to — see ``journal_common``."""
    return learn_journal_party_default(analyzed_bill, organization, EXPENSE_FEED)


def get_structured_expense_bill_data(analyzed_bill, organization):
    """Get structured expense bill data in the same format as detail view.

    Response shape mirrors vendor_bills fix: nested ``bill_details``
    kept for sync consumers, PLUS flat mirror keys the FE reads on
    verify (``bill_no``/``bill_date``/``due_date``/``total_amount``/
    ``consolidate``/``consolidate_prod``). Tax and product rows also
    ship ``ledger_id`` UUIDs so the FE can re-select the exact dropdown
    option on reload without name-collision guessing.
    """
    vendor_ledger = analyzed_bill.vendor
    analyzed_bill_products = analyzed_bill.products.all()
    bill_date_str = analyzed_bill.bill_date.strftime('%d-%m-%Y') if analyzed_bill.bill_date else None
    # Correction 2: the date Tally posts the voucher under. Today unless
    # the operator chose otherwise — never the bill's own date, which is
    # whatever the invoice was printed with and is sent separately. It
    # freezes once Tally confirms the voucher (see bill_status.py).
    voucher_date_str = (
        analyzed_bill.voucher_date or timezone.localdate()
    ).strftime('%d-%m-%Y')
    due_date_str = analyzed_bill.due_date.strftime('%d-%m-%Y') if analyzed_bill.due_date else None
    team_slug = organization.name if hasattr(organization, 'name') else str(organization.id)

    consolidated_rows = []
    try:
        for cp in analyzed_bill.consolidated_products.all():
            consolidated_rows.append({
                "id": str(cp.id),
                "item_id": str(cp.id),
                "item_details": cp.item_details,
                "chart_of_accounts": cp.chart_of_accounts.name if cp.chart_of_accounts else "",
                "chart_of_accounts_id": str(cp.chart_of_accounts.id) if cp.chart_of_accounts else None,
                "amount": float(cp.amount or 0),
                "debit_or_credit": cp.debit_or_credit or "debit",
                "original_entries_count": cp.original_entries_count or 0,
            })
    except Exception:
        consolidated_rows = []

    return {
        "vendor": {
            "master_id": vendor_ledger.master_id if vendor_ledger and vendor_ledger.master_id else "",
            "name": vendor_ledger.name if vendor_ledger and vendor_ledger.name else "",
            "vendor_name": vendor_ledger.name if vendor_ledger and vendor_ledger.name else "",
            "gst_in": vendor_ledger.gst_in if vendor_ledger and vendor_ledger.gst_in else "",
            "company": vendor_ledger.company if vendor_ledger and vendor_ledger.company else "",
            "id": str(vendor_ledger.id) if vendor_ledger else None,
        },
        "bill_details": {
            "voucher": analyzed_bill.voucher or "",
            "bill_number": analyzed_bill.bill_no,
            "date": bill_date_str,
            "due_date": due_date_str,
            "total_amount": float(analyzed_bill.total or 0),
            "company_id": team_slug,
        },
        # ---- flat mirror keys the FE reads on verify response ----
        "bill_no": analyzed_bill.bill_no or "",
        "bill_date": bill_date_str,
        "voucher_date": voucher_date_str,
        "due_date": due_date_str,
        "total_amount": float(analyzed_bill.total or 0),
        "consolidate": bool(getattr(analyzed_bill, "consolidate", False)),
        "consolidate_prod": consolidated_rows,
        "note": analyzed_bill.note or "",
        "taxes": {
            "igst": {
                "amount": float(analyzed_bill.igst or 0),
                "ledger": str(analyzed_bill.igst_taxes) if analyzed_bill.igst_taxes else "",
                "ledger_id": str(analyzed_bill.igst_taxes.id) if analyzed_bill.igst_taxes else None,
                "debit_or_credit": analyzed_bill.igst_debit_or_credit or "debit",
            },
            "cgst": {
                "amount": float(analyzed_bill.cgst or 0),
                "ledger": str(analyzed_bill.cgst_taxes) if analyzed_bill.cgst_taxes else "",
                "ledger_id": str(analyzed_bill.cgst_taxes.id) if analyzed_bill.cgst_taxes else None,
                "debit_or_credit": analyzed_bill.cgst_debit_or_credit or "debit",
            },
            "sgst": {
                "amount": float(analyzed_bill.sgst or 0),
                "ledger": str(analyzed_bill.sgst_taxes) if analyzed_bill.sgst_taxes else "",
                "ledger_id": str(analyzed_bill.sgst_taxes.id) if analyzed_bill.sgst_taxes else None,
                "debit_or_credit": analyzed_bill.sgst_debit_or_credit or "debit",
            },
            "tds": {
                "amount": float(analyzed_bill.tds or 0),
                "ledger": str(analyzed_bill.tds_taxes) if analyzed_bill.tds_taxes else "",
                "ledger_id": str(analyzed_bill.tds_taxes.id) if analyzed_bill.tds_taxes else None,
                "debit_or_credit": analyzed_bill.tds_debit_or_credit or "debit",
            },
            "other_adjustment": {
                "amount": float(analyzed_bill.other_adjustment or 0),
                "ledger": str(analyzed_bill.other_adjustment_taxes) if analyzed_bill.other_adjustment_taxes else "",
                "ledger_id": str(analyzed_bill.other_adjustment_taxes.id) if analyzed_bill.other_adjustment_taxes else None,
                "debit_or_credit": analyzed_bill.other_adjustment_debit_or_credit or "debit",
            },
            "round_off": {
                "amount": float(analyzed_bill.round_off or 0),
                "ledger": str(analyzed_bill.round_off_taxes) if analyzed_bill.round_off_taxes else "",
                "ledger_id": str(analyzed_bill.round_off_taxes.id) if analyzed_bill.round_off_taxes else None,
                "debit_or_credit": analyzed_bill.round_off_debit_or_credit or "debit",
            }
        },
        "expense_items": [
            {
                "id": str(item.id),
                "item_id": str(item.id),
                "item_details": item.item_details,
                # Name for display + explicit UUID for dropdown reselect
                # (was returning stringified ledger which sometimes read
                # as ``"None"`` — hunted a non-existent ledger).
                "chart_of_accounts": item.chart_of_accounts.name if item.chart_of_accounts else "",
                "chart_of_accounts_id": str(item.chart_of_accounts.id) if item.chart_of_accounts else None,
                "amount": float(item.amount or 0),
                "debit_or_credit": item.debit_or_credit,
            }
            for item in analyzed_bill_products
        ],
        # Multi-rate GST lines. ``ledger_id`` is the UUID for FE
        # re-select; ``ledger_name`` is the display label.
        "gst_lines": [
            {
                "id": str(line.id),
                "rate": line.rate or "",
                "tax_type": line.tax_type,
                "amount": float(line.amount or 0),
                "ledger_id": str(line.ledger_id) if line.ledger_id else None,
                "ledger": str(line.ledger_id) if line.ledger_id else None,  # legacy key
                "ledger_name": line.ledger.name if line.ledger else "",
                "debit_or_credit": line.debit_or_credit or "debit",
            }
            for line in analyzed_bill.gst_lines.all()
        ],
    }


# ============================================================================
# Expense Bill Sync View
# ✅
@extend_schema(
    summary="Sync Expense Bill",
    description="Sync verified expense bill with Tally system",
    request=ExpenseBillSyncRequestSerializer,
    responses={200: ExpenseBillSyncResponseSerializer},
    tags=['Tally Expense Bills']
)
@requires(roles.SYNC_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def expense_bill_sync(request, org_id):
    """Sync verified expense bill with Tally"""
    serializer = ExpenseBillSyncRequestSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({
            'error': 'Invalid Sync Request',
            'message': 'The expense bill sync request data is invalid. Please ensure the bill_id is provided and valid.',
            'details': serializer.errors,
            'error_code': 'INVALID_EXPENSE_SYNC_REQUEST'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    bill_id = serializer.validated_data['bill_id']
    organization = get_organization_from_request(request, org_id)

    try:
        bill = TallyExpenseBill.objects.alive().get(id=bill_id, organization=organization)

        blocked = approval_service.gate_sync(bill, organization)
        if blocked:
            message, code = blocked
            return Response({
                'error': 'Approval Required',
                'message': message,
                'error_code': code,
            }, status=status.HTTP_409_CONFLICT)
        analyzed_bill = TallyExpenseAnalyzedBill.objects.get(selected_bill=bill)
    except (TallyExpenseBill.DoesNotExist, TallyExpenseAnalyzedBill.DoesNotExist):
        return Response({
            'error': 'Expense Bill or Analysis Data Not Found',
            'message': f'Expense bill with ID {bill_id} or its analyzed data not found. Please ensure the expense bill exists and has been analyzed.',
            'error_code': 'EXPENSE_BILL_OR_ANALYSIS_NOT_FOUND'
        }, status=status.HTTP_404_NOT_FOUND)

    if bill.status != TallyExpenseBill.BillStatus.VERIFIED:
        return Response({
            'error': 'Expense Bill Not Ready for Sync',
            'message': f'Expense bill must be in "Verified" status to sync with Tally. Current status: {bill.status}. Please verify the expense bill first.',
            'current_status': bill.status,
            'required_status': 'Verified',
            'error_code': 'EXPENSE_BILL_NOT_VERIFIED'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # Sync XML falls back to "Unknown Vendor" when vendor is null —
    # posting that would create a literal "Unknown Vendor" ledger in Tally.
    if analyzed_bill.vendor is None:
        return Response({
            'error': 'Vendor Not Selected',
            'message': 'This bill has no vendor picked. Select an existing vendor or create a new one before syncing to Tally.',
            'error_code': 'VENDOR_MISSING',
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # Master-sync check is advisory (see vendor_bills.py note).
    from .bill_sync_guard import find_pending_masters
    pending_masters = find_pending_masters(analyzed_bill)

    # Pre-flight the feed's own builder before anything is marked Synced.
    #
    # Two builders exist per voucher type and they do not validate the
    # same things: this endpoint uses ``get_structured_expense_bill_data`` while the
    # ``sync_bills`` feed Tally actually collects uses ``prepare_expense_sync_data``,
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
        prepare_expense_sync_data(analyzed_bill, organization)
    except ValueError as ve:
        return Response({
            'error': 'Voucher Cannot Be Posted',
            'message': str(ve),
            'error_code': 'SYNC_PAYLOAD_INVALID',
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    try:
        sync_data = get_structured_expense_bill_data(analyzed_bill, organization)

        # Reset sync flags on every fresh attempt so the Tally Sync Status
        # modal doesn't show a stale error from the previous try.
        bill.status = TallyExpenseBill.BillStatus.SYNCED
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
            sync_response = expense_bill_sync_external_handler(sync_data, org_id, organization)
            return Response({
                "message": (
                    "Expense bill queued for Tally sync"
                    if tally_state == "pending_tally"
                    else "Expense bill synced to Tally"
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
            logger.warning(f"External expense sync failed but bill status updated: {str(sync_error)}")
            return Response({
                "message": "Expense bill queued for Tally sync (external handler failed)",
                "bill_id": str(bill_id),
                "status": "Synced",
                "tally_sync_status": tally_state,
                "pending_masters": pending_masters,
                "pending_masters_count": len(pending_masters),
                "sync_data": sync_data,
                "external_sync_error": str(sync_error)
            }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Expense bill sync failed: {str(e)}")
        return Response({
            'error': 'Expense Bill Sync Failed',
            'message': 'The expense bill sync process encountered an error. This could be due to Tally system connectivity issues or invalid expense data. Please verify your data and try again.',
            'details': str(e),
            'error_code': 'EXPENSE_SYNC_FAILED'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def expense_bill_sync_external_handler(sync_data, org_id, organization):
    """Handle external sync with the provided payload"""
    return journal_sync_external_handler(sync_data, org_id, organization, EXPENSE_FEED)


# ============================================================================
# Delete Expense Bill
# ✅
@extend_schema(
    summary="Delete Expense Bill",
    description="Delete an expense bill and its associated file",
    responses={204: None},
    tags=['Tally Expense Bills']
)
@requires(roles.TRASH_BILLS)
@api_view(['DELETE'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def expense_bill_delete(request, org_id, bill_id):
    """Delete expense bill."""
    from .bill_helpers import bill_delete_base
    return bill_delete_base(request, org_id, bill_id, TallyExpenseBill)


# ============================================================================
# Get Bills by Status
# ✅
@extend_schema(
    summary="Get Bills by Status",
    description="Get expense bills filtered by status",
    responses={200: TallyExpenseBillSerializer(many=True)},
    tags=['Tally Expense Bills']
)
@requires(roles.VIEW_BILLS)
@api_view(['GET'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def expense_bills_by_status(request, org_id):
    """Get bills filtered by status."""
    from .bill_helpers import bills_by_status_base
    return bills_by_status_base(request, org_id, TallyExpenseBill, TallyExpenseBillSerializer)


# ============================================================================
# Tally TCP Integration Views
# ✅
@extend_schema(
    summary="Get All Synced Expense Bills",
    description="Get all synced expense bills with their products for the organization",
    responses={200: ExpenseBillSyncResponseSerializer(many=True)},
    tags=['Tally TCP']
)
@api_view(['GET'])
@permission_classes([OrganizationAPIKeyOrBearerToken])
def expense_bills_sync_list(request, org_id):
    """Get all synced expense bills with their products"""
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
    analyzed_bills = TallyExpenseAnalyzedBill.objects.filter(
        organization=organization,
        selected_bill__status=TallyExpenseBill.BillStatus.SYNCED,
        selected_bill__tally_synced=False,
        # Never hand a trashed bill to the Tally TCP bridge.
        selected_bill__is_deleted=False,
    ).select_related(
        'selected_bill', 'vendor', 'igst_taxes', 'cgst_taxes', 'sgst_taxes'
    ).prefetch_related(
        'products__chart_of_accounts',
        'consolidated_products__chart_of_accounts',
        'gst_lines__ledger',
    ).order_by('-created_at')[:SYNC_FEED_MAX_BILLS]

    bills_data = []
    for analyzed_bill in analyzed_bills:
        sync_data = prepare_expense_sync_data(analyzed_bill, organization)
        # Amounts are stored in the currency written on the document;
        # Tally's connector only speaks INR. Convert here, at the edge,
        # using the rate frozen on the bill rather than a fresh one —
        # re-fetching would silently restate a voucher that has already
        # been posted. Pure value substitution: no tag is added, removed
        # or reordered, and an INR bill (rate 1) passes through untouched.
        convert_sync_payload_to_inr(sync_data["data"], analyzed_bill.exchange_rate)
        bills_data.append(sync_data["data"])

    # Tally TCP/TDL consumes XML natively (see vendor_bills.py for the
    # reasoning). The expense bill payload shape mirrors vendor bill but
    # adds <voucher_type>Journal</voucher_type>, <debit_or_credit> on every
    # <ledger>/<item>, and uses <expense_ledger> instead of <purchase_ledger>
    # inside each <item>. ``_sync_data_to_xml`` is shared and already handles
    # the optional ``debit_or_credit`` field.
    xml_payload = _sync_data_to_xml(bills_data)
    return HttpResponse(xml_payload, content_type='application/xml; charset=utf-8')


def prepare_expense_sync_data(analyzed_bill, organization):
    """Build the simplified sync payload for Tally TCP (Journal voucher).

    Top-level shape (mirrors vendor bill but for journal-style bills):
        {
          "bill_no": str, "bill_date": "DD-MM-YYYY",
          "voucher_type": "Journal",
          "vendor": str, "company": str,
          "total_amount": "54500.00",
          "notes": str,
          "ledgers": [
            # Every posting that hits a Tally ledger, flat list. There is
            # NO separate "items" key — expense lines are folded in here
            # too, so the Journal voucher has one collection to iterate.
            # Each entry: amount, ledger (name), parent, debit_or_credit.
            # GST entries additionally carry "rate" for cross-check.
            #
            # Debits and credits must match — 50000 + 4500 = 54500. Every
            # DR/CR below comes from what the verify screen stored on the
            # bill; none of it is hardcoded.
            {"amount": "50000.00", "ledger": "RENT EXPENSE",
             "parent": "Indirect Expenses", "debit_or_credit": "debit"},
            {"amount": "4500.00", "ledger": "CGST (ITC) @ 9%", "rate": "18%",
             "parent": "Duties & Taxes", "debit_or_credit": "debit"},
            {"amount": "54500.00", "ledger": "BLUE DART EXPRESS LTD",
             "parent": "Sundry Creditors", "debit_or_credit": "credit"},
            ...
          ]
        }

    Zero-amount entries are dropped. ``round_off`` may be negative.
    """
    vendor_ledger = analyzed_bill.vendor
    bill_date_str = (
        analyzed_bill.bill_date.strftime('%d-%m-%Y') if analyzed_bill.bill_date else None
    )
    # Correction 2: the date Tally posts the voucher under. Today unless
    # the operator chose otherwise — never the bill's own date, which is
    # whatever the invoice was printed with and is sent separately. It
    # freezes once Tally confirms the voucher (see bill_status.py).
    voucher_date_str = (
        analyzed_bill.voucher_date or timezone.localdate()
    ).strftime('%d-%m-%Y')
    company_name = organization.name if hasattr(organization, 'name') else str(organization.id)

    vendor_name = vendor_ledger.name if vendor_ledger and vendor_ledger.name else "Unknown Vendor"
    # Base URL is configurable so staging/self-hosted deployments
    # don't leak the production domain into Tally narration.
    _base = getattr(settings, "SITE_URL", "https://billmunshi.com").rstrip("/")
    # The journal entry is reached at /tally/journal-entry now. The
    # old path still routes to the same page, so narrations already
    # posted to Tally keep working.
    bill_url = f"{_base}/tally/journal-entry/{analyzed_bill.selected_bill.id}"
    notes_message = f"Bill from {vendor_name} entered via BillMunshi {bill_url}"

    Q2 = Decimal('0.01')

    def _money(value):
        if value is None or value == '':
            return Decimal('0.00')
        try:
            return Decimal(str(value)).quantize(Q2)
        except (InvalidOperation, ValueError, TypeError):
            return Decimal('0.00')

    def _fmt_money(value):
        return f"{_money(value):.2f}"

    def _dc(value):
        """Normalise DR/CR to lowercase ``debit`` or ``credit``; default debit."""
        v = (str(value) if value else "").strip().lower()
        return v if v in ("debit", "credit") else "debit"

    # ------------------------------------------------------------------
    # Source lines for the expense entries. Pulls from
    # consolidated_products when consolidate=True, individual products
    # otherwise.
    # ------------------------------------------------------------------
    use_consolidated = bool(getattr(analyzed_bill, 'consolidate', False))
    if use_consolidated:
        try:
            source_lines = list(analyzed_bill.consolidated_products.all())
            if not source_lines:
                use_consolidated = False
        except Exception as exc:
            logger.error(
                f"Error reading consolidated expense products for bill "
                f"{analyzed_bill.bill_no}: {exc}"
            )
            use_consolidated = False

    if not use_consolidated:
        source_lines = list(analyzed_bill.products.all())

    logger.info(
        "prepare_expense_sync_data: bill=%s, lines=%d, source=%s",
        analyzed_bill.bill_no, len(source_lines),
        'consolidated' if use_consolidated else 'individual',
    )

    # ------------------------------------------------------------------
    # Ledgers — flat list with DR/CR. Order keeps the payload
    # diff-friendly: vendor → expense items → GST → TDS → other adj → round-off.
    # Each entry is dropped if its amount is zero or its ledger is missing.
    #
    # NOTE: Expense items are emitted INSIDE ``<ledgers>`` too — the
    # journal voucher has no separate ``<items>`` block. Each item just
    # becomes another ``<ledger>`` entry with amount + ledger + DR/CR.
    # The original ``<details>`` text is folded into the bill-level
    # ``<notes>`` (no separate per-line narration sent to Tally).
    # ------------------------------------------------------------------
    ledgers_payload = []

    # Vendor itself (the balancing party on a journal voucher).
    if vendor_ledger and _money(analyzed_bill.vendor_amount) > 0:
        ledgers_payload.append({
            "amount": _fmt_money(analyzed_bill.vendor_amount),
            "ledger": vendor_ledger.name or "Unknown Vendor",
            **({"parent": _ledger_parent_name(vendor_ledger) or "Sundry Creditors"}
               if EXPENSE_BILL_EMIT_LEDGER_EXTRAS else {}),
            "debit_or_credit": _dc(analyzed_bill.vendor_debit_or_credit or "credit"),
        })

    # Journal lines — booked against the chart-of-accounts ledger using
    # the line's own stored DR/CR. A row with a real amount but no COA
    # used to drop out of the payload in silence, leaving the voucher
    # short and Tally refusing the import with nothing on screen to say
    # why. The other four feeds refuse to build a partial payload; this
    # one now does too.
    missing_coa = []
    for line in source_lines:
        amt = _money(getattr(line, 'amount', 0))
        if amt == 0:
            continue
        coa = getattr(line, 'chart_of_accounts', None)
        if not coa:
            missing_coa.append(
                getattr(line, 'item_details', None) or str(getattr(line, 'id', 'unknown'))
            )
            continue
        ledgers_payload.append({
            "amount": _fmt_money(amt),
            "ledger": str(coa),
            **({"parent": _ledger_parent_name(coa) or "Indirect Expenses"}
               if EXPENSE_BILL_EMIT_LEDGER_EXTRAS else {}),
            "debit_or_credit": _dc(getattr(line, 'debit_or_credit', 'debit')),
        })

    if missing_coa:
        raise ValueError(
            "Cannot build expense sync payload — the following line(s) "
            "have an amount but no Chart of Accounts ledger picked, which "
            "would leave the Tally voucher unbalanced: "
            + ", ".join(missing_coa)
        )

    # GST lines — multi-rate support. Each ``TallyExpenseGstLine`` row
    # becomes one ``<ledger>`` entry inside ``<ledgers>``. Mixed-rate
    # bills produce multiple entries of the same tax_type (e.g. two
    # CGST entries at 18% and 28%) — Tally TDL iterates and posts each
    # as its own voucher line.
    #
    # NOTE: replaces the old bill-level cgst/sgst/igst single fields.
    # Backfill migration converted existing data; the legacy fields
    # remain on the model for one release as a safety net but are no
    # longer the source of truth.
    for gst_line in analyzed_bill.gst_lines.all():
        amt = _money(gst_line.amount)
        if amt == 0 or not gst_line.ledger:
            continue
        ledgers_payload.append({
            "amount": _fmt_money(amt),
            "ledger": str(gst_line.ledger),
            **({"parent": _ledger_parent_name(gst_line.ledger) or "Duties & Taxes"}
               if EXPENSE_BILL_EMIT_LEDGER_EXTRAS else {}),
            "rate": gst_line.rate or "",
            "debit_or_credit": _dc(gst_line.debit_or_credit),
        })

    # TDS, Other Adjustment, Round Off (single bill-level entries each).
    extras = (
        ("tds", analyzed_bill.tds, analyzed_bill.tds_taxes,
         analyzed_bill.tds_debit_or_credit),
        ("other_adjustment", analyzed_bill.other_adjustment,
         analyzed_bill.other_adjustment_taxes,
         analyzed_bill.other_adjustment_debit_or_credit),
        ("round_off", analyzed_bill.round_off, analyzed_bill.round_off_taxes,
         analyzed_bill.round_off_debit_or_credit),
    )
    _extras_default_parent = {
        "tds": "Current Liabilities",
        "other_adjustment": "Indirect Expenses",
        "round_off": "Indirect Expenses",
    }
    for _tax_type, amount, ledger, dc in extras:
        amt = _money(amount)
        # A TDS amount with no ledger used to drop out of the voucher in
        # silence, leaving the entry short. The setup page saves the
        # mapping; read it before giving up.
        if amt != 0 and not ledger and _tax_type == "tds":
            from ..models import _pick_adjustment_ledger
            ledger = _pick_adjustment_ledger(
                organization, "tds", sales_side=False,
            )
        if amt == 0 or not ledger:
            continue
        ledgers_payload.append({
            "amount": _fmt_money(amt),
            "ledger": str(ledger),
            **({"parent": (
                _ledger_parent_name(ledger)
                or _extras_default_parent.get(_tax_type, "Indirect Expenses")
            )} if EXPENSE_BILL_EMIT_LEDGER_EXTRAS else {}),
            "debit_or_credit": _dc(dc),
        })

    # Balance guard. Tally rejects a voucher whose debits and credits do
    # not match, and a silently-unbalanced payload is very hard to debug
    # from the Tally side (the connector just reports a generic import
    # failure). Fail loudly here instead — the sync endpoint turns this
    # into a user-facing message, and the sync-list view skips the bill
    # rather than shipping a bad payload. The other four feeds have had
    # this; the Journal Entry was the one that did not, so an unbalanced
    # entry went to Tally and failed there.
    _debits = sum(
        _money(e["amount"]) for e in ledgers_payload
        if e.get("debit_or_credit") == "debit"
    )
    _credits = sum(
        _money(e["amount"]) for e in ledgers_payload
        if e.get("debit_or_credit") == "credit"
    )
    if _debits != _credits:
        raise ValueError(
            "Cannot build expense sync payload — the voucher is unbalanced: "
            f"debits ₹{_debits:.2f} vs credits ₹{_credits:.2f} "
            f"(difference ₹{abs(_debits - _credits):.2f}). "
            "Check the Dr/Cr type on the expense, GST and Vendor rows."
        )

    bill_data = {
        # ``id`` is the BillMunshi bill UUID. The Tally TCP / TDL connector
        # echoes it back via the ``tally_status`` callback API so the
        # backend can flag the right bill as posted (``tally_synced=True``)
        # without having to match on bill_no + vendor + date heuristics.
        "id": str(analyzed_bill.selected_bill.id),
        "bill_no": analyzed_bill.bill_no or "",
        "bill_date": bill_date_str,
        "voucher_date": voucher_date_str,
        "voucher_type": "Journal",
        # ``vendor_name`` is the party tag the connector reads
        # (JV.txt:48 -> Set : vPartyName : $vendor_name). The duplicate
        # ``vendor`` tag that used to sit beside it carried the identical
        # value and nothing read it, so it stays dropped.
        "vendor_name": vendor_name,
        # Inline-master extras for the party ledger — see
        # EXPENSE_BILL_EMIT_VENDOR_EXTRAS in vendor_bills.py.
        **({
            "vendor_gst_in": (
                getattr(vendor_ledger, 'gst_in', None) or ""
            ) if vendor_ledger else "",
            "vendor_parent": (
                _ledger_parent_name(vendor_ledger) or "Sundry Creditors"
            ),
        } if EXPENSE_BILL_EMIT_VENDOR_EXTRAS else {}),
        "company": company_name,
        "total_amount": _fmt_money(analyzed_bill.total),
        "notes": notes_message,
        "ledgers": ledgers_payload,
        # NOTE: No ``items`` key — expense item lines are folded into
        # ``ledgers`` above (see comment block). The Tally Journal voucher
        # has only one collection to iterate.
    }

    return {"data": bill_data}


@extend_schema(
    summary="Sync Expense Bill to External System",
    description="Accept expense bill data payload for external system sync",
    responses={
        200: OpenApiResponse(description="Payload accepted successfully"),
        400: OpenApiResponse(description="Invalid payload")
    },
    tags=['Tally TCP']
)
@requires(roles.SYNC_BILLS)
@api_view(['POST'])
@permission_classes([IsAuthenticated, HasOrgPermission])
def expense_bill_sync_external(request, org_id):
    """Accept expense bill payload for external system sync"""
    return sync_journal_bill_external(request, org_id, EXPENSE_FEED)


# One descriptor, built once: what this feed is, for the shared journal
# views in ``journal_common``.
EXPENSE_FEED = JournalFeed(
    kind="expense",
    label="Expense",
    code="EXPENSE",
    bill_model=TallyExpenseBill,
    analysed_model=TallyExpenseAnalyzedBill,
    update_analysed=lambda *a: update_analyzed_expense_bill_data(*a),
    structured_data=lambda *a: get_structured_expense_bill_data(*a),
    party_attr="vendor",
    product_model=TallyExpenseAnalyzedProduct,
    consolidated_model=TallyExpenseConsolidatedProduct,
    gst_line_model=TallyExpenseGstLine,
    fk_name="expense_bill",
    coa_ledger_type="expense_coa",
    gst_direction="input",
    line_side="debit",
    party_side="credit",
    sales_side=False,
    route="journal-entry",
    tds_side="credit",
    has_tcs=True,
    ownership_field="to",
    category_default="General Expenses",
    line_ledger_type="ADHOC",
    has_reverse_charge=True,
    items_key="expense_items",
    party_from_document=True,
    request_serializer=ExpenseBillAnalysisRequestSerializer,
    analysed_serializer=TallyExpenseAnalyzedBillSerializer,
    process_existing=process_existing_expense_analysis_data,
    analyze_with_ai=analyze_expense_bill_with_ai,
    check_duplicate=check_duplicate_tally_expense_bill,
    sync_request_serializer=ExpenseBillSyncRequestSerializer,
    sync_payload=lambda *a: prepare_expense_sync_data(*a),
)
