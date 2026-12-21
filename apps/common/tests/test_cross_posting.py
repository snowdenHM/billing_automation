"""The same bank charge, posted once from 2A and once from the statement.

Four of the six invoices in the client's own GSTR-2A sample are ICICI bank
charges. The bank bills us, so the charge is an invoice in the 2A export
and a withdrawal in the statement of the account it was taken from. Import
both feeds and the expense is booked twice — a journal entry and a payment
voucher, each balancing, neither looking wrong.

Neither feed blocks the other: two identical charges on one day are
ordinary, and a feed that refuses real work is worse than one that
double-posts visibly. Both screens carry a note instead.

The rules under test are the ones that keep the note honest:

* amount to the paisa and a date inside the window are necessary, and on
  their own are **not sufficient** — round figures repeat;
* one positive reason is also needed: the same ledger, the supplier's name
  in the narration, or the supplier being the bank itself;
* money in is never a purchase invoice.
"""

from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.common.services.cross_posting import (
    bank_duplicate_notes, gst2a_duplicate_notes,
)
from apps.module.banking.models import BankStatement, BankTransaction
from apps.module.gst2a.models import Gst2AImport, Gst2ARow
from apps.module.tally.models import Ledger, ParentLedger, TallyConfig
from apps.organizations.models import Organization

User = get_user_model()


class CrossPostingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="cross@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Cross Org", owner=cls.user, created_by=cls.user,
        )
        banks = ParentLedger.objects.create(organization=cls.org, parent="Bank Accounts")
        creditors = ParentLedger.objects.create(
            organization=cls.org, parent="Sundry Creditors",
        )
        indirect = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        cls.icici = Ledger.objects.create(
            organization=cls.org, name="ICICI BANK", parent=banks,
        )
        cls.vendor = Ledger.objects.create(
            organization=cls.org, name="AGGARWAL TRADE LINK", parent=creditors,
        )
        cls.charges = Ledger.objects.create(
            organization=cls.org, name="Bank Charges", parent=indirect,
        )
        config = TallyConfig.objects.create(organization=cls.org)
        config.payment_parents.set([banks])
        config.vendor_parents.set([creditors])

        cls.statement = BankStatement.objects.create(
            organization=cls.org, bank_ledger=cls.icici,
            original_filename="icici-jul.xlsx", uploaded_by=cls.user,
        )
        cls.gst_import = Gst2AImport.objects.create(
            organization=cls.org, original_name="2a.xlsx", content_hash="x" * 64,
        )

    # -- builders ------------------------------------------------------
    def txn(self, *, amount="590.00", when=date(2026, 7, 3), description="",
            ledger=None, deposit=False, synced=False, row_hash=None):
        value = Decimal(amount)
        return BankTransaction.objects.create(
            organization=self.org, statement=self.statement,
            bank_ledger=self.icici, txn_date=when, description=description,
            deposit=value if deposit else Decimal("0.00"),
            withdrawal=Decimal("0.00") if deposit else value,
            ledger=ledger, tally_synced=synced,
            row_hash=row_hash or f"h{BankTransaction.objects.count()}",
        )

    def row(self, *, value="590.00", when=date(2026, 7, 2),
            supplier="ICICI BANK LIMITED", vendor_ledger=None, number="BC/1",
            rate="18", posted=False):
        return Gst2ARow.objects.create(
            organization=self.org, source_import=self.gst_import,
            supplier_gstin="06AAACI1195H1ZB", supplier_name=supplier,
            invoice_number=number, invoice_date=when,
            invoice_value=Decimal(value), rate=rate,
            taxable_value=Decimal("500.00"),
            vendor_ledger=vendor_ledger,
            invoice_key=f"06AAACI1195H1ZB|{number}|{when:%Y-%m-%d}",
            expense_bill=None,
        )

    # -- the reported case ---------------------------------------------
    def test_a_bank_charge_is_flagged_on_the_2a_side(self):
        self.txn(description="BANK CHARGES GST")
        row = self.row()
        notes = bank_duplicate_notes(self.org, [row])
        self.assertIn(row.id, notes)
        self.assertIn("charged by this bank", notes[row.id])
        self.assertIn("ICICI BANK", notes[row.id])

    def test_a_bank_charge_is_flagged_on_the_banking_side(self):
        txn = self.txn(description="BANK CHARGES GST")
        self.row()
        notes = gst2a_duplicate_notes(self.org, [txn])
        self.assertIn(txn.id, notes)
        self.assertIn("BC/1", notes[txn.id])

    def test_every_rate_line_of_the_invoice_carries_the_note(self):
        """A two-rate invoice is one voucher; the warning is not per line."""
        self.txn(description="BANK CHARGES GST")
        first = self.row(rate="18")
        second = self.row(rate="5")
        notes = bank_duplicate_notes(self.org, [first, second])
        self.assertEqual(set(notes), {first.id, second.id})

    # -- the other two reasons -----------------------------------------
    def test_the_supplier_named_in_the_narration_is_a_reason(self):
        self.txn(amount="5000.00", description="NEFT DR-AGGARWAL TRADE LINK-PAYMENT")
        row = self.row(value="5000.00", supplier="AGGARWAL TRADE LINK", number="AT/9")
        notes = bank_duplicate_notes(self.org, [row])
        self.assertIn("supplier named in the narration", notes.get(row.id, ""))

    def test_the_same_ledger_is_a_reason_even_with_a_silent_narration(self):
        self.txn(amount="5000.00", description="NEFT DR-0000123456", ledger=self.vendor)
        row = self.row(
            value="5000.00", supplier="AGGARWAL TRADE LINK",
            vendor_ledger=self.vendor, number="AT/9",
        )
        notes = bank_duplicate_notes(self.org, [row])
        self.assertIn("same supplier ledger", notes.get(row.id, ""))

    # -- what must NOT be flagged --------------------------------------
    def test_amount_and_date_alone_are_not_enough(self):
        """₹5,000 on the 3rd is not evidence. Round figures repeat."""
        txn = self.txn(amount="5000.00", description="NEFT DR-0000123456")
        row = self.row(value="5000.00", supplier="SOME OTHER SUPPLIER", number="OS/1")
        self.assertEqual(bank_duplicate_notes(self.org, [row]), {})
        self.assertEqual(gst2a_duplicate_notes(self.org, [txn]), {})

    def test_a_charge_outside_the_window_is_not_flagged(self):
        self.txn(description="BANK CHARGES GST", when=date(2026, 8, 20))
        row = self.row()
        self.assertEqual(bank_duplicate_notes(self.org, [row]), {})

    def test_a_different_amount_is_not_flagged(self):
        self.txn(amount="591.00", description="BANK CHARGES GST")
        row = self.row(value="590.00")
        self.assertEqual(bank_duplicate_notes(self.org, [row]), {})

    def test_money_in_is_never_a_purchase_invoice(self):
        """A deposit cannot be the payment of a bill we owe."""
        txn = self.txn(description="BANK CHARGES GST", deposit=True)
        row = self.row()
        self.assertEqual(bank_duplicate_notes(self.org, [row]), {})
        self.assertEqual(gst2a_duplicate_notes(self.org, [txn]), {})

    def test_another_organisation_is_never_matched(self):
        other_owner = User.objects.create_user(
            email="other-cross@tally.test", password="x-test-pass-123",
        )
        other = Organization.objects.create(
            name="Other Org", owner=other_owner, created_by=other_owner,
        )
        self.txn(description="BANK CHARGES GST")
        row = self.row()
        self.assertEqual(bank_duplicate_notes(other, [row]), {})

    # -- the note says how far the other side has gone -----------------
    def test_the_note_says_when_the_statement_row_is_already_synced(self):
        self.txn(description="BANK CHARGES GST", synced=True)
        row = self.row()
        self.assertIn("already synced", bank_duplicate_notes(self.org, [row])[row.id])

    def test_the_note_says_when_the_2a_invoice_is_already_a_voucher(self):
        from apps.module.tally.models import TallyExpenseBill

        txn = self.txn(description="BANK CHARGES GST")
        row = self.row()
        row.expense_bill = TallyExpenseBill.objects.create(
            organization=self.org, file=None,
        )
        row.save(update_fields=["expense_bill"])
        self.assertIn(
            "already a journal entry", gst2a_duplicate_notes(self.org, [txn])[txn.id],
        )
