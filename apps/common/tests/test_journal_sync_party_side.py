"""Which side the Bank/Cash row falls back to when nothing was stored.

The Dr/Cr column is nullable. When it holds NULL the payment builder read
``or "credit"`` and the receipt builder read nothing at all, landing on
``_dc``'s own "debit" default — two files, two different answers, and
each one happened to match its own model default.

Sharing the builder made that a feed field, and nothing in the frozen
snapshots exercises it: every fixture has the column set. These post a
voucher with the column explicitly NULL on both feeds, so the fallback
cannot drift again without a failure.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.module.tally.models import (
    Ledger, ParentLedger,
    TallyPaymentAnalyzedBill, TallyPaymentAnalyzedProduct, TallyPaymentBill,
    TallyReceiptAnalyzedBill, TallyReceiptAnalyzedProduct, TallyReceiptBill,
)
from apps.module.tally.views.payment_bills import prepare_payment_sync_data
from apps.module.tally.views.receipt_bills import prepare_receipt_sync_data
from apps.organizations.models import Organization

User = get_user_model()


class PartySideFallbackTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="side@journal.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Party Side Org", owner=cls.user, created_by=cls.user,
        )
        cls.bank_group = ParentLedger.objects.create(
            organization=cls.org, parent="Bank Accounts",
        )
        cls.expense_group = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        cls.bank = Ledger.objects.create(
            organization=cls.org, name="HDFC Bank", parent=cls.bank_group,
        )
        cls.line_ledger = Ledger.objects.create(
            organization=cls.org, name="Office Rent", parent=cls.expense_group,
        )

    def _payment(self):
        bill = TallyPaymentBill.objects.create(
            organization=self.org, bill_munshi_name="PAY-SIDE",
            uploaded_by=self.user,
        )
        analyzed = TallyPaymentAnalyzedBill(
            selected_bill=bill, organization=self.org, bill_no="PV-SIDE",
            total=Decimal("1000"), payment_mode=self.bank,
            vendor_debit_or_credit=None,
        )
        analyzed.save(skip_validation=True)
        TallyPaymentAnalyzedProduct.objects.create(
            payment_bill=analyzed, organization=self.org,
            item_details="Rent", chart_of_accounts=self.line_ledger,
            amount=Decimal("1000"), debit_or_credit="debit",
        )
        return analyzed

    def _receipt(self):
        bill = TallyReceiptBill.objects.create(
            organization=self.org, bill_munshi_name="RCP-SIDE",
            uploaded_by=self.user,
        )
        analyzed = TallyReceiptAnalyzedBill(
            selected_bill=bill, organization=self.org, bill_no="RV-SIDE",
            total=Decimal("1000"), receipt_mode=self.bank,
            customer_debit_or_credit=None,
        )
        analyzed.save(skip_validation=True)
        TallyReceiptAnalyzedProduct.objects.create(
            receipt_bill=analyzed, organization=self.org,
            item_details="Consulting", chart_of_accounts=self.line_ledger,
            amount=Decimal("1000"), debit_or_credit="credit",
        )
        return analyzed

    def _bank_row(self, payload):
        rows = [r for r in payload["data"]["ledgers"] if r["ledger"] == "HDFC Bank"]
        self.assertEqual(len(rows), 1, "the Bank/Cash row is missing")
        return rows[0]

    def test_a_payment_with_no_stored_side_credits_the_bank(self):
        payload = prepare_payment_sync_data(self._payment(), self.org)
        self.assertEqual(
            self._bank_row(payload)["debit_or_credit"], "credit",
            "money leaves the bank on a payment",
        )

    def test_a_receipt_with_no_stored_side_debits_the_bank(self):
        payload = prepare_receipt_sync_data(self._receipt(), self.org)
        self.assertEqual(
            self._bank_row(payload)["debit_or_credit"], "debit",
            "money arrives in the bank on a receipt",
        )

    def test_the_stored_side_still_wins_over_the_fallback(self):
        analyzed = self._receipt()
        analyzed.customer_debit_or_credit = "credit"
        analyzed.save(skip_validation=True)
        analyzed.products.update(debit_or_credit="debit")
        payload = prepare_receipt_sync_data(analyzed, self.org)
        self.assertEqual(self._bank_row(payload)["debit_or_credit"], "credit")

    def test_each_feed_names_its_own_party_and_mode_keys(self):
        payment = prepare_payment_sync_data(self._payment(), self.org)["data"]
        receipt = prepare_receipt_sync_data(self._receipt(), self.org)["data"]

        self.assertEqual(payment["voucher_type"], "Payment")
        self.assertEqual(payment["vendor"], "", "Correction 26: the party stays empty")
        self.assertEqual(payment["payment_mode"], "Bank")
        self.assertNotIn("customer", payment)
        self.assertNotIn("receipt_mode", payment)

        self.assertEqual(receipt["voucher_type"], "Receipt")
        self.assertEqual(receipt["customer"], "")
        self.assertEqual(receipt["receipt_mode"], "Bank")
        self.assertNotIn("vendor", receipt)
        self.assertNotIn("payment_mode", receipt)

    def test_the_narration_links_each_feeds_own_route(self):
        payment = prepare_payment_sync_data(self._payment(), self.org)["data"]
        receipt = prepare_receipt_sync_data(self._receipt(), self.org)["data"]
        self.assertIn("/tally/payment-voucher/", payment["notes"])
        self.assertIn("/tally/receipt-voucher/", receipt["notes"])
