"""What the expense, payment and receipt feeds share.

These three post journal-shaped vouchers: a party on one side, ledger
lines on the other, and no stock. They were three copies of one module.
A fix applied to one and missed on the others is how a journal line
ledger ended up in the purchase group and how a TDS line vanished from a
receipt — both found in the same week.

``invoice_common`` does the same job for the purchase and sales feeds;
this follows its shape, including the feed descriptor each view module
builds once at import time.
"""

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from apps.common.models import BillActivity
from apps.common.services.activity import (
    BILL_FIELD_LABELS, diff_fields, record_activity, snapshot_bill_fields,
)
from apps.common.services.suggestions import remember_party_choices
from apps.common.utils import get_organization_from_request, safe_get_nested

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class JournalFeed:
    """Everything the three journal-shaped feeds disagree on.

    One object rather than a dozen keyword arguments, for the same
    reason ``InvoiceFeed`` is one: a long call list lets a caller pass
    the receipt model with the payment update function and get a silent
    mis-save.
    """

    #: ``expense`` / ``payment`` / ``receipt`` — used for log lines and
    #: for the ``bill_type`` the party-defaults service is keyed on.
    kind: str
    #: ``Expense`` / ``Payment`` / ``Receipt`` — the word in a message
    #: the operator reads.
    label: str
    #: ``EXPENSE`` / ``PAYMENT`` / ``RECEIPT`` — the error-code prefix.
    #: These codes are read by the frontend, so they are a contract.
    code: str

    bill_model: Any
    analysed_model: Any

    #: Writes the operator's corrections onto the analysed bill.
    update_analysed: Callable
    #: Builds the response body the detail page reloads from.
    structured_data: Callable

    #: ``vendor`` or ``customer`` — the attribute the party hangs off,
    #: and the key it is published under.
    party_attr: str = "vendor"
    #: ``payment_mode`` / ``receipt_mode`` — the Bank/Cash ledger's
    #: attribute and key. Correction 26 moved it out of the party slot.
    mode_attr: str = ""
    #: ``payment_items`` / ``receipt_items`` — the line rows' key.
    items_key: str = ""

    #: Validates an analyse request's body (bill_id).
    request_serializer: Any = None
    #: Serialises the analysed bill back to the frontend.
    analysed_serializer: Any = None
    #: Re-uses a stored ``analysed_data`` blob instead of calling the AI.
    process_existing: Callable = None
    #: Runs a fresh AI analysis.
    analyze_with_ai: Callable = None
    #: Fuzzy duplicate check against this feed's own bills.
    check_duplicate: Callable = None

    #: The analysed bill's line and consolidated-line models.
    product_model: Any = None
    consolidated_model: Any = None
    #: The FK name the line models point back with: ``payment_bill``.
    fk_name: str = ""
    #: ``payment_coa`` / ``receipt_coa`` — the rate table's slot for a
    #: line ledger on this feed.
    coa_ledger_type: str = ""
    #: ``input`` on a payment, ``output`` on a receipt. Picks which half
    #: of the GST rate table a tax ledger comes from.
    gst_direction: str = "input"
    #: The side a fresh line posts on. A payment pays out (Debit); a
    #: receipt takes in (Credit). Client correction: every GST row on a
    #: receipt is Credit by default.
    line_side: str = "debit"


def _org_denied(org_id):
    return Response(
        {
            'error': 'Organization Access Denied',
            'message': f'Organization with ID {org_id} not found or you do not have access to it. Please check the organization ID and your permissions.',
            'error_code': 'ORG_NOT_FOUND'
        },
        status=status.HTTP_404_NOT_FOUND
    )


