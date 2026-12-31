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
    """Return the plain-terms receipt-mode category for a picked ledger.

    Receipt vouchers only care about Bank vs Cash at the abstract level
    (the specific ledger is inside ``<ledgers>``). Derived from the
    ledger's parent-group name:
      * parent contains ``bank``          → ``"Bank"``
      * parent contains ``cash``          → ``"Cash"``
      * anything else / no parent / null  → raw parent name, or ``""``
    """
    if ledger is None:
        return ""
    parent = getattr(ledger, 'parent', None)
    if parent is None:
        return ""
    # ``ParentLedger`` stores the group name on its own ``.parent`` attr
    # (yes, awkward naming). Fall back to str() for any other shape.
    parent_name = getattr(parent, 'parent', None) or str(parent)
    lowered = (parent_name or "").lower()
    if 'bank' in lowered:
        return "Bank"
    if 'cash' in lowered:
        return "Cash"
    return parent_name or ""


def _is_blank_receipt_ledger(value):
    return not value or str(value).strip().lower() in _BLANK_LEDGER_SENTINELS


def _resolve_receipt_tax_ledger(entry, tax_type, organization):
    """UUID-first ledger resolve for Receipt vouchers.

    Order:
      1. explicit ``ledger_id`` UUID (FE dropdown value)
      2. ``ledger`` string that parses as an existing UUID
      3. ``ledger`` string treated as a name (case-insensitive sentinel skip)

    Returns None when the slot should be cleared (blank sentinel) or when
    the identifier does not resolve.
    """
    if not isinstance(entry, dict):
        return None
    ledger_id = entry.get("ledger_id")
    if ledger_id:
        try:
            return Ledger.objects.get(id=ledger_id, organization=organization)
        except (Ledger.DoesNotExist, ValueError, DjangoValidationError):
            pass
    raw = entry.get("ledger")
    if _is_blank_receipt_ledger(raw):
        return None
    # Try UUID first if the string parses.
    try:
        return Ledger.objects.get(id=str(raw).strip(), organization=organization)
    except (Ledger.DoesNotExist, ValueError, DjangoValidationError):
        pass
    return find_or_create_receipt_tax_ledger(str(raw).strip(), tax_type, organization)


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
    """Return the AI line items, whichever key the payload carries."""
    if not isinstance(data, dict):
        return []
    for key in ("expenses", "receipts", "items"):
        value = data.get(key)
        if isinstance(value, list) and value:
            return value
    return []


