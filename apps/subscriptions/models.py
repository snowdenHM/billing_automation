from django.db import models
from django.conf import settings
from django.utils import timezone
from django.core.exceptions import ValidationError
from datetime import timedelta
import uuid

from apps.common.models import TimeStampedModel
from apps.organizations.models import Organization, OrgMembership


class Plan(TimeStampedModel):
    """
    Subscription plan that defines pricing, user limits, and features.
    """
    MONTHLY = "MONTHLY"
    YEARLY = "YEARLY"
    CYCLE_CHOICES = [(MONTHLY, "Monthly"), (YEARLY, "Yearly")]

    code = models.SlugField(max_length=50, unique=True)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    max_users = models.PositiveIntegerField(default=5)
    features = models.JSONField(default=dict, blank=True)
    billing_cycle = models.CharField(max_length=10, choices=CYCLE_CHOICES, default=MONTHLY)
    price = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    is_active = models.BooleanField(default=True, help_text="Whether this plan is available for subscription")
    trial_days = models.PositiveIntegerField(default=0, help_text="Number of trial days. 0 means no trial.")
    monthly_bill_quota = models.PositiveIntegerField(
        default=0,
        help_text=(
            "Bills the organisation may upload per billing period. "
            "0 means unlimited."
        ),
    )

    # Module entitlements
    modules = models.JSONField(default=list, blank=True, help_text="List of module codes this plan provides access to")

    class Meta:
        ordering = ("price", "code")

    def __str__(self):
        return f"{self.name} ({self.code})"

    def calculate_end_date(self, start_date=None):
        """
        Calculate the end date based on billing cycle.
        """
        if start_date is None:
            start_date = timezone.now()

        if self.billing_cycle == self.MONTHLY:
            return start_date + timedelta(days=30)
        elif self.billing_cycle == self.YEARLY:
            return start_date + timedelta(days=365)
        return start_date


class Subscription(TimeStampedModel):
    """
    Organization subscription to a specific plan with status tracking.
    """
    ACTIVE = "ACTIVE"
    TRIAL = "TRIAL"
    EXPIRED = "EXPIRED"
    CANCELED = "CANCELED"
    STATUS_CHOICES = [
        (ACTIVE, "Active"),
        (TRIAL, "Trial"),
        (EXPIRED, "Expired"),
        (CANCELED, "Canceled")
    ]

    organization = models.OneToOneField(
        Organization,
        on_delete=models.CASCADE,
        related_name="subscription"
    )
    plan = models.ForeignKey(
        Plan,
        on_delete=models.PROTECT,
        related_name="subscriptions"
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=TRIAL)
    starts_at = models.DateTimeField(default=timezone.now)
    ends_at = models.DateTimeField(null=True, blank=True)
    canceled_at = models.DateTimeField(null=True, blank=True)
    # Nullable because the trial that every new organisation gets is created
    # by a post_save signal, not by a person: there is no staff user to
    # attribute it to, and inventing one (the org owner, say) would claim a
    # human granted the plan when nobody did. NULL reads as "system".
    assigned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="assigned_org_subscriptions",
        null=True,
        blank=True,
    )

    # Metadata
    notes = models.TextField(blank=True)
    auto_renew = models.BooleanField(default=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.organization.name} → {self.plan.name} ({self.get_status_display()})"

    def clean(self):
        """Validate subscription constraints"""
        # Validate max users constraint
        user_count = OrgMembership.objects.filter(organization=self.organization, is_active=True).count()
        if self.plan and user_count > self.plan.max_users:
            raise ValidationError({
                "plan": f"Current active members ({user_count}) exceed plan limit ({self.plan.max_users})."
            })

    def save(self, *args, **kwargs):
        """Set appropriate defaults on save"""
        # Set end date based on plan if not provided
        if not self.ends_at and self.plan:
            self.ends_at = self.plan.calculate_end_date(self.starts_at)

        # Set initial status based on trial period.
        #
        # ``not self.id`` never fired: ``id`` is a UUIDField with
        # ``default=uuid.uuid4``, so it is populated in __init__ and is
        # truthy long before the row exists. Every subscription therefore
        # kept the field default (TRIAL) and an ends_at from the billing
        # cycle, and ``plan.trial_days`` was decorative. ``_state.adding``
        # is the real "has this been saved yet" flag.
        if self._state.adding:
            if self.plan.trial_days > 0:
                self.status = self.TRIAL
                self.ends_at = self.starts_at + timedelta(days=self.plan.trial_days)
            else:
                self.status = self.ACTIVE

        super().save(*args, **kwargs)

    def is_valid(self):
        """Check if subscription is valid (active or in trial)"""
        if self.status in [self.EXPIRED, self.CANCELED]:
            return False

        now = timezone.now()
        if self.ends_at and now > self.ends_at:
            # Auto-update status if expired
            if self.status != self.EXPIRED:
                self.status = self.EXPIRED
                self.save(update_fields=["status"])
            return False

        return True

    def cancel(self, save=True):
        """Cancel subscription but maintain access until end date"""
        self.status = self.CANCELED
        self.canceled_at = timezone.now()
        self.auto_renew = False
        if save:
            self.save(update_fields=["status", "canceled_at", "auto_renew"])

    def renew(self, days=None):
        """Renew subscription for another period"""
        now = timezone.now()
        start_date = max(now, self.ends_at or now)

        if days:
            self.ends_at = start_date + timedelta(days=days)
        else:
            self.ends_at = self.plan.calculate_end_date(start_date)

        self.status = self.ACTIVE
        self.save(update_fields=["status", "ends_at"])

    def change_plan(self, new_plan):
        """Change subscription to a new plan"""
        self.plan = new_plan
        self.status = self.ACTIVE
        self.ends_at = new_plan.calculate_end_date(timezone.now())
        self.save()

    @staticmethod
    def current_period_start(at=None):
        """First day of the usage period that *at* falls in.

        Calendar months rather than signup anniversaries: the number the
        operator sees ("127 of 300 bills this month") has to be
        reconcilable against the bill list, and a window that slides with
        each organisation's signup date is not.
        """
        now = timezone.localtime(at or timezone.now())
        return now.date().replace(day=1)


