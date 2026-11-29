"""Cashfree Payment Gateway client and webhook verification.

Reference: https://www.cashfree.com/docs/api-reference/payments/latest/orders/create
and https://www.cashfree.com/docs/api-reference/webhooks/payloads-and-signatures

Nothing in here logs ``secret_key`` or a webhook body: the body carries the
payer's name, email and phone.
"""

import base64
import hashlib
import hmac
import logging
import time
import uuid

import requests
from django.conf import settings

from ..models import PaymentGatewayConfig

logger = logging.getLogger(__name__)

# Cashfree's current API version. Pinned, not "latest": the version
# decides the request and response shape, so it changes with a code change.
DEFAULT_API_VERSION = "2026-01-01"

REQUEST_TIMEOUT = 20


class CashfreeError(Exception):
    """Cashfree refused, or could not be reached."""


class GatewayNotConfigured(CashfreeError):
    """No usable credentials — neither an admin row nor env vars."""


def get_gateway_config():
    """The active gateway configuration.

    The admin row wins; environment variables are a fallback so a fresh
    deployment can take a payment before anyone has opened the admin.
    Raises ``GatewayNotConfigured`` when neither is present.
    """
    config = PaymentGatewayConfig.objects.filter(is_active=True).order_by("-updated_at").first()
    if config is not None:
        return config

    app_id = getattr(settings, "CASHFREE_APP_ID", "") or ""
    secret = getattr(settings, "CASHFREE_SECRET_KEY", "") or ""
    if not (app_id and secret):
        raise GatewayNotConfigured(
            "Cashfree is not configured. Add a Payment gateway configuration "
            "in the Django admin."
        )

    # Unsaved: it is a view of the environment, not a record. Saving it
    # would make the env the source of truth for a row the admin edits.
    return PaymentGatewayConfig(
        environment=(getattr(settings, "CASHFREE_ENVIRONMENT", "") or PaymentGatewayConfig.SANDBOX),
        app_id=app_id,
        secret_key=secret,
        webhook_secret=getattr(settings, "CASHFREE_WEBHOOK_SECRET", "") or "",
        is_active=True,
    )


def new_order_id():
    """A Cashfree-legal order id: 3-45 chars of [A-Za-z0-9_-]."""
    return f"bm_{uuid.uuid4().hex}"[:45]


def create_order(
    config, *, order_id, amount, currency="INR",
    customer_id, customer_phone, customer_email="", customer_name="",
    return_url="", notify_url="", note="",
):
    """POST /pg/orders. Returns the parsed response body.

    ``payment_session_id`` in the result is what the frontend hands to the
    Cashfree JS SDK to open checkout.
    """
    payload = {
        "order_id": order_id,
        "order_amount": float(amount),
        "order_currency": currency,
        "customer_details": {
            "customer_id": customer_id,
            "customer_phone": customer_phone,
        },
    }
    if customer_email:
        payload["customer_details"]["customer_email"] = customer_email
    if customer_name:
        payload["customer_details"]["customer_name"] = customer_name

    order_meta = {}
    if return_url:
        order_meta["return_url"] = return_url
    if notify_url:
        order_meta["notify_url"] = notify_url
    if order_meta:
        payload["order_meta"] = order_meta
    if note:
        payload["order_note"] = note[:200]

    headers = {
        "x-client-id": config.app_id,
        "x-client-secret": config.secret_key,
        "x-api-version": getattr(settings, "CASHFREE_API_VERSION", DEFAULT_API_VERSION),
        # Our order id doubles as the idempotency key: a retried
        # create-order must not produce a second chargeable order.
        "x-idempotency-key": order_id,
        "Content-Type": "application/json",
    }

    url = f"{config.api_base}/orders"
    try:
        response = requests.post(url, json=payload, headers=headers, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as exc:
        logger.error("Cashfree create-order request failed for %s: %s", order_id, exc)
        raise CashfreeError("Could not reach the payment gateway. Please try again.") from exc

    try:
        body = response.json()
    except ValueError:
        body = {}

    if response.status_code >= 400 or not body.get("payment_session_id"):
        # Cashfree's message is safe to log — the request body is not, so
        # it is never included here.
        logger.error(
            "Cashfree create-order rejected order %s: HTTP %s %s",
            order_id, response.status_code, body.get("message") or body.get("code") or "",
        )
        raise CashfreeError(
            body.get("message")
            or "The payment gateway rejected this order. Please try again."
        )

    return body


def verify_webhook_signature(raw_body, timestamp, signature, secret):
    """Cashfree's header-based scheme.

        signedPayload = x-webhook-timestamp + rawBody
        expected      = Base64(HMAC-SHA256(signedPayload, clientSecret))

    *raw_body* must be the bytes as received: re-serialising the JSON
    changes whitespace and key order and the HMAC no longer matches.
    """
    if not (raw_body and timestamp and signature and secret):
        return False

    if isinstance(raw_body, str):
        raw_body = raw_body.encode("utf-8")

    message = timestamp.encode("utf-8") + raw_body
    expected = base64.b64encode(
        hmac.new(secret.encode("utf-8"), message, hashlib.sha256).digest()
    ).decode("utf-8")

    return hmac.compare_digest(expected, signature)


def webhook_timestamp_is_fresh(timestamp):
    """Optional replay guard on ``x-webhook-timestamp``.

    Off by default (tolerance 0). Cashfree's own retry schedule reaches 30
    minutes, and it signs a retry with the ORIGINAL event timestamp, so a
    five-minute window as the docs suggest would silently discard genuine
    retries of events our handler failed the first time. Signature
    verification plus idempotent processing is what actually protects this
    endpoint; set ``CASHFREE_WEBHOOK_TOLERANCE_SECONDS`` to turn the
    window on for a deployment that would rather drop late retries.
    """
    tolerance = int(getattr(settings, "CASHFREE_WEBHOOK_TOLERANCE_SECONDS", 0) or 0)
    if tolerance <= 0:
        return True
    try:
        sent = int(timestamp)
    except (TypeError, ValueError):
        return False
    # Cashfree has sent both seconds and milliseconds over the years.
    if sent > 10_000_000_000:
        sent //= 1000
    return abs(time.time() - sent) <= tolerance
