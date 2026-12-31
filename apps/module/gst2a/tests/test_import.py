"""Importing 2A rows as Journal Entries (the Tally expense feed).

The traps the parser guards are re-asserted here at voucher level, because
"no second invoice in the parse" and "no second voucher in the database"
are different claims and only the second one is what the client sees.
"""

import atexit
import shutil
import tempfile
from decimal import Decimal
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from apps.module.tally.models import (
    Ledger, ParentLedger, TallyExpenseAnalyzedBill, TallyExpenseBill,
)
from apps.organizations.models import OrgMembership, Organization

from ..models import Gst2AImport, Gst2ARow
from ..parser import parse_gstr2a
from ..services import create_vouchers, store_invoices
from .fixtures import row, total_row, workbook_bytes

User = get_user_model()

# Uploads in these tests write real files. Without the cleanup the suite
# leaves one directory behind per run — the database rolls back, the files
# do not.
MEDIA = tempfile.mkdtemp(prefix="gst2a-test-media-")
atexit.register(shutil.rmtree, MEDIA, True)

SECOND = {
    "gstin": "06AADCR9546E1Z9",
    "name": "RAC IT SOLUTIONS PRIVATE LIMITED",
    "invoice_number": "GUR/26-27/00766",
    "invoice_date": "23-07-2026",
    "invoice_value": 168968,
    "taxable_value": 143193.54999999999,
    "cgst": 12887.42,
    "sgst": 12887.42,
}


