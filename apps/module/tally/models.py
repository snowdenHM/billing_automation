# apps/module/tally/models.py
from __future__ import annotations

import re
import uuid
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from django.db.models import Q

from apps.organizations.models import Organization
from apps.common.bill_naming import (
    NAME_UNIQUENESS_ENFORCED_FROM,
    save_with_unique_name,
)
from apps.common.forex_fields import ForeignCurrencyMixin
from apps.common.models import TrashableMixin
from apps.common.validators import (
    bill_upload_path,
    validate_bill_file_size,
    validate_file_extension,
)

# Constraint names are referenced both by Meta and by the retry logic (which
# matches them against the IntegrityError message), so they live in one place.
UNIQUE_TALLY_VENDOR_BILL_NAME = "uniq_tally_vendorbill_org_name"
UNIQUE_TALLY_EXPENSE_BILL_NAME = "uniq_tally_expensebill_org_name"
UNIQUE_TALLY_PAYMENT_BILL_NAME = "uniq_tally_paymentbill_org_name"
UNIQUE_TALLY_SALES_BILL_NAME = "uniq_tally_salesbill_org_name"
UNIQUE_TALLY_RECEIPT_BILL_NAME = "uniq_tally_receiptbill_org_name"


# -----------------------------
# Helpers / Base
# -----------------------------


class BaseOrgModel(models.Model):
    """
    Common base for all Tally models. Scopes records to an Organization.
    """
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="tally_%(class)ss",
    )

    class Meta:
        abstract = True


def _pick_round_off_ledger(organization, slot="round_off_ledger"):
    """Return a Ledger to use as the Round Off ledger for the given org.

    Strategy:
      0. The ledger the operator mapped under Additional Adjustments for
         this side of the books — `TallyConfig.round_off_ledger`, or
         `..._sales` on a sales-side voucher. This is the saved mapping
         and it wins. The other side's slot is never borrowed: the setup
         page offers a Purchase column and a Sales column precisely
         because one ledger cannot be right for both, so an operator who
         filled only the Purchase column used to watch that ledger land
         on every sales voucher and receipt.
      1. A ledger named for rounding under one of
         `TallyConfig.round_off_parents`.
      2. A ledger named for rounding anywhere in the organisation.
      3. Otherwise return None — the caller leaves round_off_taxes blank.

    Steps 1 and 2 ask for the name because the group alone says nothing:
    a stock config is seeded with "Indirect Expenses" in that slot, so
    every organisation looks like it mapped a group without touching the
    setup page, and the scan used to return whatever sat first there
    alphabetically — "Office Rent" on one real chart. That is the reason
    `_pick_adjustment_ledger` has no group scan at all.

    Step 0 is the fix for "mapping already saved for round off but system
    didn't pick that": only the parent GROUP was ever read, and the first
    ledger under it in alphabetical order was taken — on a setup whose
    Indirect Expenses begin with "Office Rent", every bill was stamped
    with Office Rent while the mapping said Round Off and was read by
    nothing.
    """
    if organization is None:
        return None
    try:
        config = TallyConfig.objects.filter(organization=organization).first()
        if config:
            mapped = getattr(config, slot, None)
            if mapped is not None and mapped.organization_id == organization.id:
                return mapped
            parents = config.round_off_parents.all()
            if parents.exists():
                ledger = (
                    Ledger.objects
                    .filter(
                        organization=organization, parent__in=parents,
                        name__icontains='round',
                    )
                    .order_by('name')
                    .first()
                )
                if ledger:
                    return ledger
        return (
            Ledger.objects
            .filter(organization=organization, name__icontains='round')
            .order_by('name')
            .first()
        )
    except Exception:
        return None




def _pick_adjustment_ledger(organization, kind, sales_side=False):
    """The ledger a discount, cess or freight amount posts to.

    Same shape as ``_pick_round_off_ledger`` and for the same reason: the
    setup page saves ``discount_ledger`` / ``cess_ledger`` /
    ``freight_ledger`` (and their ``_sales`` twins) and nothing read them.
    An amount with no ledger went into the sync XML as a ledger literally
    named "No Tax Ledger".

    Only this side's explicit mapping is read. There is deliberately no scan of
    the parent group: a new config is seeded with "Indirect Expenses" for
    all three, and the first ledger there alphabetically is whatever the
    org happens to have — a cess amount came out stamped "Discount
    Allowed". That is the round-off bug over again. Unmapped stays
    unmapped and stays visible.
    """
    if organization is None:
        return None
    try:
        config = TallyConfig.objects.filter(organization=organization).first()
        if config is None:
            return None
        # This side's slot only. The sales slot used to fall through to
        # the purchase one, which put the supplier-side ledger on every
        # sales voucher of an org that had filled just the Purchase
        # column — the one thing the two columns exist to prevent.
        field = f"{kind}_ledger_sales" if sales_side else f"{kind}_ledger"
        mapped = getattr(config, field, None)
        if mapped is not None and mapped.organization_id == organization.id:
            return mapped
        return None
    except Exception:
        return None

def _settle_round_off(gap, stated, threshold, keep_printed=False):
    """The round off to post, given the gap the voucher has to close.

    *stated* is the figure already on the bill: read off the invoice, or
    entered by the operator.

    * A gap under *threshold* is rounding, and the gap itself is used.
    * A larger gap is used only when *stated* is exactly that figure. The
      invoice prints it, or a person entered it, and it closes the bill.
    * Otherwise something else on the bill is wrong. The round off stays
      at zero — except straight after analysis (*keep_printed*), when the
      figure the invoice prints is kept. The difference still shows, and
      the operator corrects the line that caused it.
    """
    from decimal import Decimal as _D

    stated = stated or _D("0")
    if abs(gap) < threshold:
        return gap
    if stated and stated == gap:
        return gap
    if keep_printed and stated:
        # The minus sign is the part most often misread.
        return gap if abs(stated) == abs(gap) else stated
    return _D("0")


def _invoice_round_off(bill, *, gst_in_total=True):
    """What is left between a purchase or sales bill's rows and its total.

    The same sum the voucher screen shows: a discount given on a line
    comes off, and under reverse charge the supplier did not bill the GST.
    """
    from decimal import Decimal as _D

    zero = _D("0")
    lines = zero
    if bill.pk:
        for product in bill.products.all():
            lines += (product.amount or zero) - abs(product.discount or zero)
    expected = (
        lines + (bill.cess or zero) + (bill.discount or zero)
        + (bill.freight or zero)
    )
    if gst_in_total:
        expected += (
            (bill.igst or zero) + (bill.cgst or zero) + (bill.sgst or zero)
        )
    return ((bill.total or zero) - expected).quantize(_D("0.01"))


def set_printed_round_off(bill, value, line_side):
    """Put the round off an invoice prints onto a journal-shaped voucher.

    A positive figure adds to the total, so it sits with the lines; a
    negative one sits opposite them.
    """
    from decimal import Decimal as _D

    value = value or _D("0")
    other = (
        bill.DebitCredit.CREDIT if line_side == bill.DebitCredit.DEBIT
        else bill.DebitCredit.DEBIT
    )
    bill.round_off = abs(value)
    if value:
        bill.round_off_debit_or_credit = line_side if value > 0 else other


def _journal_round_off(bill, party_amount_field, party_dc_field, save=True,
                       keep_printed=False):
    """Round off a journal-shaped voucher: expense, payment, receipt.

    These three balance by sides rather than by a running total, and the
    rule used to be simply ``DEBIT total - CREDIT total``. On a voucher
    whose party row is derived from the lines that residual is zero by
    construction — the party amount is computed as whatever balances the
    lines, so it balances the lines — and the round off could never fire.
    An operator watched "Round Off (auto)" sit at 0.00 beside a stated
    difference of 0.03 and no way to clear it.

    What the two numbers actually are:

    * ``abs(net)`` — what the lines and taxes add up to, which is what
      the party row gets set to automatically.
    * ``bill.total`` — what the bill itself prints.

    The round off is the gap between them, which is the same thing the
    vendor and sales vouchers have always computed. The party row is
    moved onto the printed figure and the round off carries the
    remainder, so the voucher both balances and agrees with the document.

    Only inside ``ROUND_OFF_THRESHOLD`` (₹1), or when the bill already
    states a round off of exactly that size (see ``_settle_round_off``).
    Any other gap is an extraction or entry error, not rounding, and must
    stay visible rather than be papered over by a round-off line — so it
    falls back to the old side-balance rule and changes nothing.
    """
    from decimal import Decimal as _D

    debit = bill.DebitCredit.DEBIT
    credit = bill.DebitCredit.CREDIT

    def _rows(include_party, include_tds=True):
        rows = []
        if bill.pk:
            for product in bill.products.all():
                rows.append((product.amount or _D("0"), product.debit_or_credit))
        rows.extend([
            (bill.igst, bill.igst_debit_or_credit),
            (bill.cgst, bill.cgst_debit_or_credit),
            (bill.sgst, bill.sgst_debit_or_credit),
        ])
        if include_tds:
            rows.append((bill.tds, bill.tds_debit_or_credit))
        rows.append(
            (bill.other_adjustment, bill.other_adjustment_debit_or_credit)
        )
        if include_party:
            rows.append((
                getattr(bill, party_amount_field),
                getattr(bill, party_dc_field),
            ))
        return rows

    def _side_total(rows, side):
        return sum(
            (amount for amount, dc in rows if dc == side and amount),
            _D("0"),
        )

    def _apply(amount, side):
        bill.round_off = amount
        if amount:
            bill.round_off_debit_or_credit = side
            if not bill.round_off_taxes_id:
                org = getattr(bill, "organization", None) if bill.organization_id else None
                # A receipt is money coming in, so it reads the sales-side
                # mapping; an expense or a payment reads the purchase one.
                slot = (
                    "round_off_ledger_sales"
                    if "Receipt" in type(bill).__name__
                    else "round_off_ledger"
                )
                bill.round_off_taxes = _pick_round_off_ledger(org, slot=slot)
        if save:
            bill.save(
                skip_validation=True,
                update_fields=[
                    "round_off", "round_off_debit_or_credit", "round_off_taxes",
                    # The party's SIDE as well as its amount. Leaving the
                    # side out meant the branch below could move the party
                    # row to the other side and have that silently thrown
                    # away on save — the column kept its default, and a
                    # voucher whose lines sit on the debit side came out
                    # of the exercise unbalanced. It only looked correct
                    # because the default happened to match the commoner
                    # arrangement.
                    party_amount_field, party_dc_field,
                ],
            )
        return bill.round_off

    # Debit positive, credit negative: the direction _settle_round_off
    # compares in.
    stated = bill.round_off or _D("0")
    if bill.round_off_debit_or_credit == credit:
        stated = -stated

    printed = bill.total or _D("0")
    without_party = _rows(include_party=False)
    net = (
        _side_total(without_party, debit) - _side_total(without_party, credit)
    ).quantize(_D("0.01"))

    if printed > 0 and net != _D("0"):
        # What the party row has to be for the voucher to balance, and
        # the side it sits on.
        required = abs(net)
        party_side = credit if net > 0 else debit

        # The printed total is the document's own figure, and the party
        # row is not that figure whenever tax was withheld at source:
        # the party settles the invoice LESS the TDS. Comparing the two
        # directly produced a residual equal to the whole TDS — ₹899.91
        # on a real receipt — which sails past the ₹1 threshold, so the
        # round off never fired on any voucher carrying TDS. That is the
        # "Round Off (auto) stays 0.00 beside a difference of 0.09" the
        # operator sees. Compare like with like: the same rows without
        # the withholding add up to what the document prints.
        # TCS is the opposite: the supplier adds it to the invoice, so it
        # is part of what the document prints.
        without_tds = _rows(
            include_party=False,
            include_tds=getattr(bill, "tds_tcs_type", "TDS") == "TCS",
        )
        invoice_equivalent = abs(
            (
                _side_total(without_tds, debit)
                - _side_total(without_tds, credit)
            ).quantize(_D("0.01"))
        )
        residual = (invoice_equivalent - printed).quantize(_D("0.01"))

        # The entry that closes the gap, on the side it has to sit.
        needed = residual if party_side == debit else -residual
        settled = _settle_round_off(
            needed, stated, bill.ROUND_OFF_THRESHOLD, keep_printed,
        )
        if residual != _D("0") and settled == needed:
            # Move the party row by the same amount the lines are out
            # by. The gap between the party figure and the invoice
            # figure is the TDS, a constant, so shifting one shifts the
            # other equally and the voucher still balances.
            setattr(bill, party_amount_field, (required - residual).quantize(_D("0.01")))
            setattr(bill, party_dc_field, party_side)
            return _apply(abs(residual), party_side if residual > 0 else (
                debit if party_side == credit else credit
            ))

        if residual == _D("0"):
            return _apply(_D("0"), None)

        if keep_printed and settled:
            return _apply(abs(settled), debit if settled > 0 else credit)

    # No printed total to work against, or the gap is too large to be
    # rounding: the original side-balance rule, unchanged.
    with_party = _rows(include_party=True)
    residual = (
        _side_total(with_party, debit) - _side_total(with_party, credit)
    ).quantize(_D("0.01"))

    settled = _settle_round_off(-residual, stated, bill.ROUND_OFF_THRESHOLD)
    if not settled:
        return _apply(_D("0"), None)
    return _apply(abs(settled), debit if settled > 0 else credit)


class ProcessingStage(models.TextChoices):
    """Where a bill is in the upload -> analysis pipeline.

    Exists so the bills list can show a truthful progress bar. The
    alternative was an indeterminate spinner, which tells the operator
    nothing and is why they kept pressing Analyse on rows that were
    already being worked on.

    The background task advances this; ``STAGE_PERCENT`` below maps each
    stage to the number the API hands the frontend, so the two cannot
    drift apart.

    NOTE: nothing but choices may live in this class body. ``TextChoices``
    turns every class attribute into a member, so a helper dict defined
    here becomes a "choice" whose value is the dict's repr — which is what
    triggered ``fields.E009: 'max_length' is too small to fit the longest
    value in 'choices' (98 characters)``. Keep helpers at module level.
    """

    QUEUED = "queued", "Queued"
    SCREENING = "screening", "Checking document"
    ANALYSING = "analysing", "Reading bill"
    DUPLICATE_CHECK = "duplicate_check", "Checking duplicates"
    DONE = "done", "Done"
    FAILED = "failed", "Failed"


# Stage -> progress percentage for the list UI.
#
# Deliberately not linear: screening is one model call, analysis is the
# long one. Spacing the steps this way keeps the bar from parking at a
# single number for most of the wait.
# Keyed on ``.value`` — plain strings, exactly what the column stores and
# what the serializer looks up. Keying on the members themselves happens to
# work (a str-mixin enum hashes as its value) but relies on a subtlety no
# reader should have to verify.
STAGE_PERCENT = {
    ProcessingStage.QUEUED.value: 5,
    ProcessingStage.SCREENING.value: 20,
    ProcessingStage.ANALYSING.value: 55,
    ProcessingStage.DUPLICATE_CHECK.value: 85,
    ProcessingStage.DONE.value: 100,
    ProcessingStage.FAILED.value: 100,
}


# -----------------------------
# Masters
# -----------------------------

class SyncSource(models.TextChoices):
    """Where the master record came from — decides sync direction."""
    TALLY = "tally", "Tally"           # Imported from Tally; already exists there.
    BILLMUNSHI = "billmunshi", "Billmunshi"  # User-created here; awaits sync to Tally.


class ParentLedger(BaseOrgModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    parent = models.CharField(max_length=255, blank=True, null=True)

    # Tally's "Nature of Group" — Assets, Liabilities, Income or
    # Expenses — imported alongside the group name. Blank for groups
    # that reached us before the import carried it, and for groups
    # created from Bill Munshi's own quick-add flow.
    nature = models.CharField(max_length=64, blank=True, default="", db_index=True)

    # Sync tracking (see docs/tally-master-sync.md).
    # ``source=tally`` records come from Tally imports and are already
    # in sync by definition; ``source=billmunshi`` records are created
    # via the quick-add flow and must be pushed to Tally.
    source = models.CharField(
        max_length=16,
        choices=SyncSource.choices,
        default=SyncSource.TALLY,
        db_index=True,
    )
    tally_synced = models.BooleanField(default=True, db_index=True)
    tally_sync_message = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)  # Fixed typo: was 'update_at'

    class Meta:
        verbose_name = "Parent Ledger"
        verbose_name_plural = "Parent Ledgers"

    def __str__(self) -> str:
        return self.parent or "ParentLedger"


