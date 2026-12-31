# apps/module/tally/views/config.py
"""
Tally configuration views – get/create/update tally config and
TallyConfigViewSet (ledgers-by-parent-type action).
"""
import logging

from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema, OpenApiParameter
from drf_spectacular.openapi import OpenApiTypes
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.response import Response

from apps.common.permissions import IsOrgAdmin
from apps.common.utils import get_organization_from_request
from apps.organizations.models import Organization

from decimal import Decimal, InvalidOperation

from ..models import (
    Ledger, ParentLedger, PartyLedgerDefault, TallyConfig, GstRateLedgerMapping,
)
from ..serializers import party_default_fields


# What each combined group replaced, in the order to fall back through.
# Set by the client's December 2026 request: one GST group instead of
# three, one Purchase & Expense group instead of two, and two new groups
# for the Journal entry's own dropdowns.
REPLACED_PARENT_GROUPS = {
    "gst_parents": ("igst_parents", "cgst_parents", "sgst_parents"),
    "purchase_expense_parents": (
        "chart_of_accounts_parents", "chart_of_accounts_expense_parents",
    ),
    "adhoc_parents": ("chart_of_accounts_expense_parents",),
    "balance_sheet_parents": ("vendor_parents",),
}


def parent_group_fields():
    """Every ParentLedger group on TallyConfig, read from the model.

    Three places in this file used to carry their own copy of this list
    and all three fell behind the model: the two prefetch lists cost an
    extra query per missing group, and the one in
    ``create_or_update_tally_config`` quietly discarded four groups'
    worth of saved configuration while answering 200.
    """
    return [
        field.name
        for field in TallyConfig._meta.many_to_many
        if field.related_model is ParentLedger
    ]


def adjustment_ledger_fields():
    """Every direct Ledger FK on TallyConfig, read from the model.

    The Additional Adjustments mapping — and now its sales-side twin,
    so a discount we receive and a discount we give post to different
    ledgers. Three copies of this list were written out by hand in this
    file; the parent-group list next to it was written out the same way
    and quietly dropped four groups for weeks. Deriving it means a new
    adjustment slot is readable and saveable the moment it exists.
    """
    return [
        field.name
        for field in TallyConfig._meta.get_fields()
        if getattr(field, "many_to_one", False)
        and getattr(field, "related_model", None) is Ledger
    ]

from ..serializers import (
    LedgerSerializer,
    TallyConfigSerializer,
    GstRateLedgerMappingSerializer,
)
from .helpers import OrganizationAPIKeyOrBearerToken

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Function-based config views
# ---------------------------------------------------------------------------

