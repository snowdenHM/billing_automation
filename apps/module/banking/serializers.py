from rest_framework import serializers

from .models import BankColumnMapping, BankStatement, BankTransaction


class BankStatementSerializer(serializers.ModelSerializer):
    bank_ledger_name = serializers.CharField(source="bank_ledger.name", read_only=True)
    uploaded_by_name = serializers.CharField(source="uploaded_by.get_display_name", default=None, read_only=True)
    transaction_count = serializers.IntegerField(read_only=True)
    file_url = serializers.SerializerMethodField()

    class Meta:
        model = BankStatement
        fields = [
            "id", "statement_name", "original_filename", "file", "file_url",
            "bank_ledger", "bank_ledger_name", "status",
            "is_duplicate", "duplicate_description",
            "column_map", "row_count", "duplicate_row_count",
            "period_start", "period_end", "transaction_count",
            "processing_error", "uploaded_by", "uploaded_by_name",
            "created_at", "updated_at",
        ]
        read_only_fields = fields

    def get_file_url(self, obj):
        try:
            return obj.file.url
        except Exception:
            return None


class BankStatementUploadSerializer(serializers.Serializer):
    file = serializers.FileField()
    bank_ledger = serializers.UUIDField()


class BankTransactionSerializer(serializers.ModelSerializer):
    statement_name = serializers.CharField(source="statement.statement_name", read_only=True)
    bank_ledger_name = serializers.CharField(source="bank_ledger.name", read_only=True)
    ledger_name = serializers.CharField(source="ledger.name", read_only=True)
    duplicate_note = serializers.SerializerMethodField()
    sync_state = serializers.SerializerMethodField()

    class Meta:
        model = BankTransaction
        fields = [
            "id", "statement", "statement_name", "row_index",
            "bank_ledger", "bank_ledger_name",
            "txn_date", "description", "deposit", "withdrawal",
            "ledger", "ledger_name", "voucher_type", "voucher_type_locked",
            "voucher_date",
            "enable_gst", "gst_rate", "taxable_value",
            "igst", "cgst", "sgst",
            "igst_ledger", "cgst_ledger", "sgst_ledger",
            "status", "tally_synced", "tally_sync_message", "sync_state",
            "handed_over_at",
            "duplicate_note",
            "created_at", "updated_at",
        ]
        read_only_fields = [
            "id", "statement", "statement_name", "row_index",
            "bank_ledger", "bank_ledger_name", "txn_date",
            "description", "deposit", "withdrawal", "ledger_name",
            "status", "tally_synced", "tally_sync_message", "sync_state",
            "handed_over_at",
            "duplicate_note",
            "created_at", "updated_at",
        ]

    def get_duplicate_note(self, obj) -> str:
        """Set when GSTR-2A carries this same charge too."""
        return (self.context.get("duplicate_notes") or {}).get(obj.id, "")

    def get_sync_state(self, obj) -> str:
        """The row's own state, as the Status column shows it.

        ``status`` and ``tally_synced`` are two flags that together mean
        three things; the grid needs the three, and deriving them in one
        place keeps the UI and the API from disagreeing. Queued means the
        bridge may pull it; Synced means it already did.
        """
        if obj.tally_synced:
            return "Synced"
        if obj.status == BankTransaction.Status.SYNCED:
            # Handed over but unconfirmed is its own thing: the feed will
            # not serve it a second time, so if it never reached Tally the
            # operator has to send it again rather than wait.
            return "Sent" if obj.handed_over_at else "Queued"
        return "Draft"


class BankColumnMappingSerializer(serializers.ModelSerializer):
    bank_ledger_name = serializers.CharField(source="bank_ledger.name", read_only=True)

    class Meta:
        model = BankColumnMapping
        fields = [
            "id", "header_signature", "header_sample", "bank_ledger",
            "bank_ledger_name", "column_map", "source", "hit_count",
            "last_used_at", "created_at",
        ]
        read_only_fields = fields
