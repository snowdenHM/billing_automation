# apps/module/zoho/views/helpers.py
"""
Shared zoho helpers used by credentials, sync, vendor, expense, and journal views.
"""
import json
import logging
from decimal import Decimal
import os

import requests
from django.db.models.functions import Lower
from django.utils import timezone

from ..models import ZohoCredentials, ZohoVendor, ZohoCustomer, ZohoChartOfAccount, ZohoTaxes
from apps.common.utils import (
    get_organization_from_request,  # noqa: F401 – re-exported
    calculate_string_similarity,
    normalize_company_name_enhanced,  # noqa: F401 – re-exported from common
    safe_numeric_string,  # noqa: F401 – re-exported from common
)
from apps.common.services.bill_analysis import (
    analyze_bill_bytes,
    get_vendor_bill_prompt,
)

logger = logging.getLogger(__name__)

# Seconds. An HTTP call with no timeout pins a worker indefinitely.
ZOHO_HTTP_TIMEOUT = 30


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------

def get_zoho_credentials(organization):
    """Get or create valid Zoho credentials for organization using environment variables."""
    client_id = os.getenv("ZOHO_CLIENT_ID")
    client_secret = os.getenv("ZOHO_CLIENT_SECRET")
    redirect_url = os.getenv("ZOHO_REDIRECT_URL")

    if not all([client_id, client_secret, redirect_url]):
        raise ValueError(
            "Zoho environment variables (ZOHO_CLIENT_ID, ZOHO_CLIENT_SECRET, ZOHO_REDIRECT_URL) are not configured"
        )

    try:
        credentials, created = ZohoCredentials.objects.get_or_create(
            organization=organization,
            defaults={
                "clientId": client_id,
                "clientSecret": client_secret,
                "redirectUrl": redirect_url,
                "organisationId": "",
            },
        )

        # Keep the stored app identity in step with the environment,
        # but only write when it has actually moved. This ran on every
        # Zoho call, so an unchanged deployment was issuing an UPDATE
        # per request for nothing.
        if not created:
            drifted = [
                field
                for field, value in (
                    ("clientId", client_id),
                    ("clientSecret", client_secret),
                    ("redirectUrl", redirect_url),
                )
                if getattr(credentials, field) != value
            ]
            if drifted:
                for field, value in (
                    ("clientId", client_id),
                    ("clientSecret", client_secret),
                    ("redirectUrl", redirect_url),
                ):
                    setattr(credentials, field, value)
                credentials.save(update_fields=drifted)

        if credentials.accessToken and not credentials.is_token_valid():
            if not credentials.refresh_token():
                credentials.accessToken = None
                credentials.refreshToken = None
                credentials.is_connected = False
                credentials.save(update_fields=["accessToken", "refreshToken", "is_connected"])

        return credentials
    except Exception as e:
        logger.error(f"Error managing Zoho credentials: {str(e)}")
        raise ValueError(f"Failed to get Zoho credentials: {str(e)}")


def refresh_zoho_access_token(current_token):
    """Refresh Zoho access token using refresh token."""
    refresh_token = current_token.refreshToken
    client_id = current_token.clientId
    client_secret = current_token.clientSecret

    # `current_token` is the ZohoCredentials row. This read used to say
    # `credentials`, a name that does not exist here, so every refresh
    # raised NameError - and since all five bill feeds refresh through
    # this function, a stale access token failed every Zoho sync with
    # "Sync failed: name 'credentials' is not defined".
    url = (
        f"{current_token.accounts_base}/oauth/v2/token?"
        f"refresh_token={refresh_token}&client_id={client_id}"
        f"&client_secret={client_secret}&grant_type=refresh_token"
    )

    try:
        response = requests.post(url, timeout=ZOHO_HTTP_TIMEOUT)
        if response.status_code == 200:
            new_access_token = response.json().get("access_token")
            current_token.accessToken = new_access_token
            current_token.save()
            return new_access_token
        else:
            logger.error(f"Failed to refresh token: {response.status_code} - {response.text}")
            return None
    except Exception as e:
        logger.error(f"Error refreshing token: {str(e)}")
        return None


# ---------------------------------------------------------------------------
# API request
# ---------------------------------------------------------------------------

#: Fallback when a credentials row predates ``api_domain``. India is the
#: right guess for this product's clients, and a wrong guess now fails
#: loudly through ZohoApiError rather than silently.
DEFAULT_ZOHO_API_DOMAIN = "https://www.zohoapis.in"


