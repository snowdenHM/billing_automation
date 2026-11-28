"""Brand assets for email templates.

Mail is rendered with ``render_to_string`` and no request, so neither the
settings nor a context processor reach the template. A tag keeps the
canonical host in one place instead of a literal URL repeated in every
message — and the host differs between local, staging and production.
"""

from django import template
from django.conf import settings

register = template.Library()


def _site() -> str:
    return (getattr(settings, "FRONTEND_URL", "") or "https://billmunshi.com").rstrip("/")


@register.simple_tag
def brand_logo_url() -> str:
    """Absolute URL of the Billmunshi mark, for an <img> in an email.

    Mail clients block remote images until the reader allows them, so the
    markup around this must still read correctly with the image missing:
    keep the alt text and the plate behind it.
    """
    return f"{_site()}/favicon-192.png"


@register.simple_tag
def brand_site_url() -> str:
    return _site()
