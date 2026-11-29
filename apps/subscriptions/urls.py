from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    PlanViewSet,
    SubscriptionViewSet,
    organization_subscription_view,
    public_plans_view,
    current_subscription_view,
    create_checkout_view,
    cashfree_webhook_view,
    payment_history_view,
)

# Setup DRF routers
router = DefaultRouter()
router.register(r"plans", PlanViewSet, basename="plan")
router.register(r"subscriptions", SubscriptionViewSet, basename="subscription")

app_name = "subscriptions"

urlpatterns = [
    # These sit BEFORE the router include on purpose: the routers' detail
    # routes match any non-slash segment, so "plans/<pk>/" would swallow
    # "plans/public/" if the router came first.
    path("plans/public/", public_plans_view, name="public-plans"),
    path("subscriptions/current/", current_subscription_view, name="current-subscription"),
    path("subscriptions/checkout/", create_checkout_view, name="create-checkout"),
    path("subscriptions/payments/", payment_history_view, name="payment-history"),
    path("subscriptions/cashfree/webhook/", cashfree_webhook_view, name="cashfree-webhook"),

    # Organization subscription detail view (uses UUID)
    path("organizations/<uuid:org_id>/subscription/",
         organization_subscription_view,
         name="organization-subscription"),

    # Include router URLs
    path("", include(router.urls)),
]
