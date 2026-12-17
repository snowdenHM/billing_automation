"""Shared query filters for the bill list endpoints.

The Tally and Zoho list pages render from the same React component and
share one search box ("Search by name, status, uploader…"). Keeping the
translation of that box into a queryset in one place stops the two module
trees from drifting apart on what "search" means.
"""

import uuid

from django.db.models import Q


# Resolved header lookups, keyed by bill model. Populated lazily because
# resolving walks the model meta, and the list endpoints are hot.
_HEADER_LOOKUP_CACHE = {}

# The analysed party carries its name under a different field on each
# side: Tally parties are Ledger rows, Zoho parties are contacts.
_PARTY_NAME_FIELDS = ("name", "companyName")


def header_search_lookups(model):
    """Search lookups for the party name and document number columns.

    Both live on the analysed header rather than the bill, under a
    relation named differently in each module — ``analysed_headers`` on
    Tally, ``<type>zohobill`` on Zoho — and the party itself is ``vendor``
    on the purchase side and ``customer`` on the sales side. The relation
    is found by the shape of the model it points at instead of being
    enumerated per voucher type, so a new voucher type is searchable
    without touching this file.

    Returns:
        A list of ``__icontains`` lookup strings, empty when the model has
        no analysed header.
    """
    if model in _HEADER_LOOKUP_CACHE:
        return _HEADER_LOOKUP_CACHE[model]

    lookups = []
    for relation, field in model._meta.fields_map.items():
        header = field.related_model
        header_fields = {f.name for f in header._meta.get_fields()}
        if "bill_no" not in header_fields:
            continue
        party = next(
            (p for p in ("vendor", "customer") if p in header_fields), None
        )
        if party is None:
            continue

        lookups.append(f"{relation}__bill_no__icontains")
        party_fields = {
            f.name for f in header._meta.get_field(party).related_model._meta.get_fields()
        }
        for name_field in _PARTY_NAME_FIELDS:
            if name_field in party_fields:
                lookups.append(f"{relation}__{party}__{name_field}__icontains")
                break
        break

    _HEADER_LOOKUP_CACHE[model] = lookups
    return lookups


def apply_bill_search(queryset, term, name_field="bill_munshi_name"):
    """Filter *queryset* by the list page's single search box.

    Matches the same fields the UI shows in its columns — document name,
    status, uploader, any processing error, and the party name and
    invoice number off the analysed header — so a user searching for
    something visible on screen finds it.

    Args:
        queryset: Bill queryset to narrow.
        term: Raw search string; blank/None returns the queryset untouched.
        name_field: Model field holding the document name. Tally uses
            ``bill_munshi_name``, Zoho uses ``billmunshiName``.

    Returns:
        The filtered queryset. ``distinct()`` is kept as a guard: today a
        unique constraint holds every bill to one analysed header, so the
        join cannot repeat a row, but nothing in this function would
        notice if that constraint were relaxed.
    """
    term = (term or "").strip()
    if not term:
        return queryset

    matches = (
        Q(**{f"{name_field}__icontains": term})
        | Q(status__icontains=term)
        | Q(processing_error__icontains=term)
        | Q(uploaded_by__first_name__icontains=term)
        | Q(uploaded_by__last_name__icontains=term)
        | Q(uploaded_by__email__icontains=term)
    )
    for lookup in header_search_lookups(queryset.model):
        matches |= Q(**{lookup: term})

    return queryset.filter(matches).distinct()


def resolve_report_ids(request):
    """Explicit bill ids requested for an export.

    The report endpoints support two modes. Without ids they export every
    bill matching the status filter (the original behaviour, still used by
    any direct/API caller). With ids they export exactly that selection —
    which is what the "Download Excel" button sends once the user has
    ticked rows.

    Accepts a JSON list on a POST body or a comma-separated string on
    either POST or the query string. Sending ids by body keeps a
    hundred-odd UUIDs out of the URL, where they would risk tripping
    proxy request-line limits.

    Returns:
        ``None`` when the caller asked for no particular bills (export
        everything matching status), otherwise a list of validated UUID
        strings — possibly empty, which the caller should treat as
        "nothing selected" rather than "everything".
    """
    raw = None
    if request.method == "POST":
        raw = request.data.get("ids")
    if raw is None:
        raw = request.query_params.get("ids")
    if raw is None:
        return None

    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",")]
    else:
        parts = [str(p).strip() for p in raw]

    # Drop anything that isn't a UUID rather than letting it reach the
    # database, where a malformed value raises instead of simply not
    # matching.
    valid = []
    for part in parts:
        if not part:
            continue
        try:
            valid.append(str(uuid.UUID(part)))
        except (ValueError, AttributeError, TypeError):
            continue
    return valid
