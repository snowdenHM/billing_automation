"""The Journal Entry feed must read the bill number the AI gave it.

The prompt emits ``invoiceNumber`` for every feed. The Tally expense
module — the Journal Entry screen — read ``billNumber`` only, on both its
analysis paths and in its schema-shaped branch. That key has never been
emitted, so analysis stored a blank bill number on every Journal Entry
and the operator retyped it at verify. Duplicate detection reads
``invoiceNumber`` as well, so it had nothing to match on either.

Checked against the bills on the dev database before the fix: every
stored payload had ``invoiceNumber`` populated and ``billNumber`` absent,
and several analysed vouchers carried an empty ``bill_no`` beside an
invoice number sitting in their own payload.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.module.tally.models import (
    Ledger, ParentLedger, TallyExpenseBill, TallyPaymentBill, TallyReceiptBill,
)
from apps.module.tally.views.expense_bills import (
    process_existing_expense_analysis_data, process_expense_analysis_data,
)
from apps.module.tally.views.payment_bills import process_payment_analysis_data
from apps.module.tally.views.receipt_bills import process_receipt_analysis_data
from apps.organizations.models import Organization

User = get_user_model()


class JournalEntryBillNumberTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="billno@journal.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Bill Number Org", owner=cls.user, created_by=cls.user,
        )
        cls.group = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        Ledger.objects.create(
            organization=cls.org, name="Office Rent", parent=cls.group,
        )

    def _payload(self, key):
        return {
            key: "INV-4471",
            "dateIssued": "01-04-2025",
            "from": {"name": "A Supplier"},
            "to": {"name": "Bill Number Org"},
            "expenses": [{"description": "April", "amount": 1000}],
            "total": 1000,
        }

    def _bill(self, model, name):
        return model.objects.create(
            organization=self.org, bill_munshi_name=name, uploaded_by=self.user,
        )

    def test_a_fresh_journal_entry_takes_the_invoice_number(self):
        analyzed = process_expense_analysis_data(
            self._bill(TallyExpenseBill, "JE-FRESH"),
            self._payload("invoiceNumber"), self.org,
        )
        self.assertEqual(
            analyzed.bill_no, "INV-4471",
            "the Journal Entry stored a blank bill number — the operator "
            "has to retype what the AI already read",
        )

    def test_re_analysing_a_stored_journal_entry_takes_it_too(self):
        bill = self._bill(TallyExpenseBill, "JE-STORED")
        analyzed = process_existing_expense_analysis_data(
            bill, self._payload("invoiceNumber"), self.org,
        )
        self.assertEqual(analyzed.bill_no, "INV-4471")

    def test_the_older_spelling_still_parses(self):
        """A payload already stored under ``billNumber`` must not regress."""
        analyzed = process_expense_analysis_data(
            self._bill(TallyExpenseBill, "JE-LEGACY"),
            self._payload("billNumber"), self.org,
        )
        self.assertEqual(analyzed.bill_no, "INV-4471")

    def test_all_three_journal_feeds_agree(self):
        runs = (
            (TallyPaymentBill, "PAY-BILLNO", process_payment_analysis_data),
            (TallyReceiptBill, "RCP-BILLNO", process_receipt_analysis_data),
            (TallyExpenseBill, "EXP-BILLNO", process_expense_analysis_data),
        )
        for model, name, run in runs:
            with self.subTest(feed=model.__name__):
                analyzed = run(
                    self._bill(model, name), self._payload("invoiceNumber"), self.org,
                )
                self.assertEqual(analyzed.bill_no, "INV-4471")
