"""A failed save must not take the operator's work with it.

Reported 2026-12-25: "if entry is failed in tally for any reason, system
is loosing all the selections or edits we made in the template... we
should save everything once we click on Verify".

The consolidated-products path on every voucher deletes the stored rows
and then recreates them from the payload. The recreate sat in a
``try/except Exception`` that logged and carried on, so a failure
anywhere in it committed the delete with nothing to replace it: verify
answered 200, and reopening the voucher showed every line ledger blank.

The whole verify runs in one transaction, so raising restores the rows
and the operator is told the save failed.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.module.tally.models import (
    Ledger, ParentLedger,
    TallyExpenseAnalyzedBill, TallyExpenseConsolidatedProduct,
)
from apps.module.tally.views.expense_bills import (
    update_analyzed_expense_bill_data,
)
from apps.organizations.models import Organization

User = get_user_model()


class VerifyKeepsConsolidatedLinesTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        owner = User.objects.create_user(
            email="verify@keeps.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Keeps Org", owner=owner, created_by=owner,
        )
        parent = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        cls.ledger = Ledger.objects.create(
            organization=cls.org, name="Office Expenses", parent=parent,
        )

    def _bill_with_a_saved_line(self):
        bill = TallyExpenseAnalyzedBill.objects.create(
            organization=self.org, consolidate=True,
        )
        TallyExpenseConsolidatedProduct.objects.create(
            expense_bill=bill, organization=self.org,
            item_details="Consolidated expense entries",
            amount="1785.24", debit_or_credit="debit",
            chart_of_accounts=self.ledger,
        )
        return bill

    PAYLOAD = {
        "consolidate": True,
        "consolidate_prod": [{
            "item_details": "Consolidated expense entries",
            "amount": "1785.24",
            "debit_or_credit": "debit",
        }],
    }

    def test_a_failed_recreate_leaves_the_saved_line_in_place(self):
        bill = self._bill_with_a_saved_line()
        payload = dict(self.PAYLOAD)
        payload["consolidate_prod"] = [
            {**payload["consolidate_prod"][0],
             "chart_of_accounts": str(self.ledger.id)},
        ]

        with patch.object(
            TallyExpenseConsolidatedProduct.objects, "create",
            side_effect=RuntimeError("database said no"),
        ):
            with self.assertRaises(Exception):
                update_analyzed_expense_bill_data(bill, payload, self.org)

        rows = TallyExpenseConsolidatedProduct.objects.filter(expense_bill=bill)
        self.assertEqual(
            rows.count(), 1,
            "the saved consolidated line was deleted and never replaced — "
            "the operator's ledger choice is gone",
        )
        self.assertEqual(rows.first().chart_of_accounts, self.ledger)

    def test_a_good_save_still_replaces_the_line(self):
        """The guard must not freeze the rows it protects."""
        bill = self._bill_with_a_saved_line()
        payload = dict(self.PAYLOAD)
        payload["consolidate_prod"] = [{
            "item_details": "Edited by the operator",
            "amount": "1512.50",
            "debit_or_credit": "debit",
            "chart_of_accounts": str(self.ledger.id),
        }]
        update_analyzed_expense_bill_data(bill, payload, self.org)

        rows = TallyExpenseConsolidatedProduct.objects.filter(expense_bill=bill)
        self.assertEqual(rows.count(), 1)
        row = rows.first()
        self.assertEqual(row.item_details, "Edited by the operator")
        self.assertEqual(row.chart_of_accounts, self.ledger)
