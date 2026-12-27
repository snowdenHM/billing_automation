from django.contrib import admin
from django.utils.html import format_html, format_html_join
from django.http import JsonResponse
from django.urls import path, reverse
from django.utils.safestring import mark_safe
from unfold.admin import ModelAdmin as UnfoldModelAdmin, TabularInline as UnfoldTabularInline

from apps.common.admin import BaseOrgAdmin, FileDisplayMixin, OwnershipDisplayMixin

from .models import (
    ParentLedger,
    Ledger,
    PartyDetailAccess,
    TallyConfig,
    TallyVendorBill,
    TallyVendorAnalyzedBill,
    TallyVendorAnalyzedProduct,
    TallyVendorConsolidatedProduct,
    TallyExpenseBill,
    TallyExpenseAnalyzedBill,
    TallyExpenseAnalyzedProduct,
    TallyExpenseConsolidatedProduct,
    TallyPaymentBill,
    TallyPaymentAnalyzedBill,
    TallySalesBill,
    TallySalesAnalyzedBill,
    TallySalesAnalyzedProduct,
    TallyReceiptBill,
    TallyReceiptAnalyzedBill,
    TallyReceiptAnalyzedProduct,
    TallyPaymentAnalyzedProduct,
    TallyPaymentConsolidatedProduct,
    StockItem
)
from .forms import TallyConfigForm


# ============================================================================
# Parent Ledger & Ledger Admin
# ============================================================================

@admin.register(ParentLedger)
class ParentLedgerAdmin(BaseOrgAdmin):
    """Admin interface for Tally Parent Ledgers."""
    
    list_display = ('parent', 'organization', 'created_at', 'updated_at')
    list_filter = (('organization', admin.RelatedOnlyFieldListFilter), 'created_at')
    search_fields = ('parent', 'organization__name')
    autocomplete_fields = ('organization',)
    readonly_fields = ('created_at', 'updated_at')
    date_hierarchy = 'created_at'
    list_per_page = 50


@admin.register(PartyDetailAccess)
class PartyDetailAccessAdmin(BaseOrgAdmin):
    """Who opened or changed a party's bank details. Read-only; the
    details themselves are deliberately not registered."""

    list_display = ('created_at', 'organization', 'party_name', 'user', 'action', 'fields')
    list_filter = ('action', 'created_at')
    search_fields = ('party_name', 'user__email')
    list_select_related = ('organization', 'user')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Ledger)
class LedgerAdmin(BaseOrgAdmin):
    """Admin interface for Tally Ledgers."""
    
    list_display = ('name', 'parent', 'master_id', 'alter_id', 'organization', 'created_at')
    # ``parent`` is shown per row; without the join that is one extra query
    # per ledger. (``organization`` is already joined by BaseOrgAdmin.)
    list_select_related = ('parent', 'organization')
    # Plain FK filters render one <option> per row of the target table —
    # on a real install that is every parent ledger and every org in the
    # sidebar on every page load. RelatedOnlyFieldListFilter narrows them
    # to values that actually occur in this table.
    list_filter = (
        ('organization', admin.RelatedOnlyFieldListFilter),
        ('parent', admin.RelatedOnlyFieldListFilter),
        'created_at',
    )
    search_fields = ('name', 'master_id', 'parent__parent', 'organization__name')
    autocomplete_fields = ('organization',)
    readonly_fields = ('created_at', 'updated_at')
    date_hierarchy = 'created_at'
    list_per_page = 50

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "parent":
            obj_id = request.resolver_match.kwargs.get('object_id')
            if obj_id:
                try:
                    ledger = Ledger.objects.get(pk=obj_id)
                    kwargs["queryset"] = ParentLedger.objects.filter(organization=ledger.organization)
                except Ledger.DoesNotExist:
                    pass
            else:
                org_id = request.GET.get('organization')
                if org_id:
                    kwargs["queryset"] = ParentLedger.objects.filter(organization_id=org_id)
                else:
                    kwargs["queryset"] = ParentLedger.objects.none()
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    class Media:
        js = ('admin/js/dependent_dropdown.js',)


# ============================================================================
# Tally Configuration Admin
# ============================================================================

