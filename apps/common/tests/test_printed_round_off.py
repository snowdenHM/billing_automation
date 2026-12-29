"""A round off printed on the invoice has to reach the voucher.

Reported by a client: "i processed some recent bills, system didn't fill
round off amount by itself when it was provided on invoice".

The rule was "the gap to the printed total, when it is under a rupee",
and the figure the invoice prints was thrown away whenever that gap was
anything else.
"""

from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from apps.common.services import bill_analysis
from apps.common.services.bill_analysis import settle_printed_round_off
from apps.module.tally import models as m
from apps.organizations.models import Organization


class ReadingTests(SimpleTestCase):
    def bill(self, **over):
        return {"items": [{"description": "Paper", "price": 1512.5, "quantity": 1}],
                "cgst": 136.12, "sgst": 136.12, "total": 1785, "round_off": 0.26, **over}

    def test_a_correct_reading_is_untouched(self):
        self.assertEqual(settle_printed_round_off(self.bill()), self.bill())

    def test_total_read_before_rounding(self):
        out = settle_printed_round_off(self.bill(total=1784.74))
        self.assertEqual((out["total"], out["round_off"]), (1785.0, 0.26))

    def test_total_that_does_not_round_is_left(self):
        out = settle_printed_round_off(self.bill(total=1784.74, round_off=0.10))
        self.assertEqual(out["total"], 1784.74)

    def test_missed_minus_sign(self):
        out = settle_printed_round_off(self.bill(total=1784.48))
        self.assertEqual((out["total"], out["round_off"]), (1784.48, -0.26))

    def test_round_off_read_as_an_expense(self):
        for name, amount, total, want in (
            ("Round Off", 0.26, 1785, 0.26), ("Less: Rounded Off", 0.26, 1784.48, -0.26),
            ("R/O", 0.26, 1785, 0.26), ("Round Off (-)", -0.26, 1784.48, -0.26),
        ):
            with self.subTest(name=name):
                out = settle_printed_round_off({
                    "expenses": [{"description": "Paper", "amount": 1512.5},
                                 {"description": name, "amount": amount}],
                    "cgst": 136.12, "sgst": 136.12, "total": total,
                })
                self.assertEqual(len(out["expenses"]), 1)
                self.assertEqual(out["round_off"], want)

    def test_a_real_item_is_not_taken_for_a_round_off(self):
        for name in ("Round pipe", "Round table 4ft", "Roundup spray", "Round"):
            with self.subTest(name=name):
                data = {"expenses": [{"description": "Paper", "amount": 100},
                                     {"description": name, "amount": 5}], "total": 105}
                self.assertEqual(len(settle_printed_round_off(data)["expenses"]), 2)

    def test_bad_data_is_returned_as_it_came(self):
        for data in (None, [], {}, {"items": [None]}, {"items": [{"description": None}], "total": "x"}):
            self.assertEqual(settle_printed_round_off(data), data)

    def test_every_tally_prompt_asks_for_it(self):
        with mock.patch.object(bill_analysis, "prepare_bill_pages", return_value=([], "")), \
                mock.patch.object(bill_analysis, "_extract", return_value={}) as call:
            bill_analysis.analyze_bill_file("x", "x.pdf", bill_analysis.get_expense_bill_prompt())
        self.assertIn('top-level "round_off"', call.call_args.args[0])


class VoucherTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        owner = get_user_model().objects.create_user(email="ro@tally.test", password="x-test-pass-123")
        cls.org = Organization.objects.create(name="RO", owner=owner, created_by=owner)
        parent = m.ParentLedger.objects.create(organization=cls.org, parent="Indirect Expenses")
        cls.ledger = m.Ledger.objects.create(organization=cls.org, name="Round Off", parent=parent)

    INVOICE = {
        "vendor": (m.TallyVendorAnalyzedBill, m.TallyVendorAnalyzedProduct, "vendor_bill_analyzed"),
        "sales": (m.TallySalesAnalyzedBill, m.TallySalesAnalyzedProduct, "sales_bill_analyzed"),
    }
    LEDGER = {
        "expense": (m.TallyExpenseAnalyzedBill, m.TallyExpenseAnalyzedProduct, "expense_bill", "vendor", "debit"),
        "payment": (m.TallyPaymentAnalyzedBill, m.TallyPaymentAnalyzedProduct, "payment_bill", "vendor", "debit"),
        "receipt": (m.TallyReceiptAnalyzedBill, m.TallyReceiptAnalyzedProduct, "receipt_bill", "customer", "credit"),
    }

    def invoice(self, kind, total, round_off="0", line="1000", discount="0", **over):
        bill_model, row, fk = self.INVOICE[kind]
        bill = bill_model.objects.create(
            organization=self.org, total=D(total), round_off=D(round_off), **over)
        row.objects.create(organization=self.org, amount=D(line), discount=D(discount), **{fk: bill})
        return bill

    def voucher(self, kind, total, printed="0", line="1000"):
        bill_model, row, fk, party, side = self.LEDGER[kind]
        bill = bill_model.objects.create(organization=self.org, total=D(total))
        row.objects.create(organization=self.org, amount=D(line), debit_or_credit=side, **{fk: bill})
        m.set_printed_round_off(bill, D(printed), side)
        return bill, party, side

    def sides(self, bill, party):
        rows = [(p.amount, p.debit_or_credit) for p in bill.products.all()] + [
            (bill.round_off, bill.round_off_debit_or_credit),
            (getattr(bill, f"{party}_amount"), getattr(bill, f"{party}_debit_or_credit"))]
        return tuple(sum((a for a, s in rows if s == side and a), D("0")) for side in ("debit", "credit"))

    # -- purchase and sales
    def test_a_round_off_over_a_rupee_that_closes_the_bill(self):
        for kind in self.INVOICE:
            for value in ("2.40", "-1.00"):
                with self.subTest(kind=kind, value=value):
                    bill = self.invoice(kind, D("1000") + D(value), value)
                    bill.compute_round_off()
                    bill.refresh_from_db()
                    self.assertEqual((bill.round_off, bill.round_off_taxes), (D(value), self.ledger))

    def test_printed_figure_survives_a_wrong_line_until_verify(self):
        for kind in self.INVOICE:
            with self.subTest(kind=kind):
                bill = self.invoice(kind, "1500", "0.26")
                self.assertEqual(bill.compute_round_off(keep_printed=True), D("0.26"))
                self.assertEqual(bill.compute_round_off(), D("0"))

    def test_a_gap_nothing_explains_stays_visible(self):
        for kind in self.INVOICE:
            bill = self.invoice(kind, "1002")
            self.assertEqual(bill.compute_round_off(keep_printed=True), D("0"))

    def test_line_discount_and_reverse_charge(self):
        bill = self.invoice("vendor", "950", line="1000.40", discount="50")
        self.assertEqual(bill.compute_round_off(), D("-0.40"))
        bill = self.invoice("vendor", "1000", line="1000.40", igst=D("180.07"), is_reverse_charge=True)
        self.assertEqual(bill.compute_round_off(), D("-0.40"))

    # -- journal, payment, receipt
    def test_ledger_vouchers_take_it_and_balance(self):
        for kind in self.LEDGER:
            for value in ("0.40", "-0.40", "2.40", "-1.00"):
                with self.subTest(kind=kind, value=value):
                    bill, party, side = self.voucher(kind, D("1000") + D(value), value)
                    bill.compute_round_off(keep_printed=True)
                    bill.refresh_from_db()
                    self.assertEqual(bill.round_off, abs(D(value)))
                    self.assertEqual(bill.round_off_debit_or_credit == side, D(value) > 0)
                    self.assertEqual(*self.sides(bill, party))
                    # Verifying again must not undo it.
                    bill.compute_round_off()
                    self.assertEqual(bill.round_off, abs(D(value)))
                    self.assertEqual(*self.sides(bill, party))

    def test_ledger_vouchers_keep_the_printed_figure_beside_a_wrong_line(self):
        for kind in self.LEDGER:
            with self.subTest(kind=kind):
                bill, _, _ = self.voucher(kind, "1500", "0.26")
                self.assertEqual(bill.compute_round_off(keep_printed=True), D("0.26"))
                bill, _, _ = self.voucher(kind, "1002")
                self.assertEqual(bill.compute_round_off(keep_printed=True), D("0"))


class AnalysisTests(TestCase):
    """From the reading to the saved voucher, both ways in."""

    @classmethod
    def setUpTestData(cls):
        VoucherTests.setUpTestData.__func__(cls)

    def data(self):
        rows = [{"description": "Paper", "category": "Office", "price": 1000, "quantity": 1, "amount": 1000}]
        return {"invoiceNumber": "RO-1", "dateIssued": "2026-12-01", "from": {"name": "A"}, "to": {"name": "B"},
                "items": rows, "expenses": rows, "total": 1002.4, "round_off": 2.4}

    def test_every_voucher(self):
        from apps.module.tally.views import (
            expense_bills, payment_bills, receipt_bills, sales_bills, vendor_bills,
        )
        for model, fresh, again in (
            (m.TallyVendorBill, vendor_bills.process_analysis_data, vendor_bills.process_existing_analysis_data),
            (m.TallySalesBill, sales_bills.process_analysis_data, sales_bills.process_existing_analysis_data),
            (m.TallyExpenseBill, expense_bills.process_expense_analysis_data, expense_bills.process_existing_expense_analysis_data),
            (m.TallyPaymentBill, payment_bills.process_payment_analysis_data, payment_bills.process_existing_payment_analysis_data),
            (m.TallyReceiptBill, receipt_bills.process_receipt_analysis_data, receipt_bills.process_existing_receipt_analysis_data),
        ):
            for run in (fresh, again):
                with self.subTest(run=run.__name__, model=model.__name__):
                    bill = model.objects.create(organization=self.org, file="x.pdf")
                    analyzed = run(bill, self.data(), self.org)
                    analyzed.refresh_from_db()
                    self.assertEqual(analyzed.round_off, D("2.40"))
                    self.assertEqual(analyzed.round_off_taxes, self.ledger)
