"""The saved discount / cess / freight mapping is read at sync time.

The setup page saves ``discount_ledger``, ``cess_ledger`` and
``freight_ledger`` (and their ``_sales`` twins). Nothing read them, so a
bill carrying one of those amounts without a ledger went into the sync
payload against a ledger literally named "No Tax Ledger". These tests
pin the mapping being read, and that a ledger already on the bill still
wins over it.
"""

from decimal import Decimal

from django.test import TestCase

from apps.module.tally import models as m
from apps.module.tally.views.vendor_bills import prepare_sync_data
from apps.module.tally.views.receipt_bills import prepare_receipt_sync_data
from apps.module.tally.views.sales_bills import prepare_sync_data as sales_sync
from apps.organizations.models import Organization
from apps.users.models import User


class _Fixtures:
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="adjust@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Adjustment Org", owner=cls.user, created_by=cls.user,
        )

        def ledger(name, parent):
            group, _ = m.ParentLedger.objects.get_or_create(
                organization=cls.org, parent=parent,
            )
            return m.Ledger.objects.create(
                organization=cls.org, name=name, parent=group,
            )

        cls.vendor = ledger("Adjust Supplier", "Sundry Creditors")
        cls.customer = ledger("Adjust Customer", "Sundry Debtors")
        cls.purchase = ledger("Purchase 18%", "Purchase Accounts")
        cls.sales_ledger = ledger("Sales 18%", "Sales Accounts")
        cls.igst = ledger("IGST Input 18%", "Duties & Taxes")
        cls.discount_purchase = ledger("Discount Received", "Indirect Incomes")
        cls.discount_sales = ledger("Discount Allowed", "Indirect Expenses")
        cls.freight = ledger("Freight & Cartage", "Indirect Expenses")
        cls.bank = ledger("HDFC Bank", "Bank Accounts")
        cls.tds_sales = ledger("TDS Receivable", "Duties & Taxes")

        cls.config = m.TallyConfig.objects.create(organization=cls.org)
        cls.config.discount_ledger = cls.discount_purchase
        cls.config.discount_ledger_sales = cls.discount_sales
        cls.config.freight_ledger = cls.freight
        cls.config.tds_ledger_sales = cls.tds_sales
        cls.config.save()

    def _vendor_bill(self, **extra):
        bill = m.TallyVendorBill.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        analysed = m.TallyVendorAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill, vendor=self.vendor,
            bill_no="ADJ-1", bill_date="2026-12-01", voucher_date="2026-12-01",
            total=Decimal("11800.00"), igst=Decimal("1800.00"),
            igst_taxes=self.igst, gst_type="IGST", consolidate=False,
            **extra,
        )
        m.TallyVendorAnalyzedProduct.objects.create(
            organization=self.org, vendor_bill_analyzed=analysed,
            item_name="Paper", item_details="A4 paper", taxes=self.purchase,
            price=Decimal("100.00"), quantity=100, amount=Decimal("10000.00"),
            product_gst="18%", igst=Decimal("1800.00"), igst_ledger=self.igst,
        )
        return analysed

    @staticmethod
    def _named(payload, name):
        rows = payload["data"]["ledgers"]
        return [row for row in rows if row["ledger"] == name]


