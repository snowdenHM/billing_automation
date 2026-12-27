"""The ledger picked on a voucher is the ledger that is saved.

Reported 2026-12-27: "we are loosing our selections when I click Verify".
The line ledger went to the server by name. With a ledger of the same
name in another Tally group, the lookup could return that one, which the
screen's dropdown does not list — so the pick came back as an empty box.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.module.tally import models as m
from apps.module.tally.serializers.expense_serializers import (
    TallyExpenseAnalyzedBillSerializer,
)
from apps.module.tally.serializers.sales_serializers import (
    TallySalesAnalyzedBillSerializer,
)
from apps.module.tally.serializers.vendor_serializers import (
    TallyVendorAnalyzedBillSerializer,
)
from apps.module.tally.views import expense_bills, sales_bills, vendor_bills
from apps.module.tally.views.helpers import ledger_by_id
from apps.organizations.models import Organization

User = get_user_model()

# (views module, analysed bill, serializer)
INVOICES = (
    (sales_bills, m.TallySalesAnalyzedBill, TallySalesAnalyzedBillSerializer),
    (vendor_bills, m.TallyVendorAnalyzedBill, TallyVendorAnalyzedBillSerializer),
)


class VerifyKeepsPickedLedgerTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        owner = User.objects.create_user(
            email="picked@keeps.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Picked Org", owner=owner, created_by=owner,
        )
        cls.other_org = Organization.objects.create(
            name="Other Org", owner=owner, created_by=owner,
        )
        # Three of one name, so whichever a name lookup returns, at least
        # one of the picks below would have been lost to it.
        cls.namesakes = [
            m.Ledger.objects.create(
                organization=cls.org, name="Service Charges",
                parent=m.ParentLedger.objects.create(
                    organization=cls.org, parent=group,
                ),
            )
            for group in ("Suspense A/c", "Sales Accounts", "Indirect Incomes")
        ]

    def _line(self, ledger):
        return {
            "item_details": "Stall Service Charges",
            "tax_ledger": ledger.name, "tax_ledger_id": str(ledger.id),
            "price": 100, "quantity": 1, "amount": 100, "product_gst": "18%",
        }

    def test_single_lines_keep_the_picked_namesake(self):
        for views, model, serializer in INVOICES:
            for ledger in self.namesakes:
                with self.subTest(model=model.__name__, group=ledger.parent.parent):
                    bill = model.objects.create(organization=self.org)
                    views.update_analyzed_bill_data(
                        bill, {"products": [self._line(ledger)]}, self.org)
                    row = serializer(bill).data["products"][0]
                    self.assertEqual(str(row["taxes"]), str(ledger.id))

    def test_consolidated_lines_keep_the_picked_namesake(self):
        for views, model, serializer in INVOICES:
            for ledger in self.namesakes:
                with self.subTest(model=model.__name__, group=ledger.parent.parent):
                    bill = model.objects.create(
                        organization=self.org, consolidate=True)
                    views.update_analyzed_bill_data(bill, {
                        "consolidate": True,
                        "consolidate_prod": [self._line(ledger)],
                    }, self.org)
                    row = serializer(bill).data["consolidate_prod"][0]
                    self.assertEqual(row["tax_ledger_id"], str(ledger.id))
                    self.assertEqual(row["taxes"], str(ledger.id))

    def test_consolidated_lines_keep_what_was_typed(self):
        for views, model, serializer in INVOICES:
            with self.subTest(model=model.__name__):
                bill = model.objects.create(
                    organization=self.org, consolidate=True)
                first, second, third = (str(x.id) for x in self.namesakes)
                line = {
                    **self._line(self.namesakes[1]),
                    "hsn": "9983", "unit": "NOS", "discount": -10,
                    "cgst_ledger": first, "sgst_ledger": second,
                    "igst_ledger": third,
                }
                views.update_analyzed_bill_data(bill, {
                    "consolidate": True, "consolidate_prod": [line],
                }, self.org)
                row = serializer(bill).data["consolidate_prod"][0]
                self.assertEqual(
                    (row["hsn"], row["unit"], row["discount"]),
                    ("9983", "NOS", 10.0),
                )
                self.assertEqual(
                    (row["cgst_ledger"], row["sgst_ledger"], row["igst_ledger"]),
                    (first, second, third),
                )

    def test_a_row_that_cannot_be_saved_fails_the_save(self):
        """It used to be skipped, and the voucher "verified" without it."""
        for views, model, serializer in INVOICES:
            with self.subTest(model=model.__name__):
                bill = model.objects.create(
                    organization=self.org, consolidate=True)
                payload = {
                    "consolidate": True,
                    "consolidate_prod": [self._line(self.namesakes[0])],
                }
                views.update_analyzed_bill_data(bill, payload, self.org)
                with patch.object(
                    views, "consolidated_line_extras",
                    side_effect=RuntimeError("could not read the row"),
                ), self.assertRaises(RuntimeError):
                    views.update_analyzed_bill_data(bill, payload, self.org)
                self.assertEqual(
                    len(serializer(bill).data["consolidate_prod"]), 1)

    def test_a_consolidated_line_named_only_still_saves(self):
        """Clients that send just the name keep working."""
        for views, model, serializer in INVOICES:
            with self.subTest(model=model.__name__):
                bill = model.objects.create(
                    organization=self.org, consolidate=True)
                line = self._line(self.namesakes[0])
                del line["tax_ledger_id"]
                views.update_analyzed_bill_data(bill, {
                    "consolidate": True, "consolidate_prod": [line],
                }, self.org)
                row = serializer(bill).data["consolidate_prod"][0]
                self.assertEqual(row["tax_ledger"], "Service Charges")

    def test_journal_consolidated_lines_keep_the_picked_namesake(self):
        for ledger in self.namesakes:
            with self.subTest(group=ledger.parent.parent):
                bill = m.TallyExpenseAnalyzedBill.objects.create(
                    organization=self.org, consolidate=True)
                expense_bills.update_analyzed_expense_bill_data(bill, {
                    "consolidate": True,
                    "consolidate_prod": [{
                        "item_details": "Stall", "amount": "100",
                        "debit_or_credit": "debit",
                        "chart_of_accounts": ledger.name,
                        "chart_of_accounts_id": str(ledger.id),
                    }],
                }, self.org)
                row = TallyExpenseAnalyzedBillSerializer(
                    bill).data["consolidate_prod"][0]
                self.assertEqual(row["chart_of_accounts_id"], str(ledger.id))

    def test_an_id_from_another_organisation_is_not_used(self):
        ledger = self.namesakes[0]
        self.assertEqual(ledger_by_id(ledger.id, self.org), ledger)
        self.assertIsNone(ledger_by_id(ledger.id, self.other_org))
        self.assertIsNone(ledger_by_id("not-a-uuid", self.org))
        self.assertIsNone(ledger_by_id(None, self.org))
