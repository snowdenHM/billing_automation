"""Refreshing a Zoho access token.

Reported from production on 2026-12-23: pressing Sync on a Zoho vendor
bill answered "Sync failed: name 'credentials' is not defined".

The cause was a single wrong name. `refresh_zoho_access_token` takes
`current_token`, but built the token URL from `credentials` - a name
that exists nowhere in that function. Every call raised NameError, and
all five Zoho bill feeds refresh through it, so a stale access token
failed every Zoho sync. Nothing caught it earlier because the function
only runs once a token has actually expired.
"""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.module.zoho.models import ZohoCredentials
from apps.module.zoho.views.helpers import refresh_zoho_access_token
from apps.organizations.models import Organization
from apps.users.models import User


class _Response:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


class RefreshAccessTokenTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="refresh@example.com", password="x",
            first_name="R", last_name="T",
        )
        cls.org = Organization.objects.create(
            name="Refresh Co", created_by=cls.user, owner=cls.user,
        )

    def _credentials(self, **extra):
        defaults = {
            "clientId": "cid", "clientSecret": "secret",
            "accessToken": "stale", "refreshToken": "rt",
            "organisationId": "123", "is_connected": True,
            "token_expiry": timezone.now() - timedelta(hours=1),
        }
        defaults.update(extra)
        credentials, _ = ZohoCredentials.objects.update_or_create(
            organization=self.org, defaults=defaults,
        )
        return credentials

    def test_a_stale_token_is_exchanged_for_a_new_one(self):
        current_token = self._credentials()
        captured = {}

        def fake_post(url, timeout=None):
            captured["url"] = url
            return _Response(200, {"access_token": "fresh"})

        with patch("apps.module.zoho.views.helpers.requests.post", fake_post):
            token = refresh_zoho_access_token(current_token)

        self.assertEqual(token, "fresh")
        current_token.refresh_from_db()
        self.assertEqual(current_token.accessToken, "fresh")

    def test_the_token_url_is_built_from_the_row_it_was_given(self):
        """The whole bug: the function read a name it did not have."""
        current_token = self._credentials()
        captured = {}

        def fake_post(url, timeout=None):
            captured["url"] = url
            return _Response(200, {"access_token": "fresh"})

        with patch("apps.module.zoho.views.helpers.requests.post", fake_post):
            refresh_zoho_access_token(current_token)

        self.assertIn(current_token.accounts_base, captured["url"])
        self.assertIn("refresh_token=rt", captured["url"])
        self.assertIn("client_id=cid", captured["url"])
        self.assertIn("grant_type=refresh_token", captured["url"])

    def test_a_canadian_account_refreshes_against_its_own_host(self):
        """Regions have separate sign-in hosts; using the wrong one would
        fail against a real Zoho even once the name was right."""
        current_token = self._credentials(region="ca")
        captured = {}

        def fake_post(url, timeout=None):
            captured["url"] = url
            return _Response(200, {"access_token": "fresh"})

        with patch("apps.module.zoho.views.helpers.requests.post", fake_post):
            refresh_zoho_access_token(current_token)

        self.assertTrue(
            captured["url"].startswith("https://accounts.zohocloud.ca"),
            captured["url"],
        )

    def test_a_refusal_returns_nothing_and_keeps_the_old_token(self):
        """The callers treat None as "could not refresh" and report that,
        rather than posting with a token they know is dead."""
        current_token = self._credentials()

        with patch("apps.module.zoho.views.helpers.requests.post",
                   lambda url, timeout=None: _Response(400, text="invalid_grant")):
            token = refresh_zoho_access_token(current_token)

        self.assertIsNone(token)
        current_token.refresh_from_db()
        self.assertEqual(current_token.accessToken, "stale")

    def test_a_network_failure_is_not_raised_at_the_caller(self):
        current_token = self._credentials()

        def boom(url, timeout=None):
            raise OSError("connection reset")

        with patch("apps.module.zoho.views.helpers.requests.post", boom):
            self.assertIsNone(refresh_zoho_access_token(current_token))
