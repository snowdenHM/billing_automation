"""The five corrections the client sent on 30 Dec 2026.

One file because they arrived as one list and will be reviewed as one
list. Each class states the correction it pins.

  1. a Tally import for groups (parent ledgers), carrying the group
     name and the nature of the group, and the ledger import reading
     ``LedgerName`` / ``LedgerParent``;
  2. inventory sync chosen per voucher instead of once for the whole
     organisation;
  3. that choice remembered against the party, as a rule;
  4. a refused or duplicate upload kept in Draft rather than dropped;
  5. a SAC read off a service bill the way an HSN is read off a goods
     bill.
"""

import uuid
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.common.services.line_gst import normalize_hsn
from apps.common.services.party_defaults import (
    recall_party_default, remember_party_inventory,
)
from apps.module.tally.models import (
    Ledger, ParentLedger, PartyLedgerDefault, TallyVendorBill,
)
from apps.organizations.models import Organization, OrgMembership

User = get_user_model()


def _org(name):
    user = User.objects.create_user(
        email=f"c44-{uuid.uuid4().hex[:8]}@test.local", password="x-test-pass-123",
    )
    org = Organization.objects.create(name=name, owner=user, created_by=user)
    OrgMembership.objects.create(
        organization=org, user=user, role=OrgMembership.ADMIN,
    )
    return user, org


# ---------------------------------------------------------------------
# 1. Group import, and the renamed ledger tags
# ---------------------------------------------------------------------

class ParentLedgerImportTests(APITestCase):

    def setUp(self):
        self.user, self.org = _org("Group Import Org")
        self.client.force_authenticate(self.user)
        self.url = reverse("tally:parent-ledgers-import", args=[self.org.id])

    def test_it_creates_groups_with_their_nature(self):
        response = self.client.post(self.url, {"GROUP": [
            {"GroupName": "Sundry Creditors", "NatureOfGroup": "Liabilities"},
            {"GroupName": "Purchase Accounts", "NatureOfGroup": "Expenses"},
        ]}, format="json")

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["created_count"], 2)
        self.assertEqual(
            ParentLedger.objects.get(
                organization=self.org, parent="Sundry Creditors",
            ).nature,
            "Liabilities",
        )

    def test_resending_the_master_updates_rather_than_duplicates(self):
        self.client.post(self.url, {"GROUP": [
            {"GroupName": "Direct Expenses"},
        ]}, format="json")
        response = self.client.post(self.url, {"GROUP": [
            {"GroupName": "Direct Expenses", "NatureOfGroup": "expenses"},
        ]}, format="json")

        self.assertEqual(response.data["created_count"], 0)
        self.assertEqual(response.data["updated_count"], 1)
        rows = ParentLedger.objects.filter(
            organization=self.org, parent="Direct Expenses",
        )
        self.assertEqual(rows.count(), 1, "the group was imported twice")
        # Lower case in, Tally's own spelling out.
        self.assertEqual(rows.first().nature, "Expenses")

    def test_an_import_without_a_nature_does_not_blank_one_we_hold(self):
        self.client.post(self.url, {"GROUP": [
            {"GroupName": "Bank Accounts", "NatureOfGroup": "Assets"},
        ]}, format="json")
        self.client.post(self.url, {"GROUP": [
            {"GroupName": "Bank Accounts"},
        ]}, format="json")

        self.assertEqual(
            ParentLedger.objects.get(
                organization=self.org, parent="Bank Accounts",
            ).nature,
            "Assets",
        )

    def test_a_nameless_row_fails_alone(self):
        response = self.client.post(self.url, {"GROUP": [
            {"NatureOfGroup": "Assets"},
            {"GroupName": "Cash-in-Hand", "NatureOfGroup": "Assets"},
        ]}, format="json")

        self.assertEqual(response.status_code, 207, response.data)
        self.assertEqual(response.data["created_count"], 1)
        self.assertEqual(response.data["failed_count"], 1)

    def test_an_empty_body_is_refused(self):
        response = self.client.post(self.url, {"GROUP": []}, format="json")
        self.assertEqual(response.status_code, 400)


