"""Consolidation off by default; inclusive-GST lines on every voucher.

Two client corrections that are both about what a voucher looks like
the first time it is opened.

**Consolidation.** "Keep Consolidated items off for all the vouchers by
default." Two things forced it on: the payment and receipt models
defaulted to True, and analysis flipped the flag for any bill with two
or more lines on all three journal vouchers. So the operator's first
sight of a document was an aggregate, and the lines the bill actually
carries were behind a toggle. The consolidated row is still built — the
toggle has to have something to turn on — it just is not turned on for
them.

**Lines include GST.** "Add Including GST tab for Receipt voucher and
Payment Voucher." Purchase and sales have carried ``lines_include_gst``
since migration 0046; an MRP-priced document can just as easily be
receipted or paid, and without the flag the operator had to restate
every line by hand.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.module.tally.models import (
    TallyExpenseAnalyzedBill, TallyPaymentAnalyzedBill,
    TallyReceiptAnalyzedBill, TallySalesAnalyzedBill,
    TallyVendorAnalyzedBill,
)
from apps.organizations.models import Organization

User = get_user_model()

ANALYSED_BILL_MODELS = (
    TallyVendorAnalyzedBill, TallySalesAnalyzedBill,
    TallyExpenseAnalyzedBill, TallyPaymentAnalyzedBill,
    TallyReceiptAnalyzedBill,
)

#: Every voucher now carries ``lines_include_gst``. The journal entry
#: was the last one without it; the client asked for it on 2026-12-25.
INCLUSIVE_GST_MODELS = ANALYSED_BILL_MODELS


class VoucherDefaultsTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        owner = User.objects.create_user(
            email="defaults@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Defaults Org", owner=owner, created_by=owner,
        )

    # -- consolidation --------------------------------------------------
    def test_no_voucher_opens_consolidated(self):
        for model in ANALYSED_BILL_MODELS:
            with self.subTest(model=model.__name__):
                bill = model.objects.create(organization=self.org)
                self.assertFalse(
                    bill.consolidate,
                    f"{model.__name__} still opens consolidated",
                )

    def test_nothing_in_the_views_forces_consolidation_on(self):
        """The model default is only half of it.

        Analysis used to flip the flag after creating the consolidated
        row, which defeated any default the model declared. Asserted
        over the source because the behaviour is a line of code in a
        path that needs a full AI analysis to reach.
        """
        import pathlib

        # apps/common/tests/<this file> -> parents[2] is `apps`.
        views = pathlib.Path(__file__).resolve().parents[2] / "module/tally/views"
        files = sorted(views.glob("*.py"))
        self.assertGreater(
            len(files), 5,
            f"the scan found no view files under {views} — it is not "
            "actually checking anything",
        )
        offenders = []
        for path in files:
            for n, line in enumerate(path.read_text().splitlines(), start=1):
                if "consolidate = True" in line and not line.strip().startswith("#"):
                    offenders.append(f"{path.name}:{n}: {line.strip()}")
        self.assertEqual(
            offenders, [],
            "a view forces consolidation on:\n" + "\n".join(offenders),
        )

    # -- inclusive GST --------------------------------------------------
    def test_every_voucher_can_hold_inclusive_lines(self):
        """Purchase, sales, receipt, payment and the journal entry."""
        for model in INCLUSIVE_GST_MODELS:
            with self.subTest(model=model.__name__):
                bill = model.objects.create(organization=self.org)
                self.assertFalse(
                    bill.lines_include_gst,
                    f"{model.__name__} defaults to inclusive lines",
                )
                bill.lines_include_gst = True
                bill.save(update_fields=["lines_include_gst"])
                bill.refresh_from_db()
                self.assertTrue(bill.lines_include_gst)

    def test_the_journal_entry_stores_the_flag_the_page_sends(self):
        """The toggle is only real if the update path reads the key."""
        from apps.module.tally.views.expense_bills import (
            update_analyzed_expense_bill_data,
        )

        bill = TallyExpenseAnalyzedBill.objects.create(organization=self.org)
        update_analyzed_expense_bill_data(
            bill, {"lines_include_gst": True}, self.org,
        )
        bill.refresh_from_db()
        self.assertTrue(
            bill.lines_include_gst,
            "the journal entry dropped the inclusive-GST flag on save",
        )

    def test_the_journal_entry_keeps_the_flag_when_the_key_is_absent(self):
        """A client that does not send it must not switch it off."""
        from apps.module.tally.views.expense_bills import (
            update_analyzed_expense_bill_data,
        )

        bill = TallyExpenseAnalyzedBill.objects.create(
            organization=self.org, lines_include_gst=True,
        )
        update_analyzed_expense_bill_data(bill, {"note": "x"}, self.org)
        bill.refresh_from_db()
        self.assertTrue(bill.lines_include_gst)
