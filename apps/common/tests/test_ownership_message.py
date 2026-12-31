"""The mismatch message names the right party, in the client's words."""

from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.common.services.ownership import validate_bill_ownership
from apps.module.tally.models import (
    TallyExpenseBill, TallyPaymentBill, TallyReceiptBill, TallySalesBill,
    TallyVendorBill,
)
from apps.module.tally.serializers.bill_base import BaseTallyBillSerializer
from apps.organizations.models import Organization

SELLER = {"name": "Sharma Traders", "gst_number": "07AAACS1111A1Z1", "address": ""}
BUYER = {"name": "ICICI Bank LTD", "gst_number": "06AAACI1195H1ZQ", "address": ""}
TAIL = ", doesn't agree with the organization name or GST no."


def describe(model, *, data=None, org="ABC Pvt limited", **fields):
    bill = model(
        analysed_data=data or {"from": SELLER, "to": BUYER},
        organization=Organization(name=org, unique_name="abc", gst_number=""),
        **fields,
    )
    return BaseTallyBillSerializer().get_description(bill)


class OwnershipMessageTests(SimpleTestCase):

    def test_bills_received_name_the_buyer(self):
        for model, label in (
            (TallyVendorBill, "vendor bill"),
            (TallyExpenseBill, "expense bill"),
            (TallyPaymentBill, "payment bill"),
            # A receipt reads `to` as well — see
            # validate_receipt_bill_ownership for the production counts.
            (TallyReceiptBill, "receipt bill"),
        ):
            with self.subTest(model=model.__name__):
                self.assertEqual(
                    describe(model),
                    f"This {label} is issued to ICICI Bank LTD "
                    f"(GST No: 06AAACI1195H1ZQ)" + TAIL,
                )

    def test_a_sales_invoice_names_the_seller(self):
        """Sales is the one feed that reads ``from``, so its wording differs."""
        self.assertEqual(
            describe(TallySalesBill),
            "This bill is issued by Sharma Traders "
            "(GST No: 07AAACS1111A1Z1)" + TAIL,
        )

    def test_a_bill_flagged_under_the_old_wording_shows_the_new_one(self):
        text = describe(
            TallyVendorBill,
            description="❌ Vendor bill NOT matched to organization. ...",
        )
        self.assertTrue(text.startswith("This vendor bill is issued to ICICI"))

    def test_a_bill_that_is_ours_keeps_its_stored_reason(self):
        self.assertEqual(
            describe(
                TallyVendorBill, bill_belong_your_org=True,
                description="GST match: X",
            ),
            "GST match: X",
        )

    def test_a_missing_gst_number_is_said_not_left_blank(self):
        text = describe(
            TallyVendorBill,
            data={"from": SELLER, "to": {"name": "ICICI Bank LTD"}},
        )
        self.assertIn("ICICI Bank LTD (GST No: not found)", text)

    def test_the_verdict_itself_is_unchanged(self):
        org = SimpleNamespace(name="ICICI Bank Limited", gst_number="06AAACI1195H1ZQ")
        data = {"from": SELLER, "to": BUYER}
        self.assertTrue(validate_bill_ownership(data, org)["is_valid"])
        self.assertFalse(
            validate_bill_ownership(data, org, check_field="from")["is_valid"]
        )