def zoho_api_base(credentials):
    """The Zoho API host for *credentials*.

    Zoho runs separate data centres and a token is only valid in the one
    that issued it. The host was hardcoded to ``.in`` in eight places,
    so an account on any other DC got "this user is not associated with
    any organization" — Zoho's way of saying "not here", which reads
    like a missing organisation.
    """
    base = getattr(credentials, "api_base", None)
    if base:
        return base
    domain = (getattr(credentials, "api_domain", "") or "").strip().rstrip("/")
    return domain or DEFAULT_ZOHO_API_DOMAIN


def zoho_api_url(credentials, path):
    """Absolute Books v3 URL for *path* on this account's data centre."""
    return f"{zoho_api_base(credentials)}/books/v3/{path.lstrip('/')}"


class ZohoApiError(Exception):
    """A Zoho Books API call that failed, carrying Zoho's own reason.

    ``requests`` raises HTTPError whose str() is
    "400 Client Error: for url: https://...?organization_id=...". That
    reached the operator verbatim: it names no cause, and it puts an
    internal URL on their screen. Zoho itself always replies with
    ``{"code": 57, "message": "You are not authorized ..."}`` — the
    actual answer — and that was going only to the log.

    So the body is parsed here and travels with the exception.
    """

    def __init__(self, message, *, status_code=None, zoho_code=None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.zoho_code = zoho_code

    def __str__(self):
        return self.message


def make_zoho_api_request(credentials, endpoint, method="GET", data=None):
    """Make authenticated request to Zoho API with proactive token refresh support."""
    if credentials.token_expiry and timezone.now() >= (credentials.token_expiry - timezone.timedelta(minutes=5)):
        if credentials.refreshToken:
            credentials.refresh_token()

    def _make_request(access_token):
        headers = {"Authorization": f"Zoho-oauthtoken {access_token}", "Content-Type": "application/json"}
        separator = "&" if "?" in endpoint else "?"
        url = (
            f"{zoho_api_base(credentials)}/books/v3/{endpoint}"
            f"{separator}organization_id={credentials.organisationId}"
        )

        if method == "GET":
            response = requests.get(url, headers=headers, timeout=30)
        elif method == "POST":
            response = requests.post(url, headers=headers, json=data, timeout=30)
        else:
            raise ValueError(f"Unsupported HTTP method: {method}")
        return response

    try:
        response = _make_request(credentials.accessToken)

        if response.status_code == 401:
            if not credentials.refreshToken:
                raise ValueError("Access token expired and no refresh token available. Please re-authenticate.")
            success = credentials.refresh_token()
            if not success:
                raise ValueError("Failed to refresh access token. Please re-authenticate.")
            response = _make_request(credentials.accessToken)

        response.raise_for_status()
        return response.json()

    except requests.RequestException as e:
        logger.error(f"Zoho API request failed: {str(e)}")
        resp = getattr(e, "response", None)

        if resp is None:
            # Never reached Zoho at all — DNS, TLS, timeout.
            raise ZohoApiError(
                "Could not reach Zoho Books. Check the server's network "
                "connection and try again."
            ) from e

        body, zoho_code, zoho_message = None, None, None
        try:
            body = resp.json()
            zoho_code = body.get("code")
            zoho_message = body.get("message")
            logger.error(f"Zoho API error response: {body}")
        except Exception:
            logger.error(f"Zoho API error response (raw): {resp.text[:500]}")

        # Zoho's own words first. They are written for the person who
        # has to fix it, and they distinguish a wrong organisation id
        # from an expired token from a missing scope — which the status
        # code alone cannot.
        if zoho_message:
            detail = zoho_message
            if zoho_code is not None:
                detail = f"{zoho_message} (Zoho code {zoho_code})"
        elif resp.status_code == 401:
            detail = (
                "Zoho rejected the access token. Reconnect this workspace "
                "to Zoho Books."
            )
        elif resp.status_code == 400:
            detail = (
                "Zoho rejected the request. The organisation ID is the "
                "usual cause — check it matches the Zoho Books account "
                "these credentials belong to."
            )
        else:
            detail = f"Zoho Books returned HTTP {resp.status_code}."

        raise ZohoApiError(
            detail, status_code=resp.status_code, zoho_code=zoho_code,
        ) from e


# ---------------------------------------------------------------------------
# Paged reads
# ---------------------------------------------------------------------------

#: Zoho's own ceiling. Asking for more is silently clamped, so sending
#: the maximum is the difference between one request and three.
ZOHO_MAX_PER_PAGE = 200

#: A stop so a server-side bug cannot turn a sync into an endless loop.
#: At 200 rows a page this is 40,000 contacts — far past any real
#: client, and the count is reported when it trips rather than silently
#: truncating.
_MAX_PAGES = 200


def fetch_all_zoho_pages(credentials, endpoint, collection):
    """Every row of a paged Zoho collection, not just the first page.

    Zoho caps a list response at 200 rows and reports the rest through
    ``page_context.has_more_page``. Reading the first page only looks
    like a working sync on a small test account and quietly loses most
    of a real one — a vendor that never arrived cannot be matched, so
    its bills land unassigned with nothing to say why.

    Returns ``(rows, truncated)``. ``truncated`` is True only if the
    page ceiling was reached, which means rows are genuinely missing.
    """
    separator = "&" if "?" in endpoint else "?"
    rows, page = [], 1

    while page <= _MAX_PAGES:
        payload = make_zoho_api_request(
            credentials,
            f"{endpoint}{separator}page={page}&per_page={ZOHO_MAX_PER_PAGE}",
        )
        batch = payload.get(collection) or []
        rows.extend(batch)

        context = payload.get("page_context") or {}
        # No page_context at all means an unpaged response: what came
        # back is everything. An empty batch means the same.
        if not context.get("has_more_page") or not batch:
            return rows, False
        page += 1

    logger.warning(
        "Zoho %s paging hit the %s-page ceiling at %s rows",
        endpoint, _MAX_PAGES, len(rows),
    )
    return rows, True


# ---------------------------------------------------------------------------
# Vendor / ledger lookup
# ---------------------------------------------------------------------------

def find_zoho_vendor_ledger_enhanced(company_name, organization, vendor_gst=None):
    """Find matching vendor using GST first, then enhanced name matching."""
    return _find_contact_enhanced(
        ZohoVendor, company_name, organization, vendor_gst, label="vendor",
    )


def _find_contact_enhanced(model, company_name, organization, gst=None, *, label="contact"):
    """GST-first, then name-based lookup of a Zoho contact.

    One body for both :class:`ZohoVendor` and :class:`ZohoCustomer`: the
    matching rules are a property of how Indian invoices identify a party,
    not of which side of the ledger the party sits on.
    """
    try:
        # 1. Exact GST match (most reliable)
        if gst and len(gst.strip()) >= 10:
            hit = model.objects.filter(organization=organization, gstNo=gst.strip()).first()
            if hit:
                logger.info("Found %s by exact GST match: %s", label, hit.companyName)
                return hit

        if not company_name:
            return None

        normalized_name = normalize_company_name_enhanced(company_name)

        # 2. Exact normalised name (case-insensitive)
        hit = model.objects.filter(organization=organization).annotate(
            lower_name=Lower("companyName"),
        ).filter(lower_name=normalized_name.lower()).first()
        if hit:
            logger.info("Found %s by exact name match: %s", label, hit.companyName)
            return hit

        # 3. Contains match
        hit = model.objects.filter(
            organization=organization, companyName__icontains=normalized_name,
        ).first()
        if hit:
            logger.info("Found %s by partial name match: %s", label, hit.companyName)
            return hit

        # 4. Fuzzy matching
        best_match, best_score = None, 0
        for candidate in model.objects.filter(organization=organization):
            score = calculate_string_similarity(
                normalized_name.lower(),
                normalize_company_name_enhanced(candidate.companyName).lower(),
            )
            if score > best_score and score > 0.8:
                best_match, best_score = candidate, score

        if best_match:
            logger.info("Found %s by fuzzy match (%.2f): %s", label, best_score, best_match.companyName)
            return best_match

        logger.warning("No %s found for: %s (GST: %s)", label, company_name, gst)
        return None

    except Exception as e:
        logger.error("Error finding %s: %s", label, e)
        return None


def find_zoho_customer_ledger_enhanced(company_name, organization, customer_gst=None):
    """Find a matching :class:`ZohoCustomer` — the sales-side mirror of
    :func:`find_zoho_vendor_ledger_enhanced`."""
    return _find_contact_enhanced(
        ZohoCustomer, company_name, organization, customer_gst, label="customer",
    )


#: Heads this never assigns on its own. Zoho posts the control accounts
#: itself and refuses them on a line, and a bank or cash head on a bill
#: line is not what the operator meant either. An operator can still
#: choose any of them by hand - this governs the automatic pick only.
#: Rows synced before ``accountType`` was stored carry "", which matches
#: nothing here and so is left selectable.
NEVER_AUTO_ASSIGNED = (
    "accounts_payable", "accounts_receivable",
    "bank", "cash", "credit_card",
)


def find_appropriate_zoho_coa_ledger(organization, item_description, ledger_type="vendor"):
    """Find appropriate chart of accounts ledger based on item description.

    ``ledger_type`` may be ``'vendor'``, ``'expense'``, or ``'journal'``
    — the keyword mappings are combined so a single function covers all cases.
    """
    try:
        all_coa = ZohoChartOfAccount.objects.filter(
            organization=organization,
        ).exclude(accountType__in=NEVER_AUTO_ASSIGNED)
        if not all_coa.exists():
            logger.warning(f"No Chart of Accounts found for organization {organization.id}")
            return None

        item_lower = (item_description or "").lower().strip()

        # Combined keyword mappings (vendor + expense + journal)
        keyword_mappings = {
            # Expense / purchase categories
            "purchase": ["purchase", "buying", "procurement"],
            "expense": ["expense", "cost", "expenditure"],
            "travel": ["travel expenses", "travelling", "conveyance"],
            "food": ["food", "meals", "refreshment", "pantry", "restaurant"],
            "office": ["office expenses", "office supplies", "stationery", "administrative", "admin"],
            "rent": ["rent", "rental"],
            "utilities": ["electricity", "water", "utilities", "telephone", "mobile"],
            "salaries": ["salary", "wages", "payroll"],
            "professional": ["professional fees", "consultant", "audit", "legal"],
            "marketing": ["marketing", "advertising", "promotion"],
            "repairs": ["repairs", "maintenance", "ami", "service"],
            "depreciation": ["depreciation", "amortization"],
            "insurance": ["insurance", "premium"],
            "fuel": ["fuel", "petrol", "diesel", "gas", "energy", "power"],
            "printing": ["printing", "photocopy"],
            "postage": ["postage", "courier"],
        }

        # Only a journal touches these. They used to be matched for every
        # feed, so a purchase line described "payable to Acme" picked the
        # creditors control account - which Zoho posts the bill's own
        # credit side to and refuses on a line.
        if ledger_type == "journal":
            keyword_mappings.update({
                "sales": ["sales", "revenue", "income"],
                "interest": ["interest income", "interest earned"],
                "cash": ["cash", "bank"],
                "receivable": ["receivable", "debtors"],
                "payable": ["payable", "creditors"],
            })

        for _category, keywords in keyword_mappings.items():
            for kw in keywords:
                if kw in item_lower:
                    match = all_coa.filter(accountName__icontains=kw).first()
                    if match:
                        logger.info(f"Found CoA by keyword '{kw}': {match.accountName}")
                        return match

        # Vendor-specific fallback: most commonly used CoA
        if ledger_type == "vendor":
            from django.db import models as _m
            from ..models import VendorZohoProduct

            common = (
                VendorZohoProduct.objects.filter(
                    zohoBill__organization=organization,
                    chart_of_accounts__isnull=False,
                )
                .values("chart_of_accounts")
                .annotate(usage_count=_m.Count("chart_of_accounts"))
                .order_by("-usage_count")
                .first()
            )
            if common:
                # Same exclusion as above: once a control account has been
                # posted to a few lines it would otherwise become "the
                # most common" and keep being chosen.
                coa = ZohoChartOfAccount.objects.filter(
                    id=common["chart_of_accounts"], organization=organization,
                ).exclude(accountType__in=NEVER_AUTO_ASSIGNED).first()
                if coa:
                    logger.info(f"Using most common CoA: {coa.accountName}")
                    return coa

        # Generic fallback
        for kw in ("expense", "general"):
            fallback = all_coa.filter(accountName__icontains=kw).first()
            if fallback:
                logger.info(f"Using default CoA: {fallback.accountName}")
                return fallback

        # Deliberately no "first account in the table" last resort. There
        # used to be one, and with no keyword match, no usage history and
        # no head named expense or general, it assigned whatever Zoho had
        # returned first - in a default chart, Accounts Payable. The bill
        # then failed at sync with "Involved account types are not
        # applicable", naming nothing, and the operator had never chosen
        # the account that broke it.
        #
        # An empty field is the better failure: the line is ringed in the
        # picker and the operator fills it in, which is the one thing a
        # guess can never be relied on to do correctly.
        logger.warning(
            "No chart-of-accounts match for %r; leaving the line empty for "
            "the operator to pick.", item_description,
        )
        return None

    except Exception as e:
        logger.error(f"Error finding appropriate CoA ledger: {str(e)}")
        return None


def find_appropriate_zoho_tax_ledger(organization, tax_type, tax_amount, rate=None):
    """The Zoho tax to put on a line, matched on RATE first.

    *rate* is the line's own GST rate as a percentage (5, 18, ...).

    This used to match on the tax NAME alone and return ``.first()``,
    which could not tell "CGST 2.5%" from "CGST 9%" — an organisation
    with several slabs got whichever row the database happened to
    return. It was also called once per bill with the bill-level totals,
    so every line on a mixed-rate bill was given the same tax and an
    exempt line was taxed.

    That matters more here than it would in Tally: Zoho Books recomputes
    the tax from the ``tax_id`` we send, so a wrong rate becomes a wrong
    invoice in the client's own books.

    ``tax_amount`` is kept for callers that still pass it positionally;
    the rate is what actually selects.
    """
    try:
        # A line that is genuinely zero-rated must not be given a taxed
        # ledger. Returning None leaves it untaxed, which is correct.
        if rate is not None and float(rate) == 0:
            return None

        if rate is not None:
            target = Decimal(str(rate))
            # Zoho splits an intra-state rate across CGST and SGST rows,
            # each at half, so a 5% line matches a 2.5% row. Try the
            # exact rate first, then the half.
            wanted = [target, target / 2] if tax_type in ("cgst", "sgst") else [target]

            # Name first, across every candidate rate. Matching the rate
            # without the name would let an 18% CGST line pick up an
            # "IGST 18%" row, which posts the wrong tax head.
            for value in wanted:
                hit = (
                    ZohoTaxes.objects
                    .filter(organization=organization, percentage=value)
                    .filter(taxName__icontains=tax_type)
                    .first()
                )
                if hit:
                    logger.info(
                        "Matched %s tax by rate %s%%: %s", tax_type, value, hit.taxName
                    )
                    return hit

            # A nameless match is only safe for IGST, which is a single
            # row at the full rate. For CGST/SGST it would be a coin
            # flip between the two heads and the wrong one posts wrongly.
            if tax_type == "igst":
                hit = (
                    ZohoTaxes.objects
                    .filter(organization=organization, percentage=target)
                    .first()
                )
                if hit:
                    logger.info("Matched igst tax by rate %s%%: %s", target, hit.taxName)
                    return hit
            logger.warning(
                "No Zoho tax at %s%% for %s in org %s — leaving the line untaxed "
                "rather than guessing a rate",
                rate, tax_type, organization.id,
            )
            # Deliberately no name-based fallback here. Guessing a rate
            # writes a wrong number into the client's books; an empty
            # tax is visible and gets fixed on the verify screen.
            return None

        tax_patterns = {
            "igst": ["igst", "integrated gst", "integrated goods", "inter state"],
            "cgst": ["cgst", "central gst", "central goods"],
            "sgst": ["sgst", "state gst", "state goods"],
            "gst": ["gst", "goods and service"],
            "vat": ["vat", "value added"],
        }

        patterns = tax_patterns.get(tax_type.lower(), [tax_type.lower()])

        # Exact then contains
        for pattern in patterns:
            hit = ZohoTaxes.objects.filter(organization=organization, taxName__iexact=pattern).first()
            if hit:
                logger.info(f"Found exact match {tax_type} tax: {hit.taxName}")
                return hit

        for pattern in patterns:
            hit = ZohoTaxes.objects.filter(organization=organization, taxName__icontains=pattern).first()
            if hit:
                logger.info(f"Found {tax_type} tax by pattern: {hit.taxName}")
                return hit

        # Vendor-specific fallback: most commonly used tax
        from django.db import models as _m
        from ..models import VendorZohoProduct

        common = (
            VendorZohoProduct.objects.filter(
                zohoBill__organization=organization,
                taxes__isnull=False,
            )
            .values("taxes")
            .annotate(usage_count=_m.Count("taxes"))
            .order_by("-usage_count")
            .first()
        )
        if common:
            tax = ZohoTaxes.objects.filter(id=common["taxes"], organization=organization).first()
            if tax:
                logger.info(f"Using most common tax: {tax.taxName}")
                return tax

        logger.warning(f"No appropriate {tax_type} tax ledger found")
        return None

    except Exception as e:
        logger.error(f"Error finding {tax_type} tax ledger: {str(e)}")
        return None


# ---------------------------------------------------------------------------
# OpenAI bill analysis
# ---------------------------------------------------------------------------

_ANALYSIS_FALLBACK = {
    "invoiceNumber": "", "dateIssued": "", "dueDate": "",
    "from": {"name": "", "address": "", "gst_number": ""},
    "to": {"name": "", "address": "", "gst_number": ""},
    "items": [], "total": 0, "igst": 0, "cgst": 0, "sgst": 0,
}


def analyze_zoho_bill(file_content, file_extension, label="zoho"):
    """Analyse a bill image/PDF via OpenAI — shared by vendor/expense/journal views."""
    logger.info("Starting %s bill analysis for file type: %s", label, file_extension)
    try:
        return analyze_bill_bytes(file_content, file_extension, get_vendor_bill_prompt())
    except Exception as e:
        logger.error("%s bill analysis failed: %s", label.capitalize(), e)
        return {**_ANALYSIS_FALLBACK, "error": f"Analysis failed: {e}"}


#: Zoho's wording when a chart-of-accounts head cannot be used on the
#: voucher being posted. It names nothing, so on its own it leaves the
#: operator rereading a bill with no idea which line to change.
_ACCOUNT_TYPE_REFUSAL = "account types are not applicable"


def _account_ids_in(payload):
    """Every chart-of-accounts id anywhere in a bill payload.

    Takes the dict or the JSON string, since the five feeds hold one or
    the other at the point where Zoho's refusal is read.
    """
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except (ValueError, TypeError):
            return []
    found = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key.endswith("account_id") and value:
                    found.append(str(value))
                else:
                    walk(value)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item)

    walk(payload)
    return list(dict.fromkeys(found))


