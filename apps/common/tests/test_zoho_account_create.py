"""Creating a chart-of-accounts head in the client's Zoho Books.

Like the vendor endpoint next door, this writes a master into someone
else's accounting system, so most of what is guarded is restraint rather
than function.

Two failures matter and neither is visible afterwards. A duplicated head
splits one expense across two lines of every report. A head of the wrong
*type* — a bank account created from a bill screen — is a structural
mistake in the client's books that an accountant has to unpick. So the
tests care about what happens before anything is created, and about the
type allow-list holding.
"""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.module.zoho.models import ZohoChartOfAccount, ZohoCredentials
from apps.module.zoho.views import accounts as accounts_view
from apps.module.zoho.views.accounts import normalise_account_name
from apps.organizations.models import Organization
from apps.users.models import User


class AccountCreateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="ac@example.com", password="x", first_name="A", last_name="C",
            is_staff=True, is_superuser=True,
        )
        cls.org = Organization.objects.create(
            name="Accounts Co", created_by=cls.user, owner=cls.user,
        )

    def setUp(self):
        ZohoCredentials.objects.update_or_create(
            organization=self.org,
            defaults={
                "clientId": "c", "clientSecret": "s",
                "accessToken": "a", "refreshToken": "r",
                "organisationId": "123", "is_connected": True,
                # Without a live expiry the view refreshes the token
                # first, and that refresh goes to the real Zoho.
                "token_expiry": timezone.now() + timedelta(hours=2),
            },
        )

    def _post(self, body, user=None):
        request = APIRequestFactory().post("/accounts/create/", body, format="json")
        force_authenticate(request, user=user or self.user)
        return accounts_view.zoho_account_create_view(request, str(self.org.id))

    def _zoho(self, created_id="z-acc-1", existing=None):
        """Stand in for Zoho: a chart read, then the create."""
        calls = []

        def fake(credentials, endpoint, method="GET", data=None):
            calls.append((method, endpoint, data))
            if method == "POST":
                return {"chart_of_account": {
                    "account_id": created_id,
                    "account_name": (data or {}).get("account_name"),
                    "account_type": (data or {}).get("account_type"),
                }}
            return {"chartofaccounts": existing or []}

        return fake, calls

    # --- the happy path -----------------------------------------------

    def test_a_new_account_is_created_and_recorded_locally(self):
        fake, calls = self._zoho()
        with patch.object(accounts_view, "make_zoho_api_request", fake):
            response = self._post(
                {"account_name": "Housekeeping Equipment", "account_type": "expense"},
            )
        self.assertEqual(response.status_code, 201, response.data)
        row = ZohoChartOfAccount.objects.get(organization=self.org, accountId="z-acc-1")
        self.assertEqual(row.accountName, "Housekeeping Equipment")
        self.assertEqual(
            [method for method, _endpoint, _data in calls], ["GET", "POST"],
            "the duplicate check must run before anything is created",
        )

    def test_the_operator_can_pick_the_new_account_without_a_resync(self):
        """The round trip this endpoint exists to remove."""
        fake, _calls = self._zoho()
        with patch.object(accounts_view, "make_zoho_api_request", fake):
            response = self._post(
                {"account_name": "Courier Charges", "account_type": "expense"},
            )
        self.assertEqual(
            response.data["id"],
            str(ZohoChartOfAccount.objects.get(accountId="z-acc-1").id),
        )

    # --- what must not happen -----------------------------------------

    def test_a_name_that_already_exists_locally_is_refused(self):
        ZohoChartOfAccount.objects.create(
            organization=self.org, accountId="old", accountName="Office Rent",
        )
        fake, calls = self._zoho()
        with patch.object(accounts_view, "make_zoho_api_request", fake):
            response = self._post(
                {"account_name": "office  rent.", "account_type": "expense"},
            )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["existing_local"][0]["account_name"], "Office Rent")
        self.assertNotIn(
            "POST", [method for method, _e, _d in calls],
            "a duplicate was created in the client's books",
        )

    def test_a_name_that_exists_only_in_zoho_is_refused(self):
        """Unsynced heads count: that is the whole point of asking Zoho."""
        fake, calls = self._zoho(existing=[
            {"account_id": "z-9", "account_name": "Printing & Stationery",
             "account_type": "expense"},
        ])
        with patch.object(accounts_view, "make_zoho_api_request", fake):
            response = self._post(
                {"account_name": "Printing and Stationery", "account_type": "expense"},
            )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["existing_in_zoho"][0]["account_id"], "z-9")
        self.assertNotIn("POST", [method for method, _e, _d in calls])

    def test_force_creates_it_anyway_and_skips_the_search(self):
        ZohoChartOfAccount.objects.create(
            organization=self.org, accountId="old", accountName="Office Rent",
        )
        fake, calls = self._zoho()
        with patch.object(accounts_view, "make_zoho_api_request", fake):
            response = self._post(
                {"account_name": "Office Rent", "account_type": "expense",
                 "force": True},
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual([method for method, _e, _d in calls], ["POST"])

    def test_a_structural_account_type_is_refused(self):
        """A bill screen must not be able to grow a bank or a control account."""
        for account_type in ("bank", "cash", "accounts_payable", "equity",
                             "other_current_liability"):
            fake, calls = self._zoho()
            with patch.object(accounts_view, "make_zoho_api_request", fake):
                response = self._post(
                    {"account_name": "Something", "account_type": account_type},
                )
            self.assertEqual(response.status_code, 400, account_type)
            self.assertEqual(calls, [], f"{account_type} reached Zoho")

    def test_an_unknown_account_type_is_refused(self):
        fake, calls = self._zoho()
        with patch.object(accounts_view, "make_zoho_api_request", fake):
            response = self._post(
                {"account_name": "Something", "account_type": "nonsense"},
            )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(calls, [])

    def test_a_blank_name_is_refused(self):
        fake, calls = self._zoho()
        with patch.object(accounts_view, "make_zoho_api_request", fake):
            response = self._post({"account_name": "   ", "account_type": "expense"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(calls, [])

    # --- Zoho behaving badly ------------------------------------------

    def test_an_answer_without_an_id_is_not_reported_as_created(self):
        """Saying "created" would leave the operator picking a ghost."""
        def fake(credentials, endpoint, method="GET", data=None):
            if method == "POST":
                return {"chart_of_account": {}}
            return {"chartofaccounts": []}

        with patch.object(accounts_view, "make_zoho_api_request", fake):
            response = self._post(
                {"account_name": "Ghost", "account_type": "expense"},
            )
        self.assertEqual(response.status_code, 502)
        self.assertFalse(ZohoChartOfAccount.objects.filter(organization=self.org).exists())

    def test_a_failed_search_does_not_block_creation(self):
        """Refusing to create because the *check* broke is the wrong trade."""
        def fake(credentials, endpoint, method="GET", data=None):
            if method == "POST":
                return {"chart_of_account": {
                    "account_id": "z-acc-2",
                    "account_name": (data or {}).get("account_name"),
                }}
            raise RuntimeError("Zoho unreachable")

        with patch.object(accounts_view, "make_zoho_api_request", fake):
            response = self._post(
                {"account_name": "Unchecked", "account_type": "expense"},
            )
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data["search_warning"])

    def test_a_long_name_is_sent_at_the_length_we_can_store(self):
        """Otherwise Zoho holds the full name, we hold a cut one, and the
        next duplicate check no longer matches its own account."""
        fake, calls = self._zoho()
        long_name = "Housekeeping " * 20
        with patch.object(accounts_view, "make_zoho_api_request", fake):
            response = self._post(
                {"account_name": long_name, "account_type": "expense"},
            )
        self.assertEqual(response.status_code, 201)
        sent = [data for method, _e, data in calls if method == "POST"][0]
        self.assertEqual(len(sent["account_name"]), 100)
        self.assertEqual(
            ZohoChartOfAccount.objects.get(accountId="z-acc-1").accountName,
            sent["account_name"],
        )

    # --- the normaliser -----------------------------------------------

    def test_names_differing_only_in_case_and_punctuation_are_one(self):
        self.assertEqual(
            normalise_account_name("Printing & Stationery"),
            normalise_account_name("printing  and stationery"),
        )
        self.assertNotEqual(
            normalise_account_name("Office Rent"),
            normalise_account_name("Office Rates"),
        )
