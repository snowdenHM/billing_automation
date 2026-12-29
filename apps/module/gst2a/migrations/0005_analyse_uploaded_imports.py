"""Keep the rows of earlier uploads in GST Transactions.

They used to be listed there as soon as the file was uploaded. Now that
takes Analyze, so the files already uploaded are marked as analysed.
"""

from django.db import migrations


def mark_analysed(apps, schema_editor):
    Gst2AImport = apps.get_model("gst2a", "Gst2AImport")
    Gst2AImport.objects.filter(
        status="Parsed", rows__isnull=False,
    ).update(status="Imported")


class Migration(migrations.Migration):

    dependencies = [
        ("gst2a", "0004_payment_ledger"),
    ]

    operations = [
        migrations.RunPython(mark_analysed, migrations.RunPython.noop),
    ]
