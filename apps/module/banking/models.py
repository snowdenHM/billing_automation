"""Bank statements and the transactions read out of them.

Three tables, and the middle one is the point of the feature:

* :class:`BankStatement` — the uploaded file, listed like a purchase bill.
* :class:`BankColumnMapping` — which column of *this bank's export* is the
  date, the description, the deposit and the withdrawal. Learned once from
  the operator and re-applied by header signature forever after, so the
  second statement from the same bank needs no mapping step at all. The
  sibling of ``PartyLedgerDefault`` and ``ItemDescriptionMapping``.
* :class:`BankTransaction` — one statement row, plus the ledger and GST the
  operator adds, plus the voucher type it posts as.
"""

from __future__ import annotations

import os
import uuid
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from apps.common.bill_naming import (
    NAME_UNIQUENESS_ENFORCED_FROM,
    save_with_unique_name,
)
from apps.common.validators import validate_bill_file_size
from apps.organizations.models import Organization

UNIQUE_BANK_STATEMENT_NAME = "uniq_banking_statement_org_name"


class BaseOrgModel(models.Model):
    """Scopes a banking record to one Organization."""

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="banking_%(class)ss",
    )

    class Meta:
        abstract = True


#: First bytes that identify a statement upload. Only PDF and xlsx are
#: here: a CSV has no signature, and an .xls can be any of three container
#: formats. An extension is a label the uploader chose, so a `.pdf` that
#: is really an HTML error page or a zip is refused before any parser
#: opens it — the same discipline as ``validators._MAGIC_BYTES``.
_STATEMENT_MAGIC_BYTES = {
    ".pdf": (b"%PDF-",),
    ".xlsx": (b"PK\x03\x04",),
}


def validate_statement_extension(value):
    """Allow only the exports the parser can actually read.

    Deliberately NOT ``apps.common.validators.validate_file_extension``:
    that one allows images, which have no table in them at all. PDF is
    here because ``pdf_table`` reconstructs its grid; a scan with no text
    layer still gets through this check and is refused, with a reason, at
    analysis.
    """
    allowed = {".xlsx", ".xls", ".csv", ".pdf"}
    ext = os.path.splitext(getattr(value, "name", ""))[1].lower()
    if ext not in allowed:
        raise ValidationError(
            f"Unsupported file '{ext}'. Upload the statement as Excel, CSV or PDF "
            f"({', '.join(sorted(allowed))})."
        )

    signatures = _STATEMENT_MAGIC_BYTES.get(ext)
    if not signatures:
        return
    try:
        pos = value.tell() if hasattr(value, "tell") else None
        if hasattr(value, "seek"):
            value.seek(0)
        head = value.read(8)
        if hasattr(value, "seek"):
            # The caller still has to save this file; a consumed stream
            # writes zero bytes.
            value.seek(pos if pos is not None else 0)
    except Exception:
        return

    if not head:
        raise ValidationError("The file is empty.")
    if not any(head.startswith(sig) for sig in signatures):
        raise ValidationError(
            f"This file is named '{ext}' but its contents are not a valid "
            f"{ext.lstrip('.').upper()}. Re-export it and upload again."
        )


def statement_upload_path(instance, filename):
    """``bank-statements/<org_id>/<filename>`` — per-tenant, as bills are."""
    org_id = getattr(instance, "organization_id", None)
    safe_name = filename.replace("/", "_").replace("\\", "_")
    return f"bank-statements/{org_id}/{safe_name}" if org_id else f"bank-statements/{safe_name}"


class BankStatement(BaseOrgModel):
    class Status(models.TextChoices):
        DRAFT = "Draft", "Draft"
        ANALYSED = "Analysed", "Analysed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    statement_name = models.CharField(max_length=100, blank=True, null=True)
    file = models.FileField(
        upload_to=statement_upload_path,
        validators=[validate_statement_extension, validate_bill_file_size],
    )
    original_filename = models.CharField(max_length=255, blank=True, default="")

    # Which of the org's own bank/cash accounts this statement belongs to.
    # Required: it is one side of every voucher the statement produces, and
    # it is part of the row hash that stops a re-upload double-posting.
    bank_ledger = models.ForeignKey(
        "tally.Ledger",
        on_delete=models.PROTECT,
        related_name="bank_statements",
    )

    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.DRAFT, blank=True,
    )
    content_hash = models.CharField(
        max_length=64, blank=True, null=True, db_index=True,
        help_text="SHA-256 of the uploaded file — exact re-upload detection.",
    )
    is_duplicate = models.BooleanField(default=False)
    duplicate_description = models.TextField(blank=True, null=True)

    # The header row as the parser normalised it, and the mapping actually
    # used. Kept on the statement as well as in BankColumnMapping so a
    # statement always says how it was read, even after the remembered
    # mapping is changed.
    header_signature = models.CharField(max_length=64, blank=True, default="", db_index=True)
    column_map = models.JSONField(default=dict, blank=True)

    row_count = models.PositiveIntegerField(default=0)
    duplicate_row_count = models.PositiveIntegerField(
        default=0,
        help_text="Rows skipped at analysis because the same row was already imported.",
    )
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)

    processing_error = models.TextField(blank=True, null=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="bank_statements",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Bank Statement"
        verbose_name_plural = "Bank Statements"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "statement_name"],
                name=UNIQUE_BANK_STATEMENT_NAME,
                condition=models.Q(created_at__gte=NAME_UNIQUENESS_ENFORCED_FROM),
            ),
        ]

    def __str__(self) -> str:
        return self.statement_name or f"BankStatement:{self.id}"

    def save(self, *args, **kwargs):
        """Autogenerate ``statement_name`` as ``YYYYMMDDBS00001`` if missing."""
        return save_with_unique_name(
            self,
            super().save,
            name_field="statement_name",
            code="BS",
            constraint=UNIQUE_BANK_STATEMENT_NAME,
            should_generate=not self.statement_name,
            args=args,
            kwargs=kwargs,
        )


