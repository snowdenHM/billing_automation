"""Remember the ledger and stock item a party's bills post to.

The sibling of ``item_memory``: that one answers "what does this
*wording* mean", this one "what does this *party* post to". A supplier
sends twenty descriptions and posts all twenty to one purchase ledger,
so the per-wording mapping learns the same answer twenty times and still
has nothing for the twenty-first. The party-level answer covers the
whole bill from the first one.

Two rules, the same ones that keep item memory safe:

* **Scoped to the party**, inside the organisation. The party is the
  ledger on the voucher: the vendor on a purchase, the customer on a
  sale.

* **Only an unambiguous bill teaches.** A bill whose lines disagree
  about the ledger has no party-level answer in it, and guessing one
  would auto-fill a wrong ledger on every later bill — worse than
  filling nothing, because a field that looks filled does not get
  re-read. So: one line, or several lines that all landed on the same
  ledger. Anything else teaches nothing, for that half.

A hand-set default (``source="manual"``) always beats learning. Someone
sat on the suppliers screen and said what this party posts to; a bill
does not get to argue.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

logger = logging.getLogger(__name__)


def _single(values):
    """The one distinct value in *values*, or None if there isn't exactly one."""
    distinct = {v for v in values if v is not None}
    if len(distinct) != 1:
        return None
    return next(iter(distinct))


def remember_party_default(*, organization, party, products):
    """Record what *party*'s verified bill says its default line ledger is.

    *products* are the bill's product rows — ``taxes`` is the line ledger
    and ``stock_item`` the resolved item. The ledger and the stock item
    are decided independently: a bill can be unambiguous about one and
    not the other.

    Called when an operator verifies a bill. Never raises: failing to
    learn is not a reason to fail a verify the user asked for.
    """
    if not (organization and party):
        return None

    try:
        from django.db.models import F
        from apps.module.tally.models import PartyLedgerDefault

        rows = list(products or [])
        ledger = _single(getattr(p, "taxes", None) for p in rows)
        stock_item = _single(getattr(p, "stock_item", None) for p in rows)
        if ledger is None and stock_item is None:
            return None

        existing = PartyLedgerDefault.objects.filter(
            organization=organization, party=party,
        ).first()

        if existing is None:
            return PartyLedgerDefault.objects.create(
                organization=organization, party=party,
                ledger=ledger, stock_item=stock_item,
                source=PartyLedgerDefault.Source.LEARNED,
            )

        if existing.source == PartyLedgerDefault.Source.MANUAL:
            return existing

        # The newest answer wins — the operator is looking at the bill
        # and we are not. Only the halves this bill resolved are
        # written: a bill that was unambiguous about the ledger and said
        # nothing about the item must not erase the item.
        updates = {"hit_count": F("hit_count") + 1}
        if ledger is not None and existing.ledger_id != ledger.id:
            updates["ledger"] = ledger
        if stock_item is not None and existing.stock_item_id != stock_item.id:
            updates["stock_item"] = stock_item
        PartyLedgerDefault.objects.filter(pk=existing.pk).update(**updates)
        existing.refresh_from_db()
        return existing
    except Exception as exc:
        logger.warning("Could not remember party default (%s)", exc)
        return None


def remember_party_ledger_only(*, organization, party, products):
    """``remember_party_default`` for voucher types that have no inventory.

    An expense, payment or receipt line calls its line ledger
    ``chart_of_accounts`` and has no stock item at all. Translating the
    field name here rather than in each of the three views keeps the
    ambiguity rules in exactly one place.

    Passing ``stock_item=None`` on every row is what makes this safe:
    the update above writes only the halves a bill resolved, so a
    payment voucher cannot erase a stock item a purchase taught for the
    same party.
    """
    return remember_party_default(
        organization=organization, party=party,
        products=[
            SimpleNamespace(
                taxes=getattr(p, "chart_of_accounts", None), stock_item=None,
            )
            for p in (products or [])
        ],
    )


def recall_party_default(*, organization, party):
    """The ``PartyLedgerDefault`` row for this party, or None.

    The row rather than its halves, because a caller generally wants
    both; ``row.ledger`` and ``row.stock_item`` are each nullable.
    """
    if not (organization and party):
        return None

    try:
        from apps.module.tally.models import PartyLedgerDefault

        return (
            PartyLedgerDefault.objects
            .filter(organization=organization, party=party)
            .select_related("ledger", "stock_item")
            .first()
        )
    except Exception as exc:
        logger.warning("Could not recall party default (%s)", exc)
        return None


def resolve_line_defaults(*, mapped, party_default, rate_based_ledger):
    """The line ledger and stock-item name to pre-fill, in precedence order.

    Three things can answer "which ledger does this line post to", and
    the order between them is the whole point of having two memories:

    1. ``ItemDescriptionMapping`` for this exact wording from this exact
       party — the most specific statement anyone has made about this
       line, so it wins.
    2. ``PartyLedgerDefault`` for the party — still an answer a person
       gave, just about the party rather than the wording.
    3. The rate-based guess, which is a heuristic and loses to both.

    Same order for the stock item. Shared by both analysis paths in both
    voucher types so they cannot drift apart.
    """
    ledger = rate_based_ledger
    if mapped is not None and mapped.ledger_id:
        ledger = mapped.ledger
    elif party_default is not None and party_default.ledger_id:
        ledger = party_default.ledger

    if mapped is not None and mapped.stock_item_id:
        item_name = mapped.stock_item.name
    elif party_default is not None and party_default.stock_item_id:
        item_name = party_default.stock_item.name
    else:
        item_name = None

    return ledger, item_name

