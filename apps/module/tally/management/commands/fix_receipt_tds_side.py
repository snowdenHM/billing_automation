"""
Flip stored TDS from credit to debit on receipt vouchers.

Correction 28: on a receipt the customer withholds the tax out of what
they owe us, so it is receivable from the department — an asset, and a
debit. The model default and both save paths say debit now, but a
voucher saved before that still carries ``credit`` and the stored value
rightly wins over the default.

Already-synced vouchers are left alone. The side decides which way the
TDS ledger line posts in the payload, so it is part of the record of
what Tally received, and rewriting it would make this side disagree with
the voucher standing in Tally.

    python manage.py fix_receipt_tds_side --dry-run
    python manage.py fix_receipt_tds_side --organization <uuid>
"""

from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.module.tally.models import TallyReceiptAnalyzedBill


class Command(BaseCommand):
    help = "Set tds_debit_or_credit=debit on receipt vouchers stored as credit."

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

        queryset = TallyReceiptAnalyzedBill.objects.filter(
            tds_debit_or_credit="credit"
        ).select_related("organization", "selected_bill")
        if org_id:
            queryset = queryset.filter(organization_id=org_id)

        flagged = list(queryset.values_list("id", flat=True))
        flipped = defaultdict(int)
        kept_synced = defaultdict(int)

        for start in range(0, len(flagged), batch_size):
            chunk = flagged[start : start + batch_size]
            with transaction.atomic():
                for row in queryset.filter(id__in=chunk):
                    org = str(row.organization)
                    if getattr(row.selected_bill, "tally_synced", False):
                        kept_synced[org] += 1
                        continue
                    if not dry_run:
                        row.tds_debit_or_credit = "debit"
                        row.save(update_fields=["tds_debit_or_credit"])
                    flipped[org] += 1

        verb = "would flip" if dry_run else "flipped"
        for org in sorted(set(flipped) | set(kept_synced)):
            self.stdout.write(
                f"{org}: {verb} {flipped[org]}, "
                f"{kept_synced[org]} left as synced"
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"Done. {len(flagged)} stored as credit, "
                f"{sum(flipped.values())} {verb}, "
                f"{sum(kept_synced.values())} left alone."
            )
        )