class Ledger(BaseOrgModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    master_id = models.CharField(max_length=255, blank=True, null=True)
    alter_id = models.CharField(max_length=255, blank=True, null=True)
    name = models.CharField(max_length=255, blank=True, null=True)

    parent = models.ForeignKey(ParentLedger, on_delete=models.CASCADE, related_name="ledgers")
    alias = models.CharField(max_length=255, blank=True, null=True)
    opening_balance = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True,
                                          default=Decimal("0"))  # Fixed: was CharField
    gst_in = models.CharField(max_length=255, blank=True, null=True)
    company = models.CharField(max_length=255, blank=True, null=True)

    # Sync tracking (see docs/tally-master-sync.md).
    source = models.CharField(
        max_length=16,
        choices=SyncSource.choices,
        default=SyncSource.TALLY,
        db_index=True,
        help_text=(
            "``tally``: imported from Tally, already in sync. "
            "``billmunshi``: created via quick-add flow; sync pending."
        ),
    )
    tally_synced = models.BooleanField(
        default=True, db_index=True,
        help_text="True once Tally has confirmed the record exists on its side.",
    )
    tally_sync_message = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)  # Added missing timestamp
    updated_at = models.DateTimeField(auto_now=True)  # Added missing timestamp

    class Meta:
        verbose_name = "Ledger"
        verbose_name_plural = "Ledgers"
        # Ensure master_id is unique per organization
        constraints = [
            models.UniqueConstraint(
                fields=['master_id', 'organization'],
                name='unique_master_id_per_organization',
                condition=models.Q(master_id__isnull=False) & ~models.Q(master_id='')
            )
        ]

    def __str__(self) -> str:
        return self.name or "Ledger"


class StockItem(BaseOrgModel):
    """
    StockItem model to store stock item data from Tally
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    master_id = models.CharField(max_length=255, blank=True, null=True)
    alter_id = models.CharField(max_length=255, blank=True, null=True)
    name = models.CharField(max_length=255, blank=True, null=True)
    parent = models.CharField(max_length=255, blank=True, null=True)
    unit = models.CharField(max_length=100, blank=True, null=True)
    category = models.CharField(max_length=255, blank=True, null=True)
    gst_applicable = models.CharField(max_length=100, blank=True, null=True)
    # Explicit GST rate (e.g. "18%", "28%", "0%") — set when creating
    # via the BM quick-add flow. Tally uses this to pick the right HSN
    # / tax classification when the stock item is created on its side.
    gst_rate = models.CharField(max_length=20, blank=True, null=True)
    hsn_code = models.CharField(max_length=50, blank=True, null=True, db_index=True)
    item_code = models.CharField(max_length=255, blank=True, null=True)
    alias = models.CharField(max_length=255, blank=True, null=True)
    company = models.CharField(max_length=500, blank=True, null=True)

    # Sync tracking (see docs/tally-master-sync.md)
    source = models.CharField(
        max_length=16,
        choices=SyncSource.choices,
        default=SyncSource.TALLY,
        db_index=True,
    )
    tally_synced = models.BooleanField(default=True, db_index=True)
    tally_sync_message = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Stock Item"
        verbose_name_plural = "Stock Items"
        # Add unique constraint to prevent duplicates
        unique_together = ['organization', 'master_id', 'company']

    def __str__(self) -> str:
        return self.name or "StockItem"


class TallyConfig(BaseOrgModel):
    """
    User-defined mapping: which ParentLedger(s) represent IGST/CGST/SGST/Vendors/COA for an org.
    All fields are ManyToMany as requested.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    tally_product_allow_sync = models.BooleanField(default=False)
    # One GST group for all three taxes, asked for by the client: the
    # three separate groups were always set to the same thing (Duties &
    # Taxes) and the operator had to say it three times. The old three
    # stay as a fallback so an organisation that has not re-saved its
    # configuration keeps the scoping it has today.
    gst_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="gst_tally_configs",
        verbose_name="GST Parent Ledgers",
        db_table='tally_config_gst_parents'
    )
    # Purchase and expense accounts in one group, for the purchase bill
    # and the payment voucher. Same fallback rule as above.
    purchase_expense_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="purchase_expense_tally_configs",
        verbose_name="Purchase & Expense Parent Ledgers",
        db_table='tally_config_purchase_expense_parents'
    )
    # What a Journal entry's line items may post to.
    adhoc_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="adhoc_tally_configs",
        verbose_name="Adhoc Items Parent Ledgers",
        db_table='tally_config_adhoc_parents'
    )
    # What a Journal entry's Paid/Payable row may post to.
    balance_sheet_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="balance_sheet_tally_configs",
        verbose_name="Balance Sheet Items Parent Ledgers",
        db_table='tally_config_balance_sheet_parents'
    )
    igst_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="igst_tally_configs",
        verbose_name="IGST Parent Ledgers",
        db_table='tally_config_igst_parents'
    )
    cgst_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="cgst_tally_configs",
        verbose_name="CGST Parent Ledgers",
        db_table='tally_config_cgst_parents'
    )
    sgst_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="sgst_tally_configs",
        verbose_name="SGST Parent Ledgers",
        db_table='tally_config_sgst_parents'
    )
    vendor_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="vendor_tally_configs",
        verbose_name="Vendor Parent Ledgers",
        db_table='tally_config_vendor_parents'
    )
    # Sales side. Separate groups rather than reusing the vendor ones:
    # on a sales invoice the party is a debtor and the line ledger is a
    # sales account, and an operator offered the purchase accounts here
    # would post revenue to the wrong side of the books.
    customer_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="customer_tally_configs",
        verbose_name="Customer Parent Ledgers",
        db_table='tally_config_customer_parents'
    )
    sales_coa_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="sales_coa_tally_configs",
        verbose_name="Sales COA Parent Ledgers",
        db_table='tally_config_sales_coa_parents'
    )
    receipt_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="receipt_tally_configs",
        verbose_name="Receipt Parent Ledgers",
        db_table='tally_config_receipt_parents'
    )
    # Where the RCM liability sits. Separate from the ordinary GST
    # groups: the input-credit ledger and the payable ledger are
    # different accounts even though both live under Duties & Taxes,
    # and posting the liability to the credit ledger would cancel the
    # credit out.
    rcm_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="rcm_tally_configs",
        verbose_name="RCM Payable Parent Ledgers",
        db_table='tally_config_rcm_parents'
    )
    chart_of_accounts_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="coa_tally_configs",
        verbose_name="COA Parent Ledgers",
        db_table='tally_config_coa_parents'
    )
    chart_of_accounts_expense_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="expense_coa_tally_configs",
        verbose_name="Expense COA Parent Ledgers",
        db_table='tally_config_expense_coa_parents'
    )
    tds_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="tds_tally_configs",
        verbose_name="TDS Parent Ledgers",
        db_table='tally_config_tds_parents'
    )
    payment_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="payment_tally_configs",
        verbose_name="Payment Parent Ledgers",
        db_table='tally_config_payment_parents'
    )
    round_off_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="round_off_tally_configs",
        verbose_name="Round Off Parent Ledgers",
        help_text="Parent ledgers (typically 'Indirect Expenses') used to source the Round Off ledger.",
        db_table='tally_config_round_off_parents'
    )
    cess_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="cess_tally_configs",
        verbose_name="Cess Parent Ledgers",
        help_text="Parent ledgers (typically 'Indirect Expenses') used to source the Cess ledger.",
        db_table='tally_config_cess_parents'
    )
    discount_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="discount_tally_configs",
        verbose_name="Discount Parent Ledgers",
        help_text="Parent ledgers (typically 'Indirect Expenses') used to source the Discount ledger.",
        db_table='tally_config_discount_parents'
    )
    freight_parents = models.ManyToManyField(
        'ParentLedger',
        blank=True,
        related_name="freight_tally_configs",
        verbose_name="Freight Charges Parent Ledgers",
        help_text="Parent ledgers (typically 'Indirect Expenses') used to source the Freight Charges ledger.",
        db_table='tally_config_freight_parents'
    )

    # ------------------------------------------------------------------
    # Additional Adjustments Mapping — direct LEDGER pick per adjustment.
    # The *_parents M2Ms above pick candidate PARENT ledgers; those are
    # kept for backfill/import defaults. These FKs are what actually
    # gets stamped onto a bill on verify / sync, chosen from every
    # Ledger in the org (Chart of Accounts).
    # ------------------------------------------------------------------
    cess_ledger = models.ForeignKey(
        'Ledger', on_delete=models.SET_NULL,
        blank=True, null=True,
        related_name="cess_tally_configs",
        verbose_name="Cess ledger",
        help_text="Specific ledger applied when a bill has Cess.",
    )
    discount_ledger = models.ForeignKey(
        'Ledger', on_delete=models.SET_NULL,
        blank=True, null=True,
        related_name="discount_tally_configs",
        verbose_name="Discount ledger",
        help_text="Specific ledger applied when a bill has Discount.",
    )
    freight_ledger = models.ForeignKey(
        'Ledger', on_delete=models.SET_NULL,
        blank=True, null=True,
        related_name="freight_tally_configs_direct",
        verbose_name="Freight ledger",
        help_text="Specific ledger applied when a bill has Freight Charges.",
    )
    round_off_ledger = models.ForeignKey(
        'Ledger', on_delete=models.SET_NULL,
        blank=True, null=True,
        related_name="round_off_tally_configs",
        verbose_name="Round Off ledger",
        help_text="Specific ledger applied for Round Off entries.",
    )
    tds_ledger = models.ForeignKey(
        'Ledger', on_delete=models.SET_NULL,
        blank=True, null=True,
        related_name="tds_tally_configs",
        verbose_name="TDS ledger",
        help_text="Specific ledger applied when TDS is deducted.",
    )

    # ------------------------------------------------------------------
    # The sales-side twins.
    #
    # "Discount on purchases goes to one ledger and Discount on Sales
    # goes to another" — a discount a supplier gives us is income, a
    # discount we give a customer is an expense, and they are different
    # ledgers in every chart of accounts. One slot could only ever be
    # right for one side of the books.
    #
    # The five fields above keep their names and their meaning: they are
    # the PURCHASE side, which is what every existing organisation has
    # already configured. These are consulted for sales and receipt
    # vouchers, and fall back to the purchase ledger when unset, so an
    # organisation that has not filled them in behaves exactly as it
    # does today.
    # ------------------------------------------------------------------
    cess_ledger_sales = models.ForeignKey(
        'Ledger', on_delete=models.SET_NULL,
        blank=True, null=True,
        related_name="cess_sales_tally_configs",
        verbose_name="Cess ledger (sales)",
        help_text="Ledger applied when a SALES voucher has Cess.",
    )
    discount_ledger_sales = models.ForeignKey(
        'Ledger', on_delete=models.SET_NULL,
        blank=True, null=True,
        related_name="discount_sales_tally_configs",
        verbose_name="Discount ledger (sales)",
        help_text="Ledger applied when a SALES voucher has a Discount.",
    )
    freight_ledger_sales = models.ForeignKey(
        'Ledger', on_delete=models.SET_NULL,
        blank=True, null=True,
        related_name="freight_sales_tally_configs",
        verbose_name="Freight ledger (sales)",
        help_text="Ledger applied when a SALES voucher has Freight Charges.",
    )
    round_off_ledger_sales = models.ForeignKey(
        'Ledger', on_delete=models.SET_NULL,
        blank=True, null=True,
        related_name="round_off_sales_tally_configs",
        verbose_name="Round Off ledger (sales)",
        help_text="Ledger applied for Round Off on a SALES voucher.",
    )
    tds_ledger_sales = models.ForeignKey(
        'Ledger', on_delete=models.SET_NULL,
        blank=True, null=True,
        related_name="tds_sales_tally_configs",
        verbose_name="TDS ledger (sales)",
        help_text="Ledger applied when TDS is deducted on a SALES voucher.",
    )

    # ------------------------------------------------------------------
    # TCP bridge health check. The Tally TDL POSTs to
    # ``/api/v1/tally/org/<id>/health/ping/`` every 10 minutes; each hit
    # stamps ``last_tally_ping_at``. The frontend polls the paired
    # ``GET /health/`` endpoint and shows a green/red badge based on how
    # long ago the last ping arrived.
    # ------------------------------------------------------------------
    last_tally_ping_at = models.DateTimeField(
        blank=True, null=True,
        verbose_name="Last Tally TCP ping",
        help_text="Timestamp of the last health ping received from the Tally TCP bridge.",
    )

    class Meta:
        verbose_name = "Tally Configuration"
        verbose_name_plural = "Tally Configurations"

    def __str__(self) -> str:
        return f"TallyConfig · {self.organization.name}"


