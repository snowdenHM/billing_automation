"""
Put the stored DR/CR sides on receipt vouchers the right way round.

Two corrections, one pass, because both are the same mistake on the same
voucher and a half-fixed receipt does not balance.

* **TDS** was stored as a credit. On a receipt the customer withholds
  the tax out of what they owe us, so it is receivable from the
  department — an asset, and a debit.
* **GST** was stored as a debit. A receipt is money arriving: the tax on
  it is output tax the business owes, so it is a credit. With the GST
  rows on the debit side the voucher never balanced — Bank was debited
  the gross while only the income line was credited.

Already-synced vouchers are left alone. The side decides which way each
ledger line posts in the payload, so it is part of the record of what
Tally received, and rewriting it would make this side disagree with the
voucher standing in Tally.

    python manage.py fix_receipt_sides --dry-run
    python manage.py fix_receipt_sides --organization <uuid>
"""

from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db import models, transaction

from apps.module.tally.models import TallyReceiptAnalyzedBill, TallyReceiptGstLine

GST_SIDE_FIELDS = ("igst_debit_or_credit", "cgst_debit_or_credit", "sgst_debit_or_credit")


class Command(BaseCommand):
    help = "Fix stored TDS (credit to debit) and GST (debit to credit) sides on receipt vouchers."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--organization", help="Limit to one organisation id.")
        parser.add_argument("--batch-size", type=int, default=500)

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        org_id = options.get("organization")
        batch_size = options["batch_size"]

        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run — nothing is saved."))

        wrong = models.Q(tds_debit_or_credit="credit")
        for field in GST_SIDE_FIELDS:
            wrong |= models.Q(**{field: "debit"})

        queryset = (
            TallyReceiptAnalyzedBill.objects.filter(wrong)
            .select_related("organization", "selected_bill")
        )
        if org_id:
            queryset = queryset.filter(organization_id=org_id)

        flagged = list(queryset.values_list("id", flat=True))
        fixed = defaultdict(int)
        lines_fixed = defaultdict(int)
        kept_synced = defaultdict(int)

        for start in range(0, len(flagged), batch_size):
            chunk = flagged[start : start + batch_size]
            with transaction.atomic():
                for row in queryset.filter(id__in=chunk):
                    org = str(row.organization)
                    if getattr(row.selected_bill, "tally_synced", False):
                        kept_synced[org] += 1
                        continue

                    changed = []
                    if row.tds_debit_or_credit == "credit":
                        row.tds_debit_or_credit = "debit"
                        changed.append("tds_debit_or_credit")
                    for field in GST_SIDE_FIELDS:
                        if getattr(row, field) == "debit":
                            setattr(row, field, "credit")
                            changed.append(field)

                    lines = TallyReceiptGstLine.objects.filter(
                        receipt_bill=row, debit_or_credit="debit"
                    )
                    count = lines.count()

                    if not dry_run:
                        if changed:
                            row.save(update_fields=changed)
                        if count:
                            lines.update(debit_or_credit="credit")

                    fixed[org] += 1
                    lines_fixed[org] += count

        verb = "would fix" if dry_run else "fixed"
        for org in sorted(set(fixed) | set(kept_synced)):
            self.stdout.write(
                f"{org}: {verb} {fixed[org]} voucher(s), "
                f"{lines_fixed[org]} GST line(s), "
                f"{kept_synced[org]} left as synced"
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"Done. {len(flagged)} with a wrong side, "
                f"{sum(fixed.values())} {verb}, "
                f"{sum(kept_synced.values())} left alone."
            )
        )
