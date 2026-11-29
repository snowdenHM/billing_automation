# apps/subscriptions/views/current.py
"""The signed-in organisation's own subscription and usage."""

from django.utils import timezone
from drf_spectacular.utils import extend_schema, OpenApiParameter
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.common.utils import get_organization_from_request
from ..serializers import PublicPlanSerializer
from ..services import quota


@extend_schema(
    summary="Current subscription and usage",
    description=(
        "The requesting organisation's subscription with this period's bill "
        "usage. Pass ``org_id`` to pick the organisation; otherwise the "
        "caller's first active membership is used."
    ),
    tags=["Plans & Subscriptions"],
    parameters=[
        OpenApiParameter(name="org_id", location=OpenApiParameter.QUERY, required=False, type=str),
    ],
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def current_subscription_view(request):
    organization = get_organization_from_request(
        request, org_id=request.query_params.get("org_id"),
    )
    if not organization:
        return Response(
            {"detail": "No organization could be determined for this request."},
            status=status.HTTP_404_NOT_FOUND,
        )

    subscription = quota.get_subscription(organization)
    if subscription is None:
        # Organisations that predate billing have no row. Say so plainly
        # rather than 404-ing: the frontend needs to show *something*.
        return Response({
            "organization": str(organization.id),
            "has_subscription": False,
            "plan": None,
            "status": None,
            "ends_at": None,
            "days_remaining": None,
            "bills_used": 0,
            "monthly_bill_quota": 0,
            "bills_remaining": None,
            "quota_enforced": False,
        })

    plan = subscription.plan
    quota_limit = plan.monthly_bill_quota or 0
    used = quota.bills_used(subscription)

    days_remaining = None
    if subscription.ends_at:
        days_remaining = max((subscription.ends_at - timezone.now()).days, 0)

    return Response({
        "organization": str(organization.id),
        "has_subscription": True,
        "plan": PublicPlanSerializer(plan).data,
        "status": subscription.status,
        "status_display": subscription.get_status_display(),
        "is_valid": subscription.is_valid(),
        "starts_at": subscription.starts_at,
        "ends_at": subscription.ends_at,
        "days_remaining": days_remaining,
        "period_start": subscription.current_period_start(),
        "bills_used": used,
        "monthly_bill_quota": quota_limit,
        "bills_remaining": None if quota_limit == 0 else max(quota_limit - used, 0),
        "quota_enforced": quota_limit > 0,
    })
