"""
How much each ledger is actually used — Correction 28.

The chart of accounts asked for a "No of Vouchers Processed" column.
"Used by" is not one relation: a ledger can be the party on a voucher,
the account on one of its lines, the ledger a GST line posts to, or the
one a cess / discount / round-off adjustment points at. Counting only
one of those would understate a ledger that is mostly used as the other.

So the relations are discovered rather than listed. Every FK that points
at ``Ledger`` is walked, and each hit is attributed to the voucher it
belongs to — the analysed bill itself, or the analysed bill its row
hangs off. Counting vouchers, not rows, is the point: a bill with four
GST lines on one ledger is one voucher, not four, and a ledger that is
both the party and a line on the same voucher is still one.

Discovery also means a voucher type added later is counted without
anyone remembering to come back here.
"""

from collections import defaultdict

from django.apps import apps


def _voucher_relations():
    """(model, ledger_field_name, voucher_id_path) for every FK to Ledger.

    ``voucher_id_path`` is the column to group by: the row's own id when
    the row IS the voucher, otherwise the FK column that points at it.
    Relations that are not part of a voucher — the item-description
    memory, for instance — are left out.
    """
    Ledger = apps.get_model("tally", "Ledger")
    out = []
    for rel in Ledger._meta.related_objects:
        model = rel.related_model
        name = model.__name__
        if not name.startswith("Tally"):
            continue
        if name.endswith("AnalyzedBill"):
            out.append((model, rel.field.name, "id"))
            continue
        # A line, a GST row or a consolidated row: find the FK back to
        # the analysed bill it belongs to.
        parent = next(
            (
                f.name
                for f in model._meta.fields
                if f.is_relation
                and f.related_model is not None
                and f.related_model.__name__.endswith("AnalyzedBill")
            ),
            None,
        )
        if parent:
            out.append((model, rel.field.name, f"{parent}_id"))
    return out


def ledger_voucher_counts(organization):
    """``{ledger_id: number of vouchers that reference it}``.

    One grouped query per relation, then the voucher ids are unioned per
    ledger in Python — that is what de-duplicates a ledger used twice on
    the same voucher, which SQL cannot do across separate tables without
    a UNION the ORM will not build for us.
    """
    seen = defaultdict(set)
    for model, ledger_field, voucher_path in _voucher_relations():
        rows = (
            model.objects.filter(
                organization=organization, **{f"{ledger_field}__isnull": False}
            )
            .values_list(f"{ledger_field}_id", voucher_path)
            .iterator(chunk_size=5000)
        )
        for ledger_id, voucher_id in rows:
            if voucher_id is not None:
                seen[ledger_id].add(voucher_id)
    return {ledger_id: len(ids) for ledger_id, ids in seen.items()}


# Parent groups whose ledgers are offered as the expense / purchase
# account on a bill line. Read from the workspace's own Tally setup, so
# a workspace that files purchases under a group of its own is answered
# correctly rather than against a hard-coded list.
_EXPENSE_PARENT_CONFIG = (
    "chart_of_accounts_expense_parents",
    "chart_of_accounts_parents",
)


def expense_parent_names(organization):
    """Names of the parent groups that make a ledger an expense ledger."""
    TallyConfig = apps.get_model("tally", "TallyConfig")
    config = TallyConfig.objects.filter(organization=organization).first()
    names = set()
    if config:
        for field in _EXPENSE_PARENT_CONFIG:
            manager = getattr(config, field, None)
            if manager is None:
                continue
            names.update(p.parent for p in manager.all() if p.parent)
    return names
