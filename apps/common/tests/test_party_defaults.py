"""A party's default line ledger, and what may and may not teach it.

The client's model is the Dext suppliers screen: each supplier carries a
"Category" (the expense/purchase account its bills post to) and a
"Product/Service". Set it once, or let verifying a bill teach it, and
the next bill arrives with the line ledger already filled.

Their rule for learning is the cautious one, and these tests exist to
hold it: learn only from a bill that gives one answer — a single line,
or several lines that all landed on the same ledger. An ambiguous bill
teaches nothing, because a wrongly auto-filled ledger is worse than an
empty one; nobody re-reads a field that already looks filled.

The precedence tests cover the other half of the feature. Two memories
now answer "which ledger does this line post to", and if they are
consulted in the wrong order they fight: the per-wording
``ItemDescriptionMapping`` is the more specific statement and must win,
with the party default second and the rate-based guess last.
"""

from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_api_key.models import APIKey

from apps.common.services.item_memory import remember_item_choice
from apps.common.services.party_defaults import (
    recall_party_default, remember_party_default, resolve_line_defaults,
)
from apps.module.tally.models import (
    Ledger, ParentLedger, PartyLedgerDefault, StockItem,
)
from apps.organizations.models import (
    Organization, OrganizationAPIKey, OrgMembership,
)

User = get_user_model()


def _line(ledger=None, stock_item=None):
    """A bill's product row, as the learner reads one."""
    return SimpleNamespace(taxes=ledger, stock_item=stock_item)


