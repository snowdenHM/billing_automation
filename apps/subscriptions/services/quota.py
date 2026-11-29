"""Monthly bill-quota accounting and enforcement.

Two entry points matter to callers:

* ``quota_denied_response(organization, file_count)`` — call BEFORE writing
  anything; returns a DRF ``Response`` to return as-is, or ``None``.
* ``record_bills_uploaded(organization, count)`` — call once the bill rows
  exist, inside the same transaction, so a rollback un-counts them.
"""

import logging

from django.conf import settings
from django.db import transaction
from django.db.models import F
from rest_framework import status
from rest_framework.response import Response

from ..models import Subscription, SubscriptionUsage

logger = logging.getLogger(__name__)

UNLIMITED = 0


def _upgrade_url():
    base = (getattr(settings, "FRONTEND_URL", "") or "").rstrip("/")
    return f"{base}/settings/billing" if base else "/settings/billing"


def get_subscription(organization):
    """The organisation's subscription, or ``None``."""
    return (
        Subscription.objects
        .select_related("plan")
        .filter(organization=organization)
        .first()
    )


def get_usage(subscription, *, period_start=None, create=False):
    """The usage row for the current period.

    Returns ``None`` when there is none and *create* is false — a fresh
    period legitimately has no row, and reading must not write.
    """
    period_start = period_start or Subscription.current_period_start()
    if create:
        usage, _ = SubscriptionUsage.objects.get_or_create(
            subscription=subscription, period_start=period_start,
        )
        return usage
    return SubscriptionUsage.objects.filter(
        subscription=subscription, period_start=period_start,
    ).first()


def bills_used(subscription, *, period_start=None):
    usage = get_usage(subscription, period_start=period_start)
    return usage.bills_uploaded if usage else 0


def check_upload_allowed(organization, file_count=1):
    """Decide whether *file_count* more bills may be uploaded.

    Returns ``(True, None)`` or ``(False, error_dict)``.
    """
    subscription = get_subscription(organization)

    # No subscription row at all. Every organisation that predates this
    # feature is in that state, and refusing them would take a working
    # product away from paying clients. New organisations get a trial from
    # the post_save signal, so this branch shrinks to legacy rows only.
    if subscription is None:
        logger.debug(
            "No subscription for organisation %s — upload quota not enforced.",
            organization.id,
        )
        return True, None

    if not subscription.is_valid():
        plan = subscription.plan
        return False, {
            "error": "Subscription Inactive",
            "detail": (
                f"Your {plan.name} subscription is "
                f"{subscription.get_status_display().lower()}. Renew it to "
                f"upload bills again."
            ),
            "message": (
                f"Your {plan.name} subscription is "
                f"{subscription.get_status_display().lower()}. Renew it to "
                f"upload bills again."
            ),
            "error_code": "SUBSCRIPTION_INACTIVE",
            "details": {
                "plan": plan.code,
                "plan_name": plan.name,
                "status": subscription.status,
                "ends_at": subscription.ends_at.isoformat() if subscription.ends_at else None,
                "upgrade_url": _upgrade_url(),
            },
        }

    quota = subscription.plan.monthly_bill_quota or UNLIMITED
    if quota == UNLIMITED:
        return True, None

    used = bills_used(subscription)
    remaining = max(quota - used, 0)
    if file_count <= remaining:
        return True, None

    plan = subscription.plan
    if remaining == 0:
        message = (
            f"You have used all {quota} bills included in your {plan.name} "
            f"plan this month. Upgrade your plan to upload more — "
            f"{_upgrade_url()}"
        )
    else:
        # The whole batch is refused rather than part of it, matching the
        # file-count and total-size limits above it: a partially accepted
        # batch leaves the operator guessing which files landed.
        message = (
            f"This upload of {file_count} file(s) would exceed your "
            f"{plan.name} plan's monthly limit of {quota} bills — "
            f"{remaining} left this month. Upload {remaining} or fewer, or "
            f"upgrade your plan at {_upgrade_url()}"
        )

    return False, {
        "error": "Bill Quota Reached",
        "detail": message,
        "message": message,
        "error_code": "BILL_QUOTA_EXCEEDED",
        "details": {
            "plan": plan.code,
            "plan_name": plan.name,
            "monthly_bill_quota": quota,
            "bills_used": used,
            "bills_remaining": remaining,
            "requested": file_count,
            "upgrade_url": _upgrade_url(),
        },
    }


def quota_denied_response(organization, file_count=1):
    """``Response`` to return from an upload view, or ``None`` to proceed.

    402 rather than 403: the request is authorised, it is the account that
    has run out of what it paid for, and the frontend keys its upgrade
    prompt off this status.
    """
    allowed, error = check_upload_allowed(organization, file_count)
    if allowed:
        return None
    return Response(error, status=status.HTTP_402_PAYMENT_REQUIRED)


def record_bills_uploaded(organization, count):
    """Add *count* to the current period's counter. Never raises."""
    if count <= 0:
        return
    try:
        # A savepoint, because this runs inside the upload's transaction: a
        # failed statement would otherwise poison that transaction and the
        # commit would fail even though the bills themselves were fine.
        with transaction.atomic():
            subscription = get_subscription(organization)
            if subscription is None:
                return
            usage = get_usage(subscription, create=True)
            SubscriptionUsage.objects.filter(pk=usage.pk).update(
                bills_uploaded=F("bills_uploaded") + count,
            )
    except Exception:
        # Metering must never cost an operator an upload that already
        # succeeded; a lost increment is the cheaper failure.
        logger.exception(
            "Failed to record %s bill(s) of usage for organisation %s",
            count, getattr(organization, "id", None),
        )
