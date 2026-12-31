# apps/module/tally/serializers/bill_base.py
"""
Shared base serializers for Tally vendor and expense bills.
Eliminates duplication by providing common functionality.
"""
import logging
from django.utils import timezone
from decimal import Decimal, InvalidOperation

from django.conf import settings
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.common.serializers import UploadedByUserSerializer
from apps.common.validators import validate_bill_file_size, validate_file_extension
from apps.common.views import generate_signed_bill_file_url

logger = logging.getLogger(__name__)


# ============================================================================
# Safe Decimal Field
# ============================================================================

class SafeDecimalField(serializers.DecimalField):
    """Custom decimal field that handles invalid decimal values gracefully"""

    def to_representation(self, value):
        if value is None:
            return None

        try:
            # Convert to Decimal if it's not already
            if not isinstance(value, Decimal):
                value = Decimal(str(value))

            # Check for invalid decimal values
            if value.is_nan() or value.is_infinite():
                return "0.00"

            return super().to_representation(value)
        except (InvalidOperation, ValueError, TypeError):
            # Return 0.00 for any invalid decimal values
            return "0.00"


# The party on the bill that should be the organisation itself, and what
# the mismatch message calls the bill. Same sides as each type's own view.
OWNERSHIP_PARTY = {
    "TallyVendorBill": ("to", "vendor bill"),
    "TallyExpenseBill": ("to", "expense bill"),
    "TallyPaymentBill": ("to", "payment bill"),
    "TallySalesBill": ("from", "sales invoice"),
    # "to", not "from" — see validate_receipt_bill_ownership in
    # views/receipt_bills.py for the production counts behind that.
    "TallyReceiptBill": ("to", "receipt bill"),
}


# ============================================================================
# Base Bill Serializer (List View)
# ============================================================================

