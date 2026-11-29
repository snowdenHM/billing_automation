"""Signal wiring for subscriptions. Connected in ``SubscriptionsConfig.ready``."""

import logging

from django.db.models.signals import post_save
from django.dispatch import receiver

from apps.organizations.models import Organization

from .services.trial import ensure_trial_subscription

logger = logging.getLogger(__name__)


# A signal rather than a call in each creation path: organisations are
# created in two places today (the signup service and the onboarding view)
# and a third would silently ship without a trial.
@receiver(post_save, sender=Organization, dispatch_uid="subscriptions.start_trial")
def start_trial_on_organization_create(sender, instance, created, **kwargs):
    if not created:
        return
    try:
        ensure_trial_subscription(instance)
    except Exception:
        # Signing up must not fail because billing scaffolding did. The
        # organisation is usable without a subscription row (the quota
        # check treats that as unmetered) and staff can assign a plan.
        logger.exception(
            "Could not start trial subscription for organisation %s", instance.pk,
        )