@override_settings(MEDIA_ROOT=MEDIA)
class Gst2AImportTestBase(TestCase):
    """One organisation with the ledgers a 2A invoice needs."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email=f"{cls.__name__.lower()}@gst2a.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name=f"{cls.__name__} Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        creditors = ParentLedger.objects.create(
            organization=cls.org, parent="Sundry Creditors",
        )
        expenses = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        duties = ParentLedger.objects.create(
            organization=cls.org, parent="Duties & Taxes",
        )
        cls.vendor = Ledger.objects.create(
            organization=cls.org, name="TRUETECH SERVICES PRIVATE LIMITED",
            parent=creditors, gst_in="06AAHCT0310N1ZG",
        )
        cls.other_vendor = Ledger.objects.create(
            organization=cls.org, name="RAC IT SOLUTIONS PRIVATE LIMITED",
            parent=creditors, gst_in="06AADCR9546E1Z9",
        )
        cls.expense_ledger = Ledger.objects.create(
            organization=cls.org, name="Software Expenses", parent=expenses,
        )
        cls.cgst_ledger = Ledger.objects.create(
            organization=cls.org, name="CGST Input", parent=duties,
        )
        cls.sgst_ledger = Ledger.objects.create(
            organization=cls.org, name="SGST Input", parent=duties,
        )

    def _import(self, rows, name="2a.xlsx"):
        payload = workbook_bytes(rows)
        import_obj = Gst2AImport.objects.create(
            organization=self.org,
            original_name=name,
            content_hash=f"hash-{name}-{len(payload)}",
            file=SimpleUploadedFile(name, payload),
        )
        parsed = parse_gstr2a(BytesIO(payload))
        counts = store_invoices(import_obj, parsed)
        return import_obj, counts

    def _ledgers(self, extra=None):
        """Sheet ledger columns, so a test row needs no manual picking."""
        values = {
            "vendor_ledger": self.vendor.name,
            "expense_ledger": self.expense_ledger.name,
            "cgst_ledger": self.cgst_ledger.name,
            "sgst_ledger": self.sgst_ledger.name,
        }
        values.update(extra or {})
        return values

    def _post(self, import_obj):
        rows = list(Gst2ARow.objects.filter(
            organization=self.org, source_import=import_obj,
        ).select_related(
            "vendor_ledger", "expense_ledger", "igst_ledger", "cgst_ledger",
            "sgst_ledger", "source_import",
        ))
        return create_vouchers(self.org, rows, user=self.user)


class SubtotalRowVoucherTests(Gst2AImportTestBase):
    """Trap 1 at voucher level."""

    def test_total_row_does_not_produce_a_second_voucher(self):
        base = row(**self._ledgers())
        import_obj, counts = self._import([base, total_row(base)])

        self.assertEqual(counts["created"], 1)
        result = self._post(import_obj)

        self.assertEqual(len(result["created"]), 1)
        self.assertEqual(result["failed"], [])
        self.assertEqual(TallyExpenseBill.objects.filter(organization=self.org).count(), 1)

    def test_two_invoices_with_their_subtotals_make_two_vouchers(self):
        first = row(**self._ledgers())
        second = row(**{**SECOND, **self._ledgers({"vendor_ledger": self.other_vendor.name})})
        import_obj, _ = self._import([
            first, total_row(first), second, total_row(second),
        ])

        result = self._post(import_obj)
        self.assertEqual(len(result["created"]), 2)
        self.assertEqual(TallyExpenseBill.objects.filter(organization=self.org).count(), 2)


class PrecisionVoucherTests(Gst2AImportTestBase):
    """Trap 2 at voucher level."""

    def test_noisy_taxable_value_posts_as_an_exact_decimal(self):
        second = row(**{**SECOND, **self._ledgers({"vendor_ledger": self.other_vendor.name})})
        import_obj, _ = self._import([second, total_row(second)])

        stored = Gst2ARow.objects.get(organization=self.org)
        self.assertEqual(stored.taxable_value, Decimal("143193.55"))

        self._post(import_obj)
        analyzed = TallyExpenseAnalyzedBill.objects.get(organization=self.org)
        line = analyzed.products.get()
        self.assertEqual(line.amount, Decimal("143193.55"))
        self.assertEqual(analyzed.cgst, Decimal("12887.42"))


class MultiRateVoucherTests(Gst2AImportTestBase):
    """Trap 3 at voucher level."""

    def test_two_rate_invoice_is_one_voucher_with_two_lines(self):
        ledgers = self._ledgers()
        first = row(**ledgers)
        second = row(rate=5, taxable_value=1000, cgst=25, sgst=25, **ledgers)
        import_obj, _ = self._import([
            first, second,
            total_row(first, taxable_value=55075, cgst=4891.75, sgst=4891.75),
        ])

        result = self._post(import_obj)
        self.assertEqual(len(result["created"]), 1)

        analyzed = TallyExpenseAnalyzedBill.objects.get(organization=self.org)
        amounts = sorted(p.amount for p in analyzed.products.all())
        self.assertEqual(amounts, [Decimal("1000.00"), Decimal("54075.00")])

        # One CGST and one SGST entry per rate: the sync payload reads
        # these, so a lumped figure here would post the wrong lines.
        gst = sorted(
            (line.tax_type, line.rate, line.amount)
            for line in analyzed.gst_lines.all()
        )
        self.assertEqual(gst, [
            ("CGST", "18%", Decimal("4866.75")),
            ("CGST", "5%", Decimal("25.00")),
            ("SGST", "18%", Decimal("4866.75")),
            ("SGST", "5%", Decimal("25.00")),
        ])


class ReimportTests(Gst2AImportTestBase):
    def test_reimporting_the_same_rows_posts_nothing_new(self):
        base = row(**self._ledgers())
        rows = [base, total_row(base)]
        import_obj, _ = self._import(rows)
        self._post(import_obj)

        again, counts = self._import(rows, name="2a-again.xlsx")
        self.assertEqual(counts["already_imported"], 1)
        self.assertEqual(counts["created"], 0)

        result = self._post(again)
        self.assertEqual(result["created"], [])
        self.assertEqual(TallyExpenseBill.objects.filter(organization=self.org).count(), 1)
        self.assertEqual(Gst2ARow.objects.filter(organization=self.org).count(), 1)

    def test_posting_twice_from_the_same_import_creates_one_voucher(self):
        base = row(**self._ledgers())
        import_obj, _ = self._import([base, total_row(base)])

        self._post(import_obj)
        self._post(import_obj)

        self.assertEqual(TallyExpenseBill.objects.filter(organization=self.org).count(), 1)


class VoucherShapeTests(Gst2AImportTestBase):
    def test_vendor_is_matched_on_gstin_without_a_sheet_pick(self):
        base = row(expense_ledger=self.expense_ledger.name)
        self._import([base, total_row(base)])

        stored = Gst2ARow.objects.get(organization=self.org)
        self.assertEqual(stored.vendor_ledger_id, self.vendor.id)

    def test_voucher_balances_and_carries_the_printed_total(self):
        base = row(**self._ledgers())
        import_obj, _ = self._import([base, total_row(base)])
        self._post(import_obj)

        analyzed = TallyExpenseAnalyzedBill.objects.get(organization=self.org)
        # 54075.00 + 4866.75 + 4866.75 = 63808.50 against a printed 63809.00.
        self.assertEqual(analyzed.total, Decimal("63809.00"))
        self.assertEqual(analyzed.vendor_amount, Decimal("63809.00"))
        self.assertEqual(analyzed.round_off, Decimal("0.50"))

        debits = sum(p.amount for p in analyzed.products.all())
        debits += sum(line.amount for line in analyzed.gst_lines.all())
        debits += analyzed.round_off
        self.assertEqual(debits, analyzed.vendor_amount)

    def test_party_amount_is_set_when_the_lines_add_up_exactly(self):
        # 54075.00 + 4866.75 + 4866.75 = 63808.50, so there is no rounding
        # gap and the round off has nothing to move.
        base = row(invoice_value=63808.50, **self._ledgers())
        import_obj, _ = self._import([base, total_row(base)])
        self._post(import_obj)

        analyzed = TallyExpenseAnalyzedBill.objects.get(organization=self.org)
        self.assertEqual(analyzed.round_off, Decimal("0.00"))
        self.assertEqual(analyzed.vendor_amount, Decimal("63808.50"))
        self.assertEqual(
            analyzed.vendor_debit_or_credit,
            TallyExpenseAnalyzedBill.DebitCredit.CREDIT,
        )

    def test_voucher_lands_in_the_journal_entry_feed_as_analysed(self):
        base = row(**self._ledgers())
        import_obj, _ = self._import([base, total_row(base)])
        self._post(import_obj)

        bill = TallyExpenseBill.objects.get(organization=self.org)
        self.assertEqual(bill.status, TallyExpenseBill.BillStatus.ANALYSED)
        self.assertTrue(bill.process)
        # ``file`` is not nullable: the invoice's own 2A rows are rendered
        # and attached, so the voucher has a document to show.
        self.assertTrue(bill.file.name.endswith(".png"))
        self.assertEqual(Gst2ARow.objects.get(organization=self.org).expense_bill_id, bill.id)


@override_settings(MEDIA_ROOT=MEDIA)
class Gst2AApiTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="api@gst2a.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="GST2A API Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        creditors = ParentLedger.objects.create(
            organization=cls.org, parent="Sundry Creditors",
        )
        expenses = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        cls.vendor = Ledger.objects.create(
            organization=cls.org, name="TRUETECH SERVICES PRIVATE LIMITED",
            parent=creditors, gst_in="06AAHCT0310N1ZG",
        )
        cls.expense_ledger = Ledger.objects.create(
            organization=cls.org, name="Software Expenses", parent=expenses,
        )

    def setUp(self):
        self.client.force_authenticate(user=self.user)

    def _workbook(self, **overrides):
        base = row(
            vendor_ledger=self.vendor.name,
            expense_ledger=self.expense_ledger.name,
            **overrides,
        )
        return workbook_bytes([base, total_row(base)])

    def _post(self, payload, name="2a.xlsx"):
        return self.client.post(
            reverse("gst2a:imports-upload", args=[self.org.id]),
            {"file": SimpleUploadedFile(name, payload)},
            format="multipart",
        )

    def _upload(self, name="2a.xlsx", **overrides):
        return self._post(self._workbook(**overrides), name=name)

    def test_upload_parses_and_lists_rows(self):
        response = self._upload()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["invoice_count"], 1)
        self.assertEqual(response.data["subtotal_rows_skipped"], 1)

        # Listed once the report is analysed, as with a bank statement.
        self.assertEqual(self._listed(), [])
        analysed = self._analyze(response.data["id"])
        self.assertEqual(analysed.status_code, status.HTTP_200_OK)
        self.assertEqual(analysed.data["rows"], 1)
        self.assertEqual([r["taxable_value"] for r in self._listed()], ["54075.00"])

    def _listed(self):
        return self.client.get(reverse("gst2a:rows-list", args=[self.org.id])).data

    def _analyze(self, import_id):
        return self.client.post(
            reverse("gst2a:imports-analyze", args=[self.org.id, import_id]),
        )

    def _delete(self, import_id):
        return self.client.delete(
            reverse("gst2a:imports-delete", args=[self.org.id, import_id]),
        )

    def test_an_analysed_report_cannot_be_analysed_again(self):
        import_id = self._upload().data["id"]
        self._analyze(import_id)
        self.assertEqual(self._analyze(import_id).status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(len(self._listed()), 1)

    def test_an_analysed_report_can_still_be_deleted(self):
        """A wrongly analysed report is not a life sentence."""
        import_id = self._upload().data["id"]
        self._analyze(import_id)
        self.assertEqual(self._delete(import_id).status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(self._listed(), [])
        self.assertFalse(Gst2ARow.objects.filter(organization=self.org).exists())

    def test_a_report_whose_rows_are_posted_cannot_be_deleted(self):
        import_id = self._upload().data["id"]
        self._analyze(import_id)
        row = Gst2ARow.objects.get(organization=self.org)
        row.expense_bill = TallyExpenseBill.objects.create(
            organization=self.org, file=None,
        )
        row.save(update_fields=["expense_bill"])
        self.assertEqual(self._delete(import_id).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(len(self._listed()), 1)

    def test_a_draft_report_can_be_deleted(self):
        import_id = self._upload().data["id"]
        self.assertEqual(self._delete(import_id).status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Gst2ARow.objects.filter(organization=self.org).exists())

    def test_an_unreadable_report_says_why_and_can_be_deleted(self):
        broken = Gst2AImport.objects.create(
            organization=self.org, original_name="x.xlsx", content_hash="x",
            status="Failed", parse_error="No sheet",
        )
        response = self._analyze(broken.id)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["error"], "No sheet")
        self.assertEqual(self._delete(broken.id).status_code, status.HTTP_204_NO_CONTENT)

    def test_a_second_report_does_not_take_rows_out_of_transactions(self):
        first = self._upload().data["id"]
        self._analyze(first)
        second = self._upload(name="again.xlsx", place_of_supply="Delhi").data["id"]
        self.assertNotEqual(first, second)
        self.assertEqual(len(self._listed()), 1)
        self._delete(second)
        self.assertEqual(len(self._listed()), 1)

    def test_reports_uploaded_before_analyze_existed_stay_listed(self):
        from importlib import import_module

        from django.apps import apps

        self._upload()
        migration = import_module(
            "apps.module.gst2a.migrations.0005_analyse_uploaded_imports"
        )
        migration.mark_analysed(apps, None)
        self.assertEqual(len(self._listed()), 1)

    def test_uploading_the_same_workbook_twice_does_not_duplicate(self):
        # The same bytes, not merely an equivalent workbook: openpyxl stamps a
        # modification time into docProps, so two saves of identical content
        # hash differently. Only a genuine re-upload must be deduplicated.
        payload = self._workbook()
        self._post(payload)
        again = self._post(payload)

        self.assertEqual(again.status_code, status.HTTP_200_OK)
        self.assertTrue(again.data["already_uploaded"])
        self.assertEqual(Gst2AImport.objects.filter(organization=self.org).count(), 1)
        self.assertEqual(Gst2ARow.objects.filter(organization=self.org).count(), 1)

    def test_create_journal_entries_endpoint(self):
        upload = self._upload()
        response = self.client.post(
            reverse("gst2a:create-journal-entries", args=[self.org.id]),
            {"import_id": upload.data["id"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(response.data["created"]), 1)

        repeat = self.client.post(
            reverse("gst2a:create-journal-entries", args=[self.org.id]),
            {"import_id": upload.data["id"]},
            format="json",
        )
        self.assertEqual(repeat.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(TallyExpenseBill.objects.filter(organization=self.org).count(), 1)

    def test_rows_without_a_vendor_ledger_are_refused(self):
        payload = workbook_bytes([row(gstin="06ZZZZZ0000Z1ZZ", name="UNKNOWN SUPPLIER")])
        upload = self.client.post(
            reverse("gst2a:imports-upload", args=[self.org.id]),
            {"file": SimpleUploadedFile("unknown.xlsx", payload)},
            format="multipart",
        )
        response = self.client.post(
            reverse("gst2a:create-journal-entries", args=[self.org.id]),
            {"import_id": upload.data["id"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(TallyExpenseBill.objects.filter(organization=self.org).count(), 0)

    def test_a_non_workbook_upload_is_refused(self):
        response = self.client.post(
            reverse("gst2a:imports-upload", args=[self.org.id]),
            {"file": SimpleUploadedFile("statement.pdf", b"%PDF-1.4 nope")},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_row_ledger_pick_is_saved(self):
        self._upload()
        row_id = Gst2ARow.objects.get(organization=self.org).id
        response = self.client.patch(
            reverse("gst2a:rows-update", args=[self.org.id, row_id]),
            {"expense_ledger": str(self.expense_ledger.id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["expense_ledger_name"], "Software Expenses")

    def test_another_organizations_rows_are_invisible(self):
        self._upload()
        stranger = User.objects.create_user(
            email="stranger@gst2a.test", password="x-test-pass-123",
        )
        other_org = Organization.objects.create(
            name="Other Org", owner=stranger, created_by=stranger,
        )
        OrgMembership.objects.create(
            organization=other_org, user=stranger, role=OrgMembership.ADMIN,
        )
        self.client.force_authenticate(user=stranger)

        response = self.client.get(reverse("gst2a:rows-list", args=[other_org.id]))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])


@override_settings(MEDIA_ROOT=MEDIA)
class TaxLedgerMatchingTests(TestCase):
    """CGST and SGST are each half the rate the 2A row states.

    A chart of accounts names them that way, so an 18% invoice has to find
    the 9% ledgers. Without the halving the shared matcher finds no CGST
    ledger at 18%, widens to any input ledger carrying "18", and returns
    the IGST one — a wrong ledger with a right figure.
    """

    @classmethod
    def setUpTestData(cls):
        from apps.module.tally.models import TallyConfig

        cls.user = User.objects.create_user(
            email="rates@gst2a.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Rates Org", owner=cls.user, created_by=cls.user,
        )
        creditors = ParentLedger.objects.create(
            organization=cls.org, parent="Sundry Creditors",
        )
        duties = ParentLedger.objects.create(
            organization=cls.org, parent="Duties & Taxes",
        )
        expenses = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        Ledger.objects.create(
            organization=cls.org, name="TRUETECH SERVICES PRIVATE LIMITED",
            parent=creditors, gst_in="06AAHCT0310N1ZG",
        )
        Ledger.objects.create(
            organization=cls.org, name="General Expenses", parent=expenses,
        )
        for name in (
            "IGST (Input) @ 18%", "CGST (Input) @ 9%", "SGST (Input) @ 9%",
            "CGST (Input) @ 2.5%", "SGST (Input) @ 2.5%",
        ):
            Ledger.objects.create(organization=cls.org, name=name, parent=duties)

        config = TallyConfig.objects.create(organization=cls.org)
        config.igst_parents.add(duties)
        config.cgst_parents.add(duties)
        config.sgst_parents.add(duties)
        config.vendor_parents.add(creditors)
        config.chart_of_accounts_expense_parents.add(expenses)

    def _import(self, rows):
        payload = workbook_bytes(rows)
        import_obj = Gst2AImport.objects.create(
            organization=self.org, original_name="rates.xlsx",
            content_hash=f"rates-{len(payload)}-{rows[0]['rate']}",
            file=SimpleUploadedFile("rates.xlsx", payload),
        )
        store_invoices(import_obj, parse_gstr2a(BytesIO(payload)))
        return import_obj

    def test_eighteen_percent_row_picks_the_nine_percent_halves(self):
        base = row()
        self._import([base, total_row(base)])
        stored = Gst2ARow.objects.get(organization=self.org)

        self.assertEqual(stored.cgst_ledger.name, "CGST (Input) @ 9%")
        self.assertEqual(stored.sgst_ledger.name, "SGST (Input) @ 9%")
        self.assertIsNone(stored.igst_ledger)

    def test_five_percent_row_picks_the_two_and_a_half_percent_halves(self):
        base = row(rate=5, taxable_value=1000, cgst=25, sgst=25, invoice_value=1050)
        self._import([base, total_row(base)])
        stored = Gst2ARow.objects.get(organization=self.org)

        self.assertEqual(stored.cgst_ledger.name, "CGST (Input) @ 2.5%")
        self.assertEqual(stored.sgst_ledger.name, "SGST (Input) @ 2.5%")

    def test_interstate_row_picks_the_igst_ledger_at_the_full_rate(self):
        base = row(igst=9733.5, cgst=0, sgst=0)
        self._import([base, total_row(base)])
        stored = Gst2ARow.objects.get(organization=self.org)

        self.assertEqual(stored.igst_ledger.name, "IGST (Input) @ 18%")
        self.assertIsNone(stored.cgst_ledger)

    def test_the_expense_ledger_is_left_blank_without_a_supplier_rule(self):
        """The first "expense" ledger of the chart used to land on every row."""
        base = row()
        self._import([base, total_row(base)])
        stored = Gst2ARow.objects.get(organization=self.org)
        self.assertIsNone(stored.expense_ledger)


class ImportListTests(Gst2AImportTestBase):
    def test_the_list_says_who_uploaded_and_when(self):
        for user in (self.user, None):
            Gst2AImport.objects.create(
                organization=self.org, original_name="2a.xlsx",
                content_hash=f"list-{user}", uploaded_by=user,
            )
        client = APIClient()
        client.force_authenticate(user=self.user)
        listed = client.get(reverse("gst2a:imports-list", args=[self.org.id])).data
        self.assertEqual(
            {i["uploaded_by_name"] for i in listed}, {self.user.email, None},
        )
        self.assertTrue(all(i["created_at"] for i in listed))
