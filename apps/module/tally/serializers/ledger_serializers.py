from rest_framework import serializers
from ..models import Ledger, ParentLedger, StockItem


class ParentLedgerSerializer(serializers.ModelSerializer):
    class Meta:
        model = ParentLedger
        fields = ['id', 'parent', 'nature', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']


class LedgerSerializer(serializers.ModelSerializer):
    # Declared explicitly rather than left to DRF's automatic relational
    # introspection. Mirrors the model exactly (``parent`` is a required,
    # non-null FK to ParentLedger) and keeps this serializer independent
    # of ``model_meta`` field-info introspection — see
    # apps/common/drf_patches.py for the bug that made that matter.
    parent = serializers.PrimaryKeyRelatedField(
        queryset=ParentLedger.objects.all(),
    )
    parent_name = serializers.CharField(source='parent.parent', read_only=True)

    class Meta:
        model = Ledger
        fields = [
            'id', 'master_id', 'alter_id', 'name', 'parent', 'parent_name',
            'alias', 'opening_balance', 'gst_in', 'company',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'parent_name']

    def to_representation(self, instance):
        """Customize the output format to match the expected response"""
        data = super().to_representation(instance)
        # Add parent name for easier consumption
        if instance.parent:
            data['parent_name'] = instance.parent.parent
        return data


class LedgerBulkCreateSerializer(serializers.Serializer):
    """
    Serializer for bulk creating ledgers from Tally data format
    Expected format: {"LEDGER": [{"Master_Id": "...", "Name": "...", ...}, ...]}
    """
    LEDGER = serializers.ListField(
        child=serializers.DictField(),
        help_text="List of ledger objects to create"
    )

    def validate_LEDGER(self, value):
        """Validate the LEDGER list format"""
        if not value:
            raise serializers.ValidationError("LEDGER list cannot be empty")

        required_fields = ['Name']  # At minimum, we need a name
        for idx, ledger_data in enumerate(value):
            for field in required_fields:
                if field not in ledger_data or not ledger_data[field]:
                    raise serializers.ValidationError(
                        f"Ledger at index {idx} is missing required field: {field}"
                    )

        return value


class StockItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = StockItem
        fields = [
            'id', 'master_id', 'alter_id', 'name', 'parent', 'unit',
            'category', 'gst_applicable', 'item_code', 'alias', 'company',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class StockItemBulkCreateSerializer(serializers.Serializer):
    """
    Serializer for bulk creation of stock items from Tally data format.
    Expects: {"STOCKITEM": [{"Name": "...", "Master_Id": "...", ...}, ...]}
    """
    STOCKITEM = StockItemSerializer(many=True)


def party_default_fields(row):
    """The five ``default_*`` keys the chart-of-accounts page reads.

    One shape for both the ledger list and the set-default endpoint, so
    a row and a cleared row describe themselves the same way. All five
    are null when the party has no default.
    """
    if row is None:
        return {
            "default_ledger_id": None,
            "default_ledger_name": None,
            "default_item_id": None,
            "default_item_name": None,
            "default_source": None,
        }
    return {
        "default_ledger_id": str(row.ledger_id) if row.ledger_id else None,
        "default_ledger_name": row.ledger.name if row.ledger_id else None,
        "default_item_id": str(row.stock_item_id) if row.stock_item_id else None,
        "default_item_name": row.stock_item.name if row.stock_item_id else None,
        "default_source": row.source,
    }