class BankColumnMapping(BaseOrgModel):
    """Which column of a bank's export is which, remembered per org.

    Keyed on the *header signature* rather than on the bank, because the
    signature is what the next upload can actually be matched against: the
    operator does not retype the bank's name, they hand over another file
    with the same header row. ``bank_ledger`` rides along so the setup
    screen can say whose mapping this is.

    ``source="manual"`` beats learning, the same rule as
    ``PartyLedgerDefault``: an operator who mapped the columns by hand has
    said what this export means, and a later guess does not get to argue.
    """

    class Source(models.TextChoices):
        LEARNED = "learned", "Learned"
        MANUAL = "manual", "Manual"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    header_signature = models.CharField(max_length=64, db_index=True)
    header_sample = models.TextField(
        blank=True, default="",
        help_text="The header row as last seen, for a human to recognise.",
    )
    bank_ledger = models.ForeignKey(
        "tally.Ledger",
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="bank_column_mappings",
    )
    column_map = models.JSONField(
        default=dict,
        help_text='{"date": 0, "description": 1, "withdrawal": 4, "deposit": 5}',
    )
    source = models.CharField(max_length=16, choices=Source.choices, default=Source.MANUAL)
    hit_count = models.PositiveIntegerField(default=1)
    last_used_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Bank column mapping"
        verbose_name_plural = "Bank column mappings"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "header_signature"],
                name="uniq_bank_column_mapping_per_signature",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.header_sample[:60]} -> {self.column_map}"


class BankTransaction(BaseOrgModel):
    """One statement row and everything the operator adds to it."""

    class Status(models.TextChoices):
        DRAFT = "Draft", "Draft"
        SYNCED = "Synced", "Synced"

    class VoucherType(models.TextChoices):
        RECEIPT = "Receipt", "Receipt"
        PAYMENT = "Payment", "Payment"
        CONTRA = "Contra", "Contra"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    statement = models.ForeignKey(
        BankStatement, on_delete=models.CASCADE, related_name="transactions",
    )
    bank_ledger = models.ForeignKey(
        "tally.Ledger", on_delete=models.PROTECT, related_name="bank_transactions",
    )
    row_index = models.PositiveIntegerField(default=0)

    # --- from the statement ---
    txn_date = models.DateField(null=True, blank=True)
    description = models.TextField(blank=True, default="")
    deposit = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal("0.00"))
    withdrawal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal("0.00"))

    # --- ours ---
    ledger = models.ForeignKey(
        "tally.Ledger", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="bank_transaction_lines",
        help_text="The other side of the voucher — party or chart-of-accounts ledger.",
    )
    voucher_type = models.CharField(
        max_length=10, choices=VoucherType.choices, default=VoucherType.RECEIPT,
    )
    voucher_date = models.DateField(
        null=True, blank=True,
        help_text="Date the voucher posts under in Tally. Blank until the "
                  "operator sets it or the row is synced, which stamps "
                  "that day.",
    )
    voucher_type_locked = models.BooleanField(
        default=False,
        help_text="True once the operator set the voucher type by hand; "
                  "re-classification on a ledger change then leaves it alone.",
    )

    enable_gst = models.BooleanField(default=False)
    gst_rate = models.CharField(max_length=10, blank=True, default="")
    taxable_value = models.DecimalField(
        max_digits=15, decimal_places=2, default=Decimal("0.00"),
        help_text="Bank amount less GST.",
    )
    igst = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal("0.00"))
    cgst = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal("0.00"))
    sgst = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal("0.00"))
    igst_ledger = models.ForeignKey(
        "tally.Ledger", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    cgst_ledger = models.ForeignKey(
        "tally.Ledger", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    sgst_ledger = models.ForeignKey(
        "tally.Ledger", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )

    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.DRAFT, blank=True,
    )
    tally_synced = models.BooleanField(default=False, db_index=True)
    tally_sync_message = models.TextField(blank=True, null=True)

    # Identity of the *transaction*, not of the row in a file: the same
    # movement arriving again in an overlapping statement hashes the same
    # and is skipped at import. ``occurrence`` is folded in so two
    # genuinely identical charges on one day survive as two rows.
    row_hash = models.CharField(max_length=64, db_index=True)

    # When the sync feed last handed this voucher to the Tally bridge.
    # The feed serves a voucher once and then stops: the bridge confirms
    # a posting through ``transactions/tally_status/``, which the
    # connector does not implement for banking yet, so without this the
    # same voucher would be served on every poll and Tally would receive
    # it again each time. A voucher that did not arrive is visible — the
    # row still reads Queued — and the operator re-sends it deliberately
    # with To Draft and Sync. A duplicate voucher is invisible and
    # corrupts the books, so of the two this is the safer failure.
    # Once the bridge calls back, this stops mattering: a confirmed row
    # leaves the feed on ``tally_synced`` as it always did.
    handed_over_at = models.DateTimeField(null=True, blank=True, db_index=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Bank Transaction"
        verbose_name_plural = "Bank Transactions"
        ordering = ["txn_date", "row_index"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "row_hash"],
                name="uniq_bank_transaction_per_row_hash",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "status"]),
        ]

    def __str__(self) -> str:
        return f"{self.txn_date} {self.description[:40]}"

    @property
    def amount(self) -> Decimal:
        """The bank amount, whichever column it came from."""
        return self.deposit if self.deposit else self.withdrawal
