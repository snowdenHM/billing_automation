"""The cleanup for stock items the old master sync created twice.

What this command deletes is other people's master data, so the tests
care most about what it refuses to touch and about the learned mappings
that hang off the rows being removed.
"""

from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from apps.module.tally.models import (
    ItemDescriptionMapping, Ledger, ParentLedger, PartyLedgerDefault,
    StockItem, SyncSource,
)
from apps.organizations.models import Organization
from apps.users.models import User


class DedupeStockItemsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="dedupe@example.com", password="x",
            first_name="D", last_name="E",
        )
        cls.org = Organization.objects.create(
            name="Dedupe Co", created_by=cls.user, owner=cls.user,
        )
        cls.other_org = Organization.objects.create(
            name="Other Co", created_by=cls.user, owner=cls.user,
        )

    def _pair(self, organization=None, name="Pcs", company="Acme"):
        """The shape the old sync left behind: one quick-added row with no
        id, and the row Tally's acknowledgement created beside it."""
        organization = organization or self.org
        ghost = StockItem.objects.create(
            organization=organization, name=name, company=company,
            unit="PCS", source=SyncSource.BILLMUNSHI, tally_synced=False,
        )
        real = StockItem.objects.create(
            organization=organization, name=name, company=company,
            unit="PCS", master_id="12345", source=SyncSource.TALLY,
        )
        return ghost, real

    def _run(self, *args):
        out = StringIO()
        call_command("dedupe_stock_items", *args, stdout=out)
        return out.getvalue()

    # --- the dry run ---------------------------------------------------

    def test_the_dry_run_reports_without_changing_anything(self):
        ghost, real = self._pair()
        output = self._run("--org", str(self.org.id))

        self.assertEqual(StockItem.objects.filter(organization=self.org).count(), 2)
        self.assertIn("Would merge 1", output)
        self.assertIn("Nothing was changed", output)
        self.assertIn(str(self.org.id), output, "the org was not named")

    def test_applying_keeps_the_row_tally_knows(self):
        ghost, real = self._pair()
        self._run("--org", str(self.org.id), "--apply")

        rows = StockItem.objects.filter(organization=self.org)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.first().id, real.id)

    # --- what it must not destroy ---------------------------------------

    def test_learned_mappings_are_moved_to_the_survivor_not_deleted(self):
        """Both keys cascade. A plain delete would silently throw away what
        the operator's own corrections taught the suggestions engine."""
        ghost, real = self._pair()
        parent = ParentLedger.objects.create(
            organization=self.org, parent="Sundry Creditors",
        )
        vendor = Ledger.objects.create(
            organization=self.org, name="Acme Traders", parent=parent,
        )
        mapping = ItemDescriptionMapping.objects.create(
            organization=self.org, vendor=vendor,
            description_key="pcs", description_sample="Pcs",
            stock_item=ghost,
        )
        default = PartyLedgerDefault.objects.create(
            organization=self.org, party=vendor, stock_item=ghost,
        )

        self._run("--org", str(self.org.id), "--apply")

        mapping.refresh_from_db()
        default.refresh_from_db()
        self.assertEqual(mapping.stock_item_id, real.id)
        self.assertEqual(default.stock_item_id, real.id)

    def test_two_rows_that_both_carry_a_tally_id_are_left_alone(self):
        """They are two real items that share a name. Merging them would be
        worse than the duplicate."""
        StockItem.objects.create(
            organization=self.org, name="Pcs", company="Acme", master_id="A",
        )
        StockItem.objects.create(
            organization=self.org, name="Pcs", company="Acme", master_id="B",
        )
        output = self._run("--org", str(self.org.id), "--apply")

        self.assertEqual(StockItem.objects.filter(organization=self.org).count(), 2)
        self.assertIn("left alone", output)
        self.assertIn("1 group(s) left for a human", output)

    def test_rows_with_no_tally_id_at_all_are_left_alone(self):
        """There is nothing to merge into, and picking one at random would
        be choosing which of the operator's items to delete."""
        StockItem.objects.create(organization=self.org, name="Pcs", company="Acme")
        StockItem.objects.create(organization=self.org, name="Pcs", company="Acme")
        self._run("--org", str(self.org.id), "--apply")
        self.assertEqual(StockItem.objects.filter(organization=self.org).count(), 2)

    def test_the_same_name_in_another_company_is_not_a_duplicate(self):
        StockItem.objects.create(
            organization=self.org, name="Pcs", company="Acme",
            source=SyncSource.BILLMUNSHI,
        )
        StockItem.objects.create(
            organization=self.org, name="Pcs", company="Beta", master_id="9",
        )
        self._run("--org", str(self.org.id), "--apply")
        self.assertEqual(StockItem.objects.filter(organization=self.org).count(), 2)

    def test_another_organisation_is_never_touched(self):
        self._pair(organization=self.other_org)
        self._pair(organization=self.org)

        self._run("--org", str(self.org.id), "--apply")

        self.assertEqual(
            StockItem.objects.filter(organization=self.other_org).count(), 2,
        )

    # --- the multi-tenant guard -----------------------------------------

    def test_applying_to_every_organisation_at_once_is_refused(self):
        """This database holds several clients' books."""
        self._pair()
        with self.assertRaises(CommandError):
            self._run("--apply")
        self.assertEqual(StockItem.objects.filter(organization=self.org).count(), 2)

    def test_all_orgs_lifts_the_refusal_deliberately(self):
        self._pair(organization=self.other_org)
        self._pair(organization=self.org)

        self._run("--apply", "--all-orgs")

        self.assertEqual(StockItem.objects.filter(organization=self.org).count(), 1)
        self.assertEqual(
            StockItem.objects.filter(organization=self.other_org).count(), 1,
        )

    def test_a_dry_run_over_every_organisation_needs_no_flag(self):
        self._pair()
        output = self._run()
        self.assertIn("Would merge", output)
        self.assertEqual(StockItem.objects.filter(organization=self.org).count(), 2)
