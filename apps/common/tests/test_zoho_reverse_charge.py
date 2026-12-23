"""Reverse charge reaches Zoho, and its refusal names the vendor.

Reported from production on 2026-12-23, once the account-type refusal
was cleared: syncing a Zoho vendor bill answered "Reverse charge should
be applied on import of services or purchases from unregistered
vendors".

Two defects behind it. The REVERSE CHARGE checkbox on each line was
saved to `ZohoVendorProduct.reverse_charge_tax_id` and never sent -
Zoho carries the flag on the bill, not the line, so ticking it changed
nothing. And Zoho's message names no vendor, so the operator cannot
tell whether the bill is wrong or the vendor master is.
"""

import json
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.module.zoho.models import (
    VendorBill, VendorZohoBill, VendorZohoProduct,
    ZohoChartOfAccount, ZohoCredentials, ZohoVendor,
)
from apps.module.zoho.views.helpers import explain_reverse_charge_refusal
from apps.organizations.models import Organization, OrgMembership
from apps.users.models import User

REFUSAL = (
    "Reverse charge should be applied on import of services or "
    "purchases from unregistered vendors."
)


class ReverseChargeExplainerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="rcm@example.com", password="x",
            first_name="R", last_name="C",
        )
        cls.org = Organization.objects.create(
            name="RCM Co", created_by=cls.user, owner=cls.user,
        )
        cls.other_org = Organization.objects.create(
            name="Other RCM Co", created_by=cls.user, owner=cls.user,
        )
        cls.vendor = ZohoVendor.objects.create(
            organization=cls.org, contactId="v-100",
            companyName="Computer Junctions Pvt Ltd", gstNo="",
            gst_treatment="business_none",
        )

    def test_the_vendor_is_named_and_both_ways_out_are_given(self):
        out = explain_reverse_charge_refusal(
            self.org, REFUSAL, {"vendor_id": "v-100", "line_items": []},
        )
        self.assertIn("Computer Junctions Pvt Ltd", out)
        self.assertIn("business_none", out)
        self.assertIn("tick Reverse Charge", out)
        self.assertIn("GST number in Zoho Books", out)

    def test_an_unrelated_zoho_message_is_untouched(self):
        other = "Invalid value passed for bill_number"
        self.assertEqual(
            explain_reverse_charge_refusal(
                self.org, other, {"vendor_id": "v-100"},
            ),
            other,
        )

    def test_the_json_string_form_of_the_payload_is_read(self):
        out = explain_reverse_charge_refusal(
            self.org, REFUSAL, '{"vendor_id": "v-100"}',
        )
        self.assertIn("Computer Junctions Pvt Ltd", out)

    def test_a_vendor_of_another_org_is_never_named(self):
        out = explain_reverse_charge_refusal(
            self.other_org, REFUSAL, {"vendor_id": "v-100"},
        )
        self.assertNotIn("Computer Junctions", out)
        self.assertIn("this vendor", out)

    def test_a_blank_treatment_is_not_reported_as_one(self):
        ZohoVendor.objects.filter(pk=self.vendor.pk).update(gst_treatment="")
        out = explain_reverse_charge_refusal(
            self.org, REFUSAL, {"vendor_id": "v-100"},
        )
        self.assertIn("Computer Junctions Pvt Ltd", out)
        self.assertNotIn("Zoho holds it as", out)

    def test_unparseable_payload_leaves_the_message_alone(self):
        self.assertEqual(
            explain_reverse_charge_refusal(self.org, REFUSAL, "not json"),
            REFUSAL,
        )


class ReverseChargeReachesZohoTests(APITestCase):
    """The checkbox on a line must become the flag on the bill."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="rcmsync@example.com", password="x",
            first_name="S", last_name="Y",
        )
        cls.org = Organization.objects.create(
            name="RCM Sync Co", created_by=cls.user, owner=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        ZohoCredentials.objects.create(
            organization=cls.org, clientId="c", clientSecret="s",
            accessToken="tok", organisationId="60000",
        )
        cls.vendor = ZohoVendor.objects.create(
            organization=cls.org, contactId="v-200",
            companyName="Vision Graphics", gstNo="",
            gst_treatment="business_none",
        )
        cls.account = ZohoChartOfAccount.objects.create(
            organization=cls.org, accountId="a-1",
            accountName="Printing and Stationery", accountType="expense",
        )

    def setUp(self):
        self.client.force_authenticate(user=self.user)
        self.bill = VendorBill.objects.create(
            organization=self.org, billmunshiName="BM-RCM", status="Verified",
        )
        self.zoho_bill = VendorZohoBill.objects.create(
            organization=self.org, selectBill=self.bill, vendor=self.vendor,
            bill_no="165", bill_date="2025-08-18",
        )
        self.product = VendorZohoProduct.objects.create(
            organization=self.org, zohoBill=self.zoho_bill,
            item_name="BROCHURE", chart_of_accounts=self.account,
            rate=38, quantity=600, amount=22800,
        )

    def _sync(self, zoho_says="boom"):
        """Drive the real sync view.

        Returns the payload posted to Zoho and the view's own response,
        so a test can assert on either half.
        """
        sent = {}
        body = json.dumps({"message": zoho_says})

        class _Resp:
            status_code = 400
            text = body
            content = body.encode()

            def json(self):
                return json.loads(body)

        def fake_post(url, headers=None, data=None, timeout=None):
            sent["payload"] = json.loads(data)
            return _Resp()

        url = reverse(
            "zoho:vendor_bill_sync",
            kwargs={"org_id": str(self.org.id), "bill_id": str(self.bill.id)},
        )
        with patch("apps.module.zoho.views.vendor_bills.requests.post", fake_post):
            response = self.client.post(url)
        return sent.get("payload"), response

    def test_a_ticked_line_marks_the_whole_bill(self):
        VendorZohoProduct.objects.filter(pk=self.product.pk).update(
            reverse_charge_tax_id=True,
        )
        payload, _ = self._sync()
        self.assertIsNotNone(payload, "the view never reached Zoho")
        self.assertIs(payload.get("is_reverse_charge_applied"), True)

    def test_an_unticked_bill_sends_no_flag_at_all(self):
        payload, _ = self._sync()
        self.assertIsNotNone(payload, "the view never reached Zoho")
        self.assertNotIn("is_reverse_charge_applied", payload)

    def test_zohos_refusal_comes_back_naming_the_vendor(self):
        _, response = self._sync(zoho_says=REFUSAL)
        body = json.dumps(response.data)
        self.assertIn("Vision Graphics", body)
        self.assertIn("business_none", body)
        self.assertIn("tick Reverse Charge", body)
