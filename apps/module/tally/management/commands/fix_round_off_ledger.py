"""
Re-stamp bills that were given the wrong Round Off ledger.

``_pick_round_off_ledger`` used to read only ``round_off_parents`` — the
parent GROUP — and take the first ledger under it in alphabetical order.
The ledger the operator actually mapped under Additional Adjustments
(``TallyConfig.round_off_ledger``, or ``..._sales`` on the sales side)
was written by the setup page and read by nothing. On an organisation
whose Indirect Expenses begin with "Office Rent", every bill was stamped
Office Rent while the mapping said Round Off.

The picker now reads the mapping first. This command repairs the bills
that were stamped before that fix.

Only touches a bill when ALL of these hold:

* the organisation has an explicit mapping saved for that slot — with no
  mapping there is nothing to restore it to, and rewriting to the same
  alphabetical guess would be churn;
* the bill already carries some round-off ledger that differs from it —
  a blank field is left blank, because the page fills those itself and a
  bill with no round off does not need one;
* the bill is NOT synced to Tally. A synced voucher's stored ledger is
  part of the record of what Tally received. Rewriting it would make
  this side disagree with the voucher standing in Tally, and would not
  change the voucher there. Use --include-synced to override, knowing
  that.

    python manage.py fix_round_off_ledger --dry-run
    python manage.py fix_round_off_ledger --organization <uuid>
"""

from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.module.tally.models import (
    TallyConfig,
    TallyExpenseAnalyzedBill,
    TallyPaymentAnalyzedBill,
    TallyReceiptAnalyzedBill,
    TallySalesAnalyzedBill,
    TallyVendorAnalyzedBill,
)

# Which Additional-Adjustments slot each voucher reads. A receipt is money
# coming in, so it takes the sales-side mapping; expense and payment take
# the purchase one. Mirrors the branch in ``models.py``.
MODELS = (
    (TallyVendorAnalyzedBill, "round_off_ledger"),
    (TallyExpenseAnalyzedBill, "round_off_ledger"),
    (TallyPaymentAnalyzedBill, "round_off_ledger"),
    (TallySalesAnalyzedBill, "round_off_ledger_sales"),
    (TallyReceiptAnalyzedBill, "round_off_ledger_sales"),
)


class Command(BaseCommand):
    help = "Re-stamp bills whose Round Off ledger ignored the saved mapping."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--organization", help="Limit to one organisation id.")
        parser.add_argument(
            "--include-synced",
            action="store_true",
            help="Also rewrite bills already synced to Tally (see module docstring).",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        org_id = options.get("organization")
        include_synced = options["include_synced"]

        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run — nothing is saved."))

        configs = TallyConfig.objects.select_related(
            "organization", "round_off_ledger", "round_off_ledger_sales",
        )
        if org_id:
            configs = configs.filter(organization_id=org_id)

        # slot -> {organization_id: mapped ledger id}
        mapped = defaultdict(dict)
        for config in configs:
            for _, slot in MODELS:
                ledger_id = getattr(config, f"{slot}_id", None)
                if ledger_id:
                    mapped[slot][config.organization_id] = ledger_id

        if not any(mapped.values()):
            self.stdout.write(
                "No organisation has a Round Off ledger mapped — nothing to restore to."
            )
            return

        total = 0
        for model, slot in MODELS:
            by_org = mapped[slot]
            if not by_org:
                continue

            queryset = model.objects.filter(
                organization_id__in=by_org,
                round_off_taxes__isnull=False,
            ).select_related("selected_bill")
            if org_id:
                queryset = queryset.filter(organization_id=org_id)

            fixed = 0
            skipped_synced = 0
            for bill in queryset.iterator(chunk_size=500):
                correct_id = by_org[bill.organization_id]
                if bill.round_off_taxes_id == correct_id:
                    continue
                if not include_synced and getattr(
                    bill.selected_bill, "tally_synced", False
                ):
                    skipped_synced += 1
                    continue

                if not dry_run:
                    with transaction.atomic():
                        bill.round_off_taxes_id = correct_id
                        bill.save(
                            skip_validation=True,
                            update_fields=["round_off_taxes"],
                        )
                fixed += 1

            total += fixed
            if fixed or skipped_synced:
                self.stdout.write(
                    f"{model.__name__}: {fixed} re-stamped"
                    + (f", {skipped_synced} left (already in Tally)" if skipped_synced else "")
                )

        verb = "would be re-stamped" if dry_run else "re-stamped"
        self.stdout.write(self.style.SUCCESS(f"{total} bill(s) {verb}."))