def verify_journal_bill(request, org_id, feed):
    """Verify an analysed journal-shaped bill with the operator's edits."""
    bill_id = request.data.get('bill_id')
    analyzed_bill_id = request.data.get('analyzed_bill')
    analyzed_data = request.data.get('analyzed_data')

    organization = get_organization_from_request(request, org_id)
    if not organization:
        return _org_denied(org_id)

    if not bill_id or not analyzed_bill_id:
        return Response(
            {
                'error': 'Missing Required Parameters',
                'message': f'Both bill_id and analyzed_bill parameters are required for {feed.kind} bill verification. Please provide both values.',
                'error_code': 'REQUIRED_PARAMS_MISSING'
            },
            status=status.HTTP_422_UNPROCESSABLE_ENTITY
        )

    try:
        bill = feed.bill_model.objects.alive().get(id=bill_id, organization=organization)
        analyzed_bill = feed.analysed_model.objects.get(
            id=analyzed_bill_id, organization=organization,
        )
    except (feed.bill_model.DoesNotExist, feed.analysed_model.DoesNotExist):
        return Response(
            {
                'error': f'{feed.label} Bill or Analysis Data Not Found',
                'message': f'{feed.label} bill with ID {bill_id} or its analyzed data not found. Please ensure the {feed.kind} bill exists and has been analyzed.',
                'error_code': f'{feed.code}_BILL_OR_ANALYSIS_NOT_FOUND'
            },
            status=status.HTTP_404_NOT_FOUND
        )

    # Allow re-verification of Synced bills only if tally_synced is still False
    allowed_statuses = [
        feed.bill_model.BillStatus.ANALYSED,
        feed.bill_model.BillStatus.VERIFIED,
    ]
    if bill.status == feed.bill_model.BillStatus.SYNCED and not bill.tally_synced:
        allowed_statuses.append(feed.bill_model.BillStatus.SYNCED)

    if bill.status not in allowed_statuses:
        return Response(
            {
                'error': f'Invalid {feed.label} Bill Status',
                'message': f'{feed.label} bill must be in "Analysed", "Verified", or "Synced" (not yet posted to Tally) status to perform verification. Current status: {bill.status}',
                'current_status': bill.status,
                'required_status': ['Analysed', 'Verified', 'Synced (not posted)'],
                'error_code': f'INVALID_{feed.code}_BILL_STATUS'
            },
            status=status.HTTP_422_UNPROCESSABLE_ENTITY
        )

    try:
        _before_verify = snapshot_bill_fields(analyzed_bill)
        verified_bill = feed.update_analysed(analyzed_bill, analyzed_data, organization)

        # Recompute round-off after products & tax fields are persisted so the
        # journal entry can balance in Tally.
        try:
            verified_bill.compute_round_off()
        except Exception as round_off_err:
            logger.warning(
                f"Round-off computation failed for {feed.kind} bill {verified_bill.id}: {round_off_err}"
            )

        bill.status = feed.bill_model.BillStatus.VERIFIED
        bill.save(update_fields=['status'])
        # Correction N3: what the operator picked for this party is
        # kept, so the next bill from them can offer it instead of
        # asking again. Best effort by design — see the service.
        remember_party_choices(
            verified_bill, module="tally", bill_type=feed.kind,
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

        response_data = feed.structured_data(verified_bill, organization)

        return Response({
            "message": f"{feed.label} bill verified successfully",
            "analyzed_data": response_data
        }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"{feed.label} bill verification failed: {str(e)}")
        return Response({
            'error': f'{feed.label} Bill Verification Failed',
            'message': f'The {feed.kind} bill verification process encountered an error. This could be due to invalid data or debit/credit imbalance. Please check your entries and try again.',
            'details': str(e),
            'error_code': f'{feed.code}_VERIFICATION_FAILED'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def sync_journal_bill_external(request, org_id, feed):
    """Accept a journal-shaped bill payload for an external system."""
    organization = get_organization_from_request(request, org_id)
    if not organization:
        return _org_denied(org_id)

    payload = request.data
    if not payload:
        return Response(
            {
                'error': 'Missing Payload',
                'message': f'No payload data provided for external {feed.kind} sync. Please provide the {feed.kind} bill data to be processed.',
                'error_code': f'NO_{feed.code}_PAYLOAD_PROVIDED'
            },
            status=status.HTTP_422_UNPROCESSABLE_ENTITY
        )

    try:
        logger.info(
            f"External {feed.kind} sync received payload for organization {organization.id}"
        )
        logger.info(f"{feed.label} Payload: {json.dumps(payload, indent=2)}")

        return Response({
            'message': f'{feed.label} payload received and processed successfully',
            'organization_id': str(organization.id),
            'payload_received': True,
            'timestamp': datetime.now().isoformat()
        }, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"External {feed.kind} sync failed: {str(e)}")
        return Response({
            'error': f'External {feed.label} Sync Processing Failed',
            'message': f'There was an error processing the external {feed.kind} sync payload. This could be due to invalid data format or system issues.',
            'details': str(e),
            'error_code': f'EXTERNAL_{feed.code}_SYNC_FAILED'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def journal_sync_external_handler(sync_data, org_id, organization, feed):
    """Handle external sync with the provided payload."""
    try:
        logger.info(
            f"External {feed.kind} sync handler called for organization {organization.id}"
        )
        logger.info(f"{feed.label} sync data: {json.dumps(sync_data, indent=2)}")

        return {
            "status": "success",
            "message": f"{feed.label} payload received and processed",
            "data": sync_data,
        }

    except Exception as e:
        logger.error(f"External {feed.kind} sync handler failed: {str(e)}")
        raise Exception(f"External {feed.kind} sync failed: {str(e)}")


def structured_journal_bill_data(analyzed_bill, organization, feed):
    """The body a journal voucher's detail page re-hydrates from.

    The FE detail page reads *flat* keys (``bill_no``, ``bill_date``,
    ``total_amount``, ...) so the same fields are mirrored at the top
    level in addition to the legacy nested ``bill_details`` block. A
    reload that dropped these keys would leave the UI blank.
    """
    party_ledger = getattr(analyzed_bill, feed.party_attr)
    mode_ledger = getattr(analyzed_bill, feed.mode_attr)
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

        feed.party_attr: {
            "id": str(party_ledger.id) if party_ledger else None,
            "master_id": party_ledger.master_id if party_ledger and party_ledger.master_id else "",
            "name": party_ledger.name if party_ledger and party_ledger.name else "",
            f"{feed.party_attr}_name": party_ledger.name if party_ledger and party_ledger.name else "",
            "gst_in": party_ledger.gst_in if party_ledger and party_ledger.gst_in else "",
            "company": party_ledger.company if party_ledger and party_ledger.company else "",
        },
        # Bank/Cash ledger the voucher moves money through (Correction
        # 26). Its key names the side: payment_mode or receipt_mode.
        # Emitted as the Bank/Cash posting in the sync XML.
        feed.mode_attr: {
            "id": str(mode_ledger.id) if mode_ledger else None,
            "name": mode_ledger.name if mode_ledger and mode_ledger.name else "",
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
        feed.items_key: [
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


# Sentinel strings the FE historically sent when a ledger slot was left
# blank. The guard is case-insensitive — a "no tax ledger" round-trip
# must not spawn a bogus ledger on re-verify.
BLANK_LEDGER_SENTINELS = frozenset({
    "", "no tax ledger", "no coa ledger", "no purchase ledger", "none", "null",
})


def is_blank_ledger(value):
    return not value or str(value).strip().lower() in BLANK_LEDGER_SENTINELS


def classify_money_mode(ledger):
    """The plain-terms Bank/Cash category for a picked money ledger.

    These vouchers only care about Bank vs Cash at the abstract level —
    the specific ledger goes inside ``<ledgers>``. Derived from the
    ledger's parent-group name:
      * parent contains ``bank``          -> ``"Bank"``
      * parent contains ``cash``          -> ``"Cash"``
      * anything else / no parent / null  -> raw parent name, or ``""``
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


def extract_journal_lines_from_properties(json_data, alt_key=None):
    """Line items out of the schema-shaped ("properties") payload.

    The prompt nests them under ``expenses`` for all three feeds;
    ``alt_key`` is checked only so an older stored payload still parses.
    """
    try:
        rows = safe_get_nested(json_data, ["properties", "expenses", "items"], [])
        if not rows and alt_key:
            rows = safe_get_nested(json_data, ["properties", alt_key, "items"], [])
        if not isinstance(rows, list):
            return []
        return [
            {
                "description": safe_get_nested(row, ["description", "const"], ""),
                "category": safe_get_nested(row, ["category", "const"], ""),
                "amount": safe_get_nested(row, ["amount", "const"], 0),
            }
            for row in rows
            if isinstance(row, dict)
        ]
    except Exception:
        return []


def resolve_journal_tax_ledger(entry, tax_type, organization):
    """UUID-first ledger resolve for a journal-shaped voucher.

    Order:
      1. explicit ``ledger_id`` UUID (FE dropdown value)
      2. ``ledger`` string that parses as an existing UUID
      3. ``ledger`` string treated as a name (blank sentinel skipped)

    Returns None when the slot should be cleared (blank sentinel) or when
    the identifier does not resolve.
    """
    from django.core.exceptions import ValidationError as DjangoValidationError

    from .helpers import find_or_create_tally_tax_ledger
    from ..models import Ledger

    if not isinstance(entry, dict):
        return None
    ledger_id = entry.get("ledger_id")
    if ledger_id:
        try:
            return Ledger.objects.get(id=ledger_id, organization=organization)
        except (Ledger.DoesNotExist, ValueError, DjangoValidationError):
            pass
    raw = entry.get("ledger")
    if is_blank_ledger(raw):
        return None
    try:
        return Ledger.objects.get(id=str(raw).strip(), organization=organization)
    except (Ledger.DoesNotExist, ValueError, DjangoValidationError):
        pass
    return find_or_create_tally_tax_ledger(str(raw).strip(), tax_type, organization)


def journal_bill_analyze(request, org_id, feed):
    """Run (or re-use) the AI analysis for one journal-shaped bill."""
    from apps.common.services.duplicate_detection import update_bill_duplicate_metadata

    kind = feed.kind
    serializer = feed.request_serializer(data=request.data)
    if not serializer.is_valid():
        return Response({
            'error': 'Invalid Analysis Request',
            'message': f'The {kind} bill analysis request data is invalid. Please ensure the bill_id is provided and valid.',
            'details': serializer.errors,
            'error_code': 'INVALID_ANALYSIS_REQUEST'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    bill_id = serializer.validated_data['bill_id']
    organization = get_organization_from_request(request, org_id)

    try:
        bill = feed.bill_model.objects.alive().get(id=bill_id, organization=organization)
    except feed.bill_model.DoesNotExist:
        return Response({'error': 'Bill not found'}, status=status.HTTP_404_NOT_FOUND)

    if bill.process:
        # The error codes below say EXPENSE on every feed. They are read
        # by the frontend, so they are a contract — left as they are.
        return Response({
            'message': f'{feed.label} Bill Already Analyzed',
            'data': f'This {kind} bill has already been processed and analyzed. Use the verification endpoint to modify the analyzed data.',
            'error_code': 'EXPENSE_BILL_ALREADY_PROCESSED'
        }, status=status.HTTP_200_OK)

    failed = {
        'error': f'{feed.label} Bill Analysis Failed',
        'message': f'The {kind} bill analysis could not be completed. This might be due to poor image quality, unsupported file format, or AI service issues.',
        'error_code': 'EXPENSE_ANALYSIS_FAILED',
    }

    try:
        if bill.analysed_data:
            logger.info(f"Using existing analyzed data for {kind} bill {bill_id}")
            analyzed_bill = feed.process_existing(bill, bill.analysed_data, organization)
        else:
            logger.info(f"Running new OpenAI analysis for {kind} bill {bill_id}")
            analysis_result = feed.analyze_with_ai(bill, organization)
            if isinstance(analysis_result, dict) and not analysis_result.get('success'):
                return Response(
                    {**failed, 'details': analysis_result.get('error', 'Unknown error')},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
            analyzed_bill = (
                analysis_result if not isinstance(analysis_result, dict)
                else analysis_result.get('analyzed_bill')
            )

        is_duplicate, duplicate_bills, max_similarity = feed.check_duplicate(bill, organization)
        # Persist duplicate metadata so subsequent list/detail reads
        # surface the warning without re-running the fuzzy check.
        try:
            update_bill_duplicate_metadata(bill, duplicate_bills, max_similarity)
        except Exception as meta_err:
            logger.warning(f"Failed to persist {kind} duplicate metadata: {meta_err}")

        response_data = {
            "detail": f"Tally {kind} bill analyzed successfully",
            "analyzed_bill": feed.analysed_serializer(analyzed_bill).data,
        }

        if is_duplicate:
            from apps.common.views import generate_signed_bill_file_url
            duplicate_warnings = []
            for dup in duplicate_bills:
                duplicate_bill = dup['bill']
                # Signed so the frontend viewer can load it even though
                # the media endpoint requires auth.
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
                    "status": duplicate_bill.status,
                })

            response_data.update({
                "duplicate_warning": True,
                "duplicate_count": len(duplicate_bills),
                "max_similarity": round(max_similarity, 2),
                "duplicate_bills": duplicate_warnings,
                "warning_message": f"{round(max_similarity, 1)}% similar to "
                                  f"{len(duplicate_bills)} existing bill(s)."
            })

            logger.warning(
                f"Duplicate Tally {kind} bill detected for {bill.bill_munshi_name} "
                f"- {len(duplicate_bills)} similar bills found"
            )

        return Response(response_data, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error(f"{feed.label} bill analysis failed: {str(e)}")
        return Response(
            {**failed, 'details': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


def extract_journal_bill_number(data):
    """Return the invoice number, tolerating both key spellings."""
    if not isinstance(data, dict):
        return ""
    for key in ("invoiceNumber", "billNumber"):
        value = data.get(key)
        if value:
            return str(value).strip()
    return ""


def extract_journal_line_items(data, alt_key=None):
    """Return the AI line items, whichever key the payload carries."""
    if not isinstance(data, dict):
        return []
    for key in ("expenses", alt_key, "items"):
        if not key:
            continue
        value = data.get(key)
        if isinstance(value, list) and value:
            return value
    return []


def find_journal_tax_ledger(organization, igst_val, cgst_val, sgst_val, feed,
                            ledger_type='bill', rate=None):
    """A tax ledger off the rate table, on this feed's side of it."""
    from .helpers import find_tally_tax_ledger
    return find_tally_tax_ledger(organization, igst_val, cgst_val, sgst_val,
                                 ledger_type=ledger_type, rate=rate,
                                 direction=feed.gst_direction)


def process_existing_journal_analysis_data(bill, existing_data, organization, feed):
    """Rebuild an analysed voucher from a stored payload, no AI call."""
    from django.db import transaction

    from apps.common.converters import to_decimal as _to_decimal
    from apps.common.services.party_defaults import (
        recall_party_default, resolve_line_defaults,
    )
    from apps.common.utils import parse_bill_date
    from ..models import set_printed_round_off

    kind = feed.kind
    analysed_model = feed.analysed_model
    product_model = feed.product_model
    side = (
        product_model.DebitCredit.CREDIT if feed.line_side == "credit"
        else product_model.DebitCredit.DEBIT
    )

    try:
        logger.info(f"Processing existing analyzed data for {kind} bill {bill.id}")

        try:
            analyzed_bill = analysed_model.objects.get(selected_bill=bill)
            logger.info(f"Found existing analyzed {kind} bill {analyzed_bill.id}")
            return analyzed_bill
        except analysed_model.DoesNotExist:
            pass

        bill_number = extract_journal_bill_number(existing_data)
        date_issued = str(existing_data.get('dateIssued', ''))
        due_date_issued = str(existing_data.get('dueDate', ''))

        bill_date = parse_bill_date(date_issued)
        # Due date was never carried over on this path, so re-analysing an
        # existing payload silently dropped it. The fresh-analysis path has
        # always set it.
        due_date = parse_bill_date(due_date_issued) if due_date_issued else None

        # The party slot stays blank so the operator picks it. The
        # Bank/Cash ledger is a separate field (Correction 26).
        party = None

        igst_val = _to_decimal(existing_data.get('igst', 0))
        cgst_val = _to_decimal(existing_data.get('cgst', 0))
        sgst_val = _to_decimal(existing_data.get('sgst', 0))
        tds_val = _to_decimal(existing_data.get('tds', 0))
        total_val = _to_decimal(existing_data.get('total', 0))

        if igst_val > 0:
            gst_type = analysed_model.GSTType.IGST
        elif cgst_val > 0 or sgst_val > 0:
            gst_type = analysed_model.GSTType.CGST_SGST
        else:
            gst_type = analysed_model.GSTType.UNKNOWN

        igst_tax_ledger = cgst_tax_ledger = sgst_tax_ledger = None
        if igst_val > 0:
            igst_tax_ledger = find_journal_tax_ledger(
                organization, float(igst_val), 0, 0, feed, ledger_type='bill')
        if cgst_val > 0:
            cgst_tax_ledger = find_journal_tax_ledger(
                organization, 0, float(cgst_val), 0, feed, ledger_type='bill')
        if sgst_val > 0:
            sgst_tax_ledger = find_journal_tax_ledger(
                organization, 0, 0, float(sgst_val), feed, ledger_type='bill')

        coa_ledger = find_journal_tax_ledger(
            organization, 0, 0, 0, feed, ledger_type=feed.coa_ledger_type)
        logger.info(
            "Existing %s analysis: tax ledgers IGST=%s CGST=%s SGST=%s, line ledger=%s",
            kind, igst_tax_ledger, cgst_tax_ledger, sgst_tax_ledger, coa_ledger,
        )

        with transaction.atomic():
            analyzed_bill = analysed_model(
                selected_bill=bill,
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
                note=f"AI Analyzed {feed.label} Bill (Existing Data)",
                organization=organization,
                gst_type=gst_type,
                **{feed.party_attr: party},
            )
            # Save without calling clean() to skip validation.
            analyzed_bill.save(skip_validation=True)

            # Same recall as the fresh path, same precedence — otherwise
            # a re-analysis of the same document lands on a different
            # ledger from the first analysis.
            _coa, _ = resolve_line_defaults(
                mapped=None,
                party_default=recall_party_default(
                    organization=organization, party=party,
                ),
                rate_based_ledger=coa_ledger,
            )

            rows = extract_journal_line_items(existing_data, alt_key=f"{kind}s")
            if not rows:
                logger.warning(
                    "%s bill %s: stored analysed_data carries no line items (keys: %s)",
                    feed.label, bill.id,
                    sorted(existing_data.keys()) if isinstance(existing_data, dict)
                    else type(existing_data),
                )

            created_products = [
                product_model(
                    item_details=str(row.get('description', '')),
                    chart_of_accounts=_coa,
                    amount=_to_decimal(row.get('amount', 0)),
                    debit_or_credit=side,
                    organization=organization,
                    **{feed.fk_name: analyzed_bill},
                )
                for row in (rows if isinstance(rows, list) else [])
                if isinstance(row, dict)
            ]

            if created_products:
                product_model.objects.bulk_create(created_products)
                logger.info(
                    "Created %s %s products for bill %s",
                    len(created_products), kind, analyzed_bill.id,
                )

                # The consolidated row is built so the layout toggle has
                # something to show. The voucher does NOT open in
                # consolidated mode: analysis used to flip the flag on for
                # any bill with two or more lines, so the operator's first
                # sight of the voucher was an aggregate and the lines the
                # bill actually carries were a click away.
                if len(created_products) > 1:
                    try:
                        total_amount = sum(p.amount for p in created_products)
                        items_count = len(created_products)
                        item_details = [
                            f'• {p.item_details} (Amount: ₹{p.amount})'
                            for p in created_products
                        ]
                        consolidated_details = (
                            f'Consolidated {items_count} {kind} entries:\n'
                            + '\n'.join(item_details)
                        )
                        feed.consolidated_model.objects.create(
                            organization=organization,
                            item_details=consolidated_details,
                            chart_of_accounts=coa_ledger,
                            amount=total_amount,
                            debit_or_credit=(
                                feed.consolidated_model.DebitCredit.CREDIT
                                if feed.line_side == "credit"
                                else feed.consolidated_model.DebitCredit.DEBIT
                            ),
                            original_entries_count=items_count,
                            consolidation_notes=(
                                'Auto-created during existing data processing '
                                f'for {items_count} {kind} entries'
                            ),
                            **{feed.fk_name: analyzed_bill},
                        )
                    except Exception as e:
                        logger.error(
                            "Error creating consolidated %s product for bill %s: %s",
                            kind, analyzed_bill.id, e,
                        )

            bill.status = feed.bill_model.BillStatus.ANALYSED
            bill.process = True
            bill.processing_error = ""
            bill.save(update_fields=['status', 'process', 'processing_error'])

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
                analysed_model.DebitCredit.CREDIT if feed.line_side == "credit"
                else analysed_model.DebitCredit.DEBIT,
            )
            try:
                analyzed_bill.compute_round_off(keep_printed=True)
            except Exception as round_off_err:
                logger.warning(
                    "Auto round-off failed for %s bill %s: %s",
                    kind, analyzed_bill.id, round_off_err,
                )

            return analyzed_bill

    except Exception as e:
        logger.error(f"Error processing existing {kind} analysis data: {str(e)}")
        raise Exception(f"Error processing existing {kind} analysis data: {str(e)}")
