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
never read.

The group scan behind it asks for the ledger's name as well now. The
group alone said nothing: a stock config is seeded with "Indirect
Expenses" in that slot, so every organisation looked like it had mapped
a group without opening the setup page, and the scan handed back
whatever sat first there — Office Rent again, by another route.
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

    def test_the_sales_side_does_not_read_the_purchase_mapping(self):
        """The purchase slot is a mapping made for the other side.

        This test used to assert the opposite, on the reasoning that one
        mapping configured beat the alphabetical guess. The guess is
        gone - the scan asks for the ledger's name now - so the reasoning
        went with it, and the setup page's two columns are what is left:
        a ledger the operator put in the Purchase column is their answer
        for purchases.

        Mapped here to a ledger that is not a round-off ledger at all, so
        that borrowing it would be visible. The sales lookup has to find
        the round-off ledger by name instead.
        """
        self._map(round_off_ledger=self.office_rent)
        self.assertEqual(
            _pick_round_off_ledger(self.org), self.office_rent,
            "a purchase voucher must still take the purchase mapping",
        )
        self.assertEqual(
            _pick_round_off_ledger(self.org, slot="round_off_ledger_sales"),
            self.round_off,
            "a sales voucher took the ledger mapped in the Purchase column",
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
    def test_the_group_scan_finds_the_round_off_ledger_not_the_first_one(self):
        """With no explicit mapping, the group scan is all that is left.

        It used to return Office Rent, the first name under the group.
        It now asks for a ledger whose name is about rounding, so the
        unconfigured organisation gets the right one or nothing.
        """
        self.assertEqual(_pick_round_off_ledger(self.org), self.round_off)

    def test_no_organization_is_still_none(self):
        self.assertIsNone(_pick_round_off_ledger(None))