class GstRateLedgerMapping(BaseOrgModel):
    """
    Per-organization mapping of GST rate → CGST / SGST / IGST ledgers.

    Used for line-item level tax assignment on vendor bills with mixed GST rates.
    One row per (organization, rate). Standard rates (GST 2.0, from 22 Sep
    2025): 0, 5, 18, 40. Rows saved earlier for the old 12 / 28 slabs are
    kept so older bills at those rates still resolve their ledgers.
    """

    RATE_CHOICES = [
        (Decimal("0.00"), "0%"),
        # 0.25% and 3% are the bullion and precious-metal slabs. They are
        # not part of the four headline rates, so they were missing, and a
        # jeweller's bill had nowhere to map its tax ledgers.
        (Decimal("0.25"), "0.25%"),
        (Decimal("3.00"), "3%"),
        (Decimal("5.00"), "5%"),
        (Decimal("18.00"), "18%"),
        (Decimal("40.00"), "40%"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        help_text="GST rate as a percentage (e.g. 18.00 means 18%).",
    )
    cgst_ledger = models.ForeignKey(
        Ledger,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cgst_rate_mappings",
    )
    sgst_ledger = models.ForeignKey(
        Ledger,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sgst_rate_mappings",
    )
    igst_ledger = models.ForeignKey(
        Ledger,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="igst_rate_mappings",
    )

    # ------------------------------------------------------------------
    # Output (sales) ledgers.
    #
    # The three fields above are the INPUT side — the tax we pay on a
    # purchase, claimed as input credit. Tax we charge a customer is
    # output tax and posts to a different ledger entirely; a chart of
    # accounts carries both ("Input IGST 18%", "Output IGST 18%").
    #
    # Until now one slot per rate served both directions, so whichever
    # ledger an organisation picked was used for sales and purchases
    # alike. The amount came out right and the GST position did not,
    # which is the shape of error that reaches GSTR-1 without anything
    # on the voucher looking wrong.
    #
    # The existing columns keep their names and stay the input side, so
    # nothing an organisation has already configured changes meaning.
    # ------------------------------------------------------------------
    cgst_output_ledger = models.ForeignKey(
        Ledger,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cgst_output_rate_mappings",
        help_text="CGST ledger for sales (output tax) at this rate.",
    )
    sgst_output_ledger = models.ForeignKey(
        Ledger,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sgst_output_rate_mappings",
        help_text="SGST ledger for sales (output tax) at this rate.",
    )
    igst_output_ledger = models.ForeignKey(
        Ledger,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="igst_output_rate_mappings",
        help_text="IGST ledger for sales (output tax) at this rate.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "GST Rate Ledger Mapping"
        verbose_name_plural = "GST Rate Ledger Mappings"
        unique_together = (("organization", "rate"),)
        ordering = ["rate"]

    def __str__(self) -> str:
        return f"{self.organization.name} · {self.rate}%"


# ---------------------------------
# Vendor Bills (Upload + Analysed)
# ---------------------------------

class TallyVendorBill(BaseOrgModel, TrashableMixin):
    class BillStatus(models.TextChoices):
        DRAFT = "Draft", "Draft"
        ANALYSED = "Analysed", "Analysed"
        VERIFIED = "Verified", "Verified"
        SYNCED = "Synced", "Synced"

    class BillType(models.TextChoices):
        SINGLE = "Single Invoice/File", "Single Invoice/File"
        MULTI = "Multiple Invoice/File", "Multiple Invoice/File"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    bill_munshi_name = models.CharField(max_length=100, blank=True, null=True)  # Fixed: was billmunshiName
    file = models.FileField(upload_to=bill_upload_path, validators=[validate_file_extension, validate_bill_file_size])
    file_type = models.CharField(
        choices=BillType.choices, max_length=100, blank=True, null=True, default=BillType.SINGLE
    )
    analysed_data = models.JSONField(default=dict, blank=True, null=True)
    status = models.CharField(
        max_length=10, choices=BillStatus.choices, default=BillStatus.DRAFT, blank=True
    )
    process = models.BooleanField(default=False, help_text=("HAS-been-analysed flag: True once AI analysis has produced ``analysed_data`` and an ``analysed_headers`` row. Semantically means \"analysis done\", not \"currently processing\". For the in-progress state see ``is_processing``. Historical name — keep for backwards compat."))
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tally_vendor_bills",
        null=True,
        blank=True,
        help_text="User who uploaded this vendor bill"
    )

    # Duplicate tracking fields
    is_duplicate = models.BooleanField(default=False, help_text="Whether this bill is identified as a potential duplicate")
    duplicate_description = models.TextField(blank=True, null=True, help_text="Description of duplicate matches found")
    duplicate_score = models.FloatField(null=True, blank=True, help_text="Similarity score with duplicate bills (0-100)")
    duplicate_matched_bills = models.JSONField(default=list, blank=True, help_text="List of matched duplicate bill details")

    # Processing status fields
    is_processing = models.BooleanField(default=False, help_text="Whether this bill is currently being processed in background")
    processing_error = models.TextField(blank=True, null=True, help_text="Error message if processing failed")
    # Coarse progress for the upload -> analysis pipeline, so the list can
    # show a real progress bar instead of an indeterminate spinner. Written
    # by the background task as it moves between steps; see
    # STAGE_PERCENT for the mapping the API exposes.
    processing_stage = models.CharField(
        max_length=20,
        choices=ProcessingStage.choices,
        default=ProcessingStage.QUEUED,
        blank=True,
        help_text="Which step of background analysis this bill is on.",
    )
    job_id = models.CharField(max_length=100, blank=True, null=True, help_text="Background job ID for tracking")
    content_hash = models.CharField(
        max_length=64, blank=True, null=True, db_index=True,
        help_text="SHA-256 hex digest of the uploaded file for exact-duplicate detection",
    )

    # Tally sync status
    tally_synced = models.BooleanField(default=False, help_text="Whether this bill has been synced with Tally")
    tally_sync_message = models.TextField(blank=True, null=True, help_text="Message from Tally about sync result (success or error reason)")

    # Bill ownership and description
    bill_belong_your_org = models.BooleanField(default=False, help_text="Whether this bill belongs to your organization")
    description = models.TextField(blank=True, null=True, help_text="Description of the bill")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Tally Vendor Bill"
        verbose_name_plural = "Tally Vendor Bills"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "bill_munshi_name"],
                name=UNIQUE_TALLY_VENDOR_BILL_NAME,
                # Partial: historical rows keep their (sometimes duplicated) names.
                condition=Q(created_at__gte=NAME_UNIQUENESS_ENFORCED_FROM),
            ),
        ]

    def __str__(self) -> str:
        return self.bill_munshi_name or f"TallyVendorBill:{self.id}"

    def save(self, *args, **kwargs):
        """Autogenerate ``bill_munshi_name`` as ``YYYYMMDDTB00001`` if missing."""
        return save_with_unique_name(
            self,
            super().save,
            name_field="bill_munshi_name",
            code="TB",
            constraint=UNIQUE_TALLY_VENDOR_BILL_NAME,
            should_generate=not self.bill_munshi_name,
            args=args,
            kwargs=kwargs,
        )