@admin.register(TallyConfig)
class TallyConfigAdmin(BaseOrgAdmin):
    """Admin interface for Tally Configuration."""
    
    form = TallyConfigForm
    list_display = ('organization', 'display_mappings', 'display_parent_ledgers')
    list_filter = (('organization', admin.RelatedOnlyFieldListFilter),)
    search_fields = ('organization__name',)
    ordering = ('organization__name',)
    autocomplete_fields = ('organization',)
    list_per_page = 50

    fieldsets = (
        ('Organization', {
            'fields': ('organization',)
        }),
        ('Product Sync Settings', {
            'fields': ('tally_product_allow_sync',),
            'description': 'Configure whether product synchronization is allowed for this organization.'
        }),
        ('GST Parent Ledger Mappings', {
            'fields': ('igst_parents', 'cgst_parents', 'sgst_parents'),
            'description': 'Map parent ledgers for different GST types. These will be used for GST calculations and reporting.'
        }),
        ('Vendor & Chart of Accounts Mappings', {
            'fields': ('vendor_parents', 'chart_of_accounts_parents', 'chart_of_accounts_expense_parents'),
            'description': 'Map parent ledgers for vendor bills and chart of accounts.'
        }),
        ('TDS & Payment Mappings', {
            'fields': ('tds_parents', 'payment_parents'),
            'description': 'Map parent ledgers for TDS and payment transactions.'
        }),
        ('Round Off Mappings', {
            'fields': ('round_off_parents',),
            'description': 'Map parent ledgers (e.g. Indirect Expenses) used to source the Round Off ledger applied during Tally sync.'
        }),
    )

    def get_queryset(self, request):
        """Filter queryset based on user permissions and prefetch related data"""
        qs = super().get_queryset(request)
        return qs.prefetch_related(
            'igst_parents',
            'cgst_parents',
            'sgst_parents',
            'vendor_parents',
            'chart_of_accounts_parents',
            'chart_of_accounts_expense_parents',
            'tds_parents',
            'payment_parents',
            'round_off_parents',
        )

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path('get-parent-ledgers/', self.admin_site.admin_view(self.get_parent_ledgers),
                 name='tally_tallyconfig_get_parent_ledgers'),
        ]
        return custom_urls + urls

    def get_parent_ledgers(self, request):
        """AJAX endpoint to get parent ledgers for an organization"""
        org_id = request.GET.get('org_id')
        if org_id:
            parent_ledgers = ParentLedger.objects.filter(organization_id=org_id).values('id', 'parent')
            return JsonResponse({'parent_ledgers': list(parent_ledgers)})
        return JsonResponse({'parent_ledgers': []})

    def get_form(self, request, obj=None, **kwargs):
        """Use custom form and add JavaScript for dynamic updates"""
        form = super().get_form(request, obj, **kwargs)

        # Add organization to form initial data if creating new object
        if not obj and 'organization' in request.GET:
            form.base_fields['organization'].initial = request.GET['organization']

        # Add Media class for JavaScript
        class Media:
            js = ('admin/js/tally_simple_dropdown.js',)
            css = {
                'all': ('admin/css/tally_config.css',)
            }
        form.Media = Media

        return form

    def render_change_form(self, request, context, *args, **kwargs):
        """Add organization change URL to context for JavaScript"""
        context['get_parent_ledgers_url'] = reverse('admin:tally_tallyconfig_get_parent_ledgers')
        return super().render_change_form(request, context, *args, **kwargs)

    # The eight parent-ledger groups both summary columns report on, as
    # (attribute, short label). Kept in one place because the two columns
    # below and the prefetch in get_queryset have to agree: a group missing
    # from the prefetch silently costs two queries per row instead of
    # raising.
    _PARENT_GROUPS = (
        ("igst_parents", "IGST"),
        ("cgst_parents", "CGST"),
        ("sgst_parents", "SGST"),
        ("vendor_parents", "Vendors"),
        ("chart_of_accounts_parents", "COA"),
        ("chart_of_accounts_expense_parents", "Expense COA"),
        ("tds_parents", "TDS"),
        ("payment_parents", "Payment"),
    )

    def get_queryset(self, request):
        # Both list columns walk all eight M2Ms. Unprefetched that was eight
        # COUNT(*) queries plus six more SELECTs for every row on the page —
        # 20 queries per config, so a page of 50 orgs issued ~1000. Prefetched
        # it is eight queries for the whole page, and the counts come off the
        # already-loaded lists rather than from .count().
        return super().get_queryset(request).prefetch_related(
            *(name for name, _ in self._PARENT_GROUPS)
        )

    @admin.display(description="Configuration Summary")
    def display_mappings(self, obj):
        """How many parent ledgers are mapped in each group."""
        return format_html_join(
            mark_safe(" | "),
            "<strong>{}:</strong> {}",
            (
                (label, len(getattr(obj, name).all()))
                for name, label in self._PARENT_GROUPS
            ),
        )

    @admin.display(description="Parent Ledger Details")
    def display_parent_ledgers(self, obj):
        """The first few mapped ledger names per group.

        Was six copies of the same block, each ending in an f-string that
        dropped operator-entered ledger names straight into HTML unescaped,
        wrapped in a single-argument ``format_html`` — which Django 5.0
        removed outright.
        """
        rows = []
        for name, label in self._PARENT_GROUPS:
            parents = list(getattr(obj, name).all())
            if not parents:
                continue
            shown = ", ".join(p.parent or "—" for p in parents[:3])
            if len(parents) > 3:
                shown += f" (+{len(parents) - 3} more)"
            rows.append((label, shown))

        if not rows:
            return "No mappings configured"
        return format_html_join(
            mark_safe("<br>"), "<strong>{}:</strong> {}", rows,
        )

    class Media:
        js = ('admin/js/tally_dependent_dropdown.js',)


