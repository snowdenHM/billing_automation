"""
Shared base serializers for Zoho bill types (vendor / expense / journal).

Each concrete bill-serializer file imports these bases and configures
``model``, ``ref_name``, and type-specific fields.  This eliminates the
identical ``get_file()``, ``get_uploaded_by_name()``, upload validation,
and ``_get_organization()`` logic that was duplicated 3×.
"""

import logging

from rest_framework import serializers

from apps.common.serializers import FileUploadField, UploadedByUserSerializer  # noqa: F401
from apps.common.views import generate_signed_bill_file_url

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Organisation lookup mixin (shared by product / consolidated / bill)
# ---------------------------------------------------------------------------

class OrgLookupMixin:
    """Resolve the current organization from instance → parent FK → context."""

    def _get_organization(self):
        if hasattr(self, "instance") and self.instance:
            if hasattr(self.instance, "organization"):
                return self.instance.organization
            if hasattr(self.instance, "zohoBill") and self.instance.zohoBill:
                return getattr(self.instance.zohoBill, "organization", None)
        ctx = getattr(self, "context", {})
        if "organization" in ctx:
            return ctx["organization"]
        request = ctx.get("request")
        if request and hasattr(request, "organization"):
            return request.organization
        return None


# ---------------------------------------------------------------------------
# Does this bill belong to the organisation?
# ---------------------------------------------------------------------------

# The party on the bill that should be the organisation itself, and what
# the mismatch message calls the bill. Same sides as each type's own view.
OWNERSHIP_PARTY = {
    "VendorBill": ("to", "vendor bill"),
    "ExpenseBill": ("to", "expense bill"),
    "JournalBill": ("to", "journal bill"),
    "PaymentBill": ("to", "payment bill"),
    "SalesBill": ("from", "sales invoice"),
    "ReceiptBill": ("from", "receipt bill"),
}


def bill_ownership(bill):
    """``(belongs, reason)`` for a Zoho bill, settled on read.

    The stored flag cannot be sent as it is: it starts out False, so an
    unread bill looks like somebody else's, and payment and receipt
    vouchers never set it at all. A bill stored as belonging stays so.
    """
    if bill.bill_belong_your_org or not isinstance(bill.analysed_data, dict) \
            or not bill.analysed_data or not bill.organization:
        return True, bill.description

    # The vendor analysis found the buyer's GST number on one of the
    # organisation's own suppliers; its own reason says so.
    if "belongs to existing vendor" in (bill.description or ""):
        return False, bill.description

    from apps.common.services.ownership import validate_bill_ownership

    check_field, bill_type = OWNERSHIP_PARTY.get(
        type(bill).__name__, ("to", "bill"),
    )
    result = validate_bill_ownership(
        bill.analysed_data, bill.organization,
        check_field=check_field, allow_empty=True, bill_type=bill_type,
    )
    if "error" in result["validation_details"]:
        # Unreadable party details are no reason to call it external.
        return True, bill.description
    return bool(result["is_valid"]), result["reason"]


class BillOwnershipMixin(serializers.Serializer):
    """The same ownership answer on the list and on the bill itself."""

    bill_belong_your_org = serializers.SerializerMethodField()
    description = serializers.SerializerMethodField()

    def get_bill_belong_your_org(self, obj) -> bool:
        return bill_ownership(obj)[0]

    def get_description(self, obj) -> str:
        return bill_ownership(obj)[1]


# ---------------------------------------------------------------------------
# Bill list serializer base
# ---------------------------------------------------------------------------

class BaseZohoBillListSerializer(BillOwnershipMixin, serializers.ModelSerializer):
    """
    Listing serializer shared by all three Zoho bill types.

    Subclasses only need to set ``Meta.model`` and ``Meta.ref_name``.
    """

    file = serializers.SerializerMethodField()
    uploaded_by = UploadedByUserSerializer(read_only=True)
    uploaded_by_name = serializers.SerializerMethodField()
    # Snake-case aliases (#12 in the upload audit). Emit both keys so
    # legacy consumers still receive ``billmunshiName``/``fileType``
    # while new callers can move to the canonical snake_case names.
    bill_munshi_name = serializers.CharField(source="billmunshiName", read_only=True)
    file_type = serializers.CharField(source="fileType", read_only=True)

    class Meta:
        fields = [
            "id", "billmunshiName", "bill_munshi_name",
            "file", "fileType", "file_type", "analysed_data", "status",
            "process", "uploaded_by", "uploaded_by_name", "created_at", "update_at",
            "is_duplicate", "duplicate_description", "duplicate_score", "duplicate_matched_bills",
            "is_processing", "processing_error", "job_id",
            "bill_belong_your_org", "description",
        ]
        read_only_fields = [
            "id", "billmunshiName", "bill_munshi_name",
            "file", "file_type", "uploaded_by", "uploaded_by_name",
            "analysed_data", "created_at", "update_at",
            "is_duplicate", "duplicate_description", "duplicate_score", "duplicate_matched_bills",
            "is_processing", "processing_error", "job_id",
            "bill_belong_your_org", "description",
        ]

    def get_file(self, obj):
        """Return a short-lived, HMAC-signed URL for the bill file.

        ``/media/bills/…`` refuses unsigned requests — see
        ``apps.common.views.serve_bill_file``.
        """
        if not obj.file:
            return None
        return generate_signed_bill_file_url(
            obj.file, request=self.context.get("request")
        )

    def get_uploaded_by_name(self, obj):
        if obj.uploaded_by:
            if obj.uploaded_by.first_name or obj.uploaded_by.last_name:
                return f"{obj.uploaded_by.first_name} {obj.uploaded_by.last_name}".strip()
            return obj.uploaded_by.username
        return None


