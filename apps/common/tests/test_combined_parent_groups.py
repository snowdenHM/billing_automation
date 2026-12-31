"""One GST group, one Purchase & Expense group, two Journal groups.

Asked for by the client in December 2026: the operator was setting IGST,
CGST and SGST to the same answer three times, and Purchase and Expense
twice. The groups they replace are still read, so an organisation that
has not re-saved its configuration keeps every dropdown it has today —
that fallback is most of what is tested here, because losing it empties
the pickers on every voucher screen.
"""

from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.module.tally.models import Ledger, ParentLedger, TallyConfig
from apps.organizations.models import OrgMembership, Organization
from apps.users.models import User


class CombinedParentGroupTests(APITestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="combined@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Combined Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )

        def group(name):
            parent, _ = ParentLedger.objects.get_or_create(
                organization=cls.org, parent=name,
            )
            return parent

        cls.duties = group("Duties & Taxes")
        cls.purchase = group("Purchase Accounts")
        cls.indirect = group("Indirect Expenses")
        cls.creditors = group("Sundry Creditors")

        cls.igst = Ledger.objects.create(
            organization=cls.org, name="IGST Input 18%", parent=cls.duties,
        )
        cls.purchase_ledger = Ledger.objects.create(
            organization=cls.org, name="Purchase 18%", parent=cls.purchase,
        )
        cls.expense_ledger = Ledger.objects.create(
            organization=cls.org, name="Office Expenses", parent=cls.indirect,
        )
        cls.supplier = Ledger.objects.create(
            organization=cls.org, name="Acme Supplies", parent=cls.creditors,
        )

    def setUp(self):
        self.client.force_authenticate(self.user)
        self.config, _ = TallyConfig.objects.get_or_create(organization=self.org)
        # Start from nothing: the creation signal seeds the standard
        # groups, and this suite is about what each group answers.
        for field in TallyConfig._meta.many_to_many:
            if field.related_model is ParentLedger:
                getattr(self.config, field.name).clear()

    def ledgers(self, parent_type):
        response = self.client.get(
            reverse(
                "tally:tally-config-get-ledgers-by-parent-type",
                args=[self.org.id],
            ),
            {"parent_type": parent_type},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        groups = (response.data.get("grouped_ledgers") or {}).values()
        return sorted(
            ledger["name"] for group in groups for ledger in group["ledgers"]
        )

    # --- the new groups answer on their own -------------------------------
    def test_the_gst_group_scopes_the_tax_pickers(self):
        self.config.gst_parents.set([self.duties])
        self.assertEqual(self.ledgers("gst_parents"), ["IGST Input 18%"])

    def test_the_purchase_and_expense_group_holds_both_sides(self):
        self.config.purchase_expense_parents.set([self.purchase, self.indirect])
        self.assertEqual(
            self.ledgers("purchase_expense_parents"),
            ["Office Expenses", "Purchase 18%"],
        )

    def test_the_journal_groups_are_separate(self):
        self.config.adhoc_parents.set([self.indirect])
        self.config.balance_sheet_parents.set([self.creditors])
        self.assertEqual(self.ledgers("adhoc_parents"), ["Office Expenses"])
        self.assertEqual(self.ledgers("balance_sheet_parents"), ["Acme Supplies"])

    # --- and fall back to what they replaced ------------------------------
    def test_an_unsaved_gst_group_reads_the_three_it_replaced(self):
        """Nobody loses a dropdown by not having opened the new screen."""
        self.config.igst_parents.set([self.duties])
        self.assertEqual(self.ledgers("gst_parents"), ["IGST Input 18%"])

    def test_an_unsaved_purchase_group_reads_the_two_it_replaced(self):
        self.config.chart_of_accounts_parents.set([self.purchase])
        self.config.chart_of_accounts_expense_parents.set([self.indirect])
        self.assertEqual(self.ledgers("purchase_expense_parents"), ["Purchase 18%"])

    def test_an_unsaved_adhoc_group_reads_the_expense_accounts(self):
        self.config.chart_of_accounts_expense_parents.set([self.indirect])
        self.assertEqual(self.ledgers("adhoc_parents"), ["Office Expenses"])

    def test_an_unsaved_balance_sheet_group_reads_the_party_accounts(self):
        self.config.vendor_parents.set([self.creditors])
        self.assertEqual(self.ledgers("balance_sheet_parents"), ["Acme Supplies"])

    def test_a_saved_group_wins_over_the_one_it_replaced(self):
        self.config.chart_of_accounts_parents.set([self.purchase])
        self.config.purchase_expense_parents.set([self.indirect])
        self.assertEqual(self.ledgers("purchase_expense_parents"), ["Office Expenses"])

    # --- the save path ----------------------------------------------------
    def test_the_new_groups_survive_a_save(self):
        response = self.client.post(
            reverse("tally:create-update-tally-config", args=[self.org.id]),
            {
                "gst_parents": [str(self.duties.id)],
                "purchase_expense_parents": [str(self.purchase.id)],
                "adhoc_parents": [str(self.indirect.id)],
                "balance_sheet_parents": [str(self.creditors.id)],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.config.refresh_from_db()
        self.assertEqual(list(self.config.gst_parents.all()), [self.duties])
        self.assertEqual(
            list(self.config.purchase_expense_parents.all()), [self.purchase],
        )
        self.assertEqual(list(self.config.adhoc_parents.all()), [self.indirect])
        self.assertEqual(
            list(self.config.balance_sheet_parents.all()), [self.creditors],
        )


class MigrationFillsTheCombinedGroupsTests(APITestCase):
    """The data migration's own function, run against real rows."""

    def test_the_combined_groups_are_filled_from_the_old_ones(self):
        from importlib import import_module

        from django.apps import apps

        user = User.objects.create_user(
            email="fill@tally.test", password="x-test-pass-123",
        )
        org = Organization.objects.create(
            name="Fill Org", owner=user, created_by=user,
        )
        duties = ParentLedger.objects.create(organization=org, parent="Duties & Taxes")
        purchase = ParentLedger.objects.create(
            organization=org, parent="Purchase Accounts",
        )
        indirect = ParentLedger.objects.create(
            organization=org, parent="Indirect Expenses",
        )
        creditors = ParentLedger.objects.create(
            organization=org, parent="Sundry Creditors",
        )
        config, _ = TallyConfig.objects.get_or_create(organization=org)
        config.gst_parents.clear()
        config.purchase_expense_parents.clear()
        config.adhoc_parents.clear()
        config.balance_sheet_parents.clear()
        config.igst_parents.set([duties])
        config.cgst_parents.set([duties])
        config.chart_of_accounts_parents.set([purchase])
        config.chart_of_accounts_expense_parents.set([indirect])
        config.vendor_parents.set([creditors])

        migration = import_module(
            "apps.module.tally.migrations.0076_fill_combined_parent_groups"
        )
        migration.fill(apps, None)

        config.refresh_from_db()
        self.assertEqual(list(config.gst_parents.all()), [duties])
        self.assertEqual(
            sorted(p.parent for p in config.purchase_expense_parents.all()),
            ["Indirect Expenses", "Purchase Accounts"],
        )
        self.assertEqual(list(config.adhoc_parents.all()), [indirect])
        self.assertEqual(list(config.balance_sheet_parents.all()), [creditors])
