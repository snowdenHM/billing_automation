"""Public footer links — the landing page has no session and no org."""

from drf_spectacular.utils import extend_schema
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from apps.common.models import SocialLink, WhatsAppSupport


@extend_schema(
    operation_id="list_public_social_links",
    tags=["Site"],
    summary="Social links shown in the public footer",
)
@api_view(["GET"])
# Open on purpose, and with authentication cleared: a visitor carrying a
# stale bearer token would otherwise get a 401 for a marketing link.
# Nothing here is org- or user-specific.
@authentication_classes([])
@permission_classes([AllowAny])
def public_social_links(request):
    rows = SocialLink.objects.filter(is_active=True).exclude(url="")
    return Response(
        [
            {"platform": r.platform, "label": r.get_platform_display(), "url": r.url}
            for r in rows
        ]
    )


@extend_schema(
    operation_id="whatsapp_support",
    tags=["Site"],
    summary="The WhatsApp support number, if one is configured",
)
@api_view(["GET"])
# Same reasoning as above: the landing page shows this button with no
# session, and a stale token must not turn it into a 401.
@authentication_classes([])
@permission_classes([AllowAny])
def whatsapp_support(request):
    row = WhatsAppSupport.objects.filter(is_active=True).first()
    url = row.chat_url() if row else ""
    return Response({"enabled": bool(url), "url": url})
