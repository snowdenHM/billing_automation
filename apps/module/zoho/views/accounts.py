"""Create a chart-of-accounts head in the client's Zoho Books.

The sibling module :mod:`contacts` used to say accounts were deliberately
not creatable, because an account is a structural decision belonging to
the accountant. That reasoning holds against *unconstrained* creation; it
does not hold against creation with the guard rails that module itself
built for vendors, and the product was already inconsistent — the Tally
side lets an operator create a ledger from the bill screen, so the same
act was allowed on one integration and refused on the other.

What stays refused is **tax codes**. The argument there is different and
still stands: a rate we invented ends up on a GST return, and no amount
of duplicate checking makes an invented rate correct.

So an account is created on the same terms as a vendor:

* the operator asks for it explicitly, having seen the fields;
* existing heads are looked for first, locally and in Zoho, and offered
  back instead;
* creating one anyway takes a second, deliberate call;
* it needs ``manage_masters``, which an Accountant does not have;
* only the handful of account types a bill line can legitimately use are
  accepted, so this cannot grow a bank, an equity or a control account.

Zoho's ``POST /chartofaccounts`` wants ``account_name`` and
``account_type``. ``GET /chartofaccounts`` has no name-contains filter,
so the remote duplicate check pulls the list and compares in Python —
a chart is small enough that this is cheaper than being wrong.
"""

import logging
import re

from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.common import roles
from apps.common.models import BillActivity
from apps.common.permissions import HasOrgPermission, requires
from apps.common.services.activity import record_activity

from ..models import ZohoChartOfAccount
from .contacts import _bill_for_activity
from .helpers import (
    ZohoApiError, get_organization_from_request, get_zoho_credentials,
    make_zoho_api_request,
)

logger = logging.getLogger(__name__)

#: What a bill or voucher line can legitimately post to. Zoho accepts
#: many more — bank, equity, accounts_payable — but those are the
#: structure of the books rather than a line on a bill, they already
#: exist in any real chart, and inventing one here is how a chart of
#: accounts quietly turns into a mess nobody can file a return from.
ACCOUNT_TYPES = (
    "expense",
    "cost_of_goods_sold",
    "other_expense",
    "income",
    "other_income",
    "fixed_asset",
    "other_current_asset",
)

_PUNCT = re.compile(r"[^a-z0-9]+")


def normalise_account_name(text):
    """A name reduced to what actually distinguishes it.

    "Office Rent", "office rent" and "Office  Rent." are one account,
    and treating them as three is how a duplicate gets created.

    The joining word goes too. Punctuation alone would strip the "&" of
    "Printing & Stationery" but keep the "and" of "Printing and
    Stationery", so the two spellings of one head would not match -
    and that spelling split is the most common one in an Indian chart
    of accounts.
    """
    words = _PUNCT.sub(" ", str(text or "").lower()).split()
    return " ".join(word for word in words if word != "and")


def _local_matches(organization, account_name):
    wanted = normalise_account_name(account_name)
    if not wanted:
        return []
    return [
        row for row in ZohoChartOfAccount.objects.filter(organization=organization)
        if normalise_account_name(row.accountName) == wanted
    ]


def _zoho_matches(credentials, account_name):
    """Heads already in Zoho that this workspace has not synced.

    Failure is not fatal: refusing to create an account because the
    *duplicate check* could not reach Zoho would be the wrong trade, so
    it is reported as an unchecked condition instead.
    """
    wanted = normalise_account_name(account_name)
    if not wanted:
        return [], None
    try:
        payload = make_zoho_api_request(credentials, "chartofaccounts")
    except ZohoApiError as exc:
        return [], exc.message
    except Exception:
        logger.exception("Zoho chart of accounts search failed")
        return [], "Zoho could not be searched for existing accounts."

    matches = []
    for account in payload.get("chartofaccounts") or []:
        label = account.get("account_name") or ""
        if normalise_account_name(label) == wanted:
            matches.append({
                "account_id": account.get("account_id"),
                "account_name": label,
                "account_type": account.get("account_type") or "",
            })
    return matches, None


def _upsert_local(organization, account_id, account_name, account_type=""):
    """Record the new head locally so no re-sync is needed.

    Without this the operator would create the account and still have to
    press Sync before they could pick it — the round trip this endpoint
    exists to remove.
    """
    row = ZohoChartOfAccount.objects.filter(
        organization=organization, accountId=account_id,
    ).first()
    if row is None:
        return ZohoChartOfAccount.objects.create(
            organization=organization,
            accountId=account_id,
            accountName=account_name,
            accountType=account_type,
        )
    row.accountName = account_name
    row.accountType = account_type or row.accountType
    row.save(update_fields=["accountName", "accountType"])
    return row


