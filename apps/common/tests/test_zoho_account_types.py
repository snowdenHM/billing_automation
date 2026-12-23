"""Knowing what kind of account each head is.

Reported from production on 2026-12-23: syncing a Zoho vendor bill
answered "Failed to sync bill to Zoho Books. Involved account types are
not applicable".

That message is Zoho's, and Zoho names no account. The picker could not
have warned either, because the chart-of-accounts sync read
`account_type` off every account and then stored only the id and the
name - so the operator chose from one flat list holding every head in
the books, bank and equity included, with nothing to tell them apart.

The type is NOT used to filter the list. The Zoho Books v3 reference
does not document which account types each voucher accepts, and a
guessed filter would hide heads that are genuinely usable. What is
certain is what we sent, so that is what gets said.
"""

from unittest.mock import patch

from django.test import TestCase

from apps.module.zoho.models import ZohoChartOfAccount
from apps.module.zoho.views.helpers import (
    _account_ids_in, explain_account_type_refusal,
)
from apps.organizations.models import Organization
from apps.users.models import User

REFUSAL = "Involved account types are not applicable"


class AccountTypeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="acctype@example.com", password="x",
            first_name="A", last_name="T",
        )
        cls.org = Organization.objects.create(
            name="Types Co", created_by=cls.user, owner=cls.user,
        )
        cls.other_org = Organization.objects.create(
            name="Other Co", created_by=cls.user, owner=cls.user,
        )

    # --- finding the accounts in a payload ------------------------------

    def test_every_account_id_in_a_bill_payload_is_found(self):
        payload = {
            "vendor_id": "v1",
            "discount_account_id": "a3",
            "line_items": [
                {"account_id": "a1", "rate": 100},
                {"account_id": "a2", "rate": 50},
            ],
        }
        self.assertEqual(_account_ids_in(payload), ["a3", "a1", "a2"])

    def test_the_json_string_form_is_read_too(self):
        """Some feeds hold the dict at this point and some the string."""
        import json
        payload = {"line_items": [{"account_id": "a1"}]}
        self.assertEqual(_account_ids_in(json.dumps(payload)), ["a1"])

    def test_a_vendor_id_is_not_mistaken_for_an_account(self):
        self.assertEqual(_account_ids_in({"vendor_id": "v1", "customer_id": "c1"}), [])

    def test_the_same_account_on_two_lines_is_named_once(self):
        payload = {"line_items": [{"account_id": "a1"}, {"account_id": "a1"}]}
        self.assertEqual(_account_ids_in(payload), ["a1"])

    def test_unreadable_payload_is_not_a_crash(self):
        self.assertEqual(_account_ids_in("{not json"), [])

    # --- the message ----------------------------------------------------

    def test_the_refusal_is_answered_with_the_accounts_and_their_types(self):
        ZohoChartOfAccount.objects.create(
            organization=self.org, accountId="a1",
            accountName="Sales", accountType="income",
        )
        message = explain_account_type_refusal(
            self.org, REFUSAL, {"line_items": [{"account_id": "a1"}]},
        )
        self.assertIn("Sales (income)", message)
        self.assertIn(REFUSAL, message, "Zoho's own words must survive")

    def test_an_account_synced_before_the_type_was_stored_says_so(self):
        """Better than printing an empty bracket and looking broken."""
        ZohoChartOfAccount.objects.create(
            organization=self.org, accountId="a1", accountName="Old Head",
        )
        message = explain_account_type_refusal(
            self.org, REFUSAL, {"line_items": [{"account_id": "a1"}]},
        )
        self.assertIn("Old Head (type not synced yet)", message)

    def test_any_other_zoho_error_is_passed_through_untouched(self):
        ZohoChartOfAccount.objects.create(
            organization=self.org, accountId="a1",
            accountName="Sales", accountType="income",
        )
        original = "The bill number already exists."
        self.assertEqual(
            explain_account_type_refusal(
                self.org, original, {"line_items": [{"account_id": "a1"}]},
            ),
            original,
        )

    def test_another_organisation_s_accounts_are_never_named(self):
        """This database holds several clients' books."""
        ZohoChartOfAccount.objects.create(
            organization=self.other_org, accountId="a1",
            accountName="Someone Else's Head", accountType="income",
        )
        message = explain_account_type_refusal(
            self.org, REFUSAL, {"line_items": [{"account_id": "a1"}]},
        )
        self.assertNotIn("Someone Else", message)
        self.assertEqual(message, REFUSAL)

    def test_a_payload_with_no_accounts_leaves_the_message_alone(self):
        self.assertEqual(
            explain_account_type_refusal(self.org, REFUSAL, {"vendor_id": "v1"}),
            REFUSAL,
        )


class ChartSyncStoresTypeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="chartsync@example.com", password="x",
            first_name="C", last_name="S",
            is_staff=True, is_superuser=True,
        )
        cls.org = Organization.objects.create(
            name="Chart Co", created_by=cls.user, owner=cls.user,
        )

    def test_the_sync_keeps_the_type_zoho_sends(self):
        """It was being read and thrown away.

        Drives the real view, not a copy of its body - the first version
        of this test called `_upsert_master` with a dict written here,
        which would have passed even with the view unchanged.
        """
        from datetime import timedelta

        from django.utils import timezone
        from rest_framework.test import APIRequestFactory, force_authenticate

        from apps.module.zoho.models import ZohoCredentials
        from apps.module.zoho.views import sync as sync_view

        ZohoCredentials.objects.update_or_create(
            organization=self.org,
            defaults={
                "clientId": "c", "clientSecret": "s", "accessToken": "a",
                "refreshToken": "r", "organisationId": "123",
                "is_connected": True,
                "token_expiry": timezone.now() + timedelta(hours=2),
            },
        )
        accounts = [
            {"account_id": "a1", "account_name": "Office Rent",
             "account_type": "expense"},
            {"account_id": "a2", "account_name": "Sales",
             "account_type": "income"},
        ]

        request = APIRequestFactory().post("/chart-of-accounts/sync/")
        force_authenticate(request, user=self.user)
        with patch.object(sync_view, "fetch_all_zoho_pages",
                          lambda *a, **k: (accounts, False)):
            response = sync_view.chart_of_accounts_sync_view(
                request, str(self.org.id),
            )

        self.assertEqual(response.status_code, 200, response.data)
        rows = {
            r.accountId: r
            for r in ZohoChartOfAccount.objects.filter(organization=self.org)
        }
        self.assertEqual(rows["a1"].accountType, "expense")
        self.assertEqual(rows["a2"].accountType, "income")
