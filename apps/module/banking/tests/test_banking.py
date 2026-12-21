"""Banking: column memory, voucher classification, payload, duplicates.

Four things have to hold for this feature to be worth having, and each
one is a rule somebody can quietly break with a plausible-looking edit:

* a bank's export is mapped **once** — the second statement from the same
  bank re-uses the answer, matched by header signature;
* a withdrawal to a vendor is a Payment, a withdrawal into the org's own
  other account is a **Contra**, and the distinction comes from the
  ledger rather than from the narration;
* the batch payload speaks the one dialect the connector reads —
  **positive amount plus an explicit Dr/Cr**, never a signed number;
* the same statement uploaded twice does not post the same voucher twice.
"""

import io
import shutil
import tempfile
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from openpyxl import Workbook

from apps.module.banking.models import BankColumnMapping, BankStatement, BankTransaction
from apps.module.banking.services.classify import (
    assign_occurrences, bank_cash_ledger_ids, classify_voucher_type, row_hash,
)
from apps.module.banking.services.column_mapper import (
    guess_column_map, header_signature, recall_column_map, remember_column_map,
    resolve_column_map, validate_column_map,
)
from apps.module.banking.services.importer import analyse_statement
from apps.module.banking.services.payload import build_batch_payload
from apps.module.banking.services.statement_parser import read_table
from apps.module.tally.models import Ledger, ParentLedger, TallyConfig
from apps.organizations.models import Organization, OrgMembership

User = get_user_model()

#: An ICICI-shaped export: junk rows above the table, the columns in an
#: order nobody would guess, and "Withdrawal Amt." before "Deposit Amt.".
HEADERS = [
    "S No.", "Value Date", "Transaction Date", "Cheque Number",
    "Transaction Remarks", "Withdrawal Amt (INR)", "Deposit Amt (INR)",
    "Balance (INR)",
]

ROWS = [
    ["1", "01-07-2026", "01-07-2026", "", "NEFT DR-AGGARWAL TRADE LINK-PAYMENT",
     "5000.00", "", "45000.00"],
    ["2", "02-07-2026", "02-07-2026", "", "UPI/CR/SPECTRUM CUSTOMER/INV",
     "", "12500.00", "57500.00"],
    ["3", "03-07-2026", "03-07-2026", "", "TRF TO HDFC CURRENT A/C",
     "20000.00", "", "37500.00"],
    ["4", "03-07-2026", "03-07-2026", "", "BANK CHARGES GST",
     "590.00", "", "36910.00"],
    # Twin of row 4 on the same day — two real charges, two rows.
    ["5", "03-07-2026", "03-07-2026", "", "BANK CHARGES GST",
     "590.00", "", "36320.00"],
]


