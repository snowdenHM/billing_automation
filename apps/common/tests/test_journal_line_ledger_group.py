"""Where a line ledger typed by name is created, per feed.

A line's chart-of-accounts can arrive as a UUID or as a name. When it is
a name and no such ledger exists, one is created — and which Tally group
it lands in comes from the ``tax_type`` the caller passes.

The three journal feeds each have their own dropdown, scoped to their own
parent groups, and each passed its own key. Two of them passed the
purchase key `'COA'` by copy-paste: a receipt line and a journal line
both created income ledgers under Purchase Accounts, where the dropdown
that offered them would never show them again. The client reported it as
"I created housekeeping equipment here but it didn't pick".

Nothing asserted the key, so sharing the updater left it free to drift.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.module.tally.models import (
    Ledger, ParentLedger, TallyConfig,
    TallyExpenseAnalyzedBill, TallyExpenseAnalyzedProduct, TallyExpenseBill,
    TallyPaymentAnalyzedBill, TallyPaymentBill,
    TallyReceiptAnalyzedBill, TallyReceiptBill,
)
from apps.module.tally.views.expense_bills import (
    update_analyzed_expense_bill_data, update_analyzed_expense_products,
)
from apps.module.tally.views.payment_bills import update_analyzed_payment_products
from apps.module.tally.views.receipt_bills import update_analyzed_receipt_products
from apps.organizations.models import Organization

User = get_user_model()


class LineLedgerGroupTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="group@journal.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Line Group Org", owner=cls.user, created_by=cls.user,
        )
        cls.purchase_group = ParentLedger.objects.create(
            organization=cls.org, parent="Purchase Accounts",
        )
        cls.sales_group = ParentLedger.objects.create(
            organization=cls.org, parent="Sales Accounts",
        )
        cls.adhoc_group = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        cls.bank_group = ParentLedger.objects.create(
            organization=cls.org, parent="Bank Accounts",
        )
        cls.bank = Ledger.objects.create(
            organization=cls.org, name="HDFC Bank", parent=cls.bank_group,
        )

        config = TallyConfig.objects.create(organization=cls.org)
        config.chart_of_accounts_parents.set([cls.purchase_group])
        config.purchase_expense_parents.set([cls.purchase_group])
        config.sales_coa_parents.set([cls.sales_group])
        config.adhoc_parents.set([cls.adhoc_group])

    def _payment(self):
        bill = TallyPaymentBill.objects.create(
            organization=self.org, bill_munshi_name="PAY-GROUP",
            uploaded_by=self.user,
        )
        analyzed = TallyPaymentAnalyzedBill(
            selected_bill=bill, organization=self.org, bill_no="PV-G",
            total=Decimal("500"), payment_mode=self.bank,
            vendor_amount=Decimal("500"), vendor_debit_or_credit="credit",
        )
        analyzed.save(skip_validation=True)
        return analyzed

    def _receipt(self):
        bill = TallyReceiptBill.objects.create(
            organization=self.org, bill_munshi_name="RCP-GROUP",
            uploaded_by=self.user,
        )
        analyzed = TallyReceiptAnalyzedBill(
            selected_bill=bill, organization=self.org, bill_no="RV-G",
            total=Decimal("500"), receipt_mode=self.bank,
            customer_amount=Decimal("500"), customer_debit_or_credit="debit",
        )
        analyzed.save(skip_validation=True)
        return analyzed

    def _expense(self):
        bill = TallyExpenseBill.objects.create(
            organization=self.org, bill_munshi_name="EXP-GROUP",
            uploaded_by=self.user,
        )
        analyzed = TallyExpenseAnalyzedBill(
            selected_bill=bill, organization=self.org, bill_no="JE-G",
            total=Decimal("500"), vendor=None,
            vendor_amount=Decimal("500"), vendor_debit_or_credit="credit",
        )
        analyzed.save(skip_validation=True)
        return analyzed

    def test_a_journal_line_creates_its_ledger_in_the_adhoc_group(self):
        """The Journal Entry's own dropdown is scoped by ``adhoc_parents``."""
        analyzed = self._expense()
        update_analyzed_expense_products(
            analyzed,
            [{"item_details": "Housekeeping", "amount": 500,
              "debit_or_credit": "debit",
              "chart_of_accounts": "Brand New Housekeeping Equipment"}],
            self.org,
        )
        made = Ledger.objects.get(
            organization=self.org, name__iexact="Brand New Housekeeping Equipment",
        )
        self.assertEqual(
            made.parent, self.adhoc_group,
            "a journal line ledger landed outside the group its own picker "
            "queries — the client reported exactly this",
        )

    def test_clearing_a_line_ledger_actually_clears_it(self):
        """The blank sentinel must null the FK, not keep the old pick.

        The Journal Entry's updater had no branch for this, so a line
        whose ledger the operator cleared came back on reload with the
        ledger still on it.
        """
        analyzed = self._expense()
        existing = TallyExpenseAnalyzedProduct.objects.create(
            expense_bill=analyzed, organization=self.org,
            item_details="Housekeeping", chart_of_accounts=self.bank,
            amount=Decimal("500"), debit_or_credit="debit",
        )
        update_analyzed_expense_products(
            analyzed,
            [{"item_id": str(existing.id), "item_details": "Housekeeping",
              "amount": 500, "debit_or_credit": "debit",
              "chart_of_accounts": "No COA Ledger"}],
            self.org,
        )
        existing.refresh_from_db()
        self.assertIsNone(
            existing.chart_of_accounts,
            "the cleared ledger came back",
        )

    def test_clearing_a_tax_ledger_actually_clears_it(self):
        """Same gap one level up: the bill's own tax ledger slots.

        The Journal Entry's verify path resolved a tax ledger but had no
        branch for the blank sentinel, so a TDS or round-off ledger the
        operator cleared stayed on the voucher and went to Tally.
        """
        analyzed = self._expense()
        analyzed.tds = Decimal("50")
        analyzed.tds_taxes = self.bank
        analyzed.save(skip_validation=True)

        update_analyzed_expense_bill_data(
            analyzed,
            {"taxes": {"tds": {"amount": "50", "ledger": "No Tax Ledger",
                               "debit_or_credit": "credit"}}},
            self.org,
        )
        analyzed.refresh_from_db()
        self.assertIsNone(
            analyzed.tds_taxes,
            "the cleared tax ledger stayed on the voucher",
        )

    def test_a_payment_line_creates_its_ledger_in_the_purchase_group(self):
        analyzed = self._payment()
        update_analyzed_payment_products(
            analyzed,
            [{"item_details": "Rent", "amount": 500, "debit_or_credit": "debit",
              "chart_of_accounts": "Brand New Office Rent"}],
            self.org,
        )
        made = Ledger.objects.get(
            organization=self.org, name__iexact="Brand New Office Rent",
        )
        self.assertEqual(made.parent, self.purchase_group)

    def test_a_receipt_line_creates_its_ledger_in_the_sales_group(self):
        """A receipt line is income.

        Created under Purchase Accounts it never reappears in the
        dropdown that offered it, because that dropdown is scoped by
        ``sales_coa_parents``.
        """
        analyzed = self._receipt()
        update_analyzed_receipt_products(
            analyzed,
            [{"item_details": "Consulting", "amount": 500,
              "debit_or_credit": "credit",
              "chart_of_accounts": "Brand New Consulting Income"}],
            self.org,
        )
        made = Ledger.objects.get(
            organization=self.org, name__iexact="Brand New Consulting Income",
        )
        self.assertEqual(
            made.parent, self.sales_group,
            "a receipt line ledger landed in the purchase group — the "
            "dropdown that offered it will never show it again",
        )

    def test_an_existing_ledger_is_reused_rather_than_duplicated(self):
        Ledger.objects.create(
            organization=self.org, name="Consulting Income",
            parent=self.sales_group,
        )
        analyzed = self._receipt()
        update_analyzed_receipt_products(
            analyzed,
            [{"item_details": "Consulting", "amount": 500,
              "debit_or_credit": "credit",
              "chart_of_accounts": "consulting income"}],
            self.org,
        )
        self.assertEqual(
            Ledger.objects.filter(
                organization=self.org, name__iexact="Consulting Income",
            ).count(),
            1,
            "a case difference spawned a duplicate ledger",
        )

    def test_an_unbalanced_voucher_is_refused(self):
        analyzed = self._receipt()
        with self.assertRaises(Exception) as caught:
            update_analyzed_receipt_products(
                analyzed,
                [{"item_details": "Consulting", "amount": 400,
                  "debit_or_credit": "credit",
                  "chart_of_accounts": str(self.bank.id)}],
                self.org,
            )
        self.assertIn("must be equal", str(caught.exception))
