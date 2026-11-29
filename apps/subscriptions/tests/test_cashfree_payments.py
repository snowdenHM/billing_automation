"""Cashfree checkout, webhook verification and idempotency.

The webhook is unauthenticated by design — Cashfree has no token of ours
— so the HMAC signature is the only thing standing between a stranger and
a free Professional subscription. These tests exist mainly to keep that
true.
"""

import base64
import hashlib
import hmac
import json
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.organizations.models import Organization, OrgMembership
from apps.subscriptions.models import (
    Payment, PaymentGatewayConfig, Plan, Subscription,
)

User = get_user_model()

SECRET = "test-client-secret"


def sign(raw_body, timestamp, secret=SECRET):
    return base64.b64encode(
        hmac.new(
            secret.encode(), timestamp.encode() + raw_body, hashlib.sha256,
        ).digest()
    ).decode()


def success_payload(order_id, amount="999.00", cf_payment_id="1122334455"):
    return {
        "data": {
            "order": {
                "order_id": order_id,
                "order_amount": float(amount),
                "order_currency": "INR",
                "order_tags": None,
            },
            "payment": {
                "cf_payment_id": cf_payment_id,
                "payment_status": "SUCCESS",
                "payment_amount": float(amount),
                "payment_currency": "INR",
                "payment_time": "2026-11-29T10:30:00+05:30",
            },
            "customer_details": {
                "customer_id": "cust-1",
                "customer_email": "payer@sub.test",
                "customer_phone": "9999999999",
            },
        },
        "event_time": "2026-11-29T10:30:05+05:30",
        "type": "PAYMENT_SUCCESS",
    }


class WebhookBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="payer@sub.test", password="x-test-pass-123",
            phone_number="9999999999",
        )
        self.org = Organization.objects.create(
            name="Webhook Org", owner=self.user, created_by=self.user,
        )
        OrgMembership.objects.create(
            organization=self.org, user=self.user,
            role=OrgMembership.ADMIN, is_active=True,
        )
        self.plan = Plan.objects.create(
            code="professional", name="Professional", price=2499,
            monthly_bill_quota=1500, max_users=15,
        )
        PaymentGatewayConfig.objects.create(
            environment=PaymentGatewayConfig.SANDBOX,
            app_id="TEST_APP_ID", secret_key=SECRET, is_active=True,
        )
        self.payment = Payment.objects.create(
            organization=self.org, plan=self.plan, initiated_by=self.user,
            order_id="bm_testorder001", amount=self.plan.price, currency="INR",
        )
        self.url = reverse("subscriptions:cashfree-webhook")

    def deliver(self, payload, *, timestamp="1764400000", signature=None, body=None):
        raw = body if body is not None else json.dumps(payload).encode()
        return self.client.post(
            self.url, data=raw, content_type="application/json",
            **{
                "HTTP_X_WEBHOOK_TIMESTAMP": timestamp,
                "HTTP_X_WEBHOOK_SIGNATURE": (
                    signature if signature is not None else sign(raw, timestamp)
                ),
            },
        )


class WebhookSignatureTests(WebhookBase):
    def test_tampered_payload_is_rejected(self):
        payload = success_payload(self.payment.order_id)
        raw = json.dumps(payload).encode()
        signature = sign(raw, "1764400000")

        # Same signature, a body that says a different order was paid.
        tampered = json.dumps(
            success_payload(self.payment.order_id, amount="1.00")
        ).encode()
        response = self.deliver(None, body=tampered, signature=signature)

        self.assertEqual(response.status_code, 401)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.PENDING)
        self.assertFalse(Subscription.objects.filter(organization=self.org).exists())

    def test_missing_signature_is_rejected(self):
        raw = json.dumps(success_payload(self.payment.order_id)).encode()
        response = self.client.post(
            self.url, data=raw, content_type="application/json",
            **{"HTTP_X_WEBHOOK_TIMESTAMP": "1764400000"},
        )
        self.assertEqual(response.status_code, 401)

    def test_signature_from_the_wrong_secret_is_rejected(self):
        payload = success_payload(self.payment.order_id)
        raw = json.dumps(payload).encode()
        response = self.deliver(
            None, body=raw, signature=sign(raw, "1764400000", secret="not-our-secret"),
        )
        self.assertEqual(response.status_code, 401)

    def test_signature_is_computed_over_the_raw_body(self):
        """Re-serialising the JSON must not be enough to pass.

        Guards the one mistake that makes verification look like it works:
        signing ``json.dumps(json.loads(body))`` instead of the bytes.
        """
        payload = success_payload(self.payment.order_id)
        raw = b'{"type": "PAYMENT_SUCCESS",   "data":' + json.dumps(payload["data"]).encode() + b'}'
        response = self.deliver(None, body=raw, signature=sign(raw, "1764400000"))
        self.assertEqual(response.status_code, 200)