# ============================================================================
# Vendor Bill Related Admin
# ============================================================================
class TallyVendorAnalyzedProductInline(UnfoldTabularInline):
    """Inline admin for Vendor Analyzed Products."""
    
    model = TallyVendorAnalyzedProduct
    extra = 0
    fields = (
        'item_name', 'item_details', 'taxes', 'price', 'quantity', 'amount',
        'product_gst',
        'cgst', 'cgst_ledger',
        'sgst', 'sgst_ledger',
        'igst', 'igst_ledger',
    )
    readonly_fields = ('created_at', 'igst', 'cgst', 'sgst')
    autocomplete_fields = ('taxes', 'cgst_ledger', 'sgst_ledger', 'igst_ledger')


@admin.register(TallyVendorAnalyzedBill)
class TallyVendorAnalyzedBillAdmin(BaseOrgAdmin):
    """Admin interface for Vendor Analyzed Bills."""
    
    list_display = ('__str__', 'vendor', 'bill_no', 'bill_date', 'due_date', 'total', 'discount', 'gst_type', 'organization')
    
    # ``vendor`` is rendered for every row; organization is already
    
    # joined by BaseOrgAdmin. Without this each row costs an extra
    
    # query just to print the vendor's name.
    
    list_select_related = ('vendor', 'organization')
    list_filter = (('organization', admin.RelatedOnlyFieldListFilter), 'gst_type', 'created_at', 'bill_date')
    search_fields = ('bill_no', 'vendor__name', 'selected_bill__bill_munshi_name')
    inlines = [TallyVendorAnalyzedProductInline]
    autocomplete_fields = ('organization', 'vendor', 'selected_bill')
    readonly_fields = ('created_at',)
    date_hierarchy = 'created_at'
    list_per_page = 50

    fieldsets = (
        ('Bill Information', {
            'fields': ('selected_bill', 'vendor', 'bill_no', 'bill_date', 'due_date', 'note')
        }),
        ('GST Details', {
            'fields': ('gst_type', 'total', 'igst', 'igst_taxes', 'cgst', 'cgst_taxes', 'sgst', 'sgst_taxes')
        }),
        ('Discount Details', {
            'fields': ('discount', 'discount_taxes'),
            'description': 'Discount amount and associated ledger mapping.'
        }),
        ('Round Off', {
            'fields': ('round_off', 'round_off_taxes'),
            'description': 'Auto-computed during verify when |total − (subtotal + GST + cess + discount + freight)| < ₹1.'
        }),
        ('Metadata', {
            'fields': ('organization', 'created_at'),
            'classes': ('collapse',)
        }),
    )

    def get_queryset(self, request):
        """Optimize queryset with select_related."""
        qs = super().get_queryset(request)
        return qs.select_related('organization', 'vendor', 'selected_bill')