class BaseTallyBillSerializer(serializers.ModelSerializer):
    """
    Base serializer for Tally bill list views.
    
    Subclasses must define:
        - Meta.model
        - Meta.fields (can extend base_fields)
    """
    
    file = serializers.SerializerMethodField()
    uploaded_by = UploadedByUserSerializer(read_only=True)
    uploaded_by_name = serializers.SerializerMethodField()
    bill_belong_your_org = serializers.SerializerMethodField()
    description = serializers.SerializerMethodField()
    can_delete = serializers.SerializerMethodField()
    delete_blocked_reason = serializers.SerializerMethodField()
    processing_progress = serializers.SerializerMethodField()
    voucher_date = serializers.SerializerMethodField()
    # Correction 32: the columns the client's spreadsheet asks for. All
    # of them live on the analysed header, which is already prefetched
    # for the voucher date, so the list costs no extra query.
    vendor_name = serializers.SerializerMethodField()
    invoice_no = serializers.SerializerMethodField()
    invoice_amount = serializers.SerializerMethodField()
    gst_amount = serializers.SerializerMethodField()
    ledger_name = serializers.SerializerMethodField()

    # Common fields that all bill serializers share
    base_fields = [
        'id', 'bill_munshi_name', 'file', 'file_type', 'analysed_data',
        'status', 'process', 'uploaded_by', 'uploaded_by_name',
        'bill_belong_your_org', 'description',
        'is_duplicate', 'duplicate_description', 'duplicate_score', 'duplicate_matched_bills',
        'is_processing', 'processing_error',
        'processing_stage', 'processing_progress',
        'tally_synced', 'tally_sync_message',
        'can_delete', 'delete_blocked_reason',
        'voucher_date',
        'vendor_name', 'invoice_no', 'invoice_amount', 'gst_amount', 'ledger_name',
        'created_at', 'updated_at'
    ]

    base_read_only_fields = [
        'id', 'bill_munshi_name', 'file', 'uploaded_by', 'uploaded_by_name',
        'bill_belong_your_org', 'description', 'can_delete', 'delete_blocked_reason',
        'processing_stage', 'processing_progress',
        'voucher_date',
        'vendor_name', 'invoice_no', 'invoice_amount', 'gst_amount', 'ledger_name',
        'created_at', 'updated_at'
    ]

    @staticmethod
    def _header(obj):
        """The analysed header, read once per row.

        Every column below comes off it, and the list prefetches
        ``analysed_headers`` — without the cache each field would walk
        that relation again and the saving would be lost.
        """
        if not hasattr(obj, "_cached_header"):
            manager = getattr(obj, "analysed_headers", None)
            # ``.all()`` rather than ``.first()``: first() re-orders by pk
            # on a model with no Meta ordering, which clones the queryset
            # and so ignores the list's prefetch — one query per row, plus
            # one more for every relation read off the header. ``.all()``
            # is served straight from the prefetch cache. At most one
            # header exists per bill (unique constraint on selected_bill),
            # so taking the first row is the same row either way.
            rows = list(manager.all()) if manager is not None else []
            obj._cached_header = rows[0] if rows else None
        return obj._cached_header

    def get_vendor_name(self, obj):
        """The party, whichever side of the ledger this voucher sits on."""
        header = self._header(obj)
        if header is None:
            return None
        party = getattr(header, "vendor", None) or getattr(header, "customer", None)
        return getattr(party, "name", None) if party else None

    def get_invoice_no(self, obj):
        header = self._header(obj)
        return getattr(header, "bill_no", None) if header else None

    def get_invoice_amount(self, obj):
        header = self._header(obj)
        total = getattr(header, "total", None) if header else None
        return str(total) if total is not None else None

    def get_gst_amount(self, obj):
        """CGST + SGST + IGST, as one figure for the list."""
        header = self._header(obj)
        if header is None:
            return None
        total = sum(
            (getattr(header, part, None) or 0) for part in ("igst", "cgst", "sgst")
        )
        return str(total)

    def get_ledger_name(self, obj):
        """The ledger the voucher posts its lines to.

        One name when the voucher uses one, a count when it spreads over
        several — naming only the first would be wrong on the rows where
        it matters most.
        """
        header = self._header(obj)
        if header is None:
            return None
        products = getattr(header, "products", None)
        if products is None:
            return None
        # Spelled `chart_of_accounts` on most voucher types and `taxes`
        # on the purchase and sales lines. Chosen by which field the
        # model HAS, not by which happens to be filled — falling through
        # on an empty value reported a GST ledger as the line ledger.
        rows = list(products.all())
        if not rows:
            return None
        field = (
            "chart_of_accounts"
            if any(hasattr(r, "chart_of_accounts") for r in rows)
            else "taxes"
        )
        names = {
            ledger.name
            for ledger in (getattr(r, field, None) for r in rows)
            if ledger is not None
        }
        if not names:
            return None
        return next(iter(names)) if len(names) == 1 else f"{len(names)} ledgers"

    def get_voucher_date(self, obj):
        """The date the voucher is posted under in Tally.

        The list only had ``created_at``, which is when the file was
        uploaded here. The column used to show the bill's own date and
        was named for it, which put two different dates under one word
        once a real voucher date existed — so the list shows the voucher
        date and nothing else.

        Today until the voucher is dated, which is what the detail page
        and the sync payload both do, so all three agree.
        """
        row = self._header(obj)
        if row is None:
            return None
        return getattr(row, "voucher_date", None) or timezone.localdate()

    def get_processing_progress(self, obj):
        """Percentage for the list's progress bar, 0-100.

        Derived here rather than in the frontend so the stage-to-percent
        mapping lives in one place and the two cannot drift.

        A bill that has already been analysed reports 100 whatever its
        stored stage says — rows that predate the stage column default to
        ``queued``, and showing them at 5% would be wrong.
        """
        from apps.module.tally.models import STAGE_PERCENT, ProcessingStage

        if getattr(obj, 'status', None) in ('Analysed', 'Verified', 'Synced'):
            return 100
        if getattr(obj, 'processing_error', None):
            return 100

        stage = getattr(obj, 'processing_stage', None) or ProcessingStage.QUEUED
        return STAGE_PERCENT.get(str(stage), 0)

    def get_file(self, obj):
        """Return a short-lived, HMAC-signed URL for the bill file.

        The signature is verified in ``apps.common.views.serve_bill_file``
        — that's the only path where ``/media/bills/…`` is accessible.
        Bare ``obj.file.url`` (unsigned) would be rejected by that view.
        """
        if not obj.file:
            return None
        request = self.context.get('request')
        return generate_signed_bill_file_url(obj.file, request=request)

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_can_delete(self, obj) -> bool:
        """Whether this bill may be moved to Trash.

        Exposed so the list UI can disable the control instead of
        duplicating the rule client-side and drifting from the server,
        which is the actual gate (``bill_delete_base`` returns 409).
        """
        from apps.module.tally.trash import can_be_trashed
        return can_be_trashed(obj)

    @extend_schema_field(OpenApiTypes.STR)
    def get_delete_blocked_reason(self, obj):
        """Explanation to show when ``can_delete`` is False, else None."""
        from apps.module.tally.trash import trash_blocked_reason
        return trash_blocked_reason(obj)

    def get_uploaded_by_name(self, obj):
        """Return formatted name of the user who uploaded the bill"""
        if obj.uploaded_by:
            if obj.uploaded_by.first_name or obj.uploaded_by.last_name:
                return f"{obj.uploaded_by.first_name} {obj.uploaded_by.last_name}".strip()
            return obj.uploaded_by.username
        return None

    def get_bill_belong_your_org(self, obj):
        """Get bill ownership status - calculate if not set"""
        if obj.bill_belong_your_org is not None:
            return obj.bill_belong_your_org
        
        # Calculate on-the-fly if not set and analysed_data exists
        if obj.analysed_data and obj.organization:
            try:
                validation_result = self._validate_ownership(
                    obj.analysed_data, obj.organization, type(obj).__name__,
                )
                if validation_result and isinstance(validation_result, tuple) and len(validation_result) >= 2:
                    belongs_to_org, _ = validation_result
                    return belongs_to_org
            except Exception as e:
                logger.error(f"Error in ownership validation: {str(e)}")
        
        return False

    def get_description(self, obj):
        """Get ownership description.

        A flagged bill has its reason worded on read rather than from the
        row, so bills analysed under an older wording show the current one
        and every voucher type names the right party.
        """
        if obj.description and obj.bill_belong_your_org:
            return obj.description

        if obj.analysed_data and obj.organization:
            from apps.common.services.ownership import validate_bill_ownership

            check_field, bill_type = OWNERSHIP_PARTY.get(
                type(obj).__name__, ("to", "bill"),
            )
            result = validate_bill_ownership(
                obj.analysed_data, obj.organization,
                check_field=check_field, allow_empty=True, bill_type=bill_type,
            )
            if "error" not in result["validation_details"]:
                return result["reason"]
            return obj.description or result["reason"]

        return obj.description or "Not analyzed yet"

    @staticmethod
    def _validate_ownership(json_data, organization, bill_class_name=None):
        """Delegate to shared ownership validation service.

        Takes the party side from ``OWNERSHIP_PARTY`` rather than hardcoding
        one. It used to pass ``'from'`` for every bill type, which is right
        only for sales; the branch that reaches here is dead today (see
        ``get_bill_belong_your_org``) but it would have been wrong on four
        feeds out of five the moment it woke up.
        """
        from apps.common.services.ownership import validate_bill_ownership_simple

        check_field, bill_type = OWNERSHIP_PARTY.get(
            bill_class_name, ("to", "bill"),
        )
        return validate_bill_ownership_simple(
            json_data, organization, check_field=check_field,
            allow_empty=True, bill_type=bill_type,
        )


