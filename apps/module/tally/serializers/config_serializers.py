from rest_framework import serializers
from drf_spectacular.utils import extend_schema_field
from typing import List
from ..models import TallyConfig, ParentLedger, GstRateLedgerMapping, Ledger


class GstRateLedgerMappingSerializer(serializers.ModelSerializer):
    """Per-org GST rate → CGST/SGST/IGST ledger mapping.

    FKs are declared explicitly (PrimaryKeyRelatedField) rather than
    left to ModelSerializer auto-introspection — certain DRF releases
    throw "TypeError: cannot unpack non-iterable ForeignKey object"
    when auto-building a relational field on some FK graphs. Explicit
    declarations produce the identical wire shape without hitting the
    buggy code path.
    """
    cgst_ledger = serializers.PrimaryKeyRelatedField(
        queryset=Ledger.objects.all(), allow_null=True, required=False,
    )
    sgst_ledger = serializers.PrimaryKeyRelatedField(
        queryset=Ledger.objects.all(), allow_null=True, required=False,
    )
    igst_ledger = serializers.PrimaryKeyRelatedField(
        queryset=Ledger.objects.all(), allow_null=True, required=False,
    )
    cgst_output_ledger = serializers.PrimaryKeyRelatedField(
        queryset=Ledger.objects.all(), allow_null=True, required=False,
    )
    sgst_output_ledger = serializers.PrimaryKeyRelatedField(
        queryset=Ledger.objects.all(), allow_null=True, required=False,
    )
    igst_output_ledger = serializers.PrimaryKeyRelatedField(
        queryset=Ledger.objects.all(), allow_null=True, required=False,
    )
    cgst_ledger_name = serializers.CharField(source='cgst_ledger.name', read_only=True)
    sgst_ledger_name = serializers.CharField(source='sgst_ledger.name', read_only=True)
    igst_ledger_name = serializers.CharField(source='igst_ledger.name', read_only=True)
    cgst_output_ledger_name = serializers.CharField(
        source='cgst_output_ledger.name', read_only=True)
    sgst_output_ledger_name = serializers.CharField(
        source='sgst_output_ledger.name', read_only=True)
    igst_output_ledger_name = serializers.CharField(
        source='igst_output_ledger.name', read_only=True)

    class Meta:
        model = GstRateLedgerMapping
        fields = [
            'id', 'rate',
            # Input = tax paid on a purchase. Output = tax charged on a sale.
            'cgst_ledger', 'cgst_ledger_name',
            'sgst_ledger', 'sgst_ledger_name',
            'igst_ledger', 'igst_ledger_name',
            'cgst_output_ledger', 'cgst_output_ledger_name',
            'sgst_output_ledger', 'sgst_output_ledger_name',
            'igst_output_ledger', 'igst_output_ledger_name',
            'created_at', 'updated_at',
        ]
        read_only_fields = [
            'id', 'created_at', 'updated_at',
            'cgst_ledger_name', 'sgst_ledger_name', 'igst_ledger_name',
            'cgst_output_ledger_name', 'sgst_output_ledger_name',
            'igst_output_ledger_name',
        ]


def _parent_group_field_names():
    """Every ParentLedger many-to-many on TallyConfig."""
    return [
        field.name
        for field in TallyConfig._meta.many_to_many
        if field.related_model is ParentLedger
    ]


def _scope(field, queryset):
    """Point a related field at *queryset*, through its child when many."""
    child = getattr(field, "child_relation", None)
    if child is not None:
        child.queryset = queryset
    field.queryset = queryset