class LedgerTagRenameTests(APITestCase):
    """The connector's new spelling, and the deployed one, both read."""

    def setUp(self):
        self.user, self.org = _org("Ledger Tag Org")
        self.client.force_authenticate(self.user)
        self.url = reverse("tally:ledger-list", args=[self.org.id])

    def _post(self, entry):
        return self.client.post(self.url, {"LEDGER": [entry]}, format="json")

    def test_the_new_tags_are_read(self):
        response = self._post({
            "LedgerName": "Acme Supplies",
            "LedgerParent": "Sundry Creditors",
            "Master_Id": "501",
        })
        self.assertEqual(response.status_code, 201, response.data)
        ledger = Ledger.objects.get(organization=self.org, master_id="501")
        self.assertEqual(ledger.name, "Acme Supplies")
        self.assertEqual(ledger.parent.parent, "Sundry Creditors")

    def test_the_deployed_connector_still_works(self):
        """The TCP in production sends Name/Parent and must keep working."""
        response = self._post({
            "Name": "Beta Traders",
            "Parent": "Sundry Debtors",
            "Master_Id": "502",
        })
        self.assertEqual(response.status_code, 201, response.data)
        ledger = Ledger.objects.get(organization=self.org, master_id="502")
        self.assertEqual(ledger.name, "Beta Traders")
        self.assertEqual(ledger.parent.parent, "Sundry Debtors")


# ---------------------------------------------------------------------
# 2 + 3. Inventory per voucher, remembered per party
# ---------------------------------------------------------------------

class PartyInventoryRuleTests(TestCase):

    def setUp(self):
        self.user, self.org = _org("Inventory Rule Org")
        group = ParentLedger.objects.create(
            organization=self.org, parent="Sundry Creditors",
        )
        self.party = Ledger.objects.create(
            organization=self.org, name="Acme Supplies", parent=group,
        )

    def test_the_rule_is_written_against_the_party(self):
        remember_party_inventory(
            organization=self.org, party=self.party, enable_inventory=True,
        )
        row = recall_party_default(organization=self.org, party=self.party)
        self.assertIsNotNone(row)
        self.assertIs(row.inventory_enabled, True)

    def test_changing_it_overwrites_rather_than_duplicates(self):
        remember_party_inventory(
            organization=self.org, party=self.party, enable_inventory=True,
        )
        remember_party_inventory(
            organization=self.org, party=self.party, enable_inventory=False,
        )
        rows = PartyLedgerDefault.objects.filter(
            organization=self.org, party=self.party,
        )
        self.assertEqual(rows.count(), 1)
        self.assertIs(rows.first().inventory_enabled, False)

    def test_it_leaves_the_party_ledger_alone(self):
        """The two halves of the row answer different questions."""
        line_ledger = Ledger.objects.create(
            organization=self.org, name="Purchase 18%",
            parent=ParentLedger.objects.create(
                organization=self.org, parent="Purchase Accounts",
            ),
        )
        PartyLedgerDefault.objects.create(
            organization=self.org, party=self.party, ledger=line_ledger,
            source=PartyLedgerDefault.Source.MANUAL,
        )
        remember_party_inventory(
            organization=self.org, party=self.party, enable_inventory=True,
        )
        row = recall_party_default(organization=self.org, party=self.party)
        self.assertEqual(row.ledger_id, line_ledger.id)
        self.assertEqual(row.source, PartyLedgerDefault.Source.MANUAL)

    def test_no_party_is_not_an_error(self):
        self.assertIsNone(remember_party_inventory(
            organization=self.org, party=None, enable_inventory=True,
        ))


