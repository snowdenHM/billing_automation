"""An unbalanced journal voucher must be refused at the Sync click.

Each voucher type has two payload builders and they do not validate the
same things: the detail page's body accepts anything, while the builder
the Tally bridge reads refuses a voucher whose debits and credits
disagree. A voucher accepted by the first was marked Synced, then
skipped by every feed the bridge collected — logged server-side, silent
on screen, and Synced on the record for ever.

test_sync_preflight checks that ordering by reading the source. That
catches the lines moving, not the wiring: pointing a feed's
``sync_payload`` at the lenient builder left the whole suite green.
These drive the endpoint instead.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.module.tally.models import (
    Ledger, ParentLedger,
    TallyExpenseAnalyzedBill, TallyExpenseAnalyzedProduct, TallyExpenseBill,
    TallyPaymentAnalyzedBill, TallyPaymentAnalyzedProduct, TallyPaymentBill,
    TallyReceiptAnalyzedBill, TallyReceiptAnalyzedProduct, TallyReceiptBill,
)
from apps.organizations.models import Organization, OrgMembership

User = get_user_model()


class JournalSyncPreflightTests(APITestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="preflight@journal.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Preflight Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        cls.bank_group = ParentLedger.objects.create(
            organization=cls.org, parent="Bank Accounts",
        )
        cls.other_group = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        cls.bank = Ledger.objects.create(
            organization=cls.org, name="HDFC Bank", parent=cls.bank_group,
        )
        cls.party = Ledger.objects.create(
            organization=cls.org, name="Some Party", parent=cls.other_group,
        )
        cls.line_ledger = Ledger.objects.create(
            organization=cls.org, name="Office Rent", parent=cls.other_group,
        )

    def setUp(self):
        self.client.force_authenticate(user=self.user)

    def _build(self, kind, *, line_amount, line_ledger=...):
        """A VERIFIED voucher whose party row and line need not agree."""
        if line_ledger is ...:
            line_ledger = self.line_ledger

        if kind == "expense":
            bill = TallyExpenseBill.objects.create(
                organization=self.org, bill_munshi_name=f"EXP-PRE-{line_amount}",
                uploaded_by=self.user, process=True,
                status=TallyExpenseBill.BillStatus.VERIFIED,
            )
            analyzed = TallyExpenseAnalyzedBill(
                selected_bill=bill, organization=self.org, bill_no="JV-PRE",
                total=Decimal("1000"), vendor=self.party,
                vendor_amount=Decimal("1000"), vendor_debit_or_credit="credit",
            )
            analyzed.save(skip_validation=True)
            TallyExpenseAnalyzedProduct.objects.create(
                expense_bill=analyzed, organization=self.org,
                item_details="Rent", chart_of_accounts=line_ledger,
                amount=Decimal(line_amount), debit_or_credit="debit",
            )
            return bill, "tally:expense-bill-sync"

        if kind == "payment":
            bill = TallyPaymentBill.objects.create(
                organization=self.org, bill_munshi_name=f"PAY-PRE-{line_amount}",
                uploaded_by=self.user, process=True,
                status=TallyPaymentBill.BillStatus.VERIFIED,
            )
            analyzed = TallyPaymentAnalyzedBill(
                selected_bill=bill, organization=self.org, bill_no="PV-PRE",
                total=Decimal("1000"), payment_mode=self.bank, vendor=self.party,
                vendor_debit_or_credit="credit",
            )
            analyzed.save(skip_validation=True)
            TallyPaymentAnalyzedProduct.objects.create(
                payment_bill=analyzed, organization=self.org,
                item_details="Rent", chart_of_accounts=line_ledger,
                amount=Decimal(line_amount), debit_or_credit="debit",
            )
            return bill, "tally:payment-voucher-sync"

        bill = TallyReceiptBill.objects.create(
            organization=self.org, bill_munshi_name=f"RCP-PRE-{line_amount}",
            uploaded_by=self.user, process=True,
            status=TallyReceiptBill.BillStatus.VERIFIED,
        )
        analyzed = TallyReceiptAnalyzedBill(
            selected_bill=bill, organization=self.org, bill_no="RV-PRE",
            total=Decimal("1000"), receipt_mode=self.bank, customer=self.party,
            customer_debit_or_credit="debit",
        )
        analyzed.save(skip_validation=True)
        TallyReceiptAnalyzedProduct.objects.create(
            receipt_bill=analyzed, organization=self.org,
            item_details="Consulting", chart_of_accounts=line_ledger,
            amount=Decimal(line_amount), debit_or_credit="credit",
        )
        return bill, "tally:receipt-voucher-sync"

    def _sync(self, bill, url_name):
        return self.client.post(
            reverse(url_name, args=[self.org.id]),
            {"bill_id": str(bill.id)}, format="json",
        )

    def test_an_unbalanced_voucher_is_refused_and_stays_verified(self):
        for kind in ("expense", "payment", "receipt"):
            with self.subTest(feed=kind):
                bill, url_name = self._build(kind, line_amount="700")
                response = self._sync(bill, url_name)

                self.assertEqual(
                    response.status_code, 422,
                    "an unbalanced voucher was accepted; the Tally feed "
                    "would have skipped it in silence",
                )
                self.assertEqual(
                    response.data["error_code"], "SYNC_PAYLOAD_INVALID",
                )
                self.assertIn("unbalanced", response.data["message"])

                bill.refresh_from_db()
                self.assertEqual(
                    bill.status, type(bill).BillStatus.VERIFIED,
                    "the bill was marked Synced before the payload was checked",
                )

    def test_a_balanced_voucher_goes_through(self):
        """The guard must not refuse a voucher Tally would accept."""
        for kind in ("expense", "payment", "receipt"):
            with self.subTest(feed=kind):
                bill, url_name = self._build(kind, line_amount="1000")
                response = self._sync(bill, url_name)
                self.assertEqual(response.status_code, 200, response.data)
                bill.refresh_from_db()
                self.assertEqual(bill.status, type(bill).BillStatus.SYNCED)
                self.assertFalse(
                    bill.tally_synced,
                    "only Tally's own callback may confirm a posting",
                )

    def test_a_line_without_a_ledger_is_refused_not_dropped(self):
        """The line used to fall out of the payload without a word.

        The voucher then reached Tally one line short, Tally refused the
        import, and the operator saw nothing but a failed sync.
        """
        for kind in ("expense", "payment", "receipt"):
            with self.subTest(feed=kind):
                bill, url_name = self._build(
                    kind, line_amount="1000", line_ledger=None,
                )
                response = self._sync(bill, url_name)

                self.assertEqual(
                    response.status_code, 422,
                    "a line with an amount but no ledger was dropped from "
                    "the payload instead of refused",
                )
                self.assertEqual(
                    response.data["error_code"], "SYNC_PAYLOAD_INVALID",
                )
                self.assertIn(
                    "no Chart of Accounts ledger", response.data["message"],
                )

                bill.refresh_from_db()
                self.assertEqual(bill.status, type(bill).BillStatus.VERIFIED)