class _TallyBillAdminBase(FileDisplayMixin, OwnershipDisplayMixin, BaseOrgAdmin):
    """Shared base for TallyVendorBillAdmin and TallyExpenseBillAdmin."""
    
    list_display = (
        'bill_munshi_name', 'status', 'display_ownership', 'tally_synced', 
        'file_type', 'is_duplicate', 'is_processing', 'uploaded_by', 
        'organization', 'display_file', 'created_at'
    )
    # ``uploaded_by`` and ``organization`` as plain FK filters build one
    # <option> per row of those tables — every user and every org rendered
    # into the sidebar on each page load. RelatedOnlyFieldListFilter keeps
    # them to values that actually appear in this bill table.
    list_filter = (
        'status', 'bill_belong_your_org', 'tally_synced', 'file_type',
        'is_duplicate', 'is_processing',
        ('uploaded_by', admin.RelatedOnlyFieldListFilter),
        ('organization', admin.RelatedOnlyFieldListFilter),
        'created_at',
    )
    search_fields = (
        'bill_munshi_name', 'description', 'uploaded_by__username', 
        'uploaded_by__first_name', 'uploaded_by__last_name', 'organization__name'
    )
    readonly_fields = (
        'analysed_data', 'created_at', 'updated_at', 'duplicate_matched_bills', 'processing_error'
    )
    date_hierarchy = 'created_at'
    list_per_page = 50
    # BaseOrgAdmin already joins ``organization``; ``uploaded_by`` is also
    # shown per row and was costing one query each.
    list_select_related = ('uploaded_by', 'organization')
    autocomplete_fields = ('uploaded_by', 'organization')
    
    fieldsets = (
        ('Basic Information', {
            'fields': ('bill_munshi_name', 'file', 'file_type', 'status', 'description')
        }),
        ('Ownership & Sync', {
            'fields': ('bill_belong_your_org', 'tally_synced', 'process')
        }),
        ('Processing Status', {
            'fields': ('is_processing', 'processing_error', 'analysed_data')
        }),
        ('Duplicate Detection', {
            'fields': ('is_duplicate', 'duplicate_description', 'duplicate_score', 'duplicate_matched_bills'),
            'classes': ('collapse',)
        }),
        ('Metadata', {
            'fields': ('uploaded_by', 'organization', 'created_at', 'updated_at'),
            'classes': ('collapse',)
        }),
    )
    
    def get_queryset(self, request):
        """Optimize queryset with select_related."""
        qs = super().get_queryset(request)
        return qs.select_related('uploaded_by', 'organization')

    class Meta:
        abstract = True


@admin.register(TallyVendorBill)
class TallyVendorBillAdmin(_TallyBillAdminBase):
    """Admin interface for Tally Vendor Bills."""
    pass


@admin.register(TallyExpenseBill)
class TallyExpenseBillAdmin(_TallyBillAdminBase):
    """Admin interface for Tally Expense Bills."""
    pass


# ============================================================================
# Expense Bill Related Admin
# ============================================================================

class TallyExpenseAnalyzedProductInline(UnfoldTabularInline):
    """Inline admin for Expense Analyzed Products."""
    
    model = TallyExpenseAnalyzedProduct
    extra = 0
    fields = ('item_details', 'chart_of_accounts', 'amount', 'debit_or_credit')
    readonly_fields = ('created_at',)


@admin.register(TallyExpenseAnalyzedBill)
class TallyExpenseAnalyzedBillAdmin(BaseOrgAdmin):
    """Admin interface for Expense Analyzed Bills."""
    
    list_display = ('__str__', 'vendor', 'bill_no', 'bill_date', 'due_date', 'total', 'organization')
    
    # ``vendor`` is rendered for every row; organization is already
    
    # joined by BaseOrgAdmin. Without this each row costs an extra
    
    # query just to print the vendor's name.
    
    list_select_related = ('vendor', 'organization')
    list_filter = (('organization', admin.RelatedOnlyFieldListFilter), 'created_at', 'bill_date')
    search_fields = ('bill_no', 'vendor__name', 'selected_bill__bill_munshi_name', 'voucher')
    inlines = [TallyExpenseAnalyzedProductInline]
    autocomplete_fields = ('organization', 'vendor', 'selected_bill')
    readonly_fields = ('created_at',)
    date_hierarchy = 'created_at'
    list_per_page = 50

    fieldsets = (
        ('Bill Information', {
            'fields': ('selected_bill', 'vendor', 'voucher', 'bill_no', 'bill_date', 'due_date', 'note')
        }),
        ('GST Details', {
            'fields': ('total', 'igst', 'igst_taxes', 'cgst', 'cgst_taxes', 'sgst', 'sgst_taxes')
        }),
        ('TDS & Other Adjustments', {
            'fields': ('tds', 'tds_taxes', 'other_adjustment', 'other_adjustment_taxes')
        }),
        ('Round Off', {
            'fields': ('round_off', 'round_off_taxes', 'round_off_debit_or_credit'),
            'description': 'Auto-computed during verify when |DR − CR| < ₹1. Side is set automatically to balance the journal entry.'
        }),
        ('Metadata', {
            'fields': ('organization', 'created_at'),
            'classes': ('collapse',)
        }),
    )

    def get_queryset(self, request):
        """Optimize queryset with select_related."""
        qs = super().get_queryset(request)
        return qs.select_related('organization', 'vendor', 'selected_bill')


