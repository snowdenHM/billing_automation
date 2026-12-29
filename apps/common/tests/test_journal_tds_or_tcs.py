"""TDS or TCS on the Journal voucher.

TDS is withheld from the vendor and is no part of the invoice total. TCS
is charged by the vendor on top of the invoice, so it is. Both use the
same amount and ledger columns, which is what goes to Tally.
"""

from decimal import Decimal

from django.urls import reverse
from rest_framework.test import APITestCase

from apps.common.services.suggestions import learnable_fields
from apps.module.tally.models import (
    Ledger, ParentLedger, TallyExpenseAnalyzedBill, TallyExpenseAnalyzedProduct,
    TallyExpenseBill, TallyPaymentAnalyzedBill, TallyReceiptAnalyzedBill,
)
from apps.module.tally.views.expense_bills import prepare_expense_sync_data
from apps.organizations.models import Organization, OrgMembership
from apps.users.models import User


class JournalTdsOrTcsTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="tcs@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="TCS Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )

        def ledger(name, parent):
            group, _ = ParentLedger.objects.get_or_create(
                organization=cls.org, parent=parent,
            )
            return Ledger.objects.create(
                organization=cls.org, name=name, parent=group,
            )

        cls.vendor = ledger("Scrap Seller", "Sundry Creditors")
        cls.expense = ledger("Scrap Purchase", "Indirect Expenses")
        cls.round_off = ledger("Round Off", "Indirect Expenses")
        cls.igst = ledger("IGST Input 18%", "Duties & Taxes")
        cls.tcs = ledger("TCS Receivable", "Duties & Taxes")
        cls.tds = ledger("TDS Payable", "Duties & Taxes")

    def setUp(self):
        self.client.force_authenticate(user=self.user)
        self.bill = TallyExpenseBill.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        self.analysed = TallyExpenseAnalyzedBill.objects.create(
            organization=self.org, selected_bill=self.bill, bill_no="TCS-1",
            consolidate=False,
        )
        self.item = TallyExpenseAnalyzedProduct.objects.create(
            organization=self.org, expense_bill=self.analysed,
            item_details="Scrap", amount=Decimal("3000.00"),
        )

    def verify(self, *, tax, total, vendor_amount):
        """3,000 of scrap and 540 IGST, plus the given TDS or TCS."""
        response = self.client.post(
            reverse("tally:expense-bill-verify", args=[self.org.id]),
            {
                "bill_id": str(self.bill.id),
                "analyzed_bill": str(self.analysed.id),
                "analyzed_data": {
                    "vendor_id": str(self.vendor.id), "bill_no": "TCS-1",
                    "total": total, "vendor_amount": vendor_amount,
                    "vendor_debit_or_credit": "credit", "consolidate": False,
                    "gst_lines": [{
                        "rate": "18%", "tax_type": "IGST", "amount": "540.00",
                        "ledger": str(self.igst.id), "debit_or_credit": "debit",
                    }],
                    "taxes": {"tds": tax, "igst": {
                        "amount": "540.00", "ledger_id": str(self.igst.id),
                        "debit_or_credit": "debit"}},
                    "expense_items": [{
                        "item_id": str(self.item.id), "item_details": "Scrap",
                        "chart_of_accounts_id": str(self.expense.id),
                        "amount": "3000.00", "debit_or_credit": "debit",
                    }],
                },
            }, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.analysed.refresh_from_db()

    def tcs_block(self, **over):
        return {"type": "TCS", "rate": 2, "amount": "70.80",
                "ledger_id": str(self.tcs.id), "debit_or_credit": "debit", **over}

    def posted(self):
        rows = prepare_expense_sync_data(self.analysed, self.org)["data"]["ledgers"]
        return [(r["ledger"], r["amount"], r["debit_or_credit"].lower()) for r in rows]

    def test_a_new_voucher_is_tds(self):
        self.assertEqual(self.analysed.tds_tcs_type, "TDS")
        self.assertIsNone(self.analysed.tcs_rate)

    def test_tcs_is_saved_and_returned(self):
        self.verify(tax=self.tcs_block(), total="3610.80", vendor_amount="3610.80")
        self.assertEqual(self.analysed.tds_tcs_type, "TCS")
        self.assertEqual(self.analysed.tcs_rate, Decimal("2"))
        body = self.client.get(reverse(
            "tally:expense-bill-detail", args=[self.org.id, self.bill.id],
        )).content.decode()
        self.assertIn('"tds_tcs_type":"TCS"', body)
        self.assertIn('"tcs_rate":"2.000"', body)

    def test_tcs_is_posted_on_its_own_ledger_and_balances(self):
        self.verify(tax=self.tcs_block(), total="3610.80", vendor_amount="3610.80")
        rows = self.posted()
        self.assertIn(("TCS Receivable", "70.80", "debit"), rows)
        balance = sum(
            Decimal(a) if side == "debit" else -Decimal(a) for _, a, side in rows
        )
        self.assertEqual(balance, 0, rows)

    def test_the_round_off_counts_tcs_in_the_printed_total(self):
        """3,610.80 printed as 3,611: 0.20 of rounding, not 71."""
        self.verify(tax=self.tcs_block(), total="3611.00", vendor_amount="3610.80")
        self.assertEqual(self.analysed.round_off, Decimal("0.20"))
        self.assertEqual(self.analysed.round_off_debit_or_credit, "debit")
        self.assertEqual(self.analysed.vendor_amount, Decimal("3611.00"))

    def test_tds_still_stays_out_of_the_printed_total(self):
        self.verify(
            tax={"type": "TDS", "rate": 2, "amount": "60.00",
                 "ledger_id": str(self.tds.id), "debit_or_credit": "credit"},
            total="3540.40", vendor_amount="3480.00",
        )
        self.assertEqual(self.analysed.round_off, Decimal("0.40"))
        self.assertEqual(self.analysed.vendor_amount, Decimal("3480.40"))
        self.assertIsNone(self.analysed.tcs_rate)
        self.assertIn(("TDS Payable", "60.00", "credit"), self.posted())

    def test_a_client_that_does_not_send_the_type_leaves_it_alone(self):
        self.verify(tax=self.tcs_block(), total="3610.80", vendor_amount="3610.80")
        block = self.tcs_block()
        del block["type"], block["rate"]
        self.verify(tax=block, total="3610.80", vendor_amount="3610.80")
        self.assertEqual(self.analysed.tds_tcs_type, "TCS")
        self.assertEqual(self.analysed.tcs_rate, Decimal("2"))

    def test_a_tcs_ledger_is_not_learnt_as_the_tds_ledger(self):
        self.assertIn("tds_taxes", learnable_fields(self.analysed))
        self.analysed.tds_tcs_type = "TCS"
        self.assertNotIn("tds_taxes", learnable_fields(self.analysed))

    def move(self, to):
        self.verify(tax=self.tcs_block(), total="3610.80", vendor_amount="3610.80")
        # A verified bill cannot be moved; one put back to Analysed can.
        TallyExpenseBill.objects.filter(pk=self.bill.pk).update(status="Analysed")
        response = self.client.post(
            reverse("tally:tally-bills-move", args=[self.org.id]),
            {"from": "expense", "to": to, "bill_ids": [str(self.bill.id)]},
            format="json",
        )
        self.assertEqual(response.data["successful_moves"], 1, response.data)

    def test_a_payment_keeps_the_tcs_when_the_voucher_moves_there(self):
        self.move("payment")
        moved = TallyPaymentAnalyzedBill.objects.get(organization=self.org)
        self.assertEqual(
            (moved.tds_tcs_type, moved.tcs_rate, moved.tds, moved.tds_debit_or_credit),
            ("TCS", Decimal("2"), Decimal("70.80"), "debit"),
        )
        self.assertFalse(moved.other_adjustment)

    def test_a_receipt_cannot_hold_tcs_so_it_becomes_an_adjustment(self):
        self.move("receipt")
        moved = TallyReceiptAnalyzedBill.objects.get(organization=self.org)
        self.assertFalse(moved.tds)
        self.assertEqual(moved.other_adjustment, Decimal("70.80"))
        self.assertEqual(moved.other_adjustment_debit_or_credit, "debit")