@extend_schema(
    summary="Create a chart-of-accounts head in Zoho Books",
    request={
        "application/json": {
            "type": "object",
            "properties": {
                "account_name": {"type": "string"},
                "account_type": {"type": "string", "enum": list(ACCOUNT_TYPES)},
                "description": {"type": "string"},
                "force": {"type": "boolean"},
                "bill_module": {"type": "string"},
                "bill_id": {"type": "string"},
            },
            "required": ["account_name", "account_type"],
        }
    },
    responses={
        201: {"description": "Account created in Zoho Books and recorded locally"},
        400: {"description": "Invalid request"},
        409: {"description": "Similar accounts already exist; resend with force"},
        502: {"description": "Zoho rejected the account"},
    },
    tags=["Zoho Ops"],
)
@requires(roles.MANAGE_MASTERS)
@api_view(["POST"])
@permission_classes([IsAuthenticated, HasOrgPermission])
def zoho_account_create_view(request, org_id):
    """Create one chart-of-accounts head in Zoho Books."""
    organization = get_organization_from_request(request, org_id=org_id)
    if not organization:
        return Response(
            {"detail": "Organization not found"},
            status=status.HTTP_404_NOT_FOUND,
        )

    data = request.data or {}
    account_name = str(data.get("account_name") or "").strip()
    if not account_name:
        return Response(
            {"detail": "account_name is required — it is the name Zoho displays."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    account_type = str(data.get("account_type") or "").strip().lower()
    if account_type not in ACCOUNT_TYPES:
        return Response({
            "detail": f"account_type must be one of: {', '.join(ACCOUNT_TYPES)}",
        }, status=status.HTTP_400_BAD_REQUEST)

    try:
        credentials = get_zoho_credentials(organization)
    except ValueError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    if not credentials.organisationId or not credentials.is_connected:
        return Response({
            "detail": (
                "This workspace is not connected to Zoho Books. Connect it "
                "from Config -> Credentials first."
            ),
        }, status=status.HTTP_400_BAD_REQUEST)

    force = bool(data.get("force"))
    search_warning = None

    if not force:
        local = _local_matches(organization, account_name)
        remote, search_warning = _zoho_matches(credentials, account_name)
        if local or remote:
            return Response({
                "detail": (
                    "An account with this name already exists. Pick it "
                    "instead of creating a second — two heads with one "
                    "name split the same expense in every report."
                ),
                "existing_local": [
                    {
                        "id": str(row.id),
                        "account_id": row.accountId,
                        "account_name": row.accountName,
                    }
                    for row in local
                ],
                "existing_in_zoho": remote,
                "search_warning": search_warning,
                "resend_with": {"force": True},
            }, status=status.HTTP_409_CONFLICT)

    # Capped at what the local column holds. Sending a longer name would
    # create it in Zoho at full length and record it here truncated, and
    # the two would stop matching on the next duplicate check.
    body = {
        "account_name": account_name[:100],
        "account_type": account_type,
    }
    description = str(data.get("description") or "").strip()
    if description:
        body["description"] = description[:500]

    try:
        payload = make_zoho_api_request(
            credentials, "chartofaccounts", method="POST", data=body,
        )
    except ZohoApiError as exc:
        return Response(
            {"detail": f"Zoho did not accept the account. {exc.message}",
             "zoho_code": exc.zoho_code},
            status=status.HTTP_502_BAD_GATEWAY,
        )
    except Exception:
        logger.exception("Creating a Zoho account failed")
        return Response(
            {"detail": "Could not create the account. Check the server logs."},
            status=status.HTTP_502_BAD_GATEWAY,
        )

    account = payload.get("chart_of_account") or payload.get("account") or {}
    account_id = account.get("account_id")
    if not account_id:
        # Zoho answered without an id, so there is nothing to record and
        # nothing to select. Saying "created" here would leave the
        # operator picking an account that is not there.
        logger.error("Zoho created an account but returned no account_id: %s", payload)
        return Response({
            "detail": (
                "Zoho accepted the account but did not return its id. "
                "Run the chart of accounts sync to pick it up."
            ),
        }, status=status.HTTP_502_BAD_GATEWAY)

    created_name = (account.get("account_name") or account_name)[:100]
    created_type = account.get("account_type") or account_type
    row = _upsert_local(organization, account_id, created_name, created_type[:50])

    bill = _bill_for_activity(
        organization, data.get("bill_module"), data.get("bill_id"),
    )
    if bill is not None:
        record_activity(
            bill, BillActivity.Action.EDITED,
            actor=request.user, organization=organization,
            summary=f"Created account {created_name} in Zoho Books"[:255],
            metadata={
                "created_in_zoho": "account",
                "account_id": account_id,
                "account_type": account_type,
                "forced_past_duplicates": force,
            },
        )

    logger.info(
        "Created Zoho account %s (%s) for organisation %s by %s",
        created_name, account_id, organization.id,
        getattr(request.user, "email", "?"),
    )

    return Response({
        "detail": f"{created_name} created in Zoho Books.",
        "id": str(row.id),
        "account_id": account_id,
        "account_name": created_name,
        "account_type": account_type,
        "search_warning": search_warning,
    }, status=status.HTTP_201_CREATED)
