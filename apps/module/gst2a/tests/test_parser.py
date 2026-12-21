"""The three things a real GSTR-2A export does that break a naive import."""

from decimal import Decimal
from io import BytesIO

from django.test import SimpleTestCase

from ..parser import Gst2AParseError, money, parse_gstr2a
from .fixtures import row, total_row, workbook_bytes


def _parse(rows):
    return parse_gstr2a(BytesIO(workbook_bytes(rows)))


class SubtotalRowTests(SimpleTestCase):
    """Trap 1: every invoice is followed by its own ``-Total`` subtotal."""

    def test_total_row_does_not_become_a_second_invoice(self):
        base = row()
        parsed = _parse([base, total_row(base)])

        self.assertEqual(len(parsed["invoices"]), 1)
        self.assertEqual(parsed["subtotal_rows_skipped"], 1)
        self.assertEqual(parsed["line_count"], 1)
        self.assertEqual(
            parsed["invoices"][0]["invoice_number"], "TTSPL/26-27/0735",
        )

    def test_amounts_are_not_doubled_by_the_total_row(self):
        base = row()
        parsed = _parse([base, total_row(base)])
        lines = parsed["invoices"][0]["lines"]

        self.assertEqual(
            sum(line["taxable_value"] for line in lines), Decimal("54075.00"),
        )

    def test_subtotal_disagreeing_with_its_lines_is_reported(self):
        base = row()
        parsed = _parse([base, total_row(base, taxable_value=54000)])

        self.assertEqual(len(parsed["checksum_mismatches"]), 1)
        gap = parsed["checksum_mismatches"][0]
        self.assertEqual(gap["field"], "taxable_value")
        self.assertEqual(gap["lines_total"], "54075.00")
        self.assertEqual(gap["sheet_total"], "54000.00")

    def test_matching_subtotal_reports_nothing(self):
        base = row()
        self.assertEqual(_parse([base, total_row(base)])["checksum_mismatches"], [])


class MoneyPrecisionTests(SimpleTestCase):
    """Trap 2: the export carries float representation noise."""

    def test_noisy_taxable_value_parses_to_an_exact_two_place_decimal(self):
        parsed = _parse([row(taxable_value=143193.54999999999)])
        value = parsed["invoices"][0]["lines"][0]["taxable_value"]

        self.assertIsInstance(value, Decimal)
        self.assertEqual(value, Decimal("143193.55"))
        self.assertEqual(value.as_tuple().exponent, -2)

    def test_noise_in_a_text_cell_is_quantised_too(self):
        parsed = _parse([row(taxable_value="143193.54999999999")])
        self.assertEqual(
            parsed["invoices"][0]["lines"][0]["taxable_value"],
            Decimal("143193.55"),
        )

    def test_money_never_carries_binary_float_error(self):
        # 0.1 + 0.2 is the classic one: a float-based parser hands back
        # 0.30000000000000004 and the GST reconciliation drifts.
        self.assertEqual(money(0.1 + 0.2), Decimal("0.30"))
        self.assertEqual(money("143193.54999999999"), Decimal("143193.55"))
        self.assertEqual(money("1,234.50"), Decimal("1234.50"))
        self.assertEqual(money("-"), Decimal("0.00"))
        self.assertEqual(money(None), Decimal("0.00"))


class MultiRateInvoiceTests(SimpleTestCase):
    """Trap 3: one invoice, several rates, still one voucher."""

    def test_two_rate_invoice_is_one_invoice_with_two_lines(self):
        base = row()
        second = row(rate=5, taxable_value=1000, cgst=25, sgst=25)
        parsed = _parse([
            base, second,
            total_row(base, taxable_value=55075, cgst=4891.75, sgst=4891.75),
        ])

        self.assertEqual(len(parsed["invoices"]), 1)
        invoice = parsed["invoices"][0]
        self.assertEqual(len(invoice["lines"]), 2)
        self.assertEqual(
            {line["rate"] for line in invoice["lines"]}, {"18%", "5%"},
        )
        self.assertEqual(parsed["checksum_mismatches"], [])

    def test_same_invoice_number_from_another_supplier_stays_separate(self):
        parsed = _parse([
            row(),
            row(gstin="06AADCR9546E1Z9", name="RAC IT SOLUTIONS PRIVATE LIMITED"),
        ])
        self.assertEqual(len(parsed["invoices"]), 2)


class SheetShapeTests(SimpleTestCase):
    def test_ledger_columns_are_read(self):
        parsed = _parse([row(
            vendor_ledger="TRUETECH SERVICES",
            expense_ledger="Software Expenses",
            cgst_ledger="CGST Input 9%",
        )])
        line = parsed["invoices"][0]["lines"][0]
        self.assertEqual(line["vendor_ledger_name"], "TRUETECH SERVICES")
        self.assertEqual(line["expense_ledger_name"], "Software Expenses")
        self.assertEqual(line["cgst_ledger_name"], "CGST Input 9%")

    def test_dates_and_reverse_charge_are_typed(self):
        parsed = _parse([row(reverse_charge="Y")])
        invoice = parsed["invoices"][0]
        self.assertEqual(invoice["invoice_date"].isoformat(), "2026-07-02")
        self.assertTrue(invoice["reverse_charge"])

    def test_a_workbook_without_the_2a_headings_is_rejected(self):
        from openpyxl import Workbook
        wb = Workbook()
        wb.active["A1"] = "not a 2A export"
        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)

        with self.assertRaises(Gst2AParseError):
            parse_gstr2a(buffer)
