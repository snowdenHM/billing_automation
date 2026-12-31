"""Zoho bills whose line rates already contain the GST.

The client's Correction 1 asks for Tally's "Lines include GST" on the
Zoho vouchers. Zoho Books has its own field for it, `is_inclusive_tax`,
on bills, expenses and invoices. It must be sent only when the switch is
on: a payload that changes for everybody else is a regression.
"""

import json
from unittest.mock import patch

from django.urls import reverse
from rest_framework.test import APITestCase

from apps.module.zoho.models import (
    ExpenseBill, ExpenseZohoBill, ExpenseZohoProduct,
    JournalBill, JournalZohoBill, JournalZohoProduct,
    SalesBill, SalesZohoBill, SalesZohoProduct,
    VendorBill, VendorZohoBill, VendorZohoProduct,
    ZohoChartOfAccount, ZohoCredentials, ZohoCustomer, ZohoVendor,
)
from apps.organizations.models import Organization, OrgMembership
from apps.users.models import User


class ZohoLinesIncludeGstTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="incl@example.com", password="x",
            first_name="I", last_name="G",
        )
        cls.org = Organization.objects.create(
            name="Inclusive Co", created_by=cls.user, owner=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        ZohoCredentials.objects.create(
            organization=cls.org, clientId="c", clientSecret="s",
            accessToken="tok", organisationId="60000",
        )
        cls.vendor = ZohoVendor.objects.create(
            organization=cls.org, contactId="v-1", companyName="Vijay Sales",
        )
        cls.customer = ZohoCustomer.objects.create(
            organization=cls.org, contactId="c-1", companyName="A Buyer",
        )
        cls.account = ZohoChartOfAccount.objects.create(
            organization=cls.org, accountId="a-1",
            accountName="Repairs", accountType="expense",
        )

    def setUp(self):
        self.client.force_authenticate(user=self.user)

    def _voucher(self, kind):
        upload, header, line, party = {
            "vendor": (VendorBill, VendorZohoBill, VendorZohoProduct,
                       {"vendor": self.vendor}),
            "expense": (ExpenseBill, ExpenseZohoBill, ExpenseZohoProduct,
                        {"vendor": self.vendor, "chart_of_accounts": self.account}),
            "sales": (SalesBill, SalesZohoBill, SalesZohoProduct,
                      {"customer": self.customer}),
            "journal": (JournalBill, JournalZohoBill, JournalZohoProduct,
                        {"vendor": self.vendor, "vendor_coa": self.account,
                         "vendor_amount": 118}),
        }[kind]
        bill = upload.objects.create(
            organization=self.org, billmunshiName=f"BM-{kind}", status="Verified",
        )
        zoho_bill = header.objects.create(
            organization=self.org, selectBill=bill, bill_no="7",
            bill_date="2026-12-01", **party,
        )
        extra = {"rate": 118, "quantity": 1} if kind in ("vendor", "sales") else {}
        if kind == "journal":
            extra = {"debit_or_credit": "debit"}
        line.objects.create(
            organization=self.org, zohoBill=zoho_bill, item_details="Repair",
            chart_of_accounts=self.account, amount=118, **extra,
        )
        return bill, zoho_bill

    def _sync(self, kind, bill):
        """What the real sync view posts to Zoho."""
        sent = {}

        class _Resp:
            status_code = 400
            text = '{"message": "stop here"}'
            content = text.encode()

            def json(self):
                return json.loads(self.text)

        def fake_post(url, headers=None, data=None, json=None, timeout=None, **_):
            sent["payload"] = json if json is not None else data
            return _Resp()

        with patch(f"apps.module.zoho.views.{kind}_bills.requests.post", fake_post):
            self.client.post(reverse(
                f"zoho:{kind}_bill_sync", args=[self.org.id, bill.id],
            ))
        payload = sent.get("payload")
        self.assertIsNotNone(payload, f"{kind}: the view never reached Zoho")
        return json.loads(payload) if isinstance(payload, (str, bytes)) else payload

    def test_only_the_switch_changes_the_payload(self):
        for kind in ("vendor", "expense", "sales"):
            with self.subTest(kind):
                bill, zoho_bill = self._voucher(kind)
                off = self._sync(kind, bill)
                self.assertNotIn("is_inclusive_tax", off)

                type(zoho_bill).objects.filter(pk=zoho_bill.pk).update(
                    lines_include_gst=True,
                )
                on = self._sync(kind, bill)
                self.assertIs(on.pop("is_inclusive_tax"), True)
                self.assertEqual(on, off)

    def test_a_journal_never_sends_it(self):
        """Zoho journals have no such field; the page posts net amounts."""
        bill, zoho_bill = self._voucher("journal")
        off = self._sync("journal", bill)
        JournalZohoBill.objects.filter(pk=zoho_bill.pk).update(
            lines_include_gst=True,
        )
        self.assertEqual(self._sync("journal", bill), off)

    def test_verify_keeps_the_switch_and_leaves_it_alone_when_unsent(self):
        for kind in ("vendor", "expense", "sales", "journal"):
            with self.subTest(kind):
                bill, zoho_bill = self._voucher(kind)
                url = reverse(
                    f"zoho:{kind}_bill_verify", args=[self.org.id, bill.id],
                )
                for body, expected in (
                    ({"note": "a"}, False),
                    ({"lines_include_gst": True}, True),
                    ({"note": "b"}, True),
                    ({"lines_include_gst": False}, False),
                ):
                    type(bill).objects.filter(pk=bill.pk).update(status="Analysed")
                    self.client.post(
                        url, {"zoho_bill": {"bill_no": "7", **body}}, format="json",
                    )
                    zoho_bill.refresh_from_db()
                    self.assertIs(zoho_bill.lines_include_gst, expected, body)

                detail = self.client.get(reverse(
                    f"zoho:{kind}_bill_detail", args=[self.org.id, bill.id],
                ))
                self.assertIs(
                    detail.data["zoho_bill"]["lines_include_gst"], False,
                )
