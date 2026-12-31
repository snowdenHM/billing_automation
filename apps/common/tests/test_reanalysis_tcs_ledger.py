"""Re-analysis of a TCS voucher leaves a usable TDS ledger behind.

Analysis reads TDS only, so a TCS picked before it no longer describes
the amount and neither does the TCS ledger. Blanking the ledger left the
voucher with a TDS figure and no ledger to post it to, which the sync
refuses as unbalanced without saying which box to fill. It falls back to
the TDS ledger configured for the organisation instead.
"""

from decimal import Decimal

from django.test import TestCase

from apps.module.tally.models import (
    Ledger, ParentLedger, TallyConfig, TallyExpenseAnalyzedBill,
    TallyExpenseBill, TallyPaymentAnalyzedBill, TallyPaymentBill,
)
from apps.module.tally.views import expense_bills, payment_bills
from apps.organizations.models import Organization, OrgMembership
from apps.users.models import User

ANALYSIS = {
    "invoiceNumber": "RE-1",
    "dateIssued": "2026-12-01",
    "total": 3540,
    "igst": 0,
    "cgst": 0,
    "sgst": 0,
    "tds": 100,
    "from": {},
    "to": {},
    "expenses": [],
}


class ReanalysedTcsKeepsALedgerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="retcs@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Re-analysis Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        group, _ = ParentLedger.objects.get_or_create(
            organization=cls.org, parent="Duties & Taxes",
        )
        cls.tcs = Ledger.objects.create(
            organization=cls.org, name="TCS Receivable", parent=group,
        )
        cls.tds = Ledger.objects.create(
            organization=cls.org, name="TDS Payable", parent=group,
        )
        cls.config = TallyConfig.objects.create(
            organization=cls.org, tds_ledger=cls.tds,
        )

    def _payment(self):
        bill = TallyPaymentBill.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        analysed = TallyPaymentAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill, bill_no="RE-1",
            tds=Decimal("100.00"), tds_tcs_type="TCS",
            tcs_rate=Decimal("1.000"), tds_taxes=self.tcs,
        )
        return bill, analysed

    def _journal(self):
        bill = TallyExpenseBill.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        analysed = TallyExpenseAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill, bill_no="RE-1",
            tds=Decimal("100.00"), tds_tcs_type="TCS",
            tcs_rate=Decimal("1.000"), tds_taxes=self.tcs,
        )
        return bill, analysed

    def test_the_payment_voucher_falls_back_to_the_configured_ledger(self):
        bill, analysed = self._payment()
        payment_bills.process_payment_analysis_data(bill, dict(ANALYSIS), self.org)
        analysed.refresh_from_db()
        self.assertEqual(analysed.tds_tcs_type, "TDS")
        self.assertIsNone(analysed.tcs_rate)
        self.assertEqual(analysed.tds_taxes, self.tds)

    def test_the_journal_voucher_falls_back_to_the_configured_ledger(self):
        bill, analysed = self._journal()
        expense_bills.process_expense_analysis_data(bill, dict(ANALYSIS), self.org)
        analysed.refresh_from_db()
        self.assertEqual(analysed.tds_tcs_type, "TDS")
        self.assertIsNone(analysed.tcs_rate)
        self.assertEqual(analysed.tds_taxes, self.tds)

    def test_no_configured_ledger_leaves_the_box_empty_rather_than_wrong(self):
        self.config.tds_ledger = None
        self.config.save(update_fields=["tds_ledger"])
        bill, analysed = self._payment()
        payment_bills.process_payment_analysis_data(bill, dict(ANALYSIS), self.org)
        analysed.refresh_from_db()
        self.assertEqual(analysed.tds_tcs_type, "TDS")
        self.assertIsNone(analysed.tds_taxes)

    def test_a_tds_voucher_keeps_the_ledger_the_operator_picked(self):
        bill, analysed = self._payment()
        analysed.tds_tcs_type = "TDS"
        analysed.tds_taxes = self.tcs
        analysed.tcs_rate = None
        analysed.save()
        payment_bills.process_payment_analysis_data(bill, dict(ANALYSIS), self.org)
        analysed.refresh_from_db()
        self.assertEqual(analysed.tds_taxes, self.tcs)
