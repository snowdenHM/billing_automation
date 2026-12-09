"""Which way round the sides go on a receipt voucher.

TDS on a receipt is receivable, so it posts as a debit.

The model, the analysis path and the screen all default to debit. The
sync payload disagreed: where the stored side was NULL it read the
column as *credit*, while ``_dc`` eighty lines below defaulted the same
NULL to debit. The Bank/Cash row then carried the wrong side and the
settled figure moved the wrong way, so Tally refused the voucher as
unbalanced.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.module.tally.models import (
    Ledger, ParentLedger, TallyReceiptAnalyzedBill,
    TallyReceiptAnalyzedProduct, TallyReceiptBill, TallyReceiptGstLine,
)
from apps.module.tally.views.receipt_bills import prepare_receipt_sync_data
from apps.organizations.models import Organization

User = get_user_model()


def _sides(payload):
    rows = payload["data"]["ledgers"]
    debit = sum(
        Decimal(row["amount"]) for row in rows
        if row["debit_or_credit"] == "debit"
    )
    credit = sum(
        Decimal(row["amount"]) for row in rows
        if row["debit_or_credit"] == "credit"
    )
    return debit, credit


class ReceiptTdsSideTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="receipt-tds@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Receipt TDS Org", owner=cls.user, created_by=cls.user,
        )

    def setUp(self):
        self.parent = ParentLedger.objects.create(
            organization=self.org, parent="Sundry Debtors",
        )
        self.customer = self._ledger("Acme Buyers")
        self.bank = self._ledger("HDFC Bank")
        self.tds_ledger = self._ledger("TDS Receivable")
        self.sales = self._ledger("Consulting Income")

    def _ledger(self, name):
        return Ledger.objects.create(
            organization=self.org, name=name, parent=self.parent,
        )

    def _voucher(self, *, tds_side, customer_side):
        bill = TallyReceiptBill.objects.create(
            organization=self.org, uploaded_by=self.user,
            bill_munshi_name="BM-TDS-1",
        )
        analysed = TallyReceiptAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill,
            customer=self.customer, receipt_mode=self.bank,
            total=Decimal("53100.00"),
            tds=Decimal("900.00"), tds_taxes=self.tds_ledger,
            tds_debit_or_credit=tds_side,
            customer_debit_or_credit=customer_side,
        )
        TallyReceiptAnalyzedProduct.objects.create(
            organization=self.org, receipt_bill=analysed,
            item_details="Consulting", chart_of_accounts=self.sales,
            amount=Decimal("53100.00"), debit_or_credit="credit",
        )
        return analysed

    def test_a_stored_debit_balances(self):
        payload = prepare_receipt_sync_data(
            self._voucher(tds_side="debit", customer_side="debit"), self.org,
        )
        debit, credit = _sides(payload)
        self.assertEqual(debit, credit, payload["data"]["ledgers"])

    def test_a_null_side_balances_the_same_way(self):
        """NULL must read as the model default, not as its opposite."""
        payload = prepare_receipt_sync_data(
            self._voucher(tds_side=None, customer_side=None), self.org,
        )
        debit, credit = _sides(payload)
        self.assertEqual(
            debit, credit,
            "a voucher with no stored DR/CR built an unbalanced payload, "
            "so Tally would refuse it",
        )

    def test_the_bank_row_is_debited_on_a_receipt(self):
        payload = prepare_receipt_sync_data(
            self._voucher(tds_side=None, customer_side=None), self.org,
        )
        rows = payload["data"]["ledgers"]
        bank = [r for r in rows if r["ledger"] == "HDFC Bank"]
        self.assertEqual(len(bank), 1, rows)
        self.assertEqual(
            bank[0]["debit_or_credit"], "debit",
            "money arriving was posted as a credit",
        )
        self.assertEqual(bank[0]["amount"], "52200.00")


class ReceiptGstSideTests(TestCase):
    """A receipt is money arriving, so its GST is output tax — a credit.

    Stored as a debit the voucher could not balance: the bank row takes
    the gross while only the income line is credited.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="receipt-gst@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Receipt GST Org", owner=cls.user, created_by=cls.user,
        )

    def setUp(self):
        self.parent = ParentLedger.objects.create(
            organization=self.org, parent="Sundry Debtors",
        )
        self.customer = self._ledger("Acme Buyers")
        self.bank = self._ledger("HDFC Bank")
        self.igst = self._ledger("Output IGST 18%")
        self.sales = self._ledger("Consulting Income")

    def _ledger(self, name):
        return Ledger.objects.create(
            organization=self.org, name=name, parent=self.parent,
        )

    def _voucher(self):
        bill = TallyReceiptBill.objects.create(
            organization=self.org, uploaded_by=self.user,
            bill_munshi_name="BM-GST-1",
        )
        analysed = TallyReceiptAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill,
            customer=self.customer, receipt_mode=self.bank,
            total=Decimal("11800.00"),
            igst=Decimal("1800.00"), igst_taxes=self.igst,
        )
        TallyReceiptAnalyzedProduct.objects.create(
            organization=self.org, receipt_bill=analysed,
            item_details="Consulting", chart_of_accounts=self.sales,
            amount=Decimal("10000.00"), debit_or_credit="credit",
        )
        return analysed

    def test_a_new_gst_line_defaults_to_credit(self):
        analysed = self._voucher()
        line = TallyReceiptGstLine.objects.create(
            organization=self.org, receipt_bill=analysed,
            rate="18%", tax_type="IGST", amount=Decimal("1800.00"),
            ledger=self.igst,
        )
        self.assertEqual(line.debit_or_credit, "credit")

    def test_the_bill_level_gst_sides_default_to_credit(self):
        analysed = self._voucher()
        for field in (
            "igst_debit_or_credit", "cgst_debit_or_credit", "sgst_debit_or_credit",
        ):
            self.assertEqual(getattr(analysed, field), "credit", field)

    def test_a_gst_bearing_receipt_balances(self):
        analysed = self._voucher()
        TallyReceiptGstLine.objects.create(
            organization=self.org, receipt_bill=analysed,
            rate="18%", tax_type="IGST", amount=Decimal("1800.00"),
            ledger=self.igst,
        )
        payload = prepare_receipt_sync_data(analysed, self.org)
        debit, credit = _sides(payload)
        self.assertEqual(
            debit, credit,
            "GST on the wrong side left the receipt unbalanced",
        )
        self.assertEqual(debit, Decimal("11800.00"))
