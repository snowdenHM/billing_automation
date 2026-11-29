# apps/subscriptions/views/public_plans.py
"""Unauthenticated plan list for the public pricing page."""

from drf_spectacular.utils import extend_schema
from rest_framework.decorators import (
    api_view, authentication_classes, permission_classes,
)
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from ..models import Plan
from ..serializers import PublicPlanSerializer


@extend_schema(
    summary="List active plans (public)",
    description="Active subscription plans for the public pricing page. No authentication.",
    tags=["Plans & Subscriptions"],
    responses={200: PublicPlanSerializer(many=True)},
    auth=[],
)
@api_view(["GET"])
# authentication_classes is emptied as well as the permission opened: with
# JWTAuthentication still in place, a stale or malformed Authorization
# header on the marketing site would 401 the pricing page.
@authentication_classes([])
@permission_classes([AllowAny])
def public_plans_view(request):
    plans = Plan.objects.filter(is_active=True).order_by("price", "code")
    return Response(PublicPlanSerializer(plans, many=True).data)