class TallyVendorAnalyzedBill(BaseOrgModel, ForeignCurrencyMixin):
    class TaxType(models.TextChoices):
        TCS = "TCS", "is_tcs_tax"
        TDS = "TDS", "is_tds_tax"

    class GSTType(models.TextChoices):
        IGST = "IGST", "IGST"
        CGST_SGST = "CGST_SGST", "CGST+SGST"
        UNKNOWN = "Unknown", "Unknown"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    selected_bill = models.ForeignKey(
        TallyVendorBill, on_delete=models.CASCADE, blank=True, null=True, related_name="analysed_headers"
    )
    vendor = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True, related_name="vendor_tally_vendor_analysed_bills"
    )

    bill_no = models.CharField(max_length=50, blank=True, null=True)
    bill_date = models.DateField(blank=True, null=True)
    # Correction 2: the date the voucher is posted under in Tally, which
    # is not the date printed on the document. Tally builds the voucher
    # from this one, so it is sent in the sync payload beside bill_date.
    # Defaults to the day the bill was analysed rather than being left
    # blank, because a voucher with no date is one Tally will not take.
    voucher_date = models.DateField(blank=True, null=True)
    due_date = models.DateField(blank=True, null=True)

    total = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    igst = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    igst_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True, related_name="igst_tally_vendor_analysed_bills"
    )
    cgst = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    cgst_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True, related_name="cgst_tally_vendor_analysed_bills"
    )
    sgst = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    sgst_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True, related_name="sgst_tally_vendor_analysed_bills"
    )

    # ------------------------------------------------------------------
    # Reverse charge: where the LIABILITY sits.
    #
    # The three above are the input-credit ledgers — the tax we may
    # reclaim. Under reverse charge the same figure is also a debt owed
    # to the government, and that is a different account: posting it to
    # the input ledger would cancel the credit instead of recording the
    # debt.
    #
    # ``purchase_rcm_rows`` used to pick this ledger itself, from the
    # RCM parent group. That works when an organisation has exactly one
    # candidate per tax head and silently guesses when it has several,
    # and the operator had no way to say which. These hold their answer;
    # the automatic pick remains the fallback for anyone who has not
    # made one.
    # ------------------------------------------------------------------
    igst_rcm_taxes = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="igst_rcm_tally_vendor_analysed_bills",
        help_text="IGST RCM payable ledger — the liability side.",
    )
    cgst_rcm_taxes = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="cgst_rcm_tally_vendor_analysed_bills",
        help_text="CGST RCM payable ledger — the liability side.",
    )
    sgst_rcm_taxes = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="sgst_rcm_tally_vendor_analysed_bills",
        help_text="SGST RCM payable ledger — the liability side.",
    )

    # How the discount and freight relate to the taxable value.
    #
    # Default False on both, so every bill already in the database keeps
    # exactly the meaning it had: discount deducted after tax, freight
    # added after tax. Only a bill the extraction marks otherwise, or an
    # operator ticks, changes base.
    #
    # It matters because it changes the tax due. A trade discount shown
    # on the invoice is excluded from the taxable value under CGST
    # s.15(3)(a); freight charged on the invoice is included under
    # s.15(2)(c). Getting either wrong misstates input credit.
    # e-invoice identity, straight off the invoice. The IRN is the
    # government's own unique id for this document, so matching on it
    # makes duplicate detection exact for any e-invoiced bill instead of
    # relying on a content hash plus a fuzzy vendor/number/amount
    # comparison. Indexed because that is the only reason it is stored.
    # Reverse charge on a PURCHASE voucher.
    #
    # Under RCM the recipient pays the GST instead of the supplier, so
    # the same figure belongs on the voucher twice: once as input credit
    # (the ordinary GST rows) and once as the liability owed to the
    # government. For a trading business this is where most RCM lands —
    # s.9(3) goods and services arrive as a tax invoice stamped "Tax
    # payable under reverse charge", and that is a purchase, not a
    # journal.
    #
    # Off by default, so every bill already in the database and every
    # bill that is not reverse-charge behaves exactly as before.
    is_reverse_charge = models.BooleanField(
        default=False,
        verbose_name="Reverse charge (RCM)",
        help_text=(
            "ON: the GST on this bill is payable by us, not the supplier. "
            "Matching liability rows are added to the voucher alongside "
            "the input-credit rows."
        ),
    )
    irn = models.CharField(
        max_length=64, blank=True, default="", db_index=True,
        verbose_name="IRN",
        help_text="e-invoice reference number, as printed on the invoice.",
    )
    ack_no = models.CharField(
        max_length=32, blank=True, default="",
        verbose_name="Ack No.",
        help_text="e-invoice acknowledgement number.",
    )
    # Printed on the invoice precisely because it is not always the
    # buyer's registered state. Deriving inter-state from the two GSTINs
    # is usually right and silently wrong when it is not — and getting
    # it wrong swaps IGST for CGST+SGST across the whole voucher.
    place_of_supply = models.CharField(
        max_length=120, blank=True, default="",
        help_text="Place of supply as printed. Decides IGST vs CGST+SGST.",
    )
    discount_before_tax = models.BooleanField(
        default=False,
        verbose_name="Discount is deducted before GST",
        help_text=(
            "ON: GST is charged on (sub-total − discount). OFF: the "
            "discount comes off the total after tax."
        ),
    )
    freight_taxable = models.BooleanField(
        default=False,
        verbose_name="Freight is taxable",
        help_text=(
            "ON: freight is part of the value GST is charged on. OFF: it "
            "is added after tax."
        ),
    )
    # Input tax credit cannot be claimed on this bill. Only recorded for
    # now: nothing in the posting reads it.
    input_not_eligible = models.BooleanField(
        default=False,
        verbose_name="Input not eligible",
        help_text="ON: the GST on this bill cannot be claimed as input credit.",
    )
    lines_include_gst = models.BooleanField(
        default=False,
        verbose_name="Line amounts include GST",
        help_text=(
            "ON: the printed line amounts already hold their GST (MRP "
            "pricing on a retail or pharmacy bill), so the taxable value "
            "is lower than the amount. OFF: GST is added on top."
        ),
    )
    discount = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    discount_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True, related_name="discount_tally_vendor_analysed_bills"
    )

    cess = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    cess_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True, related_name="cess_tally_vendor_analysed_bills"
    )

    freight = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    freight_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True, related_name="freight_tally_vendor_analysed_bills"
    )

    round_off = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    round_off_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True, related_name="round_off_tally_vendor_analysed_bills"
    )

    gst_type = models.CharField(max_length=20, choices=GSTType.choices, default=GSTType.UNKNOWN)
    note = models.TextField(blank=True, null=True, default="Enter Your Description")

    # Line Items Consolidation Setting
    consolidate = models.BooleanField(
        default=False,
        help_text="If True, sync as single consolidated line item. If False, sync all individual line items."
    )

    # Correction 44: inventory sync is chosen per voucher, not once for
    # the whole organisation. ``None`` means "no choice made here" and
    # the organisation's ``TallyConfig.tally_product_allow_sync`` still
    # decides, so every bill posted before this field existed keeps
    # posting exactly as it did.
    enable_inventory = models.BooleanField(
        null=True, blank=True, default=None,
        help_text=(
            "Post this voucher with stock items (True) or as plain "
            "ledger lines (False). Null falls back to the organisation's "
            "inventory sync setting."
        ),
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Tally Vendor Analysed Bill"
        verbose_name_plural = "Tally Vendor Analysed Bills"
        constraints = [
            # One AnalyzedBill per parent TallyVendorBill. Closes the
            # sync-analyze + async-RQ double-create race.
            models.UniqueConstraint(
                fields=["selected_bill"],
                name="uq_tally_vendor_analyzed_selected_bill",
                condition=models.Q(selected_bill__isnull=False),
            ),
        ]

    def __str__(self) -> str:
        return (self.selected_bill.bill_munshi_name if self.selected_bill else None) or f"VendorAnalysed:{self.id}"

    def validate_gst_calculations(self):
        """Validate GST calculations and consistency"""
        # Skip validation if no amounts are set
        if not any([self.total, self.igst, self.cgst, self.sgst]):
            return

        # Convert to Decimal for accurate calculations
        total = self.total or Decimal("0")
        igst = self.igst or Decimal("0")
        cgst = self.cgst or Decimal("0")
        sgst = self.sgst or Decimal("0")

        # Basic validation: GST amounts should not be negative
        if igst < 0 or cgst < 0 or sgst < 0:
            raise ValidationError("GST amounts cannot be negative")

        # Validate GST type consistency
        if self.gst_type == self.GSTType.IGST and igst == 0:
            # Allow this - user might set IGST type but amount could be 0
            pass
        elif self.gst_type == self.GSTType.CGST_SGST and (cgst == 0 and sgst == 0):
            # Allow this - user might set CGST+SGST type but amounts could be 0
            pass

        # For inter-state transactions, CGST and SGST should be zero when IGST is present
        if igst > 0 and (cgst > 0 or sgst > 0):
            raise ValidationError("Cannot have both IGST and CGST/SGST for the same transaction")

    def clean(self):
        super().clean()
        self.validate_gst_calculations()

    def save(self, *args, **kwargs):
        # Skip full_clean for bulk operations or when explicitly requested
        skip_validation = kwargs.pop('skip_validation', False)
        if not skip_validation:
            self.full_clean()
        super().save(*args, **kwargs)

    # Threshold below which a residual is treated as a rounding artefact rather
    # than a data-entry error. Beyond this we leave round_off at zero so the
    # mismatch surfaces during review.
    ROUND_OFF_THRESHOLD = Decimal("1.00")

    @property
    def taxable_base(self):
        """The value GST is charged on, or None when it is just the lines.

        Returning None for the ordinary case is deliberate: it lets
        ``assign_line_gst`` keep its existing behaviour untouched rather
        than routing every bill through an adjustment path.

        ``discount`` is stored signed (negative reduces the bill), so a
        pre-tax discount is *added* here — adding a negative lowers the
        base, which is what a trade discount does to the taxable value.
        """
        from decimal import Decimal as _D
        if not (self.discount_before_tax or self.freight_taxable):
            return None
        subtotal = sum(
            (p.amount or _D("0")) for p in self.products.all()
        ) if self.pk else _D("0")
        base = subtotal
        if self.discount_before_tax:
            base += (self.discount or _D("0"))
        if self.freight_taxable:
            base += (self.freight or _D("0"))
        return float(max(base, _D("0")))

    def compute_round_off(self, save=True, keep_printed=False):
        """Recompute the round_off amount for this vendor bill.

        Formula: lines + igst + cgst + sgst + cess + discount
                 + freight + round_off  ==  total

        ``discount`` is signed: a discount that reduces the bill is stored as a
        negative amount, the same way ``round_off`` already is. It used to be
        stored positive and subtracted here, which made the sign convention
        differ from every other adjustment on the same bill.

        Which gaps count as a round off is decided in ``_settle_round_off``.
        *keep_printed* is for the call made straight after analysis.

        Auto-picks `round_off_taxes` from the first ledger under any parent
        in `TallyConfig.round_off_parents` if not already set.
        """
        from decimal import Decimal as _D
        self.round_off = _settle_round_off(
            _invoice_round_off(self, gst_in_total=not self.is_reverse_charge),
            self.round_off, self.ROUND_OFF_THRESHOLD, keep_printed,
        )

        if self.round_off and self.round_off != _D("0") and not self.round_off_taxes_id:
            org = getattr(self, 'organization', None) if self.organization_id else None
            self.round_off_taxes = _pick_round_off_ledger(org)

        if save:
            self.save(skip_validation=True, update_fields=['round_off', 'round_off_taxes'])
        return self.round_off


class TallyVendorAnalyzedProduct(BaseOrgModel):
    """
    Analyzed products from vendor bills.
    """
    GST_CHOICES = [
        ("0%", "0%"),
        ("5%", "5%"),
        ("12%", "12%"),
        ("18%", "18%"),
        ("28%", "28%"),
        ("40%", "40%"),
        ("Exempted", "Exempted"),
        ("N/A", "N/A"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    vendor_bill_analyzed = models.ForeignKey(
        TallyVendorAnalyzedBill, on_delete=models.CASCADE, related_name="products"
    )

    item_name = models.CharField(max_length=2000, blank=True, null=True)
    item_details = models.TextField(blank=True, null=True)
    taxes = models.ForeignKey(Ledger, on_delete=models.CASCADE, blank=True, null=True)

    price = models.DecimalField(max_digits=50, decimal_places=2, blank=True, null=True)
    quantity = models.DecimalField(
        max_digits=20, decimal_places=3, null=True, blank=True, default=0,
        help_text=(
            "As printed on the bill. Decimal because "
            "\"2.5 kg\" is an ordinary line on an Indian invoice; this "
            "column used to be a PositiveIntegerField and truncated it."
        ),
    )
    unit = models.CharField(
        max_length=24, blank=True, default="",
        help_text="Unit of measure as printed on the bill (BAGS, NOS, KG...).",
    )
    hsn = models.CharField(
        max_length=16, blank=True, default="", db_index=True,
        verbose_name="HSN/SAC",
        help_text="HSN or SAC code for this line, read off the invoice.",
    )
    amount = models.DecimalField(max_digits=50, decimal_places=2, blank=True, null=True)
    discount = models.DecimalField(
        max_digits=50, decimal_places=2, blank=True, null=True,
        default=Decimal("0"),
        verbose_name="Line discount",
        help_text=(
            "Discount shown against this line. Always applied as a "
            "reduction — the magnitude is used and the sign ignored, so "
            "an operator typing 17.70 and one typing -17.70 get the "
            "same answer. GST on this line is charged on "
            "(amount - discount)."
        ),
    )

    product_gst = models.CharField(max_length=50, choices=GST_CHOICES, blank=True, null=True)
    igst = models.DecimalField(max_digits=50, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    cgst = models.DecimalField(max_digits=50, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    sgst = models.DecimalField(max_digits=50, decimal_places=2, blank=True, null=True, default=Decimal("0"))

    cgst_ledger = models.ForeignKey(
        Ledger,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="cgst_tally_vendor_products",
        help_text="Per-line CGST tax ledger (resolved from rate mapping or chosen manually).",
    )
    sgst_ledger = models.ForeignKey(
        Ledger,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="sgst_tally_vendor_products",
        help_text="Per-line SGST tax ledger.",
    )
    igst_ledger = models.ForeignKey(
        Ledger,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="igst_tally_vendor_products",
        help_text="Per-line IGST tax ledger.",
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Tally Analysed Bill Product"
        verbose_name_plural = "Tally Analysed Bill Products"

    def __str__(self) -> str:
        return self.item_name or f"VendorProduct:{self.id}"

    @property
    def gst_rate_decimal(self):
        """Parse `product_gst` text ('18%', '5%', 'Exempted', 'N/A') to a Decimal rate.
        Returns Decimal('0') for Exempted / N/A / unparseable values.
        """
        if not self.product_gst:
            return Decimal("0")
        m = re.match(r"^\s*([\d.]+)\s*%?\s*$", str(self.product_gst))
        if not m:
            return Decimal("0")
        try:
            return Decimal(m.group(1))
        except Exception:
            return Decimal("0")


# ---------------------------------
# Expense Bills (Upload + Analysed)
# ---------------------------------

class TallyExpenseBill(BaseOrgModel, TrashableMixin):
    class BillStatus(models.TextChoices):
        DRAFT = "Draft", "Draft"
        ANALYSED = "Analysed", "Analysed"
        VERIFIED = "Verified", "Verified"
        SYNCED = "Synced", "Synced"

    class BillType(models.TextChoices):
        SINGLE = "Single Invoice/File", "Single Invoice/File"
        MULTI = "Multiple Invoice/File", "Multiple Invoice/File"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    bill_munshi_name = models.CharField(max_length=100, blank=True, null=True)  # Fixed: was billmunshiName
    file = models.FileField(upload_to=bill_upload_path, validators=[validate_file_extension, validate_bill_file_size])
    file_type = models.CharField(  # Fixed: was fileType
        choices=BillType.choices, max_length=100, blank=True, null=True, default=BillType.SINGLE
    )
    analysed_data = models.JSONField(default=dict, blank=True, null=True)
    status = models.CharField(
        max_length=10, choices=BillStatus.choices, default=BillStatus.DRAFT, blank=True
    )
    process = models.BooleanField(default=False, help_text=("HAS-been-analysed flag: True once AI analysis has produced ``analysed_data`` and an ``analysed_headers`` row. Semantically means \"analysis done\", not \"currently processing\". For the in-progress state see ``is_processing``. Historical name — keep for backwards compat."))
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tally_expense_bills",
        null=True,
        blank=True,
        help_text="User who uploaded this expense bill"
    )

    # Duplicate tracking fields
    is_duplicate = models.BooleanField(default=False, help_text="Whether this bill is identified as a potential duplicate")
    duplicate_description = models.TextField(blank=True, null=True, help_text="Description of duplicate matches found")
    duplicate_score = models.FloatField(null=True, blank=True, help_text="Similarity score with duplicate bills (0-100)")
    duplicate_matched_bills = models.JSONField(default=list, blank=True, help_text="List of matched duplicate bill details")

    # Processing status fields
    is_processing = models.BooleanField(default=False, help_text="Whether this bill is currently being processed in background")
    processing_error = models.TextField(blank=True, null=True, help_text="Error message if processing failed")
    # Coarse progress for the upload -> analysis pipeline, so the list can
    # show a real progress bar instead of an indeterminate spinner. Written
    # by the background task as it moves between steps; see
    # STAGE_PERCENT for the mapping the API exposes.
    processing_stage = models.CharField(
        max_length=20,
        choices=ProcessingStage.choices,
        default=ProcessingStage.QUEUED,
        blank=True,
        help_text="Which step of background analysis this bill is on.",
    )
    job_id = models.CharField(max_length=100, blank=True, null=True, help_text="Background job ID for tracking")
    content_hash = models.CharField(
        max_length=64, blank=True, null=True, db_index=True,
        help_text="SHA-256 hex digest of the uploaded file for exact-duplicate detection",
    )

    # Tally sync status
    tally_synced = models.BooleanField(default=False, help_text="Whether this bill has been synced with Tally")
    tally_sync_message = models.TextField(blank=True, null=True, help_text="Message from Tally about sync result (success or error reason)")

    # Bill ownership and description
    bill_belong_your_org = models.BooleanField(default=False, help_text="Whether this bill belongs to your organization")
    description = models.TextField(blank=True, null=True, help_text="Description of the bill")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Tally Expense Bill"
        verbose_name_plural = "Tally Expense Bills"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "bill_munshi_name"],
                name=UNIQUE_TALLY_EXPENSE_BILL_NAME,
                # Partial: historical rows keep their (sometimes duplicated) names.
                condition=Q(created_at__gte=NAME_UNIQUENESS_ENFORCED_FROM),
            ),
        ]

    def __str__(self) -> str:
        return self.bill_munshi_name or f"TallyExpenseBill:{self.id}"

    def save(self, *args, **kwargs):
        """Autogenerate ``bill_munshi_name`` as ``YYYYMMDDTE00001`` if missing."""
        return save_with_unique_name(
            self,
            super().save,
            name_field="bill_munshi_name",
            code="TE",
            constraint=UNIQUE_TALLY_EXPENSE_BILL_NAME,
            should_generate=not self.bill_munshi_name,
            args=args,
            kwargs=kwargs,
        )


class TallyExpenseAnalyzedBill(BaseOrgModel, ForeignCurrencyMixin):
    class GSTType(models.TextChoices):
        IGST = "IGST", "IGST"
        CGST_SGST = "CGST_SGST", "CGST+SGST"
        UNKNOWN = "Unknown", "Unknown"

    class DebitCredit(models.TextChoices):
        CREDIT = "credit", "Credit"
        DEBIT = "debit", "Debit"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    selected_bill = models.ForeignKey(  # Fixed: was selectBill
        TallyExpenseBill, on_delete=models.CASCADE, blank=True, null=True, related_name="analysed_headers"
    )
    vendor = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True, related_name="vendor_tally_expense_analysed_bills"
    )
    vendor_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.CREDIT
    )
    vendor_amount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))

    voucher = models.CharField(max_length=255, blank=True, null=True)
    bill_no = models.CharField(max_length=50, blank=True, null=True)
    bill_date = models.DateField(blank=True, null=True)
    # Correction 2: the date the voucher is posted under in Tally, which
    # is not the date printed on the document. Tally builds the voucher
    # from this one, so it is sent in the sync payload beside bill_date.
    # Defaults to the day the bill was analysed rather than being left
    # blank, because a voucher with no date is one Tally will not take.
    voucher_date = models.DateField(blank=True, null=True)
    due_date = models.DateField(blank=True, null=True)
    # Reverse charge. Under RCM the recipient pays the GST instead of the
    # supplier, so the same tax figure appears twice on the voucher: once
    # as input credit (debit) and once as the liability owed to the
    # government (credit). The input rows are the ordinary GST lines; the
    # credit rows are built from them by
    # ``apps.module.tally.reverse_charge.sync_rcm_lines``.
    #
    # Off by default, which is every existing bill, so nothing already in
    # the system changes shape.
    is_reverse_charge = models.BooleanField(
        default=False,
        help_text=(
            "Reverse charge: the recipient pays the GST. Adds a matching "
            "credit entry per GST line against the RCM payable ledger."
        ),
    )

    # Input tax credit cannot be claimed on this bill. Only recorded for
    # now: nothing in the posting reads it.
    input_not_eligible = models.BooleanField(
        default=False,
        verbose_name="Input not eligible",
        help_text="ON: the GST on this bill cannot be claimed as input credit.",
    )
    lines_include_gst = models.BooleanField(
        default=False,
        verbose_name="Line amounts include GST",
        help_text=(
            "ON: the printed line amounts already hold their GST (MRP "
            "pricing on a retail or pharmacy bill), so the taxable value "
            "is lower than the amount. OFF: GST is added on top."
        ),
    )

    gst_type = models.CharField(max_length=20, choices=GSTType.choices, default=GSTType.UNKNOWN)

    total = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    igst = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    igst_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True, related_name="igst_tally_expense_analysed_bills"
    )
    igst_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.DEBIT
    )
    cgst = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    cgst_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True, related_name="cgst_tally_expense_analysed_bills"
    )
    cgst_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.DEBIT
    )
    sgst = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    sgst_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True, related_name="sgst_tally_expense_analysed_bills"
    )
    sgst_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.DEBIT
    )

    # TDS or TCS: a voucher carries one of the two, and both use the ``tds``
    # columns below, which is what is posted to Tally. TDS is withheld from
    # the party; TCS is charged by the party on top of the invoice.
    class TdsTcsType(models.TextChoices):
        TDS = "TDS", "TDS"
        TCS = "TCS", "TCS"

    tds_tcs_type = models.CharField(
        choices=TdsTcsType.choices, max_length=3, default=TdsTcsType.TDS,
        verbose_name="TDS or TCS",
        help_text="Which of the two the TDS amount and ledger hold.",
    )
    tcs_rate = models.DecimalField(
        max_digits=6, decimal_places=3, blank=True, null=True,
        verbose_name="TCS rate (%)",
    )
    # TDS Fields
    tds = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    tds_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True, related_name="tds_tally_expense_analysed_bills"
    )
    tds_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.DEBIT
    )

    # Other Adjustment Fields
    other_adjustment = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    other_adjustment_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True, related_name="other_adjustment_tally_expense_analysed_bills"
    )
    other_adjustment_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.DEBIT
    )

    # Round Off Fields
    round_off = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    round_off_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True, related_name="round_off_tally_expense_analysed_bills"
    )
    round_off_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.DEBIT
    )

    note = models.CharField(max_length=100, blank=True, null=True, default="Enter Your Description")

    # Line Items Consolidation Setting
    consolidate = models.BooleanField(
        default=False,
        help_text="If True, sync as single consolidated expense entry. If False, sync all individual entries."
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Tally Expense Analysed Bill"
        verbose_name_plural = "Tally Expense Analysed Bills"
        constraints = [
            # One AnalyzedBill per parent TallyExpenseBill — closes the
            # sync-analyze + async-RQ double-create race (see #4 audit).
            models.UniqueConstraint(
                fields=["selected_bill"],
                name="uq_tally_expense_analyzed_selected_bill",
                condition=models.Q(selected_bill__isnull=False),
            ),
        ]

    def __str__(self) -> str:
        return (self.selected_bill.bill_munshi_name if self.selected_bill else None) or f"ExpenseAnalysed:{self.id}"

    def save(self, *args, **kwargs):
        # Handle skip_validation parameter for compatibility
        skip_validation = kwargs.pop('skip_validation', False)
        if not skip_validation:
            self.full_clean()
        super().save(*args, **kwargs)

    ROUND_OFF_THRESHOLD = Decimal("1.00")

    def compute_round_off(self, save=True, keep_printed=False):
        """Recompute round_off for a expense voucher.

        The arithmetic lives in ``_journal_round_off`` — expense,
        payment and receipt each had their own copy of it and the
        copies drifted, which is how the printed total came to be
        ignored on all three at once.
        """
        return _journal_round_off(
            self, "vendor_amount", "vendor_debit_or_credit", save=save,
            keep_printed=keep_printed,
        )


class TallyExpenseAnalyzedProduct(BaseOrgModel):
    class DebitCredit(models.TextChoices):
        CREDIT = "credit", "Credit"
        DEBIT = "debit", "Debit"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    expense_bill = models.ForeignKey(
        TallyExpenseAnalyzedBill, related_name="products", on_delete=models.CASCADE
    )

    item_details = models.CharField(max_length=2000, blank=True, null=True)
    chart_of_accounts = models.ForeignKey(Ledger, on_delete=models.CASCADE, blank=True, null=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=50, blank=True, null=True, default=DebitCredit.DEBIT
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Tally Expense Analysed Bill Product"
        verbose_name_plural = "Tally Expense Analysed Bill Products"

    def __str__(self) -> str:
        if self.expense_bill and self.expense_bill.selected_bill:
            return self.expense_bill.selected_bill.bill_munshi_name or f"ExpenseProduct:{self.id}"
        return f"ExpenseProduct:{self.id}"


# -----------------------------
# Consolidated Products for Line Items Consolidation
# -----------------------------

class TallyVendorConsolidatedProduct(BaseOrgModel):
    """
    Represents a consolidated product line item for Tally vendor bills.
    Used when consolidate=True in TallyVendorAnalyzedBill to avoid ledger conflicts.
    Contains aggregated data from multiple TallyVendorAnalyzedProduct entries.
    """
    GST_CHOICES = [
        ("0%", "0%"),
        ("5%", "5%"),
        ("12%", "12%"),
        ("18%", "18%"),
        ("28%", "28%"),
        ("40%", "40%"),
        ("Exempted", "Exempted"),
        ("N/A", "N/A"),
    ]

    id = models.UUIDField(default=uuid.uuid4, unique=True, primary_key=True, editable=False)
    vendor_bill_analyzed = models.ForeignKey("TallyVendorAnalyzedBill", on_delete=models.CASCADE, related_name="consolidated_products")

    # 📦 SAME FIELDS AS TallyVendorAnalyzedProduct (for compatibility)
    item_name = models.CharField(
        max_length=2000,
        blank=True,
        null=True,
        help_text="Consolidated item name"
    )
    item_details = models.TextField(
        blank=True,
        null=True,
        help_text="Detailed breakdown of consolidated items"
    )
    taxes = models.ForeignKey(
        Ledger,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        help_text="Primary tax ledger for consolidated item"
    )

    # Financial data (same field names as individual products)
    price = models.DecimalField(
        max_digits=50,
        decimal_places=2,
        blank=True,
        null=True,
        help_text="Consolidated rate/price"
    )
    quantity = models.DecimalField(
        max_digits=20, decimal_places=3, null=True, blank=True, default=1,
        help_text=(
            "Usually 1 for consolidated items. Decimal rather than integer "
            "so a consolidated line can carry a real measured quantity."
        ),
    )
    amount = models.DecimalField(
        max_digits=50,
        decimal_places=2,
        blank=True,
        null=True,
        help_text="Total consolidated amount"
    )

    # 💰 GST fields (same as individual products)
    product_gst = models.CharField(
        max_length=50,
        choices=GST_CHOICES,
        blank=True,
        null=True,
        help_text="Most common GST rate from consolidated items"
    )
    igst = models.DecimalField(
        max_digits=50,
        decimal_places=2,
        blank=True,
        null=True,
        default=Decimal("0"),
        help_text="Total IGST amount"
    )
    cgst = models.DecimalField(
        max_digits=50,
        decimal_places=2,
        blank=True,
        null=True,
        default=Decimal("0"),
        help_text="Total CGST amount"
    )
    sgst = models.DecimalField(
        max_digits=50,
        decimal_places=2,
        blank=True,
        null=True,
        default=Decimal("0"),
        help_text="Total SGST amount"
    )

    # 📊 Metadata fields
    # What the operator typed or picked on this row. The individual lines
    # have always kept these; without them here, saving a consolidated
    # voucher handed the row back with each one blank.
    unit = models.CharField(max_length=24, blank=True, default="")
    hsn = models.CharField(
        max_length=16, blank=True, default="", verbose_name="HSN/SAC",
    )
    discount = models.DecimalField(
        max_digits=50, decimal_places=2, blank=True, null=True,
        default=Decimal("0"), verbose_name="Line discount",
    )
    cgst_ledger = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="cgst_tally_vendor_consolidated",
    )
    sgst_ledger = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="sgst_tally_vendor_consolidated",
    )
    igst_ledger = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="igst_tally_vendor_consolidated",
    )

    original_items_count = models.IntegerField(
        default=0,
        help_text="Number of original line items that were consolidated"
    )
    consolidation_notes = models.TextField(
        null=True,
        blank=True,
        help_text="Notes about how consolidation was performed"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Consolidated Tally Vendor Product"
        verbose_name_plural = "Consolidated Tally Vendor Products"

    def __str__(self):
        return f"Consolidated: {self.item_name or 'Multiple Items'} ({self.original_items_count} items)"


class TallyExpenseConsolidatedProduct(BaseOrgModel):
    """
    Represents a consolidated product line item for Tally expense bills.
    Used when consolidate=True in TallyExpenseAnalyzedBill to avoid ledger conflicts.
    Contains aggregated data from multiple TallyExpenseAnalyzedProduct entries.
    """
    class DebitCredit(models.TextChoices):
        CREDIT = "credit", "Credit"
        DEBIT = "debit", "Debit"

    id = models.UUIDField(default=uuid.uuid4, unique=True, primary_key=True, editable=False)
    expense_bill = models.ForeignKey("TallyExpenseAnalyzedBill", on_delete=models.CASCADE, related_name="consolidated_products")

    # 📦 SAME FIELDS AS TallyExpenseAnalyzedProduct (for compatibility)
    item_details = models.CharField(
        max_length=2000,
        blank=True,
        null=True,
        help_text="Consolidated expense item details"
    )
    chart_of_accounts = models.ForeignKey(
        Ledger,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        help_text="Primary chart of accounts for consolidated entry"
    )
    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        blank=True,
        null=True,
        default=Decimal("0"),
        help_text="Total consolidated amount"
    )
    debit_or_credit = models.CharField(
        choices=DebitCredit.choices,
        max_length=50,
        blank=True,
        null=True,
        default=DebitCredit.DEBIT,
        help_text="Debit or credit for consolidated entry"
    )

    # 📊 Metadata fields
    original_entries_count = models.IntegerField(
        default=0,
        help_text="Number of original expense entries that were consolidated"
    )
    consolidation_notes = models.TextField(
        null=True,
        blank=True,
        help_text="Notes about how consolidation was performed"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Consolidated Tally Expense Product"
        verbose_name_plural = "Consolidated Tally Expense Products"

    def __str__(self):
        return f"Consolidated Expense: {self.item_details[:50] if self.item_details else 'Multiple Entries'} ({self.original_entries_count} entries)"


# -----------------------------
# GST Lines for Expense (Journal) bills
# -----------------------------

class TallyExpenseGstLine(BaseOrgModel):
    """
    Per-rate GST entry on a Tally expense (Journal) bill.

    Each row maps 1:1 to a ``<ledger>`` entry inside the sync XML's
    ``<ledgers>`` block. A bill can have N rows: one per distinct
    (rate, tax_type, ledger) combination. This is how multi-rate GST
    is modelled on the expense side (vendor bill achieves the same
    via per-line product GST + a rollup; expense items don't carry
    GST so it's stored explicitly here at bill level).

    Example: an 18% intrastate bill has 2 rows (CGST 18% + SGST 18%).
    A bill with 18% and 28% items has 4 rows.
    """

    class TaxType(models.TextChoices):
        CGST = "CGST", "CGST"
        SGST = "SGST", "SGST"
        IGST = "IGST", "IGST"

    class DebitCredit(models.TextChoices):
        DEBIT = "debit", "Debit"
        CREDIT = "credit", "Credit"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    expense_bill = models.ForeignKey(
        TallyExpenseAnalyzedBill,
        on_delete=models.CASCADE,
        related_name="gst_lines",
    )
    rate = models.CharField(
        max_length=10,
        blank=True,
        default="",
        help_text="GST rate string like '18%', '28%'. Informational on Tally side.",
    )
    tax_type = models.CharField(
        max_length=10,
        choices=TaxType.choices,
        help_text="CGST / SGST / IGST. Determines which ledger pool the dropdown shows.",
    )
    amount = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal("0"),
    )
    ledger = models.ForeignKey(
        Ledger,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="tally_expense_gst_lines",
        help_text="The CGST/SGST/IGST tax ledger this amount posts against in Tally.",
    )
    debit_or_credit = models.CharField(
        max_length=10,
        choices=DebitCredit.choices,
        default=DebitCredit.DEBIT,
        help_text="Usually debit (input credit). Flips to credit for RCM payable entries.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Tally Expense GST Line"
        verbose_name_plural = "Tally Expense GST Lines"
        ordering = ["rate", "tax_type"]

    def __str__(self) -> str:
        return f"{self.tax_type} {self.rate} ₹{self.amount} ({self.debit_or_credit})"


# =============================================================================
# Payment Vouchers (Upload + Analysed)
#
# Structural mirror of the Expense (Journal) stack — same fields, same
# behaviour, own tables. Sync payload uses ``voucher_type: "Payment"``
# instead of ``"Journal"``; the Payable/Paid ledger defaults to blank
# so the operator picks a Bank/Cash ledger themselves.
# =============================================================================

class TallyPaymentBill(BaseOrgModel, TrashableMixin):
    class BillStatus(models.TextChoices):
        DRAFT = "Draft", "Draft"
        ANALYSED = "Analysed", "Analysed"
        VERIFIED = "Verified", "Verified"
        SYNCED = "Synced", "Synced"

    class BillType(models.TextChoices):
        SINGLE = "Single Invoice/File", "Single Invoice/File"
        MULTI = "Multiple Invoice/File", "Multiple Invoice/File"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    bill_munshi_name = models.CharField(max_length=100, blank=True, null=True)
    file = models.FileField(
        upload_to=bill_upload_path,
        validators=[validate_file_extension, validate_bill_file_size],
    )
    file_type = models.CharField(
        choices=BillType.choices, max_length=100, blank=True, null=True, default=BillType.SINGLE,
    )
    analysed_data = models.JSONField(default=dict, blank=True, null=True)
    status = models.CharField(
        max_length=10, choices=BillStatus.choices, default=BillStatus.DRAFT, blank=True,
    )
    process = models.BooleanField(
        default=False,
        help_text="HAS-been-analysed flag: True once AI analysis has produced ``analysed_data``.",
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tally_payment_bills",
        null=True, blank=True,
        help_text="User who uploaded this payment voucher",
    )

    is_duplicate = models.BooleanField(default=False)
    duplicate_description = models.TextField(blank=True, null=True)
    duplicate_score = models.FloatField(null=True, blank=True)
    duplicate_matched_bills = models.JSONField(default=list, blank=True)

    is_processing = models.BooleanField(default=False)
    processing_error = models.TextField(blank=True, null=True)
    # Coarse progress for the upload -> analysis pipeline, so the list can
    # show a real progress bar instead of an indeterminate spinner. Written
    # by the background task as it moves between steps; see
    # STAGE_PERCENT for the mapping the API exposes.
    processing_stage = models.CharField(
        max_length=20,
        choices=ProcessingStage.choices,
        default=ProcessingStage.QUEUED,
        blank=True,
        help_text="Which step of background analysis this bill is on.",
    )
    job_id = models.CharField(max_length=100, blank=True, null=True)
    content_hash = models.CharField(
        max_length=64, blank=True, null=True, db_index=True,
        help_text="SHA-256 hex digest of the uploaded file for exact-duplicate detection",
    )

    tally_synced = models.BooleanField(default=False)
    tally_sync_message = models.TextField(blank=True, null=True)

    bill_belong_your_org = models.BooleanField(default=False)
    description = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Tally Payment Voucher"
        verbose_name_plural = "Tally Payment Vouchers"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "bill_munshi_name"],
                name=UNIQUE_TALLY_PAYMENT_BILL_NAME,
                # Partial: historical rows keep their (sometimes duplicated) names.
                condition=Q(created_at__gte=NAME_UNIQUENESS_ENFORCED_FROM),
            ),
        ]

    def __str__(self) -> str:
        return self.bill_munshi_name or f"TallyPaymentBill:{self.id}"

    def save(self, *args, **kwargs):
        """Autogenerate ``bill_munshi_name`` as ``YYYYMMDDTP00001`` if missing.

        ``TP`` prefix = Tally Payment (mirrors ``TE`` for expense/journal).
        """
        return save_with_unique_name(
            self,
            super().save,
            name_field="bill_munshi_name",
            code="TP",
            constraint=UNIQUE_TALLY_PAYMENT_BILL_NAME,
            should_generate=not self.bill_munshi_name,
            args=args,
            kwargs=kwargs,
        )


