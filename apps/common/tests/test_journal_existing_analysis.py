"""Re-analysing a stored payload, on both journal feeds.

``process_existing_*_analysis_data`` was two 206-line copies whose only
real difference was the side a fresh line posts on: a payment pays out
(Debit), a receipt takes in (Credit). That is the client's own
correction — "all GST items in this table will be Credit by default" —
and nothing asserted it, so flipping it stayed green.

These drive the path end to end from a stored ``analysed_data`` blob and
check the things the operator sees: the lines, their side, the
consolidated row the layout toggle shows, and the due date the path used
to drop.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.module.tally.models import (
    Ledger, ParentLedger, TallyExpenseBill, TallyPaymentBill, TallyReceiptBill,
)
from apps.module.tally.views.expense_bills import (
    process_existing_expense_analysis_data,
)
from apps.module.tally.views.payment_bills import (
    process_existing_payment_analysis_data,
)
from apps.module.tally.views.receipt_bills import (
    process_existing_receipt_analysis_data,
)
from apps.organizations.models import Organization

User = get_user_model()


class ExistingJournalAnalysisTests(TestCase):
    """One shared body, two sides."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="existing@journal.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Existing Analysis Org", owner=cls.user, created_by=cls.user,
        )
        cls.group = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        Ledger.objects.create(
            organization=cls.org, name="Telephone Expenses", parent=cls.group,
        )

    def _blob(self):
        return {
            "invoiceNumber": "JV-77",
            "dateIssued": "01-04-2025",
            "dueDate": "15-04-2025",
            "expenses": [
                {"description": "April line one", "amount": 600},
                {"description": "April line two", "amount": 400},
            ],
            "total": 1000,
        }

    def _run(self, kind):
        if kind == "expense":
            bill = TallyExpenseBill.objects.create(
                organization=self.org, bill_munshi_name="EXP-EXISTING",
                uploaded_by=self.user,
            )
            return process_existing_expense_analysis_data(
                bill, self._blob(), self.org,
            )
        if kind == "payment":
            bill = TallyPaymentBill.objects.create(
                organization=self.org, bill_munshi_name="PAY-EXISTING",
                uploaded_by=self.user,
            )
            return process_existing_payment_analysis_data(
                bill, self._blob(), self.org,
            )
        bill = TallyReceiptBill.objects.create(
            organization=self.org, bill_munshi_name="RCP-EXISTING",
            uploaded_by=self.user,
        )
        return process_existing_receipt_analysis_data(
            bill, self._blob(), self.org,
        )

    # -- the one real difference between the two feeds -----------------
    def test_a_payment_line_posts_on_the_debit_side(self):
        analyzed = self._run("payment")
        sides = {p.debit_or_credit for p in analyzed.products.all()}
        self.assertEqual(sides, {"debit"}, "a payment line stopped paying out")

    def test_a_receipt_line_posts_on_the_credit_side(self):
        analyzed = self._run("receipt")
        sides = {p.debit_or_credit for p in analyzed.products.all()}
        self.assertEqual(
            sides, {"credit"},
            "a receipt line went Debit — the client asked for Credit by default",
        )

    def test_the_consolidated_row_takes_the_same_side_as_its_lines(self):
        for kind, side in (("payment", "debit"), ("receipt", "credit")):
            with self.subTest(feed=kind):
                analyzed = self._run(kind)
                rows = list(analyzed.consolidated_products.all())
                self.assertEqual(
                    len(rows), 1,
                    "two lines should build exactly one consolidated row",
                )
                self.assertEqual(rows[0].debit_or_credit, side)
                self.assertEqual(rows[0].amount, Decimal("1000"))
                self.assertEqual(rows[0].original_entries_count, 2)

    # -- what both feeds must do the same way --------------------------
    def test_every_feed_carries_the_lines_the_payload_holds(self):
        for kind in ("payment", "receipt", "expense"):
            with self.subTest(feed=kind):
                analyzed = self._run(kind)
                rows = sorted(
                    (p.item_details, p.amount) for p in analyzed.products.all()
                )
                self.assertEqual(rows, [
                    ("April line one", Decimal("600")),
                    ("April line two", Decimal("400")),
                ])

    def test_every_feed_carries_the_due_date(self):
        """This path used to drop it, so a re-analysis lost the due date.

        The Journal Entry feed dropped it longest: its own fresh-analysis
        path has always set it, and only re-analysing a stored payload
        lost it.
        """
        for kind in ("payment", "receipt", "expense"):
            with self.subTest(feed=kind):
                analyzed = self._run(kind)
                self.assertIsNotNone(analyzed.due_date, "due date dropped again")
                self.assertEqual(analyzed.due_date.day, 15)
                self.assertEqual(analyzed.bill_no, "JV-77")

    def test_the_money_feeds_leave_the_party_for_the_operator(self):
        """A payment or receipt needs a Bank/Cash pick, not a guess.

        Auto-filling the party here would defeat that flow (product
        spec). The Journal Entry feed is the opposite case and is
        checked below.
        """
        for kind, attr in (("payment", "vendor"), ("receipt", "customer")):
            with self.subTest(feed=kind):
                analyzed = self._run(kind)
                self.assertIsNone(
                    getattr(analyzed, attr),
                    "analysis guessed a party instead of leaving it blank",
                )

    def test_the_journal_entry_feed_picks_its_party_off_the_document(self):
        """It has a real vendor, so the name on the document resolves one."""
        Ledger.objects.create(
            organization=self.org, name="A Known Supplier", parent=self.group,
        )
        bill = TallyExpenseBill.objects.create(
            organization=self.org, bill_munshi_name="EXP-PARTY",
            uploaded_by=self.user,
        )
        blob = dict(self._blob(), **{"from": {"name": "A Known Supplier"}})
        analyzed = process_existing_expense_analysis_data(bill, blob, self.org)
        self.assertIsNotNone(
            analyzed.vendor,
            "the Journal Entry stopped resolving the party on the document",
        )
        self.assertEqual(analyzed.vendor.name, "A Known Supplier")

    def test_the_voucher_does_not_open_consolidated(self):
        for kind in ("payment", "receipt"):
            with self.subTest(feed=kind):
                analyzed = self._run(kind)
                self.assertFalse(
                    analyzed.consolidate,
                    "the aggregate hid the lines the bill actually carries",
                )

    def test_the_bill_is_marked_analysed(self):
        for kind in ("payment", "receipt", "expense"):
            with self.subTest(feed=kind):
                analyzed = self._run(kind)
                bill = analyzed.selected_bill
                bill.refresh_from_db()
                self.assertTrue(bill.process)
                self.assertEqual(bill.processing_error, "")

    def test_a_second_pass_returns_the_voucher_already_built(self):
        for kind in ("payment", "receipt", "expense"):
            with self.subTest(feed=kind):
                first = self._run(kind)
                runner = {
                    "payment": process_existing_payment_analysis_data,
                    "receipt": process_existing_receipt_analysis_data,
                    "expense": process_existing_expense_analysis_data,
                }[kind]
                second = runner(first.selected_bill, self._blob(), self.org)
                self.assertEqual(
                    first.id, second.id,
                    "re-analysis built a second voucher for the same bill",
                )
                self.assertEqual(
                    first.products.count(), 2,
                    "re-analysis duplicated the lines",
                )
