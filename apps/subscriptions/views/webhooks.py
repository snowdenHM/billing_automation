# apps/subscriptions/views/webhooks.py
"""Cashfree payment webhook.

Deliberately a plain Django view rather than a DRF one: the signature is
computed over the RAW request body, and once DRF's parsers have consumed
the input stream ``request.body`` is no longer available. A plain view
also keeps DRF's default authentication out of the way — this endpoint is
gated by the HMAC signature, not by a token.
"""

import json
import logging

from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from ..models import Payment
from ..services import cashfree
from ..services.activation import activate_subscription_for_payment

logger = logging.getLogger(__name__)

SUCCESS_EVENTS = {"PAYMENT_SUCCESS", "PAYMENT_SUCCESS_WEBHOOK"}
FAILURE_EVENTS = {"PAYMENT_FAILED", "PAYMENT_FAILED_WEBHOOK"}
DROPPED_EVENTS = {"PAYMENT_USER_DROPPED", "PAYMENT_USER_DROPPED_WEBHOOK"}


@csrf_exempt
@require_POST
def cashfree_webhook_view(request):
    raw_body = request.body
    signature = request.headers.get("x-webhook-signature", "")
    timestamp = request.headers.get("x-webhook-timestamp", "")

    try:
        config = cashfree.get_gateway_config()
    except cashfree.GatewayNotConfigured:
        logger.error("Cashfree webhook received but no gateway configuration exists.")
        return JsonResponse({"detail": "gateway not configured"}, status=503)

    # Nothing below this line may read the payload before it is verified:
    # an unsigned body is attacker-controlled.
    if not cashfree.verify_webhook_signature(
        raw_body, timestamp, signature, config.signing_secret,
    ):
        logger.warning(
            "Rejected Cashfree webhook: signature mismatch (%s bytes, ts=%r)",
            len(raw_body), timestamp,
        )
        return JsonResponse({"detail": "invalid signature"}, status=401)

    if not cashfree.webhook_timestamp_is_fresh(timestamp):
        logger.warning("Rejected Cashfree webhook: stale timestamp %r", timestamp)
        return JsonResponse({"detail": "stale webhook"}, status=400)

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        logger.warning("Rejected Cashfree webhook: body is not JSON")
        return JsonResponse({"detail": "invalid payload"}, status=400)

    event_type = payload.get("type") or payload.get("event_type") or ""
    data = payload.get("data") or {}
    order = data.get("order") or {}
    payment_data = data.get("payment") or {}
    order_id = order.get("order_id") or ""

    if not order_id:
        logger.warning("Cashfree webhook %s carried no order_id", event_type)
        return JsonResponse({"detail": "no order_id"}, status=400)

    # 200 for an order we do not know: a non-2xx would have Cashfree retry
    # this for half an hour, and no retry can make the order exist.
    if not Payment.objects.filter(order_id=order_id).exists():
        logger.warning("Cashfree webhook %s for unknown order %s", event_type, order_id)
        return JsonResponse({"detail": "unknown order", "ignored": True}, status=200)

    with transaction.atomic():
        # Locked for the duration: two concurrent deliveries of the same
        # event must not both find a PENDING row and both extend the
        # subscription.
        payment = (
            Payment.objects
            .select_for_update()
            .select_related("plan", "organization")
            .get(order_id=order_id)
        )

        if event_type in SUCCESS_EVENTS:
            if payment.status == Payment.SUCCESS:
                logger.info(
                    "Cashfree webhook %s for order %s is a duplicate — ignored",
                    event_type, order_id,
                )
                return JsonResponse({"detail": "already processed", "duplicate": True}, status=200)

            payment.status = Payment.SUCCESS
            payment.cf_payment_id = str(payment_data.get("cf_payment_id") or "")
            payment.webhook_payload = payload
            payment.paid_at = timezone.now()
            payment.save(update_fields=[
                "status", "cf_payment_id", "webhook_payload", "paid_at", "updated_at",
            ])
            activate_subscription_for_payment(payment)
            logger.info(
                "Cashfree payment succeeded: order %s, organisation %s, plan %s",
                order_id, payment.organization_id, payment.plan.code,
            )
            return JsonResponse({"detail": "ok"}, status=200)

        if event_type in FAILURE_EVENTS or event_type in DROPPED_EVENTS:
            new_status = (
                Payment.FAILED if event_type in FAILURE_EVENTS else Payment.DROPPED
            )
            # A late failure for an order already paid is not allowed to
            # take access away.
            if payment.status == Payment.SUCCESS:
                logger.info(
                    "Ignoring %s for order %s: already recorded as paid",
                    event_type, order_id,
                )
                return JsonResponse({"detail": "already paid", "ignored": True}, status=200)

            payment.status = new_status
            payment.webhook_payload = payload
            payment.save(update_fields=["status", "webhook_payload", "updated_at"])
            logger.info(
                "Cashfree payment %s for order %s", new_status.lower(), order_id,
            )
            return JsonResponse({"detail": "ok"}, status=200)

    logger.info("Cashfree webhook %s for order %s not handled", event_type, order_id)
    return JsonResponse({"detail": "ignored", "ignored": True}, status=200)