class TallyConfigSerializer(serializers.ModelSerializer):
    # Use PrimaryKeyRelatedField for ManyToMany relationships to avoid serialization issues
    #
    # The combined groups the client asked for: one GST group in place of
    # the three per-tax ones, one Purchase & Expense group in place of
    # two, and the Journal entry's own two. The groups they replace are
    # still written and read, so a configuration saved before this change
    # keeps working until the operator re-saves.
    gst_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    purchase_expense_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    adhoc_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    balance_sheet_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    igst_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),  # Will be set in __init__
        required=False
    )
    cgst_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    sgst_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    vendor_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    customer_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    sales_coa_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    receipt_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    rcm_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    chart_of_accounts_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    chart_of_accounts_expense_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    tds_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    payment_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    round_off_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    cess_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    discount_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )
    freight_parents = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ParentLedger.objects.none(),
        required=False
    )

    # Direct Ledger FKs for the Additional Adjustments Mapping — one
    # concrete Ledger row per adjustment type (source of truth on verify).
    cess_ledger = serializers.PrimaryKeyRelatedField(
        queryset=Ledger.objects.none(), required=False, allow_null=True,
    )
    discount_ledger = serializers.PrimaryKeyRelatedField(
        queryset=Ledger.objects.none(), required=False, allow_null=True,
    )
    freight_ledger = serializers.PrimaryKeyRelatedField(
        queryset=Ledger.objects.none(), required=False, allow_null=True,
    )
    round_off_ledger = serializers.PrimaryKeyRelatedField(
        queryset=Ledger.objects.none(), required=False, allow_null=True,
    )
    tds_ledger = serializers.PrimaryKeyRelatedField(
        queryset=Ledger.objects.none(), required=False, allow_null=True,
    )
    # The sales-side twins. The five above stay the purchase side.
    cess_ledger_sales = serializers.PrimaryKeyRelatedField(
        queryset=Ledger.objects.none(), required=False, allow_null=True,
    )
    discount_ledger_sales = serializers.PrimaryKeyRelatedField(
        queryset=Ledger.objects.none(), required=False, allow_null=True,
    )
    freight_ledger_sales = serializers.PrimaryKeyRelatedField(
        queryset=Ledger.objects.none(), required=False, allow_null=True,
    )
    round_off_ledger_sales = serializers.PrimaryKeyRelatedField(
        queryset=Ledger.objects.none(), required=False, allow_null=True,
    )
    tds_ledger_sales = serializers.PrimaryKeyRelatedField(
        queryset=Ledger.objects.none(), required=False, allow_null=True,
    )
    cess_ledger_name = serializers.CharField(source='cess_ledger.name', read_only=True)
    discount_ledger_name = serializers.CharField(source='discount_ledger.name', read_only=True)
    freight_ledger_name = serializers.CharField(source='freight_ledger.name', read_only=True)
    round_off_ledger_name = serializers.CharField(source='round_off_ledger.name', read_only=True)
    tds_ledger_name = serializers.CharField(source='tds_ledger.name', read_only=True)
    cess_ledger_sales_name = serializers.CharField(
        source='cess_ledger_sales.name', read_only=True)
    discount_ledger_sales_name = serializers.CharField(
        source='discount_ledger_sales.name', read_only=True)
    freight_ledger_sales_name = serializers.CharField(
        source='freight_ledger_sales.name', read_only=True)
    round_off_ledger_sales_name = serializers.CharField(
        source='round_off_ledger_sales.name', read_only=True)
    tds_ledger_sales_name = serializers.CharField(
        source='tds_ledger_sales.name', read_only=True)

    # Read-only fields for displaying parent ledger names in response
    gst_parent_names = serializers.SerializerMethodField()
    purchase_expense_parent_names = serializers.SerializerMethodField()
    adhoc_parent_names = serializers.SerializerMethodField()
    balance_sheet_parent_names = serializers.SerializerMethodField()
    igst_parent_names = serializers.SerializerMethodField()
    cgst_parent_names = serializers.SerializerMethodField()
    sgst_parent_names = serializers.SerializerMethodField()
    vendor_parent_names = serializers.SerializerMethodField()
    customer_parent_names = serializers.SerializerMethodField()
    sales_coa_parent_names = serializers.SerializerMethodField()
    receipt_parent_names = serializers.SerializerMethodField()
    rcm_parent_names = serializers.SerializerMethodField()
    coa_parent_names = serializers.SerializerMethodField()
    expense_coa_parent_names = serializers.SerializerMethodField()
    tds_parent_names = serializers.SerializerMethodField()
    payment_parent_names = serializers.SerializerMethodField()
    round_off_parent_names = serializers.SerializerMethodField()
    cess_parent_names = serializers.SerializerMethodField()
    discount_parent_names = serializers.SerializerMethodField()
    freight_parent_names = serializers.SerializerMethodField()

    def _resolve_organization(self):
        """Organisation whose ledgers this config may reference.

        ``request.user.organization`` does not exist on the User model, so
        the previous lookup always produced an empty queryset and every
        write naming a parent ledger failed with "object does not exist".
        """
        if self.instance is not None and getattr(self.instance, 'organization', None):
            return self.instance.organization
        org = (self.context or {}).get('organization')
        if org is not None:
            return org
        request = (self.context or {}).get('request')
        if request is not None:
            org = getattr(request, 'organization', None)
            if org is not None:
                return org
            user = getattr(request, 'user', None)
            membership = (
                user.memberships.filter(is_active=True).first()
                if user is not None and user.is_authenticated
                else None
            )
            if membership:
                return membership.organization
        return None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        organization = self._resolve_organization()
        org_queryset = (
            ParentLedger.objects.filter(organization=organization)
            if organization is not None
            else ParentLedger.objects.none()
        )

        # Every ParentLedger group on the model, derived rather than
        # listed: a hand-written copy of these names is what dropped
        # four groups once already.
        #
        # ``many=True`` wraps the field in a ManyRelatedField, and it is
        # the child that validates a pk. Assigning to the wrapper left
        # the child on the empty queryset it was declared with, so every
        # write through this serializer answered "object does not
        # exist". Nothing caught it because the setup page saves through
        # the config/save view, which does not use this serializer.
        for field_name in _parent_group_field_names():
            field = self.fields.get(field_name)
            if field is None:
                continue
            _scope(field, org_queryset)

        # New adjustment FKs pick from the org's full Chart of Accounts.
        ledger_qs = (
            Ledger.objects.filter(organization=organization)
            if organization is not None
            else Ledger.objects.none()
        )
        for field_name in ('cess_ledger', 'discount_ledger', 'freight_ledger',
                           'round_off_ledger', 'tds_ledger',
                           'cess_ledger_sales', 'discount_ledger_sales',
                           'freight_ledger_sales', 'round_off_ledger_sales',
                           'tds_ledger_sales'):
            field = self.fields.get(field_name)
            if field is not None:
                _scope(field, ledger_qs)

    class Meta:
        model = TallyConfig
        fields = [
            'id',
            'tally_product_allow_sync',
            # ManyToMany fields - now properly handled with PrimaryKeyRelatedField
            'gst_parents', 'purchase_expense_parents',
            'adhoc_parents', 'balance_sheet_parents',
            'igst_parents', 'cgst_parents', 'sgst_parents',
            'vendor_parents', 'chart_of_accounts_parents', 'chart_of_accounts_expense_parents',
            'tds_parents', 'payment_parents',
            'round_off_parents', 'cess_parents', 'discount_parents', 'freight_parents',
            'customer_parents', 'sales_coa_parents', 'receipt_parents', 'rcm_parents',
            # Direct Ledger FKs for Additional Adjustments Mapping
            'cess_ledger', 'discount_ledger', 'freight_ledger', 'round_off_ledger', 'tds_ledger',
            'cess_ledger_name', 'discount_ledger_name', 'freight_ledger_name',
            'round_off_ledger_name', 'tds_ledger_name',
            'cess_ledger_sales', 'discount_ledger_sales', 'freight_ledger_sales',
            'round_off_ledger_sales', 'tds_ledger_sales',
            'cess_ledger_sales_name', 'discount_ledger_sales_name',
            'freight_ledger_sales_name', 'round_off_ledger_sales_name',
            'tds_ledger_sales_name',
            # Read-only name fields for output
            'gst_parent_names', 'purchase_expense_parent_names',
            'adhoc_parent_names', 'balance_sheet_parent_names',
            'igst_parent_names', 'cgst_parent_names', 'sgst_parent_names',
            'vendor_parent_names', 'coa_parent_names', 'expense_coa_parent_names',
            'tds_parent_names', 'payment_parent_names',
            'round_off_parent_names', 'cess_parent_names', 'discount_parent_names', 'freight_parent_names',
            'customer_parent_names', 'sales_coa_parent_names', 'receipt_parent_names',
            'rcm_parent_names',
        ]
        read_only_fields = ['id', 'igst_parent_names', 'cgst_parent_names', 'sgst_parent_names',
                           'vendor_parent_names', 'coa_parent_names', 'expense_coa_parent_names',
                           'tds_parent_names', 'payment_parent_names',
                           'round_off_parent_names', 'cess_parent_names', 'discount_parent_names',
                           'freight_parent_names',
                           'customer_parent_names', 'sales_coa_parent_names', 'receipt_parent_names',
                           'rcm_parent_names',
                           'cess_ledger_name', 'discount_ledger_name', 'freight_ledger_name',
                           'round_off_ledger_name', 'tds_ledger_name',
                           'cess_ledger_sales_name', 'discount_ledger_sales_name',
                           'freight_ledger_sales_name', 'round_off_ledger_sales_name',
                           'tds_ledger_sales_name']

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_gst_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.gst_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_purchase_expense_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.purchase_expense_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_adhoc_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.adhoc_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_balance_sheet_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.balance_sheet_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_igst_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.igst_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_cgst_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.cgst_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_sgst_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.sgst_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_vendor_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.vendor_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_coa_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.chart_of_accounts_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_expense_coa_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.chart_of_accounts_expense_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_tds_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.tds_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_payment_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.payment_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_round_off_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.round_off_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_cess_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.cess_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_discount_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.discount_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_freight_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.freight_parents.all()]


    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_customer_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.customer_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_sales_coa_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.sales_coa_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_receipt_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.receipt_parents.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_rcm_parent_names(self, obj) -> List[str]:
        return [parent.parent for parent in obj.rcm_parents.all()]
