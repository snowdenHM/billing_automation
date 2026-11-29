# apps/subscriptions/views/checkout.py
"""Start a Cashfree checkout for a plan."""

import logging

from django.conf import settings
from django.urls import reverse
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.common.permissions import assert_org_access
from apps.common.utils import get_organization_from_request
from ..models import Payment, Plan
from ..services import cashfree

logger = logging.getLogger(__name__)


@extend_schema(
    summary="Start a plan checkout",
    description=(
        "Creates a Cashfree order for the given plan and returns the "
        "``payment_session_id`` the Cashfree JS SDK needs to open checkout."
    ),
    tags=["Plans & Subscriptions"],
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_checkout_view(request):
    organization = get_organization_from_request(
        request, org_id=request.data.get("org_id"),
    )
    if not organization:
        return Response(
            {"detail": "No organization could be determined for this request."},
            status=status.HTTP_404_NOT_FOUND,
        )
    # Buying a plan changes what the whole organisation may do and spends
    # its money, so it is an admin action, not a member one.
    assert_org_access(request.user, organization, admin_only=True)

    plan_code = (request.data.get("plan_code") or request.data.get("plan") or "").strip()
    if not plan_code:
        return Response({"detail": "plan_code is required."}, status=status.HTTP_400_BAD_REQUEST)

    plan = Plan.objects.filter(code=plan_code, is_active=True).first()
    if plan is None:
        return Response(
            {"detail": f"No active plan with code '{plan_code}'."},
            status=status.HTTP_404_NOT_FOUND,
        )
    if plan.price <= 0:
        return Response(
            {"detail": f"The {plan.name} plan is free — there is nothing to pay for."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    phone = (getattr(request.user, "phone_number", "") or "").strip()
    if not phone:
        # Cashfree requires customer_phone. Sending a made-up number would
        # put fabricated contact details on a real payment record.
        return Response(
            {
                "detail": "Add a phone number to your profile before paying.",
                "error_code": "PHONE_REQUIRED",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        config = cashfree.get_gateway_config()
    except cashfree.GatewayNotConfigured as exc:
        logger.error("Checkout attempted with no gateway configuration: %s", exc)
        return Response(
            {"detail": "Online payment is not available yet. Please contact support."},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    order_id = cashfree.new_order_id()
    payment = Payment.objects.create(
        organization=organization,
        plan=plan,
        initiated_by=request.user,
        order_id=order_id,
        amount=plan.price,
        currency="INR",
        status=Payment.PENDING,
    )

    site = (getattr(settings, "SITE_URL", "") or "").rstrip("/")
    notify_url = request.build_absolute_uri(
        reverse("subscriptions:cashfree-webhook")
    ).replace("http://", "https://", 1)

    try:
        body = cashfree.create_order(
            config,
            order_id=order_id,
            amount=plan.price,
            currency="INR",
            customer_id=str(request.user.id),
            customer_phone=phone,
            customer_email=request.user.email or "",
            customer_name=(request.user.get_full_name() or "")[:100],
            return_url=f"{site}/settings/billing?order_id={order_id}" if site else "",
            notify_url=notify_url,
            note=f"{plan.name} for {organization.name}"[:200],
        )
    except cashfree.CashfreeError as exc:
        payment.status = Payment.FAILED
        payment.save(update_fields=["status", "updated_at"])
        return Response(
            {"detail": str(exc), "error_code": "GATEWAY_ERROR"},
            status=status.HTTP_502_BAD_GATEWAY,
        )

    payment.cf_order_id = str(body.get("cf_order_id") or "")
    payment.payment_session_id = body.get("payment_session_id") or ""
    payment.gateway_response = body
    payment.save(update_fields=[
        "cf_order_id", "payment_session_id", "gateway_response", "updated_at",
    ])

    return Response(
        {
            "order_id": order_id,
            "cf_order_id": payment.cf_order_id,
            "payment_session_id": payment.payment_session_id,
            "order_status": body.get("order_status"),
            "amount": str(plan.price),
            "currency": "INR",
            "plan": plan.code,
            # The SDK takes "sandbox" / "production" rather than our
            # SANDBOX / PRODUCTION, so it is translated here instead of in
            # the frontend.
            "environment": config.environment.lower(),
        },
        status=status.HTTP_201_CREATED,
    )
