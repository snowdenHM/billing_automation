"""The Zoho half of "a failed save must not take the operator's work with it".

``test_verify_never_loses_lines.py`` covers the Tally vouchers. The same
delete-then-recreate shape lives on every Zoho verify path, and there it
was still logging and carrying on:

* the consolidated rows are deleted and recreated from the payload, so a
  failure in the recreate committed the delete with nothing to replace
  it — verify answered 200 and the voucher reopened with no lines;
* on the vendor voucher a line the operator added was created inside its
  own ``try``, and a failure there skipped that row and answered 200
  without it.

Every Zoho verify runs inside one ``transaction.atomic()`` with an outer
handler that answers 500, so raising restores the rows and tells the
operator the save failed.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.module.zoho.models import (
    ExpenseZohoBill, ExpenseZohoConsolidatedProduct,
    JournalZohoBill, JournalZohoConsolidatedProduct,
    VendorBill, VendorZohoBill, VendorZohoConsolidatedProduct,
    VendorZohoProduct, ZohoChartOfAccount, ZohoVendor,
)
from apps.module.zoho.views.expense_bills import _update_expense_consolidated
from apps.module.zoho.views.journal_bills import _update_journal_consolidated
from apps.organizations.models import Organization, OrgMembership

User = get_user_model()


class _ZohoVerifyBase:

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email=f"{cls.__name__.lower()}@zohoverify.test",
            password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name=f"{cls.__name__} Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        cls.account = ZohoChartOfAccount.objects.create(
            organization=cls.org, accountId="a-1", accountName="Office Expenses",
        )


class JournalConsolidatedTests(_ZohoVerifyBase, TestCase):

    def _bill_with_a_saved_line(self):
        bill = JournalZohoBill.objects.create(
            organization=self.org, consolidate=True,
        )
        JournalZohoConsolidatedProduct.objects.create(
            zohoBill=bill, organization=self.org,
            consolidated_item_details="Consolidated journal entries",
            consolidated_amount="1785.24", debit_or_credit="debit",
            chart_of_accounts=self.account,
        )
        return bill

    PAYLOAD = [{
        "item_details": "Edited by the operator",
        "amount": "1512.50",
        "debit_or_credit": "debit",
    }]

    def test_a_failed_recreate_leaves_the_saved_line_in_place(self):
        bill = self._bill_with_a_saved_line()
        with patch.object(
            JournalZohoConsolidatedProduct.objects, "create",
            side_effect=RuntimeError("database said no"),
        ):
            with self.assertRaises(Exception):
                with transaction.atomic():
                    _update_journal_consolidated(bill, self.PAYLOAD, self.org)

        rows = JournalZohoConsolidatedProduct.objects.filter(zohoBill=bill)
        self.assertEqual(
            rows.count(), 1,
            "the saved consolidated line was deleted and never replaced",
        )
        self.assertEqual(rows.first().chart_of_accounts, self.account)

    def test_a_good_save_still_replaces_the_line(self):
        bill = self._bill_with_a_saved_line()
        with transaction.atomic():
            _update_journal_consolidated(bill, self.PAYLOAD, self.org)
        rows = JournalZohoConsolidatedProduct.objects.filter(zohoBill=bill)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.first().consolidated_item_details,
                         "Edited by the operator")


class ExpenseConsolidatedTests(_ZohoVerifyBase, TestCase):

    def _bill_with_a_saved_line(self):
        bill = ExpenseZohoBill.objects.create(
            organization=self.org, consolidate=True,
        )
        ExpenseZohoConsolidatedProduct.objects.create(
            zohoBill=bill, organization=self.org,
            consolidated_item_details="Consolidated expense entries",
            consolidated_amount="1785.24",
            chart_of_accounts=self.account,
        )
        return bill

    PAYLOAD = [{
        "item_details": "Edited by the operator",
        "amount": "1512.50",
    }]

    def test_a_failed_recreate_leaves_the_saved_line_in_place(self):
        bill = self._bill_with_a_saved_line()
        with patch.object(
            ExpenseZohoConsolidatedProduct.objects, "create",
            side_effect=RuntimeError("database said no"),
        ):
            with self.assertRaises(Exception):
                with transaction.atomic():
                    _update_expense_consolidated(bill, self.PAYLOAD, self.org)

        rows = ExpenseZohoConsolidatedProduct.objects.filter(zohoBill=bill)
        self.assertEqual(
            rows.count(), 1,
            "the saved consolidated line was deleted and never replaced",
        )
        self.assertEqual(rows.first().chart_of_accounts, self.account)

    def test_a_good_save_still_replaces_the_line(self):
        bill = self._bill_with_a_saved_line()
        with transaction.atomic():
            _update_expense_consolidated(bill, self.PAYLOAD, self.org)
        rows = ExpenseZohoConsolidatedProduct.objects.filter(zohoBill=bill)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.first().consolidated_item_details,
                         "Edited by the operator")


class VendorVerifyTests(_ZohoVerifyBase, APITestCase):
    """Vendor verify is a view, not a helper, so this one goes over HTTP."""

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(user=self.user)
        self.vendor = ZohoVendor.objects.create(
            organization=self.org, contactId="v-1",
            companyName="AIRTEL BROADBAND", gstNo="",
        )

    def _bill(self, name):
        bill = VendorBill.objects.create(
            organization=self.org, billmunshiName=name, status="Analysed",
        )
        analyzed = VendorZohoBill.objects.create(
            organization=self.org, selectBill=bill, vendor=self.vendor,
            bill_no="INV-1", bill_date="2025-04-01",
        )
        return bill, analyzed

    def _post(self, bill, analyzed, zoho_bill):
        return self.client.post(
            reverse("zoho:vendor_bill_verify", args=[self.org.id, bill.id]),
            {"bill_id": str(bill.id), "zoho_bill": zoho_bill}, format="json",
        )

    def _base_payload(self, analyzed):
        return {
            "vendor": str(analyzed.vendor_id),
            "bill_no": analyzed.bill_no,
            "bill_date": "2025-04-01",
        }

    def test_a_line_that_cannot_be_created_fails_the_save(self):
        bill, analyzed = self._bill("zoho-vendor-create")
        payload = self._base_payload(analyzed)
        payload["products"] = [{
            "item_name": "line", "item_details": "line",
            "chart_of_accounts": str(self.account.id), "amount": "100",
        }]

        with patch.object(
            VendorZohoProduct.objects, "create",
            side_effect=RuntimeError("database said no"),
        ):
            response = self._post(bill, analyzed, payload)

        self.assertEqual(
            response.status_code, 500,
            "a line the operator added was dropped and verify still answered OK",
        )
        bill.refresh_from_db()
        self.assertNotEqual(
            bill.status, "Verified",
            "the voucher was marked Verified without the operator's line",
        )

    def test_a_failed_consolidated_recreate_leaves_the_saved_lines(self):
        bill, analyzed = self._bill("zoho-vendor-consolidated")
        VendorZohoConsolidatedProduct.objects.create(
            zohoBill=analyzed, organization=self.org,
            consolidated_item_name="Consolidated Product",
            consolidated_item_details="Consolidated vendor items",
            consolidated_amount="1785.24",
            chart_of_accounts=self.account,
        )
        payload = self._base_payload(analyzed)
        payload["consolidate_prod"] = [{
            "item_name": "Edited by the operator",
            "item_details": "Edited by the operator",
            "amount": "1512.50",
        }]

        with patch.object(
            VendorZohoConsolidatedProduct.objects, "create",
            side_effect=RuntimeError("database said no"),
        ):
            response = self._post(bill, analyzed, payload)

        self.assertEqual(response.status_code, 500)
        rows = VendorZohoConsolidatedProduct.objects.filter(zohoBill=analyzed)
        self.assertEqual(
            rows.count(), 1,
            "the saved consolidated line was deleted and never replaced",
        )
        self.assertEqual(rows.first().chart_of_accounts, self.account)

    def test_a_good_verify_still_saves(self):
        """The guard must not break the save it protects."""
        bill, analyzed = self._bill("zoho-vendor-good")
        payload = self._base_payload(analyzed)
        payload["products"] = [{
            "item_name": "line", "item_details": "line",
            "chart_of_accounts": str(self.account.id), "amount": "100",
        }]
        response = self._post(bill, analyzed, payload)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(analyzed.products.count(), 1)