class VoucherInventoryOverrideTests(TestCase):
    """``prepare_sync_data`` reads the voucher's choice before the org's.

    Asserted on the payload the connector receives, not on a local
    variable: with inventory ON the voucher carries ``items``, with it
    OFF the taxable amount rolls into a ledger row and ``items`` is
    empty. That is the whole difference the client asked to control.
    """

    @classmethod
    def setUpTestData(cls):
        from apps.module.tally import models as m

        cls.user, cls.org = _org("Voucher Inventory Org")

        def ledger(name, group):
            parent, _ = m.ParentLedger.objects.get_or_create(
                organization=cls.org, parent=group,
            )
            return m.Ledger.objects.create(
                organization=cls.org, name=name, parent=parent,
            )

        cls.vendor = ledger("Acme Supplies", "Sundry Creditors")
        cls.purchase = ledger("Purchase 18%", "Purchase Accounts")
        cls.igst = ledger("IGST Input 18%", "Duties & Taxes")

        cls.config, _ = m.TallyConfig.objects.get_or_create(organization=cls.org)

    def setUp(self):
        from apps.module.tally import models as m

        bill = m.TallyVendorBill.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        self.analyzed = m.TallyVendorAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill, vendor=self.vendor,
            bill_no="INV-1", bill_date="2026-12-01", voucher_date="2026-12-01",
            total=Decimal("11800.00"), igst=Decimal("1800.00"),
            igst_taxes=self.igst, gst_type="IGST", consolidate=False,
        )
        m.TallyVendorAnalyzedProduct.objects.create(
            organization=self.org, vendor_bill_analyzed=self.analyzed,
            item_name="Paper", item_details="A4 paper", taxes=self.purchase,
            price=Decimal("100.00"), quantity=100, amount=Decimal("10000.00"),
            product_gst="18%", igst=Decimal("1800.00"), igst_ledger=self.igst,
        )

    def _org_setting(self, value):
        self.config.tally_product_allow_sync = value
        self.config.save(update_fields=["tally_product_allow_sync"])

    def _items(self):
        from apps.module.tally.views.vendor_bills import prepare_sync_data

        payload = prepare_sync_data(self.analyzed, self.org)
        return payload.get("data", {}).get("items", [])

    def test_null_follows_the_organisation_when_it_is_off(self):
        self._org_setting(False)
        self.assertIsNone(self.analyzed.enable_inventory)
        self.assertEqual(self._items(), [])

    def test_null_follows_the_organisation_when_it_is_on(self):
        self._org_setting(True)
        self.assertIsNone(self.analyzed.enable_inventory)
        self.assertTrue(
            self._items(),
            "the organisation setting no longer reaches the payload",
        )

    def test_the_voucher_can_turn_inventory_on_where_the_org_has_it_off(self):
        self._org_setting(False)
        self.analyzed.enable_inventory = True
        self.analyzed.save(update_fields=["enable_inventory"])
        self.assertTrue(
            self._items(),
            "the voucher asked for stock items and the payload has none",
        )

    def test_the_voucher_can_turn_inventory_off_where_the_org_has_it_on(self):
        self._org_setting(True)
        self.analyzed.enable_inventory = False
        self.analyzed.save(update_fields=["enable_inventory"])
        self.assertEqual(
            self._items(), [],
            "the voucher asked for plain ledger lines and got stock items",
        )


# ---------------------------------------------------------------------
# 4. A duplicate upload is kept in Draft, not dropped
# ---------------------------------------------------------------------

class DuplicateUploadStaysInDraftTests(APITestCase):

    def setUp(self):
        self.user, self.org = _org("Duplicate Org")
        self.client.force_authenticate(self.user)
        self.url = reverse("tally:vendor-bills-upload", args=[self.org.id])

    def _upload(self, name="bill.pdf", body=b"%PDF-1.4 the same bytes"):
        # The enqueue runs in ``transaction.on_commit``, which never fires
        # inside a TestCase's wrapping atomic block. Without
        # ``captureOnCommitCallbacks`` the "was it analysed" assertions
        # below pass for every input and prove nothing.
        with patch(
            "apps.module.tally.tasks.enqueue_vendor_bill_processing"
        ) as task:
            # A real job id: the callback writes it to the row, and a
            # MagicMock reaches the database as an expression.
            task.return_value.id = "job-1"
            captured = self.captureOnCommitCallbacks(execute=True)
            captured.__enter__()
            response = self.client.post(
                self.url,
                {
                    "file": SimpleUploadedFile(
                        name, body, content_type="application/pdf",
                    ),
                    "file_type": "Single Invoice/File",
                },
                format="multipart",
            )
            captured.__exit__(None, None, None)
        return response, task

    def test_the_second_copy_is_stored_rather_than_dropped(self):
        first, _ = self._upload("one.pdf")
        self.assertIn(first.status_code, (200, 201), first.data)

        second, _ = self._upload("two.pdf")
        self.assertIn(second.status_code, (200, 201), second.data)

        self.assertEqual(
            TallyVendorBill.objects.filter(organization=self.org).count(), 2,
            "the duplicate was dropped — the operator sees a warning and no "
            "row, which reads as a failed upload",
        )

    def test_it_says_why_it_was_not_read(self):
        self._upload("one.pdf")
        self._upload("two.pdf")
        duplicate = TallyVendorBill.objects.order_by("-created_at").first()
        self.assertIn("duplicate", (duplicate.processing_error or "").lower())
        self.assertIn("draft", (duplicate.processing_error or "").lower())

    def test_it_is_not_sent_to_the_reader(self):
        self._upload("one.pdf")
        _, task = self._upload("two.pdf")
        self.assertFalse(
            task.called,
            "a byte-identical file was analysed again — the whole point of "
            "the hash check is that it is not",
        )

    def test_a_genuinely_new_file_is_still_analysed(self):
        """The guard above must not be swallowing every upload."""
        _, task = self._upload("one.pdf", b"%PDF-1.4 fresh bytes")
        self.assertTrue(task.called)


