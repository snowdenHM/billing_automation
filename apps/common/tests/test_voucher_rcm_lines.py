"""Reverse charge on the Journal and Payment vouchers.

Correction 29. Two scenarios have to work on both stacks: a bill that
shows GST, and a bill that shows none at all. The second is the one
that used to do nothing — with no input rows there was nothing to
mirror, so the switch moved and the voucher did not.

The input rows for a no-GST bill are seeded in the UI (18% of the line
subtotal) and arrive here as ordinary GST lines, so what is tested
below is what the server does with them: one credit row per input row,
same amount, against the RCM payable group, and a voucher that still
balances well enough to be verified.
"""

from decimal import Decimal

from django.test import TestCase

from apps.module.tally.models import (
    Ledger, ParentLedger, TallyConfig,
    TallyExpenseAnalyzedBill, TallyExpenseBill, TallyExpenseGstLine,
    TallyPaymentAnalyzedBill, TallyPaymentBill, TallyPaymentGstLine,
)
from apps.module.tally.reverse_charge import (
    rcm_choices_from_payload, rcm_ledger_for, sync_rcm_lines,
)
from apps.module.tally.views.expense_bills import update_analyzed_expense_products
from apps.module.tally.views.payment_bills import update_analyzed_payment_products
from apps.organizations.models import Organization
from apps.users.models import User


class VoucherRcmTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="voucher-rcm@example.com", password="x-test-pass-123",
            first_name="V", last_name="R",
        )
        cls.org = Organization.objects.create(
            name="Voucher RCM Co", owner=cls.user, created_by=cls.user,
        )
        rcm_parent = ParentLedger.objects.create(
            organization=cls.org, parent="Duties & Taxes - RCM",
        )
        input_parent = ParentLedger.objects.create(
            organization=cls.org, parent="Duties & Taxes",
        )
        cls.rcm_igst_12 = Ledger.objects.create(
            organization=cls.org, name="IGST RCM @ 12%", parent=rcm_parent,
        )
        cls.rcm_igst_18 = Ledger.objects.create(
            organization=cls.org, name="IGST RCM @ 18%", parent=rcm_parent,
        )
        cls.rcm_igst_imports = Ledger.objects.create(
            organization=cls.org, name="IGST RCM Imports", parent=rcm_parent,
        )
        cls.input_igst_18 = Ledger.objects.create(
            organization=cls.org, name="IGST (Input) @ 18%", parent=input_parent,
        )
        config = TallyConfig.objects.create(organization=cls.org)
        config.rcm_parents.set([rcm_parent])

    # -- fixtures ------------------------------------------------------

    def payment_bill(self, reverse_charge=True, tax=Decimal("90.00")):
        bill = TallyPaymentBill.objects.create(
            organization=self.org, bill_munshi_name="PAY-RCM-1",
        )
        analyzed = TallyPaymentAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill,
            total=Decimal("500.00"), vendor_amount=Decimal("500.00"),
            vendor_debit_or_credit="credit",
            igst=tax, is_reverse_charge=reverse_charge,
        )
        TallyPaymentGstLine.objects.create(
            organization=self.org, payment_bill=analyzed, rate="18%",
            tax_type="IGST", amount=tax, ledger=self.input_igst_18,
            debit_or_credit="debit",
        )
        return analyzed

    def expense_bill(self, reverse_charge=True, tax=Decimal("90.00")):
        bill = TallyExpenseBill.objects.create(
            organization=self.org, bill_munshi_name="EXP-RCM-1",
        )
        analyzed = TallyExpenseAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill,
            total=Decimal("500.00"), vendor_amount=Decimal("500.00"),
            vendor_debit_or_credit="credit",
            igst=tax, is_reverse_charge=reverse_charge,
        )
        TallyExpenseGstLine.objects.create(
            organization=self.org, expense_bill=analyzed, rate="18%",
            tax_type="IGST", amount=tax, ledger=self.input_igst_18,
            debit_or_credit="debit",
        )
        return analyzed

    def rows(self, analyzed):
        lines = analyzed.gst_lines.all()
        return [
            (l.rate, l.tax_type, l.amount, l.debit_or_credit, l.ledger)
            for l in lines
        ]

    def sides(self, analyzed):
        debit = sum(
            l.amount for l in analyzed.gst_lines.filter(debit_or_credit="debit")
        )
        credit = sum(
            l.amount for l in analyzed.gst_lines.filter(debit_or_credit="credit")
        )
        return debit, credit

    # -- the no-GST bill, both stacks ----------------------------------

    def test_a_seeded_no_gst_payment_voucher_gets_a_balanced_pair(self):
        analyzed = self.payment_bill()
        created, removed = sync_rcm_lines(analyzed, self.org)

        self.assertEqual((created, removed), (1, 0))
        debit, credit = self.sides(analyzed)
        self.assertEqual(debit, Decimal("90.00"))
        self.assertEqual(credit, Decimal("90.00"))

    def test_a_seeded_no_gst_expense_voucher_gets_a_balanced_pair(self):
        analyzed = self.expense_bill()
        created, removed = sync_rcm_lines(analyzed, self.org)

        self.assertEqual((created, removed), (1, 0))
        debit, credit = self.sides(analyzed)
        self.assertEqual(debit, Decimal("90.00"))
        self.assertEqual(credit, Decimal("90.00"))

    def test_the_liability_row_posts_to_the_rcm_group(self):
        for analyzed in (self.payment_bill(), self.expense_bill()):
            sync_rcm_lines(analyzed, self.org)
            liability = analyzed.gst_lines.get(debit_or_credit="credit")
            self.assertEqual(liability.rate, "RCM 18%")
            self.assertEqual(liability.ledger, self.rcm_igst_18)

    def test_syncing_twice_adds_nothing(self):
        analyzed = self.payment_bill()
        sync_rcm_lines(analyzed, self.org)
        self.assertEqual(sync_rcm_lines(analyzed, self.org), (0, 0))
        self.assertEqual(analyzed.gst_lines.count(), 2)

    # -- turning it off ------------------------------------------------

    def test_switching_off_removes_only_our_rows(self):
        analyzed = self.payment_bill()
        sync_rcm_lines(analyzed, self.org)

        analyzed.is_reverse_charge = False
        created, removed = sync_rcm_lines(analyzed, self.org)

        self.assertEqual((created, removed), (0, 1))
        self.assertEqual(
            self.rows(analyzed),
            [("18%", "IGST", Decimal("90.00"), "debit", self.input_igst_18)],
        )

    def test_an_ordinary_voucher_is_untouched(self):
        analyzed = self.expense_bill(reverse_charge=False)
        self.assertEqual(sync_rcm_lines(analyzed, self.org), (0, 0))
        self.assertEqual(analyzed.gst_lines.count(), 1)

    # -- the operator's ledger ----------------------------------------

    def test_the_chosen_ledger_survives_a_resync(self):
        analyzed = self.payment_bill()
        payload = [
            {"rate": "18%", "tax_type": "IGST", "amount": "90.00"},
            {
                "rate": "RCM 18%", "tax_type": "IGST", "amount": "90.00",
                "ledger": str(self.rcm_igst_imports.id),
            },
        ]
        chosen = rcm_choices_from_payload(payload, self.org)
        sync_rcm_lines(analyzed, self.org, chosen=chosen)
        liability = analyzed.gst_lines.get(debit_or_credit="credit")
        self.assertEqual(liability.ledger, self.rcm_igst_imports)

        sync_rcm_lines(analyzed, self.org, chosen=chosen)
        self.assertEqual(analyzed.gst_lines.count(), 2)
        self.assertEqual(
            analyzed.gst_lines.get(debit_or_credit="credit").ledger,
            self.rcm_igst_imports,
        )

    def test_an_input_ledger_is_not_accepted_for_the_liability(self):
        """The same ledger on both sides would cancel the credit out."""
        payload = [{
            "rate": "RCM 18%", "tax_type": "IGST", "amount": "90.00",
            "ledger": str(self.input_igst_18.id),
        }]
        self.assertEqual(rcm_choices_from_payload(payload, self.org), {})

        analyzed = self.expense_bill()
        sync_rcm_lines(
            analyzed, self.org,
            chosen=rcm_choices_from_payload(payload, self.org),
        )
        self.assertEqual(
            analyzed.gst_lines.get(debit_or_credit="credit").ledger,
            self.rcm_igst_18,
        )

    def test_the_slab_picks_the_ledger(self):
        self.assertEqual(rcm_ledger_for(self.org, "IGST", "18%"), self.rcm_igst_18)
        self.assertEqual(rcm_ledger_for(self.org, "IGST", "12%"), self.rcm_igst_12)
        self.assertEqual(rcm_ledger_for(self.org, "IGST"), self.rcm_igst_12)

    # -- the voucher can be verified -----------------------------------

    def test_a_no_gst_payment_voucher_passes_the_balance_check(self):
        """Dr 500 + Dr 90 against Cr 500 + the self-assessed 90."""
        analyzed = self.payment_bill()
        sync_rcm_lines(analyzed, self.org)
        items = [{"item_details": "Service", "amount": "500.00",
                  "debit_or_credit": "debit"}]
        update_analyzed_payment_products(analyzed, items, self.org)

    def test_a_no_gst_expense_voucher_passes_the_balance_check(self):
        analyzed = self.expense_bill()
        sync_rcm_lines(analyzed, self.org)
        items = [{"item_details": "Service", "amount": "500.00",
                  "debit_or_credit": "debit"}]
        update_analyzed_expense_products(analyzed, items, self.org)

    # -- a save that leaves gst_lines out -----------------------------

    def test_a_save_without_gst_lines_still_converges(self):
        """The flag is honoured when present, so the rows must follow it."""
        from apps.module.tally.views.expense_bills import (
            update_analyzed_expense_bill_data,
        )

        analyzed = self.expense_bill(reverse_charge=False)
        update_analyzed_expense_bill_data(
            analyzed, {"is_reverse_charge": True}, self.org,
        )
        self.assertEqual(analyzed.gst_lines.filter(debit_or_credit="credit").count(), 1)

        update_analyzed_expense_bill_data(
            analyzed, {"is_reverse_charge": False}, self.org,
        )
        self.assertEqual(analyzed.gst_lines.filter(debit_or_credit="credit").count(), 0)
        self.assertEqual(analyzed.gst_lines.count(), 1)

    def test_without_reverse_charge_the_same_voucher_does_not_balance(self):
        """Proof the check above is the RCM term, not a loose tolerance."""
        analyzed = self.payment_bill(reverse_charge=False)
        items = [{"item_details": "Service", "amount": "500.00",
                  "debit_or_credit": "debit"}]
        with self.assertRaises(Exception):
            update_analyzed_payment_products(analyzed, items, self.org)