def extract_receipt_bill_number(data):
    """Return the invoice number, tolerating both key spellings."""
    if not isinstance(data, dict):
        return ""
    for key in ("invoiceNumber", "billNumber"):
        value = data.get(key)
        if value:
            return str(value).strip()
    return ""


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

    Checks the ``from`` field: a receipt is issued by the organisation, and
    ``to`` is the customer who paid. Lenient when no issuer info is present.
    """
    from apps.common.services.ownership import validate_bill_ownership_simple
    return validate_bill_ownership_simple(
        json_data, organization, check_field='from', allow_empty=True,
        bill_type='receipt bill',
    )


def process_receipt_analysis_data(bill, json_data, organization):
    """Process AI extracted data and create analyzed receipt bill with automatic customer and tax selection"""
    try:
        # 🛡️ STEP 1: Validate bill ownership
        ownership_valid, ownership_message = validate_receipt_bill_ownership(json_data, organization)
        if not ownership_valid:
            logger.warning(f"⚠️ Receipt bill {bill.id} ownership validation failed: {ownership_message}")
            # Store ownership validation results only if fields exist
            if hasattr(bill.__class__, 'ownership_validation_status'):
                bill.ownership_validation_status = 'failed'
            if hasattr(bill.__class__, 'ownership_validation_message'):
                bill.ownership_validation_message = ownership_message
        else:
            logger.info(f"✅ Receipt bill {bill.id} ownership validation passed: {ownership_message}")
            # Store ownership validation results only if fields exist
            if hasattr(bill.__class__, 'ownership_validation_status'):
                bill.ownership_validation_status = 'passed'
            if hasattr(bill.__class__, 'ownership_validation_message'):
                bill.ownership_validation_message = ownership_message
            
        logger.info(f"Processing receipt analysis data for bill {bill.id} with automation")
            
        # Log the raw JSON data for debugging
        logger.info(f"Raw JSON data from OpenAI: {json.dumps(json_data, indent=2)}")

        # Extract relevant data with robust error handling
        relevant_data = {}

        # Handle different JSON response formats from OpenAI
        if isinstance(json_data, dict):
            if "properties" in json_data:
                # Handle schema format - extract from properties with safe access
                try:
                    # Key names mirror the prompt exactly, so this branch and
                    # the direct branch below store an identically-shaped
                    # ``analysed_data``. Duplicate detection reads
                    # ``invoiceNumber``, and the frontend falls back to it
                    # too — the old ``billNumber`` spelling matched neither.
                    relevant_data = {
                        "invoiceNumber": safe_get_nested(json_data, ["properties", "invoiceNumber", "const"], ""),
                        "dateIssued": safe_get_nested(json_data, ["properties", "dateIssued", "const"], ""),
                        "dueDate": safe_get_nested(json_data, ["properties", "dueDate", "const"], ""),
                        "from": safe_get_nested(json_data, ["properties", "from", "properties"], {}),
                        "to": safe_get_nested(json_data, ["properties", "to", "properties"], {}),
                        "expenses": extract_receipts_from_properties(json_data),
                        "total": safe_get_nested(json_data, ["properties", "total", "const"], 0),
                        "igst": safe_get_nested(json_data, ["properties", "igst", "const"], 0),
                        "cgst": safe_get_nested(json_data, ["properties", "cgst", "const"], 0),
                        "sgst": safe_get_nested(json_data, ["properties", "sgst", "const"], 0),
                        "tds": safe_get_nested(json_data, ["properties", "tds", "const"], 0),
                    }
                except Exception as e:
                    logger.warning(f"Failed to extract from properties format, trying direct access: {e}")
                    relevant_data = json_data
            else:
                # Direct format - use the data as is
                relevant_data = json_data
        else:
            logger.warning(f"Unexpected JSON data type: {type(json_data)}")
            raise Exception("Invalid JSON data format from OpenAI")

        # OCR sanity check — flags leading-digit misses on 7-8 digit
        # amounts (Corrections 14 + 24).
        try:
            from apps.common.services.bill_analysis import check_ocr_totals_sanity
            _sanity = check_ocr_totals_sanity(relevant_data)
            relevant_data['_ocr_sanity'] = _sanity
            if not _sanity.get('ok'):
                logger.warning(
                    "OCR sanity failed for receipt bill %s: %s",
                    bill.id, _sanity.get('message'),
                )
        except Exception as _san_err:
            logger.warning("OCR sanity check errored on bill %s: %s", bill.id, _san_err)

        # Save analyzed data to bill
        bill.analysed_data = relevant_data
        bill.save(update_fields=['analysed_data'])

        # Extract required fields with safe access
        bill_number = extract_receipt_bill_number(relevant_data)
        date_issued = str(relevant_data.get('dateIssued', ''))

        # Handle 'from' field safely with GST number extraction
        from_data = relevant_data.get('from', {})
        if isinstance(from_data, dict):
            company_name = str(from_data.get('name', '')).strip()
            customer_gst_number = str(from_data.get('gst_number', '')).strip()
        else:
            company_name = str(from_data).strip()
            customer_gst_number = ''

        # Parse date with multiple format support
        bill_date = parse_receipt_bill_date(date_issued)
        
        # Parse due date if provided  
        due_date_issued = str(relevant_data.get('dueDate', ''))
        due_date = parse_receipt_bill_date(due_date_issued) if due_date_issued else None

        # Extract financial information with GST details
        igst_val = _to_decimal(relevant_data.get('igst', 0))
        cgst_val = _to_decimal(relevant_data.get('cgst', 0))  
        sgst_val = _to_decimal(relevant_data.get('sgst', 0))
        tds_val = _to_decimal(relevant_data.get('tds', 0))
        total_val = _to_decimal(relevant_data.get('total', 0))

        logger.info(f"Extracted receipt data - Bill: {bill_number}, Customer: {company_name}, GST: {customer_gst_number}, Total: ₹{total_val}, IGST: {igst_val}, CGST: {cgst_val}, SGST: {sgst_val}")
        
        # 🎯 STEP 2: Receipt vouchers leave the Payable/Paid slot BLANK
        # by design (product spec) — the user must manually pick a
        # Bank/Cash ledger. Auto-selecting a customer ledger here would
        # defeat that flow, so we deliberately skip the lookup.
        customer_ledger = None
        logger.info(
            "Receipt voucher: leaving Payable/Paid ledger blank for user "
            "selection (parsed customer: %s)", company_name,
        )

        # Determine GST type with safe conversion and proper decimal rounding
        if igst_val > 0:
            gst_type = TallyReceiptAnalyzedBill.GSTType.IGST
        elif cgst_val > 0 or sgst_val > 0:
            gst_type = TallyReceiptAnalyzedBill.GSTType.CGST_SGST
        else:
            gst_type = TallyReceiptAnalyzedBill.GSTType.UNKNOWN

        # 🎯 STEP 3: Automatic tax ledger finding for bill-level GST values
        logger.info(f"[NEW EXPENSE] Finding bill-level tax ledgers - IGST: {igst_val}, CGST: {cgst_val}, SGST: {sgst_val}")
        
        igst_tax_ledger = find_appropriate_receipt_tax_ledger(organization, float(igst_val), 0, 0, ledger_type='bill') if igst_val > 0 else None
        cgst_tax_ledger = find_appropriate_receipt_tax_ledger(organization, 0, float(cgst_val), 0, ledger_type='bill') if cgst_val > 0 else None
        sgst_tax_ledger = find_appropriate_receipt_tax_ledger(organization, 0, 0, float(sgst_val), ledger_type='bill') if sgst_val > 0 else None

        if igst_tax_ledger:
            logger.info(f"✅ Automatically selected IGST ledger: {igst_tax_ledger.name} (Amount: ₹{igst_val})")
        if cgst_tax_ledger:
            logger.info(f"✅ Automatically selected CGST ledger: {cgst_tax_ledger.name} (Amount: ₹{cgst_val})")
        if sgst_tax_ledger:
            logger.info(f"✅ Automatically selected SGST ledger: {sgst_tax_ledger.name} (Amount: ₹{sgst_val})")

        # 🎯 STEP 4: Find receipt COA ledger for line items
        receipt_coa_ledger = find_appropriate_receipt_tax_ledger(organization, 0, 0, 0, ledger_type='receipt_coa')
        if receipt_coa_ledger:
            logger.info(f"✅ Automatically selected Receipt COA ledger: {receipt_coa_ledger.name}")

        # Create analyzed bill with automatic selections.
        # ``get_or_create`` is idempotent under the double-analysis race
        # (see #4 audit) — if a row already exists we update the header
        # fields with the newer values (last-write-wins).
        with transaction.atomic():
            analyzed_bill, _created = TallyReceiptAnalyzedBill.objects.get_or_create(
                selected_bill=bill,
                defaults={
                    "customer": customer_ledger,
                    "bill_no": bill_number,
                    "bill_date": bill_date,
                    "due_date": due_date,
                    "igst": igst_val,
                    "cgst": cgst_val,
                    "sgst": sgst_val,
                    "tds": tds_val,
                    "total": total_val,
                    "igst_taxes": igst_tax_ledger,
                    "cgst_taxes": cgst_tax_ledger,
                    "sgst_taxes": sgst_tax_ledger,
                    "note": "AI Analyzed Receipt Bill with Automation",
                    "organization": organization,
                    "gst_type": gst_type,
                    "igst_debit_or_credit": "credit",
                    "cgst_debit_or_credit": "credit",
                    "sgst_debit_or_credit": "credit",
                    # Correction 28: tax the customer withheld out of
                    # what they owed us is receivable from the
                    # department — an asset, so a debit. The model
                    # already defaults this way; only this path set it
                    # the other way round.
                    "tds_debit_or_credit": "debit",
                },
            )
            if not _created:
                analyzed_bill.customer = customer_ledger
                analyzed_bill.bill_no = bill_number
                analyzed_bill.bill_date = bill_date
                analyzed_bill.due_date = due_date
                analyzed_bill.igst = igst_val
                analyzed_bill.cgst = cgst_val
                analyzed_bill.sgst = sgst_val
                analyzed_bill.tds = tds_val
                analyzed_bill.total = total_val
                analyzed_bill.igst_taxes = igst_tax_ledger
                analyzed_bill.cgst_taxes = cgst_tax_ledger
                analyzed_bill.sgst_taxes = sgst_tax_ledger
                analyzed_bill.gst_type = gst_type
                analyzed_bill.save()

            logger.info(f"✅ Created TallyReceiptAnalyzedBill with ID: {analyzed_bill.id} (with automatic customer/tax selections)")

            # What this party's receipts post to, if a verified voucher
            # has taught us. The party is ``customer`` — the Bank/Cash
            # ledger lives on ``receipt_mode`` and is never what a
            # default is keyed on. Analysis leaves ``customer`` blank
            # today (the operator picks it), so this recalls nothing
            # until it does not; wired here so the paths cannot drift.
            _party_default = recall_party_default(
                organization=organization,
                party=getattr(analyzed_bill, 'customer', None),
            )

            # Create analyzed products (receipt items) with auto-assigned COA ledger
            product_instances = []
            receipts = extract_receipt_line_items(relevant_data)
            if not receipts:
                logger.warning(
                    "Receipt bill %s: AI returned no line items (analysed_data keys: %s)",
                    bill.id, sorted(relevant_data.keys()) if isinstance(relevant_data, dict) else type(relevant_data),
                )
            if isinstance(receipts, list):
                for receipt in receipts:
                    if isinstance(receipt, dict):
                        # Find specific COA ledger for this receipt category
                        receipt_category = str(receipt.get('category', 'General Receipts'))
                        item_coa_ledger = find_or_create_receipt_chart_of_accounts_ledger(receipt_category, organization)

                        _coa, _ = resolve_line_defaults(
                            mapped=None,
                            party_default=_party_default,
                            rate_based_ledger=item_coa_ledger or receipt_coa_ledger,
                        )

                        product = TallyReceiptAnalyzedProduct(
                            receipt_bill=analyzed_bill,
                            item_details=str(receipt.get('description', '')),
                            chart_of_accounts=_coa,  # Party default, else specific or fallback COA ledger
                            amount=_to_decimal(receipt.get('amount', 0)),
                            debit_or_credit=TallyReceiptAnalyzedProduct.DebitCredit.CREDIT,
                            organization=organization
                        )
                        product_instances.append(product)
                        
                        if item_coa_ledger:
                            logger.info(f"✅ Automatically selected COA ledger for '{receipt_category}': {item_coa_ledger.name}")

            if product_instances:
                TallyReceiptAnalyzedProduct.objects.bulk_create(product_instances)
                logger.info(f"Successfully created {len(product_instances)} receipt products with automatic COA assignments")

                # ✅ CREATE CONSOLIDATED PRODUCTS FOR LAYOUT SWITCHING SUPPORT
                if len(product_instances) > 1:
                    try:
                        total_amount = sum(p.amount for p in product_instances)
                        items_count = len(product_instances)

                        item_details = []
                        for product in product_instances:
                            item_details.append(f'• {product.item_details} (Amount: ₹{product.amount})')

                        consolidated_details = f'Consolidated {items_count} receipt entries:\n' + '\n'.join(item_details)

                        consolidated_product = TallyReceiptConsolidatedProduct.objects.create(
                            receipt_bill=analyzed_bill,
                            organization=organization,
                            item_details=consolidated_details,
                            chart_of_accounts=receipt_coa_ledger,  # Use fallback COA ledger for consolidated
                            amount=total_amount,
                            debit_or_credit=TallyReceiptConsolidatedProduct.DebitCredit.CREDIT,
                            original_entries_count=items_count,
                            consolidation_notes=f'Auto-created with automation for {items_count} receipt entries'
                        )

                        logger.info(f"✅ Created consolidated receipt product for bill {analyzed_bill.id} with {items_count} entries (₹{total_amount})")

                        # The consolidated row is built, but the voucher does NOT
                        # open in consolidated mode. Analysis used to flip the flag
                        # on for any bill with two or more lines, so the operator's
                        # first sight of the voucher was an aggregate and the lines
                        # the bill actually carries were a click away. Off by
                        # default on every voucher now; the toggle still turns it
                        # on, and the row above is what it turns on.
                    except Exception as e:
                        logger.error(f"❌ Error creating consolidated receipt product for bill {analyzed_bill.id}: {str(e)}")
                else:
                    logger.info(f"ℹ️ Skipping consolidated receipt product creation - bill has only {len(product_instances)} item(s)")

            # Update bill status and save ownership validation results
            # A successful analysis clears whatever the last failed one
            # left behind.
            #
            # ``mark_processing_done`` does this for the background task,
            # but the re-analyse endpoint never goes through it: it calls
            # this function directly. So a bill that failed once and was
            # then analysed successfully kept the old message for ever —
            # the record showed "Analysed" with its data all present and
            # an "AI analysis failed" error sitting beside it, and the
            # list drew a red Error badge on a row that was fine.
            bill.status = TallyReceiptBill.BillStatus.ANALYSED
            bill.process = True
            bill.processing_error = ""
            # Update fields list based on what exists in the model
            fields_to_update = ['status', 'process', 'processing_error']
            if hasattr(bill, 'ownership_validation_status'):
                fields_to_update.append('ownership_validation_status')
            if hasattr(bill, 'ownership_validation_message'):
                fields_to_update.append('ownership_validation_message')
            bill.save(update_fields=fields_to_update)

            # Check for duplicates
            duplicate_result = check_duplicate_tally_receipt_bill(bill, organization)
            if duplicate_result:
                is_duplicate, duplicate_bills, similarity_score = duplicate_result
                if is_duplicate:
                    logger.warning(f"⚠️ Potential duplicate receipt bill detected with similarity {similarity_score}")
                    
            logger.info(f"✅ Successfully processed receipt analysis for bill {bill.id} with full automation")

            # Fill the round off right after analysis, the way the vendor
            # and sales vouchers already do. These three only ever computed
            # it on Verify, and Verify would not pass until the voucher
            # balanced — so the operator was asked to fix a difference using
            # a field that stayed blank until they had already fixed it.
            #
            # Fills a gap under ₹1, or the round off the invoice prints; any
            # other mismatch still surfaces.
            set_printed_round_off(
                analyzed_bill, _to_decimal(relevant_data.get('round_off', 0)),
                TallyReceiptAnalyzedBill.DebitCredit.CREDIT,
            )
            try:
                analyzed_bill.compute_round_off(keep_printed=True)
            except Exception as round_off_err:
                logger.warning(
                    "Auto round-off failed for receipt bill %s: %s",
                    analyzed_bill.id, round_off_err,
                )

            return analyzed_bill

    except Exception as e:
        logger.error(f"❌ Error processing receipt analysis data: {str(e)} - Data: {json_data}")
        # The status is deliberately left alone.
        #
        # This block used to assign BillStatus.FAILED, and that member
        # does not exist — DRAFT, ANALYSED, VERIFIED and SYNCED are the
        # only four. On Python 3.11 the enum raises AttributeError('FAILED')
        # right here, so the handler threw before saving anything and the
        # message the operator saw was the bare word "FAILED" instead of
        # whatever actually went wrong. A real advisory-lock failure
        # reached a client that way.
        #
        # Failure is recorded by processing_error / the failed processing
        # stage, which the task layer sets. Sales and vendor already leave
        # the status untouched here; these three now match.
        fields_to_update = []
        
        # Only update ownership validation fields if they exist in the model
        if hasattr(bill, 'ownership_validation_status'):
            bill.ownership_validation_status = 'error'
            fields_to_update.append('ownership_validation_status')
        
        if hasattr(bill, 'ownership_validation_message'):
            bill.ownership_validation_message = f"Processing failed: {str(e)}"
            fields_to_update.append('ownership_validation_message')
        
        if fields_to_update:
            try:
                bill.save(update_fields=fields_to_update)
            except Exception as save_error:
                # Recording the failure must not replace it.
                logger.error(
                    f"Could not record the failure on bill {bill.id}: "
                    f"{type(save_error).__name__}: {save_error}"
                )
        raise Exception(
            f"Error processing receipt analysis data: "
            f"{type(e).__name__}: {e}"
        ) from e


def extract_receipts_from_properties(json_data):
    """Safely extract line items from the schema-shaped ("properties") format.

    The prompt nests them under ``expenses``; ``receipts`` is checked only
    so an older stored payload still parses.
    """
    try:
        receipts_data = safe_get_nested(json_data, ["properties", "expenses", "items"], [])
        if not receipts_data:
            receipts_data = safe_get_nested(json_data, ["properties", "receipts", "items"], [])
        if isinstance(receipts_data, list):
            extracted_receipts = []
            for receipt in receipts_data:
                if isinstance(receipt, dict):
                    extracted_receipt = {
                        "description": safe_get_nested(receipt, ["description", "const"], ""),
                        "category": safe_get_nested(receipt, ["category", "const"], ""),
                        "amount": safe_get_nested(receipt, ["amount", "const"], 0)
                    }
                    extracted_receipts.append(extracted_receipt)
            return extracted_receipts
        return []
    except Exception:
        return []


def find_appropriate_receipt_tax_ledger(organization, igst_val, cgst_val, sgst_val,
                                        ledger_type='bill', rate=None):
    """Delegates to shared find_tally_tax_ledger in helpers."""
    from .helpers import find_tally_tax_ledger
    # A receipt voucher carries output GST.
    return find_tally_tax_ledger(organization, igst_val, cgst_val, sgst_val,
                                 ledger_type=ledger_type, rate=rate,
                                 direction="output")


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
    """Analyze receipt bill using OpenAI"""
    serializer = ReceiptBillAnalysisRequestSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({
            'error': 'Invalid Analysis Request',
            'message': 'The receipt bill analysis request data is invalid. Please ensure the bill_id is provided and valid.',
            'details': serializer.errors,
            'error_code': 'INVALID_ANALYSIS_REQUEST'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    bill_id = serializer.validated_data['bill_id']
    organization = get_organization_from_request(request, org_id)

    try:
        bill = TallyReceiptBill.objects.alive().get(
            id=bill_id,
            organization=organization
        )
    except TallyReceiptBill.DoesNotExist:
        return Response(
            {'error': 'Bill not found'},
            status=status.HTTP_404_NOT_FOUND
        )

    if bill.process:
        return Response({
            'message': 'Receipt Bill Already Analyzed',
            'data': 'This receipt bill has already been processed and analyzed. Use the verification endpoint to modify the analyzed data.',
            'error_code': 'EXPENSE_BILL_ALREADY_PROCESSED'
        }, status=status.HTTP_200_OK)

    try:
        # Check if bill already has analyzed data
        if bill.analysed_data:
            logger.info(f"Using existing analyzed data for receipt bill {bill_id}")
            analyzed_bill = process_existing_receipt_analysis_data(bill, bill.analysed_data, organization)
        else:
            logger.info(f"Running new OpenAI analysis for receipt bill {bill_id}")
            analysis_result = analyze_receipt_bill_with_ai(bill, organization)
            if isinstance(analysis_result, dict) and not analysis_result.get('success'):
                return Response({
                    'error': 'Receipt Bill Analysis Failed',
                    'message': 'The receipt bill analysis could not be completed. This might be due to poor image quality, unsupported file format, or AI service issues.',
                    'details': analysis_result.get('error', 'Unknown error'),
                    'error_code': 'EXPENSE_ANALYSIS_FAILED'
                }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
            analyzed_bill = analysis_result if not isinstance(analysis_result, dict) else analysis_result.get('analyzed_bill')

        # Check for duplicate bills after analysis
        is_duplicate, duplicate_bills, max_similarity = check_duplicate_tally_receipt_bill(bill, organization)
        # Persist duplicate metadata so subsequent list/detail reads
        # surface the warning without re-running the fuzzy check.
        try:
            update_bill_duplicate_metadata(bill, duplicate_bills, max_similarity)
        except Exception as meta_err:
            logger.warning(f"Failed to persist receipt duplicate metadata: {meta_err}")

        response_data = {
            "detail": "Tally receipt bill analyzed successfully",
            "analyzed_bill": TallyReceiptAnalyzedBillSerializer(analyzed_bill).data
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
                    "customer_name": dup['customer_name'],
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

            logger.warning(f"Duplicate Tally receipt bill detected for {bill.bill_munshi_name} - {len(duplicate_bills)} similar bills found")

        return Response(response_data, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Receipt bill analysis failed: {str(e)}")
        return Response({
            'error': 'Receipt Bill Analysis Failed',
            'message': 'The receipt bill analysis could not be completed. This might be due to poor image quality, unsupported file format, or AI service issues.',
            'details': str(e),
            'error_code': 'EXPENSE_ANALYSIS_FAILED'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def process_existing_receipt_analysis_data(bill, existing_data, organization):
    """Process existing analyzed data without calling OpenAI again"""
    try:
        logger.info(f"Processing existing analyzed data for receipt bill {bill.id}")

        # Check if analyzed bill already exists
        try:
            analyzed_bill = TallyReceiptAnalyzedBill.objects.get(selected_bill=bill)
            logger.info(f"Found existing analyzed receipt bill {analyzed_bill.id}")
            return analyzed_bill
        except TallyReceiptAnalyzedBill.DoesNotExist:
            pass

        # Extract required fields with safe access
        bill_number = extract_receipt_bill_number(existing_data)
        date_issued = str(existing_data.get('dateIssued', ''))
        due_date_issued = str(existing_data.get('dueDate', ''))

        # Handle 'from' field safely
        from_data = existing_data.get('from', {})
        if isinstance(from_data, dict):
            company_name = str(from_data.get('name', '')).strip().lower()
        else:
            company_name = str(from_data).strip().lower()

        # Parse date with multiple format support
        bill_date = parse_receipt_bill_date(date_issued)
        # Due date was never carried over on this path, so re-analysing an
        # existing payload silently dropped it. The fresh-analysis path has
        # always set it.
        due_date = parse_receipt_bill_date(due_date_issued) if due_date_issued else None

        # Receipt vouchers: Payable/Paid ledger stays blank so the user
        # picks a Bank/Cash ledger. See notes in ``process_receipt_analysis_data``.
        customer = None

        # Determine GST type with safe conversion and proper decimal rounding
        igst_val = _to_decimal(existing_data.get('igst', 0))
        cgst_val = _to_decimal(existing_data.get('cgst', 0))
        sgst_val = _to_decimal(existing_data.get('sgst', 0))
        tds_val = _to_decimal(existing_data.get('tds', 0))
        total_val = _to_decimal(existing_data.get('total', 0))

        if igst_val > 0:
            gst_type = TallyReceiptAnalyzedBill.GSTType.IGST
        elif cgst_val > 0 or sgst_val > 0:
            gst_type = TallyReceiptAnalyzedBill.GSTType.CGST_SGST
        else:
            gst_type = TallyReceiptAnalyzedBill.GSTType.UNKNOWN

        # 🏛️ FIND APPROPRIATE TAX LEDGERS FOR BILL-LEVEL GST VALUES
        logger.info(f"[EXISTING EXPENSE] Finding bill-level tax ledgers - IGST: {igst_val}, CGST: {cgst_val}, SGST: {sgst_val}")
        
        igst_tax_ledger = None
        cgst_tax_ledger = None
        sgst_tax_ledger = None
        
        if igst_val > 0:
            igst_tax_ledger = find_appropriate_receipt_tax_ledger(organization, float(igst_val), 0, 0, ledger_type='bill')
        
        if cgst_val > 0:
            cgst_tax_ledger = find_appropriate_receipt_tax_ledger(organization, 0, float(cgst_val), 0, ledger_type='bill')
        
        if sgst_val > 0:
            sgst_tax_ledger = find_appropriate_receipt_tax_ledger(organization, 0, 0, float(sgst_val), ledger_type='bill')

        logger.info(f"[EXISTING EXPENSE] Tax ledgers found - IGST: {igst_tax_ledger}, CGST: {cgst_tax_ledger}, SGST: {sgst_tax_ledger}")

        # 🏛️ FIND EXPENSE COA LEDGER FOR LINE ITEMS
        receipt_coa_ledger = find_appropriate_receipt_tax_ledger(organization, 0, 0, 0, ledger_type='receipt_coa')
        logger.info(f"[EXISTING EXPENSE] Receipt COA ledger: {receipt_coa_ledger}")

        # Create analyzed bill without Django validation
        with transaction.atomic():
            analyzed_bill = TallyReceiptAnalyzedBill(
                selected_bill=bill,
                customer=customer,
                bill_no=bill_number,
                bill_date=bill_date,
                due_date=due_date,
                igst=igst_val,
                cgst=cgst_val,
                sgst=sgst_val,
                tds=tds_val,
                total=total_val,
                igst_taxes=igst_tax_ledger,
                cgst_taxes=cgst_tax_ledger,
                sgst_taxes=sgst_tax_ledger,
                note="AI Analyzed Receipt Bill (Existing Data)",
                organization=organization,
                gst_type=gst_type
            )

            # Save without calling clean() to skip validation
            analyzed_bill.save(skip_validation=True)

            # Same recall as the fresh path, same precedence — otherwise
            # a re-analysis of the same document lands on a different
            # ledger from the first analysis.
            _party_default = recall_party_default(
                organization=organization, party=customer,
            )
            _coa, _ = resolve_line_defaults(
                mapped=None,
                party_default=_party_default,
                rate_based_ledger=receipt_coa_ledger,
            )

            # Create analyzed products (receipt items) with auto-assigned COA ledger
            created_products = []
            receipts = extract_receipt_line_items(existing_data)
            if not receipts:
                logger.warning(
                    "Receipt bill %s: stored analysed_data carries no line items (keys: %s)",
                    bill.id, sorted(existing_data.keys()) if isinstance(existing_data, dict) else type(existing_data),
                )

            if isinstance(receipts, list):
                for receipt in receipts:
                    if isinstance(receipt, dict):
                        amount = _to_decimal(receipt.get('amount', 0))

                        product = TallyReceiptAnalyzedProduct(
                            receipt_bill=analyzed_bill,
                            item_details=str(receipt.get('description', '')),
                            chart_of_accounts=_coa,
                            amount=amount,
                            debit_or_credit=TallyReceiptAnalyzedProduct.DebitCredit.CREDIT,
                            organization=organization
                        )
                        created_products.append(product)

            # Bulk create products
            if created_products:
                TallyReceiptAnalyzedProduct.objects.bulk_create(created_products)
                logger.info(f"Successfully created {len(created_products)} receipt products for bill {analyzed_bill.id}")

                # ✅ CREATE CONSOLIDATED PRODUCTS FOR LAYOUT SWITCHING SUPPORT
                if len(created_products) > 1:
                    try:
                        total_amount = sum(p.amount for p in created_products)
                        items_count = len(created_products)

                        item_details = []
                        for product in created_products:
                            item_details.append(f'• {product.item_details} (Amount: ₹{product.amount})')

                        consolidated_details = f'Consolidated {items_count} receipt entries:\n' + '\n'.join(item_details)

                        consolidated_product = TallyReceiptConsolidatedProduct.objects.create(
                            receipt_bill=analyzed_bill,
                            organization=organization,
                            item_details=consolidated_details,
                            chart_of_accounts=receipt_coa_ledger,
                            amount=total_amount,
                            debit_or_credit=TallyReceiptConsolidatedProduct.DebitCredit.CREDIT,
                            original_entries_count=items_count,
                            consolidation_notes=f'Auto-created during existing data processing for {items_count} receipt entries'
                        )

                        logger.info(f"✅ Created consolidated receipt product for bill {analyzed_bill.id} with {items_count} entries (₹{total_amount})")

                        # The consolidated row is built, but the voucher does NOT
                        # open in consolidated mode. Analysis used to flip the flag
                        # on for any bill with two or more lines, so the operator's
                        # first sight of the voucher was an aggregate and the lines
                        # the bill actually carries were a click away. Off by
                        # default on every voucher now; the toggle still turns it
                        # on, and the row above is what it turns on.
                    except Exception as e:
                        logger.error(f"❌ Error creating consolidated receipt product for bill {analyzed_bill.id}: {str(e)}")
                else:
                    logger.info(f"ℹ️ Bill has only {len(created_products)} item - no consolidation needed")

            # Update bill status
            bill.status = TallyReceiptBill.BillStatus.ANALYSED
            bill.process = True
            bill.processing_error = ""
            bill.save(update_fields=['status', 'process', 'processing_error'])

            logger.info(f"Successfully processed existing receipt analysis data for bill {bill.id}")
            # Fill the round off right after analysis, the way the vendor
            # and sales vouchers already do. These three only ever computed
            # it on Verify, and Verify would not pass until the voucher
            # balanced — so the operator was asked to fix a difference using
            # a field that stayed blank until they had already fixed it.
            #
            # Fills a gap under ₹1, or the round off the invoice prints; any
            # other mismatch still surfaces.
            set_printed_round_off(
                analyzed_bill, _to_decimal(existing_data.get('round_off', 0)),
                TallyReceiptAnalyzedBill.DebitCredit.CREDIT,
            )
            try:
                analyzed_bill.compute_round_off(keep_printed=True)
            except Exception as round_off_err:
                logger.warning(
                    "Auto round-off failed for receipt bill %s: %s",
                    analyzed_bill.id, round_off_err,
                )

            return analyzed_bill

    except Exception as e:
        logger.error(f"Error processing existing receipt analysis data: {str(e)}")
        raise Exception(f"Error processing existing receipt analysis data: {str(e)}")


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
    bill_id = request.data.get('bill_id')
    analyzed_bill_id = request.data.get('analyzed_bill')
    analyzed_data = request.data.get('analyzed_data')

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

    if not bill_id or not analyzed_bill_id:
        return Response(
            {
                'error': 'Missing Required Parameters',
                'message': 'Both bill_id and analyzed_bill parameters are required for receipt bill verification. Please provide both values.',
                'error_code': 'REQUIRED_PARAMS_MISSING'
            },
            status=status.HTTP_422_UNPROCESSABLE_ENTITY
        )

    try:
        bill = TallyReceiptBill.objects.alive().get(id=bill_id, organization=organization)
        analyzed_bill = TallyReceiptAnalyzedBill.objects.get(id=analyzed_bill_id, organization=organization)
    except (TallyReceiptBill.DoesNotExist, TallyReceiptAnalyzedBill.DoesNotExist):
        return Response(
            {
                'error': 'Receipt Bill or Analysis Data Not Found',
                'message': f'Receipt bill with ID {bill_id} or its analyzed data not found. Please ensure the receipt bill exists and has been analyzed.',
                'error_code': 'EXPENSE_BILL_OR_ANALYSIS_NOT_FOUND'
            },
            status=status.HTTP_404_NOT_FOUND
        )

    # Allow re-verification of Synced bills only if tally_synced is still False
    allowed_statuses = [TallyReceiptBill.BillStatus.ANALYSED, TallyReceiptBill.BillStatus.VERIFIED]
    if bill.status == TallyReceiptBill.BillStatus.SYNCED and not bill.tally_synced:
        allowed_statuses.append(TallyReceiptBill.BillStatus.SYNCED)

    if bill.status not in allowed_statuses:
        return Response(
            {
                'error': 'Invalid Receipt Bill Status',
                'message': f'Receipt bill must be in "Analysed", "Verified", or "Synced" (not yet posted to Tally) status to perform verification. Current status: {bill.status}',
                'current_status': bill.status,
                'required_status': ['Analysed', 'Verified', 'Synced (not posted)'],
                'error_code': 'INVALID_EXPENSE_BILL_STATUS'
            },
            status=status.HTTP_422_UNPROCESSABLE_ENTITY
        )

    try:
        # Update the analyzed bill with user modifications
        _before_verify = snapshot_bill_fields(analyzed_bill)
        verified_bill = update_analyzed_receipt_bill_data(analyzed_bill, analyzed_data, organization)

        # Recompute round-off after products & tax fields are persisted so the
        # journal entry can balance in Tally.
        try:
            verified_bill.compute_round_off()
        except Exception as round_off_err:
            logger.warning(
                f"Round-off computation failed for receipt bill {verified_bill.id}: {round_off_err}"
            )

        # Update bill status to verified
        bill.status = TallyReceiptBill.BillStatus.VERIFIED
        bill.save(update_fields=['status'])
        # Correction N3: what the operator picked for this party is
        # kept, so the next bill from them can offer it instead of
        # asking again. Best effort by design — see the service.
        remember_party_choices(
            verified_bill, module="tally", bill_type="receipt",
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

        # Return the updated data in the same structured format
        response_data = get_structured_receipt_bill_data(verified_bill, organization)

        return Response({
            "message": "Receipt bill verified successfully",
            "analyzed_data": response_data
        }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Receipt bill verification failed: {str(e)}")
        return Response({
            'error': 'Receipt Bill Verification Failed',
            'message': 'The receipt bill verification process encountered an error. This could be due to invalid data or debit/credit imbalance. Please check your entries and try again.',
            'details': str(e),
            'error_code': 'EXPENSE_VERIFICATION_FAILED'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def update_analyzed_receipt_bill_data(analyzed_bill, analyzed_data, organization):
    """Update analyzed receipt bill with user modifications"""

    if not analyzed_data:
        return analyzed_bill
    
    # Add defensive check to ensure analyzed_bill is the correct type
    from ..models import TallyReceiptAnalyzedBill
    if not isinstance(analyzed_bill, TallyReceiptAnalyzedBill):
        logger.error(f"Expected TallyReceiptAnalyzedBill, got {type(analyzed_bill)}")
        raise ValueError(f"Invalid analyzed_bill type: {type(analyzed_bill)}")

    with transaction.atomic():
        # The party the money arrives from — picked from a dropdown, so
        # ``customer_id`` is authoritative. Not the Bank/Cash ledger: that is
        # ``receipt_mode`` below (Correction 26). Fall back to name-based
        # lookup only if the frontend sends a name instead (legacy shape).
        customer_id = analyzed_data.get('customer_id') or analyzed_data.get('customer')
        if customer_id:
            try:
                analyzed_bill.customer = Ledger.objects.get(
                    id=customer_id, organization=organization,
                )
            except (Ledger.DoesNotExist, ValueError, DjangoValidationError):
                logger.warning(
                    "Receipt verify: submitted customer_id %s not found in org %s",
                    customer_id, organization.id,
                )
        elif analyzed_data.get('name'):
            customer_name = analyzed_data.get('name')
            if customer_name and customer_name != "No Ledger":
                customer = find_or_create_receipt_customer_ledger(customer_name, {}, organization)
                if customer:
                    analyzed_bill.customer = customer

        # Receipt Mode — the Bank/Cash ledger the receipt is actually made
        # through (Correction 26). FE sends the UUID explicitly; it is
        # scoped to TallyConfig.receipt_parents on the frontend dropdown,
        # but any org ledger is accepted here (mirrors the customer_id
        # handling above — trust the FE-picked UUID).
        if 'receipt_mode_id' in analyzed_data:
            receipt_mode_id = analyzed_data.get('receipt_mode_id')
            if receipt_mode_id:
                try:
                    analyzed_bill.receipt_mode = Ledger.objects.get(
                        id=receipt_mode_id, organization=organization,
                    )
                except (Ledger.DoesNotExist, ValueError, DjangoValidationError):
                    logger.warning(
                        "Receipt verify: submitted receipt_mode_id %s not found in org %s",
                        receipt_mode_id, organization.id,
                    )
            else:
                analyzed_bill.receipt_mode = None

        # Update customer debit_or_credit if provided
        if 'customer_debit_or_credit' in analyzed_data:
            analyzed_bill.customer_debit_or_credit = analyzed_data['customer_debit_or_credit']

        # Update customer_amount if provided
        if 'customer_amount' in analyzed_data:
            analyzed_bill.customer_amount = _to_decimal(analyzed_data['customer_amount'])

        # Update bill details - handle flattened structure
        if 'voucher' in analyzed_data:
            analyzed_bill.voucher = analyzed_data['voucher']
        if 'bill_no' in analyzed_data:
            analyzed_bill.bill_no = analyzed_data['bill_no']
        if 'bill_date' in analyzed_data:
            # Parse date string (format: "31-12-2023")
            bill_date = parse_receipt_bill_date(analyzed_data['bill_date'])
            if bill_date:
                analyzed_bill.bill_date = bill_date
        # Correction 2: the date Tally posts the voucher under, saved
        # beside the date printed on the document.
        if 'voucher_date' in analyzed_data:
            voucher_date = parse_receipt_bill_date(analyzed_data['voucher_date'])
            if voucher_date:
                analyzed_bill.voucher_date = voucher_date
        if 'due_date' in analyzed_data:
            # Empty string / null = explicit clear from the FE.
            raw_due = analyzed_data['due_date']
            if raw_due in (None, ''):
                analyzed_bill.due_date = None
            else:
                due_date = parse_receipt_bill_date(raw_due)
                if due_date:
                    analyzed_bill.due_date = due_date
        if 'total' in analyzed_data:
            analyzed_bill.total = _to_decimal(analyzed_data['total'])

        # Line amounts that already hold their GST.
        #
        # Analysis sets this from what the document says; verify has to
        # accept it too, or the operator can see the reading is wrong
        # and has no way to save the correction — which is the same as
        # not having the field. The purchase and sales vouchers have
        # worked this way since migration 0046.
        if 'lines_include_gst' in analyzed_data:
            analyzed_bill.lines_include_gst = bool(
                analyzed_data['lines_include_gst']
            )

        # Update tax information — unified 6-block loop.
        # Each block: (payload key, amount field, FK field, tax_type,
        #              debit/credit field). Zero amount clears the FK so a
        #              re-verify with a cleared row does not keep the stale
        #              ledger + trip the master-sync guard.
        taxes_data = analyzed_data.get('taxes', {})
        if taxes_data:
            _TAX_BLOCKS = (
                ('igst', 'igst', 'igst_taxes', 'IGST', 'igst_debit_or_credit'),
                ('cgst', 'cgst', 'cgst_taxes', 'CGST', 'cgst_debit_or_credit'),
                ('sgst', 'sgst', 'sgst_taxes', 'SGST', 'sgst_debit_or_credit'),
                ('tds', 'tds', 'tds_taxes', 'TDS', 'tds_debit_or_credit'),
                ('other_adjustment', 'other_adjustment', 'other_adjustment_taxes',
                 'OTHER', 'other_adjustment_debit_or_credit'),
                ('round_off', 'round_off', 'round_off_taxes',
                 'ROUND_OFF', 'round_off_debit_or_credit'),
            )
            for key, amount_field, fk_field, tax_type, dc_field in _TAX_BLOCKS:
                block = taxes_data.get(key) or {}
                if not isinstance(block, dict):
                    continue
                if 'amount' in block:
                    setattr(analyzed_bill, amount_field, _to_decimal(block['amount']))
                # Always resolve the ledger — user may pick a new ledger
                # while amount is temporarily 0 during edit.
                if 'ledger' in block or 'ledger_id' in block:
                    ledger = _resolve_receipt_tax_ledger(block, tax_type, organization)
                    if ledger is not None:
                        setattr(analyzed_bill, fk_field, ledger)
                    elif _is_blank_receipt_ledger(block.get('ledger')) and not block.get('ledger_id'):
                        setattr(analyzed_bill, fk_field, None)
                if dc_field in ('igst_debit_or_credit', 'cgst_debit_or_credit',
                                'sgst_debit_or_credit', 'tds_debit_or_credit',
                                'other_adjustment_debit_or_credit',
                                'round_off_debit_or_credit') and 'debit_or_credit' in block:
                    setattr(analyzed_bill, dc_field, block['debit_or_credit'])
                # Final-state rule: null the FK when amount is 0/empty so
                # the sync payload doesn't emit a ghost ledger row.
                final_amt = getattr(analyzed_bill, amount_field, None)
                if not final_amt or final_amt == 0:
                    setattr(analyzed_bill, fk_field, None)

        # ------------------------------------------------------------------
        # Multi-rate GST lines — replaces the single bill-level CGST/SGST/IGST
        # values. The frontend now sends ``analyzed_data.gst_lines`` as an
        # array; we wipe + recreate so the UI is authoritative. Each row
        # becomes a ``<ledger>`` entry in the sync XML.
        #
        # The legacy bill-level cgst/sgst/igst fields ARE still updated
        # below as a rollup sum so the deprecated readers keep working for
        # one release. They'll be dropped in a follow-up migration.
        # ------------------------------------------------------------------
        gst_lines_payload = analyzed_data.get('gst_lines')
        if isinstance(gst_lines_payload, list):
            # Wipe existing rows (the array is the source of truth).
            TallyReceiptGstLine.objects.filter(receipt_bill=analyzed_bill).delete()

            for entry in gst_lines_payload:
                if not isinstance(entry, dict):
                    continue
                amount = _to_decimal(entry.get('amount'))
                tax_type = (entry.get('tax_type') or '').upper().strip()
                if amount <= 0 or tax_type not in ('CGST', 'SGST', 'IGST'):
                    continue
                # Resolve the ledger FK from either an explicit ID or
                # a name (the name path mirrors the existing tax-ledger
                # helpers used above for CGST/SGST/IGST).
                ledger = None
                ledger_id = entry.get('ledger')
                if ledger_id and not isinstance(ledger_id, (dict, list)):
                    # ID-shaped — try a direct lookup first.
                    try:
                        ledger = Ledger.objects.get(
                            id=ledger_id, organization=organization,
                        )
                    except (Ledger.DoesNotExist, ValueError, DjangoValidationError):
                        # Fallback: treat the value as a name.
                        ledger = find_or_create_receipt_tax_ledger(
                            str(ledger_id), tax_type, organization,
                        )
                dc = (entry.get('debit_or_credit') or 'credit').lower().strip()
                if dc not in ('debit', 'credit'):
                    dc = 'credit'

                TallyReceiptGstLine.objects.create(
                    organization=organization,
                    receipt_bill=analyzed_bill,
                    rate=(entry.get('rate') or '').strip(),
                    tax_type=tax_type,
                    amount=amount,
                    ledger=ledger,
                    debit_or_credit=dc,
                )

            # Roll up the gst_lines into the deprecated bill-level
            # cgst/sgst/igst fields so legacy code paths still see a
            # consistent value during the transition window.
            gst_lines_qs = TallyReceiptGstLine.objects.filter(receipt_bill=analyzed_bill)
            sums = {'CGST': Decimal('0'), 'SGST': Decimal('0'), 'IGST': Decimal('0')}
            ledgers_by_type = {'CGST': None, 'SGST': None, 'IGST': None}
            for line in gst_lines_qs:
                sums[line.tax_type] += line.amount or Decimal('0')
                # Stash the *first* ledger per tax_type so legacy single-FK
                # readers get a sensible value (the new XML emitter doesn't
                # use this — it iterates gst_lines directly).
                if not ledgers_by_type[line.tax_type] and line.ledger_id:
                    ledgers_by_type[line.tax_type] = line.ledger
            analyzed_bill.cgst = sums['CGST']
            analyzed_bill.sgst = sums['SGST']
            analyzed_bill.igst = sums['IGST']
            if ledgers_by_type['CGST']:
                analyzed_bill.cgst_taxes = ledgers_by_type['CGST']
            if ledgers_by_type['SGST']:
                analyzed_bill.sgst_taxes = ledgers_by_type['SGST']
            if ledgers_by_type['IGST']:
                analyzed_bill.igst_taxes = ledgers_by_type['IGST']

        # Determine GST type — bill-level first, gst_lines fallback.
        _bill_igst = analyzed_bill.igst or 0
        _bill_cgst = analyzed_bill.cgst or 0
        _bill_sgst = analyzed_bill.sgst or 0
        if _bill_igst > 0:
            analyzed_bill.gst_type = TallyReceiptAnalyzedBill.GSTType.IGST
        elif _bill_cgst > 0 or _bill_sgst > 0:
            analyzed_bill.gst_type = TallyReceiptAnalyzedBill.GSTType.CGST_SGST
        else:
            try:
                _lines = TallyReceiptGstLine.objects.filter(receipt_bill=analyzed_bill)
                _line_igst = sum((ln.amount or Decimal('0')) for ln in _lines if ln.tax_type == 'IGST')
                _line_cgst = sum((ln.amount or Decimal('0')) for ln in _lines if ln.tax_type == 'CGST')
                _line_sgst = sum((ln.amount or Decimal('0')) for ln in _lines if ln.tax_type == 'SGST')
            except Exception:
                _line_igst = _line_cgst = _line_sgst = Decimal('0')
            if _line_igst > 0:
                analyzed_bill.gst_type = TallyReceiptAnalyzedBill.GSTType.IGST
            elif _line_cgst > 0 or _line_sgst > 0:
                analyzed_bill.gst_type = TallyReceiptAnalyzedBill.GSTType.CGST_SGST
            else:
                analyzed_bill.gst_type = TallyReceiptAnalyzedBill.GSTType.UNKNOWN

        # Save the analyzed bill
        analyzed_bill.save(skip_validation=True)

        # Handle consolidation flag first to determine which data to process
        consolidate_flag = analyzed_data.get('consolidate', False)
        if consolidate_flag != getattr(analyzed_bill, 'consolidate', False):
            analyzed_bill.consolidate = consolidate_flag
            analyzed_bill.save()

        # 🔄 CONSOLIDATION LOGIC - Match customer pattern exactly
        if consolidate_flag:
            # CONSOLIDATED MODE: Handle consolidate_prod array
            logger.info("Processing in consolidated products mode")
            consolidate_prod_array = analyzed_data.get('consolidate_prod', [])
            
            if consolidate_prod_array:
                try:
                    # Clear existing consolidated products to prevent duplicates
                    existing_consolidated = TallyReceiptConsolidatedProduct.objects.filter(receipt_bill=analyzed_bill)
                    if existing_consolidated.exists():
                        existing_count = existing_consolidated.count()
                        existing_consolidated.delete()
                        logger.info(f"Deleted {existing_count} existing consolidated products before creating new ones")

                    # Create new consolidated products from payload
                    for idx, consolidated_data in enumerate(consolidate_prod_array):
                        logger.info(f"Creating consolidated receipt product {idx + 1}: {consolidated_data.get('item_details', 'Unnamed')}")
                        
                        # Find chart of accounts ledger — UUID first, name fallback.
                        chart_ledger = None
                        chart_id = consolidated_data.get('chart_of_accounts_id')
                        chart_raw = consolidated_data.get('chart_of_accounts')
                        if chart_id:
                            try:
                                chart_ledger = Ledger.objects.filter(
                                    id=chart_id, organization=organization,
                                ).first()
                            except (ValueError, DjangoValidationError):
                                chart_ledger = None
                        if chart_ledger is None and chart_raw and not _is_blank_receipt_ledger(chart_raw):
                            try:
                                chart_ledger = Ledger.objects.filter(
                                    id=str(chart_raw).strip(), organization=organization,
                                ).first()
                            except (ValueError, DjangoValidationError):
                                chart_ledger = None
                            if chart_ledger is None:
                                chart_ledger = Ledger.objects.filter(
                                    name=str(chart_raw).strip(),
                                    organization=organization,
                                ).first()

                        # Create new consolidated product
                        consolidated_product = TallyReceiptConsolidatedProduct.objects.create(
                            receipt_bill=analyzed_bill,
                            organization=organization,
                            item_details=consolidated_data.get('item_details', 'Consolidated receipt from verification'),
                            amount=_to_decimal(consolidated_data.get('amount', 0)),
                            debit_or_credit=consolidated_data.get('debit_or_credit', 'debit'),
                            chart_of_accounts=chart_ledger,
                            original_entries_count=consolidated_data.get('original_entries_count', 1),
                            consolidation_notes='Created from frontend verification'
                        )
                        logger.info(f"Created consolidated receipt product {consolidated_product.id} with chart of accounts: {chart_ledger.name if chart_ledger else 'None'}")
                        
                    # ✅ CRITICAL: Keep individual products intact for layout switching support
                    # Individual products are NEVER deleted in consolidation mode
                    existing_individual_products = analyzed_bill.products.all()
                    if existing_individual_products.exists():
                        logger.info(f"✅ PRESERVED {existing_individual_products.count()} individual products (layout switching support)")
                        logger.info("✅ Users can switch between individual and consolidated view")
                    else:
                        logger.warning("No individual products found to preserve")
                        
                except Exception as consolidate_error:
                    # The old rows were deleted a few lines up. Swallowing
                    # the failure committed that delete with nothing to
                    # replace it: the operator was told the voucher saved
                    # and reopened it with every line ledger blank. The
                    # whole verify is one transaction, so raising here
                    # rolls the delete back and the save fails visibly.
                    logger.error(f"Error processing consolidate_prod array: {consolidate_error}")
                    raise
                    
            else:
                logger.warning("Consolidate=true but no consolidate_prod array found in payload")
                # Keep individual products intact even if consolidate_prod is missing
                existing_individual_products = analyzed_bill.products.all()
                if existing_individual_products.exists():
                    logger.info(f"✅ PRESERVED {existing_individual_products.count()} individual products (no consolidate_prod in payload)")
                
        else:
            # INDIVIDUAL PRODUCTS MODE: Handle receipt_items array
            logger.info("Processing in individual products mode")
            receipt_items = analyzed_data.get('receipt_items', [])
            
            if receipt_items:
                logger.info(f"Processing {len(receipt_items)} individual receipt items")
                update_analyzed_receipt_products(analyzed_bill, receipt_items, organization)
                
                # Keep any existing consolidated products for layout switching support
                existing_consolidated_products = analyzed_bill.consolidated_products.all()
                if existing_consolidated_products.exists():
                    logger.info(f"✅ PRESERVED {existing_consolidated_products.count()} consolidated products (layout switching support)")
                    # Consolidated products are preserved for layout flexibility

        return analyzed_bill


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
    """Update existing receipt products and create new ones based on item_id"""

    # Validate debit/credit balance before processing - including all components
    total_debit = 0
    total_credit = 0

    # Calculate debit/credit from receipt items
    for item_data in receipt_items:
        amount = float(_to_decimal(item_data.get('amount', 0)))
        debit_or_credit = item_data.get('debit_or_credit', '').lower()

        if debit_or_credit == 'debit':
            total_debit += amount
        elif debit_or_credit == 'credit':
            total_credit += amount

    # Add tax amounts to debit/credit totals
    if analyzed_bill.igst and analyzed_bill.igst > 0:
        if analyzed_bill.igst_debit_or_credit == 'debit':
            total_debit += float(analyzed_bill.igst)
        elif analyzed_bill.igst_debit_or_credit == 'credit':
            total_credit += float(analyzed_bill.igst)

    if analyzed_bill.cgst and analyzed_bill.cgst > 0:
        if analyzed_bill.cgst_debit_or_credit == 'debit':
            total_debit += float(analyzed_bill.cgst)
        elif analyzed_bill.cgst_debit_or_credit == 'credit':
            total_credit += float(analyzed_bill.cgst)

    if analyzed_bill.sgst and analyzed_bill.sgst > 0:
        if analyzed_bill.sgst_debit_or_credit == 'debit':
            total_debit += float(analyzed_bill.sgst)
        elif analyzed_bill.sgst_debit_or_credit == 'credit':
            total_credit += float(analyzed_bill.sgst)

    # Add TDS amounts to debit/credit totals
    if analyzed_bill.tds and analyzed_bill.tds > 0:
        if analyzed_bill.tds_debit_or_credit == 'debit':
            total_debit += float(analyzed_bill.tds)
        elif analyzed_bill.tds_debit_or_credit == 'credit':
            total_credit += float(analyzed_bill.tds)

    # Add customer amount to debit/credit totals
    if analyzed_bill.customer_amount and analyzed_bill.customer_amount > 0:
        if analyzed_bill.customer_debit_or_credit == 'debit':
            total_debit += float(analyzed_bill.customer_amount)
        elif analyzed_bill.customer_debit_or_credit == 'credit':
            total_credit += float(analyzed_bill.customer_amount)

    # Include other_adjustment + round_off (mirror expense fix).
    if analyzed_bill.other_adjustment and analyzed_bill.other_adjustment != 0:
        amt = abs(float(analyzed_bill.other_adjustment))
        if analyzed_bill.other_adjustment_debit_or_credit == 'debit':
            total_debit += amt
        elif analyzed_bill.other_adjustment_debit_or_credit == 'credit':
            total_credit += amt

    if analyzed_bill.round_off and analyzed_bill.round_off != 0:
        amt = abs(float(analyzed_bill.round_off))
        if analyzed_bill.round_off_debit_or_credit == 'debit':
            total_debit += amt
        elif analyzed_bill.round_off_debit_or_credit == 'credit':
            total_credit += amt

    # Check if debit and credit amounts are equal (including all components)
    # (allowing for small rounding differences)
    if abs(total_debit - total_credit) > 0.01:
        raise Exception(
            f"Total Debit and Credit amounts must be equal across all components. "
            f"Total Debit: {total_debit}, Total Credit: {total_credit}, "
            f"Difference: {abs(total_debit - total_credit)}. "
            f"This includes receipt items, taxes (IGST/CGST/SGST/TDS), "
            f"customer amount, other adjustment and round off."
        )

    # Get existing products mapped by their ID
    existing_products = {str(p.id): p for p in analyzed_bill.products.all()}
    updated_product_ids = set()

    for item_data in receipt_items:
        item_id = item_data.get('item_id')  # Check for item_id in payload

        if item_id and str(item_id) in existing_products:
            # Update existing product
            product = existing_products[str(item_id)]
            updated_product_ids.add(str(item_id))
        else:
            # Create new product if item_id is missing or doesn't match existing
            product = TallyReceiptAnalyzedProduct(
                receipt_bill=analyzed_bill,
                organization=organization
            )

        # Update product fields
        if 'item_details' in item_data:
            product.item_details = item_data['item_details']
        if 'amount' in item_data:
            product.amount = _to_decimal(item_data['amount'])
        if 'debit_or_credit' in item_data:
            product.debit_or_credit = item_data['debit_or_credit']

        # Handle chart of accounts ledger — UUID first, name fallback.
        # BE guard is now case-insensitive; a "no coa ledger" round-trip
        # no longer spawns a bogus ledger.
        coa_id = item_data.get('chart_of_accounts_id')
        coa_raw = item_data.get('chart_of_accounts')
        coa_ledger = None
        if coa_id:
            try:
                coa_ledger = Ledger.objects.get(id=coa_id, organization=organization)
            except (Ledger.DoesNotExist, ValueError, DjangoValidationError):
                coa_ledger = None
        if coa_ledger is None and coa_raw and not _is_blank_receipt_ledger(coa_raw):
            try:
                coa_ledger = Ledger.objects.get(id=str(coa_raw).strip(), organization=organization)
            except (Ledger.DoesNotExist, ValueError, DjangoValidationError):
                coa_ledger = find_or_create_receipt_tax_ledger(
                    # A receipt line is income: its dropdown is scoped by
                    # ``sales_coa_parents``, not the purchase group 'COA'
                    # resolves to.
                    str(coa_raw).strip(), 'SALES', organization,
                )
        if coa_ledger is not None:
            product.chart_of_accounts = coa_ledger
        elif coa_id is None and _is_blank_receipt_ledger(coa_raw):
            product.chart_of_accounts = None

        product.save()

    # Delete removed products in BOTH modes. Previously gated on
    # `consolidate=False` so a user in consolidate mode could remove rows
    # from the individual list but the DB kept them — reload showed stale
    # rows. Consolidate view now derives from `consolidated_products`, not
    # the individual list, so pruning here is safe.
    # Safety: in consolidate mode the FE may hold aggregated rows in
    # `receipt_items` state; saving in that state used to wipe every
    # real individual product because none of the fake-ids matched.
    is_consolidate_view_only = (
        getattr(analyzed_bill, 'consolidate', False)
        and existing_products
        and not (updated_product_ids & set(existing_products.keys()))
    )
    if is_consolidate_view_only:
        logger.info(
            "Skipping individual-product delete on receipt bill %s — payload "
            "appears to be from the consolidated view (no incoming id matches).",
            analyzed_bill.id,
        )
        products_to_delete = []
    else:
        products_to_delete = [
            product for existing_id, product in existing_products.items()
            if existing_id not in updated_product_ids
        ]
    deletion_count = len(products_to_delete)
    if products_to_delete:
        for product in products_to_delete:
            logger.info(f"Deleting receipt product {product.id}: {product.item_details or 'Unknown'}")
            product.delete()
        # A line change invalidates the consolidated aggregation — wipe it
        # so the next reload does not surface stale consolidated rows.
        stale_consolidated = TallyReceiptConsolidatedProduct.objects.filter(
            receipt_bill=analyzed_bill,
        )
        if stale_consolidated.exists():
            stale_count = stale_consolidated.count()
            stale_consolidated.delete()
            logger.info(
                f"Wiped {stale_count} stale consolidated rows after line change"
            )
    
    logger.info(
        f"Receipt product update summary: {len(updated_product_ids)} updated, "
        f"{len(receipt_items or []) - len(updated_product_ids)} created, "
        f"{deletion_count} deleted (consolidate mode: {getattr(analyzed_bill, 'consolidate', False)})"
    )

    _learn_party_default(analyzed_bill, organization)


def _learn_party_default(analyzed_bill, organization):
    """Remember which ledger this party's receipts post to.

    Keyed on ``customer``, the party the money came from — never
    ``receipt_mode``, which is the Bank/Cash ledger and would pollute
    every receipt banked there. Only an unambiguous voucher teaches, and
    only the ledger half: a receipt has no inventory, so a stock item a
    sale taught for the same party is left alone. See
    ``apps/common/services/party_defaults.py``.
    """
    try:
        customer = getattr(analyzed_bill, "customer", None)
        if customer is None:
            return
        remember_party_ledger_only(
            organization=organization, party=customer,
            products=list(analyzed_bill.products.all()),
        )
    except Exception as exc:
        logger.warning("Party-default learning skipped (%s)", exc)


def get_structured_receipt_bill_data(analyzed_bill, organization):
    """Get structured receipt bill data in the same format as detail view.

    The FE detail page reads *flat* keys (``bill_no``, ``bill_date``,
    ``total_amount``, ...) so the same fields are mirrored at the top
    level in addition to the legacy nested ``bill_details`` block. A
    reload that dropped these keys would leave the UI blank.
    """
    customer_ledger = analyzed_bill.customer
    receipt_mode_ledger = analyzed_bill.receipt_mode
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

    def _tax_block(amount, ledger_fk, dc):
        return {
            "amount": float(amount or 0),
            "ledger": str(ledger_fk) if ledger_fk else "",
            "ledger_id": str(ledger_fk.id) if ledger_fk else None,
            "debit_or_credit": dc or "debit",
        }

    consolidated_prod = [
        {
            "id": str(cp.id),
            "item_details": cp.item_details,
            "chart_of_accounts": str(cp.chart_of_accounts.name) if cp.chart_of_accounts else "",
            "chart_of_accounts_id": str(cp.chart_of_accounts_id) if cp.chart_of_accounts_id else None,
            "amount": float(cp.amount or 0),
            "debit_or_credit": cp.debit_or_credit or "debit",
        }
        for cp in analyzed_bill.consolidated_products.all()
    ]

    return {
        # Flat mirror keys the FE detail hydration reads.
        "bill_no": analyzed_bill.bill_no or "",
        "bill_date": bill_date_str,
        "voucher_date": voucher_date_str,
        "due_date": due_date_str,
        "total_amount": float(analyzed_bill.total or 0),
        "note": analyzed_bill.note or "",
        "consolidate": bool(getattr(analyzed_bill, "consolidate", False)),

        "customer": {
            "id": str(customer_ledger.id) if customer_ledger else None,
            "master_id": customer_ledger.master_id if customer_ledger and customer_ledger.master_id else "",
            "name": customer_ledger.name if customer_ledger and customer_ledger.name else "",
            "customer_name": customer_ledger.name if customer_ledger and customer_ledger.name else "",
            "gst_in": customer_ledger.gst_in if customer_ledger and customer_ledger.gst_in else "",
            "company": customer_ledger.company if customer_ledger and customer_ledger.company else "",
        },
        # Bank/Cash ledger the receipt is made through (Correction 26).
        # Emitted as the Bank/Cash posting in the sync XML.
        "receipt_mode": {
            "id": str(receipt_mode_ledger.id) if receipt_mode_ledger else None,
            "name": receipt_mode_ledger.name if receipt_mode_ledger and receipt_mode_ledger.name else "",
        },
        "bill_details": {
            "voucher": analyzed_bill.voucher or "",
            "bill_number": analyzed_bill.bill_no,
            "date": bill_date_str,
            "due_date": due_date_str,
            "total_amount": float(analyzed_bill.total or 0),
            "company_id": team_slug,
        },
        "taxes": {
            "igst": _tax_block(analyzed_bill.igst, analyzed_bill.igst_taxes, analyzed_bill.igst_debit_or_credit),
            "cgst": _tax_block(analyzed_bill.cgst, analyzed_bill.cgst_taxes, analyzed_bill.cgst_debit_or_credit),
            "sgst": _tax_block(analyzed_bill.sgst, analyzed_bill.sgst_taxes, analyzed_bill.sgst_debit_or_credit),
            "tds": _tax_block(analyzed_bill.tds, analyzed_bill.tds_taxes, analyzed_bill.tds_debit_or_credit),
            "other_adjustment": _tax_block(
                analyzed_bill.other_adjustment,
                analyzed_bill.other_adjustment_taxes,
                analyzed_bill.other_adjustment_debit_or_credit,
            ),
            "round_off": _tax_block(
                analyzed_bill.round_off,
                analyzed_bill.round_off_taxes,
                analyzed_bill.round_off_debit_or_credit,
            ),
        },
        "receipt_items": [
            {
                "id": str(item.id),
                "item_details": item.item_details,
                "chart_of_accounts": str(item.chart_of_accounts.name) if item.chart_of_accounts else "",
                "chart_of_accounts_id": str(item.chart_of_accounts_id) if item.chart_of_accounts_id else None,
                "amount": float(item.amount or 0),
                "debit_or_credit": item.debit_or_credit,
            }
            for item in analyzed_bill_products
        ],
        "consolidate_prod": consolidated_prod,
        # Multi-rate GST lines — new source of truth. The `taxes` block
        # above keeps the legacy single-value readers working.
        "gst_lines": [
            {
                "id": str(line.id),
                "rate": line.rate or "",
                "tax_type": line.tax_type,
                "amount": float(line.amount or 0),
                "ledger_id": str(line.ledger_id) if line.ledger_id else None,
                "ledger": str(line.ledger_id) if line.ledger_id else None,
                "ledger_name": line.ledger.name if line.ledger else "",
                "debit_or_credit": line.debit_or_credit or "debit",
            }
            for line in analyzed_bill.gst_lines.all()
        ],
    }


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
    """Sync verified receipt bill with Tally"""
    serializer = ReceiptBillSyncRequestSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({
            'error': 'Invalid Sync Request',
            'message': 'The receipt bill sync request data is invalid. Please ensure the bill_id is provided and valid.',
            'details': serializer.errors,
            'error_code': 'INVALID_EXPENSE_SYNC_REQUEST'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    bill_id = serializer.validated_data['bill_id']
    organization = get_organization_from_request(request, org_id)

    try:
        bill = TallyReceiptBill.objects.alive().get(id=bill_id, organization=organization)

        blocked = approval_service.gate_sync(bill, organization)
        if blocked:
            message, code = blocked
            return Response({
                'error': 'Approval Required',
                'message': message,
                'error_code': code,
            }, status=status.HTTP_409_CONFLICT)
        analyzed_bill = TallyReceiptAnalyzedBill.objects.get(selected_bill=bill)
    except (TallyReceiptBill.DoesNotExist, TallyReceiptAnalyzedBill.DoesNotExist):
        return Response({
            'error': 'Receipt Bill or Analysis Data Not Found',
            'message': f'Receipt bill with ID {bill_id} or its analyzed data not found. Please ensure the receipt bill exists and has been analyzed.',
            'error_code': 'EXPENSE_BILL_OR_ANALYSIS_NOT_FOUND'
        }, status=status.HTTP_404_NOT_FOUND)

    if bill.status != TallyReceiptBill.BillStatus.VERIFIED:
        return Response({
            'error': 'Receipt Bill Not Ready for Sync',
            'message': f'Receipt bill must be in "Verified" status to sync with Tally. Current status: {bill.status}. Please verify the receipt bill first.',
            'current_status': bill.status,
            'required_status': 'Verified',
            'error_code': 'EXPENSE_BILL_NOT_VERIFIED'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # Receipt voucher needs a Customer ledger picked before it can be synced.
    if analyzed_bill.customer is None:
        return Response({
            'error': 'Customer Not Selected',
            'message': 'This receipt has no Customer ledger picked. Select one before syncing to Tally.',
            'error_code': 'CUSTOMER_MISSING',
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # Receipt Mode (the actual Bank/Cash ledger) is required too — the
    # sync XML posts its Bank/Cash entry using this ledger (Correction 26).
    if analyzed_bill.receipt_mode is None:
        return Response({
            'error': 'Receipt Mode Not Selected',
            'message': 'This receipt has no Receipt Mode (Bank/Cash) ledger picked. Select one before syncing to Tally.',
            'error_code': 'RECEIPT_MODE_MISSING',
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # Master-sync check is advisory (see customer_bills.py note).
    from .bill_sync_guard import find_pending_masters
    pending_masters = find_pending_masters(analyzed_bill)

    # Pre-flight the feed's own builder before anything is marked Synced.
    #
    # Two builders exist per voucher type and they do not validate the
    # same things: this endpoint uses ``get_structured_receipt_bill_data`` while the
    # ``sync_bills`` feed Tally actually collects uses ``prepare_receipt_sync_data``,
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
        prepare_receipt_sync_data(analyzed_bill, organization)
    except ValueError as ve:
        return Response({
            'error': 'Voucher Cannot Be Posted',
            'message': str(ve),
            'error_code': 'SYNC_PAYLOAD_INVALID',
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    try:
        sync_data = get_structured_receipt_bill_data(analyzed_bill, organization)

        # Reset sync flags on every fresh attempt so the Tally Sync Status
        # modal doesn't show a stale error from the previous try.
        bill.status = TallyReceiptBill.BillStatus.SYNCED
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
            sync_response = receipt_bill_sync_external_handler(sync_data, org_id, organization)
            return Response({
                "message": (
                    "Receipt bill queued for Tally sync"
                    if tally_state == "pending_tally"
                    else "Receipt bill synced to Tally"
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
            logger.warning(f"External receipt sync failed but bill status updated: {str(sync_error)}")
            return Response({
                "message": "Receipt bill queued for Tally sync (external handler failed)",
                "bill_id": str(bill_id),
                "status": "Synced",
                "tally_sync_status": tally_state,
                "pending_masters": pending_masters,
                "pending_masters_count": len(pending_masters),
                "sync_data": sync_data,
                "external_sync_error": str(sync_error)
            }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"Receipt bill sync failed: {str(e)}")
        return Response({
            'error': 'Receipt Bill Sync Failed',
            'message': 'The receipt bill sync process encountered an error. This could be due to Tally system connectivity issues or invalid receipt data. Please verify your data and try again.',
            'details': str(e),
            'error_code': 'EXPENSE_SYNC_FAILED'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def receipt_bill_sync_external_handler(sync_data, org_id, organization):
    """Handle external sync with the provided payload"""
    try:
        # Log the sync attempt
        logger.info(f"External receipt sync handler called for organization {organization.id}")
        logger.info(f"Receipt sync data: {json.dumps(sync_data, indent=2)}")

        # Here you can add any external API calls or processing
        # For now, we'll just return a success response
        return {
            "status": "success",
            "message": "Receipt payload received and processed",
            "data": sync_data
        }

    except Exception as e:
        logger.error(f"External receipt sync handler failed: {str(e)}")
        raise Exception(f"External receipt sync failed: {str(e)}")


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
    """Get all synced receipt bills with their products"""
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
    analyzed_bills = TallyReceiptAnalyzedBill.objects.filter(
        organization=organization,
        selected_bill__status=TallyReceiptBill.BillStatus.SYNCED,
        selected_bill__tally_synced=False,
        # Never hand a trashed bill to the Tally TCP bridge.
        selected_bill__is_deleted=False,
    ).select_related(
        'selected_bill', 'customer', 'receipt_mode', 'igst_taxes', 'cgst_taxes', 'sgst_taxes'
    ).prefetch_related(
        'products__chart_of_accounts',
        'consolidated_products__chart_of_accounts',
        'gst_lines__ledger',
    ).order_by('-created_at')[:SYNC_FEED_MAX_BILLS]

    bills_data = []
    skipped = []
    for analyzed_bill in analyzed_bills:
        try:
            sync_data = prepare_receipt_sync_data(analyzed_bill, organization)
        except ValueError as ve:
            # Bill has a missing-COA balancing issue. Skip it — the FE
            # detail page for that bill will surface the same error on
            # its manual sync attempt.
            skipped.append({"bill_no": analyzed_bill.bill_no, "reason": str(ve)})
            logger.warning(
                "Skipping receipt bill %s from sync-list: %s",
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
        logger.info("Receipt sync-list skipped %d bill(s): %s", len(skipped), skipped)

    # Tally TCP/TDL consumes XML natively (see customer_bills.py for the
    # reasoning). Receipt voucher payload has the SAME shape as journal
    # voucher — only ``voucher_type`` value differs ("Receipt" instead
    # of "Journal"), so the downstream TCP just needs a Receipt-voucher
    # handler routing the same ``<ledgers>`` collection.
    xml_payload = _sync_data_to_xml(bills_data)
    return HttpResponse(xml_payload, content_type='application/xml; charset=utf-8')




def prepare_receipt_sync_data(analyzed_bill, organization):
    """Build the sync payload for Tally TCP (Receipt voucher).

    Top-level shape (mirrors journal voucher — only ``voucher_type`` value differs):
        {
          "bill_no": str, "bill_date": "DD-MM-YYYY",
          "voucher_type": "Receipt",
          "customer": "", "company": str,
          "total_amount": "54500.00",
          "notes": str,
          "ledgers": [
            # Every posting that hits a Tally ledger, flat list.
            # Each entry: amount, ledger (name), parent, debit_or_credit.
            # GST entries additionally carry "rate" for cross-check.
            #
            # Expense + GST are DEBITED, the Bank/Cash ledger is CREDITED
            # (money leaves the account). Debits and credits must match —
            # 50000 + 4500 = 54500. Every value below comes from what the
            # verify screen stored on the bill; none of it is hardcoded.
            {"amount": "50000.00", "ledger": "Office Rent",
             "parent": "Indirect Expenses", "debit_or_credit": "debit"},
            {"amount": "4500.00", "ledger": "CGST (ITC) @ 9%", "rate": "18%",
             "parent": "Duties & Taxes", "debit_or_credit": "debit"},
            {"amount": "54500.00", "ledger": "HDFC Bank",
             "parent": "Bank Accounts", "debit_or_credit": "credit"},
            ...
          ]
        }

    Client Correction 26: the picked "Customer" ledger is identification
    only and its name/GST is deliberately NOT sent — ``<customer>`` is
    always an empty string.

    DR/CR is taken from what the verify screen stored, never hardcoded:

    * Receipt Mode row (the Bank/Cash account, for ``analyzed_bill.total``)
      uses ``customer_debit_or_credit`` — the "Amount Paid" row's type,
      which defaults to CREDIT (money leaves the bank).
    * Expense lines use each line's own ``debit_or_credit`` (default DEBIT).
    * GST lines and the TDS / other-adjustment / round-off extras use
      their own stored values.

    The resulting payload is checked for DR/CR balance before it is
    returned; an unbalanced voucher raises ``ValueError`` rather than
    shipping a payload Tally will reject.

    Zero-amount entries are dropped. ``round_off`` may be negative.
    """
    receipt_mode_ledger = analyzed_bill.receipt_mode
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

    # Base URL is configurable so staging/self-hosted deployments
    # don't leak the production domain into Tally narration.
    _base = getattr(settings, "SITE_URL", "https://billmunshi.com").rstrip("/")
    # Must match the frontend route (App.jsx: "tally/receipt-voucher/:id").
    # This was "/tally/receipt-bill/", which 404'd for anyone clicking the
    # permalink out of a Tally narration.
    bill_url = f"{_base}/tally/receipt-voucher/{analyzed_bill.selected_bill.id}"
    notes_message = f"Receipt voucher entered via BillMunshi {bill_url}"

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
    # Source lines for the receipt entries. Pulls from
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
                f"Error reading consolidated receipt products for bill "
                f"{analyzed_bill.bill_no}: {exc}"
            )
            use_consolidated = False

    if not use_consolidated:
        source_lines = list(analyzed_bill.products.all())

    logger.info(
        "prepare_receipt_sync_data: bill=%s, lines=%d, source=%s",
        analyzed_bill.bill_no, len(source_lines),
        'consolidated' if use_consolidated else 'individual',
    )

    # ------------------------------------------------------------------
    # Ledgers — flat list with DR/CR. Order keeps the payload
    # diff-friendly: customer → receipt items → GST → TDS → other adj → round-off.
    # Each entry is dropped if its amount is zero or its ledger is missing.
    #
    # NOTE: Receipt items are emitted INSIDE ``<ledgers>`` too — the
    # journal voucher has no separate ``<items>`` block. Each item just
    # becomes another ``<ledger>`` entry with amount + ledger + DR/CR.
    # The original ``<details>`` text is folded into the bill-level
    # ``<notes>`` (no separate per-line narration sent to Tally).
    # ------------------------------------------------------------------
    ledgers_payload = []

    # Receipt Mode — the Bank/Cash ledger the receipt is made through,
    # posted for ``analyzed_bill.total``.
    #
    # DR/CR comes from ``customer_debit_or_credit`` (the "Amount Paid" row's
    # type on the verify screen, defaulting to CREDIT) — NOT hardcoded.
    # An earlier revision pinned this row to "debit" and every expense
    # line to "credit", which inverted the whole voucher AND left it
    # unbalanced whenever GST was present: GST rows kept their own stored
    # DR/CR ("debit"), so a ₹45,000 expense + ₹8,100 IGST voucher emitted
    # ₹61,100 of debits against ₹45,000 of credits and Tally refused it.
    # The screen already stores the correct, balanced sides — use them.
    # What the Bank/Cash ledger actually moves, once TDS is taken off.
    #
    # This line used to post ``analyzed_bill.total``. That is the invoice
    # figure, and it is only what the bank moves when no tax is withheld
    # at source. Deduct 900 of TDS from a 53,100 receipt and the bank
    # receives 52,200 — the 900 goes to the TDS ledger instead — so
    # posting the full total put that 900 on the voucher twice and Tally
    # refused the whole thing as unbalanced.
    #
    # It stayed invisible because the TDS row had been removed from these
    # two screens, so no voucher reaching here ever carried a TDS figure.
    # Restoring the row exposed it on the first bill that did.
    #
    # TDS on the same side as this line is money that never moved through
    # the bank, so it comes off; on the opposite side it is money the bank
    # moved on top, so it goes on. With no TDS the answer is the total,
    # unchanged — which is every voucher posted before today.
    #
    # The payload's shape does not change: same tag, same position, same
    # formatting. Only the figure is right now.
    _tds = _money(analyzed_bill.tds)
    _settled = _money(analyzed_bill.total)
    if _tds:
        _settled += (
            -_tds if _dc(analyzed_bill.tds_debit_or_credit) == _dc(analyzed_bill.customer_debit_or_credit)
            else _tds
        )

    if receipt_mode_ledger and _settled > 0:
        # Parent-group default varies with the receipt mode category so a
        # newly-created ledger lands in the right Tally group.
        _pm_parent = _ledger_parent_name(receipt_mode_ledger)
        if not _pm_parent:
            _pm_parent = (
                "Cash-in-Hand"
                if _classify_receipt_mode(receipt_mode_ledger) == "Cash"
                else "Bank Accounts"
            )
        ledgers_payload.append({
            "amount": _fmt_money(_settled),
            "ledger": receipt_mode_ledger.name or "Unknown Receipt Mode",
            **({"parent": _pm_parent} if RECEIPT_EMIT_LEDGER_EXTRAS else {}),
            "debit_or_credit": _dc(analyzed_bill.customer_debit_or_credit),
        })

    # Receipt item lines — booked against the chart-of-accounts ledger
    # using the line's own stored DR/CR (the "Type" column on the verify
    # screen; expenses default to DEBIT). A row with a real amount but no
    # COA would silently disappear from the voucher and leave DR/CR out
    # of balance in Tally, so refuse to build a partial payload — the
    # caller must fix the missing COA before sync.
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
               if RECEIPT_EMIT_LEDGER_EXTRAS else {}),
            "debit_or_credit": _dc(getattr(line, 'debit_or_credit', 'debit')),
        })
    if missing_coa:
        raise ValueError(
            "Cannot build receipt sync payload — the following line(s) "
            "have an amount but no Chart of Accounts ledger picked, which "
            "would leave the Tally voucher unbalanced: "
            + ", ".join(missing_coa)
        )

    # GST lines — multi-rate support. Each ``TallyReceiptGstLine`` row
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
               if RECEIPT_EMIT_LEDGER_EXTRAS else {}),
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
                organization, "tds", sales_side=True,
            )
        if amt == 0 or not ledger:
            continue
        ledgers_payload.append({
            "amount": _fmt_money(amt),
            "ledger": str(ledger),
            **({"parent": (
                _ledger_parent_name(ledger)
                or _extras_default_parent.get(_tax_type, "Indirect Expenses")
            )} if RECEIPT_EMIT_LEDGER_EXTRAS else {}),
            "debit_or_credit": _dc(dc),
        })

    # ------------------------------------------------------------------
    # Balance guard. Tally rejects a voucher whose debits and credits do
    # not match, and a silently-unbalanced payload is very hard to debug
    # from the Tally side (the connector just reports a generic import
    # failure). Fail loudly here instead — the caller turns this into a
    # user-facing "fix the voucher before syncing" message, and the
    # sync-list view skips the bill rather than shipping a bad payload.
    # ------------------------------------------------------------------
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
            "Cannot build receipt sync payload — the voucher is unbalanced: "
            f"debits ₹{_debits:.2f} vs credits ₹{_credits:.2f} "
            f"(difference ₹{abs(_debits - _credits):.2f}). "
            "Check the Dr/Cr type on the expense, GST and Amount Paid rows."
        )

    bill_data = {
        # ``id`` is the BillMunshi bill UUID. The Tally TCP / TDL connector
        # echoes it back via the ``tally_status`` callback API so the
        # backend can flag the right bill as posted (``tally_synced=True``)
        # without having to match on bill_no + customer + date heuristics.
        "id": str(analyzed_bill.selected_bill.id),
        "bill_no": analyzed_bill.bill_no or "",
        "bill_date": bill_date_str,
        "voucher_date": voucher_date_str,
        "voucher_type": "Receipt",
        # Client Correction 26: never leak the picked customer's name/GST
        # into the sync XML — the tag is always emitted empty.
        "customer": "",
        # Top-level Receipt Mode — the CATEGORY of the receipt, in
        # plain terms: "Bank" or "Cash". Derived from the picked
        # ledger's parent group (e.g. "Bank Accounts" -> "Bank",
        # "Cash-in-Hand" -> "Cash"). The specific ledger name (HDFC
        # Bank, ICICI Bank, Petty Cash …) stays inside ``ledgers`` on
        # the DEBIT row so Tally still knows which account to post to.
        "receipt_mode": _classify_receipt_mode(receipt_mode_ledger),
        "company": company_name,
        "total_amount": _fmt_money(analyzed_bill.total),
        "notes": notes_message,
        "ledgers": ledgers_payload,
        # NOTE: No ``items`` key — receipt item lines are folded into
        # ``ledgers`` above (see comment block). The Tally Journal voucher
        # has only one collection to iterate.
    }

    return {"data": bill_data}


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
                'message': 'No payload data provided for external receipt sync. Please provide the receipt bill data to be processed.',
                'error_code': 'NO_EXPENSE_PAYLOAD_PROVIDED'
            },
            status=status.HTTP_422_UNPROCESSABLE_ENTITY
        )

    try:
        # Log the received payload
        logger.info(f"External receipt sync received payload for organization {organization.id}")
        logger.info(f"Receipt Payload: {json.dumps(payload, indent=2)}")

        # Here you can process the payload as needed
        # For now, we'll just acknowledge receipt

        return Response({
            'message': 'Receipt payload received and processed successfully',
            'organization_id': str(organization.id),
            'payload_received': True,
            'timestamp': datetime.now().isoformat()
        }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"External receipt sync failed: {str(e)}")
        return Response({
            'error': 'External Receipt Sync Processing Failed',
            'message': 'There was an error processing the external receipt sync payload. This could be due to invalid data format or system issues.',
            'details': str(e),
            'error_code': 'EXTERNAL_EXPENSE_SYNC_FAILED'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
