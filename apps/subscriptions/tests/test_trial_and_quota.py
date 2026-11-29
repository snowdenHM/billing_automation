"""The trial every organisation starts on, and the quota that meters it.

The subscriptions module used to be scaffolding: an empty Plan table and
no Subscription rows, so nothing metered an upload. These cover the three
things that can now go wrong silently — a new organisation getting no
trial, a quota that does not bite, and a quota that bites an account it
should not.
"""

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from apps.organizations.models import Organization, OrgMembership
from apps.subscriptions.models import Plan, Subscription, SubscriptionUsage
from apps.subscriptions.services import quota
from apps.subscriptions.services.trial import TRIAL_PLAN_CODE

User = get_user_model()


def make_user(email):
    return User.objects.create_user(email=email, password="x-test-pass-123")


def make_org(user, name):
    org = Organization.objects.create(name=name, owner=user, created_by=user)
    OrgMembership.objects.create(
        organization=org, user=user, role=OrgMembership.ADMIN, is_active=True,
    )
    return org


class SeedPlansCommandTests(TestCase):
    def test_seeding_is_idempotent(self):
        call_command("seed_subscription_plans", verbosity=0)
        call_command("seed_subscription_plans", verbosity=0)

        self.assertEqual(Plan.objects.count(), 3)
        trial = Plan.objects.get(code=TRIAL_PLAN_CODE)
        self.assertEqual(trial.trial_days, 30)
        self.assertEqual(trial.monthly_bill_quota, 100)

    def test_rerun_does_not_clobber_admin_edits(self):
        call_command("seed_subscription_plans", verbosity=0)
        Plan.objects.filter(code="starter").update(price=1499, monthly_bill_quota=400)

        call_command("seed_subscription_plans", verbosity=0)

        starter = Plan.objects.get(code="starter")
        self.assertEqual(int(starter.price), 1499)
        self.assertEqual(starter.monthly_bill_quota, 400)


class TrialAutoCreationTests(TestCase):
    def setUp(self):
        self.user = make_user("trial-owner@sub.test")
        call_command("seed_subscription_plans", verbosity=0)

    def test_new_organization_gets_a_trial(self):
        org = make_org(self.user, "Trial Org")

        subscription = Subscription.objects.get(organization=org)
        self.assertEqual(subscription.plan.code, TRIAL_PLAN_CODE)
        self.assertEqual(subscription.status, Subscription.TRIAL)
        self.assertEqual(subscription.plan.monthly_bill_quota, 100)
        # 30 days, give or take the clock moving during the test.
        self.assertAlmostEqual(
            (subscription.ends_at - subscription.starts_at).days, 30, delta=1,
        )
        # Nobody granted it, so nobody is credited with granting it.
        self.assertIsNone(subscription.assigned_by)

    def test_signup_provisioning_path_also_gets_a_trial(self):
        from apps.organizations.services import provision_organization

        org = provision_organization(self.user, name="Provisioned Org")
        self.assertTrue(Subscription.objects.filter(organization=org).exists())

    def test_organization_is_still_created_when_no_trial_plan_exists(self):
        Plan.objects.all().delete()
        org = make_org(self.user, "No Plans Org")

        self.assertFalse(Subscription.objects.filter(organization=org).exists())
        # And an unmetered organisation may still upload.
        allowed, error = quota.check_upload_allowed(org, 5)
        self.assertTrue(allowed)
        self.assertIsNone(error)


class QuotaEnforcementTests(TestCase):
    def setUp(self):
        self.user = make_user("quota-owner@sub.test")
        self.plan = Plan.objects.create(
            code="metered", name="Metered", price=100,
            monthly_bill_quota=3, max_users=5,
        )
        self.org = make_org(self.user, "Quota Org")
        self.subscription = Subscription.objects.create(
            organization=self.org, plan=self.plan, assigned_by=None,
        )
        # trial_days is 0, so save() set ACTIVE.
        self.assertEqual(self.subscription.status, Subscription.ACTIVE)

    def test_under_the_limit_is_allowed_and_counted(self):
        allowed, error = quota.check_upload_allowed(self.org, 2)
        self.assertTrue(allowed, error)

        quota.record_bills_uploaded(self.org, 2)
        self.assertEqual(quota.bills_used(self.subscription), 2)

    def test_refused_at_the_limit(self):
        quota.record_bills_uploaded(self.org, 3)

        allowed, error = quota.check_upload_allowed(self.org, 1)
        self.assertFalse(allowed)
        self.assertEqual(error["error_code"], "BILL_QUOTA_EXCEEDED")
        self.assertEqual(error["details"]["bills_used"], 3)
        self.assertEqual(error["details"]["bills_remaining"], 0)
        self.assertIn("Metered", error["message"])
        self.assertIn("3", error["message"])

    def test_batch_that_would_cross_the_limit_is_refused_whole(self):
        quota.record_bills_uploaded(self.org, 2)

        allowed, error = quota.check_upload_allowed(self.org, 2)
        self.assertFalse(allowed)
        self.assertEqual(error["details"]["bills_remaining"], 1)
        # Nothing was consumed by the refusal.
        self.assertEqual(quota.bills_used(self.subscription), 2)

    def test_denied_response_is_402(self):
        quota.record_bills_uploaded(self.org, 3)

        response = quota.quota_denied_response(self.org, 1)
        self.assertIsNotNone(response)
        self.assertEqual(response.status_code, 402)
        self.assertEqual(response.data["error_code"], "BILL_QUOTA_EXCEEDED")

    def test_unlimited_plan_never_refuses(self):
        self.plan.monthly_bill_quota = 0
        self.plan.save(update_fields=["monthly_bill_quota"])

        quota.record_bills_uploaded(self.org, 5000)
        allowed, error = quota.check_upload_allowed(self.org, 50)
        self.assertTrue(allowed, error)
        self.assertIsNone(quota.quota_denied_response(self.org, 50))

    def test_usage_is_per_period(self):
        last_month = (timezone.localtime().date().replace(day=1) - timedelta(days=1)).replace(day=1)
        SubscriptionUsage.objects.create(
            subscription=self.subscription, period_start=last_month, bills_uploaded=99,
        )

        # Last month's overage does not follow the organisation into this one.
        allowed, error = quota.check_upload_allowed(self.org, 3)
        self.assertTrue(allowed, error)

    def test_expired_subscription_is_refused_with_a_distinct_message(self):
        self.subscription.ends_at = timezone.now() - timedelta(days=1)
        self.subscription.save(update_fields=["ends_at"])

        allowed, error = quota.check_upload_allowed(self.org, 1)
        self.assertFalse(allowed)
        self.assertEqual(error["error_code"], "SUBSCRIPTION_INACTIVE")
        self.assertIn("Metered", error["message"])

    def test_canceled_subscription_is_refused(self):
        self.subscription.cancel()

        allowed, error = quota.check_upload_allowed(self.org, 1)
        self.assertFalse(allowed)
        self.assertEqual(error["error_code"], "SUBSCRIPTION_INACTIVE")

    def test_record_never_raises(self):
        with mock.patch.object(
            quota.SubscriptionUsage.objects, "get_or_create",
            side_effect=RuntimeError("db gone"),
        ):
            quota.record_bills_uploaded(self.org, 1)  # must not propagate
