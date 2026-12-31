"""An adjustment ledger mapped for purchases must not reach a sale.

The setup page offers two columns for each of cess, discount, freight,
round off and TDS — "Purchase ledger" and "Sales ledger" — and its own
comment gives the reason: a discount a supplier gives us is income, a
discount we give a customer is an expense, so one slot can only ever be
right for one side of the books.

The two resolvers contradicted that. ``_pick_adjustment_ledger`` read
``{kind}_ledger_sales`` and then fell through to ``{kind}_ledger``, and
``_pick_round_off_ledger`` did the same, so an organisation that filled
only the Purchase column had the supplier-side ledger stamped on every
sales voucher and receipt. Blank is the correct answer there: it is
visible on the voucher and the operator fixes it, where a wrong ledger
posts to Tally quietly.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.module.tally.models import (
    Ledger, ParentLedger, TallyConfig,
    _pick_adjustment_ledger, _pick_round_off_ledger,
)
from apps.organizations.models import Organization

User = get_user_model()

KINDS = ("cess", "discount", "freight", "tds")


class AdjustmentLedgerSideTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="sides@adjust.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Sides Org", owner=cls.user, created_by=cls.user,
        )
        cls.group = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        cls.purchase_side = Ledger.objects.create(
            organization=cls.org, name="Purchase Side Ledger", parent=cls.group,
        )
        cls.sales_side = Ledger.objects.create(
            organization=cls.org, name="Sales Side Ledger", parent=cls.group,
        )

    def config(self):
        config, _ = TallyConfig.objects.get_or_create(organization=self.org)
        return config

    def test_a_purchase_only_mapping_leaves_a_sale_blank(self):
        config = self.config()
        for kind in KINDS:
            setattr(config, f"{kind}_ledger", self.purchase_side)
            setattr(config, f"{kind}_ledger_sales", None)
        config.save()

        for kind in KINDS:
            with self.subTest(kind=kind):
                self.assertEqual(
                    _pick_adjustment_ledger(self.org, kind, sales_side=False),
                    self.purchase_side,
                )
                self.assertIsNone(
                    _pick_adjustment_ledger(self.org, kind, sales_side=True),
                    f"a sales voucher took the purchase {kind} ledger; the "
                    f"two columns exist so that it cannot",
                )

    def test_each_side_takes_its_own(self):
        config = self.config()
        for kind in KINDS:
            setattr(config, f"{kind}_ledger", self.purchase_side)
            setattr(config, f"{kind}_ledger_sales", self.sales_side)
        config.save()

        for kind in KINDS:
            with self.subTest(kind=kind):
                self.assertEqual(
                    _pick_adjustment_ledger(self.org, kind, sales_side=False),
                    self.purchase_side,
                )
                self.assertEqual(
                    _pick_adjustment_ledger(self.org, kind, sales_side=True),
                    self.sales_side,
                )

    def test_round_off_does_not_borrow_the_purchase_slot_either(self):
        """Round off has its own resolver, with a group scan behind it.

        The group scan is a real fallback and stays; what must not happen
        is the sales slot quietly reading the purchase ledger, which is a
        mapping the operator made for the other side of the books.
        """
        config = self.config()
        config.round_off_ledger = self.purchase_side
        config.round_off_ledger_sales = None
        config.save()

        self.assertEqual(
            _pick_round_off_ledger(self.org), self.purchase_side,
        )
        self.assertIsNone(
            _pick_round_off_ledger(self.org, slot="round_off_ledger_sales"),
            "a sales voucher took a ledger the operator mapped for "
            "purchases, or whatever sat first in the seeded group",
        )

    def test_the_round_off_group_scan_still_works_on_a_sale(self):
        config = self.config()
        config.round_off_ledger = None
        config.round_off_ledger_sales = None
        config.save()
        round_off = Ledger.objects.create(
            organization=self.org, name="Round Off", parent=self.group,
        )
        config.round_off_parents.add(self.group)

        self.assertEqual(
            _pick_round_off_ledger(self.org, slot="round_off_ledger_sales"),
            round_off,
            "removing the cross-side borrow must not take the group scan "
            "with it",
        )
