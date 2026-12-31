"""
Shared bill-ownership validation.

Determines whether an AI-extracted bill belongs to a given organization by
comparing the party identified in the ``from`` or ``to`` JSON field against
the organization's GST number and name.

Every bill-view file delegates to the helpers here instead of maintaining
its own copy of the matching logic.
"""

import logging
import re
from difflib import SequenceMatcher

from apps.common.utils import (
    calculate_string_similarity,
    normalize_company_name_enhanced,
)

logger = logging.getLogger(__name__)

# How alike two squashed names have to be before they are read as the
# same party. Tuned against the real mismatches on the production data
# and against the near-miss pairs that must stay apart ("Sharma Traders"
# and "Verma Traders"), so moving it is not a free knob.
SQUASHED_MATCH_RATIO = 0.90

# How alike two GST numbers have to be before a difference between them
# is read as an OCR misprint rather than as a different registration.
# Measured on the production data: the organisation's own bills scored
# 0.67 and above, bills belonging to other companies 0.47 and below.
GSTIN_MISREAD_RATIO = 0.60

# ---------------------------------------------------------------------------
# GST extraction helpers
# ---------------------------------------------------------------------------

_GST_PATTERNS = [
    r"GST\s*NO\.?\s*:?\s*([A-Z0-9]{15})",
    r"GSTIN/UIN\s*:?\s*([A-Z0-9]{15})",
    r"GSTIN\s*:?\s*([A-Z0-9]{15})",
    r"Tax\s*ID\s*:?\s*([A-Z0-9]{15})",
    r"UIN\s*:?\s*([A-Z0-9]{15})",
    r"Registration\s*No\.?\s*:?\s*([A-Z0-9]{15})",
    r"\b([A-Z0-9]{15})\b",
]


def extract_gst_from_address(address: str) -> str:
    """Try to find a 15-char GST number hidden in an address string."""
    if not address:
        return ""
    for pattern in _GST_PATTERNS:
        match = re.search(pattern, address.upper(), re.IGNORECASE)
        if match:
            gst = match.group(1).strip()
            logger.info("Found GST number in address: %s", gst)
            return gst
    return ""


# ---------------------------------------------------------------------------
# Internal comparison primitives
# ---------------------------------------------------------------------------

def _clean_gst(gst: str) -> str:
    return gst.replace(" ", "").replace("-", "").upper()


def _compare_gst(party_gst: str, org_gst: str) -> tuple[bool, bool]:
    """Return ``(exact_match, partial_match)`` for two GST strings."""
    if not party_gst or not org_gst:
        return False, False
    p, o = _clean_gst(party_gst), _clean_gst(org_gst)
    if p == o:
        return True, True
    if len(p) >= 10 and len(o) >= 10 and p[:10] == o[:10]:
        return False, True
    return False, False


# "M/s." opens a great many Indian invoices and is not part of anyone's
# name. Left in, it was two leading tokens that no comparison could get
# past: "M/s. Hostbooks Ltd." never looked like "HostBooks Limited".
_HONORIFICS = re.compile(
    r"^\s*(m\s*/?\s*s|messrs|messers)\b[\s.,:-]*",
    re.IGNORECASE,
)


def _strip_honorific(name: str) -> str:
    cleaned = _HONORIFICS.sub("", name or "", count=1)
    return cleaned or (name or "")


def _name_words(name: str) -> list[str]:
    return [
        w
        for w in normalize_company_name_enhanced(_strip_honorific(name)).lower().split()
        if w
    ]


def _squashed(name: str) -> str:
    """The name as one run of letters and digits.

    An invoice that prints "Host Books" and a registration that reads
    "HostBooks" are the same company; so are "Hostbook" and "HostBooks".
    Spacing and a dropped character are what OCR and typists get wrong,
    and neither survives being squashed and compared as a sequence.
    """
    return re.sub(r"[^a-z0-9]", "", "".join(_name_words(name)))


def _is_short_form(short: list[str], long: list[str]) -> bool:
    """Is *short* the opening of *long*, word for word?

    Correction 10: an organisation registered under a short trade name —
    "HostBooks" — against bills that print the registered one —
    "HostBooks Technologies" — scored about 0.57 on the word-overlap
    measure, under the 0.7 the name path needs, so every one of its own
    bills came back flagged External. The entity suffixes are already
    gone by this point, so what is left is the trade name, and a name
    that opens another is the same party under a shorter label.

    Only a leading run counts. "Sharma Traders" and "Verma Traders"
    share a word but neither opens the other, so they stay apart.
    """
    if not short or not long or len(short) >= len(long):
        return False
    if len(short[0]) < 3 or sum(len(w) for w in short) < 3:
        return False
    return long[: len(short)] == short


