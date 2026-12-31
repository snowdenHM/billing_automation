"""The Tally sync payload is frozen.

The TCP/TDL connector on the client's machine reads these payloads. It
is deployed separately and cannot be changed in step with this codebase,
so the shape — every key, every position, every bit of formatting — is a
contract, not an implementation detail.

Every other test here asks whether a figure is right. This one asks
whether the envelope changed at all: it builds one voucher of each of
the five types from fixed data and compares the whole payload, byte for
byte, with a snapshot committed next to this file.

A deliberate payload change means regenerating the snapshots:

    UPDATE_TALLY_PAYLOAD_SNAPSHOTS=1 python manage.py test \
        apps.common.tests.test_tally_payload_frozen

and the diff on those files is then the change under review. If a diff
appears that nobody meant, the connector was about to break.

Volatile values (row ids, the organisation's uuid, created timestamps)
are replaced before comparison; everything else is compared as it is.
"""

import json
import os
import pathlib
import re
import uuid
from decimal import Decimal

from django.test import TestCase

from apps.module.tally import models as m
from apps.module.tally.views.expense_bills import prepare_expense_sync_data
from apps.module.tally.views.payment_bills import payment_sync_payload
from apps.module.tally.views.receipt_bills import prepare_receipt_sync_data
from apps.module.tally.views.sales_bills import prepare_sync_data as sales_payload
from apps.module.tally.views.vendor_bills import (
    _sync_data_to_xml,
    prepare_sync_data as vendor_payload,
)
from apps.organizations.models import Organization
from apps.users.models import User

SNAPSHOTS = pathlib.Path(__file__).resolve().parent / "payload_snapshots"
UPDATE = os.environ.get("UPDATE_TALLY_PAYLOAD_SNAPSHOTS") == "1"

UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I,
)


