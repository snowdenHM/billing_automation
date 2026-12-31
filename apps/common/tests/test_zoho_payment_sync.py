"""Zoho payment and receipt vouchers reach Zoho Books.

Their shared sync called `zoho_api_base` without importing it, so every
attempt ended in a NameError before anything was posted. (Sales had the
same fault; its sync is driven in test_zoho_lines_include_gst.)
"""

import json
from unittest.mock import patch

from django.urls import reverse
from rest_framework.test import APITestCase

from apps.module.zoho.models import (
    PaymentBill, PaymentZohoBill, ReceiptBill, ReceiptZohoBill,
    ZohoChartOfAccount, ZohoCredentials, ZohoCustomer, ZohoVendor,
)
from apps.organizations.models import Organization, OrgMembership
from apps.users.models import User


class ZohoPaymentSyncTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="pay@example.com", password="x",
            first_name="P", last_name="Y",
        )
        cls.org = Organization.objects.create(
            name="Paying Co", created_by=cls.user, owner=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        ZohoCredentials.objects.create(
            organization=cls.org, clientId="c", clientSecret="s",
            accessToken="tok", organisationId="60000",
        )
        cls.bank = ZohoChartOfAccount.objects.create(
            organization=cls.org, accountId="a-1",
            accountName="HDFC Bank", accountType="bank",
        )

    def _sync(self, kind, upload, header, **party):
        self.client.force_authenticate(user=self.user)
        bill = upload.objects.create(
            organization=self.org, billmunshiName=f"BM-{kind}", status="Verified",
        )
        header.objects.create(
            organization=self.org, selectBill=bill, bill_no="7",
            bill_date="2026-12-01", amount=500, **party,
        )
        sent = {}

        class _Resp:
            status_code = 400
            text = '{"message": "stop here"}'
            content = text.encode()

            def json(self):
                return json.loads(self.text)

        def fake_post(url, **kwargs):
            sent["url"] = url
            return _Resp()

        with patch(
            "apps.module.zoho.views.payment_voucher_helpers.requests.post",
            fake_post,
        ):
            self.client.post(reverse(
                f"zoho:{kind}_bill_sync", args=[self.org.id, bill.id],
            ))
        return sent.get("url", "")

    def test_a_payment_is_posted(self):
        vendor = ZohoVendor.objects.create(
            organization=self.org, contactId="v-1", companyName="A Vendor",
        )
        url = self._sync(
            "payment", PaymentBill, PaymentZohoBill,
            vendor=vendor, paid_through_account=self.bank,
        )
        self.assertIn("/books/v3/vendorpayments", url)

    def test_a_receipt_is_posted(self):
        customer = ZohoCustomer.objects.create(
            organization=self.org, contactId="c-1", companyName="A Buyer",
        )
        url = self._sync(
            "receipt", ReceiptBill, ReceiptZohoBill,
            customer=customer, deposit_to_account=self.bank,
        )
        self.assertIn("/books/v3/customerpayments", url)
