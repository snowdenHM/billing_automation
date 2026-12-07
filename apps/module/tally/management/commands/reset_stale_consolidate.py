"""
Turn off Consolidate Items where nobody ever turned it on.

Correction 12 asked for consolidation off by default. The model default
and the analysis path both say off now, and the pages open off — but a
voucher saved before that still carries ``consolidate=True``, and an
explicit stored value rightly wins over the default. So a payment
voucher from October still opens consolidated, and the fix looks like it
did not take.

The flag cannot be read on its own to tell a stale value from a choice,
but it does not have to be. Saving a voucher with consolidation on
always sends a ``consolidate_prod`` array, and the save builds a
consolidated row for each entry in it. A voucher carrying the flag with
no consolidated row behind it was therefore never saved that way by a
person — it is the old analysis path, which set the flag and left the
rows alone.

That is the only case touched. A voucher with consolidated rows is left
exactly as it is, because there the flag may well be somebody's
decision.

Already-synced vouchers are left alone too. Consolidation changes the
lines in the payload, so the flag is part of the record of what Tally
received, and rewriting it would make this side disagree with the
voucher standing in Tally.

    python manage.py reset_stale_consolidate --dry-run
    python manage.py reset_stale_consolidate --organization <uuid>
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
    help = "Clear consolidate=True on vouchers that have no consolidated rows."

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
        kept_has_rows = 0
        kept_synced = 0

        for model, label in MODELS:
            queryset = model.objects.filter(consolidate=True).select_related(
                "selected_bill"
            )
            if org_id:
                queryset = queryset.filter(organization_id=org_id)

            flagged = list(queryset.values_list("id", flat=True))
            cleared = 0

            for start in range(0, len(flagged), batch_size):
                chunk = flagged[start : start + batch_size]
                with transaction.atomic():
                    for row in queryset.filter(id__in=chunk):
                        if getattr(row.selected_bill, "tally_synced", False):
                            kept_synced += 1
                            continue
                        if row.consolidated_products.exists():
                            kept_has_rows += 1
                            continue
                        if not dry_run:
                            row.consolidate = False
                            row.save(update_fields=["consolidate"])
                        cleared += 1

            total += cleared
            self.stdout.write(
                f"{label}: {len(flagged)} flagged, {cleared} cleared"
            )

        if kept_has_rows:
            self.stdout.write(
                f"{kept_has_rows} left on — they have consolidated rows, "
                "so the flag may be somebody's choice."
            )
        if kept_synced:
            self.stdout.write(
                f"{kept_synced} left on — already synced, so the flag is part "
                "of what Tally received."
            )

        verb = "would be cleared" if dry_run else "cleared"
        self.stdout.write(self.style.SUCCESS(f"Done. {total} voucher(s) {verb}."))