class TallyPaymentAnalyzedBill(BaseOrgModel, ForeignCurrencyMixin):
    class GSTType(models.TextChoices):
        IGST = "IGST", "IGST"
        CGST_SGST = "CGST_SGST", "CGST+SGST"
        UNKNOWN = "Unknown", "Unknown"

    class DebitCredit(models.TextChoices):
        CREDIT = "credit", "Credit"
        DEBIT = "debit", "Debit"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    selected_bill = models.ForeignKey(
        TallyPaymentBill, on_delete=models.CASCADE, blank=True, null=True,
        related_name="analysed_headers",
    )
    # The party the payment is made *to* — a plain vendor ledger picker,
    # used for identification only (see Client Correction 26 below, which
    # moved the Bank/Cash ledger to ``payment_mode``). Blank by default
    # (see product spec) — the operator must choose it themselves. Kept
    # as an FK to Ledger so we reuse the existing ledger widgets.
    vendor = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="vendor_tally_payment_analysed_bills",
    )
    vendor_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True,
        default=DebitCredit.CREDIT,
    )
    vendor_amount = models.DecimalField(
        max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"),
    )

    # Client Correction 26: the "Vendor" slot above is now a plain vendor
    # ledger picker used for identification only — it is deliberately
    # NOT posted to the sync XML (no name/GST leak into <vendor>). The
    # actual Bank/Cash ledger the payment is made *through* lives here,
    # populated from a dropdown scoped to ``TallyConfig.payment_parents``.
    # It is required for verify + sync and is emitted as the Bank/Cash
    # posting (Dr/Cr from ``vendor_debit_or_credit``, default CREDIT)
    # in ``prepare_payment_sync_data`` — see payment_bills.py.
    payment_mode = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="payment_mode_tally_payment_analysed_bills",
    )

    voucher = models.CharField(max_length=255, blank=True, null=True)
    bill_no = models.CharField(max_length=50, blank=True, null=True)
    bill_date = models.DateField(blank=True, null=True)
    # Correction 2: the date the voucher is posted under in Tally, which
    # is not the date printed on the document. Tally builds the voucher
    # from this one, so it is sent in the sync payload beside bill_date.
    # Defaults to the day the bill was analysed rather than being left
    # blank, because a voucher with no date is one Tally will not take.
    voucher_date = models.DateField(blank=True, null=True)
    due_date = models.DateField(blank=True, null=True)
    # Reverse charge. Under RCM the recipient pays the GST instead of the
    # supplier, so the same tax figure appears twice on the voucher: once
    # as input credit (debit) and once as the liability owed to the
    # government (credit). The input rows are the ordinary GST lines; the
    # credit rows are built from them by
    # ``apps.module.tally.reverse_charge.sync_rcm_lines``.
    #
    # Off by default, which is every existing bill, so nothing already in
    # the system changes shape.
    is_reverse_charge = models.BooleanField(
        default=False,
        help_text=(
            "Reverse charge: the recipient pays the GST. Adds a matching "
            "credit entry per GST line against the RCM payable ledger."
        ),
    )

    gst_type = models.CharField(max_length=20, choices=GSTType.choices, default=GSTType.UNKNOWN)

    # Input tax credit cannot be claimed on this bill. Only recorded for
    # now: nothing in the posting reads it.
    input_not_eligible = models.BooleanField(
        default=False,
        verbose_name="Input not eligible",
        help_text="ON: the GST on this bill cannot be claimed as input credit.",
    )
    lines_include_gst = models.BooleanField(
        default=False,
        verbose_name="Line amounts include GST",
        help_text=(
            "ON: the printed line amounts already hold their GST (MRP "
            "pricing on a retail or pharmacy bill), so the taxable value "
            "is lower than the amount. OFF: GST is added on top. The "
            "purchase and sales vouchers have carried this since "
            "migration 0046; a receipt or payment can be raised against "
            "an MRP-priced document just as easily."
        ),
    )
    total = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    igst = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    igst_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="igst_tally_payment_analysed_bills",
    )
    igst_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.DEBIT,
    )
    cgst = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    cgst_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="cgst_tally_payment_analysed_bills",
    )
    cgst_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.DEBIT,
    )
    sgst = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    sgst_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="sgst_tally_payment_analysed_bills",
    )
    sgst_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.DEBIT,
    )

    # TDS or TCS, in the same columns — see TallyExpenseAnalyzedBill.
    class TdsTcsType(models.TextChoices):
        TDS = "TDS", "TDS"
        TCS = "TCS", "TCS"

    tds_tcs_type = models.CharField(
        choices=TdsTcsType.choices, max_length=3, default=TdsTcsType.TDS,
        verbose_name="TDS or TCS",
        help_text="Which of the two the TDS amount and ledger hold.",
    )
    tcs_rate = models.DecimalField(
        max_digits=6, decimal_places=3, blank=True, null=True,
        verbose_name="TCS rate (%)",
    )
    tds = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    tds_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="tds_tally_payment_analysed_bills",
    )
    tds_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.DEBIT,
    )

    other_adjustment = models.DecimalField(
        max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"),
    )
    other_adjustment_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="other_adjustment_tally_payment_analysed_bills",
    )
    other_adjustment_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.DEBIT,
    )

    round_off = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    round_off_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="round_off_tally_payment_analysed_bills",
    )
    round_off_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.DEBIT,
    )

    note = models.CharField(max_length=100, blank=True, null=True, default="Enter Your Description")

    consolidate = models.BooleanField(
        default=False,
        help_text=(
            "Off by default, like every other voucher. Payment vouchers "
            "used to open consolidated, so the operator's first sight of "
            "the document was an aggregate and the lines it actually "
            "carries were a click away. The toggle still turns it on."
        ),
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Tally Payment Analysed Voucher"
        verbose_name_plural = "Tally Payment Analysed Vouchers"
        constraints = [
            models.UniqueConstraint(
                fields=["selected_bill"],
                name="uq_tally_payment_analyzed_selected_bill",
                condition=models.Q(selected_bill__isnull=False),
            ),
        ]

    def __str__(self) -> str:
        return (self.selected_bill.bill_munshi_name if self.selected_bill else None) or f"PaymentAnalysed:{self.id}"

    def save(self, *args, **kwargs):
        skip_validation = kwargs.pop("skip_validation", False)
        if not skip_validation:
            self.full_clean()
        super().save(*args, **kwargs)

    ROUND_OFF_THRESHOLD = Decimal("1.00")

    def compute_round_off(self, save=True, keep_printed=False):
        """Recompute round_off for a payment voucher.

        The arithmetic lives in ``_journal_round_off`` — expense,
        payment and receipt each had their own copy of it and the
        copies drifted, which is how the printed total came to be
        ignored on all three at once.
        """
        return _journal_round_off(
            self, "vendor_amount", "vendor_debit_or_credit", save=save,
            keep_printed=keep_printed,
        )


class TallyPaymentAnalyzedProduct(BaseOrgModel):
    class DebitCredit(models.TextChoices):
        CREDIT = "credit", "Credit"
        DEBIT = "debit", "Debit"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    payment_bill = models.ForeignKey(
        TallyPaymentAnalyzedBill, related_name="products", on_delete=models.CASCADE,
    )

    item_details = models.CharField(max_length=2000, blank=True, null=True)
    chart_of_accounts = models.ForeignKey(Ledger, on_delete=models.CASCADE, blank=True, null=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=50, blank=True, null=True, default=DebitCredit.DEBIT,
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Tally Payment Analysed Voucher Product"
        verbose_name_plural = "Tally Payment Analysed Voucher Products"

    def __str__(self) -> str:
        if self.payment_bill and self.payment_bill.selected_bill:
            return self.payment_bill.selected_bill.bill_munshi_name or f"PaymentProduct:{self.id}"
        return f"PaymentProduct:{self.id}"


class TallyPaymentConsolidatedProduct(BaseOrgModel):
    """Consolidated product line for Tally Payment Vouchers.

    Mirrors ``TallyExpenseConsolidatedProduct`` — kept separate so
    payment-side aggregation logic can diverge later (different tax
    treatment for TDS-on-payment, for instance).
    """
    class DebitCredit(models.TextChoices):
        CREDIT = "credit", "Credit"
        DEBIT = "debit", "Debit"

    id = models.UUIDField(default=uuid.uuid4, unique=True, primary_key=True, editable=False)
    payment_bill = models.ForeignKey(
        "TallyPaymentAnalyzedBill", on_delete=models.CASCADE,
        related_name="consolidated_products",
    )

    item_details = models.CharField(max_length=2000, blank=True, null=True)
    chart_of_accounts = models.ForeignKey(Ledger, on_delete=models.CASCADE, blank=True, null=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=50, blank=True, null=True, default=DebitCredit.DEBIT,
    )

    original_entries_count = models.IntegerField(default=0)
    consolidation_notes = models.TextField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Consolidated Tally Payment Product"
        verbose_name_plural = "Consolidated Tally Payment Products"

    def __str__(self):
        return f"Consolidated Payment: {self.item_details[:50] if self.item_details else 'Multiple Entries'} ({self.original_entries_count} entries)"


class TallyPaymentGstLine(BaseOrgModel):
    """Per-rate GST entry on a Tally Payment Voucher.

    Kept identical in shape to ``TallyExpenseGstLine`` so the same
    frontend GST-lines table renders for both voucher types.
    """

    class TaxType(models.TextChoices):
        CGST = "CGST", "CGST"
        SGST = "SGST", "SGST"
        IGST = "IGST", "IGST"

    class DebitCredit(models.TextChoices):
        DEBIT = "debit", "Debit"
        CREDIT = "credit", "Credit"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    payment_bill = models.ForeignKey(
        TallyPaymentAnalyzedBill, on_delete=models.CASCADE, related_name="gst_lines",
    )
    rate = models.CharField(max_length=10, blank=True, default="")
    tax_type = models.CharField(max_length=10, choices=TaxType.choices)
    amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal("0"))
    ledger = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="tally_payment_gst_lines",
    )
    debit_or_credit = models.CharField(
        max_length=10, choices=DebitCredit.choices, default=DebitCredit.DEBIT,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Tally Payment GST Line"
        verbose_name_plural = "Tally Payment GST Lines"
        ordering = ["rate", "tax_type"]

    def __str__(self) -> str:
        return f"{self.tax_type} {self.rate} ₹{self.amount} ({self.debit_or_credit})"


# -----------------------------
# Tally Setup Guide (admin-managed walkthrough shown on the Tally Account Info page)
# -----------------------------


class TallySetupStep(models.Model):
    """
    A single step in the Tally setup guide. Edited from Django admin so the
    integration walkthrough can be updated without a frontend deploy.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    step_number = models.PositiveSmallIntegerField(
        help_text="Step number shown to the user (1, 2, 3, ...)"
    )
    title = models.CharField(max_length=200)
    description = models.TextField(
        help_text="Plain text or markdown — supports newlines."
    )
    image = models.ImageField(
        upload_to="tally/setup-guide/",
        blank=True,
        null=True,
        help_text="Optional screenshot for this step.",
    )
    image_alt = models.CharField(
        max_length=200,
        blank=True,
        help_text="Alt text for accessibility — describe the screenshot.",
    )
    order = models.PositiveSmallIntegerField(
        default=0,
        help_text="Tiebreaker when two steps share a step_number (lower comes first).",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Hide a step without deleting it.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["step_number", "order"]
        verbose_name = "Tally Setup Step"
        verbose_name_plural = "Tally Setup Steps"
        indexes = [
            models.Index(fields=["is_active", "step_number"]),
        ]

    def __str__(self):
        return f"Step {self.step_number}: {self.title}"


class TallyTcpRelease(models.Model):
    """
    Versioned Tally TCP file. The file marked is_active=True is what users get
    when they click 'Download TCP' on the Account Info page. Older versions
    are kept for audit / rollback.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    version = models.CharField(
        max_length=50,
        unique=True,
        help_text="Semantic version, e.g. '1.2.3'.",
    )
    file = models.FileField(
        upload_to="tally/tcp/",
        help_text="Upload the .tcp file here. The latest active release will be served to users.",
    )
    notes = models.TextField(
        blank=True,
        help_text="Optional release notes (visible only in admin).",
    )
    is_active = models.BooleanField(
        default=False,
        help_text="Only one release should be active at a time. "
                  "Saving a release with this checked will deactivate all others.",
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tally_tcp_releases",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Tally TCP Release"
        verbose_name_plural = "Tally TCP Releases"
        indexes = [
            models.Index(fields=["is_active", "-created_at"]),
        ]

    def save(self, *args, **kwargs):
        # If this release is being marked active, deactivate every other one.
        super().save(*args, **kwargs)
        if self.is_active:
            type(self).objects.filter(is_active=True).exclude(pk=self.pk).update(is_active=False)

    def __str__(self):
        marker = " (active)" if self.is_active else ""
        return f"Tally TCP v{self.version}{marker}"


class AppRelease(models.Model):
    """
    A downloadable Billmunshi client app, offered next to the Tally TCP.

    Correction 26 asked for an app download beside the TCP one. It is a
    model rather than a setting because the artefact changes on its own
    schedule and the people who publish it work in the admin, not in the
    deployment: a new build is an upload, not a release.

    Two ways to point at a build, because they are genuinely different
    situations: ``file`` for something we host (an .apk, an installer),
    ``url`` for a store listing we do not host. Exactly one is required.
    """

    class Platform(models.TextChoices):
        ANDROID = "android", "Android"
        IOS = "ios", "iOS"
        WINDOWS = "windows", "Windows"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    platform = models.CharField(max_length=16, choices=Platform.choices, db_index=True)
    version = models.CharField(max_length=50, help_text="Semantic version, e.g. '1.2.3'.")
    file = models.FileField(
        upload_to="app/releases/",
        blank=True,
        null=True,
        help_text="Upload the build here, or leave empty and give a store URL instead.",
    )
    url = models.URLField(
        blank=True,
        help_text="External download or store link. Used when no file is uploaded.",
    )
    notes = models.TextField(blank=True, help_text="Optional release notes (admin only).")
    is_active = models.BooleanField(
        default=False,
        help_text="One active release per platform. Saving with this checked "
                  "deactivates the other releases for the same platform.",
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="app_releases",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["platform", "-created_at"]
        verbose_name = "App Release"
        verbose_name_plural = "App Releases"
        constraints = [
            models.UniqueConstraint(
                fields=["platform", "version"], name="uniq_app_release_platform_version"
            ),
        ]
        indexes = [models.Index(fields=["platform", "is_active", "-created_at"])]

    def clean(self):
        from django.core.exceptions import ValidationError

        if not self.file and not self.url:
            raise ValidationError("Upload a file or give a URL — one of the two is required.")

    def download_url(self, request=None):
        """Absolute URL to hand a browser, or None if the row has neither."""
        if self.file:
            return request.build_absolute_uri(self.file.url) if request else self.file.url
        return self.url or None

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.is_active:
            type(self).objects.filter(
                platform=self.platform, is_active=True
            ).exclude(pk=self.pk).update(is_active=False)

    def __str__(self):
        marker = " (active)" if self.is_active else ""
        return f"{self.get_platform_display()} app v{self.version}{marker}"


# =============================================================================
# Sales Vouchers (Upload + Analysed)
#
# Structural mirror of the Purchase (vendor) stack — same fields, same
# behaviour, own tables. Three things differ, and only three:
#
#   * the party is a customer, so the FK is ``customer`` and it points at
#     a Ledger under a Sundry Debtors group rather than Sundry Creditors;
#   * the sync payload emits ``voucher_type: "Sales"`` and the party tag
#     is ``<customer_name>``, not ``<vendor_name>``;
#   * GST is output tax (payable), not input credit, so the ledgers an
#     operator picks sit under the output side of Duties & Taxes. Nothing
#     in the model enforces that — which ledger is right is the
#     organisation's own chart of accounts, and TallyConfig scopes the
#     choices.
#
# Everything else is deliberately identical to the vendor stack, so the
# connector work on the Tally side is the Purchase handler with the
# voucher type changed.
# =============================================================================

class TallySalesBill(BaseOrgModel, TrashableMixin):
    class BillStatus(models.TextChoices):
        DRAFT = "Draft", "Draft"
        ANALYSED = "Analysed", "Analysed"
        VERIFIED = "Verified", "Verified"
        SYNCED = "Synced", "Synced"

    class BillType(models.TextChoices):
        SINGLE = "Single Invoice/File", "Single Invoice/File"
        MULTI = "Multiple Invoice/File", "Multiple Invoice/File"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    bill_munshi_name = models.CharField(max_length=100, blank=True, null=True)
    file = models.FileField(
        upload_to=bill_upload_path,
        validators=[validate_file_extension, validate_bill_file_size],
    )
    file_type = models.CharField(
        choices=BillType.choices, max_length=100, blank=True, null=True, default=BillType.SINGLE,
    )
    analysed_data = models.JSONField(default=dict, blank=True, null=True)
    status = models.CharField(
        max_length=10, choices=BillStatus.choices, default=BillStatus.DRAFT, blank=True,
    )
    process = models.BooleanField(
        default=False,
        help_text="HAS-been-analysed flag: True once AI analysis has produced ``analysed_data``.",
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tally_sales_bills",
        null=True, blank=True,
        help_text="User who uploaded this sales invoice",
    )

    is_duplicate = models.BooleanField(default=False)
    duplicate_description = models.TextField(blank=True, null=True)
    duplicate_score = models.FloatField(null=True, blank=True)
    duplicate_matched_bills = models.JSONField(default=list, blank=True)

    is_processing = models.BooleanField(default=False)
    processing_error = models.TextField(blank=True, null=True)
    processing_stage = models.CharField(
        max_length=20,
        choices=ProcessingStage.choices,
        default=ProcessingStage.QUEUED,
        blank=True,
    )
    job_id = models.CharField(max_length=100, blank=True, null=True)
    content_hash = models.CharField(max_length=64, blank=True, null=True, db_index=True)

    tally_synced = models.BooleanField(default=False)
    tally_sync_message = models.TextField(blank=True, null=True)

    bill_belong_your_org = models.BooleanField(default=False)
    description = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Tally Sales Invoice"
        verbose_name_plural = "Tally Sales Invoices"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "bill_munshi_name"],
                name=UNIQUE_TALLY_SALES_BILL_NAME,
                condition=Q(created_at__gte=NAME_UNIQUENESS_ENFORCED_FROM),
            ),
        ]

    def __str__(self) -> str:
        return self.bill_munshi_name or f"TallySalesBill:{self.id}"

    def save(self, *args, **kwargs):
        """Autogenerate ``bill_munshi_name`` as ``YYYYMMDDTS00001`` if missing."""
        return save_with_unique_name(
            self,
            super().save,
            name_field="bill_munshi_name",
            code="TS",
            constraint=UNIQUE_TALLY_SALES_BILL_NAME,
            should_generate=not self.bill_munshi_name,
            args=args,
            kwargs=kwargs,
        )


