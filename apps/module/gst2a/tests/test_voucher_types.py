"""Purchase, Payment and Journal vouchers out of the same 2A rows.

Checked at the payload, not only at the bill: the payload is what Tally
books, and each type goes out through its own feed.
"""

from datetime import date
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.module.tally.models import (
    Ledger, ParentLedger, PartyLedgerDefault, TallyConfig,
    TallyExpenseAnalyzedBill, TallyExpenseBill, TallyPaymentAnalyzedBill,
    TallyPaymentBill, TallyVendorAnalyzedBill, TallyVendorBill,
)
from apps.module.tally.views.expense_bills import prepare_expense_sync_data
from apps.module.tally.views.payment_bills import prepare_payment_sync_data
from apps.module.tally.views.vendor_bills import prepare_sync_data

from ..models import Gst2ARow
from .fixtures import row, total_row
from .test_import import SECOND, Gst2AImportTestBase


def total(entries, side):
    return sum(
        Decimal(e["amount"]) for e in entries if e["debit_or_credit"] == side
    )


class VoucherTypeTestBase(Gst2AImportTestBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        purchases = ParentLedger.objects.create(
            organization=cls.org, parent="Purchase Accounts",
        )
        cls.purchase_ledger = Ledger.objects.create(
            organization=cls.org, name="Purchase @ 18%", parent=purchases,
        )
        cls.round_off = Ledger.objects.create(
            organization=cls.org, name="Round Off", parent=cls.expense_ledger.parent,
        )
        cls.config = TallyConfig.objects.create(organization=cls.org)
        cls.config.chart_of_accounts_parents.add(purchases)
        cls.config.chart_of_accounts_expense_parents.add(cls.expense_ledger.parent)
        cls.config.round_off_parents.add(cls.expense_ledger.parent)

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def two_rate_invoice(self):
        """54075 @ 18% and 1000 @ 5%: 63808.50 + 1050, printed as 64859."""
        ledgers = self._ledgers()
        first = row(invoice_value=64859, **ledgers)
        second = row(
            rate=5, taxable_value=1000, cgst=25, sgst=25, invoice_value=64859, **ledgers,
        )
        return self._import([first, second, total_row(
            first, taxable_value=55075, cgst=4891.75, sgst=4891.75,
        )])[0]

    def patch(self, stored, **body):
        response = self.client.patch(
            reverse("gst2a:rows-update", args=[self.org.id, stored.id]), body, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def create(self, import_obj):
        return self.client.post(
            reverse("gst2a:create-journal-entries", args=[self.org.id]),
            {"import_id": str(import_obj.id)}, format="json",
        )

    def rows(self):
        return list(Gst2ARow.objects.filter(organization=self.org).order_by("rate"))


class VoucherFeedTests(VoucherTypeTestBase):
    def test_a_purchase_invoice_becomes_a_purchase_voucher(self):
        import_obj = self.two_rate_invoice()
        self.patch(self.rows()[0], voucher_type="Purchase", voucher_date="2026-08-05")
        for stored in self.rows():
            self.patch(stored, expense_ledger=str(self.purchase_ledger.id))

        response = self.create(import_obj)

        self.assertEqual(response.status_code, 201, response.data)
        bill = TallyVendorBill.objects.get(organization=self.org)
        self.assertFalse(TallyExpenseBill.objects.filter(organization=self.org).exists())
        self.assertTrue(bill.bill_belong_your_org)
        self.assertEqual({r.vendor_bill_id for r in self.rows()}, {bill.id})

        analyzed = TallyVendorAnalyzedBill.objects.get(selected_bill=bill)
        self.assertEqual(analyzed.vendor, self.vendor)
        self.assertEqual(analyzed.round_off, Decimal("0.50"))
        self.assertEqual(
            sorted((p.amount, p.product_gst, p.cgst, p.sgst, p.taxes.name) for p in analyzed.products.all()),
            [
                (Decimal("1000.00"), "5%", Decimal("25.00"), Decimal("25.00"), "Purchase @ 18%"),
                (Decimal("54075.00"), "18%", Decimal("4866.75"), Decimal("4866.75"), "Purchase @ 18%"),
            ],
        )

        payload = prepare_sync_data(analyzed, self.org)["data"]
        self.assertEqual(payload["voucher_date"], "05-08-2026")
        self.assertEqual(payload["bill_date"], "02-07-2026")
        booked = sum(Decimal(e["amount"]) for e in payload["ledgers"])
        self.assertEqual(booked, Decimal("64859.00"))

    def test_a_payment_invoice_becomes_a_balanced_payment_voucher(self):
        import_obj = self.two_rate_invoice()
        self.patch(self.rows()[0], voucher_type="Payment")

        response = self.create(import_obj)

        self.assertEqual(response.status_code, 201, response.data)
        bill = TallyPaymentBill.objects.get(organization=self.org)
        self.assertEqual({r.payment_bill_id for r in self.rows()}, {bill.id})
        analyzed = TallyPaymentAnalyzedBill.objects.get(selected_bill=bill)
        self.assertEqual(analyzed.vendor, self.vendor)
        # The bank account is the operator's to pick on the voucher.
        self.assertIsNone(analyzed.payment_mode)

        bank = ParentLedger.objects.create(organization=self.org, parent="Bank Accounts")
        analyzed.payment_mode = Ledger.objects.create(
            organization=self.org, name="HDFC Bank", parent=bank,
        )
        analyzed.save(skip_validation=True)
        payload = prepare_payment_sync_data(analyzed, self.org)["data"]
        self.assertEqual(payload["voucher_type"], "Payment")
        self.assertEqual(total(payload["ledgers"], "debit"), Decimal("64859.00"))
        self.assertEqual(total(payload["ledgers"], "credit"), Decimal("64859.00"))

    def test_journal_stays_the_default_and_posts_as_before(self):
        import_obj = self.two_rate_invoice()
        response = self.create(import_obj)

        self.assertEqual(response.status_code, 201, response.data)
        analyzed = TallyExpenseAnalyzedBill.objects.get(organization=self.org)
        payload = prepare_expense_sync_data(analyzed, self.org)["data"]
        self.assertEqual(
            payload["voucher_date"], timezone.localdate().strftime("%d-%m-%Y"),
        )
        # Kept on the row too, so the grid still says it tomorrow.
        self.assertEqual({r.voucher_date for r in self.rows()}, {timezone.localdate()})
        self.assertEqual(total(payload["ledgers"], "debit"), total(payload["ledgers"], "credit"))

    def test_the_consolidated_line_takes_the_picked_ledger(self):
        import_obj = self.two_rate_invoice()
        self.create(import_obj)
        analyzed = TallyExpenseAnalyzedBill.objects.get(organization=self.org)
        self.assertEqual(
            analyzed.consolidated_products.get().chart_of_accounts, self.expense_ledger,
        )

    def test_a_posted_purchase_is_locked_and_not_posted_again(self):
        import_obj = self.two_rate_invoice()
        self.patch(self.rows()[0], voucher_type="Purchase")
        for stored in self.rows():
            self.patch(stored, expense_ledger=str(self.purchase_ledger.id))
        self.create(import_obj)

        self.assertEqual(self.create(import_obj).status_code, 400)
        self.assertEqual(TallyVendorBill.objects.filter(organization=self.org).count(), 1)
        stored = self.rows()[0]
        edit = self.client.patch(
            reverse("gst2a:rows-update", args=[self.org.id, stored.id]),
            {"voucher_type": "Journal"}, format="json",
        )
        self.assertEqual(edit.status_code, 400)
        listing = self.client.get(
            reverse("gst2a:rows-list", args=[self.org.id]), {"status": "imported"},
        )
        self.assertEqual(len(listing.data), 2)
        self.assertEqual(str(listing.data[0]["bill"]), str(stored.vendor_bill_id))
        self.assertTrue(listing.data[0]["bill_name"])

    def test_an_incomplete_invoice_does_not_hold_back_the_others(self):
        ready = row(**self._ledgers())
        blank = row(**SECOND)
        import_obj, _ = self._import([ready, total_row(ready), blank, total_row(blank)])

        response = self.create(import_obj)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(len(response.data["created"]), 1)
        self.assertEqual(response.data["skipped"], [SECOND["invoice_number"]])


class RowEditTests(VoucherTypeTestBase):
    def test_type_and_date_apply_to_every_rate_line_of_the_invoice(self):
        self.two_rate_invoice()
        self.patch(self.rows()[0], voucher_type="Payment", voucher_date="2026-08-05")
        self.assertEqual(
            {(r.voucher_type, r.voucher_date) for r in self.rows()},
            {("Payment", date(2026, 8, 5))},
        )

    def test_changing_the_type_drops_a_ledger_that_type_does_not_offer(self):
        self.two_rate_invoice()
        self.patch(self.rows()[0], voucher_type="Purchase")
        self.assertEqual({r.expense_ledger for r in self.rows()}, {None})

    def test_changing_between_payment_and_journal_keeps_the_ledger(self):
        self.two_rate_invoice()
        self.patch(self.rows()[0], voucher_type="Payment")
        self.assertEqual({r.expense_ledger for r in self.rows()}, {self.expense_ledger})

    def test_the_supplier_rule_fills_the_ledger(self):
        PartyLedgerDefault.objects.create(
            organization=self.org, party=self.vendor, ledger=self.expense_ledger,
            source=PartyLedgerDefault.Source.MANUAL,
        )
        self._import([row()])
        self.assertEqual(self.rows()[0].expense_ledger, self.expense_ledger)

    def test_the_rule_follows_the_vendor_but_not_over_a_pick(self):
        PartyLedgerDefault.objects.create(
            organization=self.org, party=self.vendor, ledger=self.expense_ledger,
        )
        self._import([row(gstin="06ZZZZZ0000Z1ZZ", name="UNKNOWN SUPPLIER")])
        stored = self.rows()[0]
        self.assertIsNone(stored.expense_ledger)

        data = self.patch(stored, vendor_ledger=str(self.vendor.id))
        self.assertEqual(data["expense_ledger_name"], self.expense_ledger.name)
        # A supplier with no rule does not keep the previous one's.
        data = self.patch(stored, vendor_ledger=str(self.other_vendor.id))
        self.assertIsNone(data["expense_ledger"])

        self.patch(stored, expense_ledger=str(self.round_off.id))
        data = self.patch(stored, vendor_ledger=str(self.vendor.id))
        self.assertEqual(data["expense_ledger_name"], "Round Off")

    def test_a_second_workbook_keeps_what_the_operator_set(self):
        self._import([row()])
        self.patch(
            self.rows()[0], voucher_type="Payment", voucher_date="2026-08-05",
            expense_ledger=str(self.expense_ledger.id),
        )
        self._import([row(), row(rate=5, taxable_value=1000, cgst=25, sgst=25)], name="b.xlsx")

        rows = self.rows()
        self.assertEqual({r.voucher_type for r in rows}, {"Payment"})
        self.assertEqual({r.voucher_date for r in rows}, {date(2026, 8, 5)})
        self.assertIn(self.expense_ledger, {r.expense_ledger for r in rows})

    def test_an_unknown_voucher_type_is_refused(self):
        self._import([row()])
        response = self.client.patch(
            reverse("gst2a:rows-update", args=[self.org.id, self.rows()[0].id]),
            {"voucher_type": "Contra"}, format="json",
        )
        self.assertEqual(response.status_code, 400)
