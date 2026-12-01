"""
Fill the parent-ledger mappings an organisation still has empty.

The defaults in ``signals.DEFAULT_TALLY_CONFIG_PARENTS`` are written when
a TallyConfig is created and again when a ledger master is imported — but
a workspace set up before a mapping existed keeps it blank, and the GST
and TDS cards then show nothing until somebody fills them by hand. That
is what the client reported: "Duties & Taxes" is already the default, and
their own config never received it.

Only empty mappings are written. A hand-made choice is never replaced.

    python manage.py fill_config_parents --dry-run
    python manage.py fill_config_parents --organization <uuid>
"""

from django.core.management.base import BaseCommand

from apps.module.tally.models import TallyConfig
from apps.module.tally.signals import (
    DEFAULT_TALLY_CONFIG_PARENTS,
    fill_empty_config_parents,
)


class Command(BaseCommand):
    help = "Fill empty parent-ledger mappings on existing Tally configs."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report which mappings are empty without writing them.",
        )
        parser.add_argument("--organization", help="Limit to one organisation id.")

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        org_id = options.get("organization")

        configs = TallyConfig.objects.select_related("organization")
        if org_id:
            configs = configs.filter(organization_id=org_id)

        touched = 0
        for config in configs:
            empty = [
                field
                for field in DEFAULT_TALLY_CONFIG_PARENTS
                if (manager := getattr(config, field, None)) is not None
                and not manager.exists()
            ]
            if not empty:
                continue
            touched += 1
            name = getattr(config.organization, "name", config.organization_id)
            self.stdout.write(f"{name}: {', '.join(sorted(empty))}")
            if not dry_run:
                fill_empty_config_parents(config)

        if dry_run:
            self.stdout.write(
                self.style.WARNING(f"Dry run — {touched} config(s) have empty mappings.")
            )
        else:
            self.stdout.write(self.style.SUCCESS(f"Filled {touched} config(s)."))