class PartyDefaultLearningTests(TestCase):
    """What a verified bill is allowed to teach about its party."""

    @classmethod
    def setUpTestData(cls):
        owner = User.objects.create_user(
            email="defaults@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Defaults Org", owner=owner, created_by=owner,
        )
        creditors = ParentLedger.objects.create(
            organization=cls.org, parent="Sundry Creditors",
        )
        purchases = ParentLedger.objects.create(
            organization=cls.org, parent="Purchase Accounts",
        )
        cls.vendor = Ledger.objects.create(
            organization=cls.org, name="RELIABLE SUPPLY", parent=creditors,
        )
        cls.purchase_18 = Ledger.objects.create(
            organization=cls.org, name="Purchase 18%", parent=purchases,
        )
        cls.purchase_5 = Ledger.objects.create(
            organization=cls.org, name="Purchase 5%", parent=purchases,
        )
        cls.item = StockItem.objects.create(
            organization=cls.org, name="FORTUNE SOYA 15LTR",
        )
        cls.other_item = StockItem.objects.create(
            organization=cls.org, name="FORTUNE SOYA 5LTR",
        )

    def test_a_single_line_bill_teaches_both_halves(self):
        remember_party_default(
            organization=self.org, party=self.vendor,
            products=[_line(self.purchase_18, self.item)],
        )
        row = recall_party_default(organization=self.org, party=self.vendor)
        self.assertIsNotNone(row, "a one-line bill taught nothing")
        self.assertEqual(row.ledger, self.purchase_18)
        self.assertEqual(row.stock_item, self.item)
        self.assertEqual(row.source, PartyLedgerDefault.Source.LEARNED)

    def test_lines_that_agree_teach_their_answer(self):
        """Several lines, one ledger — that is still one answer."""
        remember_party_default(
            organization=self.org, party=self.vendor,
            products=[
                _line(self.purchase_18, self.item),
                _line(self.purchase_18, self.item),
                _line(self.purchase_18, self.item),
            ],
        )
        row = recall_party_default(organization=self.org, party=self.vendor)
        self.assertEqual(row.ledger, self.purchase_18)

    def test_lines_that_disagree_teach_nothing(self):
        """A mixed-rate bill has no party-level answer in it."""
        remember_party_default(
            organization=self.org, party=self.vendor,
            products=[
                _line(self.purchase_18, self.item),
                _line(self.purchase_5, self.other_item),
            ],
        )
        self.assertIsNone(
            recall_party_default(organization=self.org, party=self.vendor),
            "an ambiguous bill wrote a default anyway",
        )

    def test_one_half_can_be_ambiguous_without_losing_the_other(self):
        """The ledger and the item are decided independently."""
        remember_party_default(
            organization=self.org, party=self.vendor,
            products=[
                _line(self.purchase_18, self.item),
                _line(self.purchase_18, self.other_item),
            ],
        )
        row = recall_party_default(organization=self.org, party=self.vendor)
        self.assertEqual(row.ledger, self.purchase_18)
        self.assertIsNone(row.stock_item, "the items disagreed but one was stored")

    def test_a_bill_with_no_ledgers_at_all_teaches_nothing(self):
        remember_party_default(
            organization=self.org, party=self.vendor,
            products=[_line(), _line()],
        )
        self.assertIsNone(
            recall_party_default(organization=self.org, party=self.vendor)
        )

    def test_a_manual_default_is_never_overwritten(self):
        """Someone said what this party posts to. A bill does not argue."""
        PartyLedgerDefault.objects.create(
            organization=self.org, party=self.vendor,
            ledger=self.purchase_5, stock_item=self.other_item,
            source=PartyLedgerDefault.Source.MANUAL,
        )
        remember_party_default(
            organization=self.org, party=self.vendor,
            products=[_line(self.purchase_18, self.item)],
        )
        row = recall_party_default(organization=self.org, party=self.vendor)
        self.assertEqual(row.ledger, self.purchase_5, "learning overwrote a manual ledger")
        self.assertEqual(row.stock_item, self.other_item, "learning overwrote a manual item")
        self.assertEqual(row.source, PartyLedgerDefault.Source.MANUAL)

    def test_a_learned_default_follows_the_newest_bill(self):
        """The operator is looking at the bill and we are not."""
        remember_party_default(
            organization=self.org, party=self.vendor,
            products=[_line(self.purchase_5, self.other_item)],
        )
        remember_party_default(
            organization=self.org, party=self.vendor,
            products=[_line(self.purchase_18, self.item)],
        )
        row = recall_party_default(organization=self.org, party=self.vendor)
        self.assertEqual(row.ledger, self.purchase_18)
        self.assertEqual(row.stock_item, self.item)
        self.assertEqual(row.hit_count, 2)

    def test_an_unresolved_half_is_not_erased(self):
        """A later bill that only answers the ledger keeps the old item."""
        remember_party_default(
            organization=self.org, party=self.vendor,
            products=[_line(self.purchase_5, self.item)],
        )
        remember_party_default(
            organization=self.org, party=self.vendor,
            products=[_line(self.purchase_18, None)],
        )
        row = recall_party_default(organization=self.org, party=self.vendor)
        self.assertEqual(row.ledger, self.purchase_18)
        self.assertEqual(row.stock_item, self.item, "a taught item was erased")

    def test_defaults_do_not_leak_across_organizations(self):
        other_owner = User.objects.create_user(
            email="defaults-other@tally.test", password="x-test-pass-123",
        )
        other_org = Organization.objects.create(
            name="Other Defaults Org", owner=other_owner, created_by=other_owner,
        )
        remember_party_default(
            organization=self.org, party=self.vendor,
            products=[_line(self.purchase_18, self.item)],
        )
        self.assertIsNone(
            recall_party_default(organization=other_org, party=self.vendor),
            "another organization could read this one's default",
        )

    def test_learning_never_raises(self):
        """A failure to learn must not fail the verify it rode in on."""
        self.assertIsNone(
            remember_party_default(
                organization=self.org, party=None,
                products=[_line(self.purchase_18)],
            )
        )
        self.assertIsNone(
            remember_party_default(
                organization=self.org, party=self.vendor, products=None,
            )
        )


