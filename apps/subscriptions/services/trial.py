"""Automatic trial subscription for new organisations."""

import logging

from ..models import Plan, Subscription

logger = logging.getLogger(__name__)

TRIAL_PLAN_CODE = "trial"


def ensure_trial_subscription(organization):
    """Give *organization* the trial subscription if it has none.

    Returns the Subscription, or ``None`` when nothing was created —
    either one already exists or the deployment has not been seeded with
    a trial plan yet (``seed_subscription_plans``).
    """
    if Subscription.objects.filter(organization=organization).exists():
        return None

    plan = Plan.objects.filter(code=TRIAL_PLAN_CODE).first()
    if plan is None:
        logger.warning(
            "Organisation %s created with no trial subscription: no Plan with "
            "code %r exists. Run `manage.py seed_subscription_plans`.",
            organization.id, TRIAL_PLAN_CODE,
        )
        return None

    # ``Subscription.save()`` sets TRIAL status and ends_at from
    # ``plan.trial_days`` for a new row, so neither is passed here.
    return Subscription.objects.create(
        organization=organization,
        plan=plan,
        assigned_by=None,
        notes="Trial started automatically when the organisation was created.",
    )
