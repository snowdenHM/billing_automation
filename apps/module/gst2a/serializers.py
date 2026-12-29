from rest_framework import serializers

from .models import Gst2AImport, Gst2ARow


class LedgerRefSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True)


class Gst2ARowSerializer(serializers.ModelSerializer):
    vendor_ledger_name = serializers.CharField(source="vendor_ledger.name", default=None, read_only=True)
    expense_ledger_name = serializers.CharField(source="expense_ledger.name", default=None, read_only=True)
    igst_ledger_name = serializers.CharField(source="igst_ledger.name", default=None, read_only=True)
    cgst_ledger_name = serializers.CharField(source="cgst_ledger.name", default=None, read_only=True)
    sgst_ledger_name = serializers.CharField(source="sgst_ledger.name", default=None, read_only=True)
    payment_ledger_name = serializers.CharField(source="payment_ledger.name", default=None, read_only=True)
    sync_state = serializers.CharField(read_only=True)
    tally_sync_message = serializers.CharField(source="bill.tally_sync_message", default=None, read_only=True)
    bill_name = serializers.CharField(source="bill.bill_munshi_name", default=None, read_only=True)
    bill = serializers.UUIDField(source="bill.id", default=None, read_only=True)
    imported = serializers.SerializerMethodField()
    duplicate_note = serializers.SerializerMethodField()

    class Meta:
        model = Gst2ARow
        fields = [
            "id", "source_import", "row_number", "invoice_key",
            "supplier_gstin", "supplier_name", "invoice_number", "invoice_type",
            "invoice_date", "invoice_value", "place_of_supply", "reverse_charge",
            "rate", "taxable_value", "igst", "cgst", "sgst", "cess",
            "vendor_ledger", "expense_ledger", "igst_ledger", "cgst_ledger",
            "sgst_ledger",
            "vendor_ledger_name", "expense_ledger_name", "igst_ledger_name",
            "cgst_ledger_name", "sgst_ledger_name",
            "voucher_type", "voucher_date", "payment_ledger", "payment_ledger_name",
            "sync_state", "tally_sync_message",
            "expense_bill", "bill", "bill_name", "imported", "duplicate_note",
        ]
        read_only_fields = [
            f for f in fields
            if f not in (
                "vendor_ledger", "expense_ledger", "igst_ledger",
                "cgst_ledger", "sgst_ledger", "voucher_type", "voucher_date", "payment_ledger",
            )
        ]

    def get_imported(self, obj) -> bool:
        return obj.bill is not None

    def get_duplicate_note(self, obj) -> str:
        """Set when a bank statement carries this same charge too."""
        return (self.context.get("duplicate_notes") or {}).get(obj.id, "")


class Gst2AImportSerializer(serializers.ModelSerializer):
    uploaded_by_email = serializers.CharField(source="uploaded_by.email", default=None, read_only=True)
    uploaded_by_name = serializers.CharField(source="uploaded_by.get_display_name", default=None, read_only=True)
    pending_count = serializers.SerializerMethodField()

    class Meta:
        model = Gst2AImport
        fields = [
            "id", "original_name", "status", "parse_error", "invoice_count",
            "line_count", "subtotal_rows_skipped", "checksum_mismatches",
            "uploaded_by_email", "uploaded_by_name", "pending_count", "created_at",
        ]

    def get_pending_count(self, obj) -> int:
        return obj.rows.pending().count()


class Gst2ARowIdsSerializer(serializers.Serializer):
    row_ids = serializers.ListField(child=serializers.UUIDField(), allow_empty=False)


class Gst2AUploadSerializer(serializers.Serializer):
    file = serializers.FileField()
