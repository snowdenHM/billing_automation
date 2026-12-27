from django.db import migrations


def clear_guesses(apps, schema_editor):
    """Blank the expense ledger the importer used to guess.

    With no supplier rule to go by it took the first ledger of the chart
    with "expense" in its name, so one ledger sat on every row. The same
    lookup is repeated here to find it. Only rows not yet posted are
    touched, and a ledger the supplier's own rule names is kept.
    """
    Row = apps.get_model("gst2a", "Gst2ARow")
    Ledger = apps.get_model("tally", "Ledger")
    TallyConfig = apps.get_model("tally", "TallyConfig")
    PartyLedgerDefault = apps.get_model("tally", "PartyLedgerDefault")

    pending = Row.objects.filter(
        expense_bill__isnull=True, vendor_bill__isnull=True,
        payment_bill__isnull=True, expense_ledger__isnull=False,
    )
    org_ids = pending.order_by().values_list("organization_id", flat=True).distinct()
    for org_id in list(org_ids):
        config = TallyConfig.objects.filter(organization_id=org_id).first()
        if config is None:
            continue
        ledgers = Ledger.objects.filter(
            organization_id=org_id,
            parent__in=config.chart_of_accounts_expense_parents.all(),
        )
        guess = (
            ledgers.filter(name__icontains="expense").first()
            or ledgers.filter(name__icontains="indirect").first()
            or ledgers.first()
        )
        if guess is None:
            continue
        ruled = PartyLedgerDefault.objects.filter(
            organization_id=org_id, ledger_id=guess.pk,
        ).values("party_id")
        (
            pending.filter(organization_id=org_id, expense_ledger_id=guess.pk)
            .exclude(vendor_ledger_id__in=ruled)
            .update(expense_ledger=None)
        )


class Migration(migrations.Migration):

    dependencies = [
        ("gst2a", "0002_voucher_type_and_date"),
        ("tally", "0068_partyledgerdefault_and_more"),
    ]

    operations = [
        migrations.RunPython(clear_guesses, migrations.RunPython.noop),
    ]