class WebhookActivationTests(WebhookBase):
    def test_successful_payment_activates_the_subscription(self):
        response = self.deliver(success_payload(self.payment.order_id))
        self.assertEqual(response.status_code, 200)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.SUCCESS)
        self.assertEqual(self.payment.cf_payment_id, "1122334455")
        self.assertIsNotNone(self.payment.paid_at)
        self.assertEqual(self.payment.webhook_payload["type"], "PAYMENT_SUCCESS")

        subscription = Subscription.objects.get(organization=self.org)
        self.assertEqual(subscription.plan, self.plan)
        self.assertEqual(subscription.status, Subscription.ACTIVE)
        self.assertAlmostEqual(
            (subscription.ends_at - timezone.now()).days, 30, delta=1,
        )

    def test_repeated_delivery_does_not_extend_twice(self):
        payload = success_payload(self.payment.order_id)
        self.assertEqual(self.deliver(payload).status_code, 200)

        subscription = Subscription.objects.get(organization=self.org)
        first_ends_at = subscription.ends_at

        second = self.deliver(payload)
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.json().get("duplicate"))

        subscription.refresh_from_db()
        self.assertEqual(subscription.ends_at, first_ends_at)
        self.assertEqual(
            Payment.objects.filter(order_id=self.payment.order_id).count(), 1,
        )

    def test_renewal_of_the_same_plan_extends_from_the_existing_end_date(self):
        subscription = Subscription.objects.create(
            organization=self.org, plan=self.plan, assigned_by=None,
        )
        subscription.ends_at = timezone.now() + timedelta(days=10)
        subscription.save(update_fields=["ends_at"])

        self.deliver(success_payload(self.payment.order_id))

        subscription.refresh_from_db()
        self.assertAlmostEqual(
            (subscription.ends_at - timezone.now()).days, 40, delta=1,
        )

    def test_failed_payment_does_not_grant_access(self):
        payload = success_payload(self.payment.order_id)
        payload["type"] = "PAYMENT_FAILED"
        payload["data"]["payment"]["payment_status"] = "FAILED"

        self.assertEqual(self.deliver(payload).status_code, 200)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.FAILED)
        self.assertFalse(Subscription.objects.filter(organization=self.org).exists())

    def test_late_failure_cannot_revoke_a_paid_order(self):
        self.deliver(success_payload(self.payment.order_id))
        payload = success_payload(self.payment.order_id)
        payload["type"] = "PAYMENT_FAILED"

        self.assertEqual(self.deliver(payload).status_code, 200)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.SUCCESS)

    def test_unknown_order_is_acknowledged_not_retried(self):
        response = self.deliver(success_payload("bm_doesnotexist"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json().get("ignored"))


class PublicAndCurrentApiTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="api@sub.test", password="x-test-pass-123", phone_number="9999999999",
        )
        self.plan = Plan.objects.create(
            code="starter", name="Starter", price=999,
            monthly_bill_quota=300, max_users=5,
            features=["300 bills per month"],
        )
        Plan.objects.create(
            code="hidden", name="Hidden", price=1, is_active=False,
        )
        self.org = Organization.objects.create(
            name="API Org", owner=self.user, created_by=self.user,
        )
        OrgMembership.objects.create(
            organization=self.org, user=self.user,
            role=OrgMembership.ADMIN, is_active=True,
        )

    def test_public_plans_need_no_auth_and_hide_inactive_plans(self):
        response = self.client.get(reverse("subscriptions:public-plans"))
        self.assertEqual(response.status_code, 200)

        codes = [p["code"] for p in response.data]
        self.assertEqual(codes, ["starter"])

        plan = response.data[0]
        self.assertEqual(
            set(plan),
            {
                "code", "name", "description", "price", "billing_cycle",
                "monthly_bill_quota", "max_users", "trial_days", "features",
            },
        )
        # Internal identifiers stay internal.
        self.assertNotIn("id", plan)
        self.assertNotIn("modules", plan)

    def test_current_subscription_reports_usage(self):
        subscription = Subscription.objects.create(
            organization=self.org, plan=self.plan, assigned_by=None,
        )
        from apps.subscriptions.services import quota
        quota.record_bills_uploaded(self.org, 7)

        self.client.force_authenticate(self.user)
        response = self.client.get(
            reverse("subscriptions:current-subscription"), {"org_id": str(self.org.id)},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["has_subscription"])
        self.assertEqual(response.data["plan"]["code"], "starter")
        self.assertEqual(response.data["bills_used"], 7)
        self.assertEqual(response.data["monthly_bill_quota"], 300)
        self.assertEqual(response.data["bills_remaining"], 293)
        self.assertEqual(response.data["status"], subscription.status)

    def test_current_subscription_requires_auth(self):
        response = self.client.get(reverse("subscriptions:current-subscription"))
        self.assertEqual(response.status_code, 401)

    def test_checkout_returns_a_payment_session(self):
        PaymentGatewayConfig.objects.create(
            environment=PaymentGatewayConfig.SANDBOX,
            app_id="TEST_APP_ID", secret_key=SECRET, is_active=True,
        )
        self.client.force_authenticate(self.user)

        fake = {
            "cf_order_id": "cf-1",
            "order_id": "ignored",
            "payment_session_id": "session_abc",
            "order_status": "ACTIVE",
        }
        with mock.patch(
            "apps.subscriptions.views.checkout.cashfree.create_order",
            return_value=fake,
        ) as create_order:
            response = self.client.post(
                reverse("subscriptions:create-checkout"),
                {"plan_code": "starter", "org_id": str(self.org.id)},
                format="json",
            )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["payment_session_id"], "session_abc")
        self.assertEqual(response.data["environment"], "sandbox")

        payment = Payment.objects.get(order_id=response.data["order_id"])
        self.assertEqual(payment.status, Payment.PENDING)
        self.assertEqual(payment.plan, self.plan)
        # The order id we generated is the idempotency key we sent.
        self.assertEqual(create_order.call_args.kwargs["order_id"], payment.order_id)

    def test_checkout_refuses_a_free_plan(self):
        PaymentGatewayConfig.objects.create(
            app_id="TEST_APP_ID", secret_key=SECRET, is_active=True,
        )
        Plan.objects.create(code="trial", name="Free Trial", price=0, trial_days=30)
        self.client.force_authenticate(self.user)

        response = self.client.post(
            reverse("subscriptions:create-checkout"),
            {"plan_code": "trial", "org_id": str(self.org.id)},
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_checkout_requires_an_org_admin(self):
        member = User.objects.create_user(
            email="member@sub.test", password="x-test-pass-123", phone_number="9999999999",
        )
        OrgMembership.objects.create(
            organization=self.org, user=member,
            role=OrgMembership.ACCOUNTANT, is_active=True,
        )
        self.client.force_authenticate(member)

        response = self.client.post(
            reverse("subscriptions:create-checkout"),
            {"plan_code": "starter", "org_id": str(self.org.id)},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