# ---------------------------------------------------------------------------
# Zoho Books
# ---------------------------------------------------------------------------
#
# Zoho's shape differs from Tally's in two ways that the functions above
# cannot absorb, so it gets its own pair rather than a wrapper:
#
# * The party is a ``ZohoVendor`` **or** a ``ZohoCustomer`` — two tables,
#   two nullable columns on the default row, not one ``party`` FK.
# * There is no item master. ``item_name`` on a Zoho line is free text,
#   so there is no stock-item half to remember at all.
#
# What is shared is the part that matters: ``_single`` above, the rule
# that only an unambiguous document teaches.


def _zoho_party_filter(party):
    """Which of the two party columns *party* belongs in."""
    from apps.module.zoho.models import ZohoCustomer

    key = "customer" if isinstance(party, ZohoCustomer) else "vendor"
    return {key: party}


def remember_zoho_party_account(*, organization, party, products):
    """Record the line account *party*'s verified document posts to.

    *products* are the document's line rows; the line account is
    ``chart_of_accounts``. Only an unambiguous document teaches — see
    ``_single``. Never raises.
    """
    if not (organization and party):
        return None

    try:
        from django.db.models import F
        from apps.module.zoho.models import ZohoPartyAccountDefault

        account = _single(
            getattr(p, "chart_of_accounts", None) for p in (products or [])
        )
        if account is None:
            return None

        party_filter = _zoho_party_filter(party)
        existing = ZohoPartyAccountDefault.objects.filter(
            organization=organization, **party_filter,
        ).first()

        if existing is None:
            return ZohoPartyAccountDefault.objects.create(
                organization=organization, account=account,
                source=ZohoPartyAccountDefault.Source.LEARNED,
                **party_filter,
            )

        if existing.source == ZohoPartyAccountDefault.Source.MANUAL:
            return existing

        updates = {"hit_count": F("hit_count") + 1}
        if existing.account_id != account.id:
            updates["account"] = account
        ZohoPartyAccountDefault.objects.filter(pk=existing.pk).update(**updates)
        existing.refresh_from_db()
        return existing
    except Exception as exc:
        logger.warning("Could not remember Zoho party default (%s)", exc)
        return None


def recall_zoho_party_account(*, organization, party):
    """*party*'s default account, shaped for ``resolve_line_defaults``.

    The adapter is here rather than in each of the four Zoho views so
    that precedence stays stated in exactly one place.
    ``stock_item_id=None`` is what tells ``resolve_line_defaults`` that
    this side has no inventory half.
    """
    if not (organization and party):
        return None

    try:
        from apps.module.zoho.models import ZohoPartyAccountDefault

        row = (
            ZohoPartyAccountDefault.objects
            .filter(organization=organization, **_zoho_party_filter(party))
            .select_related("account")
            .first()
        )
        if row is None or not row.account_id:
            return None

        # A head Zoho keeps for itself is never re-applied, even once it
        # has been learned. The operator did not really choose it: they
        # accepted what we pre-filled, and before this guard the same
        # control account came back on every later bill for the party.
        from apps.module.zoho.views.helpers import NEVER_AUTO_ASSIGNED

        if (row.account.accountType or "") in NEVER_AUTO_ASSIGNED:
            return None

        return SimpleNamespace(
            ledger=row.account, ledger_id=row.account_id, stock_item_id=None,
        )
    except Exception as exc:
        logger.warning("Could not recall Zoho party default (%s)", exc)
        return None


def remember_party_inventory(*, organization, party, enable_inventory):
    """Record how this party's bills should post: with stock items or not.

    Correction 44. The organisation-wide "Inventory sync" switch was the
    only answer available, and it is the wrong shape: a client buys
    goods from some suppliers and services from others, and one switch
    makes every bill wrong for half of them. The voucher carries its own
    choice now, and this is where that choice becomes a rule — so the
    next bill from the same supplier arrives already set.

    Written on the same row as the party's default ledger and stock item
    (``PartyLedgerDefault``), because it answers the same question:
    "how do this party's bills normally post". ``None`` clears the rule.

    Unlike the ledger half, this is NOT timid: the operator flipped a
    switch on a voucher for this party, which is an unambiguous answer
    on its own. Nothing here looks at ``source`` — a hand-set ledger and
    a learned inventory rule coexist on one row without touching each
    other.
    """
    if not (organization and party):
        return None

    try:
        from apps.module.tally.models import PartyLedgerDefault

        if enable_inventory is None:
            # Clearing a rule that was never written would create a row
            # remembering nothing, which the table refuses outright.
            row = PartyLedgerDefault.objects.filter(
                organization=organization, party=party,
            ).first()
            if row is None or row.inventory_enabled is None:
                return row
            row.inventory_enabled = None
            row.save(update_fields=["inventory_enabled", "last_used_at"])
            return row

        row, created = PartyLedgerDefault.objects.get_or_create(
            organization=organization, party=party,
            defaults={
                "inventory_enabled": enable_inventory,
                "source": PartyLedgerDefault.Source.LEARNED,
            },
        )
        if not created and row.inventory_enabled != enable_inventory:
            row.inventory_enabled = enable_inventory
            row.save(update_fields=["inventory_enabled", "last_used_at"])
        return row
    except Exception as exc:
        logger.warning("Could not remember party inventory rule (%s)", exc)
        return None
