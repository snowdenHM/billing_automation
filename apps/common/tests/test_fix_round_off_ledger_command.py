"""``fix_round_off_ledger`` repairs bills stamped before the picker was fixed.

The picker used to ignore ``TallyConfig.round_off_ledger`` and take the
alphabetically first ledger under ``round_off_parents``. Bills stamped in
that window keep the wrong ledger, because the page only fills an empty
field. This command re-stamps them — but only where there is a saved
mapping to restore to, and not on vouchers already standing in Tally.

See [test_round_off_ledger_mapping] for the picker fix itself.
"""

from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from apps.module.tally.models import (
    Ledger,
    ParentLedger,
    TallyConfig,
    TallyVendorAnalyzedBill,
    TallyVendorBill,
)
from apps.organizations.models import Organization

User = get_user_model()


class FixRoundOffLedgerCommandTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        owner = User.objects.create_user(
            email="roundofffix@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Round Off Fix Org", owner=owner, created_by=owner,
        )
        cls.indirect = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        cls.wrong = Ledger.objects.create(
            organization=cls.org, name="Office Rent", parent=cls.indirect,
        )
        cls.mapped = Ledger.objects.create(
            organization=cls.org, name="Rounding Difference", parent=cls.indirect,
        )

    def _config(self, ledger):
        config, _ = TallyConfig.objects.get_or_create(organization=self.org)
        config.round_off_ledger = ledger
        config.save()
        return config

    def _bill(self, name, ledger, synced=False):
        bill = TallyVendorBill.objects.create(
            organization=self.org, bill_munshi_name=name, tally_synced=synced,
        )
        return TallyVendorAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill, round_off_taxes=ledger,
        )

    def _run(self, *args):
        out = StringIO()
        call_command("fix_round_off_ledger", *args, stdout=out)
        return out.getvalue()

    def test_a_wrongly_stamped_bill_is_re_stamped(self):
        self._config(self.mapped)
        analyzed = self._bill("RO-1", self.wrong)

        self._run()

        analyzed.refresh_from_db()
        self.assertEqual(analyzed.round_off_taxes_id, self.mapped.id)

    def test_dry_run_changes_nothing(self):
        self._config(self.mapped)
        analyzed = self._bill("RO-2", self.wrong)

        output = self._run("--dry-run")

        analyzed.refresh_from_db()
        self.assertEqual(analyzed.round_off_taxes_id, self.wrong.id)
        self.assertIn("would be re-stamped", output)

    def test_a_synced_voucher_is_left_alone(self):
        """Its stored ledger is the record of what Tally received."""
        self._config(self.mapped)
        analyzed = self._bill("RO-3", self.wrong, synced=True)

        self._run()

        analyzed.refresh_from_db()
        self.assertEqual(analyzed.round_off_taxes_id, self.wrong.id)

    def test_include_synced_overrides_that(self):
        self._config(self.mapped)
        analyzed = self._bill("RO-4", self.wrong, synced=True)

        self._run("--include-synced")

        analyzed.refresh_from_db()
        self.assertEqual(analyzed.round_off_taxes_id, self.mapped.id)

    def test_without_a_saved_mapping_nothing_is_touched(self):
        """No mapping means no answer to restore to — churn, not a fix."""
        self._config(None)
        analyzed = self._bill("RO-5", self.wrong)

        self._run()

        analyzed.refresh_from_db()
        self.assertEqual(analyzed.round_off_taxes_id, self.wrong.id)

    def test_a_blank_round_off_ledger_stays_blank(self):
        """The page fills those itself; a bill with no round off needs none."""
        self._config(self.mapped)
        analyzed = self._bill("RO-6", None)

        self._run()

        analyzed.refresh_from_db()
        self.assertIsNone(analyzed.round_off_taxes_id)

    def test_running_twice_changes_nothing_the_second_time(self):
        self._config(self.mapped)
        self._bill("RO-7", self.wrong)

        self._run()
        output = self._run()

        self.assertIn("0 bill(s) re-stamped", output)

    def test_another_organisation_is_not_touched(self):
        self._config(self.mapped)
        other_owner = User.objects.create_user(
            email="roundoffother@tally.test", password="x-test-pass-123",
        )
        other = Organization.objects.create(
            name="Round Off Other Org", owner=other_owner, created_by=other_owner,
        )
        other_parent = ParentLedger.objects.create(
            organization=other, parent="Indirect Expenses",
        )
        other_ledger = Ledger.objects.create(
            organization=other, name="Office Rent", parent=other_parent,
        )
        other_bill = TallyVendorBill.objects.create(
            organization=other, bill_munshi_name="RO-8",
        )
        analyzed = TallyVendorAnalyzedBill.objects.create(
            organization=other, selected_bill=other_bill,
            round_off_taxes=other_ledger,
        )

        self._run("--organization", str(self.org.id))

        analyzed.refresh_from_db()
        self.assertEqual(analyzed.round_off_taxes_id, other_ledger.id)
