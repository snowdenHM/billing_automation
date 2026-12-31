# apps/module/tally/views/parent_ledger.py
"""
ParentLedger read-only views (ParentLedgerViewSet).
"""
import logging

from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema, OpenApiParameter
from drf_spectacular.openapi import OpenApiTypes
from django.db import transaction
from rest_framework import viewsets, status
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.response import Response

from apps.common.utils import get_organization_from_request
from apps.organizations.models import Organization

from ..models import Ledger, ParentLedger, TallyConfig
from ..serializers import ParentLedgerSerializer, LedgerSerializer
from .config import REPLACED_PARENT_GROUPS, parent_group_fields
from .helpers import NoPagination, OrganizationAPIKeyOrBearerToken

logger = logging.getLogger(__name__)


@extend_schema(tags=["Parent Ledgers"])
class ParentLedgerViewSet(viewsets.ReadOnlyModelViewSet):
    """ViewSet for getting ParentLedger options for TallyConfig forms."""

    serializer_class = ParentLedgerSerializer
    permission_classes = [OrganizationAPIKeyOrBearerToken]
    pagination_class = NoPagination

    def _get_organization(self):
        org_id = self.kwargs.get("org_id")
        if org_id:
            return get_object_or_404(Organization, id=org_id)
        if hasattr(self.request, "organization"):
            return self.request.organization
        if hasattr(self.request.user, "memberships"):
            membership = self.request.user.memberships.first()
            if membership:
                return membership.organization
        return None

    # Alias for backward compat
    get_organization = _get_organization

    def get_queryset(self):
        organization = self._get_organization()
        if not organization:
            return ParentLedger.objects.none()
        return ParentLedger.objects.filter(organization=organization).order_by("parent")

    def dispatch(self, request, *args, **kwargs):
        logger.info(f"ParentLedgerViewSet - {request.method} {request.get_full_path()}")
        return super().dispatch(request, *args, **kwargs)

    @extend_schema(
        summary="Get Ledgers by Parent Type",
        description="Get all ledgers for a specific parent type from TallyConfig",
        parameters=[
            OpenApiParameter(name="parent_type", required=True, type=OpenApiTypes.STR, location=OpenApiParameter.QUERY),
            OpenApiParameter(name="config_id", required=False, type=OpenApiTypes.UUID, location=OpenApiParameter.QUERY),
        ],
        responses={200: LedgerSerializer(many=True)},
    )
    @action(detail=False, methods=["get"], url_path="ledgers")
    def get_ledgers_by_parent_type(self, request, org_id=None):
        """Get ledgers by parent type from TallyConfig."""
        parent_type = request.query_params.get("parent_type")
        config_id = request.query_params.get("config_id")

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

            # Same fallback as the configs/ledgers copy of this endpoint:
            # a combined group that has not been saved yet reads from the
            # groups it replaced.
            if not parent_ledgers.exists():
                for older in REPLACED_PARENT_GROUPS.get(parent_type, ()):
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
            return Response(
                {"error": f"Error retrieving ledgers: {str(e)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


# ---------------------------------------------------------------------------
# Correction 44: import Tally's groups (parent ledgers)
# ---------------------------------------------------------------------------
#
# The ledger import already creates a ParentLedger row for whatever a
# ledger names as its parent, but that only ever yields the groups some
# ledger happens to sit under, with no nature attached. Tally's own
# group master carries both, and the nature — Assets, Liabilities,
# Income, Expenses — is what separates a balance-sheet group from an
# expense one. Only two fields are taken, which is all the connector
# sends and all anything here reads.

_NATURES = {
    "assets": "Assets",
    "asset": "Assets",
    "liabilities": "Liabilities",
    "liability": "Liabilities",
    "income": "Income",
    "revenue": "Income",
    "expenses": "Expenses",
    "expense": "Expenses",
}


def _normalise_nature(value):
    """Tally's nature spelled the way the rest of the app expects it."""
    text = str(value or "").strip()
    return _NATURES.get(text.lower(), text)[:64]


@extend_schema(
    summary="Import parent ledgers (groups) from Tally",
    description=(
        "Body shape:\n\n"
        "```json\n"
        '{"GROUP": [{"GroupName": "Sundry Creditors",\n'
        '            "NatureOfGroup": "Liabilities"}]}\n'
        "```\n\n"
        "A bare list is accepted too. Rows are matched on group name "
        "within the organisation, so re-sending the whole group master "
        "updates rather than duplicates."
    ),
    tags=["Tally · Master Sync"],
)
@api_view(["POST"])
@permission_classes([OrganizationAPIKeyOrBearerToken])
def parent_ledgers_import(request, org_id):
    organization = get_organization_from_request(request, org_id)
    if not organization:
        return Response(
            {"success": False, "error": "Could not determine organization for this request."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    data = request.data
    if isinstance(data, dict):
        rows = data.get("GROUP") or data.get("GROUPS") or data.get("PARENTLEDGER") or []
    elif isinstance(data, list):
        rows = data
    else:
        rows = []

    if not isinstance(rows, list) or not rows:
        return Response(
            {
                "success": False,
                "error": 'No group data provided. Expected {"GROUP": [...]} or a list.',
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    created, updated, failed = [], [], []

    for index, entry in enumerate(rows, start=1):
        if not isinstance(entry, dict):
            failed.append({"index": index, "error": "Entry is not an object"})
            continue

        name = ""
        for key in ("GroupName", "Group_Name", "Name", "Parent"):
            name = str(entry.get(key) or "").strip()
            if name:
                break
        if not name:
            failed.append({"index": index, "error": "Missing GroupName"})
            continue

        nature = ""
        for key in ("NatureOfGroup", "Nature_Of_Group", "Nature", "PrimaryGroup"):
            nature = _normalise_nature(entry.get(key))
            if nature:
                break

        # A savepoint per row, for the same reason the stock-item import
        # has one: a single bad group must not discard the batch.
        try:
            with transaction.atomic():
                row = ParentLedger.objects.filter(
                    organization=organization, parent__iexact=name,
                ).first()
                if row is None:
                    row = ParentLedger.objects.create(
                        organization=organization, parent=name[:255], nature=nature,
                    )
                    created.append({"id": str(row.id), "name": row.parent, "nature": row.nature})
                else:
                    # Only fill a nature we do not already hold; an import
                    # that arrives without one must not blank it.
                    if nature and row.nature != nature:
                        row.nature = nature
                        row.save(update_fields=["nature", "updated_at"])
                    updated.append({"id": str(row.id), "name": row.parent, "nature": row.nature})
        except Exception as exc:
            logger.exception("Parent ledger import failed for %r", name)
            failed.append({"index": index, "name": name, "error": str(exc)})

    return Response(
        {
            "success": True,
            "created_count": len(created),
            "updated_count": len(updated),
            "failed_count": len(failed),
            "created": created,
            "updated": updated,
            "failed": failed[:10],
        },
        status=status.HTTP_207_MULTI_STATUS if failed else status.HTTP_201_CREATED,
    )
