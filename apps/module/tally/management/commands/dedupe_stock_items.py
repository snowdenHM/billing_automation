"""Remove stock items that the master sync created twice.

An item the operator quick-added from a bill carried no master_id until
Tally created it and sent it back. The sync used to answer that
acknowledgement with a *second* row, so the masters list showed two
items that read identically. The sync no longer does this; this command
is for the rows it already made.

Two rules decide what is safe to touch:

* Exactly one row in the group may carry a master_id. That row is the
  one Tally knows, so it is the one that survives. If two rows both
  carry ids they are two real items that happen to share a name, and
  this command leaves them alone and says so - merging those would be
  worse than the duplicate.

* The learned mappings pointing at a doomed row are REPOINTED at the
  survivor, never cascaded. Both foreign keys are ON DELETE CASCADE, so
  a plain delete would quietly destroy what the suggestions engine
  learned from the operator's own corrections.

Dry run unless --apply. Acting across every organisation at once needs
--all-orgs on top, because this database is multi-tenant and a mistake
here is other people's books.
"""

from collections import defaultdict

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from apps.module.tally.models import (
    ItemDescriptionMapping, PartyLedgerDefault, StockItem,
)
from apps.organizations.models import Organization


def _key(item):
    return ((item.name or "").strip().lower(), (item.company or "").strip())


def _unclaimed(item):
    return not (item.master_id or "").strip()


class Command(BaseCommand):
    help = "Report (and with --apply, merge) duplicate Tally stock items."

    def add_arguments(self, parser):
        parser.add_argument("--org", help="Organisation id to limit to.")
        parser.add_argument(
            "--apply", action="store_true",
            help="Actually merge. Without this the command only reports.",
        )
        parser.add_argument(
            "--all-orgs", action="store_true",
            help="Required with --apply when no --org is given.",
        )

    def handle(self, *args, **options):
        apply_changes = options["apply"]
        org_id = options.get("org")
        if apply_changes and not org_id and not options["all_orgs"]:
            raise CommandError(
                "Refusing to change every organisation at once. Pass --org "
                "<id>, or --all-orgs if that is really what you mean."
            )

        organizations = Organization.objects.all().order_by("name")
        if org_id:
            organizations = organizations.filter(id=org_id)
            if not organizations.exists():
                raise CommandError(f"No organisation with id {org_id}.")

        totals = {"merged": 0, "skipped": 0, "mappings": 0}

        for organization in organizations:
            groups = defaultdict(list)
            for item in StockItem.objects.filter(organization=organization):
                groups[_key(item)].append(item)

            duplicates = {
                key: rows for key, rows in groups.items() if len(rows) > 1
            }
            if not duplicates:
                continue

            self.stdout.write(
                self.style.MIGRATE_HEADING(
                    f"\n{organization.name} ({organization.id})"
                )
            )

            for (name, company), rows in sorted(duplicates.items()):
                claimed = [row for row in rows if not _unclaimed(row)]
                unclaimed = [row for row in rows if _unclaimed(row)]
                label = f"  {name or '(no name)'}" + (
                    f"  [company: {company}]" if company else ""
                )

                if len(claimed) != 1 or not unclaimed:
                    totals["skipped"] += 1
                    reason = (
                        "two or more carry a Tally id — real separate items"
                        if len(claimed) > 1
                        else "none carries a Tally id — nothing to merge into"
                    )
                    self.stdout.write(
                        f"{label}: {len(rows)} rows, left alone ({reason})"
                    )
                    continue

                survivor = claimed[0]
                moved = self._count_mappings(unclaimed)
                self.stdout.write(
                    f"{label}: {len(rows)} rows -> keep master_id "
                    f"{survivor.master_id}, drop {len(unclaimed)}"
                    + (f", repoint {moved} learned mapping(s)" if moved else "")
                )

                if apply_changes:
                    self._merge(survivor, unclaimed)
                totals["merged"] += len(unclaimed)
                totals["mappings"] += moved

        verb = "Merged" if apply_changes else "Would merge"
        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(
            f"{verb} {totals['merged']} duplicate row(s), "
            f"repointing {totals['mappings']} learned mapping(s). "
            f"{totals['skipped']} group(s) left for a human."
        ))
        if not apply_changes and totals["merged"]:
            self.stdout.write("Nothing was changed. Re-run with --apply.")

    def _count_mappings(self, doomed):
        ids = [row.id for row in doomed]
        return (
            ItemDescriptionMapping.objects.filter(stock_item_id__in=ids).count()
            + PartyLedgerDefault.objects.filter(stock_item_id__in=ids).count()
        )

    @transaction.atomic
    def _merge(self, survivor, doomed):
        ids = [row.id for row in doomed]
        # Repointed, not cascaded: both keys are ON DELETE CASCADE, and
        # these rows are what the operator's own corrections taught.
        ItemDescriptionMapping.objects.filter(stock_item_id__in=ids).update(
            stock_item=survivor,
        )
        PartyLedgerDefault.objects.filter(stock_item_id__in=ids).update(
            stock_item=survivor,
        )
        StockItem.objects.filter(id__in=ids).delete()
