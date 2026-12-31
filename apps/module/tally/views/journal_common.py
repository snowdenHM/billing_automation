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
from decimal import Decimal, InvalidOperation
from datetime import datetime
from typing import Any, Callable

from django.conf import settings
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from apps.common.models import BillActivity
from apps.common.services.activity import (
    BILL_FIELD_LABELS, diff_fields, record_activity, snapshot_bill_fields,
)
from apps.common.services.suggestions import remember_party_choices
from apps.common.utils import get_organization_from_request, safe_get_nested

from .helpers import _ledger_parent_name
from .vendor_bills import SYNC_FEED_MAX_BILLS, _sync_data_to_xml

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
    #: The side the party row falls back to when the verify screen stored
    #: nothing — the model default for this feed's own party column.
    party_side: str = "credit"
    #: True on the money-in feeds. Picks the sales half of an adjustment
    #: mapping; a receipt's TDS is not the purchase side's TDS.
    sales_side: bool = False
    #: The frontend route segment, for the permalink in the narration.
    route: str = ""
    #: Whether the payload carries ``parent`` on each ledger row.
    emit_ledger_extras: bool = True
    #: The side a freshly analysed TDS amount posts on. Correction 28:
    #: tax the party withheld out of what they owed us is receivable
    #: from the department, so a receipt debits it.
    tds_side: str = "credit"
    #: Whether this feed's model carries ``tds_tcs_type``. Receipt has no
    #: such column — see the note in ``process_journal_analysis_data``.
    has_tcs: bool = True
    #: ``to`` or ``from`` — the side of the document the ownership check
    #: reads. A payment is issued to us; a receipt is issued by us.
    ownership_field: str = "to"
    #: The category a line falls back to when the AI gave none.
    category_default: str = ""
    #: The rate table's slot a line ledger typed by NAME resolves
    #: through. Purchase-side groups for a payment, the sales groups for
    #: a receipt, the ad-hoc groups for a journal — picking the wrong one
    #: is how a journal line ledger landed in the purchase group.
    line_ledger_type: str = "COA"
    #: Whether the model carries ``is_reverse_charge``. RCM is a
    #: purchase-side mechanism, so the receipt model has no such column.
    has_reverse_charge: bool = True
    #: The per-rate GST line model.
    gst_line_model: Any = None
    #: Validates a sync request's body (bill_id).
    sync_request_serializer: Any = None
    #: The payload the Tally bridge gets. Not always the raw builder:
    #: the payment feed wraps it to keep TCS out of the bank line.
    sync_payload: Callable = None
    #: Whether analysis picks the party off the document. The Journal
    #: Entry feed does — it has a real vendor. A payment or receipt must
    #: leave the slot blank so the operator picks the Bank/Cash ledger
    #: (product spec), and auto-filling it would defeat that flow.
    party_from_document: bool = False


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
            update_bill_duplicate_metadata(
                bill, duplicate_bills or [], max_similarity or 0,
            )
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
    from apps.common.services.ownership import validate_bill_ownership_simple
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

        # Same as the two invoice feeds do on this path: a voucher rebuilt
        # from a stored payload has its ownership re-read, so the record
        # does not keep a verdict from a payload that has since changed.
        ownership_valid, ownership_message = validate_bill_ownership_simple(
            existing_data, organization, check_field=feed.ownership_field,
            allow_empty=True, bill_type=f'{kind} bill',
        )
        bill.bill_belong_your_org = ownership_valid
        bill.description = ownership_message or ''
        bill.save(update_fields=['bill_belong_your_org', 'description'])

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

        party = None
        if feed.party_from_document:
            from_data = existing_data.get('from', {})
            company_name = (
                str(from_data.get('name', '')) if isinstance(from_data, dict)
                else str(from_data)
            ).strip().lower()
            party = find_journal_party_ledger(company_name, organization)
        # Otherwise the slot stays blank so the operator picks it — the
        # Bank/Cash ledger is a separate field (Correction 26).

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