def stable(value):
    """Replace the values that differ between two identical runs."""
    if isinstance(value, dict):
        return {k: stable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [stable(v) for v in value]
    if isinstance(value, str):
        return UUID_RE.sub("<id>", value)
    if isinstance(value, (uuid.UUID, Decimal)):
        return stable(str(value))
    return value


class TallyPayloadIsFrozenTests(TestCase):
    """One voucher of each type, compared whole against a snapshot."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="frozen@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Frozen Payload Org", owner=cls.user, created_by=cls.user,
        )

        def ledger(name, parent):
            group, _ = m.ParentLedger.objects.get_or_create(
                organization=cls.org, parent=parent,
            )
            return m.Ledger.objects.create(
                organization=cls.org, name=name, parent=group,
            )

        cls.vendor = ledger("Frozen Supplier", "Sundry Creditors")
        cls.customer = ledger("Frozen Customer", "Sundry Debtors")
        cls.purchase = ledger("Purchase 18%", "Purchase Accounts")
        cls.sales = ledger("Sales 18%", "Sales Accounts")
        cls.expense = ledger("Office Expenses", "Indirect Expenses")
        cls.bank = ledger("HDFC Bank", "Bank Accounts")
        cls.igst = ledger("IGST Input 18%", "Duties & Taxes")
        cls.cgst = ledger("CGST Input 9%", "Duties & Taxes")
        cls.sgst = ledger("SGST Input 9%", "Duties & Taxes")
        cls.tds = ledger("TDS Payable", "Duties & Taxes")
        cls.round_off = ledger("Round Off", "Indirect Expenses")

    # ------------------------------------------------------------------
    # fixtures: one voucher per feed, same money in each
    # ------------------------------------------------------------------
    def _vendor_voucher(self):
        bill = m.TallyVendorBill.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        analysed = m.TallyVendorAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill, vendor=self.vendor,
            bill_no="FROZEN-1", bill_date="2026-12-01", voucher_date="2026-12-01",
            total=Decimal("11800.00"), igst=Decimal("1800.00"),
            igst_taxes=self.igst, gst_type="IGST", consolidate=False,
        )
        m.TallyVendorAnalyzedProduct.objects.create(
            organization=self.org, vendor_bill_analyzed=analysed,
            item_name="Paper", item_details="A4 paper", taxes=self.purchase,
            price=Decimal("100.00"), quantity=100, amount=Decimal("10000.00"),
            product_gst="18%", igst=Decimal("1800.00"), igst_ledger=self.igst,
        )
        return analysed

    def _sales_voucher(self):
        bill = m.TallySalesBill.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        analysed = m.TallySalesAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill, customer=self.customer,
            bill_no="FROZEN-2", bill_date="2026-12-01", voucher_date="2026-12-01",
            total=Decimal("11800.00"), igst=Decimal("1800.00"),
            igst_taxes=self.igst, gst_type="IGST", consolidate=False,
        )
        m.TallySalesAnalyzedProduct.objects.create(
            organization=self.org, sales_bill_analyzed=analysed,
            item_name="Paper", item_details="A4 paper", taxes=self.sales,
            price=Decimal("100.00"), quantity=100, amount=Decimal("10000.00"),
            product_gst="18%", igst=Decimal("1800.00"), igst_ledger=self.igst,
        )
        return analysed

    def _expense_voucher(self):
        bill = m.TallyExpenseBill.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        analysed = m.TallyExpenseAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill, vendor=self.vendor,
            vendor_debit_or_credit="credit", vendor_amount=Decimal("11800.00"),
            bill_no="FROZEN-3", bill_date="2026-12-01", voucher_date="2026-12-01",
            total=Decimal("11800.00"), igst=Decimal("1800.00"), igst_taxes=self.igst,
            igst_debit_or_credit="debit", consolidate=False,
        )
        m.TallyExpenseAnalyzedProduct.objects.create(
            organization=self.org, expense_bill=analysed,
            item_details="Office supplies", chart_of_accounts=self.expense,
            amount=Decimal("10000.00"), debit_or_credit="debit",
        )
        # This voucher totals its GST from the lines, not from the header.
        # Without it the frozen voucher does not balance: the party row
        # carries the GST but no tax row does.
        m.TallyExpenseGstLine.objects.create(
            organization=self.org, expense_bill=analysed, rate="18%",
            tax_type="IGST", amount=Decimal("1800.00"), ledger=self.igst,
            debit_or_credit="debit",
        )
        return analysed

    def _payment_voucher(self):
        bill = m.TallyPaymentBill.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        analysed = m.TallyPaymentAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill, vendor=self.vendor,
            vendor_debit_or_credit="credit", vendor_amount=Decimal("11800.00"),
            payment_mode=self.bank, bill_no="FROZEN-4",
            bill_date="2026-12-01", voucher_date="2026-12-01",
            total=Decimal("11800.00"), igst=Decimal("1800.00"), igst_taxes=self.igst,
            igst_debit_or_credit="debit", consolidate=False,
        )
        m.TallyPaymentAnalyzedProduct.objects.create(
            organization=self.org, payment_bill=analysed,
            item_details="Office supplies", chart_of_accounts=self.expense,
            amount=Decimal("10000.00"), debit_or_credit="debit",
        )
        # This voucher totals its GST from the lines, not from the header.
        m.TallyPaymentGstLine.objects.create(
            organization=self.org, payment_bill=analysed, rate="18%",
            tax_type="IGST", amount=Decimal("1800.00"), ledger=self.igst,
            debit_or_credit="debit",
        )
        return analysed

    def _receipt_voucher(self):
        bill = m.TallyReceiptBill.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        analysed = m.TallyReceiptAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill, customer=self.customer,
            customer_debit_or_credit="debit", customer_amount=Decimal("11800.00"),
            receipt_mode=self.bank, bill_no="FROZEN-5",
            bill_date="2026-12-01", voucher_date="2026-12-01",
            total=Decimal("11800.00"), igst=Decimal("1800.00"), igst_taxes=self.igst,
            igst_debit_or_credit="credit", consolidate=False,
        )
        m.TallyReceiptAnalyzedProduct.objects.create(
            organization=self.org, receipt_bill=analysed,
            item_details="Consulting", chart_of_accounts=self.sales,
            amount=Decimal("10000.00"), debit_or_credit="credit",
        )
        m.TallyReceiptGstLine.objects.create(
            organization=self.org, receipt_bill=analysed, rate="18%",
            tax_type="IGST", amount=Decimal("1800.00"), ledger=self.igst,
            debit_or_credit="credit",
        )
        return analysed

    # ------------------------------------------------------------------
    def _check(self, name, payload):
        self._check_dict(name, payload)
        self._check_xml(name, payload)

    def _check_xml(self, name, payload):
        """The bytes the connector reads, not just the dict behind them."""
        snapshot = SNAPSHOTS / f"{name}.xml"
        # The feed hands the connector a list of these payloads.
        xml = _sync_data_to_xml([payload["data"]])
        if isinstance(xml, bytes):
            xml = xml.decode("utf-8")
        current = UUID_RE.sub("<id>", xml)
        if UPDATE:
            snapshot.write_text(current)
            return
        self.assertTrue(snapshot.exists(), f"No XML snapshot for {name}.")
        self.assertEqual(
            current, snapshot.read_text(),
            f"The {name} XML changed. This is what the Tally TCP connector "
            "parses; regenerate the snapshot only when the change is meant.",
        )

    def _check_dict(self, name, payload):
        snapshot = SNAPSHOTS / f"{name}.json"
        current = stable(json.loads(json.dumps(payload, default=str)))
        if UPDATE:
            snapshot.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n")
            return
        self.assertTrue(
            snapshot.exists(),
            f"No snapshot for {name}. Generate it with "
            "UPDATE_TALLY_PAYLOAD_SNAPSHOTS=1 and review the file.",
        )
        self.assertEqual(
            current, json.loads(snapshot.read_text()),
            f"The {name} payload changed. The Tally connector reads this "
            "shape; if the change is deliberate, regenerate the snapshot "
            "and review the diff.",
        )

    def test_the_vendor_bill_payload_is_unchanged(self):
        self._check("vendor_bill", vendor_payload(self._vendor_voucher(), self.org))

    def test_the_sales_bill_payload_is_unchanged(self):
        self._check("sales_bill", sales_payload(self._sales_voucher(), self.org))

    def test_the_journal_payload_is_unchanged(self):
        self._check(
            "expense_bill", prepare_expense_sync_data(self._expense_voucher(), self.org),
        )

    def test_the_payment_voucher_payload_is_unchanged(self):
        self._check(
            "payment_voucher", payment_sync_payload(self._payment_voucher(), self.org),
        )

    def test_the_receipt_voucher_payload_is_unchanged(self):
        self._check(
            "receipt_voucher", prepare_receipt_sync_data(self._receipt_voucher(), self.org),
        )
