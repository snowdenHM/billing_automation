"""Every parent-ledger group on TallyConfig must survive a save.

The config endpoint used to carry its own hand-written list of which
parent groups it would write. Four fields added for the sales and
receipt vouchers — ``customer_parents``, ``sales_coa_parents``,
``receipt_parents`` and ``rcm_parents`` — were never added to it, so a
save answered ``200 {"success": true, "message": "...updated
successfully"}`` and wrote nothing at all.

Nothing downstream could tell the difference between "the operator has
not configured this yet" and "the operator configured it four times and
we threw it away". The setup page showed a success toast, re-read the
config, and drew the same empty groups. The ledger dropdowns the sales
and receipt pages depend on answered ``"No customer_parents configured
in TallyConfig"``, so the customer picker, the sales-ledger picker and
the bank/cash picker were all empty — and a customer created from the
"Add New Customer" dialog was saved correctly but never appeared in the
list it was created for.

The test is written against the model rather than against a list of
names, so a group added later is covered the day it is added.
"""

import uuid

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.module.tally.models import ParentLedger, TallyConfig
from apps.module.tally.views.config import parent_group_fields
from apps.organizations.models import Organization, OrgMembership

User = get_user_model()


def parent_group_fields():
    """The names of every ParentLedger many-to-many on TallyConfig."""
    return [
        field.name
        for field in TallyConfig._meta.many_to_many
        if field.related_model is ParentLedger
    ]


class TallyConfigParentSaveTests(APITestCase):
    """A saved parent group is a parent group that comes back."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="config@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Config Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        # One parent ledger per group, so each save has something of its
        # own to point at and a leak between groups would show up.
        cls.parents = {
            name: ParentLedger.objects.create(
                organization=cls.org, parent=f"Group For {name}",
            )
            for name in parent_group_fields()
        }

    def setUp(self):
        self.client.force_authenticate(self.user)

    def url(self):
        return reverse("tally:create-update-tally-config", args=[self.org.id])

    def test_every_parent_group_is_saved(self):
        """Post every group at once; each one must read back."""
        payload = {
            name: [str(parent.id)] for name, parent in self.parents.items()
        }

        response = self.client.post(self.url(), payload, format="json")
        self.assertIn(
            response.status_code,
            (status.HTTP_200_OK, status.HTTP_201_CREATED),
            response.data,
        )

        config = TallyConfig.objects.get(organization=self.org)
        for name, parent in self.parents.items():
            saved = list(getattr(config, name).values_list("id", flat=True))
            self.assertEqual(
                saved, [parent.id],
                f"{name} was accepted by the endpoint but not written. The "
                f"endpoint must take its field list from the model, not "
                f"from a list maintained by hand.",
            )

    def test_the_sales_side_groups_are_covered(self):
        """The four that were missing, named, so the regression is legible."""
        for name in (
            "customer_parents",
            "sales_coa_parents",
            "receipt_parents",
            "rcm_parents",
        ):
            self.assertIn(
                name, parent_group_fields(),
                f"{name} is no longer a ParentLedger group on TallyConfig — "
                f"if it was renamed, rename it here too.",
            )

    def test_a_group_can_be_cleared(self):
        """An empty list means "none", not "leave what was there"."""
        self.client.post(
            self.url(),
            {"customer_parents": [str(self.parents["customer_parents"].id)]},
            format="json",
        )
        config = TallyConfig.objects.get(organization=self.org)
        self.assertEqual(config.customer_parents.count(), 1)

        self.client.post(self.url(), {"customer_parents": []}, format="json")
        config.refresh_from_db()
        self.assertEqual(config.customer_parents.count(), 0)

    def test_a_group_left_out_is_left_alone(self):
        """A partial save must not wipe the groups it says nothing about.

        The setup page saves one section at a time, so a payload carrying
        only the vendor group must leave the customer group standing.
        """
        self.client.post(
            self.url(),
            {
                "customer_parents": [str(self.parents["customer_parents"].id)],
                "vendor_parents": [str(self.parents["vendor_parents"].id)],
            },
            format="json",
        )

        self.client.post(
            self.url(),
            {"vendor_parents": [str(self.parents["vendor_parents"].id)]},
            format="json",
        )

        config = TallyConfig.objects.get(organization=self.org)
        self.assertEqual(
            config.customer_parents.count(), 1,
            "A save that did not mention customer_parents cleared it.",
        )

    def test_a_parent_from_another_organisation_is_refused(self):
        """Ids are filtered by organisation, not taken on trust."""
        other_owner = User.objects.create_user(
            email="other@tally.test", password="x-test-pass-123",
        )
        other_org = Organization.objects.create(
            name="Other", owner=other_owner, created_by=other_owner,
        )
        stranger = ParentLedger.objects.create(
            organization=other_org, parent="Someone Else's Debtors",
        )

        self.client.post(
            self.url(), {"customer_parents": [str(stranger.id)]}, format="json",
        )

        config = TallyConfig.objects.get(organization=self.org)
        self.assertEqual(
            config.customer_parents.count(), 0,
            "A ParentLedger belonging to another organisation was saved.",
        )

    def test_an_unknown_id_does_not_break_the_save(self):
        """A stale id in the payload is dropped, not raised."""
        response = self.client.post(
            self.url(),
            {
                "customer_parents": [
                    str(self.parents["customer_parents"].id),
                    str(uuid.uuid4()),
                ],
            },
            format="json",
        )
        self.assertIn(
            response.status_code,
            (status.HTTP_200_OK, status.HTTP_201_CREATED),
            response.data,
        )
        config = TallyConfig.objects.get(organization=self.org)
        self.assertEqual(config.customer_parents.count(), 1)


class ParentTypeLedgerLookupTests(APITestCase):
    """Every group the config writes must also be readable by name.

    Two endpoints answer ``?parent_type=<group>``: the one under
    ``configs/`` that the setup page uses, and the one under
    ``parent-ledgers/``. The second carried a hand-written list of
    acceptable groups that had fallen eight groups behind the model, so
    the sales, receipt, RCM and adjustment groups came back
    ``400 Invalid parent_type`` from it.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="lookup@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Lookup Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        TallyConfig.objects.get_or_create(organization=cls.org)

    def setUp(self):
        self.client.force_authenticate(self.user)

    def test_both_endpoints_accept_every_group(self):
        for route in (
            "tally:tally-config-get-ledgers-by-parent-type",
            "tally:parent-ledger-get-ledgers-by-parent-type",
        ):
            url = reverse(route, args=[self.org.id])
            for name in parent_group_fields():
                response = self.client.get(url, {"parent_type": name})
                self.assertNotEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST,
                    f"{route} rejected {name} as an invalid parent_type. The "
                    f"accepted list must come from the model.",
                )