def prepare_journal_sync_data(analyzed_bill, organization, feed):
    """Build the sync payload for Tally TCP (journal-shaped voucher).

    Top-level shape — only ``voucher_type``, the empty party key and the
    mode key differ between payment and receipt:
        {
          "bill_no": str, "bill_date": "DD-MM-YYYY",
          "voucher_type": "Payment",
          "vendor": "", "company": str,
          "total_amount": "54500.00",
          "notes": str,
          "ledgers": [
            # Every posting that hits a Tally ledger, flat list. Each
            # entry: amount, ledger (name), parent, debit_or_credit.
            # GST entries additionally carry "rate" for cross-check.
            {"amount": "50000.00", "ledger": "Office Rent",
             "parent": "Indirect Expenses", "debit_or_credit": "debit"},
            {"amount": "4500.00", "ledger": "CGST (ITC) @ 9%", "rate": "18%",
             "parent": "Duties & Taxes", "debit_or_credit": "debit"},
            {"amount": "54500.00", "ledger": "HDFC Bank",
             "parent": "Bank Accounts", "debit_or_credit": "credit"},
          ]
        }

    Client Correction 26: the picked party ledger is identification only.
    Its name and GST are deliberately not sent — the tag is always empty.

    DR/CR is taken from what the verify screen stored, never hardcoded.
    The Bank/Cash row uses the party row's own type, which defaults to
    CREDIT on a payment (money leaves) and DEBIT on a receipt (money
    arrives); lines, GST and the extras each use their own stored value.

    The payload is checked for DR/CR balance before it is returned; an
    unbalanced voucher raises ``ValueError`` rather than shipping a
    payload Tally will reject. Zero-amount entries are dropped, and
    ``round_off`` may be negative.
    """
    mode_ledger = getattr(analyzed_bill, feed.mode_attr)
    party_side_stored = getattr(
        analyzed_bill, f"{feed.party_attr}_debit_or_credit", None,
    )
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
    # ``feed.route`` must match the frontend route in App.jsx, or the
    # permalink in the Tally narration 404s.
    bill_url = f"{_base}/tally/{feed.route}/{analyzed_bill.selected_bill.id}"
    notes_message = f"{feed.label} voucher entered via BillMunshi {bill_url}"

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
    # Source lines for the voucher entries. Pulls from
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
                f"Error reading consolidated {feed.kind} products for bill "
                f"{analyzed_bill.bill_no}: {exc}"
            )
            use_consolidated = False

    if not use_consolidated:
        source_lines = list(analyzed_bill.products.all())

    logger.info(
        "prepare_%s_sync_data: bill=%s, lines=%d, source=%s",
        feed.kind, analyzed_bill.bill_no, len(source_lines),
        'consolidated' if use_consolidated else 'individual',
    )

    # ------------------------------------------------------------------
    # Ledgers — flat list with DR/CR. Order keeps the payload
    # diff-friendly: Bank/Cash → lines → GST → TDS → other adj → round-off.
    # Each entry is dropped if its amount is zero or its ledger is missing.
    #
    # NOTE: the lines are emitted INSIDE ``<ledgers>`` too — a journal
    # voucher has no separate ``<items>`` block, so each line becomes
    # another ``<ledger>`` entry. The ``<details>`` text is folded into
    # the bill-level ``<notes>``.
    # ------------------------------------------------------------------
    ledgers_payload = []

    # The Bank/Cash ledger the money moves through.
    #
    # DR/CR comes from ``vendor_debit_or_credit`` (the "Amount Paid" row's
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
            -_tds if _dc(analyzed_bill.tds_debit_or_credit or feed.party_side)
            == _dc(party_side_stored or feed.party_side)
            else _tds
        )

    if mode_ledger and _settled > 0:
        # Parent-group default follows the Bank/Cash category so a
        # newly-created ledger lands in the right Tally group.
        _pm_parent = _ledger_parent_name(mode_ledger)
        if not _pm_parent:
            _pm_parent = (
                "Cash-in-Hand"
                if classify_money_mode(mode_ledger) == "Cash"
                else "Bank Accounts"
            )
        ledgers_payload.append({
            "amount": _fmt_money(_settled),
            "ledger": mode_ledger.name or f"Unknown {feed.label} Mode",
            **({"parent": _pm_parent} if feed.emit_ledger_extras else {}),
            "debit_or_credit": _dc(party_side_stored or feed.party_side),
        })

    # Voucher lines — booked against the chart-of-accounts ledger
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
               if feed.emit_ledger_extras else {}),
            "debit_or_credit": _dc(getattr(line, 'debit_or_credit', 'debit')),
        })
    if missing_coa:
        raise ValueError(
            f"Cannot build {feed.kind} sync payload — the following line(s) "
            "have an amount but no Chart of Accounts ledger picked, which "
            "would leave the Tally voucher unbalanced: "
            + ", ".join(missing_coa)
        )

    # GST lines — multi-rate support. Each stored GST-line row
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
               if feed.emit_ledger_extras else {}),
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
                organization, "tds", sales_side=feed.sales_side,
            )
        if amt == 0 or not ledger:
            continue
        ledgers_payload.append({
            "amount": _fmt_money(amt),
            "ledger": str(ledger),
            **({"parent": (
                _ledger_parent_name(ledger)
                or _extras_default_parent.get(_tax_type, "Indirect Expenses")
            )} if feed.emit_ledger_extras else {}),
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
            f"Cannot build {feed.kind} sync payload — the voucher is unbalanced: "
            f"debits ₹{_debits:.2f} vs credits ₹{_credits:.2f} "
            f"(difference ₹{abs(_debits - _credits):.2f}). "
            "Check the Dr/Cr type on the expense, GST and Amount Paid rows."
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
        "voucher_type": feed.label,
        # Client Correction 26: never leak the picked vendor's name/GST
        # into the sync XML — the tag is always emitted empty.
        feed.party_attr: "",
        # Top-level mode — the CATEGORY of the money movement, in
        # plain terms: "Bank" or "Cash". Derived from the picked
        # ledger's parent group (e.g. "Bank Accounts" -> "Bank",
        # "Cash-in-Hand" -> "Cash"). The specific ledger name (HDFC
        # Bank, ICICI Bank, Petty Cash …) stays inside ``ledgers`` on
        # the DEBIT row so Tally still knows which account to post to.
        feed.mode_attr: classify_money_mode(mode_ledger),
        "company": company_name,
        "total_amount": _fmt_money(analyzed_bill.total),
        "notes": notes_message,
        "ledgers": ledgers_payload,
        # NOTE: No ``items`` key — the lines are folded into ``ledgers``
        # above. A Tally journal voucher has one collection to iterate.
    }

    return {"data": bill_data}


def process_journal_analysis_data(bill, json_data, organization, feed):
    """Turn a fresh AI response into an analysed journal voucher."""
    from django.db import transaction

    from apps.common.converters import to_decimal as _to_decimal
    from apps.common.services.ownership import validate_bill_ownership_simple
    from apps.common.services.party_defaults import (
        recall_party_default, resolve_line_defaults,
    )
    from apps.common.utils import parse_bill_date
    from .helpers import find_coa_ledger
    from ..models import TallyConfig, set_printed_round_off

    kind = feed.kind
    analysed_model = feed.analysed_model
    product_model = feed.product_model

    def _side(model):
        return (
            model.DebitCredit.CREDIT if feed.line_side == "credit"
            else model.DebitCredit.DEBIT
        )

    try:
        ownership_valid, ownership_message = validate_bill_ownership_simple(
            json_data, organization, check_field=feed.ownership_field,
            allow_empty=True, bill_type=f'{kind} bill',
        )
        if not ownership_valid:
            logger.warning(
                "%s bill %s ownership validation failed: %s",
                feed.label, bill.id, ownership_message,
            )
        # ``bill_belong_your_org`` is the column the serializer returns
        # and the frontend reads: a false value draws the red "External"
        # badge on the list and puts a blocking warning on the record
        # that the operator has to acknowledge.
        #
        # This used to assign ``ownership_validation_status`` and
        # ``ownership_validation_message`` behind a hasattr guard. No bill
        # model in the project has ever had those columns, so the verdict
        # was computed on every analysis and dropped, the flag kept its
        # ``False`` default, and every Journal Entry, payment voucher and
        # receipt came up marked as another company's document. The two
        # invoice feeds have always written the real column.
        bill.bill_belong_your_org = ownership_valid
        bill.description = ownership_message or ''

        logger.info("Processing %s analysis data for bill %s", kind, bill.id)

        relevant_data = {}
        if isinstance(json_data, dict):
            if "properties" in json_data:
                # Key names mirror the prompt exactly, so this branch and
                # the direct branch below store an identically-shaped
                # ``analysed_data``. Duplicate detection reads
                # ``invoiceNumber``, and the frontend falls back to it
                # too — the old ``billNumber`` spelling matched neither.
                try:
                    relevant_data = {
                        "invoiceNumber": safe_get_nested(json_data, ["properties", "invoiceNumber", "const"], ""),
                        "dateIssued": safe_get_nested(json_data, ["properties", "dateIssued", "const"], ""),
                        "dueDate": safe_get_nested(json_data, ["properties", "dueDate", "const"], ""),
                        "from": safe_get_nested(json_data, ["properties", "from", "properties"], {}),
                        "to": safe_get_nested(json_data, ["properties", "to", "properties"], {}),
                        "expenses": extract_journal_lines_from_properties(
                            json_data, alt_key=f"{kind}s"),
                        "total": safe_get_nested(json_data, ["properties", "total", "const"], 0),
                        "igst": safe_get_nested(json_data, ["properties", "igst", "const"], 0),
                        "cgst": safe_get_nested(json_data, ["properties", "cgst", "const"], 0),
                        "sgst": safe_get_nested(json_data, ["properties", "sgst", "const"], 0),
                        "tds": safe_get_nested(json_data, ["properties", "tds", "const"], 0),
                    }
                except Exception as e:
                    logger.warning(
                        "Failed to extract from properties format, trying direct access: %s", e)
                    relevant_data = json_data
            else:
                relevant_data = json_data
        else:
            logger.warning("Unexpected JSON data type: %s", type(json_data))
            raise Exception("Invalid JSON data format from OpenAI")

        # OCR sanity check — flags leading-digit misses on 7-8 digit
        # amounts (Corrections 14 + 24).
        try:
            from apps.common.services.bill_analysis import check_ocr_totals_sanity
            _sanity = check_ocr_totals_sanity(relevant_data)
            relevant_data['_ocr_sanity'] = _sanity
            if not _sanity.get('ok'):
                logger.warning(
                    "OCR sanity failed for %s bill %s: %s",
                    kind, bill.id, _sanity.get('message'),
                )
        except Exception as _san_err:
            logger.warning("OCR sanity check errored on bill %s: %s", bill.id, _san_err)

        bill.analysed_data = relevant_data
        bill.save(update_fields=['analysed_data'])

        bill_number = extract_journal_bill_number(relevant_data)
        bill_date = parse_bill_date(str(relevant_data.get('dateIssued', '')))
        due_date_issued = str(relevant_data.get('dueDate', ''))
        due_date = parse_bill_date(due_date_issued) if due_date_issued else None

        igst_val = _to_decimal(relevant_data.get('igst', 0))
        cgst_val = _to_decimal(relevant_data.get('cgst', 0))
        sgst_val = _to_decimal(relevant_data.get('sgst', 0))
        tds_val = _to_decimal(relevant_data.get('tds', 0))
        total_val = _to_decimal(relevant_data.get('total', 0))

        party_ledger = None
        if feed.party_from_document:
            from_data = relevant_data.get('from', {})
            if isinstance(from_data, dict):
                company_name = str(from_data.get('name', '')).strip()
                party_gst_number = str(from_data.get('gst_number', '')).strip()
            else:
                company_name = str(from_data).strip()
                party_gst_number = ''
            party_ledger = find_journal_party_ledger(
                company_name, organization, party_gst=party_gst_number,
            )
            if party_ledger is None:
                # The GSTIN is the matching key, so it is the thing
                # somebody debugging this wants — but it is also the
                # party's tax identity, and this line is the last one on
                # the Tally side still reaching the production log with a
                # party's details on it. Logged masked: enough to
                # recognise which GSTIN was tried, not enough to be a
                # record of who this client buys from.
                _gst = str(party_gst_number or "")
                _gst_masked = f"{_gst[:2]}…{_gst[-2:]}" if len(_gst) >= 6 else "none"
                logger.warning(
                    "No party ledger matched for bill %s (GSTIN %s)",
                    getattr(bill, "id", "unknown"), _gst_masked,
                )
        # On the money feeds the slot is left BLANK by design (product
        # spec) — the operator picks the Bank/Cash ledger, and
        # auto-selecting a party here would defeat that flow.

        if igst_val > 0:
            gst_type = analysed_model.GSTType.IGST
        elif cgst_val > 0 or sgst_val > 0:
            gst_type = analysed_model.GSTType.CGST_SGST
        else:
            gst_type = analysed_model.GSTType.UNKNOWN

        igst_tax_ledger = find_journal_tax_ledger(
            organization, float(igst_val), 0, 0, feed, ledger_type='bill',
        ) if igst_val > 0 else None
        cgst_tax_ledger = find_journal_tax_ledger(
            organization, 0, float(cgst_val), 0, feed, ledger_type='bill',
        ) if cgst_val > 0 else None
        sgst_tax_ledger = find_journal_tax_ledger(
            organization, 0, 0, float(sgst_val), feed, ledger_type='bill',
        ) if sgst_val > 0 else None
        coa_ledger = find_journal_tax_ledger(
            organization, 0, 0, 0, feed, ledger_type=feed.coa_ledger_type)

        logger.info(
            "%s bill %s: total ₹%s, IGST %s, CGST %s, SGST %s, line ledger %s",
            feed.label, bill_number, total_val,
            igst_tax_ledger, cgst_tax_ledger, sgst_tax_ledger, coa_ledger,
        )

        # ``get_or_create`` is idempotent under the double-analysis race
        # (see #4 audit) — if a row already exists its header fields are
        # updated with the newer values (last-write-wins).
        with transaction.atomic():
            analyzed_bill, _created = analysed_model.objects.get_or_create(
                selected_bill=bill,
                defaults={
                    feed.party_attr: party_ledger,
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
                    "note": f"AI Analyzed {feed.label} Bill with Automation",
                    "organization": organization,
                    "gst_type": gst_type,
                    "igst_debit_or_credit": feed.line_side,
                    "cgst_debit_or_credit": feed.line_side,
                    "sgst_debit_or_credit": feed.line_side,
                    "tds_debit_or_credit": feed.tds_side,
                },
            )
            if not _created:
                setattr(analyzed_bill, feed.party_attr, party_ledger)
                analyzed_bill.bill_no = bill_number
                analyzed_bill.bill_date = bill_date
                analyzed_bill.due_date = due_date
                analyzed_bill.igst = igst_val
                analyzed_bill.cgst = cgst_val
                analyzed_bill.sgst = sgst_val
                analyzed_bill.tds = tds_val
                # Analysis reads TDS only, so a TCS picked before this
                # re-analysis no longer describes the amount, and neither
                # does the TCS ledger. It falls back to the configured TDS
                # ledger instead of an empty box: a voucher carrying a TDS
                # figure with no ledger is refused by the sync as
                # unbalanced, and the operator is not told which box to
                # fill. The receipt model has no TCS column at all, so
                # this cannot run there.
                if feed.has_tcs and analyzed_bill.tds_tcs_type == "TCS":
                    _config = TallyConfig.objects.filter(
                        organization=organization,
                    ).first()
                    analyzed_bill.tds_tcs_type = "TDS"
                    analyzed_bill.tcs_rate = None
                    analyzed_bill.tds_taxes = _config.tds_ledger if _config else None
                    analyzed_bill.tds_debit_or_credit = feed.tds_side
                analyzed_bill.total = total_val
                analyzed_bill.igst_taxes = igst_tax_ledger
                analyzed_bill.cgst_taxes = cgst_tax_ledger
                analyzed_bill.sgst_taxes = sgst_tax_ledger
                analyzed_bill.gst_type = gst_type
                analyzed_bill.save()

            # What this party's vouchers post to, if a verified one has
            # taught us. The party is the party column — the Bank/Cash
            # ledger is never what a default is keyed on. Analysis leaves
            # the party blank today (the operator picks it), so this
            # recalls nothing until it does not; wired here so the two
            # paths cannot drift.
            _party_default = recall_party_default(
                organization=organization,
                party=getattr(analyzed_bill, feed.party_attr, None),
            )

            rows = extract_journal_line_items(relevant_data, alt_key=f"{kind}s")
            if not rows:
                logger.warning(
                    "%s bill %s: AI returned no line items (analysed_data keys: %s)",
                    feed.label, bill.id,
                    sorted(relevant_data.keys()) if isinstance(relevant_data, dict)
                    else type(relevant_data),
                )

            product_instances = []
            for row in (rows if isinstance(rows, list) else []):
                if not isinstance(row, dict):
                    continue
                category = str(row.get('category', feed.category_default))
                item_coa_ledger = find_coa_ledger(category, organization)
                _coa, _ = resolve_line_defaults(
                    mapped=None,
                    party_default=_party_default,
                    rate_based_ledger=item_coa_ledger or coa_ledger,
                )
                product_instances.append(product_model(
                    item_details=str(row.get('description', '')),
                    chart_of_accounts=_coa,
                    amount=_to_decimal(row.get('amount', 0)),
                    debit_or_credit=_side(product_model),
                    organization=organization,
                    **{feed.fk_name: analyzed_bill},
                ))

            if product_instances:
                product_model.objects.bulk_create(product_instances)
                logger.info(
                    "Created %s %s products for bill %s",
                    len(product_instances), kind, analyzed_bill.id,
                )

                # The consolidated row is built so the layout toggle has
                # something to show. The voucher does NOT open in
                # consolidated mode: analysis used to flip the flag on for
                # any bill with two or more lines, so the operator's first
                # sight of the voucher was an aggregate.
                if len(product_instances) > 1:
                    try:
                        total_amount = sum(p.amount for p in product_instances)
                        items_count = len(product_instances)
                        item_details = [
                            f'• {p.item_details} (Amount: ₹{p.amount})'
                            for p in product_instances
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
                            debit_or_credit=_side(feed.consolidated_model),
                            original_entries_count=items_count,
                            consolidation_notes=(
                                f'Auto-created with automation for {items_count} '
                                f'{kind} entries'
                            ),
                            **{feed.fk_name: analyzed_bill},
                        )
                    except Exception as e:
                        logger.error(
                            "Error creating consolidated %s product for bill %s: %s",
                            kind, analyzed_bill.id, e,
                        )

            # A successful analysis clears whatever the last failed one
            # left behind. ``mark_processing_done`` does this for the
            # background task, but the re-analyse endpoint never goes
            # through it: it calls this function directly. So a bill that
            # failed once and was then analysed successfully kept the old
            # message for ever — the record showed "Analysed" with its
            # data all present and an "AI analysis failed" error beside
            # it, and the list drew a red Error badge on a fine row.
            bill.status = feed.bill_model.BillStatus.ANALYSED
            bill.process = True
            bill.processing_error = ""
            bill.save(update_fields=[
                'status', 'process', 'processing_error',
                'bill_belong_your_org', 'description',
            ])

            duplicate_result = feed.check_duplicate(bill, organization)
            if duplicate_result:
                is_duplicate, _duplicate_bills, similarity_score = duplicate_result
                if is_duplicate:
                    logger.warning(
                        "Potential duplicate %s bill, similarity %s",
                        kind, similarity_score,
                    )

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
                _side(analysed_model),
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
        logger.error(
            "Error processing %s analysis data: %s - Data: %s", kind, e, json_data)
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
        # stage, which the task layer sets.
        # Nothing is written here. The block that used to stand in this
        # place set ``ownership_validation_status = 'error'`` on a column
        # no bill model has, so it saved nothing; the failure itself is
        # recorded by ``processing_error`` and the failed processing
        # stage, as the note above says.
        raise Exception(
            f"Error processing {kind} analysis data: "
            f"{type(e).__name__}: {e}"
        ) from e


def learn_journal_party_default(analyzed_bill, organization, feed):
    """Remember which ledger this party's vouchers post to.

    Keyed on the party column — never the Bank/Cash ledger, which would
    pollute every voucher banked there. Only an unambiguous voucher
    teaches, and only the ledger half: these vouchers have no inventory,
    so a stock item an invoice taught for the same party is left alone.
    See ``apps/common/services/party_defaults.py``.
    """
    from apps.common.services.party_defaults import remember_party_ledger_only
    try:
        party = getattr(analyzed_bill, feed.party_attr, None)
        if party is None:
            return
        remember_party_ledger_only(
            organization=organization, party=party,
            products=list(analyzed_bill.products.all()),
        )
    except Exception as exc:
        logger.warning("Party-default learning skipped (%s)", exc)


def update_analyzed_journal_products(analyzed_bill, items, organization, feed):
    """Update the voucher's lines from the verify screen's payload.

    A line with a matching ``item_id`` is updated in place; the rest
    are created, and anything the payload no longer carries is
    deleted. Refuses the whole save if the voucher does not balance.
    """
    from django.core.exceptions import ValidationError as DjangoValidationError

    from apps.common.converters import to_decimal as _to_decimal
    from .helpers import find_or_create_tally_tax_ledger
    from ..models import Ledger

    party_attr = feed.party_attr
    party_amount = getattr(analyzed_bill, f"{party_attr}_amount", None)
    party_side = getattr(analyzed_bill, f"{party_attr}_debit_or_credit", None)

    # Validate debit/credit balance before processing - including all components
    total_debit = 0
    total_credit = 0

    # Calculate debit/credit from payment items
    for item_data in items:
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

    # Add the party row to debit/credit totals
    if party_amount and party_amount > 0:
        if party_side == 'debit':
            total_debit += float(party_amount)
        elif party_side == 'credit':
            total_credit += float(party_amount)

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

    # Reverse charge adds, for every input GST row, a matching credit
    # against the RCM payable ledger. Those rows are derived rather than
    # entered, so they are not in ``expense_items`` and not in the
    # bill-level rollup above — but they are real postings, and a check
    # that cannot see them demands the party be credited the GROSS
    # amount. Under RCM the supplier is owed only the base: the tax is
    # self-assessed, Dr input and Cr liability, netting to zero.
    #
    # Computed from the input figures rather than read back from the
    # rows, so this holds whether or not the mirror rows have been
    # written yet this request.
    if getattr(analyzed_bill, 'is_reverse_charge', False):
        total_credit += (
            float(analyzed_bill.igst or 0)
            + float(analyzed_bill.cgst or 0)
            + float(analyzed_bill.sgst or 0)
        )

    # Check if debit and credit amounts are equal (including all components)
    # (allowing for small rounding differences)
    if abs(total_debit - total_credit) > 0.01:
        raise Exception(
            f"Total Debit and Credit amounts must be equal across all components. "
            f"Total Debit: {total_debit}, Total Credit: {total_credit}, "
            f"Difference: {abs(total_debit - total_credit)}. "
            f"This includes the voucher lines, taxes (IGST/CGST/SGST/TDS), "
            f"the party row, other adjustment and round off."
        )

    # Get existing products mapped by their ID
    existing_products = {str(p.id): p for p in analyzed_bill.products.all()}
    updated_product_ids = set()

    for item_data in items:
        item_id = item_data.get('item_id')  # Check for item_id in payload

        if item_id and str(item_id) in existing_products:
            # Update existing product
            product = existing_products[str(item_id)]
            updated_product_ids.add(str(item_id))
        else:
            # Create new product if item_id is missing or doesn't match existing
            product = feed.product_model(
                organization=organization,
                **{feed.fk_name: analyzed_bill},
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
        if coa_ledger is None and coa_raw and not is_blank_ledger(coa_raw):
            try:
                coa_ledger = Ledger.objects.get(id=str(coa_raw).strip(), organization=organization)
            except (Ledger.DoesNotExist, ValueError, DjangoValidationError):
                coa_ledger = find_or_create_tally_tax_ledger(
                    str(coa_raw).strip(), feed.line_ledger_type, organization,
                )
        if coa_ledger is not None:
            product.chart_of_accounts = coa_ledger
        elif coa_id is None and is_blank_ledger(coa_raw):
            product.chart_of_accounts = None

        product.save()

    # Delete removed products in BOTH modes. Previously gated on
    # `consolidate=False` so a user in consolidate mode could remove rows
    # from the individual list but the DB kept them — reload showed stale
    # rows. Consolidate view now derives from `consolidated_products`, not
    # the individual list, so pruning here is safe.
    # Safety: in consolidate mode the FE may hold aggregated rows in
    # its line state; saving in that state used to wipe every real
    # individual product because none of the fake-ids matched.
    is_consolidate_view_only = (
        getattr(analyzed_bill, 'consolidate', False)
        and existing_products
        and not (updated_product_ids & set(existing_products.keys()))
    )
    if is_consolidate_view_only:
        logger.info(
            "Skipping individual-product delete on %s bill %s — payload "
            "appears to be from the consolidated view (no incoming id matches).",
            feed.kind, analyzed_bill.id,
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
            logger.info(
                "Deleting %s product %s: %s",
                feed.kind, product.id, product.item_details or 'Unknown',
            )
            product.delete()
        # A line change invalidates the consolidated aggregation — wipe it
        # so the next reload does not surface stale consolidated rows.
        stale_consolidated = feed.consolidated_model.objects.filter(
            **{feed.fk_name: analyzed_bill},
        )
        if stale_consolidated.exists():
            stale_count = stale_consolidated.count()
            stale_consolidated.delete()
            logger.info(
                f"Wiped {stale_count} stale consolidated rows after line change"
            )
    
    logger.info(
        "%s product update summary: %s updated, %s created, %s deleted "
        "(consolidate mode: %s)",
        feed.label, len(updated_product_ids),
        len(items or []) - len(updated_product_ids), deletion_count,
        getattr(analyzed_bill, 'consolidate', False),
    )

    learn_journal_party_default(analyzed_bill, organization, feed)


def update_analyzed_journal_bill_data(analyzed_bill, analyzed_data, organization, feed):
    """Write the verify screen's corrections onto the analysed voucher."""
    from decimal import Decimal

    from django.core.exceptions import ValidationError as DjangoValidationError
    from django.db import transaction

    from apps.common.converters import to_decimal as _to_decimal
    from apps.common.utils import parse_bill_date
    from .helpers import (
        find_or_create_tally_tax_ledger, find_or_create_tally_vendor_ledger,
    )
    from ..models import Ledger
    from ..reverse_charge import (
        RCM_RATE_MARKER, rcm_choices_from_payload, sync_rcm_lines,
    )

    if not analyzed_data:
        return analyzed_bill

    analysed_model = feed.analysed_model
    if not isinstance(analyzed_bill, analysed_model):
        logger.error("Expected %s, got %s", analysed_model.__name__, type(analyzed_bill))
        raise ValueError(f"Invalid analyzed_bill type: {type(analyzed_bill)}")

    party_attr = feed.party_attr
    mode_attr = feed.mode_attr
    gst_line_model = feed.gst_line_model
    _by_bill = {feed.fk_name: analyzed_bill}

    with transaction.atomic():
        # The party on the other side of the money — picked from a
        # dropdown, so the UUID is authoritative. Not the Bank/Cash
        # ledger: that is the mode field below (Correction 26). Falls
        # back to a name lookup only for the legacy payload shape.
        party_id = analyzed_data.get(f'{party_attr}_id') or analyzed_data.get(party_attr)
        if party_id:
            try:
                setattr(analyzed_bill, party_attr, Ledger.objects.get(
                    id=party_id, organization=organization,
                ))
            except (Ledger.DoesNotExist, ValueError, DjangoValidationError):
                logger.warning(
                    "%s verify: submitted %s_id %s not found in org %s",
                    feed.label, party_attr, party_id, organization.id,
                )
        elif analyzed_data.get('name'):
            party_name = analyzed_data.get('name')
            if party_name and party_name != "No Ledger":
                party = find_or_create_tally_vendor_ledger(
                    party_name, {}, organization,
                    default_parent_name=None, create_default_parent=False,
                )
                if party:
                    setattr(analyzed_bill, party_attr, party)

        # The Bank/Cash ledger the money actually moves through
        # (Correction 26). The dropdown is scoped on the frontend, but
        # any org ledger is accepted here — the FE-picked UUID is
        # trusted, same as the party above.
        if mode_attr and f'{mode_attr}_id' in analyzed_data:
            mode_id = analyzed_data.get(f'{mode_attr}_id')
            if mode_id:
                try:
                    setattr(analyzed_bill, mode_attr, Ledger.objects.get(
                        id=mode_id, organization=organization,
                    ))
                except (Ledger.DoesNotExist, ValueError, DjangoValidationError):
                    logger.warning(
                        "%s verify: submitted %s_id %s not found in org %s",
                        feed.label, mode_attr, mode_id, organization.id,
                    )
            else:
                setattr(analyzed_bill, mode_attr, None)

        if f'{party_attr}_debit_or_credit' in analyzed_data:
            setattr(analyzed_bill, f'{party_attr}_debit_or_credit',
                    analyzed_data[f'{party_attr}_debit_or_credit'])

        if f'{party_attr}_amount' in analyzed_data:
            setattr(analyzed_bill, f'{party_attr}_amount',
                    _to_decimal(analyzed_data[f'{party_attr}_amount']))

        # Update bill details - handle flattened structure
        if 'voucher' in analyzed_data:
            analyzed_bill.voucher = analyzed_data['voucher']
        if 'bill_no' in analyzed_data:
            analyzed_bill.bill_no = analyzed_data['bill_no']
        if 'bill_date' in analyzed_data:
            # Parse date string (format: "31-12-2023")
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
            # Empty string / null = explicit clear from the FE.
            raw_due = analyzed_data['due_date']
            if raw_due in (None, ''):
                analyzed_bill.due_date = None
            else:
                due_date = parse_bill_date(raw_due)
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
                    ledger = resolve_journal_tax_ledger(block, tax_type, organization)
                    if ledger is not None:
                        setattr(analyzed_bill, fk_field, ledger)
                    elif is_blank_ledger(block.get('ledger')) and not block.get('ledger_id'):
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

            tds_block = taxes_data.get('tds')
            if (feed.has_tcs and isinstance(tds_block, dict)
                    and tds_block.get('type') in ("TDS", "TCS")):
                analyzed_bill.tds_tcs_type = tds_block['type']
                analyzed_bill.tcs_rate = (
                    _to_decimal(tds_block.get('rate'))
                    if tds_block['type'] == "TCS" else None
                )

        # Reverse charge is a property of the bill, not of any one tax
        # line. Only honoured when the key is present, so a client that
        # does not know about it cannot switch it off by omission. RCM is
        # a purchase-side mechanism and the receipt model has no such
        # column, hence the feed flag.
        if feed.has_reverse_charge:
            if 'is_reverse_charge' in analyzed_data:
                analyzed_bill.is_reverse_charge = bool(
                    analyzed_data.get('is_reverse_charge'))
            if 'input_not_eligible' in analyzed_data:
                analyzed_bill.input_not_eligible = bool(
                    analyzed_data.get('input_not_eligible'))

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
            gst_line_model.objects.filter(**_by_bill).delete()

            for entry in gst_lines_payload:
                if not isinstance(entry, dict):
                    continue
                # Liability rows are derived, not entered. The UI shows
                # them and so sends them back; recreating them here
                # would turn each into an input line and double the
                # credit on the next pass.
                if (feed.has_reverse_charge
                        and str(entry.get('rate') or '').startswith(RCM_RATE_MARKER)):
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
                        ledger = find_or_create_tally_tax_ledger(
                            str(ledger_id), tax_type, organization,
                        )
                dc = (entry.get('debit_or_credit') or feed.line_side).lower().strip()
                if dc not in ('debit', 'credit'):
                    dc = feed.line_side

                gst_line_model.objects.create(
                    organization=organization,
                    rate=(entry.get('rate') or '').strip(),
                    tax_type=tax_type,
                    amount=amount,
                    ledger=ledger,
                    debit_or_credit=dc,
                    **_by_bill,
                )

            # Roll up the gst_lines into the deprecated bill-level
            # cgst/sgst/igst fields so legacy code paths still see a
            # consistent value during the transition window.
            gst_lines_qs = gst_line_model.objects.filter(**_by_bill)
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

        # Reverse charge, after any rollup above so the bill-level totals
        # count the input side once rather than twice. Run even when the
        # save omits ``gst_lines`` — it reads the stored rows, so the flag
        # and the liability rows cannot drift apart.
        if feed.has_reverse_charge:
            sync_rcm_lines(
                analyzed_bill, organization,
                chosen=rcm_choices_from_payload(gst_lines_payload, organization),
            )

        # Determine GST type — bill-level first, gst_lines fallback.
        _bill_igst = analyzed_bill.igst or 0
        _bill_cgst = analyzed_bill.cgst or 0
        _bill_sgst = analyzed_bill.sgst or 0
        if _bill_igst > 0:
            analyzed_bill.gst_type = analysed_model.GSTType.IGST
        elif _bill_cgst > 0 or _bill_sgst > 0:
            analyzed_bill.gst_type = analysed_model.GSTType.CGST_SGST
        else:
            try:
                _lines = gst_line_model.objects.filter(**_by_bill)
                _line_igst = sum((ln.amount or Decimal('0')) for ln in _lines if ln.tax_type == 'IGST')
                _line_cgst = sum((ln.amount or Decimal('0')) for ln in _lines if ln.tax_type == 'CGST')
                _line_sgst = sum((ln.amount or Decimal('0')) for ln in _lines if ln.tax_type == 'SGST')
            except Exception:
                _line_igst = _line_cgst = _line_sgst = Decimal('0')
            if _line_igst > 0:
                analyzed_bill.gst_type = analysed_model.GSTType.IGST
            elif _line_cgst > 0 or _line_sgst > 0:
                analyzed_bill.gst_type = analysed_model.GSTType.CGST_SGST
            else:
                analyzed_bill.gst_type = analysed_model.GSTType.UNKNOWN

        # Save the analyzed bill
        analyzed_bill.save(skip_validation=True)

        # Handle consolidation flag first to determine which data to process
        consolidate_flag = analyzed_data.get('consolidate', False)
        if consolidate_flag != getattr(analyzed_bill, 'consolidate', False):
            analyzed_bill.consolidate = consolidate_flag
            analyzed_bill.save()

        if consolidate_flag:
            # CONSOLIDATED MODE: Handle consolidate_prod array
            logger.info("Processing in consolidated products mode")
            consolidate_prod_array = analyzed_data.get('consolidate_prod', [])
            
            if consolidate_prod_array:
                try:
                    # Clear existing consolidated products to prevent duplicates
                    existing_consolidated = feed.consolidated_model.objects.filter(**_by_bill)
                    if existing_consolidated.exists():
                        existing_count = existing_consolidated.count()
                        existing_consolidated.delete()
                        logger.info(f"Deleted {existing_count} existing consolidated products before creating new ones")

                    # Create new consolidated products from payload
                    for idx, consolidated_data in enumerate(consolidate_prod_array):
                        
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
                        if chart_ledger is None and chart_raw and not is_blank_ledger(chart_raw):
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
                        feed.consolidated_model.objects.create(
                            organization=organization,
                            item_details=consolidated_data.get(
                                'item_details',
                                f'Consolidated {feed.kind} from verification'),
                            amount=_to_decimal(consolidated_data.get('amount', 0)),
                            debit_or_credit=consolidated_data.get(
                                'debit_or_credit', feed.line_side),
                            chart_of_accounts=chart_ledger,
                            original_entries_count=consolidated_data.get(
                                'original_entries_count', 1),
                            consolidation_notes='Created from frontend verification',
                            **_by_bill,
                        )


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
            # INDIVIDUAL PRODUCTS MODE
            logger.info("Processing in individual products mode")
            items = analyzed_data.get(feed.items_key, [])

            if items:
                update_analyzed_journal_products(
                    analyzed_bill, items, organization, feed,
                )

                # Keep any existing consolidated products for layout switching support
                existing_consolidated_products = analyzed_bill.consolidated_products.all()
                if existing_consolidated_products.exists():
                    logger.info(f"✅ PRESERVED {existing_consolidated_products.count()} consolidated products (layout switching support)")
                    # Consolidated products are preserved for layout flexibility

        return analyzed_bill


def journal_bills_sync_list(request, org_id, feed):
    """The XML feed the Tally TCP bridge collects for one journal feed."""
    from django.http import HttpResponse

    from apps.common.services.forex import convert_sync_payload_to_inr
    from apps.common.utils import get_organization_from_request

    organization = get_organization_from_request(request, org_id)
    if not organization:
        return _org_denied(org_id)

    related = ['selected_bill', feed.party_attr, 'igst_taxes', 'cgst_taxes', 'sgst_taxes']
    if feed.mode_attr:
        related.insert(2, feed.mode_attr)

    # Verified and sent, but not yet confirmed by Tally's own callback.
    analyzed_bills = feed.analysed_model.objects.filter(
        organization=organization,
        selected_bill__status=feed.bill_model.BillStatus.SYNCED,
        selected_bill__tally_synced=False,
        # Never hand a trashed bill to the Tally TCP bridge.
        selected_bill__is_deleted=False,
    ).select_related(*related).prefetch_related(
        'products__chart_of_accounts',
        'consolidated_products__chart_of_accounts',
        'gst_lines__ledger',
    ).order_by('-created_at')[:SYNC_FEED_MAX_BILLS]

    bills_data = []
    skipped = []
    for analyzed_bill in analyzed_bills:
        try:
            sync_data = feed.sync_payload(analyzed_bill, organization)
        except ValueError as ve:
            # A missing line ledger, or a voucher that does not balance.
            # Skipped rather than shipped broken; the detail page surfaces
            # the same error when the operator syncs it by hand.
            skipped.append({"bill_no": analyzed_bill.bill_no, "reason": str(ve)})
            logger.warning(
                "Skipping %s bill %s from sync-list: %s",
                feed.kind, analyzed_bill.bill_no, ve,
            )
            continue
        # Amounts are stored in the currency written on the document;
        # Tally's connector only speaks INR. Converted here, at the edge,
        # using the rate frozen on the bill rather than a fresh one —
        # re-fetching would silently restate a voucher that has already
        # been posted. Pure value substitution: no tag is added, removed
        # or reordered, and an INR bill (rate 1) passes through untouched.
        convert_sync_payload_to_inr(sync_data["data"], analyzed_bill.exchange_rate)
        bills_data.append(sync_data["data"])
    if skipped:
        logger.info(
            "%s sync-list skipped %d bill(s): %s", feed.label, len(skipped), skipped)

    # Tally TCP/TDL consumes XML natively (see vendor_bills.py for the
    # reasoning). These payloads have the same shape as a journal
    # voucher — only ``voucher_type`` differs — so the downstream TCP
    # routes the same ``<ledgers>`` collection.
    return HttpResponse(
        _sync_data_to_xml(bills_data),
        content_type='application/xml; charset=utf-8',
    )


def sync_journal_bill(request, org_id, feed):
    """Mark one verified journal voucher as sent to Tally."""
    from apps.common.services import approval as approval_service
    from apps.common.utils import get_organization_from_request
    from .bill_sync_guard import find_pending_masters

    label = feed.label
    kind = feed.kind

    serializer = feed.sync_request_serializer(data=request.data)
    if not serializer.is_valid():
        return Response({
            'error': 'Invalid Sync Request',
            'message': f'The {kind} bill sync request data is invalid. Please ensure the bill_id is provided and valid.',
            'details': serializer.errors,
            'error_code': 'INVALID_EXPENSE_SYNC_REQUEST'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    bill_id = serializer.validated_data['bill_id']
    organization = get_organization_from_request(request, org_id)

    try:
        bill = feed.bill_model.objects.alive().get(id=bill_id, organization=organization)
        blocked = approval_service.gate_sync(bill, organization)
        if blocked:
            message, code = blocked
            return Response({
                'error': 'Approval Required',
                'message': message,
                'error_code': code,
            }, status=status.HTTP_409_CONFLICT)
        analyzed_bill = feed.analysed_model.objects.get(selected_bill=bill)
    except (feed.bill_model.DoesNotExist, feed.analysed_model.DoesNotExist):
        return Response({
            'error': f'{label} Bill or Analysis Data Not Found',
            'message': f'{label} bill with ID {bill_id} or its analyzed data not found. Please ensure the {kind} bill exists and has been analyzed.',
            'error_code': 'EXPENSE_BILL_OR_ANALYSIS_NOT_FOUND'
        }, status=status.HTTP_404_NOT_FOUND)

    if bill.status != feed.bill_model.BillStatus.VERIFIED:
        return Response({
            'error': f'{label} Bill Not Ready for Sync',
            'message': f'{label} bill must be in "Verified" status to sync with Tally. Current status: {bill.status}. Please verify the {kind} bill first.',
            'current_status': bill.status,
            'required_status': 'Verified',
            'error_code': 'EXPENSE_BILL_NOT_VERIFIED'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    party_attr = feed.party_attr
    if getattr(analyzed_bill, party_attr) is None:
        return Response({
            'error': f'{party_attr.capitalize()} Not Selected',
            'message': f'This {kind} has no {party_attr.capitalize()} ledger picked. Select one before syncing to Tally.',
            'error_code': f'{party_attr.upper()}_MISSING',
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # The Bank/Cash ledger is required too — the sync XML posts its
    # Bank/Cash entry using it (Correction 26).
    if feed.mode_attr and getattr(analyzed_bill, feed.mode_attr) is None:
        return Response({
            'error': f'{label} Mode Not Selected',
            'message': f'This {kind} has no {label} Mode (Bank/Cash) ledger picked. Select one before syncing to Tally.',
            'error_code': f'{feed.mode_attr.upper()}_MISSING',
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # Master-sync check is advisory (see vendor_bills.py note).
    pending_masters = find_pending_masters(analyzed_bill)

    # Pre-flight the feed's own builder before anything is marked Synced.
    #
    # Two builders exist per voucher type and they do not validate the
    # same things: this endpoint uses the detail-page body while the
    # ``sync_bills`` feed Tally actually collects uses the sync payload,
    # and only the latter refuses an unbalanced voucher. So a voucher
    # could be marked Synced here, show as Synced on screen for ever,
    # and be silently dropped from every feed the TCP bridge read — the
    # skip is logged server-side and says nothing to the operator.
    # Observed on a payment and a receipt voucher whose debits and
    # credits did not agree.
    #
    # Running it here changes no payload: it is the same function the
    # feed calls, and its result is discarded. It only moves the refusal
    # to the moment the person clicks Sync.
    try:
        feed.sync_payload(analyzed_bill, organization)
    except ValueError as ve:
        return Response({
            'error': 'Voucher Cannot Be Posted',
            'message': str(ve),
            'error_code': 'SYNC_PAYLOAD_INVALID',
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    try:
        sync_data = feed.structured_data(analyzed_bill, organization)

        # Reset sync flags on every fresh attempt so the Tally Sync
        # Status modal does not show a stale error from the last try.
        bill.status = feed.bill_model.BillStatus.SYNCED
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
        response = {
            "bill_id": str(bill_id),
            "status": "Synced",
            "tally_sync_status": tally_state,
            "pending_masters": pending_masters,
            "pending_masters_count": len(pending_masters),
            "sync_data": sync_data,
        }

        try:
            response["external_sync"] = journal_sync_external_handler(
                sync_data, org_id, organization, feed,
            )
            response["message"] = (
                f"{label} bill queued for Tally sync"
                if tally_state == "pending_tally"
                else f"{label} bill synced to Tally"
            )
        except Exception as sync_error:
            logger.warning(
                "External %s sync failed but bill status updated: %s",
                kind, sync_error,
            )
            response["message"] = (
                f"{label} bill queued for Tally sync (external handler failed)"
            )
            response["external_sync_error"] = str(sync_error)

        return Response(response, status=status.HTTP_200_OK)

    except Exception as e:
        logger.error("%s bill sync failed: %s", label, e)
        return Response({
            'error': f'{label} Bill Sync Failed',
            'message': f'The {kind} bill sync process encountered an error. This could be due to Tally system connectivity issues or invalid {kind} data. Please verify your data and try again.',
            'details': str(e),
            'error_code': 'EXPENSE_SYNC_FAILED'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def find_journal_party_ledger(company_name, organization, party_gst=None):
    """The party ledger a document's own name resolves to."""
    from .helpers import find_tally_vendor_ledger
    return find_tally_vendor_ledger(
        company_name, organization, vendor_gst=party_gst,
        use_config_threshold=True, gst_search_scope='all',
        fallback_all_ledgers=True,
    )
