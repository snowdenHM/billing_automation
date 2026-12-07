"""
Give already-synced vouchers the date they were actually posted under.

``voucher_date`` was added after these vouchers had gone to Tally, so it
is empty on them. Empty means "not dated yet", and the screens and the
sync payload both read that as today — which makes a posted voucher
appear to change date every morning, on a record nobody can edit because
it is locked.

What Tally actually used for them was ``bill_date``, because at the time
that was the only date in the payload. Writing it back is therefore not a
guess: it is what those vouchers carry in Tally.

Only bills already marked synced, and only where no date has been chosen.
Anything unsynced keeps defaulting to today, which is the rule for live
work.

    python manage.py backfill_voucher_dates --dry-run
    python manage.py backfill_voucher_dates --organization <uuid>
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.module.tally.models import (
    TallyExpenseAnalyzedBill,
    TallyPaymentAnalyzedBill,
    TallyReceiptAnalyzedBill,
    TallySalesAnalyzedBill,
    TallyVendorAnalyzedBill,
)

MODELS = [
    (TallyVendorAnalyzedBill, "purchase"),
    (TallySalesAnalyzedBill, "sales"),
    (TallyExpenseAnalyzedBill, "journal"),
    (TallyPaymentAnalyzedBill, "payment"),
    (TallyReceiptAnalyzedBill, "receipt"),
]


class Command(BaseCommand):
    help = "Set voucher_date = bill_date on vouchers already synced to Tally."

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

        total = 0
        skipped_no_date = 0
        for model, label in MODELS:
            queryset = (
                model.objects.filter(
                    voucher_date__isnull=True,
                    selected_bill__tally_synced=True,
                )
                .select_related("selected_bill")
            )
            if org_id:
                queryset = queryset.filter(organization_id=org_id)

            ids = list(queryset.values_list("id", flat=True))
            done = 0
            for start in range(0, len(ids), batch_size):
                chunk = ids[start : start + batch_size]
                with transaction.atomic():
                    for row in queryset.filter(id__in=chunk):
                        if row.bill_date is None:
                            # No date to copy. Left alone rather than
                            # stamped with today, which would be a date
                            # Tally never saw.
                            skipped_no_date += 1
                            continue
                        if not dry_run:
                            row.voucher_date = row.bill_date
                            row.save(update_fields=["voucher_date"])
                        done += 1

            total += done
            self.stdout.write(
                f"{label}: {len(ids)} synced without a voucher date, {done} dated"
            )

        if skipped_no_date:
            self.stdout.write(
                self.style.WARNING(
                    f"{skipped_no_date} had no bill date either and were left alone."
                )
            )
        verb = "would be dated" if dry_run else "dated"
        self.stdout.write(self.style.SUCCESS(f"Done. {total} voucher(s) {verb}."))
