"""TDS or TCS on the Payment voucher, and what reaches Tally.

``prepare_payment_sync_data`` works the bank amount out as the invoice
total less or plus the TDS. TCS is already in the invoice total, so left
alone it would be paid twice and the voucher refused as unbalanced.
"""

from decimal import Decimal
from unittest import mock

from django.urls import reverse
from rest_framework.test import APITestCase

from apps.module.tally.models import (
    Ledger, ParentLedger, TallyPaymentAnalyzedBill, TallyPaymentAnalyzedProduct,
    TallyPaymentBill,
)
from apps.module.tally.views import payment_bills
from apps.module.tally.views.payment_bills import payment_sync_payload
from apps.organizations.models import Organization, OrgMembership
from apps.users.models import User


class PaymentTdsOrTcsTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="paytcs@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Pay TCS Org", owner=cls.user, created_by=cls.user,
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
        cls.bank = ledger("HDFC Bank", "Bank Accounts")
        cls.expense = ledger("Scrap Purchase", "Indirect Expenses")
        cls.round_off = ledger("Round Off", "Indirect Expenses")
        cls.igst = ledger("IGST Input 18%", "Duties & Taxes")
        cls.tcs = ledger("TCS Receivable", "Duties & Taxes")
        cls.tds = ledger("TDS Payable", "Duties & Taxes")

    def setUp(self):
        self.client.force_authenticate(user=self.user)
        self.bill = TallyPaymentBill.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        self.analysed = TallyPaymentAnalyzedBill.objects.create(
            organization=self.org, selected_bill=self.bill, bill_no="PAY-1",
            consolidate=False,
        )
        self.item = TallyPaymentAnalyzedProduct.objects.create(
            organization=self.org, payment_bill=self.analysed,
            item_details="Scrap", amount=Decimal("3000.00"),
        )

    def verify(self, *, tax, total, paid):
        """3,000 of scrap and 540 IGST, plus the given TDS or TCS."""
        response = self.client.post(
            reverse("tally:payment-voucher-verify", args=[self.org.id]),
            {
                "bill_id": str(self.bill.id),
                "analyzed_bill": str(self.analysed.id),
                "analyzed_data": {
                    "vendor_id": str(self.vendor.id), "bill_no": "PAY-1",
                    "payment_mode_id": str(self.bank.id),
                    "total": total, "vendor_amount": paid,
                    "vendor_debit_or_credit": "credit", "consolidate": False,
                    "gst_lines": [{
                        "rate": "18%", "tax_type": "IGST", "amount": "540.00",
                        "ledger": str(self.igst.id), "debit_or_credit": "debit",
                    }],
                    "taxes": {"tds": tax, "igst": {
                        "amount": "540.00", "ledger_id": str(self.igst.id),
                        "debit_or_credit": "debit"}},
                    "payment_items": [{
                        "item_id": str(self.item.id), "item_details": "Scrap",
                        "chart_of_accounts_id": str(self.expense.id),
                        "amount": "3000.00", "debit_or_credit": "debit",
                    }],
                },
            }, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.analysed = TallyPaymentAnalyzedBill.objects.get(pk=self.analysed.pk)

    def tcs_block(self, **over):
        return {"type": "TCS", "rate": 2, "amount": "70.80",
                "ledger_id": str(self.tcs.id), "debit_or_credit": "debit", **over}

    def tds_block(self):
        return {"type": "TDS", "rate": 2, "amount": "60.00",
                "ledger_id": str(self.tds.id), "debit_or_credit": "credit"}

    def posted(self):
        data = payment_sync_payload(self.analysed, self.org)["data"]
        return data, [(r["ledger"], r["amount"], r["debit_or_credit"]) for r in data["ledgers"]]

    def test_a_new_voucher_is_tds(self):
        self.assertEqual(self.analysed.tds_tcs_type, "TDS")
        self.assertIsNone(self.analysed.tcs_rate)

    def test_tcs_is_saved_and_returned(self):
        self.verify(tax=self.tcs_block(), total="3610.80", paid="3610.80")
        self.assertEqual(self.analysed.tds_tcs_type, "TCS")
        self.assertEqual(self.analysed.tcs_rate, Decimal("2"))
        body = self.client.get(reverse(
            "tally:payment-voucher-detail", args=[self.org.id, self.bill.id],
        )).content.decode()
        self.assertIn('"tds_tcs_type":"TCS"', body)
        self.assertIn('"tcs_rate":"2.000"', body)

    def test_the_bank_pays_the_invoice_total_and_tcs_has_its_own_ledger(self):
        self.verify(tax=self.tcs_block(), total="3610.80", paid="3610.80")
        data, rows = self.posted()
        self.assertEqual(rows, [
            ("HDFC Bank", "3610.80", "credit"),
            ("Scrap Purchase", "3000.00", "debit"),
            ("IGST Input 18%", "540.00", "debit"),
            ("TCS Receivable", "70.80", "debit"),
        ])
        self.assertEqual(data["total_amount"], "3610.80")
        # Building the payload must not change the voucher.
        self.assertEqual(self.analysed.total, Decimal("3610.80"))

    def test_tcs_moved_to_the_credit_side_still_balances(self):
        self.verify(tax=self.tcs_block(debit_or_credit="credit"),
                    total="3469.20", paid="3469.20")
        self.assertIn(("HDFC Bank", "3469.20", "credit"), self.posted()[1])

    def test_the_round_off_counts_tcs(self):
        self.verify(tax=self.tcs_block(), total="3611.00", paid="3610.80")
        self.assertEqual(self.analysed.round_off, Decimal("0.20"))
        self.assertIn(("HDFC Bank", "3611.00", "credit"), self.posted()[1])

    def test_a_tds_voucher_posts_exactly_as_before(self):
        self.verify(tax=self.tds_block(), total="3540.00", paid="3480.00")
        data, rows = self.posted()
        self.assertIn(("HDFC Bank", "3480.00", "credit"), rows)
        self.assertIn(("TDS Payable", "60.00", "credit"), rows)
        self.assertEqual(
            {"data": data},
            payment_bills.prepare_payment_sync_data(self.analysed, self.org),
        )

    def test_sync_accepts_the_voucher_and_the_feed_carries_it(self):
        self.verify(tax=self.tcs_block(), total="3610.80", paid="3610.80")
        response = self.client.post(
            reverse("tally:payment-voucher-sync", args=[self.org.id]),
            {"bill_id": str(self.bill.id)}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        from apps.module.tally.views import journal_common
        with mock.patch.object(journal_common, "_sync_data_to_xml", return_value="") as xml:
            self.client.get(reverse("tally:payment-vouchers-sync-list", args=[self.org.id]))
        posted = xml.call_args.args[0][0]
        self.assertEqual(posted["total_amount"], "3610.80")
        self.assertEqual(posted["ledgers"][0]["amount"], "3610.80")

    def test_switching_back_to_tds_drops_the_tcs_rate(self):
        self.verify(tax=self.tcs_block(), total="3610.80", paid="3610.80")
        self.verify(tax=self.tds_block(), total="3540.00", paid="3480.00")
        self.assertEqual(self.analysed.tds_tcs_type, "TDS")
        self.assertIsNone(self.analysed.tcs_rate)

    def test_a_client_that_does_not_send_the_type_leaves_it_alone(self):
        self.verify(tax=self.tcs_block(), total="3610.80", paid="3610.80")
        block = self.tcs_block()
        del block["type"], block["rate"]
        self.verify(tax=block, total="3610.80", paid="3610.80")
        self.assertEqual(self.analysed.tds_tcs_type, "TCS")
        self.assertEqual(self.analysed.tcs_rate, Decimal("2"))