def _name_similarity(party_name: str, org_name: str) -> float:
    """Similarity score (0–1) using the shared enhanced normaliser.

    Both names are lowercased before comparison so that casing differences
    like 'HostBooks Limited' vs 'Hostbooks Limited' never cause a mismatch.
    """
    if not party_name or not org_name:
        return 0.0
    score = calculate_string_similarity(
        normalize_company_name_enhanced(_strip_honorific(party_name)).lower(),
        normalize_company_name_enhanced(_strip_honorific(org_name)).lower(),
    )
    if score >= 0.9:
        return score

    party_words, org_words = _name_words(party_name), _name_words(org_name)
    short, long = sorted((party_words, org_words), key=len)
    if _is_short_form(short, long):
        return max(score, 0.9)

    # Spacing and single-character slips, which is most of what the real
    # mismatches turned out to be: "Host Books Private Limited" and
    # "Hostbook Ltd" against a registration of "HostBooks Limited".
    #
    # Deliberately generous, because it is only reached when the two
    # GST numbers have not already contradicted each other — that check
    # runs first and stops a different company being adopted on the
    # strength of a similar name.
    a, b = _squashed(party_name), _squashed(org_name)
    if len(a) >= 5 and len(b) >= 5:
        ratio = SequenceMatcher(None, a, b).ratio()
        if ratio >= SQUASHED_MATCH_RATIO:
            return max(score, 0.9)

    return score


def _base_details(party_name, party_gst, org_name, org_gst):
    return {
        "extracted_party_name": party_name,
        "extracted_party_gst": party_gst,
        "organization_name": org_name,
        "organization_gst": org_gst,
    }


def _mismatch_message(check_field, bill_type, party_name, party_gst) -> str:
    """What the operator reads when the bill is not this organisation's.

    Wording is the client's. A bill the organisation received names its
    buyer (``to``); one the organisation issued itself — sales, receipt —
    names its seller (``from``).
    """
    party = (
        f"{party_name or 'Name not found'} "
        f"(GST No: {party_gst or 'not found'})"
    )
    opening = (
        "This bill is issued by"
        if check_field == "from"
        else f"This {bill_type} is issued to"
    )
    return (
        f"{opening} {party}, doesn't agree with the organization name "
        f"or GST no."
    )