class TallySalesAnalyzedBill(BaseOrgModel, ForeignCurrencyMixin):
    class GSTType(models.TextChoices):
        IGST = "IGST", "IGST"
        CGST_SGST = "CGST_SGST", "CGST+SGST"
        UNKNOWN = "Unknown", "Unknown"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    selected_bill = models.ForeignKey(
        TallySalesBill, on_delete=models.CASCADE, blank=True, null=True,
        related_name="analysed_headers",
    )
    # The party. Named ``customer`` rather than ``vendor`` because on a
    # sales invoice it is one, and because the two stacks are otherwise
    # identical enough that a shared name would hide which side a bit of
    # code is on.
    customer = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="customer_tally_sales_analysed_bills",
    )

    bill_no = models.CharField(max_length=50, blank=True, null=True)
    bill_date = models.DateField(blank=True, null=True)
    # Correction 2: the date the voucher is posted under in Tally, which
    # is not the date printed on the document. Tally builds the voucher
    # from this one, so it is sent in the sync payload beside bill_date.
    # Defaults to the day the bill was analysed rather than being left
    # blank, because a voucher with no date is one Tally will not take.
    voucher_date = models.DateField(blank=True, null=True)
    due_date = models.DateField(blank=True, null=True)

    total = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    igst = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    igst_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="igst_tally_sales_analysed_bills",
    )
    cgst = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    cgst_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="cgst_tally_sales_analysed_bills",
    )
    sgst = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    sgst_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="sgst_tally_sales_analysed_bills",
    )

    # How the discount and freight relate to the taxable value.
    #
    # Default False on both, so every bill already in the database keeps
    # exactly the meaning it had: discount deducted after tax, freight
    # added after tax. Only a bill the extraction marks otherwise, or an
    # operator ticks, changes base.
    #
    # It matters because it changes the tax due. A trade discount shown
    # on the invoice is excluded from the taxable value under CGST
    # s.15(3)(a); freight charged on the invoice is included under
    # s.15(2)(c). Getting either wrong misstates input credit.
    # e-invoice identity, straight off the invoice. The IRN is the
    # government's own unique id for this document, so matching on it
    # makes duplicate detection exact for any e-invoiced bill instead of
    # relying on a content hash plus a fuzzy vendor/number/amount
    # comparison. Indexed because that is the only reason it is stored.
    irn = models.CharField(
        max_length=64, blank=True, default="", db_index=True,
        verbose_name="IRN",
        help_text="e-invoice reference number, as printed on the invoice.",
    )
    ack_no = models.CharField(
        max_length=32, blank=True, default="",
        verbose_name="Ack No.",
        help_text="e-invoice acknowledgement number.",
    )
    # Printed on the invoice precisely because it is not always the
    # buyer's registered state. Deriving inter-state from the two GSTINs
    # is usually right and silently wrong when it is not — and getting
    # it wrong swaps IGST for CGST+SGST across the whole voucher.
    place_of_supply = models.CharField(
        max_length=120, blank=True, default="",
        help_text="Place of supply as printed. Decides IGST vs CGST+SGST.",
    )
    # A sales invoice carries the same declaration a purchase one does
    # ("Tax payable under reverse charge"), and GSTR-1 asks for it per
    # invoice. It was only ever modelled on the purchase side.
    is_reverse_charge = models.BooleanField(
        default=False,
        verbose_name="Reverse charge (RCM)",
        help_text=(
            "ON: the GST on this invoice is payable by the recipient, "
            "not by us."
        ),
    )
    discount_before_tax = models.BooleanField(
        default=False,
        verbose_name="Discount is deducted before GST",
        help_text=(
            "ON: GST is charged on (sub-total − discount). OFF: the "
            "discount comes off the total after tax."
        ),
    )
    freight_taxable = models.BooleanField(
        default=False,
        verbose_name="Freight is taxable",
        help_text=(
            "ON: freight is part of the value GST is charged on. OFF: it "
            "is added after tax."
        ),
    )
    lines_include_gst = models.BooleanField(
        default=False,
        verbose_name="Line amounts include GST",
        help_text=(
            "ON: the printed line amounts already hold their GST (MRP "
            "pricing on a retail or pharmacy bill), so the taxable value "
            "is lower than the amount. OFF: GST is added on top."
        ),
    )
    discount = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    discount_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="discount_tally_sales_analysed_bills",
    )

    cess = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    cess_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="cess_tally_sales_analysed_bills",
    )

    freight = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    freight_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="freight_tally_sales_analysed_bills",
    )

    round_off = models.DecimalField(max_digits=15, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    round_off_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="round_off_tally_sales_analysed_bills",
    )

    gst_type = models.CharField(max_length=20, choices=GSTType.choices, default=GSTType.UNKNOWN)
    note = models.TextField(blank=True, null=True, default="Enter Your Description")

    consolidate = models.BooleanField(
        default=False,
        help_text="If True, sync as single consolidated line item. If False, sync all individual line items.",
    )

    # Correction 44: inventory sync is chosen per voucher, not once for
    # the whole organisation. ``None`` means "no choice made here" and
    # the organisation's ``TallyConfig.tally_product_allow_sync`` still
    # decides, so every bill posted before this field existed keeps
    # posting exactly as it did.
    enable_inventory = models.BooleanField(
        null=True, blank=True, default=None,
        help_text=(
            "Post this voucher with stock items (True) or as plain "
            "ledger lines (False). Null falls back to the organisation's "
            "inventory sync setting."
        ),
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Tally Sales Analysed Invoice"
        verbose_name_plural = "Tally Sales Analysed Invoices"
        constraints = [
            models.UniqueConstraint(
                fields=["selected_bill"],
                name="uq_tally_sales_analyzed_selected_bill",
                condition=models.Q(selected_bill__isnull=False),
            ),
        ]

    def __str__(self) -> str:
        return (self.selected_bill.bill_munshi_name if self.selected_bill else None) or f"SalesAnalysed:{self.id}"

    def validate_gst_calculations(self):
        if not any([self.total, self.igst, self.cgst, self.sgst]):
            return
        igst = self.igst or Decimal("0")
        cgst = self.cgst or Decimal("0")
        sgst = self.sgst or Decimal("0")
        if igst < 0 or cgst < 0 or sgst < 0:
            raise ValidationError("GST amounts cannot be negative")
        if igst > 0 and (cgst > 0 or sgst > 0):
            raise ValidationError("Cannot have both IGST and CGST/SGST for the same transaction")

    def clean(self):
        super().clean()
        self.validate_gst_calculations()

    def save(self, *args, **kwargs):
        skip_validation = kwargs.pop('skip_validation', False)
        if not skip_validation:
            self.full_clean()
        super().save(*args, **kwargs)

    ROUND_OFF_THRESHOLD = Decimal("1.00")

    @property
    def taxable_base(self):
        """The value GST is charged on, or None when it is just the lines.

        Mirrors the vendor stack — see the note there for why a pre-tax
        discount is added rather than subtracted (``discount`` is stored
        signed).
        """
        from decimal import Decimal as _D
        if not (self.discount_before_tax or self.freight_taxable):
            return None
        subtotal = sum(
            (p.amount or _D("0")) for p in self.products.all()
        ) if self.pk else _D("0")
        base = subtotal
        if self.discount_before_tax:
            base += (self.discount or _D("0"))
        if self.freight_taxable:
            base += (self.freight or _D("0"))
        return float(max(base, _D("0")))

    def compute_round_off(self, save=True, keep_printed=False):
        """Recompute round_off. Same formula as the vendor stack."""
        from decimal import Decimal as _D
        self.round_off = _settle_round_off(
            _invoice_round_off(self), self.round_off,
            self.ROUND_OFF_THRESHOLD, keep_printed,
        )

        if self.round_off and self.round_off != _D("0") and not self.round_off_taxes_id:
            org = getattr(self, 'organization', None) if self.organization_id else None
            self.round_off_taxes = _pick_round_off_ledger(org, slot='round_off_ledger_sales')

        if save:
            self.save(skip_validation=True, update_fields=['round_off', 'round_off_taxes'])
        return self.round_off


class TallySalesAnalyzedProduct(BaseOrgModel):
    """Analysed line items from sales invoices."""

    GST_CHOICES = [
        ("0%", "0%"),
        ("5%", "5%"),
        ("12%", "12%"),
        ("18%", "18%"),
        ("28%", "28%"),
        ("40%", "40%"),
        ("Exempted", "Exempted"),
        ("N/A", "N/A"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    sales_bill_analyzed = models.ForeignKey(
        TallySalesAnalyzedBill, on_delete=models.CASCADE, related_name="products"
    )

    item_name = models.CharField(max_length=2000, blank=True, null=True)
    item_details = models.TextField(blank=True, null=True)
    # The sales ledger this line is credited to, the counterpart of the
    # purchase ledger on a vendor bill.
    taxes = models.ForeignKey(Ledger, on_delete=models.CASCADE, blank=True, null=True)

    price = models.DecimalField(max_digits=50, decimal_places=2, blank=True, null=True)
    quantity = models.DecimalField(
        max_digits=20, decimal_places=3, null=True, blank=True, default=0,
        help_text=(
            "As printed on the bill. Decimal because "
            "\"2.5 kg\" is an ordinary line on an Indian invoice; this "
            "column used to be a PositiveIntegerField and truncated it."
        ),
    )
    unit = models.CharField(
        max_length=24, blank=True, default="",
        help_text="Unit of measure as printed on the bill (BAGS, NOS, KG...).",
    )
    hsn = models.CharField(
        max_length=16, blank=True, default="", db_index=True,
        verbose_name="HSN/SAC",
        help_text="HSN or SAC code for this line, read off the invoice.",
    )
    amount = models.DecimalField(max_digits=50, decimal_places=2, blank=True, null=True)
    discount = models.DecimalField(
        max_digits=50, decimal_places=2, blank=True, null=True,
        default=Decimal("0"),
        verbose_name="Line discount",
        help_text=(
            "Discount shown against this line. Always applied as a "
            "reduction — the magnitude is used and the sign ignored, so "
            "an operator typing 17.70 and one typing -17.70 get the "
            "same answer. GST on this line is charged on "
            "(amount - discount)."
        ),
    )

    product_gst = models.CharField(max_length=50, choices=GST_CHOICES, blank=True, null=True)
    igst = models.DecimalField(max_digits=50, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    cgst = models.DecimalField(max_digits=50, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    sgst = models.DecimalField(max_digits=50, decimal_places=2, blank=True, null=True, default=Decimal("0"))

    cgst_ledger = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="cgst_tally_sales_products",
        help_text="Per-line CGST tax ledger (resolved from rate mapping or chosen manually).",
    )
    sgst_ledger = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="sgst_tally_sales_products",
        help_text="Per-line SGST tax ledger.",
    )
    igst_ledger = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="igst_tally_sales_products",
        help_text="Per-line IGST tax ledger.",
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Tally Sales Analysed Line Item"
        verbose_name_plural = "Tally Sales Analysed Line Items"

    def __str__(self) -> str:
        return self.item_name or f"SalesProduct:{self.id}"

    @property
    def gst_rate_decimal(self):
        if not self.product_gst:
            return Decimal("0")
        m = re.match(r"^\s*([\d.]+)\s*%?\s*$", str(self.product_gst))
        if not m:
            return Decimal("0")
        try:
            return Decimal(m.group(1))
        except Exception:
            return Decimal("0")


class TallySalesConsolidatedProduct(BaseOrgModel):
    """One rolled-up line for a sales invoice, used when consolidate=True."""

    GST_CHOICES = TallySalesAnalyzedProduct.GST_CHOICES

    id = models.UUIDField(default=uuid.uuid4, unique=True, primary_key=True, editable=False)
    sales_bill_analyzed = models.ForeignKey(
        "TallySalesAnalyzedBill", on_delete=models.CASCADE, related_name="consolidated_products",
    )

    item_name = models.CharField(max_length=2000, blank=True, null=True)
    item_details = models.TextField(blank=True, null=True)
    taxes = models.ForeignKey(Ledger, on_delete=models.CASCADE, blank=True, null=True)

    price = models.DecimalField(max_digits=50, decimal_places=2, blank=True, null=True)
    quantity = models.DecimalField(
        max_digits=20, decimal_places=3, null=True, blank=True, default=1,
        help_text=(
            "Usually 1 for consolidated items. Decimal rather than integer "
            "so a consolidated line can carry a real measured quantity."
        ),
    )
    amount = models.DecimalField(max_digits=50, decimal_places=2, blank=True, null=True)

    product_gst = models.CharField(max_length=50, choices=GST_CHOICES, blank=True, null=True)
    igst = models.DecimalField(max_digits=50, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    cgst = models.DecimalField(max_digits=50, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    sgst = models.DecimalField(max_digits=50, decimal_places=2, blank=True, null=True, default=Decimal("0"))

    # What the operator typed or picked on this row. The individual lines
    # have always kept these; without them here, saving a consolidated
    # voucher handed the row back with each one blank.
    unit = models.CharField(max_length=24, blank=True, default="")
    hsn = models.CharField(
        max_length=16, blank=True, default="", verbose_name="HSN/SAC",
    )
    discount = models.DecimalField(
        max_digits=50, decimal_places=2, blank=True, null=True,
        default=Decimal("0"), verbose_name="Line discount",
    )
    cgst_ledger = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="cgst_tally_sales_consolidated",
    )
    sgst_ledger = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="sgst_tally_sales_consolidated",
    )
    igst_ledger = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="igst_tally_sales_consolidated",
    )

    original_items_count = models.IntegerField(
        default=0, help_text="How many individual lines were rolled into this one.",
    )
    consolidation_notes = models.TextField(
        blank=True, null=True, help_text="Readable breakdown of what was rolled up.",
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Tally Sales Consolidated Line Item"
        verbose_name_plural = "Tally Sales Consolidated Line Items"

    def __str__(self) -> str:
        return self.item_name or f"SalesConsolidated:{self.id}"


# =============================================================================
# Receipt Vouchers (Upload + Analysed)
#
# Structural mirror of the Payment stack — same fields, same DR/CR
# machinery, own tables. What differs:
#
#   * the party is the customer who paid, so the FK is ``customer`` and
#     it points at a Ledger under a Sundry Debtors group;
#   * money arrives rather than leaves, so the Bank/Cash row defaults to
#     DEBIT where the payment voucher defaults to CREDIT;
#   * the Bank/Cash ledger is scoped by ``TallyConfig.receipt_parents``;
#   * the sync payload emits ``voucher_type: "Receipt"``.
#
# Everything else is identical, which is the point: the Tally connector's
# Receipt handler is its Payment handler with the voucher type changed.
# =============================================================================

class TallyReceiptBill(BaseOrgModel, TrashableMixin):
    class BillStatus(models.TextChoices):
        DRAFT = "Draft", "Draft"
        ANALYSED = "Analysed", "Analysed"
        VERIFIED = "Verified", "Verified"
        SYNCED = "Synced", "Synced"

    class BillType(models.TextChoices):
        SINGLE = "Single Invoice/File", "Single Invoice/File"
        MULTI = "Multiple Invoice/File", "Multiple Invoice/File"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    bill_munshi_name = models.CharField(max_length=100, blank=True, null=True)
    file = models.FileField(
        upload_to=bill_upload_path,
        validators=[validate_file_extension, validate_bill_file_size],
    )
    file_type = models.CharField(
        choices=BillType.choices, max_length=100, blank=True, null=True, default=BillType.SINGLE,
    )
    analysed_data = models.JSONField(default=dict, blank=True, null=True)
    status = models.CharField(
        max_length=10, choices=BillStatus.choices, default=BillStatus.DRAFT, blank=True,
    )
    process = models.BooleanField(
        default=False,
        help_text="HAS-been-analysed flag: True once AI analysis has produced ``analysed_data``.",
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tally_receipt_bills",
        null=True, blank=True,
        help_text="User who uploaded this receipt voucher",
    )

    is_duplicate = models.BooleanField(default=False)
    duplicate_description = models.TextField(blank=True, null=True)
    duplicate_score = models.FloatField(null=True, blank=True)
    duplicate_matched_bills = models.JSONField(default=list, blank=True)

    is_processing = models.BooleanField(default=False)
    processing_error = models.TextField(blank=True, null=True)
    # Coarse progress for the upload -> analysis pipeline, so the list can
    # show a real progress bar instead of an indeterminate spinner. Written
    # by the background task as it moves between steps; see
    # STAGE_PERCENT for the mapping the API exposes.
    processing_stage = models.CharField(
        max_length=20,
        choices=ProcessingStage.choices,
        default=ProcessingStage.QUEUED,
        blank=True,
        help_text="Which step of background analysis this bill is on.",
    )
    job_id = models.CharField(max_length=100, blank=True, null=True)
    content_hash = models.CharField(
        max_length=64, blank=True, null=True, db_index=True,
        help_text="SHA-256 hex digest of the uploaded file for exact-duplicate detection",
    )

    tally_synced = models.BooleanField(default=False)
    tally_sync_message = models.TextField(blank=True, null=True)

    bill_belong_your_org = models.BooleanField(default=False)
    description = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Tally Receipt Voucher"
        verbose_name_plural = "Tally Receipt Vouchers"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "bill_munshi_name"],
                name=UNIQUE_TALLY_RECEIPT_BILL_NAME,
                # Partial: historical rows keep their (sometimes duplicated) names.
                condition=Q(created_at__gte=NAME_UNIQUENESS_ENFORCED_FROM),
            ),
        ]

    def __str__(self) -> str:
        return self.bill_munshi_name or f"TallyReceiptBill:{self.id}"

    def save(self, *args, **kwargs):
        """Autogenerate ``bill_munshi_name`` as ``YYYYMMDDTP00001`` if missing.

        ``TP`` prefix = Tally Receipt (mirrors ``TE`` for expense/journal).
        """
        return save_with_unique_name(
            self,
            super().save,
            name_field="bill_munshi_name",
            code="TR",
            constraint=UNIQUE_TALLY_RECEIPT_BILL_NAME,
            should_generate=not self.bill_munshi_name,
            args=args,
            kwargs=kwargs,
        )