class AdjustmentLedgerPlacementTests(APITestCase):
    """A configured adjustment group must actually be used.

    ``discount_parents``, ``cess_parents`` and ``freight_parents``
    arrived in migration 0038. The config endpoint saved them, the setup
    page showed them, the signals seeded them — and nothing read them.
    ``find_or_create_tally_tax_ledger`` still sent every adjustment to
    ``chart_of_accounts_parents``, so an operator who set "Discount
    ledgers -> Indirect Expenses" watched a quick-created discount
    ledger land under Purchase Accounts anyway.

    The chart-of-accounts group stays as the fallback, so an
    organisation that never configured these keeps today's placement.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="adjust@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Adjust Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        cls.purchase = ParentLedger.objects.create(
            organization=cls.org, parent="Purchase Accounts",
        )
        cls.indirect = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )

    def config(self, **groups):
        cfg, _ = TallyConfig.objects.get_or_create(organization=self.org)
        for name, parent in groups.items():
            getattr(cfg, name).set([parent] if parent else [])
        return cfg

    def place(self, name, tax_type):
        from apps.module.tally.views.helpers import find_or_create_tally_tax_ledger

        ledger = find_or_create_tally_tax_ledger(name, tax_type, self.org)
        return ledger.parent.parent if ledger and ledger.parent else None

    def test_a_configured_adjustment_group_is_honoured(self):
        self.config(
            chart_of_accounts_parents=self.purchase,
            discount_parents=self.indirect,
            cess_parents=self.indirect,
            freight_parents=self.indirect,
        )
        for tax_type in ("DISCOUNT", "CESS", "FREIGHT"):
            self.assertEqual(
                self.place(f"PROBE {tax_type}", tax_type), "Indirect Expenses",
                f"{tax_type} ignored its configured group",
            )

    def test_an_unconfigured_group_keeps_the_old_placement(self):
        """Nobody who never set these should see their books move."""
        self.config(
            chart_of_accounts_parents=self.purchase,
            discount_parents=None,
            cess_parents=None,
            freight_parents=None,
        )
        for tax_type in ("DISCOUNT", "CESS", "FREIGHT"):
            self.assertEqual(
                self.place(f"FALLBACK {tax_type}", tax_type), "Purchase Accounts",
                f"{tax_type} moved for an organisation that configured nothing",
            )

    def test_the_other_types_are_unaffected(self):
        self.config(
            chart_of_accounts_parents=self.purchase,
            discount_parents=self.indirect,
        )
        self.assertEqual(self.place("PROBE COA", "COA"), "Purchase Accounts")


class TallyConfigCreateTests(APITestCase):
    """The REST create endpoint, which never set the organisation.

    ``organization`` is not a serializer field, so ``POST
    .../configs/`` reached the database with a null column and answered
    500. Nothing in the frontend calls it — it saves through
    ``config/save/`` — but an API-key client can, and did.

    One config per organisation is what the rest of the code assumes:
    every reader does ``filter(organization=...).first()``. A second row
    would be written, answered 201, and then silently ignored by
    everything, which is worse than the 500 it replaced.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="config-create@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Create Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        cls.parent = ParentLedger.objects.create(
            organization=cls.org, parent="Duties & Taxes",
        )

    def setUp(self):
        self.client.force_authenticate(self.user)

    def url(self):
        return reverse("tally:tally-config-list", args=[self.org.id])

    def test_create_sets_the_organisation_from_the_url(self):
        response = self.client.post(
            self.url(), {"tds_parents": [str(self.parent.id)]}, format="json",
        )
        self.assertEqual(
            response.status_code, status.HTTP_201_CREATED, response.data,
        )
        config = TallyConfig.objects.get(organization=self.org)
        self.assertEqual(
            list(config.tds_parents.values_list("id", flat=True)),
            [self.parent.id],
        )

    def test_a_second_config_is_refused(self):
        TallyConfig.objects.create(organization=self.org)
        response = self.client.post(self.url(), {}, format="json")
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data,
        )
        self.assertEqual(
            TallyConfig.objects.filter(organization=self.org).count(), 1,
            "a duplicate config was written; every reader takes .first(), "
            "so one of them would be ignored at random",
        )
