# apps/module/tally/views/ledger.py
"""
Ledger CRUD views used by the Tally TCP connector to push the chart of
accounts into BillMunshi.
"""
import logging

from django.db import transaction
from drf_spectacular.utils import extend_schema
from rest_framework import viewsets, status
from rest_framework.response import Response

from apps.common.permissions import OrganizationAPIKeyOrBearerToken
from apps.common.utils import get_organization_from_request

from ..ledger_usage import expense_parent_names, ledger_voucher_counts
from ..models import Ledger, ParentLedger
from ..serializers import LedgerSerializer, LedgerBulkCreateSerializer
from .helpers import clean_decimal_value

logger = logging.getLogger(__name__)


@extend_schema(tags=["Tally TCP"])
class LedgerViewSet(viewsets.GenericViewSet):
    """
    Ledger list + bulk-create for the Tally connector.

    Requires the org API key (``Authorization: Api-Key ...``) or an admin
    bearer token. Was previously unauthenticated with the org taken from
    the URL, which exposed every tenant's chart of accounts.
    """

    serializer_class = LedgerSerializer
    permission_classes = [OrganizationAPIKeyOrBearerToken]

    def get_queryset(self):
        organization = self._get_organization()
        if organization:
            return Ledger.objects.filter(organization=organization).select_related("parent")
        # Never fall back to Ledger.objects.all().
        return Ledger.objects.none()

    def _get_organization(self):
        return get_organization_from_request(self.request, self.kwargs.get("org_id"))

    # Alias for backward compat
    get_organization = _get_organization

    def dispatch(self, request, *args, **kwargs):
        logger.info(f"LedgerViewSet - {request.method} {request.get_full_path()}")
        return super().dispatch(request, *args, **kwargs)

    @extend_schema(
        summary="List Ledgers",
        description="Get all ledgers for the organization grouped by parent ledger",
        responses={200: LedgerSerializer(many=True)},
    )
    def list(self, request, *args, **kwargs):
        queryset = self.get_queryset()

        # Correction 28: the chart-of-accounts page asks for usage with
        # ``?with_usage=1``. It is opt-in because it walks every voucher
        # relation, and the Tally connector — which calls this endpoint
        # on a schedule and only reads the master fields — should not
        # pay for a column it never shows.
        with_usage = str(request.query_params.get("with_usage", "")).lower() in {
            "1", "true", "yes",
        }
        voucher_counts = {}
        expense_parents = set()
        if with_usage:
            organization = self._get_organization()
            if organization:
                voucher_counts = ledger_voucher_counts(organization)
                expense_parents = expense_parent_names(organization)

        grouped_ledgers = {}
        for ledger in queryset:
            parent_name = ledger.parent.parent if ledger.parent else "Uncategorized"
            parent_id = str(ledger.parent.id) if ledger.parent else "uncategorized"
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
                        {
                            "voucher_count": voucher_counts.get(ledger.id, 0),
                            "is_expense_ledger": parent_name in expense_parents,
                        }
                        if with_usage
                        else {}
                    ),
                }
            )
            grouped_ledgers[parent_name]["ledger_count"] += 1

        # Correction 34: when the chart of accounts last came over from
        # Tally. Nothing here tracked it, but every ledger row is stamped
        # as it is written, so the newest row is the time of the last
        # import. Null until a first import has happened.
        last_sync = queryset.order_by("-created_at").values_list(
            "created_at", flat=True
        ).first()

        return Response(
            {
                "success": True,
                "total_parents": len(grouped_ledgers),
                "total_ledgers": queryset.count(),
                "last_ledger_sync": last_sync,
                "grouped_ledgers": grouped_ledgers,
            }
        )

    @extend_schema(
        summary="Bulk Create Ledgers from Tally",
        description="Create multiple ledgers from Tally data format.",
        request=LedgerBulkCreateSerializer,
        responses={201: LedgerSerializer(many=True)},
    )
    def create(self, request, *args, **kwargs):
        organization = self._get_organization()
        if not organization:
            return Response(
                {"error": "Could not determine organization for this request."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not request.data:
            return Response({"error": "No data provided"}, status=status.HTTP_400_BAD_REQUEST)

        # Extract LEDGER data
        if isinstance(request.data, dict):
            ledger_data = request.data.get("LEDGER", [])
        elif isinstance(request.data, list):
            ledger_data = request.data
        else:
            return Response(
                {"error": "Invalid data format. Expected object with LEDGER key or array of ledgers."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not ledger_data:
            return Response({"error": "No Ledger Data Provided in LEDGER key"}, status=status.HTTP_400_BAD_REQUEST)

        created_ledgers, failed_ledgers = [], []

        try:
            with transaction.atomic():
                for i, entry in enumerate(ledger_data):
                    try:
                        parent_name = (entry.get("Parent", "") or "").strip() or "Uncategorized"
                        parent_ledger, _ = ParentLedger.objects.get_or_create(
                            parent=parent_name, organization=organization
                        )

                        opening_balance = clean_decimal_value(str(entry.get("OpeningBalance", "0")).strip())
                        master_id = (entry.get("Master_Id", "") or "").strip()

                        if master_id:
                            existing = Ledger.objects.filter(master_id=master_id, organization=organization).first()
                            if existing:
                                failed_ledgers.append(
                                    {
                                        "index": i + 1,
                                        "name": entry.get("Name", "Unknown"),
                                        "master_id": master_id,
                                        "error": f"Duplicate master_id: {master_id}",
                                        "existing_ledger": existing.name,
                                        "data": entry,
                                    }
                                )
                                continue

                        ledger_instance = Ledger.objects.create(
                            master_id=master_id,
                            alter_id=entry.get("Alter_id", "") or entry.get("Alter_Id", ""),
                            name=entry.get("Name", ""),
                            parent=parent_ledger,
                            alias=entry.get("ALIAS", ""),
                            opening_balance=opening_balance,
                            gst_in=entry.get("GSTIN", ""),
                            company=entry.get("Company", ""),
                            organization=organization,
                        )
                        created_ledgers.append(
                            {
                                "id": str(ledger_instance.id),
                                "master_id": ledger_instance.master_id,
                                "alter_id": ledger_instance.alter_id,
                                "name": ledger_instance.name,
                                "parent": ledger_instance.parent.parent,
                                "alias": ledger_instance.alias,
                                "opening_balance": str(ledger_instance.opening_balance),
                                "gst_in": ledger_instance.gst_in,
                                "company": ledger_instance.company,
                            }
                        )
                    except Exception as e:
                        failed_ledgers.append(
                            {"index": i + 1, "name": entry.get("Name", "Unknown"), "error": str(e), "data": entry}
                        )
                        continue

            # The parent-ledger mappings are seeded when the TallyConfig
            # row is created, which happens long before a TCP exists — so
            # the groups they point at are placeholders, and anything the
            # defaults could not name stayed empty. Tally's own groups have
            # just landed, so this is the moment to fill whatever is still
            # blank. Only empty mappings are touched; a hand-made choice
            # survives.
            if created_ledgers:
                try:
                    from ..models import TallyConfig
                    from ..signals import fill_empty_config_parents

                    config = TallyConfig.objects.filter(organization=organization).first()
                    if config:
                        fill_empty_config_parents(config)
                except Exception:
                    logger.exception(
                        "Could not fill parent-ledger mappings after import for org %s",
                        organization.id,
                    )

            response_data = {
                "success": True,
                "created_count": len(created_ledgers),
                "failed_count": len(failed_ledgers),
                "created_ledgers": created_ledgers,
                "failed_ledgers": failed_ledgers[:10] if failed_ledgers else [],
            }
            if failed_ledgers:
                return Response(response_data, status=status.HTTP_207_MULTI_STATUS)
            return Response(response_data, status=status.HTTP_201_CREATED)

        except Exception as e:
            logger.error(f"Error in bulk creation: {str(e)}")
            return Response(
                {"error": f"Bulk creation failed: {str(e)}", "created_count": len(created_ledgers), "failed_count": len(failed_ledgers)},
                status=status.HTTP_400_BAD_REQUEST,
            )
