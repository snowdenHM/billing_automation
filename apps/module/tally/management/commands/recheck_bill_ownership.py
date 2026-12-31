"""
Re-run the ownership check over bills that are already analysed.

Correction 10: an organisation registered under a short trade name had
its own bills flagged External, because the name score never reached the
threshold. The matching now accepts a short name that opens the printed
one, but the verdict is stored on the row — so bills analysed before the
fix keep the old flag until something recomputes them. Re-analysing each
bill by hand does it one at a time; this does the whole organisation.

Unlike ``populate_ownership_fields``, which only fills rows that have no
verdict yet, this one recomputes rows that already have one, and uses the
same ``from``/``to`` party each bill type's own view uses — a purchase
bill is matched against who it was billed TO, a sales bill against who
issued it.

    python manage.py recheck_bill_ownership --dry-run
    python manage.py recheck_bill_ownership --organization <uuid>
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.common.services.ownership import validate_bill_ownership_simple
from apps.module.tally.models import (
    TallyExpenseBill,
    TallyPaymentBill,
    TallyReceiptBill,
    TallySalesBill,
    TallyVendorBill,
)

# The party that should be the organisation itself, per bill type.
BILL_TYPES = [
    (TallyVendorBill, "to", "purchase"),
    (TallySalesBill, "from", "sales"),
    # "to", not "from" — see validate_receipt_bill_ownership in
    # tally/views/receipt_bills.py.
    (TallyReceiptBill, "to", "receipt"),
    (TallyPaymentBill, "to", "payment"),
    (TallyExpenseBill, "to", "journal"),
]


class Command(BaseCommand):
    help = "Recompute bill_belong_your_org / description for analysed bills."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would change without saving.",
        )
        parser.add_argument(
            "--organization",
            help="Limit to one organisation id.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=200,
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        org_id = options.get("organization")
        batch_size = options["batch_size"]

        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run — nothing is saved."))

        total_changed = 0
        for model, check_field, label in BILL_TYPES:
            queryset = (
                model.objects.filter(analysed_data__isnull=False)
                .exclude(analysed_data={})
                .select_related("organization")
            )
            if org_id:
                queryset = queryset.filter(organization_id=org_id)

            ids = list(queryset.values_list("id", flat=True))
            changed = 0
            rewritten = 0
            for start in range(0, len(ids), batch_size):
                chunk = ids[start : start + batch_size]
                with transaction.atomic():
                    for bill in queryset.filter(id__in=chunk):
                        if not bill.organization:
                            continue
                        belongs, description = validate_bill_ownership_simple(
                            bill.analysed_data,
                            bill.organization,
                            check_field=check_field,
                            allow_empty=True,
                        )
                        if (
                            bill.bill_belong_your_org == belongs
                            and bill.description == description
                        ):
                            continue
                        was = bill.bill_belong_your_org
                        flipped = was != belongs
                        if not dry_run:
                            bill.bill_belong_your_org = belongs
                            bill.description = description
                            bill.save(
                                update_fields=[
                                    "bill_belong_your_org",
                                    "description",
                                ]
                            )
                        rewritten += 1
                        if flipped:
                            changed += 1
                            self.stdout.write(
                                f"  {bill.bill_munshi_name}: "
                                f"{'external' if not was else 'ours'} -> "
                                f"{'ours' if belongs else 'external'}"
                            )

            total_changed += changed
            self.stdout.write(
                f"{label}: {len(ids)} analysed, {changed} re-flagged, "
                f"{rewritten - changed} reason text updated"
            )

        self.stdout.write(
            self.style.SUCCESS(f"Done. {total_changed} bill(s) re-flagged.")
        )
