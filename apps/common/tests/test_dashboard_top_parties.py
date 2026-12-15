"""Who the dashboard says you trade with most.

Two faults in one card. It read only the purchase and sales vouchers,
so a party that appears solely on a journal, payment or receipt voucher
could never rank — the card understated who the business actually deals
with. And it counted trashed bills, while every other figure on the
page excludes them, which made this the one card that disagreed with
the rest.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.module.tally.models import (
    Ledger, ParentLedger,
    TallyPaymentAnalyzedBill, TallyPaymentBill,
    TallyReceiptAnalyzedBill, TallyReceiptBill,
    TallySalesAnalyzedBill, TallySalesBill,
    TallyVendorAnalyzedBill, TallyVendorBill,
)
from apps.organizations.models import Organization, OrgMembership

User = get_user_model()


class TopPartiesTests(APITestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="top-parties@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Top Parties Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )

    def setUp(self):
        self.client.force_authenticate(self.user)
        self.parent = ParentLedger.objects.create(
            organization=self.org, parent="Sundry Creditors",
        )

    def _ledger(self, name):
        return Ledger.objects.create(
            organization=self.org, name=name, parent=self.parent,
        )

    def _voucher(self, bill_model, analysed_model, party_field, party,
                 amount, trashed=False):
        bill = bill_model.objects.create(
            organization=self.org, uploaded_by=self.user,
        )
        if trashed:
            bill.deleted_at = timezone.now()
            bill.save(update_fields=["deleted_at"])
        return analysed_model.objects.create(
            organization=self.org, selected_bill=bill,
            total=Decimal(amount), **{party_field: party},
        )

    def _insights(self):
        url = reverse("dashboard:tally_insights", args=[self.org.id])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def _named(self, rows):
        return {r["name"]: r["amount"] for r in rows}

    def test_a_payment_only_party_is_counted(self):
        """It appears on no purchase voucher, so it used to be invisible."""
        party = self._ledger("Payment Only Vendor")
        self._voucher(
            TallyPaymentBill, TallyPaymentAnalyzedBill, "vendor", party, "5000",
        )
        vendors = self._named(self._insights()["top_vendors"])
        self.assertIn("Payment Only Vendor", vendors, vendors)
        self.assertEqual(vendors["Payment Only Vendor"], 5000.0)

    def test_a_receipt_only_party_is_counted(self):
        party = self._ledger("Receipt Only Customer")
        self._voucher(
            TallyReceiptBill, TallyReceiptAnalyzedBill, "customer", party, "900",
        )
        customers = self._named(self._insights()["top_customers"])
        self.assertIn("Receipt Only Customer", customers, customers)

    def test_one_party_sums_across_voucher_types(self):
        party = self._ledger("Acme Supplies")
        self._voucher(
            TallyVendorBill, TallyVendorAnalyzedBill, "vendor", party, "1000",
        )
        self._voucher(
            TallyPaymentBill, TallyPaymentAnalyzedBill, "vendor", party, "250",
        )
        vendors = self._named(self._insights()["top_vendors"])
        self.assertEqual(
            vendors["Acme Supplies"], 1250.0,
            "the same party was reported twice or only once instead of summed",
        )

    def test_a_trashed_bill_is_not_counted(self):
        party = self._ledger("Deleted Co")
        self._voucher(
            TallyVendorBill, TallyVendorAnalyzedBill, "vendor", party, "7000",
            trashed=True,
        )
        self.assertNotIn(
            "Deleted Co", self._named(self._insights()["top_vendors"]),
            "a trashed voucher was counted here while every other figure "
            "on the page excludes it",
        )

    def test_a_trashed_bill_does_not_inflate_a_live_party(self):
        party = self._ledger("Mixed Co")
        self._voucher(
            TallySalesBill, TallySalesAnalyzedBill, "customer", party, "400",
        )
        self._voucher(
            TallySalesBill, TallySalesAnalyzedBill, "customer", party, "600",
            trashed=True,
        )
        customers = self._named(self._insights()["top_customers"])
        self.assertEqual(customers["Mixed Co"], 400.0)
