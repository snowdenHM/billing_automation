"""The Round Off ledger mapped in TallyConfig is the one a bill gets.

Reported by a client on 2026-12-18, against a bill whose Round Off row
carried a ledger they had to change by hand: "Mapping already saved for
round off but system didn't pick that".

``_pick_round_off_ledger`` only ever read the parent GROUP
(``TallyConfig.round_off_parents``) and took the first ledger under it in
alphabetical order. On a chart whose Indirect Expenses open with "Office
Rent", every voucher was stamped with Office Rent, while the ledger the
operator had mapped under Additional Adjustments — saved by the setup
page, displayed by the setup page — was read by nothing.

Same shape as the GST rate→ledger table that was written by the UI and
never read. The group scan stays as the fallback for an organisation
that mapped a group and no ledger.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.module.tally.models import (
    Ledger,
    ParentLedger,
    TallyConfig,
    TallyVendorAnalyzedBill,
    TallyVendorAnalyzedProduct,
    _pick_round_off_ledger,
)
from apps.organizations.models import Organization

User = get_user_model()


class RoundOffLedgerMappingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        owner = User.objects.create_user(
            email="roundoffmap@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Round Off Mapping Org", owner=owner, created_by=owner,
        )
        cls.indirect = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        # Alphabetically first under the group — what the old code took.
        cls.office_rent = Ledger.objects.create(
            organization=cls.org, name="Office Rent", parent=cls.indirect,
        )
        cls.round_off = Ledger.objects.create(
            organization=cls.org, name="Rounding Difference",
            parent=cls.indirect,
        )
        cls.round_off_sales = Ledger.objects.create(
            organization=cls.org, name="Rounding Difference (Sales)",
            parent=cls.indirect,
        )
        cls.config = TallyConfig.objects.create(organization=cls.org)
        cls.config.round_off_parents.set([cls.indirect])

    def _map(self, **kwargs):
        for field, value in kwargs.items():
            setattr(self.config, field, value)
        self.config.save()

    def tearDown(self):
        self._map(round_off_ledger=None, round_off_ledger_sales=None)

    # -- the bug -------------------------------------------------------
    def test_the_mapped_ledger_beats_the_group_scan(self):
        self._map(round_off_ledger=self.round_off)
        self.assertEqual(_pick_round_off_ledger(self.org), self.round_off)

    def test_a_bill_is_stamped_with_the_mapped_ledger(self):
        """End to end: what compute_round_off writes onto a vendor bill."""
        self._map(round_off_ledger=self.round_off)
        bill = TallyVendorAnalyzedBill.objects.create(
            organization=self.org, total=Decimal("1000.00"),
        )
        TallyVendorAnalyzedProduct.objects.create(
            organization=self.org, vendor_bill_analyzed=bill,
            amount=Decimal("999.60"),
        )
        bill.compute_round_off()
        bill.refresh_from_db()
        self.assertEqual(bill.round_off, Decimal("0.40"))
        self.assertEqual(bill.round_off_taxes, self.round_off)

    def test_the_sales_slot_is_read_on_the_sales_side(self):
        self._map(
            round_off_ledger=self.round_off,
            round_off_ledger_sales=self.round_off_sales,
        )
        self.assertEqual(
            _pick_round_off_ledger(self.org, slot="round_off_ledger_sales"),
            self.round_off_sales,
        )

    def test_the_sales_side_falls_back_to_the_purchase_mapping(self):
        """One mapping configured is better than the alphabetical guess."""
        self._map(round_off_ledger=self.round_off)
        self.assertEqual(
            _pick_round_off_ledger(self.org, slot="round_off_ledger_sales"),
            self.round_off,
        )

    def test_the_paisa_an_equal_split_leaves_over_is_rounded_off(self):
        """Correction 6b's residual is absorbed, so the voucher still ties.

        CGST and SGST are equal halves, and a tax of an odd number of
        paise has no equal halves: 19.85 becomes 9.93 + 9.93 = 19.86.
        The frontend posts that pair; this is the other half of the
        bargain — the extra paisa has to leave through Round Off or the
        voucher no longer adds up to the printed total.
        """
        self._map(round_off_ledger=self.round_off)
        bill = TallyVendorAnalyzedBill.objects.create(
            organization=self.org,
            total=Decimal("416.90"),
            cgst=Decimal("9.93"),
            sgst=Decimal("9.93"),
        )
        TallyVendorAnalyzedProduct.objects.create(
            organization=self.org, vendor_bill_analyzed=bill,
            amount=Decimal("397.05"),
        )
        bill.compute_round_off()
        bill.refresh_from_db()
        self.assertEqual(bill.round_off, Decimal("-0.01"))
        self.assertEqual(
            Decimal("397.05") + bill.cgst + bill.sgst + bill.round_off,
            bill.total,
        )

    # -- what must keep working ----------------------------------------
    def test_the_group_scan_still_runs_with_no_mapping(self):
        self.assertEqual(_pick_round_off_ledger(self.org), self.office_rent)

    def test_no_organization_is_still_none(self):
        self.assertIsNone(_pick_round_off_ledger(None))