class TallyReceiptAnalyzedBill(BaseOrgModel, ForeignCurrencyMixin):
    class GSTType(models.TextChoices):
        IGST = "IGST", "IGST"
        CGST_SGST = "CGST_SGST", "CGST+SGST"
        UNKNOWN = "Unknown", "Unknown"

    class DebitCredit(models.TextChoices):
        CREDIT = "credit", "Credit"
        DEBIT = "debit", "Debit"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    selected_bill = models.ForeignKey(
        TallyReceiptBill, on_delete=models.CASCADE, blank=True, null=True,
        related_name="analysed_headers",
    )
    # The party the money arrives *from* — a plain customer ledger
    # picker, used for identification only (see Client Correction 26
    # below, which moved the Bank/Cash ledger to ``receipt_mode``). Blank
    # by default (see product spec) — the operator must choose it
    # themselves. Kept as an FK to Ledger so we reuse the existing
    # ledger widgets.
    customer = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="customer_tally_receipt_analysed_bills",
    )
    customer_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True,
        # A receipt is money arriving, so the Bank/Cash row is a DEBIT —
        # the opposite default to the payment voucher this mirrors.
        default=DebitCredit.DEBIT,
    )
    customer_amount = models.DecimalField(
        max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"),
    )

    # Client Correction 26: the "Customer" slot above is now a plain customer
    # ledger picker used for identification only — it is deliberately
    # NOT posted to the sync XML (no name/GST leak into <customer>). The
    # actual Bank/Cash ledger the money arrives *into* lives here,
    # populated from a dropdown scoped to ``TallyConfig.receipt_parents``.
    # It is required for verify + sync and is emitted as the Bank/Cash
    # posting (Dr/Cr from ``customer_debit_or_credit``, default CREDIT)
    # in ``prepare_receipt_sync_data`` — see receipt_bills.py.
    receipt_mode = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="receipt_mode_tally_receipt_analysed_bills",
    )

    voucher = models.CharField(max_length=255, blank=True, null=True)
    bill_no = models.CharField(max_length=50, blank=True, null=True)
    bill_date = models.DateField(blank=True, null=True)
    # Correction 2: the date the voucher is posted under in Tally, which
    # is not the date printed on the document. Tally builds the voucher
    # from this one, so it is sent in the sync payload beside bill_date.
    # Defaults to the day the bill was analysed rather than being left
    # blank, because a voucher with no date is one Tally will not take.
    voucher_date = models.DateField(blank=True, null=True)
    due_date = models.DateField(blank=True, null=True)
    gst_type = models.CharField(max_length=20, choices=GSTType.choices, default=GSTType.UNKNOWN)

    lines_include_gst = models.BooleanField(
        default=False,
        verbose_name="Line amounts include GST",
        help_text=(
            "ON: the printed line amounts already hold their GST (MRP "
            "pricing on a retail or pharmacy bill), so the taxable value "
            "is lower than the amount. OFF: GST is added on top. The "
            "purchase and sales vouchers have carried this since "
            "migration 0046; a receipt or payment can be raised against "
            "an MRP-priced document just as easily."
        ),
    )
    total = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    igst = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    igst_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="igst_tally_receipt_analysed_bills",
    )
    igst_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.CREDIT,
    )
    cgst = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    cgst_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="cgst_tally_receipt_analysed_bills",
    )
    cgst_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.CREDIT,
    )
    sgst = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    sgst_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="sgst_tally_receipt_analysed_bills",
    )
    sgst_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.CREDIT,
    )

    tds = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    tds_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="tds_tally_receipt_analysed_bills",
    )
    tds_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.DEBIT,
    )

    other_adjustment = models.DecimalField(
        max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"),
    )
    other_adjustment_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="other_adjustment_tally_receipt_analysed_bills",
    )
    other_adjustment_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.DEBIT,
    )

    round_off = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    round_off_taxes = models.ForeignKey(
        Ledger, on_delete=models.CASCADE, blank=True, null=True,
        related_name="round_off_tally_receipt_analysed_bills",
    )
    round_off_debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=10, blank=True, null=True, default=DebitCredit.DEBIT,
    )

    note = models.CharField(max_length=100, blank=True, null=True, default="Enter Your Description")

    consolidate = models.BooleanField(
        default=False,
        help_text=(
            "Off by default, like every other voucher. Receipt vouchers "
            "used to open consolidated, so the operator's first sight of "
            "the document was an aggregate and the lines it actually "
            "carries were a click away. The toggle still turns it on."
        ),
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Tally Receipt Analysed Voucher"
        verbose_name_plural = "Tally Receipt Analysed Vouchers"
        constraints = [
            models.UniqueConstraint(
                fields=["selected_bill"],
                name="uq_tally_receipt_analyzed_selected_bill",
                condition=models.Q(selected_bill__isnull=False),
            ),
        ]

    def __str__(self) -> str:
        return (self.selected_bill.bill_munshi_name if self.selected_bill else None) or f"ReceiptAnalysed:{self.id}"

    def save(self, *args, **kwargs):
        skip_validation = kwargs.pop("skip_validation", False)
        if not skip_validation:
            self.full_clean()
        super().save(*args, **kwargs)

    ROUND_OFF_THRESHOLD = Decimal("1.00")

    def compute_round_off(self, save=True, keep_printed=False):
        """Recompute round_off for a receipt voucher.

        The arithmetic lives in ``_journal_round_off`` — expense,
        payment and receipt each had their own copy of it and the
        copies drifted, which is how the printed total came to be
        ignored on all three at once.
        """
        return _journal_round_off(
            self, "customer_amount", "customer_debit_or_credit", save=save,
            keep_printed=keep_printed,
        )


class TallyReceiptAnalyzedProduct(BaseOrgModel):
    class DebitCredit(models.TextChoices):
        CREDIT = "credit", "Credit"
        DEBIT = "debit", "Debit"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    receipt_bill = models.ForeignKey(
        TallyReceiptAnalyzedBill, related_name="products", on_delete=models.CASCADE,
    )

    item_details = models.CharField(max_length=2000, blank=True, null=True)
    chart_of_accounts = models.ForeignKey(Ledger, on_delete=models.CASCADE, blank=True, null=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    # Correction 1: a receipt credits the income ledger. Debit was the
    # wrong side for this voucher type and left every new line to be
    # flipped by hand before the entry would balance.
    debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=50, blank=True, null=True, default=DebitCredit.CREDIT,
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Tally Receipt Analysed Voucher Product"
        verbose_name_plural = "Tally Receipt Analysed Voucher Products"

    def __str__(self) -> str:
        if self.receipt_bill and self.receipt_bill.selected_bill:
            return self.receipt_bill.selected_bill.bill_munshi_name or f"ReceiptProduct:{self.id}"
        return f"ReceiptProduct:{self.id}"


class TallyReceiptConsolidatedProduct(BaseOrgModel):
    """Consolidated product line for Tally Receipt Vouchers.

    Mirrors ``TallyExpenseConsolidatedProduct`` — kept separate so
    receipt-side aggregation logic can diverge later (different tax
    treatment for TDS-on-receipt, for instance).
    """
    class DebitCredit(models.TextChoices):
        CREDIT = "credit", "Credit"
        DEBIT = "debit", "Debit"

    id = models.UUIDField(default=uuid.uuid4, unique=True, primary_key=True, editable=False)
    receipt_bill = models.ForeignKey(
        "TallyReceiptAnalyzedBill", on_delete=models.CASCADE,
        related_name="consolidated_products",
    )

    item_details = models.CharField(max_length=2000, blank=True, null=True)
    chart_of_accounts = models.ForeignKey(Ledger, on_delete=models.CASCADE, blank=True, null=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True, default=Decimal("0"))
    debit_or_credit = models.CharField(
        choices=DebitCredit.choices, max_length=50, blank=True, null=True, default=DebitCredit.DEBIT,
    )

    original_entries_count = models.IntegerField(default=0)
    consolidation_notes = models.TextField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Consolidated Tally Receipt Product"
        verbose_name_plural = "Consolidated Tally Receipt Products"

    def __str__(self):
        return f"Consolidated Receipt: {self.item_details[:50] if self.item_details else 'Multiple Entries'} ({self.original_entries_count} entries)"


class TallyReceiptGstLine(BaseOrgModel):
    """Per-rate GST entry on a Tally Receipt Voucher.

    Kept identical in shape to ``TallyExpenseGstLine`` so the same
    frontend GST-lines table renders for both voucher types.
    """

    class TaxType(models.TextChoices):
        CGST = "CGST", "CGST"
        SGST = "SGST", "SGST"
        IGST = "IGST", "IGST"

    class DebitCredit(models.TextChoices):
        DEBIT = "debit", "Debit"
        CREDIT = "credit", "Credit"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, unique=True)
    receipt_bill = models.ForeignKey(
        TallyReceiptAnalyzedBill, on_delete=models.CASCADE, related_name="gst_lines",
    )
    rate = models.CharField(max_length=10, blank=True, default="")
    tax_type = models.CharField(max_length=10, choices=TaxType.choices)
    amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal("0"))
    ledger = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="tally_receipt_gst_lines",
    )
    debit_or_credit = models.CharField(
        max_length=10, choices=DebitCredit.choices, default=DebitCredit.CREDIT,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Tally Receipt GST Line"
        verbose_name_plural = "Tally Receipt GST Lines"
        ordering = ["rate", "tax_type"]

    def __str__(self) -> str:
        return f"{self.tax_type} {self.rate} ₹{self.amount} ({self.debit_or_credit})"


class ItemDescriptionMapping(BaseOrgModel):
    """What a vendor calls something, and which stock item it really is.

    Item auto-match was exact-name-only on both sides, so it almost
    never fired: a vendor's description is never the Tally item name.
    "Sadabahar Soyabadi 20 Kg" has to become "FORTUNE SOYA 15LTR", and
    no string comparison gets there. Picking the item by hand on every
    line of every bill was the most repeated action in the product.

    Nothing clever is needed to fix it. The operator already answers the
    question every time they verify a bill; this remembers the answer.
    Vendors send the same descriptions month after month, so coverage
    gets high within one billing cycle.

    The same row also remembers which line ledger the operator posted
    that wording to. That was picked by a rate-based heuristic on every
    bill, and an operator who corrected it had to correct it again the
    next month, because nothing learned from the correction. Either half
    may be absent: a line can have a ledger and no stock item, or the
    reverse, and both are worth remembering on their own.

    Scoped to (organisation, vendor, normalised description) on purpose.
    Two vendors use the same words for different goods, and one client's
    mapping must never reach another's.
    """

    vendor = models.ForeignKey(
        Ledger, on_delete=models.CASCADE,
        related_name="item_description_mappings",
        help_text="The vendor whose wording this is.",
    )
    description_key = models.CharField(
        max_length=255, db_index=True,
        help_text="Normalised description — lowercase, punctuation collapsed.",
    )
    description_sample = models.CharField(
        max_length=255, blank=True, default="",
        help_text="The description as last seen, for the admin to read.",
    )
    stock_item = models.ForeignKey(
        "tally.StockItem", on_delete=models.CASCADE,
        related_name="description_mappings",
        null=True, blank=True,
        help_text="The stock item this wording means, when one was chosen.",
    )
    ledger = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL,
        related_name="item_description_mappings_as_line_ledger",
        null=True, blank=True,
        help_text=(
            "The line ledger the operator posted this wording to. Only the "
            "purchase/sales account — never a party or tax ledger."
        ),
    )
    hit_count = models.PositiveIntegerField(default=1)
    last_used_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "tally_item_description_mapping"
        verbose_name = "Item description mapping"
        verbose_name_plural = "Item description mappings"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "vendor", "description_key"],
                name="uniq_item_mapping_per_vendor_description",
            ),
            # A row that remembers neither is a row that teaches nothing.
            models.CheckConstraint(
                check=(
                    models.Q(stock_item__isnull=False)
                    | models.Q(ledger__isnull=False)
                ),
                name="item_mapping_remembers_something",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "vendor", "description_key"]),
        ]

    def __str__(self):
        target = self.stock_item or self.ledger
        return f"{self.description_sample or self.description_key} -> {target}"


