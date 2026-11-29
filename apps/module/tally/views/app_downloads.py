from drf_spectacular.utils import extend_schema, OpenApiResponse
from rest_framework import serializers, status
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from apps.module.tally.models import AppRelease


class AppDownloadSerializer(serializers.Serializer):
    platform = serializers.CharField()
    label = serializers.CharField()
    version = serializers.CharField()
    url = serializers.URLField()


@extend_schema(
    operation_id="list_public_app_downloads",
    tags=["Tally Config"],
    summary="List the published client app downloads",
    description=(
        "Public list of the currently active Billmunshi client app releases, "
        "one per platform. The marketing landing page links to these from its "
        "footer, so it cannot use the org-scoped help endpoint. Returns an "
        "empty list when nothing is published."
    ),
    responses={200: OpenApiResponse(response=AppDownloadSerializer(many=True))},
)
@api_view(["GET"])
# The landing page footer is unauthenticated, so this has to be open. It
# carries only what the admin has deliberately marked active: a platform,
# a version and a download link — nothing org- or user-specific. Auth
# classes are cleared too, or a stale bearer token in a visitor's browser
# would make this 401 instead of answering.
@authentication_classes([])
@permission_classes([AllowAny])
def public_app_downloads(request):
    releases = [
        {
            "platform": rel.platform,
            "label": rel.get_platform_display(),
            "version": rel.version,
            "url": rel.download_url(request),
        }
        for rel in AppRelease.objects.filter(is_active=True).order_by("platform")
        if rel.download_url(request)
    ]
    return Response(releases, status=status.HTTP_200_OK)