# ============================================================================
# Consolidated Products Admin
# ============================================================================

@admin.register(TallyVendorConsolidatedProduct)
class TallyVendorConsolidatedProductAdmin(BaseOrgAdmin):
    """Admin interface for Vendor Consolidated Products."""
    
    list_display = ('vendor_bill_name', 'item_name_short', 'amount', 'product_gst', 'original_items_count', 'organization', 'created_at')
    list_filter = (('organization', admin.RelatedOnlyFieldListFilter), 'product_gst', 'created_at')
    search_fields = ('item_name', 'item_details', 'vendor_bill_analyzed__selected_bill__bill_munshi_name', 'organization__name')
    readonly_fields = ('igst', 'cgst', 'sgst', 'created_at', 'updated_at')
    date_hierarchy = 'created_at'
    list_per_page = 50
    autocomplete_fields = ('organization', 'vendor_bill_analyzed', 'taxes')
    
    fieldsets = (
        ('Bill Information', {
            'fields': ('vendor_bill_analyzed', 'organization')
        }),
        ('Item Details', {
            'fields': ('item_name', 'item_details', 'taxes')
        }),
        ('Financial Details', {
            'fields': ('price', 'quantity', 'amount', 'product_gst')
        }),
        ('GST Breakdown', {
            'fields': ('igst', 'cgst', 'sgst'),
            'classes': ('collapse',)
        }),
        ('Consolidation Metadata', {
            'fields': ('original_items_count', 'consolidation_notes')
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',)
        }),
    )
    
    @admin.display(description='Vendor Bill', ordering='vendor_bill_analyzed__selected_bill__bill_munshi_name')
    def vendor_bill_name(self, obj):
        """Display vendor bill name."""
        if obj.vendor_bill_analyzed and obj.vendor_bill_analyzed.selected_bill:
            return obj.vendor_bill_analyzed.selected_bill.bill_munshi_name
        return 'N/A'
    
    @admin.display(description='Item Name')
    def item_name_short(self, obj):
        """Display shortened item name."""
        if obj.item_name:
            return obj.item_name[:50] + '...' if len(obj.item_name) > 50 else obj.item_name
        return 'N/A'
    
    def get_queryset(self, request):
        """Optimize queryset with select_related."""
        qs = super().get_queryset(request)
        return qs.select_related('organization', 'vendor_bill_analyzed', 'vendor_bill_analyzed__selected_bill')


@admin.register(TallyExpenseConsolidatedProduct)
class TallyExpenseConsolidatedProductAdmin(BaseOrgAdmin):
    """Admin interface for Expense Consolidated Products."""
    
    list_display = (
        'expense_bill_name', 'item_details_short', 'amount', 'debit_or_credit', 
        'original_entries_count', 'organization', 'created_at'
    )
    list_filter = (('organization', admin.RelatedOnlyFieldListFilter), 'debit_or_credit', 'created_at')
    search_fields = ('item_details', 'expense_bill__selected_bill__bill_munshi_name', 'organization__name')
    readonly_fields = ('created_at', 'updated_at')
    date_hierarchy = 'created_at'
    list_per_page = 50
    autocomplete_fields = ('organization', 'expense_bill', 'chart_of_accounts')
    
    fieldsets = (
        ('Bill Information', {
            'fields': ('expense_bill', 'organization')
        }),
        ('Item Details', {
            'fields': ('item_details', 'chart_of_accounts', 'debit_or_credit')
        }),
        ('Financial Details', {
            'fields': ('amount',)
        }),
        ('Consolidation Metadata', {
            'fields': ('original_entries_count', 'consolidation_notes')
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',)
        }),
    )
    
    @admin.display(description='Expense Bill', ordering='expense_bill__selected_bill__bill_munshi_name')
    def expense_bill_name(self, obj):
        """Display expense bill name."""
        if obj.expense_bill and obj.expense_bill.selected_bill:
            return obj.expense_bill.selected_bill.bill_munshi_name
        return 'N/A'
    
    @admin.display(description='Item Details')
    def item_details_short(self, obj):
        """Display shortened item details."""
        if obj.item_details:
            return obj.item_details[:50] + '...' if len(obj.item_details) > 50 else obj.item_details
        return 'N/A'
    
    def get_queryset(self, request):
        """Optimize queryset with select_related."""
        qs = super().get_queryset(request)
        return qs.select_related('organization', 'expense_bill', 'expense_bill__selected_bill')


# ============================================================================
# Stock Item Admin
# ============================================================================