class LinePrecedenceTests(TestCase):
    """Which of the three answers fills the line, and in what order."""

    @classmethod
    def setUpTestData(cls):
        owner = User.objects.create_user(
            email="precedence@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Precedence Org", owner=owner, created_by=owner,
        )
        creditors = ParentLedger.objects.create(
            organization=cls.org, parent="Sundry Creditors",
        )
        purchases = ParentLedger.objects.create(
            organization=cls.org, parent="Purchase Accounts",
        )
        cls.vendor = Ledger.objects.create(
            organization=cls.org, name="RELIABLE SUPPLY", parent=creditors,
        )
        cls.by_wording = Ledger.objects.create(
            organization=cls.org, name="Purchase 12%", parent=purchases,
        )
        cls.by_party = Ledger.objects.create(
            organization=cls.org, name="Purchase 18%", parent=purchases,
        )
        cls.by_rate = Ledger.objects.create(
            organization=cls.org, name="Purchase 5%", parent=purchases,
        )
        cls.wording_item = StockItem.objects.create(
            organization=cls.org, name="FORTUNE SOYA 15LTR",
        )
        cls.party_item = StockItem.objects.create(
            organization=cls.org, name="FORTUNE SOYA 5LTR",
        )

    def mapping(self, description="Sadabahar Soyabadi 20 Kg"):
        return remember_item_choice(
            organization=self.org, party=self.vendor, description=description,
            stock_item=self.wording_item, ledger=self.by_wording,
        )

    def party_default(self):
        remember_party_default(
            organization=self.org, party=self.vendor,
            products=[_line(self.by_party, self.party_item)],
        )
        return recall_party_default(organization=self.org, party=self.vendor)

    def test_the_wording_beats_the_party(self):
        """The most specific thing anyone said about this line wins."""
        ledger, item_name = resolve_line_defaults(
            mapped=self.mapping(), party_default=self.party_default(),
            rate_based_ledger=self.by_rate,
        )
        self.assertEqual(ledger, self.by_wording)
        self.assertEqual(item_name, self.wording_item.name)

    def test_the_party_beats_the_rate_based_guess(self):
        """No mapping for this wording — the party's answer still beats a heuristic."""
        ledger, item_name = resolve_line_defaults(
            mapped=None, party_default=self.party_default(),
            rate_based_ledger=self.by_rate,
        )
        self.assertEqual(ledger, self.by_party)
        self.assertEqual(item_name, self.party_item.name)

    def test_the_rate_based_guess_survives_when_nothing_is_known(self):
        ledger, item_name = resolve_line_defaults(
            mapped=None, party_default=None, rate_based_ledger=self.by_rate,
        )
        self.assertEqual(ledger, self.by_rate)
        self.assertIsNone(item_name)

    def test_a_half_empty_mapping_falls_through_for_that_half_only(self):
        """A mapping that knows the item but not the ledger.

        Its item must still win, and the ledger must fall to the party
        default rather than the mapping's empty one.
        """
        mapped = remember_item_choice(
            organization=self.org, party=self.vendor,
            description="Loose Poha 20kg", stock_item=self.wording_item,
        )
        ledger, item_name = resolve_line_defaults(
            mapped=mapped, party_default=self.party_default(),
            rate_based_ledger=self.by_rate,
        )
        self.assertEqual(ledger, self.by_party)
        self.assertEqual(item_name, self.wording_item.name)


