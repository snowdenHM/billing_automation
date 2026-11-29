from django import forms
from django.contrib import admin
from django.utils.html import format_html
from unfold.admin import ModelAdmin as UnfoldModelAdmin
from unfold.widgets import UnfoldAdminPasswordInput

from apps.common.admin import BaseOrgAdmin
from .models import (
    Payment, PaymentGatewayConfig, Plan, Subscription, SubscriptionUsage,
)


@admin.register(Plan)
class PlanAdmin(UnfoldModelAdmin):
    """Admin interface for Subscription Plans."""
    
    # Leading with "id" made a two-character integer the only link into
    # the record. Name the column an operator would actually click.
    list_display = (
        "code", "name", "max_users", "monthly_bill_quota", "billing_cycle",
        "price_display", "is_active", "created_at",
    )
    list_display_links = ("code", "name")
    search_fields = ("code", "name", "description")
    list_filter = ("billing_cycle", "created_at")
    readonly_fields = ("created_at", "updated_at")
    date_hierarchy = "created_at"
    list_per_page = 50
    
    fieldsets = (
        ("Plan Details", {
            "fields": ("code", "name", "description", "max_users")
        }),
        # ``features``, ``trial_days``, ``modules`` and the quota were
        # missing from these fieldsets, which silently made them
        # uneditable in the admin — a hand-written field list going stale
        # against the model.
        ("Limits & Entitlements", {
            "fields": ("monthly_bill_quota", "trial_days", "features", "modules")
        }),
        ("Pricing", {
            "fields": ("billing_cycle", "price")
        }),
        ("Status", {
            "fields": ("is_active",)
        }),
        ("Timestamps", {
            "fields": ("created_at", "updated_at"),
            "classes": ("collapse",)
        }),
    )
    
    @admin.display(description="Price", ordering="price")
    def price_display(self, obj):
        """Display formatted price with currency."""
        return format_html('<strong>₹{}</strong> / {}', obj.price, obj.billing_cycle)


# A subscription belongs to one organisation, so it is org-scoped: a
# non-superuser staff user has no business reading another client's plan
# or billing dates. Plans themselves are the deployment's catalogue.
@admin.register(Subscription)
class SubscriptionAdmin(BaseOrgAdmin):
    """Admin interface for Organization Subscriptions."""
    
    list_display = ("organization", "plan", "status", "starts_at", "ends_at", "assigned_by", "created_at")
    list_display_links = ("organization", "plan")
    list_select_related = ("organization", "plan", "assigned_by")
    # ``plan`` as a plain FK filter lists every row in the plans table.
    # RelatedOnlyFieldListFilter shows only plans actually subscribed to.
    list_filter = ("status", ("plan", admin.RelatedOnlyFieldListFilter), "starts_at", "ends_at", "created_at")
    search_fields = ("organization__name", "plan__name", "plan__code", "assigned_by__email")
    readonly_fields = ("created_at", "updated_at")
    date_hierarchy = "starts_at"
    list_per_page = 50
    autocomplete_fields = ("organization", "plan", "assigned_by")
    
    fieldsets = (
        ("Subscription Details", {
            "fields": ("organization", "plan", "status")
        }),
        ("Duration", {
            "fields": ("starts_at", "ends_at")
        }),
        ("Metadata", {
            "fields": ("assigned_by", "notes", "created_at", "updated_at"),
            "classes": ("collapse",)
        }),
    )
    
    def get_queryset(self, request):
        # super() is BaseOrgAdmin, which applies the org scope and joins
        # ``organization``; this only adds the other two FKs shown per row.
        return super().get_queryset(request).select_related("plan", "assigned_by")


@admin.register(SubscriptionUsage)
class SubscriptionUsageAdmin(UnfoldModelAdmin):
    """Read-only meter. Editing a counter by hand would hide a real overage."""

    list_display = ("subscription", "period_start", "bills_uploaded", "updated_at")
    list_select_related = ("subscription", "subscription__organization", "subscription__plan")
    list_filter = ("period_start",)
    search_fields = ("subscription__organization__name",)
    readonly_fields = ("subscription", "period_start", "bills_uploaded", "created_at", "updated_at")
    list_per_page = 50

    def has_add_permission(self, request):
        return False


class PaymentGatewayConfigForm(forms.ModelForm):
    """Credential fields as password inputs that never render their value.

    ``render_value=False`` means an existing secret is not sent to the
    browser when the change form is opened — so it cannot be read out of
    the page source, or by anyone looking over a shoulder.
    """

    class Meta:
        model = PaymentGatewayConfig
        fields = "__all__"
        widgets = {
            # Unfold's own password widget, not Django's: the plain one
            # renders unstyled, so the two secret boxes came out as bare
            # narrow inputs beside a full-width App id.
            "secret_key": UnfoldAdminPasswordInput(render_value=False),
            "webhook_secret": UnfoldAdminPasswordInput(render_value=False),
        }

    def clean_secret_key(self):
        # An empty box on an edit means "leave it alone", not "wipe it":
        # the widget renders blank by design.
        value = self.cleaned_data.get("secret_key")
        if not value and self.instance and self.instance.pk:
            return self.instance.secret_key
        return value

    def clean_webhook_secret(self):
        value = self.cleaned_data.get("webhook_secret")
        if value == "" and self.instance and self.instance.pk:
            return self.instance.webhook_secret
        return value


@admin.register(PaymentGatewayConfig)
class PaymentGatewayConfigAdmin(UnfoldModelAdmin):
    form = PaymentGatewayConfigForm

    # No secret in the list, and none in a readonly field: the columns are
    # the environment, the app id (not a credential on its own) and
    # whether a secret is set at all.
    list_display = ("__str__", "environment", "app_id", "secret_set", "is_active", "updated_at")
    list_filter = ("environment", "is_active")
    readonly_fields = ("created_at", "updated_at")

    fieldsets = (
        ("Environment", {"fields": ("environment", "is_active")}),
        ("Credentials", {
            "fields": ("app_id", "secret_key", "webhook_secret"),
            "description": (
                "From the Cashfree Merchant Dashboard. Leave a secret box "
                "empty to keep the stored value."
            ),
        }),
        ("Notes", {"fields": ("notes", "created_at", "updated_at")}),
    )

    @admin.display(description="Secret key", boolean=True)
    def secret_set(self, obj):
        return bool(obj.secret_key)


@admin.register(Payment)
class PaymentAdmin(BaseOrgAdmin):
    """Payments are a record of what the gateway told us. Read-only."""

    list_display = (
        "order_id", "organization", "plan", "amount", "currency", "status",
        "paid_at", "created_at",
    )
    list_display_links = ("order_id",)
    list_select_related = ("organization", "plan")
    list_filter = ("status", "currency", ("plan", admin.RelatedOnlyFieldListFilter), "created_at")
    search_fields = ("order_id", "cf_order_id", "cf_payment_id", "organization__name")
    date_hierarchy = "created_at"
    list_per_page = 50
    readonly_fields = tuple(
        f.name for f in Payment._meta.fields
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("plan")
