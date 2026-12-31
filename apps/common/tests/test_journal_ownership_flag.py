"""A journal voucher of the organisation's own must not be flagged External.

``bill_belong_your_org`` is the column the bill serializer returns and the
frontend reads. False draws a red "External" badge on the list and puts a
warning on the record that blocks the operator until acknowledged
(``BillWarnings.jsx`` -> ``blocked = hasWarning && !acknowledged``).

The analyse path on the three journal feeds computed the ownership
verdict and then assigned it to ``ownership_validation_status`` and
``ownership_validation_message`` behind a ``hasattr`` guard. No bill model
in the project has ever carried those columns, so the assignment was a
no-op, the real flag kept its ``False`` default, and every Journal Entry,
payment voucher and receipt came up as another company's document. The
dev database showed it plainly: of 9 expense, 6 payment and 8 receipt
bills none had the flag set, while vendor and sales bills did.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.module.tally.views.journal_common import (
    process_existing_journal_analysis_data, process_journal_analysis_data,
)
from apps.module.tally.models import (
    Ledger, ParentLedger,
    TallyExpenseBill, TallyPaymentBill, TallyReceiptBill,
)
from apps.organizations.models import Organization

User = get_user_model()


def feed_for(kind):
    from apps.module.tally.views.expense_bills import EXPENSE_FEED
    from apps.module.tally.views.payment_bills import PAYMENT_FEED
    from apps.module.tally.views.receipt_bills import RECEIPT_FEED
    return {
        "expense": EXPENSE_FEED, "payment": PAYMENT_FEED, "receipt": RECEIPT_FEED,
    }[kind]


MODELS = {
    "expense": TallyExpenseBill,
    "payment": TallyPaymentBill,
    "receipt": TallyReceiptBill,
}


class JournalOwnershipFlagTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="own@journal.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Northwind Traders", owner=cls.user, created_by=cls.user,
        )
        cls.group = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        Ledger.objects.create(
            organization=cls.org, name="Office Expenses", parent=cls.group,
        )

    def bill(self, kind):
        return MODELS[kind].objects.create(
            organization=self.org, bill_munshi_name=f"OWN-{kind}",
            uploaded_by=self.user, analysed_data={},
        )

    def payload(self, party_name):
        """A payload naming *party_name* on the side the feed reads.

        The Journal Entry and the payment read ``to`` — the organisation
        is the one being billed. The receipt reads ``from`` — the
        organisation issued it. Both sides are filled with the same name
        so one payload serves all three feeds.
        """
        return {
            "invoiceNumber": "OWN-1",
            "dateIssued": "2026-12-01",
            "from": {"name": party_name, "gst_number": ""},
            "to": {"name": party_name, "gst_number": ""},
            "expenses": [
                {"description": "Rent", "amount": 1000, "category": "Rent"},
            ],
            "total": 1000,
        }

    def test_the_organisations_own_voucher_is_not_flagged(self):
        for kind in MODELS:
            with self.subTest(feed=kind):
                bill = self.bill(kind)
                process_journal_analysis_data(
                    bill, self.payload("Northwind Traders"),
                    self.org, feed_for(kind),
                )
                bill.refresh_from_db()
                self.assertTrue(
                    bill.bill_belong_your_org,
                    "the organisation's own voucher came up as External, "
                    "which blocks the record until the operator dismisses it",
                )

    def test_another_companys_voucher_is_flagged(self):
        """The check is only worth having if it still says no."""
        for kind in MODELS:
            with self.subTest(feed=kind):
                bill = self.bill(kind)
                process_journal_analysis_data(
                    bill, self.payload("Some Other Company Pvt Ltd"),
                    self.org, feed_for(kind),
                )
                bill.refresh_from_db()
                self.assertFalse(
                    bill.bill_belong_your_org,
                    "a document addressed to another company passed as "
                    "the organisation's own",
                )
                self.assertTrue(
                    bill.description,
                    "nothing was recorded to tell the operator why",
                )

    def test_the_stored_payload_path_reads_it_too(self):
        """Re-analysing a stored payload must not leave a stale verdict."""
        for kind in MODELS:
            with self.subTest(feed=kind):
                bill = self.bill(kind)
                bill.bill_belong_your_org = False
                bill.save(update_fields=['bill_belong_your_org'])

                process_existing_journal_analysis_data(
                    bill, self.payload("Northwind Traders"),
                    self.org, feed_for(kind),
                )
                bill.refresh_from_db()
                self.assertTrue(
                    bill.bill_belong_your_org,
                    "the stored-payload path never re-read ownership, so a "
                    "voucher kept whatever verdict it was given first",
                )