class PartyDefaultApiTests(APITestCase):
    """The two endpoints the suppliers screen talks to."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="defaults-api@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Defaults API Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        key_obj, cls.key = APIKey.objects.create_key(name="defaults key")
        OrganizationAPIKey.objects.create(
            api_key=key_obj, organization=cls.org,
            name="defaults", created_by=cls.user,
        )

        creditors = ParentLedger.objects.create(
            organization=cls.org, parent="Sundry Creditors",
        )
        purchases = ParentLedger.objects.create(
            organization=cls.org, parent="Purchase Accounts",
        )
        cls.vendor = Ledger.objects.create(
            organization=cls.org, name="RELIABLE SUPPLY", parent=creditors,
        )
        cls.purchase = Ledger.objects.create(
            organization=cls.org, name="Purchase 18%", parent=purchases,
        )
        cls.item = StockItem.objects.create(
            organization=cls.org, name="FORTUNE SOYA 15LTR",
        )

        other_user = User.objects.create_user(
            email="defaults-api-other@tally.test", password="x-test-pass-123",
        )
        cls.other_org = Organization.objects.create(
            name="Defaults API Other", owner=other_user, created_by=other_user,
        )
        other_parent = ParentLedger.objects.create(
            organization=cls.other_org, parent="Sundry Creditors",
        )
        cls.other_ledger = Ledger.objects.create(
            organization=cls.other_org, name="OTHER SUPPLY", parent=other_parent,
        )

    def setUp(self):
        # The connector's key, which is what the list is for. Writing a
        # default is the operator's own call, so those tests sign in.
        self.client.credentials(HTTP_AUTHORIZATION=f"Api-Key {self.key}")

    def as_user(self):
        self.client.credentials()
        self.client.force_authenticate(user=self.user)

    def default_url(self, party):
        return reverse("tally:ledger-party-default", args=[self.org.id, party.id])

    def ledgers(self, **params):
        url = reverse("tally:ledger-list", args=[self.org.id])
        return self.client.get(url, params)

    def find_row(self, response, ledger):
        for group in response.data["grouped_ledgers"].values():
            for row in group["ledgers"]:
                if row["id"] == str(ledger.id):
                    return row
        self.fail("ledger missing from the list response")

    def test_setting_a_default_by_hand_is_manual(self):
        self.as_user()
        response = self.client.put(
            self.default_url(self.vendor),
            {"ledger_id": str(self.purchase.id),
             "stock_item_id": str(self.item.id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["default_ledger_id"], str(self.purchase.id))
        self.assertEqual(response.data["default_ledger_name"], self.purchase.name)
        self.assertEqual(response.data["default_item_name"], self.item.name)
        self.assertEqual(response.data["default_source"], "manual")

    def test_clearing_both_halves_deletes_the_row(self):
        self.as_user()
        PartyLedgerDefault.objects.create(
            organization=self.org, party=self.vendor, ledger=self.purchase,
            source=PartyLedgerDefault.Source.MANUAL,
        )
        response = self.client.put(
            self.default_url(self.vendor),
            {"ledger_id": None, "stock_item_id": None}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["default_ledger_id"])
        self.assertIsNone(response.data["default_source"])
        self.assertFalse(
            PartyLedgerDefault.objects.filter(
                organization=self.org, party=self.vendor,
            ).exists()
        )

    def test_an_omitted_key_leaves_that_half_alone(self):
        self.as_user()
        self.client.put(
            self.default_url(self.vendor),
            {"ledger_id": str(self.purchase.id),
             "stock_item_id": str(self.item.id)}, format="json",
        )
        response = self.client.put(
            self.default_url(self.vendor), {"ledger_id": None}, format="json",
        )
        self.assertIsNone(response.data["default_ledger_id"])
        self.assertEqual(response.data["default_item_id"], str(self.item.id))

    def test_a_party_from_another_organization_is_not_found(self):
        self.as_user()
        response = self.client.put(
            self.default_url(self.other_ledger),
            {"ledger_id": str(self.purchase.id)}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_a_ledger_from_another_organization_is_rejected(self):
        self.as_user()
        response = self.client.put(
            self.default_url(self.vendor),
            {"ledger_id": str(self.other_ledger.id)}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_connector_key_cannot_write_a_default(self):
        """The key reads the chart of accounts; it does not get to recode bills."""
        response = self.client.put(
            self.default_url(self.vendor),
            {"ledger_id": str(self.purchase.id)}, format="json",
        )
        self.assertIn(
            response.status_code,
            (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
        )
        self.assertFalse(PartyLedgerDefault.objects.exists())

    def test_the_list_carries_defaults_only_when_asked(self):
        PartyLedgerDefault.objects.create(
            organization=self.org, party=self.vendor, ledger=self.purchase,
            stock_item=self.item, source=PartyLedgerDefault.Source.LEARNED,
        )
        plain = self.find_row(self.ledgers(), self.vendor)
        self.assertNotIn(
            "default_ledger_id", plain,
            "the connector's unflagged list grew a column it never shows",
        )

        with_defaults = self.find_row(
            self.ledgers(with_usage="1", with_defaults="1"), self.vendor,
        )
        self.assertEqual(with_defaults["default_ledger_id"], str(self.purchase.id))
        self.assertEqual(with_defaults["default_item_name"], self.item.name)
        self.assertEqual(with_defaults["default_source"], "learned")
        self.assertIn("voucher_count", with_defaults, "with_usage stopped working")

    def test_a_ledger_without_a_default_reports_nulls(self):
        row = self.find_row(self.ledgers(with_defaults="1"), self.purchase)
        self.assertEqual(
            {k: v for k, v in row.items() if k.startswith("default_")},
            {
                "default_ledger_id": None, "default_ledger_name": None,
                "default_item_id": None, "default_item_name": None,
                "default_source": None,
            },
        )

    def test_a_junk_id_is_a_bad_request(self):
        self.as_user()
        response = self.client.put(
            self.default_url(self.vendor),
            {"ledger_id": "not-a-uuid"}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
