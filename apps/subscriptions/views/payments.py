"""The organisation's own payment history."""

from drf_spectacular.utils import extend_schema, OpenApiParameter
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.common.utils import get_organization_from_request
from ..models import Payment


@extend_schema(
    summary="Payments made by this organisation",
    description=(
        "Most recent first, capped at 20. Abandoned orders are left out: "
        "a row the payer never completed is noise on a receipts list, not "
        "history."
    ),
    tags=["Plans & Subscriptions"],
    parameters=[
        OpenApiParameter(name="org_id", location=OpenApiParameter.QUERY, required=False, type=str),
    ],
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def payment_history_view(request):
    organization = get_organization_from_request(request, request.query_params.get("org_id"))
    if not organization:
        return Response(
            {"detail": "No organization could be determined for this request."},
            status=status.HTTP_404_NOT_FOUND,
        )

    rows = (
        Payment.objects
        .filter(organization=organization)
        .exclude(status=Payment.PENDING)
        .select_related("plan")
        .order_by("-created_at")[:20]
    )
    return Response([
        {
            "order_id": p.order_id,
            "plan": p.plan.name if p.plan else None,
            "amount": str(p.amount),
            "currency": p.currency,
            "status": p.status,
            "paid_at": p.paid_at,
            "created_at": p.created_at,
        }
        for p in rows
    ])
