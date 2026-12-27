"""Bank and contact details of a vendor or customer.

Only the account's own admins reach these endpoints. The list gives
masked values; the full ones come one party at a time, and every such
read is written to ``PartyDetailAccess`` along with every change.
"""

import logging
import re

from django.db import transaction
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.permissions import IsOrgAdminMember
from apps.common.services.field_crypto import DecryptionError
from apps.support.guards import NotImpersonated

from ..models import Ledger, PartyDetail, PartyDetailAccess, TallyConfig
from ..serializers import PartyDetailSerializer, mask_party_details

logger = logging.getLogger(__name__)

_PARTY_GROUP = re.compile(r"creditor|debtor", re.IGNORECASE)


def _is_party(ledger):
    """Is this ledger a vendor or customer, by group name or by setup?"""
    if _PARTY_GROUP.search(ledger.parent.parent or ""):
        return True
    config = TallyConfig.objects.filter(organization_id=ledger.organization_id).first()
    return bool(config) and (
        config.vendor_parents.filter(pk=ledger.parent_id).exists()
        or config.customer_parents.filter(pk=ledger.parent_id).exists()
    )


def _summary(row, values):
    return {
        **mask_party_details(values),
        "updated_at": row.updated_at,
        "updated_by": row.updated_by.email if row.updated_by else None,
    }


class _PartyDetailView(APIView):
    permission_classes = [IsAuthenticated, IsOrgAdminMember, NotImpersonated]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    def handle_exception(self, exc):
        if isinstance(exc, DecryptionError):
            logger.error("Party details could not be decrypted: check FIELD_ENCRYPTION_KEY.")
            return Response(
                {"error": "decryption_failed",
                 "message": "These details cannot be read right now. Please contact support."},
                status=status.HTTP_409_CONFLICT,
            )
        return super().handle_exception(exc)


class PartyDetailListView(_PartyDetailView):

    @extend_schema(summary="Masked bank and contact details, by ledger", tags=["Tally"])
    def get(self, request, org_id):
        details = {}
        for row in PartyDetail.objects.filter(
            organization_id=org_id,
        ).select_related("updated_by"):
            try:
                details[str(row.party_id)] = _summary(row, row.get_values())
            except DecryptionError:
                # One unreadable row must not hide the rest, and must not
                # look empty either — that would invite an overwrite.
                logger.error("Party details %s could not be decrypted.", row.pk)
                details[str(row.party_id)] = {"unreadable": True}
        return Response({"details": details})


class PartyDetailView(_PartyDetailView):

    def _party(self, org_id, party_ledger_id):
        return (
            Ledger.objects.select_related("parent")
            .filter(organization_id=org_id, id=party_ledger_id)
            .first()
        )

    @staticmethod
    def _not_found():
        return Response(
            {"error": "not_found", "message": "Ledger not found in this organization."},
            status=status.HTTP_404_NOT_FOUND,
        )

    @extend_schema(summary="One party's full bank and contact details", tags=["Tally"])
    def get(self, request, org_id, party_ledger_id):
        party = self._party(org_id, party_ledger_id)
        if party is None:
            return self._not_found()
        row = PartyDetail.objects.filter(organization_id=org_id, party=party).first()
        values = row.get_values() if row else {}
        if row:
            PartyDetailAccess.record(party, request.user, PartyDetailAccess.Action.VIEWED)
        return Response({f: values.get(f, "") for f in PartyDetail.FIELDS})

    @extend_schema(
        summary="Save one party's bank and contact details",
        description="Fields left out keep their value; an empty string clears one.",
        request=PartyDetailSerializer, tags=["Tally"],
    )
    def put(self, request, org_id, party_ledger_id):
        party = self._party(org_id, party_ledger_id)
        if party is None:
            return self._not_found()
        if not _is_party(party):
            return Response(
                {"error": "not_a_party",
                 "message": "Only vendor and customer ledgers can hold these details."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = PartyDetailSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            # The ledger row is the lock: a first save has no detail row yet.
            Ledger.objects.select_for_update().get(pk=party.pk)
            row = PartyDetail.objects.filter(organization_id=org_id, party=party).first()
            before = row.get_values() if row else {}
            after = {
                f: serializer.validated_data.get(f, before.get(f, ""))
                for f in PartyDetail.FIELDS
            }
            changed = [f for f in PartyDetail.FIELDS if after[f] != before.get(f, "")]
            if changed:
                PartyDetailAccess.record(
                    party, request.user, PartyDetailAccess.Action.UPDATED, changed,
                )
            if not any(after.values()):
                if row:
                    row.delete()
                return Response({"detail": None})
            if changed:
                row = row or PartyDetail(organization_id=org_id, party=party)
                row.set_values(after)
                row.updated_by = request.user
                row.save()
        return Response({"detail": _summary(row, after)})
