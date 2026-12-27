"""Quick create answers a duplicate with the row that already exists.

The dialog selects what it is given. Told only "already exists", it had
nothing to select, and the operator was left to find the row by hand.
"""

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.module.tally.models import Ledger, ParentLedger, StockItem
from apps.organizations.models import Organization, OrgMembership

User = get_user_model()


class TallyQuickCreateTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="quick@tally.test", password="x-test-pass-123",
        )
        cls.org, cls.other_org = (
            Organization.objects.create(name=name, owner=cls.user, created_by=cls.user)
            for name in ("Quick Org", "Other Org")
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )

    def setUp(self):
        self.client.force_authenticate(self.user)

    def create(self, kind, **body):
        url = reverse(f"tally:quick-create-{kind}", args=[self.org.id])
        return self.client.post(url, body, format="json")

    def test_a_new_ledger_is_filed_under_the_chosen_group(self):
        response = self.create("ledger", name="Rent", parent_ledger_name="Sales Accounts")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["parent_name"], "Sales Accounts")

    def test_a_duplicate_ledger_returns_the_existing_one(self):
        parent = ParentLedger.objects.create(organization=self.org, parent="Sales Accounts")
        ledger = Ledger.objects.create(organization=self.org, parent=parent, name="Service Income")

        response = self.create("ledger", name="service income", parent_ledger_name="Sales Accounts")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(str(response.data["existing_ledger"]["id"]), str(ledger.id))
        self.assertEqual(Ledger.objects.filter(organization=self.org).count(), 1)

    def test_a_duplicate_item_returns_the_existing_one(self):
        item = StockItem.objects.create(organization=self.org, name="Cement Bag")

        response = self.create("item", name="CEMENT BAG")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(str(response.data["existing_item"]["id"]), str(item.id))

    def test_another_workspaces_ledger_is_not_a_duplicate(self):
        parent = ParentLedger.objects.create(organization=self.other_org, parent="Sales Accounts")
        Ledger.objects.create(organization=self.other_org, parent=parent, name="Service Income")

        response = self.create("ledger", name="Service Income", parent_ledger_name="Sales Accounts")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