@admin.register(StockItem)
class StockItemAdmin(BaseOrgAdmin):
    """Admin interface for Tally Stock Items."""
    
    list_display = ('name', 'parent', 'unit', 'category', 'organization', 'created_at')
    list_filter = (('organization', admin.RelatedOnlyFieldListFilter), 'category', 'gst_applicable', 'created_at')
    search_fields = ('name', 'item_code', 'alias', 'organization__name')
    readonly_fields = ('created_at', 'updated_at')
    date_hierarchy = 'created_at'
    list_per_page = 50
    autocomplete_fields = ('organization',)
    
    fieldsets = (
        ('Basic Information', {
            'fields': ('name', 'item_code', 'alias', 'parent', 'category')
        }),
        ('Unit & GST', {
            'fields': ('unit', 'gst_applicable')
        }),
        ('Metadata', {
            'fields': ('organization', 'created_at', 'updated_at'),
            'classes': ('collapse',)
        }),
    )


# ============================================================================
# Tally Setup Step Admin (admin-managed setup guide shown on /tally/account-info)
# ============================================================================

from .models import TallySetupStep


@admin.register(TallySetupStep)
class TallySetupStepAdmin(UnfoldModelAdmin):
    """
    Manage the Tally setup walkthrough that appears on the Account Info page.
    """

    list_display = (
        "step_number",
        "title",
        "image_thumb",
        "is_active",
        "order",
        "updated_at",
    )
    list_display_links = ("step_number", "title")
    list_filter = ("is_active",)
    search_fields = ("title", "description", "image_alt")
    list_editable = ("is_active", "order")
    ordering = ("step_number", "order")
    list_per_page = 50
    readonly_fields = ("id", "created_at", "updated_at", "image_thumb_large")

    fieldsets = (
        ("Step content", {
            "fields": ("step_number", "title", "description"),
        }),
        ("Image", {
            "fields": ("image", "image_alt", "image_thumb_large"),
        }),
        ("Display options", {
            "fields": ("order", "is_active"),
        }),
        ("Metadata", {
            "fields": ("id", "created_at", "updated_at"),
            "classes": ("collapse",),
        }),
    )

    def image_thumb(self, obj):
        if obj.image:
            return format_html(
                '<img src="{}" style="height:36px;width:auto;border-radius:4px;'
                'box-shadow:0 0 0 1px rgba(15,23,42,.08);" alt="" />',
                obj.image.url,
            )
        return "—"
    image_thumb.short_description = "Preview"

    def image_thumb_large(self, obj):
        if obj.image:
            return format_html(
                '<img src="{}" style="max-height:240px;max-width:100%;border-radius:8px;'
                'box-shadow:0 1px 4px rgba(15,23,42,.12);" alt="" />',
                obj.image.url,
            )
        return mark_safe("<em>No image uploaded.</em>")
    image_thumb_large.short_description = "Image preview"


# ============================================================================
# Tally TCP Release Admin (admin-managed TCP file served to users)
# ============================================================================

from .models import TallyTcpRelease


@admin.register(TallyTcpRelease)
class TallyTcpReleaseAdmin(UnfoldModelAdmin):
    """
    Manage Tally TCP releases. Whichever release is marked 'is_active'
    is served to users on the Tally Account Info page.
    """

    list_display = (
        "version",
        "is_active",
        "file_link",
        "uploaded_by",
        "created_at",
        "updated_at",
    )
    list_display_links = ("version",)
    list_select_related = ("uploaded_by",)
    list_filter = ("is_active",)
    search_fields = ("version", "notes", "uploaded_by__email", "uploaded_by__full_name")
    list_editable = ("is_active",)
    ordering = ("-created_at",)
    readonly_fields = ("id", "uploaded_by", "created_at", "updated_at", "file_link")
    list_per_page = 50

    fieldsets = (
        ("Release", {
            "fields": ("version", "file", "file_link", "notes"),
        }),
        ("Status", {
            "fields": ("is_active",),
            "description": (
                "Only one TCP release should be active at any time. "
                "Saving a release with this box checked will automatically deactivate the others."
            ),
        }),
        ("Metadata", {
            "fields": ("id", "uploaded_by", "created_at", "updated_at"),
            "classes": ("collapse",),
        }),
    )

    def save_model(self, request, obj, form, change):
        # Track who uploaded a release (only on first save)
        if not change and not obj.uploaded_by_id:
            obj.uploaded_by = request.user
        super().save_model(request, obj, form, change)

    def file_link(self, obj):
        if obj.file:
            return format_html(
                '<a href="{}" target="_blank" rel="noopener" '
                'style="display:inline-flex;align-items:center;gap:.4rem;'
                'padding:.25rem .6rem;border-radius:6px;'
                'background:#eff6ff;color:#1d4ed8;'
                'font-weight:600;font-size:.8rem;text-decoration:none;'
                'border:1px solid #dbeafe;">'
                '↓ Download {}</a>',
                obj.file.url,
                obj.version,
            )
        return "—"
    file_link.short_description = "TCP file"


