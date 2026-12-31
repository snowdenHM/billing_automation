"""The verify response body is frozen.

``get_structured_bill_data`` is what the purchase and sales detail
pages re-hydrate their form state from after a save. A key renamed or
dropped here does not raise anything — the form simply comes back with
an empty box, which is exactly how "we are loosing our selections"
was reported.

Same idea as ``test_tally_payload_frozen``, different consumer: that
one guards the connector's XML, this one guards the browser's JSON.
Both bodies are built from fixed data and compared whole with a
snapshot committed next to this file.

A deliberate change means regenerating:

    UPDATE_VERIFY_RESPONSE_SNAPSHOTS=1 python manage.py test \
        apps.common.tests.test_verify_response_frozen

and the diff on those files is then the change under review.
"""

import json
import os
import pathlib
from decimal import Decimal

from django.test import TestCase

from apps.module.tally import models as m
from apps.module.tally.views.sales_bills import (
    get_structured_bill_data as sales_body,
)
from apps.module.tally.views.vendor_bills import (
    get_structured_bill_data as vendor_body,
)
from apps.organizations.models import Organization
from apps.users.models import User

SNAPSHOTS = pathlib.Path(__file__).resolve().parent / "payload_snapshots"
UPDATE = os.environ.get("UPDATE_VERIFY_RESPONSE_SNAPSHOTS") == "1"


def stable(value):
    """Row ids differ between runs; nothing else here should."""
    if isinstance(value, dict):
        return {k: stable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [stable(v) for v in value]
    if isinstance(value, str) and len(value) == 36 and value.count("-") == 4:
        return "<id>"
    return value


class VerifyResponseIsFrozenTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        user = User.objects.create_user(
            email="verify-frozen@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Verify Frozen Org", owner=user, created_by=user,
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
        cls.igst = ledger("IGST 18%", "Duties & Taxes")
        cls.round_off = ledger("Round Off", "Indirect Expenses")

    # -- fixtures ----------------------------------------------------
    def _vendor(self):
        bill = m.TallyVendorBill.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        analysed = m.TallyVendorAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill, vendor=self.vendor,
            bill_no="VERIFY-1", bill_date="2026-12-01", due_date="2026-12-15",
            voucher_date="2026-12-02", total=Decimal("11800.00"),
            igst=Decimal("1800.00"), igst_taxes=self.igst,
            round_off=Decimal("0.40"), round_off_taxes=self.round_off,
            gst_type="IGST", note="a note", consolidate=False,
        )
        m.TallyVendorAnalyzedProduct.objects.create(
            organization=self.org, vendor_bill_analyzed=analysed,
            item_name="Paper", item_details="A4 paper", taxes=self.purchase,
            price=Decimal("100.00"), quantity=100, amount=Decimal("10000.00"),
            product_gst="18%", igst=Decimal("1800.00"), igst_ledger=self.igst,
        )
        # The consolidated block has its own branch in the body.
        m.TallyVendorConsolidatedProduct.objects.create(
            organization=self.org, vendor_bill_analyzed=analysed,
            item_name="Consolidated Items", item_details="all of it",
            taxes=self.purchase, price=Decimal("10000.00"), quantity=1,
            amount=Decimal("10000.00"), product_gst="18%",
            igst=Decimal("1800.00"), original_items_count=1,
        )
        return analysed

    def _sales(self):
        bill = m.TallySalesBill.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        analysed = m.TallySalesAnalyzedBill.objects.create(
            organization=self.org, selected_bill=bill, customer=self.customer,
            bill_no="VERIFY-2", bill_date="2026-12-01", due_date="2026-12-15",
            voucher_date="2026-12-02", total=Decimal("11800.00"),
            igst=Decimal("1800.00"), igst_taxes=self.igst,
            round_off=Decimal("0.40"), round_off_taxes=self.round_off,
            gst_type="IGST", note="a note", consolidate=False,
        )
        m.TallySalesAnalyzedProduct.objects.create(
            organization=self.org, sales_bill_analyzed=analysed,
            item_name="Paper", item_details="A4 paper", taxes=self.sales,
            price=Decimal("100.00"), quantity=100, amount=Decimal("10000.00"),
            product_gst="18%", igst=Decimal("1800.00"), igst_ledger=self.igst,
        )
        return analysed

    def _check(self, name, body):
        snapshot = SNAPSHOTS / f"verify_{name}.json"
        rendered = json.dumps(
            stable(body), indent=2, sort_keys=True, default=str,
        )
        if UPDATE:
            snapshot.write_text(rendered + "\n")
            self.skipTest(f"snapshot {snapshot.name} regenerated")
        self.assertTrue(
            snapshot.exists(),
            f"{snapshot.name} is missing — regenerate with "
            "UPDATE_VERIFY_RESPONSE_SNAPSHOTS=1",
        )
        self.assertEqual(
            rendered, snapshot.read_text().rstrip("\n"),
            f"the verify response for {name} changed. If that was "
            "deliberate, regenerate the snapshot and review its diff; "
            "if not, the detail page is about to lose a field.",
        )

    # -- the contract ------------------------------------------------
    def test_the_purchase_verify_response_is_unchanged(self):
        self._check("vendor", vendor_body(self._vendor(), self.org))

    def test_the_sales_verify_response_is_unchanged(self):
        self._check("sales", sales_body(self._sales(), self.org))

    def test_each_feed_publishes_its_own_party_key(self):
        """The one thing the shared body takes as a parameter."""
        purchase = vendor_body(self._vendor(), self.org)
        sales = sales_body(self._sales(), self.org)

        self.assertIn("vendor", purchase)
        self.assertNotIn("customer", purchase)
        self.assertEqual(purchase["vendor"]["vendor_name"], "Frozen Supplier")

        self.assertIn("customer", sales)
        self.assertNotIn("vendor", sales)
        self.assertEqual(sales["customer"]["customer_name"], "Frozen Customer")
