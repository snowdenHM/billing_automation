"""Vendors' and customers' bank details: who may see them, and how much."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase
from rest_framework_api_key.models import APIKey

from apps.module.tally.models import (
    Ledger, ParentLedger, PartyDetail, PartyDetailAccess,
)
from apps.organizations.models import (
    Organization, OrganizationAPIKey, OrgMembership,
)
from apps.support.impersonation import ImpersonationToken
from apps.support.models import (
    SupportAccessGrant, SupportAccessSession, SupportAgent, SupportTicket,
)

User = get_user_model()

DETAILS = {
    "bank_name": "HDFC Bank",
    "account_number": "50100123456789",
    "ifsc": "HDFC0001234",
    "phone": "+91 98765 43210",
    "email": "accounts@reliable.test",
    "address": "12 MG Road, Pune",
}


class PartyDetailTests(APITestCase):

    @classmethod
    def setUpTestData(cls):
        cls.admin = cls._user("admin")
        cls.org = Organization.objects.create(
            name="Details Org", owner=cls.admin, created_by=cls.admin,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.admin, role=OrgMembership.ADMIN,
        )
        creditors = ParentLedger.objects.create(
            organization=cls.org, parent="Sundry Creditors",
        )
        cls.vendor = Ledger.objects.create(
            organization=cls.org, name="RELIABLE SUPPLY", parent=creditors,
        )
        cls.cash = Ledger.objects.create(
            organization=cls.org, name="Cash",
            parent=ParentLedger.objects.create(
                organization=cls.org, parent="Cash-in-Hand",
            ),
        )

    @staticmethod
    def _user(name, **extra):
        return User.objects.create_user(
            email=f"{name}@details.test", password="x-test-pass-123", **extra,
        )

    def setUp(self):
        self.client.force_authenticate(self.admin)
        self.list_url = f"/api/v1/tally/org/{self.org.id}/party-details/"
        self.url = self._url(self.vendor)

    def _url(self, ledger):
        return f"/api/v1/tally/org/{self.org.id}/ledgers/{ledger.id}/party-details/"

    def _save(self, **changes):
        return self.client.put(self.url, {**DETAILS, **changes}, format="json")

    def _assert_closed(self, client):
        for method, url in (
            ("get", self.list_url), ("get", self.url), ("put", self.url),
        ):
            with self.subTest(method=method, url=url):
                response = getattr(client, method)(url, DETAILS, format="json") \
                    if method == "put" else client.get(url)
                self.assertIn(response.status_code, (401, 403))
                self.assertNotIn("6789", response.content.decode())

    # -- what an admin gets -------------------------------------------------

    def test_an_admin_saves_and_reads_back_the_full_details(self):
        self.assertEqual(self._save().status_code, 200)
        response = self.client.get(self.url)
        self.assertEqual(response.data, DETAILS)
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_the_list_and_the_save_answer_are_masked(self):
        saved = self._save().content.decode()
        listed = self.client.get(self.list_url)
        for body in (saved, listed.content.decode()):
            for value in DETAILS.values():
                self.assertNotIn(value, body)
        row = listed.data["details"][str(self.vendor.id)]
        self.assertEqual(row["account_number"], "••••6789")
        self.assertEqual(row["ifsc"], "HDFC••••")

    def test_the_chart_of_accounts_does_not_carry_them(self):
        self._save()
        response = self.client.get(
            f"/api/v1/tally/org/{self.org.id}/ledgers/?with_usage=1&with_defaults=1",
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("6789", response.content.decode())

    def test_fields_left_out_are_kept_and_blanks_clear(self):
        self._save()
        self.client.put(self.url, {"phone": ""}, format="json")
        self.assertEqual(self.client.get(self.url).data, {**DETAILS, "phone": ""})

    def test_clearing_everything_removes_the_row(self):
        self._save()
        response = self.client.put(self.url, dict.fromkeys(DETAILS, ""), format="json")
        self.assertIsNone(response.data["detail"])
        self.assertFalse(PartyDetail.objects.exists())

    def test_bad_values_are_refused_by_field(self):
        response = self._save(ifsc="HDFC1234", account_number="12AB", phone="abc", email="x")
        self.assertEqual(response.status_code, 400)
        body = response.content.decode()
        for field in ("ifsc", "account_number", "phone", "email"):
            self.assertIn(field, body)
        self.assertFalse(PartyDetail.objects.exists())

    def test_only_vendors_and_customers_hold_details(self):
        response = self.client.put(self._url(self.cash), DETAILS, format="json")
        self.assertEqual(response.status_code, 400)

    # -- everybody else -----------------------------------------------------

    def test_other_roles_are_refused(self):
        self._save()
        for role in (OrgMembership.MANAGER, OrgMembership.ACCOUNTANT,
                     OrgMembership.CONSULTANT):
            user = self._user(role.lower())
            OrgMembership.objects.create(organization=self.org, user=user, role=role)
            self.client.force_authenticate(user)
            self._assert_closed(self.client)

    def test_staff_and_superusers_are_refused(self):
        self._save()
        self.client.force_authenticate(
            self._user("root", is_staff=True, is_superuser=True),
        )
        self._assert_closed(self.client)

    def test_another_organizations_admin_is_refused(self):
        self._save()
        other = self._user("other")
        org = Organization.objects.create(name="Other", owner=other, created_by=other)
        OrgMembership.objects.create(
            organization=org, user=other, role=OrgMembership.ADMIN,
        )
        self.client.force_authenticate(other)
        self._assert_closed(self.client)
        # Nor can they reach the vendor through their own organization.
        response = self.client.get(
            f"/api/v1/tally/org/{org.id}/ledgers/{self.vendor.id}/party-details/",
        )
        self.assertEqual(response.status_code, 404)

    def test_the_connectors_api_key_is_refused(self):
        self._save()
        key_obj, key = APIKey.objects.create_key(name="connector")
        OrganizationAPIKey.objects.create(
            api_key=key_obj, organization=self.org, name="c", created_by=self.admin,
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Api-Key {key}")
        self._assert_closed(client)

    def test_a_support_session_is_refused(self):
        self._save()
        agent = self._user("agent", is_staff=True)
        SupportAgent.objects.create(user=agent, display_name="Asha")
        ticket = SupportTicket.objects.create(
            organization=self.org, user=self.admin, subject="s", message="m",
        )
        grant = SupportAccessGrant.objects.create(
            ticket=ticket, organization=self.org, created_by=self.admin,
            code_label="x", token_hash="y", scope=SupportAccessGrant.SCOPE_FULL,
            expires_at=timezone.now() + timedelta(minutes=30),
        )
        session = SupportAccessSession.objects.create(grant=grant, agent=agent)
        token = ImpersonationToken.for_session(session, client_user=self.admin)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self._assert_closed(client)

    # -- at rest, and on the record ------------------------------------------

    def test_the_database_holds_no_readable_value(self):
        self._save()
        stored = PartyDetail.objects.get().encrypted_values
        for value in DETAILS.values():
            self.assertNotIn(value, stored)

    def test_a_dedicated_key_added_later_still_reads_old_rows(self):
        self._save()
        with override_settings(FIELD_ENCRYPTION_KEY="first-dedicated-key"):
            self.assertEqual(self.client.get(self.url).data, DETAILS)
            self._save(phone="")
        with override_settings(FIELD_ENCRYPTION_KEY="second-key,first-dedicated-key"):
            self.assertEqual(self.client.get(self.url).data["ifsc"], DETAILS["ifsc"])

    def test_a_lost_key_is_reported_and_never_overwrites(self):
        with override_settings(FIELD_ENCRYPTION_KEY="lost"):
            self._save()
        self.assertEqual(self.client.get(self.url).status_code, 409)
        self.assertEqual(self._save().status_code, 409)
        listed = self.client.get(self.list_url).data["details"]
        self.assertEqual(listed[str(self.vendor.id)], {"unreadable": True})

    def test_every_view_and_change_is_logged_without_values(self):
        self._save()
        self._save(phone="")
        self.client.get(self.url)
        log = list(PartyDetailAccess.objects.order_by("created_at"))
        self.assertEqual([e.action for e in log], ["updated", "updated", "viewed"])
        self.assertEqual(log[1].fields, ["phone"])
        self.assertEqual({e.user for e in log}, {self.admin})
