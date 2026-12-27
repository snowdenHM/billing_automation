"""The "Input not eligible" switch on Purchase, Payment and Journal vouchers.

Off by default and only recorded for now: what it should do to the
posting has not been decided, so the Tally payload must not change.
"""

from decimal import Decimal

from django.urls import reverse
from rest_framework.test import APITestCase

from apps.module.tally.models import (
    TallyExpenseAnalyzedBill, TallyExpenseBill, TallyPaymentAnalyzedBill,
    TallyPaymentBill, TallyVendorAnalyzedBill, TallyVendorBill,
)
from apps.module.tally.views.expense_bills import prepare_expense_sync_data
from apps.module.tally.views.payment_bills import prepare_payment_sync_data
from apps.module.tally.views.vendor_bills import prepare_sync_data
from apps.organizations.models import Organization, OrgMembership
from apps.users.models import User

VOUCHERS = {
    "vendor": (TallyVendorBill, TallyVendorAnalyzedBill,
               "vendor-bill", prepare_sync_data),
    "expense": (TallyExpenseBill, TallyExpenseAnalyzedBill,
                "expense-bill", prepare_expense_sync_data),
    "payment": (TallyPaymentBill, TallyPaymentAnalyzedBill,
                "payment-voucher", prepare_payment_sync_data),
}


class InputNotEligibleTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="input@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Input Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )

    def setUp(self):
        self.client.force_authenticate(user=self.user)

    def make(self, key):
        bill_model, analysed_model, _, _ = VOUCHERS[key]
        bill = bill_model.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        analysed = analysed_model.objects.create(
            organization=self.org, selected_bill=bill, bill_no="INE-1",
            total=Decimal("1000.00"),
        )
        return bill, analysed

    def verify(self, key, bill, data):
        response = self.client.post(
            reverse(f"tally:{VOUCHERS[key][2]}-verify", args=[self.org.id]),
            {"bill_id": str(bill.id), "analyzed_data": data,
             "analyzed_bill": str(
                 VOUCHERS[key][1].objects.get(selected_bill=bill).id)},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)

    def test_it_is_off_until_turned_on_and_survives_a_save_without_the_key(self):
        for key in VOUCHERS:
            with self.subTest(voucher=key):
                bill, analysed = self.make(key)
                self.assertFalse(analysed.input_not_eligible)
                for data, expected in (
                    ({"input_not_eligible": True}, True),
                    ({"note": "x"}, True),
                    ({"input_not_eligible": False}, False),
                ):
                    self.verify(key, bill, data)
                    analysed.refresh_from_db()
                    self.assertIs(analysed.input_not_eligible, expected, data)

    def test_the_page_gets_it_back(self):
        for key, (_, _, name, _) in VOUCHERS.items():
            with self.subTest(voucher=key):
                bill, analysed = self.make(key)
                analysed.input_not_eligible = True
                analysed.save(update_fields=["input_not_eligible"])
                response = self.client.get(
                    reverse(f"tally:{name}-detail", args=[self.org.id, bill.id]),
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn('"input_not_eligible":true', response.content.decode())

    def test_the_tally_payload_is_the_same_either_way(self):
        for key, (_, _, _, prepare) in VOUCHERS.items():
            with self.subTest(voucher=key):
                _, analysed = self.make(key)
                off = prepare(analysed, self.org)
                analysed.input_not_eligible = True
                analysed.save(update_fields=["input_not_eligible"])
                self.assertEqual(prepare(analysed, self.org), off)

    def test_moving_the_voucher_keeps_it(self):
        for source, target in (("vendor", "expense"), ("expense", "payment"),
                               ("payment", "vendor"), ("vendor", "sales")):
            with self.subTest(source=source, target=target):
                bill, analysed = self.make(source)
                analysed.input_not_eligible = True
                analysed.save(update_fields=["input_not_eligible"])
                response = self.client.post(
                    reverse("tally:tally-bills-move", args=[self.org.id]),
                    {"from": source, "to": target, "bill_ids": [str(bill.id)]},
                    format="json",
                )
                self.assertEqual(response.data["successful_moves"], 1, response.data)
                if target in VOUCHERS:
                    self.assertTrue(
                        VOUCHERS[target][1].objects.filter(
                            organization=self.org, input_not_eligible=True,
                        ).exists()
                    )