# ============================================================================
# GST Rate → Ledger Mapping Admin
# ============================================================================

from .models import GstRateLedgerMapping


@admin.register(GstRateLedgerMapping)
class GstRateLedgerMappingAdmin(BaseOrgAdmin):
    """Per-organization GST rate → CGST/SGST/IGST ledger mapping."""

    list_display = ("organization", "rate", "cgst_ledger", "sgst_ledger", "igst_ledger", "updated_at")
    # Three ledger FKs per row — four extra queries each without this.
    list_select_related = ("organization", "cgst_ledger", "sgst_ledger", "igst_ledger")
    list_filter = (("organization", admin.RelatedOnlyFieldListFilter), "rate")
    search_fields = (
        "organization__name",
        "cgst_ledger__name",
        "sgst_ledger__name",
        "igst_ledger__name",
    )
    autocomplete_fields = ("cgst_ledger", "sgst_ledger", "igst_ledger")
    ordering = ("organization", "rate")


# ============================================================================
# Payment Voucher Admin
# ============================================================================

@admin.register(TallyPaymentBill)
class TallyPaymentBillAdmin(_TallyBillAdminBase):
    """Admin interface for Tally Payment Vouchers."""
    pass


class TallyPaymentAnalyzedProductInline(UnfoldTabularInline):
    model = TallyPaymentAnalyzedProduct
    extra = 0
    fields = ("item_details", "chart_of_accounts", "amount", "debit_or_credit")
    readonly_fields = ("created_at",)


@admin.register(TallyPaymentAnalyzedBill)
class TallyPaymentAnalyzedBillAdmin(BaseOrgAdmin):
    list_display = ("__str__", "vendor", "bill_no", "bill_date", "due_date", "total", "organization")
    # ``vendor`` is rendered for every row; organization is already
    # joined by BaseOrgAdmin. Without this each row costs an extra
    # query just to print the vendor's name.
    list_select_related = ('vendor', 'organization')
    list_filter = (("organization", admin.RelatedOnlyFieldListFilter), "created_at", "bill_date")
    search_fields = ("bill_no", "vendor__name", "selected_bill__bill_munshi_name", "voucher")
    inlines = [TallyPaymentAnalyzedProductInline]
    autocomplete_fields = ("organization", "vendor", "selected_bill")
    readonly_fields = ("created_at",)
    date_hierarchy = "created_at"
    list_per_page = 50

    fieldsets = (
        ("Voucher Information", {
            "fields": ("selected_bill", "vendor", "voucher", "bill_no", "bill_date", "due_date", "note"),
        }),
        ("GST Details", {
            "fields": ("total", "igst", "igst_taxes", "cgst", "cgst_taxes", "sgst", "sgst_taxes"),
        }),
        ("TDS & Other Adjustments", {
            "fields": ("tds", "tds_taxes", "other_adjustment", "other_adjustment_taxes"),
        }),
        ("Round Off", {
            "fields": ("round_off", "round_off_taxes", "round_off_debit_or_credit"),
            "description": "Auto-computed during verify when |DR − CR| < ₹1.",
        }),
        ("Metadata", {
            "fields": ("organization", "created_at"),
            "classes": ("collapse",),
        }),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "organization", "vendor", "selected_bill",
        )


@admin.register(TallyPaymentConsolidatedProduct)
class TallyPaymentConsolidatedProductAdmin(BaseOrgAdmin):
    list_display = (
        "payment_bill_name", "item_details_short", "amount", "debit_or_credit",
        "original_entries_count", "organization", "created_at",
    )
    list_filter = (("organization", admin.RelatedOnlyFieldListFilter), "debit_or_credit", "created_at")
    search_fields = ("item_details", "payment_bill__selected_bill__bill_munshi_name", "organization__name")
    readonly_fields = ("created_at", "updated_at")
    date_hierarchy = "created_at"
    list_per_page = 50
    autocomplete_fields = ("organization", "payment_bill", "chart_of_accounts")

    @admin.display(description="Payment Voucher", ordering="payment_bill__selected_bill__bill_munshi_name")
    def payment_bill_name(self, obj):
        if obj.payment_bill and obj.payment_bill.selected_bill:
            return obj.payment_bill.selected_bill.bill_munshi_name
        return "N/A"

    @admin.display(description="Item Details")
    def item_details_short(self, obj):
        if obj.item_details:
            return obj.item_details[:50] + "..." if len(obj.item_details) > 50 else obj.item_details
        return "N/A"

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "organization", "payment_bill", "payment_bill__selected_bill",
        )


