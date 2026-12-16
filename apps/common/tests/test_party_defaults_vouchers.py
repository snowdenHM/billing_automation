"""Party-level defaults on the expense, payment and receipt vouchers.

The rules are the ones ``test_party_defaults.py`` already holds — learn
at verify, learn only from an unambiguous voucher, never overwrite a
hand-set row. These tests hold them on the three voucher types whose
line ledger is called ``chart_of_accounts`` and which have no inventory
half at all.

Two things here are specific to these three and are the reason the file
exists:

* **The party is the vendor/customer, never the Bank/Cash ledger.** On a
  payment or receipt the bank account lives on ``payment_mode`` /
  ``receipt_mode`` (Client Correction 26). Keying a default off the bank
  would pollute every voucher that ever went through it, so there are
  tests that a default set for one party is not applied to a voucher
  that has no party.

* **Only the ledger half may be written.** These lines carry no stock
  item, so a payment voucher's verify must leave alone whatever item a
  purchase taught for the same party.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from apps.common.services.party_defaults import recall_party_default
from apps.module.tally.models import (
    Ledger, ParentLedger, PartyLedgerDefault, StockItem,
    TallyExpenseAnalyzedBill, TallyExpenseAnalyzedProduct, TallyExpenseBill,
    TallyPaymentAnalyzedBill, TallyPaymentAnalyzedProduct, TallyPaymentBill,
    TallyReceiptAnalyzedBill, TallyReceiptAnalyzedProduct, TallyReceiptBill,
)
from apps.module.tally.views.expense_bills import (
    process_existing_expense_analysis_data, update_analyzed_expense_products,
)
from apps.module.tally.views.payment_bills import (
    process_existing_payment_analysis_data, update_analyzed_payment_products,
)
from apps.module.tally.views.receipt_bills import (
    process_existing_receipt_analysis_data, update_analyzed_receipt_products,
)
from apps.organizations.models import Organization

User = get_user_model()


def _upload(name):
    return SimpleUploadedFile(name, b"%PDF-1.4 test", content_type="application/pdf")


class _VoucherDefaultsBase(TestCase):
    """One organisation with a party and two line ledgers to choose from."""

    @classmethod
    def setUpTestData(cls):
        owner = User.objects.create_user(
            email=f"{cls.__name__.lower()}@tally.test",
            password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name=f"{cls.__name__} Org", owner=owner, created_by=owner,
        )
        parties = ParentLedger.objects.create(
            organization=cls.org, parent="Sundry Creditors",
        )
        accounts = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        banks = ParentLedger.objects.create(
            organization=cls.org, parent="Bank Accounts",
        )
        cls.party = Ledger.objects.create(
            organization=cls.org, name="AIRTEL BROADBAND", parent=parties,
        )
        cls.telephone = Ledger.objects.create(
            organization=cls.org, name="Telephone Expenses", parent=accounts,
        )
        cls.internet = Ledger.objects.create(
            organization=cls.org, name="Internet Charges", parent=accounts,
        )
        cls.fallback = Ledger.objects.create(
            organization=cls.org, name="General Expenses", parent=accounts,
        )
        cls.bank = Ledger.objects.create(
            organization=cls.org, name="HDFC Current A/c", parent=banks,
        )

    def _default(self):
        return recall_party_default(organization=self.org, party=self.party)


class ExpensePartyDefaultTests(_VoucherDefaultsBase):
    """tally/journal-entry routes here, so this is the client's journal."""

    def _bill(self, name="expense-1"):
        return TallyExpenseBill.objects.create(
            organization=self.org, bill_munshi_name=name,
            file=_upload(f"{name}.pdf"),
        )

    def _analyzed(self, ledgers):
        """A verified-shaped voucher whose lines carry *ledgers*."""
        analyzed = TallyExpenseAnalyzedBill.objects.create(
            organization=self.org, selected_bill=self._bill(),
            vendor=self.party,
            vendor_amount=Decimal(100 * len(ledgers)),
            vendor_debit_or_credit="credit",
        )
        for ledger in ledgers:
            TallyExpenseAnalyzedProduct.objects.create(
                organization=self.org, expense_bill=analyzed,
                item_details="line", chart_of_accounts=ledger,
                amount=Decimal("100"), debit_or_credit="debit",
            )
        return analyzed

    def _verify(self, analyzed):
        """Run the real verify-time product update over the saved lines."""
        items = [
            {
                "item_id": str(p.id),
                "item_details": p.item_details,
                "amount": str(p.amount),
                "debit_or_credit": "debit",
                "chart_of_accounts_id": str(p.chart_of_accounts_id),
            }
            for p in analyzed.products.all()
        ]
        update_analyzed_expense_products(analyzed, items, self.org)

    def test_an_unambiguous_voucher_teaches_the_ledger(self):
        self._verify(self._analyzed([self.telephone, self.telephone]))
        row = self._default()
        self.assertIsNotNone(row, "verifying an unambiguous expense taught nothing")
        self.assertEqual(row.ledger, self.telephone)
        self.assertIsNone(row.stock_item, "an expense line has no stock item")

    def test_a_mixed_voucher_teaches_nothing(self):
        self._verify(self._analyzed([self.telephone, self.internet]))
        self.assertIsNone(
            self._default(), "a voucher whose lines disagree taught a ledger",
        )

    def test_the_default_auto_fills_the_next_voucher(self):
        PartyLedgerDefault.objects.create(
            organization=self.org, party=self.party, ledger=self.internet,
        )
        bill = self._bill("expense-next")
        analyzed = process_existing_expense_analysis_data(
            bill,
            {
                "billNumber": "INV-9",
                "dateIssued": "01-04-2025",
                "from": {"name": self.party.name},
                "expenses": [{"description": "Broadband April", "amount": 100}],
            },
            self.org,
        )
        self.assertIsNotNone(analyzed, "re-analysis produced no voucher")
        self.assertEqual(analyzed.vendor, self.party)
        ledgers = {p.chart_of_accounts for p in analyzed.products.all()}
        self.assertEqual(
            ledgers, {self.internet},
            "the party default did not pre-fill the re-analysed lines",
        )


