"""Turn a verified successful payment into subscription access."""

import logging

from django.utils import timezone

from ..models import Subscription

logger = logging.getLogger(__name__)


def activate_subscription_for_payment(payment):
    """Put *payment*'s organisation on the purchased plan, ACTIVE.

    Renewing the same plan extends from the existing end date so the
    client does not lose the days they already paid for. Moving to a
    different plan starts a fresh period from now — mixing a leftover
    Starter tail into a Professional period would mean billing one thing
    and granting another.
    """
    now = timezone.now()
    plan = payment.plan
    subscription = Subscription.objects.filter(organization=payment.organization).first()

    if subscription is None:
        subscription = Subscription(
            organization=payment.organization,
            plan=plan,
            starts_at=now,
            assigned_by=None,
            notes=f"Created by Cashfree payment {payment.order_id}.",
        )
        subscription.ends_at = plan.calculate_end_date(now)
        subscription.save()
        # ``save()`` on a new row sets TRIAL when the plan has trial_days;
        # a paid order is never a trial, whatever the plan carries.
        if subscription.status != Subscription.ACTIVE:
            subscription.status = Subscription.ACTIVE
            subscription.save(update_fields=["status"])
    else:
        same_plan = subscription.plan_id == plan.id
        keeps_time = same_plan and subscription.ends_at and subscription.ends_at > now
        base = subscription.ends_at if keeps_time else now

        subscription.plan = plan
        subscription.ends_at = plan.calculate_end_date(base)
        subscription.status = Subscription.ACTIVE
        subscription.canceled_at = None
        subscription.save(update_fields=["plan", "ends_at", "status", "canceled_at", "updated_at"])

    if payment.subscription_id != subscription.id:
        payment.subscription = subscription
        payment.save(update_fields=["subscription", "updated_at"])

    logger.info(
        "Subscription for organisation %s activated on plan %s until %s (order %s)",
        payment.organization_id, plan.code, subscription.ends_at, payment.order_id,
    )
    return subscription
