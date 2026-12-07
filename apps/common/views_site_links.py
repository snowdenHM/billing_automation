"""Public footer links — the landing page has no session and no org."""

from drf_spectacular.utils import extend_schema
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from apps.common.models import (
    OnboardingStep,
    SocialLink,
    TutorialArticle,
    TutorialResource,
    WhatsAppSupport,
)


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


@extend_schema(
    operation_id="tutorials",
    tags=["Site"],
    summary="Tutorial tiles, articles and onboarding steps",
)
@api_view(["GET"])
# Signed in or not: the getting-started steps are the first thing a new
# user sees, and a stale token must not turn them into a 401.
@authentication_classes([])
@permission_classes([AllowAny])
def tutorials(request):
    """Correction 33. Everything on the Tutorials page, written in the
    admin — tiles, searchable answers, and the steps for a first run.

    Returned in one call because the page shows all three at once and
    three requests would only make it slower to appear.
    """
    resources = TutorialResource.objects.filter(is_active=True).exclude(url="")
    articles = TutorialArticle.objects.filter(is_active=True)
    steps = OnboardingStep.objects.filter(is_active=True)

    return Response(
        {
            "resources": [
                {
                    "kind": r.kind,
                    "label": r.display_label,
                    "url": r.url,
                    "description": r.description,
                }
                for r in resources
            ],
            "articles": [
                {
                    "id": a.id,
                    "title": a.title,
                    "body": a.body,
                    "category": a.category,
                    "keywords": a.keywords,
                }
                for a in articles
            ],
            "steps": [
                {
                    "title": s.title,
                    "description": s.description,
                    "link": s.link,
                    "link_label": s.link_label,
                }
                for s in steps
            ],
        }
    )