class PaymentPartyDefaultTests(_VoucherDefaultsBase):
    def _bill(self, name="payment-1"):
        return TallyPaymentBill.objects.create(
            organization=self.org, bill_munshi_name=name,
            file=_upload(f"{name}.pdf"),
        )

    def _analyzed(self, ledgers, with_party=True):
        analyzed = TallyPaymentAnalyzedBill.objects.create(
            organization=self.org, selected_bill=self._bill(),
            vendor=self.party if with_party else None,
            payment_mode=self.bank,
            vendor_amount=Decimal(100 * len(ledgers)),
            vendor_debit_or_credit="credit",
        )
        for ledger in ledgers:
            TallyPaymentAnalyzedProduct.objects.create(
                organization=self.org, payment_bill=analyzed,
                item_details="line", chart_of_accounts=ledger,
                amount=Decimal("100"), debit_or_credit="debit",
            )
        return analyzed

    def _verify(self, analyzed):
        items = [
            {
                "item_id": str(p.id),
                "item_details": p.item_details,
                "amount": str(p.amount),
                "debit_or_credit": "debit",
                "chart_of_accounts_id": str(p.chart_of_accounts_id),
            }
            for p in analyzed.products.all()
        ]
        update_analyzed_payment_products(analyzed, items, self.org)

    def test_an_unambiguous_voucher_teaches_the_ledger(self):
        self._verify(self._analyzed([self.telephone, self.telephone]))
        row = self._default()
        self.assertIsNotNone(row, "verifying an unambiguous payment taught nothing")
        self.assertEqual(row.ledger, self.telephone)

    def test_a_mixed_voucher_teaches_nothing(self):
        self._verify(self._analyzed([self.telephone, self.internet]))
        self.assertIsNone(
            self._default(), "a voucher whose lines disagree taught a ledger",
        )

    def test_the_default_is_keyed_on_the_party_not_the_bank(self):
        """The bank account must never collect a party's default.

        ``payment_mode`` is the Bank/Cash ledger and is on every payment
        made through that account. A default learned against it would be
        applied to all of them, so verifying must key on ``vendor``.
        """
        self._verify(self._analyzed([self.telephone, self.telephone]))
        self.assertFalse(
            PartyLedgerDefault.objects.filter(
                organization=self.org, party=self.bank,
            ).exists(),
            "a payment voucher taught a default against its bank ledger",
        )

    def test_a_voucher_with_no_party_neither_learns_nor_fills(self):
        """Analysis leaves ``vendor`` blank, so there is nothing to recall.

        The recall is wired on both analysis paths for the day the party
        is detected there; until then a stored default must not be
        applied to a voucher whose party is unknown.
        """
        PartyLedgerDefault.objects.create(
            organization=self.org, party=self.party, ledger=self.internet,
        )
        bill = self._bill("payment-next")
        analyzed = process_existing_payment_analysis_data(
            bill,
            {
                "invoiceNumber": "PV-9",
                "dateIssued": "01-04-2025",
                "from": {"name": self.party.name},
                "expenses": [{"description": "April payout", "amount": 100}],
            },
            self.org,
        )
        self.assertIsNotNone(analyzed, "re-analysis produced no voucher")
        self.assertIsNone(analyzed.vendor, "payment analysis now sets a party")
        self.assertNotIn(
            self.internet,
            {p.chart_of_accounts for p in analyzed.products.all()},
            "another party's default was applied to a party-less voucher",
        )

        # And verifying a voucher that still has no party must not
        # write anything against anyone.
        self._verify(self._analyzed([self.telephone], with_party=False))
        self.assertEqual(
            self._default().ledger, self.internet,
            "verifying a party-less voucher overwrote another party's default",
        )
        self.assertEqual(
            PartyLedgerDefault.objects.filter(organization=self.org).count(), 1,
            "a party-less voucher created a default row",
        )