# ---------------------------------------------------------------------
# 5. SAC on service bills
# ---------------------------------------------------------------------

class SacNormalisationTests(SimpleTestCase):

    def test_a_labelled_sac_keeps_its_digits(self):
        self.assertEqual(normalize_hsn("SAC: 998313"), "998313")
        self.assertEqual(normalize_hsn("SAC Code 9983"), "9983")
        self.assertEqual(normalize_hsn("(998314)"), "998314")

    def test_a_plain_hsn_is_untouched(self):
        self.assertEqual(normalize_hsn("19021900"), "19021900")

    def test_noise_shorter_than_a_code_is_dropped(self):
        self.assertEqual(normalize_hsn("1"), "")
        self.assertEqual(normalize_hsn("SAC"), "")
        self.assertEqual(normalize_hsn(None), "")

    def test_a_single_row_summary_fills_a_blank_line(self):
        """A service bill states its SAC once, in the summary."""
        summary = [{"hsn": "998313", "taxable_value": 50000, "igst_rate": 18}]
        self.assertEqual(normalize_hsn("", summary), "998313")

    def test_an_ambiguous_summary_fills_nothing(self):
        summary = [{"hsn": "998313"}, {"hsn": "19021900"}]
        self.assertEqual(normalize_hsn("", summary), "")

    def test_the_line_beats_the_summary(self):
        summary = [{"hsn": "998313"}]
        self.assertEqual(normalize_hsn("19021900", summary), "19021900")


class VerifyWiresTheInventoryChoiceTests(APITestCase):
    """The endpoint, not the service: the switch has to reach both.

    The per-voucher field and the party rule are each tested above on
    their own. What is pinned here is the wiring between them — that
    pressing Verify with the switch set stores the choice on the voucher
    AND writes it as the party's rule, and that a client which does not
    send the key changes neither.
    """

    def setUp(self):
        from apps.module.tally import models as m

        self.user, self.org = _org("Verify Wiring Org")
        self.client.force_authenticate(self.user)

        group, _ = ParentLedger.objects.get_or_create(
            organization=self.org, parent="Sundry Creditors",
        )
        self.vendor = Ledger.objects.create(
            organization=self.org, name="Acme Supplies", parent=group,
        )
        self.bill = TallyVendorBill.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        self.analyzed = m.TallyVendorAnalyzedBill.objects.create(
            organization=self.org, selected_bill=self.bill, vendor=self.vendor,
            bill_no="WIRE-1", bill_date="2026-12-01", voucher_date="2026-12-01",
        )
        self.url = reverse("tally:vendor-bill-verify", args=[self.org.id])

    def _verify(self, **extra):
        body = {
            "bill_id": str(self.bill.id),
            "analyzed_data": {"products": []},
        }
        body.update(extra)
        return self.client.post(self.url, body, format="json")

    def test_the_switch_reaches_the_voucher_and_the_party(self):
        response = self._verify(enable_inventory=True)
        self.assertIn(response.status_code, (200, 201), response.data)

        self.analyzed.refresh_from_db()
        self.assertIs(self.analyzed.enable_inventory, True)

        rule = recall_party_default(organization=self.org, party=self.vendor)
        self.assertIsNotNone(rule, "no rule was written against the supplier")
        self.assertIs(rule.inventory_enabled, True)

    def test_turning_it_off_is_remembered_too(self):
        self._verify(enable_inventory=False)
        self.analyzed.refresh_from_db()
        self.assertIs(self.analyzed.enable_inventory, False)
        rule = recall_party_default(organization=self.org, party=self.vendor)
        self.assertIs(rule.inventory_enabled, False)

    def test_a_client_that_sends_nothing_changes_nothing(self):
        self.analyzed.enable_inventory = True
        self.analyzed.save(update_fields=["enable_inventory"])

        self._verify()

        self.analyzed.refresh_from_db()
        self.assertIs(
            self.analyzed.enable_inventory, True,
            "an absent key was read as 'off' and wiped the voucher's choice",
        )
        self.assertIsNone(
            recall_party_default(organization=self.org, party=self.vendor),
            "a rule was invented for a party nobody made a choice about",
        )