# ============================================================================
# Base Bill Upload Serializer
# ============================================================================

class BaseBillUploadSerializer(serializers.Serializer):
    """
    Base serializer for file upload validation.
    
    Subclasses must define:
        - bill_model: The bill model class (for BillType choices)
    """
    
    bill_model = None  # Override in subclass
    
    files = serializers.ListField(
        child=serializers.FileField(allow_empty_file=False),
        help_text="List of files to upload (PDF, JPG, PNG). Can accept single file or multiple files.",
        allow_empty=False
    )
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Dynamically set file_type choices based on bill_model
        if self.bill_model:
            self.fields['file_type'] = serializers.ChoiceField(
                choices=self.bill_model.BillType.choices,
                default=self.bill_model.BillType.SINGLE,
                help_text="Type of file upload: SINGLE (each file is separate bill) or MULTI (PDF pages split)"
            )

    def validate_files(self, value):
        """Validate uploaded files"""
        if not value:
            raise serializers.ValidationError("At least one file is required")

        # Limit total number of files to prevent abuse
        if len(value) > 20:
            raise serializers.ValidationError("Maximum 20 files allowed per upload")

        # Delegate to the shared model validators so the same rules run at
        # both the API boundary and any future paths that go via
        # ``full_clean``. ``BILL_MAX_UPLOAD_BYTES`` (default 25 MB, env
        # override ``BILL_MAX_UPLOAD_MB``) is the authoritative size limit.
        for file in value:
            try:
                validate_file_extension(file)
                validate_bill_file_size(file)
            except Exception as exc:
                # ``ValidationError`` from django.core has a ``.messages``
                # attr — join them into a single readable string. Any
                # other exception is re-raised as a DRF ValidationError so
                # the API returns 400 with a JSON body, not a 500.
                message = getattr(exc, "messages", None) or [str(exc)]
                raise serializers.ValidationError(
                    f"{file.name}: {' '.join(str(m) for m in message)}"
                )

        # Additional validation for MULTI type
        if self.bill_model:
            file_type = self.initial_data.get('file_type', self.bill_model.BillType.SINGLE)
            if file_type == self.bill_model.BillType.MULTI:
                pdf_files = [f for f in value if f.name.lower().endswith('.pdf')]
                if not pdf_files:
                    raise serializers.ValidationError(
                        "MULTI file type requires at least one PDF file for page splitting"
                    )

        return value

    def validate(self, attrs):
        """Cross-field validation"""
        files = attrs.get('files', [])
        file_type = attrs.get('file_type')
        logger.info(f"Bill upload validation - Files: {len(files)}, Type: {file_type}")
        return attrs