class PartyLedgerDefault(BaseOrgModel):
    """The line ledger and stock item a party's bills usually post to.

    ``ItemDescriptionMapping`` above answers "what does *this wording*
    mean", which is the right question for inventory but the wrong one
    for the expense account: a supplier who bills twenty different
    descriptions still posts all twenty to the same purchase ledger, and
    a mapping per wording learns that answer twenty times over and
    still misses the twenty-first. The answer most bills need is "what
    does *this party* post to", and that is this table.

    The two sit side by side on purpose, and the description-level
    mapping wins where it exists: it is the more specific statement
    about the same line. This one is the fallback for wording nobody has
    taught yet, which on a new bill is most of it.

    Filled either way round — the operator sets it on the suppliers
    screen (``manual``), or verifying a bill teaches it (``learned``) —
    and a hand-set default is never overwritten by learning. Learning is
    deliberately timid: it only takes the answer from a bill that gave
    one answer, a single line or several lines that all got the same
    ledger. An ambiguous bill teaches nothing, because auto-filling the
    wrong ledger is worse than auto-filling none; nobody re-reads a
    field that already looks filled.

    Not a column on ``Ledger``. ``Ledger`` mirrors Tally's masters and is
    rewritten by the master-sync ingest; what a person decided about a
    party is not a master field and does not belong in something an
    import owns.
    """

    class Source(models.TextChoices):
        LEARNED = "learned", "Learned from a verified bill"
        MANUAL = "manual", "Set by hand"

    party = models.ForeignKey(
        Ledger, on_delete=models.CASCADE,
        related_name="party_ledger_default",
        help_text="The vendor or customer this default belongs to.",
    )
    ledger = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL,
        related_name="party_ledger_defaults_as_line_ledger",
        null=True, blank=True,
        help_text=(
            "The default line ledger for this party's bills — the "
            "purchase/sales account, never a party or tax ledger."
        ),
    )
    stock_item = models.ForeignKey(
        "tally.StockItem", on_delete=models.CASCADE,
        related_name="party_ledger_defaults",
        null=True, blank=True,
        help_text="The default stock item for this party's lines.",
    )
    inventory_enabled = models.BooleanField(
        null=True, blank=True, default=None,
        help_text=(
            "Whether this party's bills post with stock items. Null "
            "means no rule, so the organisation's inventory sync "
            "setting decides."
        ),
    )
    source = models.CharField(
        max_length=10, choices=Source.choices, default=Source.LEARNED,
        help_text="Whether a person set this or a verified bill taught it.",
    )
    hit_count = models.PositiveIntegerField(default=1)
    last_used_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "tally_party_ledger_default"
        verbose_name = "Party ledger default"
        verbose_name_plural = "Party ledger defaults"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "party"],
                name="uniq_party_ledger_default_per_party",
            ),
            # A row that remembers nothing at all is a row that teaches
            # nothing. Correction 44 added a third thing it can remember:
            # whether this party's bills post with stock items. That rule
            # stands on its own — a supplier can be "always inventory"
            # without anybody having taught a ledger for them yet.
            models.CheckConstraint(
                check=(
                    models.Q(ledger__isnull=False)
                    | models.Q(stock_item__isnull=False)
                    | models.Q(inventory_enabled__isnull=False)
                ),
                name="party_default_remembers_something",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "party"]),
        ]

    def __str__(self):
        target = self.ledger or self.stock_item
        return f"{self.party} -> {target} ({self.source})"


class PartyDetail(BaseOrgModel):
    """A vendor's or customer's bank and contact details.

    Typed in by an account admin and kept out of ``Ledger`` for the
    reason ``PartyLedgerDefault`` is: Tally's import owns that table, and
    the connector's API key can read it. The values are one encrypted
    JSON object, so nothing here is readable from the database alone.
    """

    FIELDS = ("bank_name", "account_number", "ifsc", "phone", "email", "address")

    party = models.OneToOneField(
        Ledger, on_delete=models.CASCADE, related_name="party_detail",
    )
    encrypted_values = models.TextField(editable=False)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tally_party_detail"
        verbose_name = "Party bank and contact detail"

    def __str__(self):
        return f"Details of {self.party}"

    def get_values(self):
        from apps.common.services.field_crypto import decrypt_json

        return decrypt_json(self.encrypted_values)

    def set_values(self, values):
        from apps.common.services.field_crypto import encrypt_json

        self.encrypted_values = encrypt_json(values)


class PartyDetailAccess(BaseOrgModel):
    """Who saw or changed a party's details, and when.

    Names the fields that changed, never their values. The party's name
    is copied so the entry still reads after the ledger is gone.
    """

    class Action(models.TextChoices):
        VIEWED = "viewed", "Viewed"
        UPDATED = "updated", "Updated"

    party = models.ForeignKey(
        Ledger, on_delete=models.SET_NULL, null=True, related_name="+",
    )
    party_name = models.CharField(max_length=255, blank=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, related_name="+",
    )
    action = models.CharField(max_length=10, choices=Action.choices)
    fields = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "tally_party_detail_access"
        verbose_name = "Party detail access"
        verbose_name_plural = "Party detail access log"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user} {self.action} {self.party_name}"

    @classmethod
    def record(cls, party, user, action, fields=()):
        return cls.objects.create(
            organization_id=party.organization_id, party=party,
            party_name=party.name or "", user=user,
            action=action, fields=list(fields),
        )