def _wrong_feed_note(
    json_data, organization, check_field, bill_type, party_name
) -> str:
    """The whole message, when the bill is simply in the wrong feed.

    Replaces the generic mismatch line rather than being added to it: once
    we can say "this is a purchase bill", "doesn't agree with the
    organization name or GST no." is noise in front of it.

    A bill that fails its own side but names the organisation on the
    *other* one is not a stranger's document — it is this organisation's
    document in the wrong feed. The production data is mostly this: of
    thirteen sales vouchers flagged external, eleven named the
    organisation as the buyer, so they were purchase bills uploaded to
    the sales screen. "Doesn't agree with the organization name" is true
    of those and tells the operator nothing they can act on.

    Empty counts as no match here whatever the caller's ``allow_empty``
    says: a bill with no ``from`` at all must not be announced as one the
    organisation issued.
    """
    other = "to" if check_field == "from" else "from"
    try:
        matched = validate_bill_ownership(
            json_data, organization,
            check_field=other, allow_empty=False, bill_type=bill_type,
            _explain_other=False,
        )["is_valid"]
    except Exception:
        return ""
    if not matched:
        return ""
    who = party_name or "another party"
    if other == "to":
        return f"Issued by {who} to your organization — this is a purchase bill, not a sale."
    return f"Issued by your organization to {who} — this is a sales bill, not a purchase."


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def validate_bill_ownership(
    json_data: dict,
    organization,
    *,
    check_field: str = "to",
    allow_empty: bool = False,
    bill_type: str = "bill",
    _explain_other: bool = True,
) -> dict:
    """
    Validate whether a bill belongs to *organization*.

    Parameters
    ----------
    json_data : dict
        AI-extracted bill data containing ``from`` / ``to`` sub-dicts.
    organization :
        Organisation model instance (needs ``.name``, ``.gst_number``).
    check_field : ``'to'`` | ``'from'``
        Which JSON field holds the party that should match the org.
        Use ``'from'`` for tally vendor bills (vendor = org) and
        ``'to'`` for everything else (customer = org).
    allow_empty : bool
        When *True*, missing party info is treated as a pass (useful for
        expense receipts that lack a clear customer).
    bill_type : str
        Human-readable label used in log messages.

    Returns
    -------
    dict
        ``is_valid``, ``confidence`` (0–100), ``reason``, ``validation_details``
    """
    try:
        # ── extract party data ──────────────────────────────────────
        party_data = json_data.get(check_field, {})
        if isinstance(party_data, dict):
            party_name = party_data.get("name", "").strip()
            party_gst = party_data.get("gst_number", "").strip()
            party_address = party_data.get("address", "").strip()
        else:
            party_name = party_gst = party_address = ""

        if not party_gst and party_address:
            party_gst = extract_gst_from_address(party_address)

        org_name = getattr(organization, "name", "") or ""
        org_gst = getattr(organization, "gst_number", "") or ""

        # debug, not info: this runs once per row on every bills-list page.
        logger.debug(
            "Validating %s ownership — Party: %s (GST: %s) vs Org: %s (GST: %s)",
            bill_type, party_name, party_gst, org_name, org_gst,
        )

        # ── handle missing party info ──────────────────────────────
        if not party_name and not party_gst:
            if allow_empty:
                return {
                    "is_valid": True,
                    "confidence": 50,
                    "reason": (
                        f"✅ No {check_field} information found — "
                        f"assuming valid {bill_type} receipt"
                    ),
                    "validation_details": _base_details(
                        party_name, party_gst, org_name, org_gst,
                    ),
                }
            return {
                "is_valid": False,
                "confidence": 0,
                "reason": f"No {check_field} information found in {bill_type}",
                "validation_details": _base_details(
                    party_name, party_gst, org_name, org_gst,
                ),
            }

        # ── Priority 1: GST comparison ─────────────────────────────
        gst_score = 0
        exact, partial = _compare_gst(party_gst, org_gst)
        if exact:
            gst_score = 100
        elif partial:
            gst_score = 80

        # ── Priority 2: Name similarity ────────────────────────────
        name_score = 0
        name_sim = _name_similarity(party_name, org_name)
        if name_sim >= 0.9:
            name_score = 85
        elif name_sim >= 0.7:
            name_score = 65
        elif name_sim >= 0.5:
            name_score = 40

        # Two GST numbers that are both present and disagree normally
        # settle the question: they are different registrations, whatever
        # the names look like. The name rules are deliberately generous
        # about spacing and typos, and without this a bill billed to a
        # genuinely different company could be adopted on that generosity.
        #
        # Except that a GST number read off a scan is itself something
        # OCR gets wrong, and it gets it wrong in a recognisable way: a
        # handful of characters move, the rest of the 15 stay put. On the
        # production data the organisation's own bills came back as
        # 06AADCT2940H1ZG and 06AADCK9409H1ZG against a registration of
        # 06AADCK7940H1ZG — two to six characters out — while bills truly
        # billed elsewhere differed in nine or ten. The two populations do
        # not overlap, so a near-miss is read as a misread rather than as
        # a different taxpayer.
        #
        # Only ever when the name already matches outright. A similar
        # number against a different name is still a conflict.
        gst_ratio = (
            SequenceMatcher(None, _clean_gst(party_gst), _clean_gst(org_gst)).ratio()
            if party_gst and org_gst
            else 0.0
        )
        likely_misread = name_sim >= 0.9 and gst_ratio >= GSTIN_MISREAD_RATIO
        gst_conflict = bool(party_gst and org_gst and not partial and not likely_misread)

        # ── confidence (weighted) ──────────────────────────────────
        if gst_conflict:
            confidence = 0
        elif gst_score > 0 and name_score > 0:
            confidence = int(gst_score * 0.7 + name_score * 0.3)
        elif name_score >= 80:
            confidence = name_score
        else:
            confidence = max(gst_score, name_score)

        is_valid = confidence >= 60

        # ── build human-readable reason ────────────────────────────
        reasons: list[str] = []
        if gst_score >= 100:
            reasons.append(f"GST match: {party_gst}")
        elif gst_score >= 80:
            reasons.append(f"Partial GST match: {party_gst}")
        if name_score >= 65:
            reasons.append(
                f"Name match ({int(name_sim * 100)}%): "
                f"{party_name} ≈ {org_name}"
            )
        elif name_score >= 40:
            reasons.append(
                f"Partial name match ({int(name_sim * 100)}%): {party_name}"
            )

        if gst_conflict:
            reasons = [f"GST mismatch: {party_gst} vs {org_gst}"]
        elif likely_misread:
            # Said out loud, because the figure on the bill does not
            # match the one on file and somebody may want to correct it.
            reasons.append(
                f"GST {party_gst} read as a misprint of {org_gst}"
            )

        if is_valid:
            reason = f"✅ {'; '.join(reasons) or 'Match found'}"
        else:
            reason = _mismatch_message(
                check_field, bill_type, party_name, party_gst,
            )
            if _explain_other:
                reason = _wrong_feed_note(
                    json_data, organization, check_field, bill_type,
                    party_name,
                ) or reason

        return {
            "is_valid": is_valid,
            "confidence": confidence,
            "reason": reason,
            "validation_details": {
                **_base_details(party_name, party_gst, org_name, org_gst),
                "name_match_score": name_score,
                "gst_match_score": gst_score,
                "name_similarity": round(name_sim, 3),
            },
        }

    except Exception as e:
        logger.error("Error validating %s ownership: %s", bill_type, e)
        return {
            "is_valid": False,
            "confidence": 0,
            "reason": f"Validation error: {str(e)}",
            "validation_details": {"error": str(e)},
        }


def validate_bill_ownership_simple(
    json_data: dict,
    organization,
    **kwargs,
) -> tuple[bool, str]:
    """Backward-compatible wrapper returning ``(bool, reason_str)``."""
    result = validate_bill_ownership(json_data, organization, **kwargs)
    return result["is_valid"], result["reason"]
