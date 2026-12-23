"""Stock items arriving twice in the inventory list.

Two rows that read identically in the masters list are not a cosmetic
problem: the operator picks one on a bill, and which one they picked
decides whether the line reaches Tally at all - the BillMunshi-created
copy has no master_id, so Tally has never heard of it.
"""

from django.test import TestCase

from apps.module.tally.models import StockItem, SyncSource
from apps.module.tally.views.master import MasterAPIView
from apps.organizations.models import Organization
from apps.users.models import User


class StockItemDuplicateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="dup@example.com", password="x", first_name="D", last_name="U",
        )
        cls.org = Organization.objects.create(
            name="Dup Co", created_by=cls.user, owner=cls.user,
        )

    def _sync(self, entries):
        return MasterAPIView()._process_stockitem_data(entries, self.org)

    def test_tally_acknowledging_a_quick_added_item_does_not_make_a_second(self):
        """The operator adds an item from a bill, Tally creates it on its
        side and sends it back with a master_id. That is the same item."""
        StockItem.objects.create(
            organization=self.org, name="Pcs", unit="PCS",
            parent="Hsn 34011190", company="Acme",
            source=SyncSource.BILLMUNSHI, tally_synced=False,
        )
        self._sync([{
            "Master_Id": "12345", "Name": "Pcs", "Unit": "PCS",
            "Parent": "Hsn 34011190", "Company": "Acme",
        }])

        rows = StockItem.objects.filter(organization=self.org, name="Pcs")
        self.assertEqual(rows.count(), 1, "the quick-added item was duplicated")
        self.assertEqual(rows.first().master_id, "12345",
                         "the existing row was not stamped with Tally's id")

    def test_an_item_with_no_master_id_is_not_recreated_on_every_sync(self):
        """Without this each re-sync adds another copy, for ever."""
        entry = [{
            "Master_Id": "", "Name": "K G", "Unit": "kg",
            "Parent": "Primary", "Company": "Acme",
        }]
        self._sync(entry)
        self._sync(entry)
        self._sync(entry)

        self.assertEqual(
            StockItem.objects.filter(organization=self.org, name="K G").count(), 1,
        )

    def test_the_same_name_in_a_different_company_stays_its_own_item(self):
        """Two Tally companies may each hold an item of the same name and
        they are not the same item. Merging them would be worse than the
        duplicate this fix removes."""
        StockItem.objects.create(
            organization=self.org, name="Pcs", unit="PCS",
            company="Acme", source=SyncSource.BILLMUNSHI, tally_synced=False,
        )
        self._sync([{
            "Master_Id": "999", "Name": "Pcs", "Unit": "PCS",
            "Company": "Other Co",
        }])
        self.assertEqual(
            StockItem.objects.filter(organization=self.org, name="Pcs").count(), 2,
        )

    def test_an_item_already_carrying_a_master_id_is_never_adopted(self):
        """Adoption is only for a row Tally has not seen. A row that has
        its own id is a different item that happens to share a name."""
        StockItem.objects.create(
            organization=self.org, name="Pcs", unit="PCS", company="Acme",
            master_id="111", source=SyncSource.TALLY,
        )
        self._sync([{
            "Master_Id": "222", "Name": "Pcs", "Unit": "PCS", "Company": "Acme",
        }])
        self.assertEqual(
            StockItem.objects.filter(organization=self.org, name="Pcs").count(), 2,
        )

    def test_an_ordinary_tally_item_still_updates_in_place(self):
        """The path that already worked must keep working."""
        self._sync([{
            "Master_Id": "777", "Name": "Haldi", "Unit": "kg", "Company": "Acme",
        }])
        self._sync([{
            "Master_Id": "777", "Name": "Haldi Powder", "Unit": "kg",
            "Company": "Acme",
        }])
        rows = StockItem.objects.filter(organization=self.org, master_id="777")
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.first().name, "Haldi Powder")

    def test_one_bad_item_does_not_discard_the_rest_of_the_batch(self):
        """The whole batch used to share one transaction. A single item
        that broke the unique constraint rolled back the items before it,
        aborted the items after it, and the response still called them
        created - so masters went missing with nothing to show why."""
        result = self._sync([
            {"Master_Id": "A1", "Name": "Good A", "Unit": "kg", "Company": "Acme"},
            # name is longer than the column holds, so this one fails in
            # the database however the lookups above are written
            {"Master_Id": "B1", "Name": "x" * 300, "Unit": "kg", "Company": "Acme"},
            {"Master_Id": "C1", "Name": "Good C", "Unit": "kg", "Company": "Acme"},
        ])

        self.assertTrue(
            StockItem.objects.filter(organization=self.org, name="Good A").exists(),
            "an item written before the failure was rolled back",
        )
        self.assertTrue(
            StockItem.objects.filter(organization=self.org, name="Good C").exists(),
            "an item after the failure never got its own attempt",
        )
        self.assertEqual(result["failed_count"], 1, "only the bad item should fail")

    def test_an_item_with_no_master_id_updates_instead_of_erroring(self):
        entry = [{
            "Master_Id": "", "Name": "K G", "Unit": "kg",
            "Parent": "Primary", "Company": "Acme",
        }]
        self._sync(entry)
        result = self._sync([{
            "Master_Id": "", "Name": "K G", "Unit": "KGS",
            "Parent": "Primary", "Company": "Acme",
        }])

        rows = StockItem.objects.filter(organization=self.org, name="K G")
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.first().unit, "KGS", "the re-sync did not update it")
        self.assertEqual(result["failed_count"], 0)