class ReceiptPartyDefaultTests(_VoucherDefaultsBase):
    def _bill(self, name="receipt-1"):
        return TallyReceiptBill.objects.create(
            organization=self.org, bill_munshi_name=name,
            file=_upload(f"{name}.pdf"),
        )

    def _analyzed(self, ledgers):
        analyzed = TallyReceiptAnalyzedBill.objects.create(
            organization=self.org, selected_bill=self._bill(),
            customer=self.party, receipt_mode=self.bank,
            customer_amount=Decimal(100 * len(ledgers)),
            customer_debit_or_credit="debit",
        )
        for ledger in ledgers:
            TallyReceiptAnalyzedProduct.objects.create(
                organization=self.org, receipt_bill=analyzed,
                item_details="line", chart_of_accounts=ledger,
                amount=Decimal("100"), debit_or_credit="credit",
            )
        return analyzed

    def _verify(self, analyzed):
        items = [
            {
                "item_id": str(p.id),
                "item_details": p.item_details,
                "amount": str(p.amount),
                "debit_or_credit": "credit",
                "chart_of_accounts_id": str(p.chart_of_accounts_id),
            }
            for p in analyzed.products.all()
        ]
        update_analyzed_receipt_products(analyzed, items, self.org)

    def test_an_unambiguous_voucher_teaches_the_ledger(self):
        self._verify(self._analyzed([self.telephone, self.telephone]))
        row = self._default()
        self.assertIsNotNone(row, "verifying an unambiguous receipt taught nothing")
        self.assertEqual(row.ledger, self.telephone)

    def test_a_mixed_voucher_teaches_nothing(self):
        self._verify(self._analyzed([self.telephone, self.internet]))
        self.assertIsNone(
            self._default(), "a voucher whose lines disagree taught a ledger",
        )

    def test_the_default_is_keyed_on_the_party_not_the_bank(self):
        self._verify(self._analyzed([self.telephone, self.telephone]))
        self.assertFalse(
            PartyLedgerDefault.objects.filter(
                organization=self.org, party=self.bank,
            ).exists(),
            "a receipt voucher taught a default against its bank ledger",
        )

    def test_a_voucher_with_no_party_neither_learns_nor_fills(self):
        PartyLedgerDefault.objects.create(
            organization=self.org, party=self.party, ledger=self.internet,
        )
        bill = self._bill("receipt-next")
        analyzed = process_existing_receipt_analysis_data(
            bill,
            {
                "invoiceNumber": "RV-9",
                "dateIssued": "01-04-2025",
                "from": {"name": self.party.name},
                "expenses": [{"description": "April receipt", "amount": 100}],
            },
            self.org,
        )
        self.assertIsNotNone(analyzed, "re-analysis produced no voucher")
        self.assertIsNone(analyzed.customer, "receipt analysis now sets a party")
        self.assertNotIn(
            self.internet,
            {p.chart_of_accounts for p in analyzed.products.all()},
            "another party's default was applied to a party-less voucher",
        )


class StockItemSurvivesAVoucherVerifyTests(_VoucherDefaultsBase):
    """A payment has no inventory, so it must not erase an item.

    The same party is both a supplier (purchases, which do carry a stock
    item) and someone paid by payment voucher. Verifying the payment
    teaches the ledger half only; the item the purchase taught has to
    still be there afterwards.
    """

    def test_a_payment_verify_leaves_a_purchase_stock_item_alone(self):
        item = StockItem.objects.create(
            organization=self.org, name="FORTUNE SOYA 15LTR",
        )
        PartyLedgerDefault.objects.create(
            organization=self.org, party=self.party,
            ledger=self.telephone, stock_item=item,
        )

        bill = TallyPaymentBill.objects.create(
            organization=self.org, bill_munshi_name="payment-item",
            file=_upload("payment-item.pdf"),
        )
        analyzed = TallyPaymentAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill, vendor=self.party,
            payment_mode=self.bank, vendor_amount=Decimal("100"),
            vendor_debit_or_credit="credit",
        )
        product = TallyPaymentAnalyzedProduct.objects.create(
            organization=self.org, payment_bill=analyzed, item_details="line",
            chart_of_accounts=self.internet, amount=Decimal("100"),
            debit_or_credit="debit",
        )
        update_analyzed_payment_products(
            analyzed,
            [{
                "item_id": str(product.id),
                "item_details": "line",
                "amount": "100",
                "debit_or_credit": "debit",
                "chart_of_accounts_id": str(self.internet.id),
            }],
            self.org,
        )

        row = self._default()
        self.assertEqual(
            row.stock_item, item,
            "a payment voucher erased the stock item a purchase taught",
        )
        self.assertEqual(
            row.ledger, self.internet,
            "the payment voucher failed to update the ledger half",
        )