def explain_account_type_refusal(organization, message, payload):
    """Add the accounts and their types to Zoho's unhelpful refusal.

    Zoho does not say which account it objected to, and the docs do not
    document which types each voucher accepts - so we cannot filter the
    picker in advance without guessing. What we can do is say what was
    actually sent, which turns an unactionable message into one the
    operator can act on.

    Any other message is returned untouched.
    """
    if _ACCOUNT_TYPE_REFUSAL not in (message or "").lower():
        return message

    ids = _account_ids_in(payload)
    if not ids:
        return message

    rows = ZohoChartOfAccount.objects.filter(
        organization=organization, accountId__in=ids,
    )
    named = [
        f"{row.accountName} ({row.accountType or 'type not synced yet'})"
        for row in rows
    ]
    if not named:
        return message

    return (
        f"{message} The accounts sent were: {', '.join(named)}. "
        "Zoho will not accept one of these on this voucher — change the "
        "line that uses it, then sync again."
    )


#: Zoho's wording when the vendor is not GST registered on its side and
#: the bill was not marked reverse charge.
_REVERSE_CHARGE_REFUSAL = "reverse charge should be applied"


def explain_reverse_charge_refusal(organization, message, payload):
    """Name the vendor Zoho considers unregistered, and the two ways out.

    Zoho's message says what rule was broken but not which vendor broke
    it, so the operator cannot tell whether the bill is wrong or the
    vendor master is.

    Any other message is returned untouched.
    """
    if _REVERSE_CHARGE_REFUSAL not in (message or "").lower():
        return message

    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except (ValueError, TypeError):
            return message
    if not isinstance(payload, dict):
        return message

    vendor_id = payload.get("vendor_id")
    vendor = None
    if vendor_id:
        vendor = ZohoVendor.objects.filter(
            organization=organization, contactId=str(vendor_id),
        ).first()

    who = f"{vendor.companyName}" if vendor else "this vendor"
    treatment = (vendor.gst_treatment or "") if vendor else ""
    seen = f" (Zoho holds it as '{treatment}')" if treatment else ""

    return (
        f"{message} Zoho treats {who} as not GST registered{seen}. "
        "Either tick Reverse Charge on the lines and sync again, or add "
        "the vendor's GST number in Zoho Books and set it to registered."
    )
