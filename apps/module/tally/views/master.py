# apps/module/tally/views/master.py
"""
Master API views – processes incoming data from Tally (STOCKITEM, etc.).
Currently MasterAPIView – kept as APIView because it receives raw JSON payloads.
"""
import json
import logging

from django.db import transaction
from django.db.models import Q
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.permissions import OrganizationAPIKeyOrBearerToken
from apps.common.utils import get_organization_from_request

from ..models import StockItem

logger = logging.getLogger(__name__)


@extend_schema(tags=["Tally TCP"])
class MasterAPIView(APIView):
    """
    Stock-item master exchange with the Tally connector.

    Requires the org API key (``Authorization: Api-Key ...``) or an admin
    bearer token. Was previously AllowAny with the org taken from the URL.
    """

    permission_classes = [OrganizationAPIKeyOrBearerToken]

    def _get_organization(self):
        return get_organization_from_request(self.request, self.kwargs.get("org_id"))

    # Alias
    get_organization = _get_organization

    def dispatch(self, request, *args, **kwargs):
        logger.info(f"MasterAPIView - {request.method} {request.get_full_path()}")
        return super().dispatch(request, *args, **kwargs)

    @extend_schema(
        summary="Fetch Master Data / Organization Info",
        description="Returns basic organization details and optionally stock items.",
        responses={200: {"description": "Data retrieved successfully"}},
    )
    def get(self, request, *args, **kwargs):
        try:
            organization = self._get_organization()
            if not organization:
                return Response({"success": False, "error": "No organization found"}, status=status.HTTP_404_NOT_FOUND)

            stock_items_qs = StockItem.objects.filter(organization=organization).all()
            stock_items_data = [
                {
                    "id": str(item.id),
                    "master_id": item.master_id,
                    "alter_id": item.alter_id,
                    "name": item.name,
                    "parent": item.parent,
                    "unit": item.unit,
                    "category": item.category,
                    "gst_applicable": item.gst_applicable,
                    "item_code": item.item_code,
                    "alias": item.alias,
                    "company": item.company,
                }
                for item in stock_items_qs
            ]

            return Response(
                {
                    "success": True,
                    "message": "Data retrieved successfully",
                    "organization": {"id": str(organization.id), "name": organization.name},
                    "stock_items": stock_items_data,
                    "stock_items_count": stock_items_qs.count(),
                },
                status=status.HTTP_200_OK,
            )
        except Exception as e:
            logger.error(f"Error in MasterAPIView GET: {str(e)}")
            return Response({"success": False, "error": f"Failed to retrieve data: {str(e)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @extend_schema(
        summary="Process Master Data from Tally",
        description="Receives raw data from Tally and processes it directly to database. Currently supports STOCKITEM.",
        responses={200: {"description": "Data processed successfully"}},
    )
    def post(self, request, *args, **kwargs):
        try:
            organization = self._get_organization()
            if not organization:
                return Response(
                    {"success": False, "error": "Could not determine organization for this request."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            raw_data = request.body.decode("utf-8")

            try:
                parsed_data = json.loads(raw_data) if raw_data else {}
                data_keys = list(parsed_data.keys()) if isinstance(parsed_data, dict) else []

                stockitem_processing_result = None
                if isinstance(parsed_data, dict) and "STOCKITEM" in parsed_data:
                    stockitem_processing_result = self._process_stockitem_data(parsed_data["STOCKITEM"], organization)

            except json.JSONDecodeError:
                return Response({"error": "Invalid JSON data provided", "success": False}, status=status.HTTP_400_BAD_REQUEST)
            except Exception as e:
                logger.error(f"Error parsing data: {str(e)}")
                return Response({"error": f"Error processing data: {str(e)}", "success": False}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

            response_data = {
                "success": True,
                "message": "Data processed successfully",
                "organization": {
                    "id": str(organization.id) if organization else None,
                    "name": organization.name if organization else "TEST MODE",
                },
                "data_length": len(raw_data),
                "processed_data_types": data_keys,
            }
            if stockitem_processing_result:
                response_data["stockitem_processing"] = stockitem_processing_result

            return Response(response_data, status=status.HTTP_200_OK)

        except Exception as e:
            logger.error(f"Error in MasterAPIView: {str(e)}")
            return Response({"error": f"Failed to process incoming data: {str(e)}", "success": False}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _process_stockitem_data(self, stockitem_data, organization):
        """Process STOCKITEM data and save to database."""
        if not stockitem_data or not isinstance(stockitem_data, list):
            return {"success": False, "error": "No valid STOCKITEM data provided"}
        if not organization:
            return {"success": False, "error": "No organization available for processing"}

        created_items, failed_items, updated_items = [], [], []

        try:
            # Deliberately not one transaction around the whole batch. It
            # used to be, and a single item that broke the unique
            # constraint took the rest down with it: items already written
            # were rolled back, items after it failed with "current
            # transaction is aborted", and the response still reported
            # them as created. A savepoint per item keeps one bad master
            # from discarding a whole sync.
            for i, entry in enumerate(stockitem_data):
                try:
                    with transaction.atomic():
                        company = entry.get("Company", "").strip().replace("\r\n", "").replace("\n", "")
                        item_data = {
                            "master_id": entry.get("Master_Id", ""),
                            "alter_id": entry.get("Alter_id", ""),
                            "name": entry.get("Name", ""),
                            "parent": entry.get("Parent", ""),
                            "unit": entry.get("Unit", ""),
                            "category": entry.get("Category", ""),
                            "gst_applicable": entry.get("GstApplicable", ""),
                            "item_code": entry.get("Item_Code", ""),
                            "alias": entry.get("ALIAS", ""),
                            "company": company,
                            "organization": organization,
                        }

                        master_id = entry.get("Master_Id", "")
                        if master_id and organization:
                            stock_item = StockItem.objects.filter(
                                master_id=master_id, organization=organization
                            ).first()
                            if stock_item is None:
                                # An item the operator quick-added from a
                                # bill has no master_id until Tally creates
                                # it and sends it back here. Without this
                                # the acknowledgement arrives as a *second*
                                # row, and the two read identically in the
                                # masters list - except that picking the
                                # wrong one puts a line on a bill that
                                # Tally has never heard of.
                                #
                                # Adoption is narrow on purpose: same name,
                                # same company, and only a row that carries
                                # no id of its own. Two companies may each
                                # hold an item of one name and they are not
                                # the same item; merging those would be
                                # worse than the duplicate being removed.
                                stock_item = StockItem.objects.filter(
                                    organization=organization,
                                    name__iexact=item_data["name"],
                                    company=company,
                                ).filter(
                                    Q(master_id__isnull=True) | Q(master_id="")
                                ).first()
                            if stock_item is None:
                                stock_item = StockItem.objects.create(**item_data)
                                created = True
                            else:
                                for field, value in item_data.items():
                                    setattr(stock_item, field, value)
                                stock_item.save()
                                created = False
                        else:
                            # Tally sent no Master_Id. A blind create here
                            # raised a unique-constraint error on every
                            # re-sync of the same item, which is how the
                            # batch above came to be poisoned - and the
                            # item itself never updated.
                            stock_item = StockItem.objects.filter(
                                organization=organization,
                                name__iexact=item_data["name"],
                                company=company,
                            ).first()
                            if stock_item is None:
                                stock_item = StockItem.objects.create(**item_data)
                                created = True
                            else:
                                for field, value in item_data.items():
                                    setattr(stock_item, field, value)
                                stock_item.save()
                                created = False

                        item_response = {
                            "id": str(stock_item.id),
                            "master_id": stock_item.master_id,
                            "alter_id": stock_item.alter_id,
                            "name": stock_item.name,
                            "parent": stock_item.parent,
                            "unit": stock_item.unit,
                            "category": stock_item.category,
                            "gst_applicable": stock_item.gst_applicable,
                            "item_code": stock_item.item_code,
                            "alias": stock_item.alias,
                            "company": stock_item.company,
                        }
                        (created_items if created else updated_items).append(item_response)

                except Exception as item_error:
                    failed_items.append(
                        {"index": i + 1, "name": entry.get("Name", "Unknown"), "error": str(item_error), "data": entry}
                    )
                    continue

            return {
                "success": True,
                "created_count": len(created_items),
                "updated_count": len(updated_items),
                "failed_count": len(failed_items),
                "total_processed": len(stockitem_data),
                "created_items": created_items[:5],
                "updated_items": updated_items[:5],
                "failed_items": failed_items[:3] if failed_items else [],
            }

        except Exception as e:
            logger.error(f"Error in STOCKITEM bulk processing: {str(e)}")
            return {
                "success": False,
                "error": f"STOCKITEM bulk processing failed: {str(e)}",
                "created_count": len(created_items),
                "updated_count": len(updated_items),
                "failed_count": len(failed_items),
            }