class AdjustmentLedgerMappingTests(_Fixtures, TestCase):
    def test_discount_with_no_ledger_uses_the_saved_mapping(self):
        analysed = self._vendor_bill(discount=Decimal("-100.00"))
        payload = prepare_sync_data(analysed, self.org)
        self.assertEqual(self._named(payload, "No Tax Ledger"), [])
        rows = self._named(payload, "Discount Received")
        self.assertEqual(len(rows), 1)
        self.assertEqual(Decimal(rows[0]["amount"]), Decimal("-100.00"))

    def test_freight_with_no_ledger_uses_the_saved_mapping(self):
        analysed = self._vendor_bill(freight=Decimal("250.00"))
        payload = prepare_sync_data(analysed, self.org)
        self.assertEqual(self._named(payload, "No Tax Ledger"), [])
        self.assertEqual(len(self._named(payload, "Freight & Cartage")), 1)

    def test_a_ledger_on_the_bill_still_wins(self):
        other = m.Ledger.objects.create(
            organization=self.org, name="Rebate Given",
            parent=self.discount_purchase.parent,
        )
        analysed = self._vendor_bill(
            discount=Decimal("-100.00"), discount_taxes=other,
        )
        payload = prepare_sync_data(analysed, self.org)
        self.assertEqual(len(self._named(payload, "Rebate Given")), 1)
        self.assertEqual(self._named(payload, "Discount Received"), [])

    def test_cess_without_a_mapping_is_unchanged(self):
        """Nothing mapped, nothing to read.

        No parent-group scan here on purpose: a seeded config points cess
        at Indirect Expenses, and taking the first ledger there stamped a
        cess amount "Discount Allowed".
        """
        analysed = self._vendor_bill(cess=Decimal("50.00"))
        payload = prepare_sync_data(analysed, self.org)
        self.assertEqual(len(self._named(payload, "No Tax Ledger")), 1)

    def test_a_sales_voucher_reads_the_sales_side_mapping(self):
        bill = m.TallySalesBill.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        analysed = m.TallySalesAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill, customer=self.customer,
            bill_no="ADJ-2", bill_date="2026-12-01", voucher_date="2026-12-01",
            total=Decimal("11800.00"), igst=Decimal("1800.00"),
            igst_taxes=self.igst, gst_type="IGST", consolidate=False,
            discount=Decimal("-100.00"),
        )
        m.TallySalesAnalyzedProduct.objects.create(
            organization=self.org, sales_bill_analyzed=analysed,
            item_name="Paper", item_details="A4 paper", taxes=self.sales_ledger,
            price=Decimal("100.00"), quantity=100, amount=Decimal("10000.00"),
            product_gst="18%", igst=Decimal("1800.00"), igst_ledger=self.igst,
        )
        payload = sales_sync(analysed, self.org)
        self.assertEqual(len(self._named(payload, "Discount Allowed")), 1)
        self.assertEqual(self._named(payload, "Discount Received"), [])


class ReceiptTdsMappingTests(_Fixtures, TestCase):
    """A TDS amount with no ledger used to vanish from the voucher."""

    def _receipt(self, **extra):
        bill = m.TallyReceiptBill.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        analysed = m.TallyReceiptAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill, customer=self.customer,
            customer_debit_or_credit="debit", customer_amount=Decimal("11700.00"),
            receipt_mode=self.bank, bill_no="ADJ-3",
            bill_date="2026-12-01", voucher_date="2026-12-01",
            total=Decimal("11800.00"), igst=Decimal("1800.00"), igst_taxes=self.igst,
            igst_debit_or_credit="credit", consolidate=False, **extra,
        )
        m.TallyReceiptAnalyzedProduct.objects.create(
            organization=self.org, receipt_bill=analysed,
            item_details="Consulting", chart_of_accounts=self.sales_ledger,
            amount=Decimal("10000.00"), debit_or_credit="credit",
        )
        m.TallyReceiptGstLine.objects.create(
            organization=self.org, receipt_bill=analysed, rate="18%",
            tax_type="IGST", amount=Decimal("1800.00"), ledger=self.igst,
            debit_or_credit="credit",
        )
        return analysed

    def test_tds_with_no_ledger_reads_the_sales_mapping(self):
        analysed = self._receipt(
            tds=Decimal("100.00"), tds_debit_or_credit="debit",
        )
        payload = prepare_receipt_sync_data(analysed, self.org)
        self.assertEqual(len(self._named(payload, "TDS Receivable")), 1)

    def test_nothing_mapped_means_nothing_to_read(self):
        """Unmapped stays unmapped; the caller keeps its own behaviour.

        Asserted on the picker rather than on a payload: with no TDS
        ledger the voucher no longer balances, and the sync builder
        refuses an unbalanced voucher before it returns one.
        """
        from apps.module.tally.models import _pick_adjustment_ledger

        self.config.tds_ledger_sales = None
        self.config.tds_ledger = None
        self.config.save()
        self.addCleanup(self._restore_tds)
        self.assertIsNone(
            _pick_adjustment_ledger(self.org, "tds", sales_side=True),
        )

    def _restore_tds(self):
        self.config.tds_ledger_sales = self.tds_sales
        self.config.save()
