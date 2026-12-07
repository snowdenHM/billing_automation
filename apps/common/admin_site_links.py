"""Admin for the public footer's social links.

In its own module rather than appended to admin.py so concurrent work on
that file does not collide with this; admin.py imports it at the end.
"""

from django.contrib import admin
from django.utils.html import format_html
from unfold.admin import ModelAdmin as UnfoldModelAdmin

from apps.common.models import (
    OnboardingStep,
    SocialLink,
    TutorialArticle,
    TutorialResource,
    WhatsAppSupport,
)


@admin.register(SocialLink)
class SocialLinkAdmin(UnfoldModelAdmin):
    list_display = ("platform", "is_active", "sort_order", "target")
    list_display_links = ("platform",)
    list_editable = ("is_active", "sort_order")
    list_filter = ("is_active",)
    search_fields = ("platform", "url")
    ordering = ("sort_order", "platform")

    fieldsets = (
        ("Link", {
            "fields": ("platform", "url"),
            "description": "The footer shows one circular icon per active link, no text.",
        }),
        ("Placement", {"fields": ("is_active", "sort_order")}),
    )

    @admin.display(description="Opens")
    def target(self, obj):
        if not obj.url:
            return "—"
        return format_html('<a href="{}" target="_blank" rel="noopener">{}</a>', obj.url, obj.url)


@admin.register(WhatsAppSupport)
class WhatsAppSupportAdmin(UnfoldModelAdmin):
    list_display = ("phone_number", "is_active", "chat_link")
    list_display_links = ("phone_number",)
    list_editable = ("is_active",)
    fields = ("phone_number", "message", "is_active")

    @admin.display(description="Opens")
    def chat_link(self, obj):
        url = obj.chat_url()
        if not url:
            return "—"
        return format_html('<a href="{}" target="_blank" rel="noopener">{}</a>', url, url)


@admin.register(TutorialResource)
class TutorialResourceAdmin(UnfoldModelAdmin):
    list_display = ("display_label", "kind", "is_active", "sort_order", "target")
    list_display_links = ("display_label",)
    list_editable = ("is_active", "sort_order")
    list_filter = ("is_active", "kind")
    fields = ("kind", "label", "url", "description", "is_active", "sort_order")

    @admin.display(description="Opens")
    def target(self, obj):
        if not obj.url:
            return "—"
        return format_html('<a href="{}" target="_blank" rel="noopener">{}</a>', obj.url, obj.url)


@admin.register(TutorialArticle)
class TutorialArticleAdmin(UnfoldModelAdmin):
    list_display = ("title", "category", "is_active", "sort_order", "updated_at")
    list_display_links = ("title",)
    list_editable = ("is_active", "sort_order")
    list_filter = ("is_active", "category")
    search_fields = ("title", "body", "keywords")
    fields = ("title", "category", "body", "keywords", "is_active", "sort_order")


@admin.register(OnboardingStep)
class OnboardingStepAdmin(UnfoldModelAdmin):
    list_display = ("sort_order", "title", "link", "is_active")
    list_display_links = ("title",)
    list_editable = ("is_active",)
    list_filter = ("is_active",)
    fields = ("title", "description", "link", "link_label", "is_active", "sort_order")