@extend_schema(tags=["Tally Config"])
@api_view(["GET"])
@permission_classes([OrganizationAPIKeyOrBearerToken])
def get_tally_config(request, org_id):
    """Get tally configuration for organization."""
    logger.info(f"get_tally_config called - Method: {request.method}, org_id: {org_id}")

    try:
        organization = get_object_or_404(Organization, id=org_id)

        prefetch_fields = parent_group_fields()

        tally_config = (
            TallyConfig.objects.filter(organization=organization)
            .prefetch_related(*prefetch_fields)
            .select_related(
                *[f for f in adjustment_ledger_fields() if hasattr(TallyConfig, f)]
            )
            .first()
        )

        if not tally_config:
            return Response(
                {"success": False, "message": "No tally configuration found for this organization", "data": None},
                status=status.HTTP_200_OK,
            )

        serializer = TallyConfigSerializer(tally_config, context={"request": request, "organization": organization})
        return Response(
            {"success": True, "message": "Tally configuration retrieved successfully", "data": serializer.data},
            status=status.HTTP_200_OK,
        )

    except Organization.DoesNotExist:
        return Response({"success": False, "message": "Organization not found"}, status=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        logger.error(f"Error in get_tally_config: {str(e)}")
        return Response(
            {"success": False, "message": f"Error retrieving tally configuration: {str(e)}"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


@extend_schema(tags=["Tally Config"])
@api_view(["POST"])
@permission_classes([OrganizationAPIKeyOrBearerToken])
def create_or_update_tally_config(request, org_id):
    """Create or update tally configuration for organization."""
    logger.info(f"create_or_update_tally_config called - Method: {request.method}, org_id: {org_id}")

    try:
        organization = get_object_or_404(Organization, id=org_id)

        # Every parent-group field on the model, read from the model
        # itself rather than listed here by hand.
        #
        # The hand-written list fell four fields behind: customer_parents,
        # sales_coa_parents, receipt_parents and rcm_parents were added for
        # the sales and receipt vouchers and never added here. The save
        # still answered 200 with "updated successfully", so the setup page
        # showed a success toast, re-read the config, and displayed the same
        # empty groups it started with. Nothing in the logs said otherwise.
        #
        # Deriving the list means a new ParentLedger group is saveable the
        # moment it exists, and this cannot drift again.
        parent_fields = parent_group_fields()

        for field in parent_fields:
            if field in request.data:
                parent_ids = request.data[field]
                if parent_ids:
                    existing = ParentLedger.objects.filter(id__in=parent_ids, organization=organization).values_list(
                        "id", "parent"
                    )
                    existing_ids = [str(pid) for pid, _ in existing]
                    missing_ids = [pid for pid in parent_ids if str(pid) not in existing_ids]
                    if missing_ids:
                        logger.warning(f"  Missing ParentLedger IDs for {field}: {missing_ids}")

        existing_config = TallyConfig.objects.filter(organization=organization).first()
        tally_product_allow_sync = request.data.get("tally_product_allow_sync", False)

        if existing_config:
            tally_config = existing_config
        else:
            tally_config = TallyConfig.objects.create(
                organization=organization, tally_product_allow_sync=tally_product_allow_sync
            )

        # Only touch the inventory flag when the caller actually sent it — a
        # partial save (e.g. the Additional Mapping section) must not switch
        # inventory sync off.
        if "tally_product_allow_sync" in request.data:
            tally_config.tally_product_allow_sync = tally_product_allow_sync
        tally_config.save()

        for field in parent_fields:
            if field in request.data:
                parent_ids = request.data[field] or []
                parent_ledgers = ParentLedger.objects.filter(id__in=parent_ids, organization=organization)
                getattr(tally_config, field).set(parent_ledgers)

        # Direct adjustment-ledger FKs (added in migration 0040). Each
        # accepts a single Ledger UUID scoped to this org, or null to
        # clear. Skipped silently if the migration hasn't been applied.
        from ..models import Ledger as _Ledger
        for field in adjustment_ledger_fields():
            if field not in request.data:
                continue
            if not hasattr(TallyConfig, field):
                continue
            ledger_id = request.data.get(field)
            if not ledger_id:
                setattr(tally_config, field, None)
                continue
            try:
                ledger = _Ledger.objects.get(id=ledger_id, organization=organization)
                setattr(tally_config, field, ledger)
            except _Ledger.DoesNotExist:
                logger.warning(
                    "Ignoring %s=%s — no such Ledger in org %s",
                    field, ledger_id, organization.id,
                )
        tally_config.save()

        tally_config.refresh_from_db()

        context = {"request": request, "organization": organization}
        response_serializer = TallyConfigSerializer(tally_config, context=context)

        message = (
            "Tally configuration updated successfully" if existing_config else "Tally configuration created successfully"
        )
        return Response(
            {"success": True, "message": message, "data": response_serializer.data},
            status=status.HTTP_200_OK if existing_config else status.HTTP_201_CREATED,
        )

    except Organization.DoesNotExist:
        return Response({"success": False, "message": "Organization not found"}, status=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        logger.error(f"Error in create_or_update_tally_config: {str(e)}")
        import traceback

        traceback.print_exc()
        return Response(
            {"success": False, "message": f"Error saving tally configuration: {str(e)}"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


# ---------------------------------------------------------------------------
# TallyConfigViewSet – kept as ViewSet since it uses router registration with
# custom actions (ledgers-by-parent-type).  Planned conversion to FBVs later.
# ---------------------------------------------------------------------------

@extend_schema(tags=["Tally Config ViewSet"])
class TallyConfigViewSet(viewsets.ModelViewSet):
    """ViewSet for TallyConfig with ledgers action."""

    serializer_class = TallyConfigSerializer
    permission_classes = [OrganizationAPIKeyOrBearerToken]

    def get_queryset(self):
        organization = self._get_organization()
        prefetch_fields = parent_group_fields()
        return (
            TallyConfig.objects.filter(organization=organization)
            .prefetch_related(*prefetch_fields)
            .select_related(
                *[f for f in adjustment_ledger_fields() if hasattr(TallyConfig, f)]
            )
            .order_by("-id")
        )

    def _get_organization(self):
        # get_organization_from_request enforces that the caller is actually
        # entitled to the org in the URL; the old version returned it from
        # the URL unchecked, so an API key issued for one org could read and
        # write another org's config.
        return get_organization_from_request(self.request, self.kwargs.get("org_id"))

    # Alias for backward compatibility
    get_organization = _get_organization

    def perform_create(self, serializer):
        # The organization is not a serializer field, so a plain create
        # left it null and the insert failed. It comes from the URL,
        # already checked against the caller's own org.
        organization = self._get_organization()
        if TallyConfig.objects.filter(organization=organization).exists():
            raise serializers.ValidationError(
                "This organisation already has a Tally configuration. "
                "Update that one instead."
            )
        serializer.save(organization=organization)

    def perform_update(self, serializer):
        serializer.save(organization=self._get_organization())

    def get_serializer_context(self):
        context = super().get_serializer_context()
        # The serializer needs the org to scope its ledger/parent-ledger
        # choices. It used to read ``request.user.organization``, which is
        # not a field on User, so every queryset came out empty and any
        # write that referenced a parent ledger failed validation.
        context["organization"] = self._get_organization()
        return context

    @extend_schema(
        summary="Get Ledgers by Parent Type",
        description="Get all ledgers for a specific parent type from TallyConfig",
        parameters=[
            OpenApiParameter(name="parent_type", required=True, type=OpenApiTypes.STR, location=OpenApiParameter.QUERY),
            OpenApiParameter(name="config_id", required=False, type=OpenApiTypes.UUID, location=OpenApiParameter.QUERY),
            OpenApiParameter(name="with_defaults", required=False, type=OpenApiTypes.BOOL, location=OpenApiParameter.QUERY),
        ],
        responses={200: LedgerSerializer(many=True)},
    )
    @action(detail=False, methods=["get"], url_path="ledgers")
    def get_ledgers_by_parent_type(self, request, org_id=None):
        """Get ledgers by parent type from TallyConfig."""
        parent_type = request.query_params.get("parent_type")
        config_id = request.query_params.get("config_id")
        # ``?with_defaults=1`` carries each party's remembered default line
        # ledger and stock item, the same five keys the ledger list sends.
        # Opt-in: only the party dropdowns ask for it, and it joins a
        # second table that means nothing for the other parent groups.
        with_defaults = str(request.query_params.get("with_defaults", "")).lower() in {
            "1", "true", "yes",
        }

        if not parent_type:
            return Response({"error": "parent_type parameter is required"}, status=status.HTTP_400_BAD_REQUEST)

        valid_parent_types = parent_group_fields()
        if parent_type not in valid_parent_types:
            return Response(
                {"error": f'Invalid parent_type. Must be one of: {", ".join(valid_parent_types)}'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization = self._get_organization()
        if not organization:
            return Response({"error": "Organization not found"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            if config_id:
                tally_config = TallyConfig.objects.get(id=config_id, organization=organization)
            else:
                tally_config = TallyConfig.objects.filter(organization=organization).first()

            if not tally_config:
                return Response({"error": "No TallyConfig found for this organization"}, status=status.HTTP_404_NOT_FOUND)

            parent_ledgers = getattr(tally_config, parent_type).all()

            # The combined groups replaced older ones. Until an
            # organisation re-saves its configuration only the old group
            # has rows, and answering "nothing configured" here would
            # empty the dropdown this scopes.
            if not parent_ledgers.exists():
                for older in REPLACED_PARENT_GROUPS.get(parent_type, ()):  # noqa: B007
                    fallback = getattr(tally_config, older).all()
                    if fallback.exists():
                        parent_ledgers = fallback
                        break

            if not parent_ledgers.exists():
                return Response(
                    {
                        "message": f"No {parent_type} configured in TallyConfig",
                        "config_id": str(tally_config.id),
                        "parent_type": parent_type,
                        "ledgers": [],
                    },
                    status=status.HTTP_200_OK,
                )

            ledgers = (
                Ledger.objects.filter(parent__in=parent_ledgers, organization=organization)
                .select_related("parent")
                .order_by("parent__parent", "name")
            )

            defaults_by_party = {}
            if with_defaults:
                # One query for the whole list, not one per row.
                defaults_by_party = {
                    row.party_id: row
                    for row in PartyLedgerDefault.objects
                    .filter(organization=organization)
                    .select_related("ledger", "stock_item")
                }

            grouped_ledgers = {}
            total_ledgers = 0
            for ledger in ledgers:
                parent_name = ledger.parent.parent
                parent_id = str(ledger.parent.id)
                if parent_name not in grouped_ledgers:
                    grouped_ledgers[parent_name] = {
                        "parent_id": parent_id,
                        "parent_name": parent_name,
                        "ledger_count": 0,
                        "ledgers": [],
                    }
                grouped_ledgers[parent_name]["ledgers"].append(
                    {
                        "id": str(ledger.id),
                        "master_id": ledger.master_id,
                        "alter_id": ledger.alter_id,
                        "name": ledger.name,
                        "alias": ledger.alias,
                        "opening_balance": str(ledger.opening_balance),
                        "gst_in": ledger.gst_in,
                        "company": ledger.company,
                        **(
                            party_default_fields(defaults_by_party.get(ledger.id))
                            if with_defaults
                            else {}
                        ),
                    }
                )
                grouped_ledgers[parent_name]["ledger_count"] += 1
                total_ledgers += 1

            return Response(
                {
                    "success": True,
                    "config_id": str(tally_config.id),
                    "parent_type": parent_type,
                    "total_parent_ledgers": parent_ledgers.count(),
                    "total_ledgers": total_ledgers,
                    "grouped_ledgers": grouped_ledgers,
                },
                status=status.HTTP_200_OK,
            )

        except TallyConfig.DoesNotExist:
            return Response({"error": "TallyConfig not found"}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            logger.error(f"Error retrieving ledgers by parent type: {str(e)}")
            return Response({"error": f"Error retrieving ledgers: {str(e)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        organization = self._get_organization()
        if isinstance(request.data, list):
            created_configs, errors = [], []
            for config_data in request.data:
                try:
                    serializer = self.get_serializer(data=config_data)
                    if serializer.is_valid():
                        serializer.save(organization=organization)
                        created_configs.append(serializer.data)
                    else:
                        errors.append({"data": config_data, "errors": serializer.errors})
                except Exception as e:
                    errors.append({"data": config_data, "error": str(e)})
            response_data = {
                "created": created_configs,
                "errors": errors,
                "created_count": len(created_configs),
                "error_count": len(errors),
            }
            if errors:
                return Response(response_data, status=status.HTTP_207_MULTI_STATUS)
            return Response(response_data, status=status.HTTP_201_CREATED)
        return super().create(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        return super().retrieve(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        return super().destroy(request, *args, **kwargs)


# ---------------------------------------------------------------------------
# GST Rate → Ledger Mapping endpoints
# ---------------------------------------------------------------------------


@extend_schema(tags=["Tally Config"])
@api_view(["GET"])
@permission_classes([OrganizationAPIKeyOrBearerToken])
def list_gst_rate_ledger_mappings(request, org_id):
    """List per-rate CGST/SGST/IGST ledger mappings for an organization.

    Wrapped in a defensive try — the FE hits this on every voucher detail
    page load, so a schema/DB issue here would 500 the whole detail
    screen (client reported "Failed to load purchase voucher"). We
    return an empty list on any exception and log the trace instead.
    """
    import logging
    _log = logging.getLogger(__name__)
    try:
        organization = get_object_or_404(Organization, id=org_id)
        mappings = (
            GstRateLedgerMapping.objects
            .filter(organization=organization)
            .select_related(
                "cgst_ledger", "sgst_ledger", "igst_ledger",
                "cgst_output_ledger", "sgst_output_ledger", "igst_output_ledger",
            )
            .order_by("rate")
        )
        serializer = GstRateLedgerMappingSerializer(mappings, many=True)
        return Response(
            {"success": True, "data": serializer.data},
            status=status.HTTP_200_OK,
        )
    except Exception as exc:
        _log.exception("list_gst_rate_ledger_mappings failed for org %s: %s", org_id, exc)
        return Response(
            {"success": False, "data": [], "error": str(exc)},
            status=status.HTTP_200_OK,
        )


@extend_schema(tags=["Tally Config"])
@api_view(["POST"])
@permission_classes([OrganizationAPIKeyOrBearerToken])
def upsert_gst_rate_ledger_mappings(request, org_id):
    """
    Bulk upsert GST rate → ledger mappings.

    Payload: {"mappings": [
        {"rate": "5.00",
         "cgst_ledger": "<uuid>", "sgst_ledger": "<uuid>", "igst_ledger": "<uuid>",
         "cgst_output_ledger": "<uuid>", "sgst_output_ledger": "<uuid>",
         "igst_output_ledger": "<uuid>"},
        ...
    ]}

    The plain columns are the INPUT side (tax paid on a purchase); the
    ``*_output_*`` ones are the tax charged on a sale. Both are
    optional and any omitted column is cleared.

    Each rate is unique per organization. Existing rows are updated; new rows are created.
    """
    organization = get_object_or_404(Organization, id=org_id)
    payload = request.data.get("mappings", [])
    if not isinstance(payload, list):
        return Response(
            {"success": False, "message": "`mappings` must be a list"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    saved, errors = [], []
    for entry in payload:
        try:
            rate_raw = entry.get("rate")
            try:
                rate = Decimal(str(rate_raw))
            except (InvalidOperation, TypeError):
                errors.append({"rate": rate_raw, "error": "Invalid rate"})
                continue

            # Derived from the model so a new column is saveable the
            # moment it exists, rather than silently dropped the way
            # the parent-group list was.
            ledger_columns = [
                field.name
                for field in GstRateLedgerMapping._meta.get_fields()
                if getattr(field, "many_to_one", False)
                and getattr(field, "related_model", None) is Ledger
            ]

            # Every id is checked against this organization. It was
            # taken on trust, so a caller could map another tenant's
            # ledger into their own GST configuration by id alone.
            defaults, rejected = {}, []
            for column in ledger_columns:
                ledger_id = entry.get(column) or None
                if ledger_id and not Ledger.objects.filter(
                    id=ledger_id, organization=organization,
                ).exists():
                    rejected.append(column)
                    ledger_id = None
                defaults[f"{column}_id"] = ledger_id

            if rejected:
                logger.warning(
                    "Ignoring %s on rate %s — not a ledger in org %s",
                    ", ".join(rejected), rate, organization.id,
                )
                errors.append({
                    "rate": str(rate),
                    "error": f"Not a ledger in this organization: {', '.join(rejected)}",
                })

            obj, _ = GstRateLedgerMapping.objects.update_or_create(
                organization=organization,
                rate=rate,
                defaults=defaults,
            )
            saved.append(GstRateLedgerMappingSerializer(obj).data)
        except Exception as e:
            errors.append({"entry": entry, "error": str(e)})

    return Response(
        {"success": not errors, "saved": saved, "errors": errors},
        status=status.HTTP_200_OK if not errors else status.HTTP_207_MULTI_STATUS,
    )


@extend_schema(tags=["Tally Config"])
@api_view(["DELETE"])
@permission_classes([OrganizationAPIKeyOrBearerToken])
def delete_gst_rate_ledger_mapping(request, org_id, mapping_id):
    """Delete a single GST rate ledger mapping."""
    organization = get_object_or_404(Organization, id=org_id)
    mapping = get_object_or_404(GstRateLedgerMapping, id=mapping_id, organization=organization)
    mapping.delete()
    return Response({"success": True}, status=status.HTTP_200_OK)