# ============================================================================
# Simple Request/Response Serializers (Shared)
# ============================================================================

class BillAnalysisRequestSerializer(serializers.Serializer):
    """Serializer for bill analysis request"""
    bill_id = serializers.UUIDField(help_text="UUID of the bill to analyze")


class BillSyncRequestSerializer(serializers.Serializer):
    """Serializer for bill sync request"""
    bill_id = serializers.UUIDField(help_text="UUID of the bill to sync")


# ============================================================================
# Base Bill Detail Serializer
# ============================================================================

class BaseBillDetailSerializer(serializers.ModelSerializer):
    """
    Base serializer for bill detail views with analyzed data.
    
    Subclasses must define:
        - Meta.model
        - Meta.fields
        - analyzed_bill_model (class attribute)
        - analyzed_bill_serializer (class attribute)
    """
    
    analyzed_bill_model = None  # Override in subclass
    analyzed_bill_serializer = None  # Override in subclass

    # The list told the operator a voucher was a duplicate, or not this
    # organisation's; the detail page - the one screen where they act on
    # it - could not see either. Same computation as the list, reused
    # rather than copied so the two can never disagree.
    bill_belong_your_org = serializers.SerializerMethodField()
    description = serializers.SerializerMethodField()

    get_bill_belong_your_org = BaseTallyBillSerializer.get_bill_belong_your_org
    get_description = BaseTallyBillSerializer.get_description
    _validate_ownership = staticmethod(BaseTallyBillSerializer._validate_ownership)

    # Explicit FK declarations — bypass DRF's ModelSerializer auto-field
    # introspection for FK/relational fields, which triggers a
    # "TypeError: cannot unpack non-iterable ForeignKey object" on
    # certain DRF releases when the target uses AUTH_USER_MODEL / a
    # swappable model. Declaring them here keeps the wire shape
    # identical (integer PK for uploaded_by, UUID for the bill FK) but
    # short-circuits the buggy code path.
    uploaded_by = serializers.PrimaryKeyRelatedField(read_only=True)
    uploaded_by_username = serializers.CharField(source='uploaded_by.username', read_only=True)
    organization_name = serializers.CharField(source='organization.name', read_only=True)
    analyzed_bill = serializers.SerializerMethodField()
    next_bill = serializers.SerializerMethodField()
    previous_bill = serializers.SerializerMethodField()
    # The list serializer signs this; without the same declaration here
    # DRF serialises the bare FileField URL, which ``serve_bill_file``
    # rejects — so the document pane on every detail page showed "You do
    # not have access to this file" where the bill should be.
    file = serializers.SerializerMethodField()
    # Correction N3: what this organisation picks for this party, for
    # the fields this voucher has left empty. Offered on the page, never
    # written to the voucher — and deliberately not added to
    # ``get_structured_*``, which the sync endpoint also calls, so the
    # Tally payload is untouched.
    suggestions = serializers.SerializerMethodField()

    def get_suggestions(self, obj):
        from apps.common.services.suggestions import suggest_party_choices

        if not self.analyzed_bill_model:
            return {}
        analyzed_bill = self.analyzed_bill_model.objects.filter(
            selected_bill=obj
        ).first()
        if analyzed_bill is None:
            return {}
        # The type comes from the model rather than a list per subclass:
        # TallyPaymentAnalyzedBill -> "payment".
        name = self.analyzed_bill_model.__name__
        bill_type = (
            name.removeprefix("Tally").removesuffix("AnalyzedBill").lower()
        )
        return suggest_party_choices(
            analyzed_bill, module="tally", bill_type=bill_type,
        )

    def get_file(self, obj):
        """A short-lived, HMAC-signed URL for the bill file.

        Same contract as the list serializer: ``/media/bills/…`` is only
        reachable through ``apps.common.views.serve_bill_file``, and that
        view verifies the signature.
        """
        if not obj.file:
            return None
        return generate_signed_bill_file_url(obj.file, request=self.context.get('request'))

    # Common fields for all detail serializers
    base_fields = [
        'id', 'bill_munshi_name', 'file', 'file_type', 'analysed_data',
        'status', 'process', 'uploaded_by', 'uploaded_by_username',
        'organization_name', 'tally_synced', 'tally_sync_message',
        'created_at', 'updated_at', 'analyzed_bill', 'next_bill',
        'previous_bill', 'suggestions',
        'is_duplicate', 'duplicate_description', 'duplicate_score',
        'duplicate_matched_bills', 'bill_belong_your_org', 'description',
    ]

    base_read_only_fields = [
        'id', 'created_at', 'updated_at', 'uploaded_by_username',
        'organization_name', 'analyzed_bill', 'next_bill', 'previous_bill',
        'suggestions', 'is_duplicate', 'duplicate_description',
        'duplicate_score', 'duplicate_matched_bills',
        'bill_belong_your_org', 'description',
    ]

    def _header_queryset(self, obj):
        """The analysed header for *obj*, with its lines and their ledger.

        Without the prefetch each line costs a query for its own ledger,
        so the detail page of a twelve-line bill paid nine more queries
        than a three-line one. The line's ledger field is read off the
        model rather than listed per subclass: it is ``taxes`` on the
        invoice feeds and ``chart_of_accounts`` on the journal ones.
        """
        model = self.analyzed_bill_model
        queryset = model.objects.filter(selected_bill=obj)
        try:
            from django.db.models import Prefetch

            line_model = model._meta.get_field("products").related_model
            names = {f.name for f in line_model._meta.get_fields()}
            field = next(
                (n for n in ("taxes", "chart_of_accounts") if n in names), None
            )
            if field:
                queryset = queryset.prefetch_related(
                    Prefetch(
                        "products",
                        queryset=line_model.objects.select_related(field),
                    )
                )
        except Exception as exc:
            logger.warning("Could not prefetch detail lines (%s)", exc)
        return queryset

    def get_analyzed_bill(self, obj):
        """Get analyzed bill data if exists"""
        if not self.analyzed_bill_model or not self.analyzed_bill_serializer:
            return None
            
        try:
            analyzed_bill = self._header_queryset(obj).first()
            if analyzed_bill:
                try:
                    return self.analyzed_bill_serializer(analyzed_bill).data
                except Exception as e:
                    logger.error(f"Error serializing analyzed bill {analyzed_bill.id}: {str(e)}")
                    return None
        except Exception as e:
            logger.error(f"Error getting analyzed bill for {obj.id}: {str(e)}")
        return None

    def _adjacent(self, obj):
        """Cache the (previous, next) lookup — both fields need the same pair."""
        from apps.common.services.bill_navigation import get_adjacent_bill_ids

        if not hasattr(self, "_adjacent_cache"):
            self._adjacent_cache = {}
        if obj.id not in self._adjacent_cache:
            # No status filter: Next and Back walk the list the operator is
            # looking at. Scoping this to ANALYSED meant an organisation
            # with six purchase vouchers and one unverified bill had both
            # buttons dead on that bill, which reads as broken rather than
            # as "the queue has one item".
            self._adjacent_cache[obj.id] = get_adjacent_bill_ids(obj)
        return self._adjacent_cache[obj.id]

    def get_next_bill(self, obj):
        """The next bill in the list (older than this one)."""
        return self._adjacent(obj)[1]

    def get_previous_bill(self, obj):
        """The previous bill in the list (newer than this one)."""
        return self._adjacent(obj)[0]