def build_statement_xlsx(headers=HEADERS, rows=ROWS, preamble=True):
    """An .xlsx shaped like a bank's own download."""
    workbook = Workbook()
    sheet = workbook.active
    if preamble:
        sheet.append(["Account Statement"])
        sheet.append(["Account Number", "001234567890"])
        sheet.append([])
    sheet.append(list(headers))
    for row in rows:
        sheet.append(list(row))
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def upload(name, content):
    return SimpleUploadedFile(
        name, content,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


class BankingFixture(TestCase):
    """An org with the bank, vendor and GST groups a real setup has."""

    @classmethod
    def setUpClass(cls):
        # Uploads in these tests write real files. Without this the suite
        # leaves one directory per test organisation under the project's
        # media root — the database rolls back, the files do not.
        cls._media_root = tempfile.mkdtemp(prefix="banking-test-media-")
        cls._media_override = override_settings(MEDIA_ROOT=cls._media_root)
        cls._media_override.enable()
        cls.addClassCleanup(shutil.rmtree, cls._media_root, True)
        cls.addClassCleanup(cls._media_override.disable)
        super().setUpClass()

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="banking@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Spectrum Poly Pack", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        banks = ParentLedger.objects.create(organization=cls.org, parent="Bank Accounts")
        creditors = ParentLedger.objects.create(organization=cls.org, parent="Sundry Creditors")
        debtors = ParentLedger.objects.create(organization=cls.org, parent="Sundry Debtors")
        duties = ParentLedger.objects.create(organization=cls.org, parent="Duties & Taxes")
        indirect = ParentLedger.objects.create(organization=cls.org, parent="Indirect Expenses")

        cls.icici = Ledger.objects.create(organization=cls.org, name="ICICI BANK", parent=banks)
        cls.hdfc = Ledger.objects.create(
            organization=cls.org, name="HDFC CURRENT A/C", parent=banks,
        )
        cls.vendor = Ledger.objects.create(
            organization=cls.org, name="AGGARWAL TRADE LINK", parent=creditors,
        )
        cls.customer = Ledger.objects.create(
            organization=cls.org, name="SPECTRUM CUSTOMER", parent=debtors,
        )
        cls.charges = Ledger.objects.create(
            organization=cls.org, name="Bank Charges", parent=indirect,
        )
        cls.cgst = Ledger.objects.create(
            organization=cls.org, name="CGST (ITC) @ 9%", parent=duties,
        )
        cls.sgst = Ledger.objects.create(
            organization=cls.org, name="SGST (ITC) @ 9%", parent=duties,
        )

        config = TallyConfig.objects.create(organization=cls.org)
        config.payment_parents.set([banks])
        config.receipt_parents.set([banks])
        config.vendor_parents.set([creditors])
        config.customer_parents.set([debtors])
        config.cgst_parents.set([duties])
        config.sgst_parents.set([duties])

    def make_statement(self, content=None, name="icici-jul.xlsx"):
        statement = BankStatement(
            organization=self.org,
            bank_ledger=self.icici,
            file=upload(name, content if content is not None else build_statement_xlsx()),
            original_filename=name,
            uploaded_by=self.user,
        )
        statement.save()
        return statement


class ColumnMappingMemoryTests(BankingFixture):
    """A bank's export is mapped once, not every month."""

    def test_guess_skips_balance_and_finds_the_four_columns(self):
        guess = guess_column_map(HEADERS)
        # "Value Date" comes first and is a date; either date column is a
        # legitimate guess, but the balance column must never be an amount.
        self.assertIn(guess["date"], (1, 2))
        self.assertEqual(guess["description"], 4)
        self.assertEqual(guess["withdrawal"], 5)
        self.assertEqual(guess["deposit"], 6)
        self.assertNotIn(7, guess.values())

    def test_signature_is_the_header_shape_not_the_contents(self):
        other_rows = [["9", "09-09-2026", "09-09-2026", "", "ANYTHING", "1.00", "", "0.00"]]
        self.assertEqual(
            header_signature(HEADERS),
            header_signature([h.upper() + " " for h in HEADERS]),
        )
        first, _ = read_table(io.BytesIO(build_statement_xlsx()), "a.xlsx")
        second, _ = read_table(io.BytesIO(build_statement_xlsx(rows=other_rows)), "b.xlsx")
        self.assertEqual(header_signature(first), header_signature(second))
        self.assertNotEqual(
            header_signature(HEADERS), header_signature(["Date", "Narration", "Dr", "Cr"]),
        )

    def test_mapping_is_remembered_and_reapplied_to_the_next_statement(self):
        """The operator's correction, then a second file with no mapping."""
        hand_mapped = {"date": 2, "description": 4, "withdrawal": 5, "deposit": 6}
        first = self.make_statement()
        analyse_statement(first, hand_mapped)

        remembered = recall_column_map(
            organization=self.org, signature=first.header_signature,
        )
        self.assertIsNotNone(remembered)
        self.assertEqual(remembered.column_map, hand_mapped)

        # A second download of the same shape: nothing is supplied, and
        # the remembered answer is what comes back.
        headers, _ = read_table(io.BytesIO(build_statement_xlsx()), "aug.xlsx")
        resolved, origin, signature = resolve_column_map(
            organization=self.org, headers=headers,
        )
        self.assertEqual(origin, "remembered")
        self.assertEqual(resolved, hand_mapped)
        self.assertEqual(signature, first.header_signature)

    def test_a_different_bank_does_not_inherit_the_mapping(self):
        analyse_statement(self.make_statement(), {
            "date": 2, "description": 4, "withdrawal": 5, "deposit": 6,
        })
        other = ["Txn Date", "Particulars", "Debit", "Credit", "Balance"]
        resolved, origin, _ = resolve_column_map(organization=self.org, headers=other)
        self.assertEqual(origin, "guessed")
        self.assertEqual(resolved["description"], 1)

    def test_manual_mapping_is_not_overwritten_by_a_learned_one(self):
        signature = header_signature(HEADERS)
        remember_column_map(
            organization=self.org, signature=signature, headers=HEADERS,
            column_map={"date": 2, "description": 4, "withdrawal": 5, "deposit": 6},
            source=BankColumnMapping.Source.MANUAL,
        )
        remember_column_map(
            organization=self.org, signature=signature, headers=HEADERS,
            column_map={"date": 1, "description": 3, "withdrawal": 6, "deposit": 5},
            source=BankColumnMapping.Source.LEARNED,
        )
        row = recall_column_map(organization=self.org, signature=signature)
        self.assertEqual(row.column_map["date"], 2)
        self.assertEqual(row.hit_count, 2)

    def test_mapping_without_an_amount_column_is_refused(self):
        self.assertIsNotNone(
            validate_column_map({"date": 0, "description": 1}, len(HEADERS)),
        )
        self.assertIsNone(
            validate_column_map({"date": 0, "description": 1, "deposit": 6}, len(HEADERS)),
        )


class ClassificationTests(BankingFixture):
    """Receipt, Payment, Contra."""

    def setUp(self):
        self.bank_cash = bank_cash_ledger_ids(self.org)

    def test_bank_and_cash_ledgers_come_from_the_org_config(self):
        self.assertEqual(self.bank_cash, {self.icici.id, self.hdfc.id})

    def test_deposit_is_a_receipt(self):
        self.assertEqual(
            classify_voucher_type(
                deposit=Decimal("100"), withdrawal=Decimal("0"),
                counter_ledger_id=self.customer.id, bank_cash_ids=self.bank_cash,
                statement_bank_ledger_id=self.icici.id,
            ),
            "Receipt",
        )

    def test_withdrawal_to_a_vendor_is_a_payment(self):
        self.assertEqual(
            classify_voucher_type(
                deposit=Decimal("0"), withdrawal=Decimal("100"),
                counter_ledger_id=self.vendor.id, bank_cash_ids=self.bank_cash,
                statement_bank_ledger_id=self.icici.id,
            ),
            "Payment",
        )

    def test_withdrawal_into_our_own_other_account_is_a_contra(self):
        for deposit, withdrawal in ((Decimal("0"), Decimal("100")),
                                    (Decimal("100"), Decimal("0"))):
            self.assertEqual(
                classify_voucher_type(
                    deposit=deposit, withdrawal=withdrawal,
                    counter_ledger_id=self.hdfc.id, bank_cash_ids=self.bank_cash,
                    statement_bank_ledger_id=self.icici.id,
                ),
                "Contra",
            )

    def test_the_statements_own_account_is_not_a_transfer(self):
        self.assertEqual(
            classify_voucher_type(
                deposit=Decimal("0"), withdrawal=Decimal("100"),
                counter_ledger_id=self.icici.id, bank_cash_ids=self.bank_cash,
                statement_bank_ledger_id=self.icici.id,
            ),
            "Payment",
        )

    def test_import_classifies_from_the_narration_match(self):
        statement = self.make_statement()
        analyse_statement(statement, {
            "date": 2, "description": 4, "withdrawal": 5, "deposit": 6,
        })
        rows = {t.description: t for t in statement.transactions.all()}

        vendor_row = rows["NEFT DR-AGGARWAL TRADE LINK-PAYMENT"]
        self.assertEqual(vendor_row.ledger_id, self.vendor.id)
        self.assertEqual(vendor_row.voucher_type, "Payment")

        customer_row = rows["UPI/CR/SPECTRUM CUSTOMER/INV"]
        self.assertEqual(customer_row.ledger_id, self.customer.id)
        self.assertEqual(customer_row.voucher_type, "Receipt")

        # Nothing in the narration names a party; the operator picks.
        charges_row = rows["BANK CHARGES GST"]
        self.assertIsNone(charges_row.ledger_id)
        self.assertEqual(charges_row.voucher_type, "Payment")


class PayloadDialectTests(BankingFixture):
    """Positive amount plus explicit Dr/Cr, one envelope for the batch."""

    def _txn(self, **kwargs):
        statement = kwargs.pop("statement", None) or self.make_statement()
        defaults = dict(
            organization=self.org,
            statement=statement,
            bank_ledger=self.icici,
            txn_date=date(2026, 7, 3),
            description="X",
            deposit=Decimal("0.00"),
            withdrawal=Decimal("0.00"),
            status=BankTransaction.Status.SYNCED,
        )
        defaults.update(kwargs)
        defaults.setdefault("row_hash", row_hash(
            bank_ledger_id=self.icici.id,
            txn_date=defaults["txn_date"], description=defaults["description"],
            deposit=defaults["deposit"], withdrawal=defaults["withdrawal"],
            occurrence=BankTransaction.objects.count(),
        ))
        return BankTransaction.objects.create(**defaults)

    def _parse(self, xml):
        from xml.etree import ElementTree as ET
        return ET.fromstring(xml)

    def test_receipt_debits_the_bank_and_credits_the_party(self):
        txn = self._txn(
            deposit=Decimal("12500.00"), ledger=self.customer, voucher_type="Receipt",
        )
        xml, included, skipped = build_batch_payload([txn], self.org)
        self.assertEqual((len(included), skipped), (1, []))

        bill = self._parse(xml).find("bill")
        self.assertEqual(bill.findtext("voucher_type"), "Receipt")
        entries = {
            e.findtext("ledger"): (e.findtext("amount"), e.findtext("debit_or_credit"))
            for e in bill.find("ledgers")
        }
        self.assertEqual(entries["ICICI BANK"], ("12500.00", "debit"))
        self.assertEqual(entries["SPECTRUM CUSTOMER"], ("12500.00", "credit"))

    def test_payment_credits_the_bank_and_debits_the_party(self):
        txn = self._txn(
            withdrawal=Decimal("5000.00"), ledger=self.vendor, voucher_type="Payment",
        )
        bill = self._parse(build_batch_payload([txn], self.org)[0]).find("bill")
        entries = {
            e.findtext("ledger"): (e.findtext("amount"), e.findtext("debit_or_credit"))
            for e in bill.find("ledgers")
        }
        self.assertEqual(entries["ICICI BANK"], ("5000.00", "credit"))
        self.assertEqual(entries["AGGARWAL TRADE LINK"], ("5000.00", "debit"))

    def test_every_amount_is_positive_and_every_entry_names_its_side(self):
        txns = [
            self._txn(deposit=Decimal("12500.00"), ledger=self.customer,
                      voucher_type="Receipt", description="in"),
            self._txn(withdrawal=Decimal("5000.00"), ledger=self.vendor,
                      voucher_type="Payment", description="out"),
            self._txn(withdrawal=Decimal("20000.00"), ledger=self.hdfc,
                      voucher_type="Contra", description="trf"),
            self._txn(withdrawal=Decimal("590.00"), ledger=self.charges,
                      voucher_type="Payment", description="charges",
                      enable_gst=True, gst_rate="18%",
                      taxable_value=Decimal("500.00"),
                      cgst=Decimal("45.00"), sgst=Decimal("45.00"),
                      cgst_ledger=self.cgst, sgst_ledger=self.sgst),
        ]
        xml, included, skipped = build_batch_payload(txns, self.org)
        self.assertEqual((len(included), skipped), (4, []))

        root = self._parse(xml)
        # One envelope, one <bill> per voucher — that is the batch.
        self.assertEqual(root.tag, "data")
        self.assertEqual(len(root.findall("bill")), 4)

        for bill in root.findall("bill"):
            debits = credits = Decimal("0.00")
            for entry in bill.find("ledgers"):
                amount = Decimal(entry.findtext("amount"))
                side = entry.findtext("debit_or_credit")
                self.assertGreater(amount, 0, "payload must not carry a signed amount")
                self.assertIn(side, ("debit", "credit"), "every entry names its side")
                self.assertTrue(entry.findtext("ledger"))
                if side == "debit":
                    debits += amount
                else:
                    credits += amount
            self.assertEqual(debits, credits, bill.findtext("voucher_type"))

    def test_gst_row_splits_the_bank_amount_and_carries_the_rate(self):
        txn = self._txn(
            withdrawal=Decimal("590.00"), ledger=self.charges, voucher_type="Payment",
            enable_gst=True, gst_rate="18%", taxable_value=Decimal("500.00"),
            cgst=Decimal("45.00"), sgst=Decimal("45.00"),
            cgst_ledger=self.cgst, sgst_ledger=self.sgst,
        )
        bill = self._parse(build_batch_payload([txn], self.org)[0]).find("bill")
        entries = {e.findtext("ledger"): e for e in bill.find("ledgers")}
        self.assertEqual(entries["Bank Charges"].findtext("amount"), "500.00")
        self.assertEqual(entries["CGST (ITC) @ 9%"].findtext("amount"), "45.00")
        self.assertEqual(entries["SGST (ITC) @ 9%"].findtext("amount"), "45.00")
        self.assertEqual(entries["CGST (ITC) @ 9%"].findtext("rate"), "18%")
        self.assertEqual(entries["Bank Charges"].findtext("parent"), "Indirect Expenses")

    def test_contra_has_two_entries_and_no_nil_tag(self):
        txn = self._txn(
            withdrawal=Decimal("20000.00"), ledger=self.hdfc, voucher_type="Contra",
        )
        xml = build_batch_payload([txn], self.org)[0]
        bill = self._parse(xml).find("bill")
        self.assertEqual(len(bill.find("ledgers")), 2)
        # A Contra carries no stock, so <items> must be absent rather than
        # emitted empty — Tally refuses a nil collection.
        self.assertIsNone(bill.find("items"))

    def test_a_row_without_a_ledger_is_held_back_not_shipped_broken(self):
        txn = self._txn(withdrawal=Decimal("100.00"), ledger=None, voucher_type="Payment")
        xml, included, skipped = build_batch_payload([txn], self.org)
        self.assertEqual(included, [])
        self.assertEqual(len(skipped), 1)
        self.assertEqual(self._parse(xml).findall("bill"), [])


class DuplicateProtectionTests(BankingFixture):
    """The same statement, twice."""

    MAP = {"date": 2, "description": 4, "withdrawal": 5, "deposit": 6}

    def test_identical_rows_on_one_day_both_survive(self):
        statement = self.make_statement()
        result = analyse_statement(statement, self.MAP)
        self.assertEqual(result["created"], 5)
        twins = statement.transactions.filter(description="BANK CHARGES GST")
        self.assertEqual(twins.count(), 2)

    def test_reanalysing_the_same_statement_creates_nothing_new(self):
        statement = self.make_statement()
        analyse_statement(statement, self.MAP)
        again = analyse_statement(statement, self.MAP)
        self.assertEqual(again["created"], 0)
        self.assertEqual(again["duplicates"], 5)
        self.assertEqual(BankTransaction.objects.filter(organization=self.org).count(), 5)

    def test_a_reuploaded_file_is_flagged_by_its_content_hash(self):
        from apps.common.services.content_hash import compute_file_hash, find_hash_duplicate

        content = build_statement_xlsx()
        first = self.make_statement(content=content)
        first.content_hash = compute_file_hash(io.BytesIO(content))
        first.save(update_fields=["content_hash"])

        self.assertEqual(
            find_hash_duplicate(
                BankStatement, self.org, compute_file_hash(io.BytesIO(content)),
            ).id,
            first.id,
        )

    def test_an_overlapping_statement_only_adds_its_new_rows(self):
        """July, then a June-July download that repeats July's rows."""
        july = self.make_statement(content=build_statement_xlsx(), name="july.xlsx")
        analyse_statement(july, self.MAP)

        overlapping = ROWS + [
            ["6", "04-07-2026", "04-07-2026", "", "NEW ROW ONLY HERE",
             "", "999.00", "37319.00"],
        ]
        second = self.make_statement(
            content=build_statement_xlsx(rows=overlapping), name="jun-jul.xlsx",
        )
        result = analyse_statement(second, self.MAP)
        self.assertEqual(result["created"], 1)
        self.assertEqual(result["duplicates"], 5)
        self.assertEqual(BankTransaction.objects.filter(organization=self.org).count(), 6)

    def test_occurrence_numbering_is_stable_across_imports(self):
        rows = [
            {"txn_date": date(2026, 7, 3), "description": "BANK CHARGES",
             "deposit": Decimal("0.00"), "withdrawal": Decimal("590.00")},
            {"txn_date": date(2026, 7, 3), "description": "BANK CHARGES",
             "deposit": Decimal("0.00"), "withdrawal": Decimal("590.00")},
        ]
        first = [r["occurrence"] for r in assign_occurrences([dict(r) for r in rows])]
        second = [r["occurrence"] for r in assign_occurrences([dict(r) for r in rows])]
        self.assertEqual(first, [0, 1])
        self.assertEqual(first, second)
