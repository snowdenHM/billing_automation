"""A liveness endpoint an uptime monitor can watch.

Deliberately tells an anonymous caller nothing about the deployment: no
version, no hostname, no settings module, no error text. Either the
dependencies answer or they do not.
"""

import logging

from django.db import connection
from django.core.cache import cache
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

logger = logging.getLogger(__name__)


def _database_ok():
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        return True
    except Exception:
        logger.exception("Health check: the database did not answer")
        return False


def _cache_ok():
    try:
        cache.set("healthcheck", "1", 10)
        return cache.get("healthcheck") == "1"
    except Exception:
        logger.exception("Health check: the cache did not answer")
        return False


@api_view(["GET"])
@permission_classes([AllowAny])
def health_view(request):
    checks = {"database": _database_ok(), "cache": _cache_ok()}
    healthy = all(checks.values())
    return Response(
        {"status": "ok" if healthy else "degraded", "checks": checks},
        status=status.HTTP_200_OK if healthy else status.HTTP_503_SERVICE_UNAVAILABLE,
    )