class SubscriptionUsage(TimeStampedModel):
    """Bills uploaded by one subscription in one billing period.

    A counter row rather than a COUNT over the voucher tables: a bill
    lives in one of ten per-module tables, so enforcing the quota by
    counting would mean ten queries on the hot path of every upload. This
    is one indexed row read and one UPDATE.

    The trade-off is that the counter is authoritative only for what went
    through the upload helpers — a bill inserted by a migration or the
    shell is invisible to it. That is acceptable: the quota exists to
    meter the product's own upload path.
    """

    subscription = models.ForeignKey(
        Subscription, on_delete=models.CASCADE, related_name="usage_records",
    )
    period_start = models.DateField(help_text="First day of the billing period (calendar month).")
    bills_uploaded = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ("-period_start",)
        constraints = [
            models.UniqueConstraint(
                fields=("subscription", "period_start"),
                name="uniq_subscription_usage_period",
            ),
        ]

    def __str__(self):
        return f"{self.subscription.organization.name} {self.period_start:%Y-%m}: {self.bills_uploaded}"


class PaymentGatewayConfig(TimeStampedModel):
    """Cashfree credentials, editable in the Django admin.

    Credentials live in the database so the environment can be switched
    (and keys rotated after a leak) without a deploy. Environment
    variables remain a fallback for a fresh deployment that has no row
    yet — see ``apps.subscriptions.services.cashfree.get_gateway_config``.
    """

    SANDBOX = "SANDBOX"
    PRODUCTION = "PRODUCTION"
    ENVIRONMENT_CHOICES = [(SANDBOX, "Sandbox"), (PRODUCTION, "Production")]

    environment = models.CharField(max_length=10, choices=ENVIRONMENT_CHOICES, default=SANDBOX)
    app_id = models.CharField(max_length=255, help_text="Cashfree x-client-id")
    secret_key = models.CharField(max_length=255, help_text="Cashfree x-client-secret")
    webhook_secret = models.CharField(
        max_length=255,
        blank=True,
        help_text=(
            "Only set this if Cashfree issued a separate webhook secret. "
            "Left blank, webhook signatures are verified with the secret key, "
            "which is what Cashfree signs with."
        ),
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Only one row should be active; the most recently updated active row wins.",
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ("-updated_at",)
        verbose_name = "Payment gateway configuration"
        verbose_name_plural = "Payment gateway configuration"

    def __str__(self):
        return f"Cashfree ({self.get_environment_display()})"

    @property
    def api_base(self):
        return (
            "https://api.cashfree.com/pg"
            if self.environment == self.PRODUCTION
            else "https://sandbox.cashfree.com/pg"
        )

    @property
    def signing_secret(self):
        return self.webhook_secret or self.secret_key


class Payment(TimeStampedModel):
    """One Cashfree order and whatever became of it."""

    PENDING = "PENDING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    DROPPED = "DROPPED"
    STATUS_CHOICES = [
        (PENDING, "Pending"),
        (SUCCESS, "Success"),
        (FAILED, "Failed"),
        (DROPPED, "User dropped"),
    ]

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="payments",
    )
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name="payments")
    subscription = models.ForeignKey(
        Subscription, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="payments",
    )
    initiated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="initiated_payments",
    )

    # ``order_id`` is ours and is what the webhook is matched on, so it is
    # unique: two orders sharing one id would make the webhook ambiguous.
    order_id = models.CharField(max_length=64, unique=True)
    cf_order_id = models.CharField(max_length=64, blank=True)
    cf_payment_id = models.CharField(max_length=64, blank=True)
    payment_session_id = models.TextField(blank=True)

    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default="INR")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING)

    gateway_response = models.JSONField(default=dict, blank=True, help_text="Create-order response.")
    webhook_payload = models.JSONField(default=dict, blank=True, help_text="Last verified webhook body.")
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=["organization", "status"])]

    def __str__(self):
        return f"{self.order_id} {self.amount} {self.currency} ({self.status})"
