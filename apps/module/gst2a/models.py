"""GSTR-2A import: the uploaded workbook and the rate lines parsed out of it.

A 2A export is not a list of invoices. It is a list of *rate lines*, and
every invoice is followed by a subtotal row whose invoice number carries
a ``-Total`` suffix. One invoice with two GST rates occupies three rows.
So the sheet is stored as it is read — one ``Gst2ARow`` per rate line —
and the voucher is built from a group of rows sharing an invoice key.

Nothing here posts to Tally. The rows are turned into ordinary Purchase,
Payment or Journal bills by :mod:`.services`, which is also the only place
that knows how a voucher is shaped.
"""

import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models

from apps.organizations.models import Organization

from .validators import gst2a_upload_path, validate_gst2a_extension


class Gst2AImport(models.Model):
    """One uploaded GSTR-2A workbook."""

    class Status(models.TextChoices):
        # Read, but its rows are not in GST Transactions yet.
        PARSED = "Parsed", "Parsed"
        # Analysed: its rows are in GST Transactions.
        IMPORTED = "Imported", "Imported"
        FAILED = "Failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="gst2a_imports",
    )
    file = models.FileField(
        upload_to=gst2a_upload_path, validators=[validate_gst2a_extension],
    )
    original_name = models.CharField(max_length=255, blank=True, default="")
    # SHA-256 of the workbook. Re-uploading a file the organisation has
    # already imported returns that import instead of making a second one,
    # which is half of "re-importing must not duplicate"; the other half is
    # the row uniqueness below.
    content_hash = models.CharField(max_length=64, db_index=True)
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.PARSED,
    )
    parse_error = models.TextField(blank=True, default="")
    invoice_count = models.IntegerField(default=0)
    line_count = models.IntegerField(default=0)
    subtotal_rows_skipped = models.IntegerField(default=0)
    # Per-invoice disagreements between the sheet's own ``-Total`` row and
    # the rate lines it subtotals. A mismatch means the export is damaged;
    # the rows are still imported and the operator is shown the gap.
    checksum_mismatches = models.JSONField(default=list, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="gst2a_imports",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "GSTR-2A Import"
        verbose_name_plural = "GSTR-2A Imports"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "content_hash"],
                name="uq_gst2a_import_org_hash",
            ),
        ]

    def __str__(self) -> str:
        return self.original_name or f"Gst2AImport:{self.id}"


#: Rows already turned into a voucher, whichever feed it went to.
_POSTED = (
    models.Q(expense_bill__isnull=False)
    | models.Q(vendor_bill__isnull=False)
    | models.Q(payment_bill__isnull=False)
)


class Gst2ARowQuerySet(models.QuerySet):
    def posted(self):
        return self.filter(_POSTED)

    def pending(self):
        return self.exclude(_POSTED)


class Gst2ARow(models.Model):
    """One rate line of one 2A invoice, plus the ledgers it posts to."""

    class VoucherType(models.TextChoices):
        PURCHASE = "Purchase", "Purchase"
        PAYMENT = "Payment", "Payment"
        JOURNAL = "Journal", "Journal"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="gst2a_rows",
    )
    source_import = models.ForeignKey(
        Gst2AImport, on_delete=models.CASCADE, related_name="rows",
    )
    row_number = models.IntegerField(default=0)

    supplier_gstin = models.CharField(max_length=20, blank=True, default="")
    supplier_name = models.CharField(max_length=255, blank=True, default="")
    invoice_number = models.CharField(max_length=120, blank=True, default="")
    invoice_type = models.CharField(max_length=20, blank=True, default="")
    invoice_date = models.DateField(null=True, blank=True)
    invoice_value = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal("0"))
    place_of_supply = models.CharField(max_length=120, blank=True, default="")
    reverse_charge = models.BooleanField(default=False)

    rate = models.CharField(max_length=10, blank=True, default="")
    taxable_value = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal("0"))
    igst = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal("0"))
    cgst = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal("0"))
    sgst = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal("0"))
    cess = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal("0"))

    # ``<gstin>|<invoice number>|<yyyy-mm-dd>``. The rate lines of one
    # invoice share it, and it is what groups them into a single voucher.
    invoice_key = models.CharField(max_length=180, db_index=True)

    vendor_ledger = models.ForeignKey(
        "tally.Ledger", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="gst2a_vendor_rows",
    )
    expense_ledger = models.ForeignKey(
        "tally.Ledger", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="gst2a_expense_rows",
    )
    igst_ledger = models.ForeignKey(
        "tally.Ledger", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="gst2a_igst_rows",
    )
    cgst_ledger = models.ForeignKey(
        "tally.Ledger", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="gst2a_cgst_rows",
    )
    sgst_ledger = models.ForeignKey(
        "tally.Ledger", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="gst2a_sgst_rows",
    )

    # These three belong to the invoice, not to the rate line: its rows make
    # one voucher, so they are always written to all of them together.
    voucher_type = models.CharField(
        max_length=10, choices=VoucherType.choices, default=VoucherType.JOURNAL,
    )
    voucher_date = models.DateField(
        null=True, blank=True,
        help_text="Date the voucher posts under in Tally. Blank means the "
                  "day it is synced, as on every other voucher.",
    )

    payment_ledger = models.ForeignKey(
        "tally.Ledger", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="gst2a_payment_rows",
        help_text="Bank or cash account a Payment voucher is paid from.",
    )

    # The voucher this row became. One of the three, by voucher type.
    expense_bill = models.ForeignKey(
        "tally.TallyExpenseBill", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="gst2a_rows",
    )
    vendor_bill = models.ForeignKey(
        "tally.TallyVendorBill", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="gst2a_rows",
    )
    payment_bill = models.ForeignKey(
        "tally.TallyPaymentBill", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="gst2a_rows",
    )

    objects = Gst2ARowQuerySet.as_manager()

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "GSTR-2A Row"
        verbose_name_plural = "GSTR-2A Rows"
        ordering = ["invoice_date", "invoice_number", "rate"]
        constraints = [
            # An invoice's rate line exists once per organisation, whichever
            # workbook it arrived in. A second export covering the same month
            # refreshes these rows rather than adding a parallel set.
            models.UniqueConstraint(
                fields=["organization", "invoice_key", "rate"],
                name="uq_gst2a_row_org_invoice_rate",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.invoice_number} @ {self.rate}"

    @property
    def bill(self):
        """The voucher this row became, or ``None`` while it is pending."""
        return self.expense_bill or self.vendor_bill or self.payment_bill

    @property
    def sync_state(self) -> str:
        """Where the invoice stands on its way to Tally.

        Draft (no voucher yet), then the voucher's own Analysed and
        Verified, then Queued until Tally confirms it, then Synced.
        """
        bill = self.bill
        if bill is None:
            return "Draft"
        if bill.is_deleted:
            return "In Trash"
        if bill.tally_synced:
            return "Synced"
        return "Queued" if bill.status == bill.BillStatus.SYNCED else bill.status
