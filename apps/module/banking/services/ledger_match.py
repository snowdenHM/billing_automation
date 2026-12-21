"""Pre-fill the Ledger column from the narration.

A bank narration carries the counterparty's name often enough to be worth
reading — ``NEFT DR-HDFC0000123-AGGARWAL TRADE LINK`` is the vendor the
operator was about to pick by hand. Same idea as the party matching
already shipped for bills, applied to the one string a statement gives us.

Containment rather than similarity: a narration is a field of codes with a
name buried in it, so comparing it *as a whole* to a ledger name scores
near zero however good the similarity function is. Asking instead whether
a known party's name appears inside it is both cheaper and more accurate.
Only a confident hit pre-fills — a wrong ledger that looks filled is worse
than an empty one, which is the rule the party-default memory is built on.
"""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

#: Below this many characters a party name matches by accident ("OM", "SBI").
MIN_NAME_LENGTH = 5


def _tokens(text):
    return re.sub(r"[^a-z0-9 ]+", " ", str(text or "").lower())


def party_ledger_candidates(organization):
    """``[(normalised_name, ledger)]`` for the org's vendors and customers.

    Scoped to the party groups the operator mapped — vendors for money
    out, customers for money in. A chart-of-accounts ledger is never
    offered here: an expense account's name does not appear in a narration.
    """
    if organization is None:
        return []
    try:
        from apps.module.tally.models import Ledger, TallyConfig

        config = TallyConfig.objects.filter(organization=organization).first()
        if config is None:
            return []
        parents = list(config.vendor_parents.all()) + list(config.customer_parents.all())
        if not parents:
            return []
        ledgers = (
            Ledger.objects
            .filter(organization=organization, parent__in=parents)
            .select_related("parent")
        )
        out = []
        for ledger in ledgers:
            name = " ".join(_tokens(ledger.name).split())
            if len(name) >= MIN_NAME_LENGTH:
                out.append((name, ledger))
        # Longest first: "ADITYA TRADE LINK PVT LTD" must win over
        # "ADITYA TRADE" when both exist and both appear.
        out.sort(key=lambda pair: len(pair[0]), reverse=True)
        return out
    except Exception as exc:
        logger.warning("Could not load party ledgers for narration match (%s)", exc)
        return []


def match_narration(description, candidates):
    """The party ledger named in *description*, or ``None``."""
    haystack = " ".join(_tokens(description).split())
    if not haystack:
        return None
    for name, ledger in candidates:
        if name in haystack:
            return ledger
    return None
