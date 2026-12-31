"""Fill the combined groups from the ones they replace.

Every organisation already told us these answers, in three GST groups
and two account groups. Copying them means the new screen opens with
the configuration the operator has been running all along, rather than
five empty boxes and vouchers that cannot find a ledger.

  gst_parents              <- igst + cgst + sgst
  purchase_expense_parents <- purchase + expense chart of accounts
  adhoc_parents            <- expense chart of accounts (what the
                              Journal's line items used)
  balance_sheet_parents    <- vendor parents (what the Journal's
                              Paid/Payable row used)

Reversing drops the copies and leaves the old groups untouched.
"""

from django.db import migrations


COPIES = {
    "gst_parents": ("igst_parents", "cgst_parents", "sgst_parents"),
    "purchase_expense_parents": (
        "chart_of_accounts_parents", "chart_of_accounts_expense_parents",
    ),
    "adhoc_parents": ("chart_of_accounts_expense_parents",),
    "balance_sheet_parents": ("vendor_parents",),
}


def fill(apps, schema_editor):
    TallyConfig = apps.get_model("tally", "TallyConfig")
    for config in TallyConfig.objects.all():
        for target, sources in COPIES.items():
            field = getattr(config, target)
            if field.exists():
                continue
            parents = {
                parent
                for source in sources
                for parent in getattr(config, source).all()
            }
            if parents:
                field.set(parents)


def unfill(apps, schema_editor):
    TallyConfig = apps.get_model("tally", "TallyConfig")
    for config in TallyConfig.objects.all():
        for target in COPIES:
            getattr(config, target).clear()


class Migration(migrations.Migration):

    dependencies = [
        ("tally", "0075_combined_parent_groups"),
    ]

    operations = [
        migrations.RunPython(fill, unfill),
    ]