# ---------------------------------------------------------------------------
# Bill detail serializer base
# ---------------------------------------------------------------------------

class BaseZohoBillDetailSerializer(BillOwnershipMixin, serializers.Serializer):
    """
    Detail serializer shared by all three Zoho bill types.

    Subclasses set ``zoho_bill_serializer_class`` and ``Meta.ref_name``.
    """

    id = serializers.UUIDField(read_only=True)
    billmunshiName = serializers.CharField(read_only=True)
    bill_munshi_name = serializers.CharField(source="billmunshiName", read_only=True)
    # Signed, like the list serializer's. A bare FileField yields the
    # unsigned ``/media/bills/…`` URL, which ``serve_bill_file`` refuses
    # — the document pane then reads "You do not have access to this
    # file" where the bill should be.
    file = serializers.SerializerMethodField()
    fileType = serializers.CharField(read_only=True)
    file_type = serializers.CharField(source="fileType", read_only=True)
    status = serializers.CharField(read_only=True)
    process = serializers.BooleanField(read_only=True)
    created_at = serializers.DateTimeField(read_only=True)
    update_at = serializers.DateTimeField(read_only=True)
    analysed_data = serializers.JSONField(read_only=True)
    zoho_bill = serializers.SerializerMethodField()
    # Both warnings the page shows before Verify; the ownership half
    # comes from the mixin.
    is_duplicate = serializers.BooleanField(read_only=True)
    duplicate_description = serializers.CharField(read_only=True)
    duplicate_score = serializers.FloatField(read_only=True)
    duplicate_matched_bills = serializers.JSONField(read_only=True)
    next_bill = serializers.CharField(read_only=True, allow_null=True)
    previous_bill = serializers.CharField(read_only=True, allow_null=True)
    # Correction N3: what this organisation picks for this party, for
    # the fields this voucher has left empty. On the detail serializer
    # only — the sync payload is built elsewhere and is untouched.
    suggestions = serializers.SerializerMethodField()

    # Subclasses must set this
    zoho_bill_serializer_class = None

    def get_suggestions(self, obj):
        from apps.common.services.suggestions import suggest_party_choices

        analysed = getattr(obj, "zoho_bill", None)
        if analysed is None:
            return {}
        # The type comes from the model rather than a list per subclass:
        # PaymentZohoBill -> "payment".
        bill_type = type(analysed).__name__.removesuffix("ZohoBill").lower()
        return suggest_party_choices(
            analysed, module="zoho", bill_type=bill_type,
        )

    def get_file(self, obj):
        """A short-lived, HMAC-signed URL for the bill file."""
        if not getattr(obj, "file", None):
            return None
        return generate_signed_bill_file_url(
            obj.file, request=self.context.get("request")
        )

    def get_zoho_bill(self, obj):
        """Re-serialize the nested zoho_bill with organization context."""
        bill_rel = getattr(obj, "zoho_bill", None)
        if bill_rel is None:
            return None
        ser_cls = self.zoho_bill_serializer_class
        if ser_cls is None:
            return None
        ctx = self.context.copy()
        if hasattr(obj, "organization"):
            ctx["organization"] = obj.organization
        return ser_cls(bill_rel, context=ctx).data


# ---------------------------------------------------------------------------
# Upload serializer bases
# ---------------------------------------------------------------------------

_FILE_TYPE_CHOICES = [
    ("Single Invoice/File", "Single Invoice/File"),
    ("Multiple Invoice/File", "Multiple Invoice/File"),
]


class BaseZohoBillUploadSerializer(serializers.ModelSerializer):
    """Single-file upload — subclass with ``Meta.model`` + ``Meta.ref_name``."""

    file = FileUploadField(help_text="Single file to upload (PDF, JPG, PNG)")
    fileType = serializers.ChoiceField(
        choices=_FILE_TYPE_CHOICES,
        default="Single Invoice/File",
        help_text="Single Invoice/File or Multiple Invoice/File (PDF pages are split)",
    )

    class Meta:
        fields = ["file", "fileType"]

    def validate(self, attrs):
        f = attrs.get("file")
        if attrs.get("fileType") == "Multiple Invoice/File" and f:
            if not f.name.lower().endswith(".pdf"):
                raise serializers.ValidationError(
                    {"file": "Multiple Invoice/File type requires a PDF file for page splitting"}
                )
        return attrs

    def create(self, validated_data):
        return self.Meta.model.objects.create(**validated_data)


class BaseZohoBillMultipleUploadSerializer(serializers.Serializer):
    """Multi-file upload — subclass with ``Meta.ref_name``."""

    files = serializers.ListField(
        child=FileUploadField(),
        allow_empty=False,
        max_length=20,
        help_text="List of files to upload (PDF, JPG, PNG). Max 20.",
    )
    fileType = serializers.ChoiceField(
        choices=_FILE_TYPE_CHOICES,
        default="Single Invoice/File",
        help_text="Single Invoice/File or Multiple Invoice/File (PDF pages are split)",
    )

    def validate_files(self, value):
        if not value:
            raise serializers.ValidationError("At least one file is required")
        if len(value) > 20:
            raise serializers.ValidationError("Maximum 20 files allowed per upload")
        ft = self.initial_data.get("fileType", "Single Invoice/File")
        if ft == "Multiple Invoice/File":
            if not any(f.name.lower().endswith(".pdf") for f in value):
                raise serializers.ValidationError(
                    "Multiple Invoice/File type requires at least one PDF file"
                )
        return value

    def validate(self, attrs):
        files = attrs.get("files", [])
        ft = attrs.get("fileType")
        logger.info("Zoho bill upload validation — Files: %d, Type: %s", len(files), ft)
        return attrs