# ============================================================================
# Sales Vouchers
# ============================================================================

@admin.register(TallySalesBill)
class TallySalesBillAdmin(_TallyBillAdminBase):
    """Admin interface for Tally Sales Invoices."""
    pass


class TallySalesAnalyzedProductInline(UnfoldTabularInline):
    model = TallySalesAnalyzedProduct
    extra = 0
    fields = ("item_name", "taxes", "price", "quantity", "amount", "product_gst")
    readonly_fields = ("created_at",)


@admin.register(TallySalesAnalyzedBill)
class TallySalesAnalyzedBillAdmin(BaseOrgAdmin):
    list_display = ("__str__", "customer", "bill_no", "bill_date", "due_date", "total", "organization")
    # ``customer`` is printed on every row; without the join each row
    # costs an extra query just to render the party's name.
    list_select_related = ("customer", "organization")
    list_filter = (("organization", admin.RelatedOnlyFieldListFilter), "created_at", "bill_date")
    search_fields = ("bill_no", "customer__name", "selected_bill__bill_munshi_name")
    inlines = [TallySalesAnalyzedProductInline]
    autocomplete_fields = ("organization", "customer", "selected_bill")
    readonly_fields = ("created_at",)
    date_hierarchy = "created_at"
    list_per_page = 50


# ============================================================================
# Receipt Vouchers
# ============================================================================

@admin.register(TallyReceiptBill)
class TallyReceiptBillAdmin(_TallyBillAdminBase):
    """Admin interface for Tally Receipt Vouchers."""
    pass


class TallyReceiptAnalyzedProductInline(UnfoldTabularInline):
    model = TallyReceiptAnalyzedProduct
    extra = 0
    fields = ("item_details", "chart_of_accounts", "amount", "debit_or_credit")
    readonly_fields = ("created_at",)


@admin.register(TallyReceiptAnalyzedBill)
class TallyReceiptAnalyzedBillAdmin(BaseOrgAdmin):
    list_display = ("__str__", "customer", "bill_no", "bill_date", "total", "organization")
    list_select_related = ("customer", "organization")
    list_filter = (("organization", admin.RelatedOnlyFieldListFilter), "created_at", "bill_date")
    search_fields = ("bill_no", "customer__name", "selected_bill__bill_munshi_name", "voucher")
    inlines = [TallyReceiptAnalyzedProductInline]
    autocomplete_fields = ("organization", "customer", "selected_bill")
    readonly_fields = ("created_at",)
    date_hierarchy = "created_at"
    list_per_page = 50


# ============================================================================
# App Release Admin (Correction 26 — client app download beside the TCP)
# ============================================================================

from .models import AppRelease


@admin.register(AppRelease)
class AppReleaseAdmin(UnfoldModelAdmin):
    """Manage the downloadable client app offered on the Account Info page."""

    list_display = ("platform", "version", "is_active", "target", "uploaded_by", "created_at")
    list_display_links = ("version",)
    list_select_related = ("uploaded_by",)
    list_filter = ("platform", "is_active")
    search_fields = ("version", "notes", "url", "uploaded_by__email")
    list_editable = ("is_active",)
    ordering = ("platform", "-created_at")
    readonly_fields = ("id", "uploaded_by", "created_at", "updated_at")
    list_per_page = 50

    fieldsets = (
        ("Release", {
            "fields": ("platform", "version", "file", "url", "notes"),
            "description": "Upload a build, or leave the file empty and give a store URL.",
        }),
        ("Status", {
            "fields": ("is_active",),
            "description": "One active release per platform; saving this one deactivates the others.",
        }),
        ("Metadata", {"fields": ("id", "uploaded_by", "created_at", "updated_at"), "classes": ("collapse",)}),
    )

    @admin.display(description="Download")
    def target(self, obj):
        url = obj.download_url()
        if not url:
            return "—"
        label = "file" if obj.file else "external link"
        return format_html('<a href="{}" target="_blank" rel="noopener">{}</a>', url, label)

    def save_model(self, request, obj, form, change):
        if not change and not obj.uploaded_by:
            obj.uploaded_by = request.user
        super().save_model(request, obj, form, change)
