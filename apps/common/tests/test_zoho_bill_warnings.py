"""Opening a Zoho bill says when it is a duplicate or somebody else's.

The client's Correction 5: "System doesn't show warning message for
External bills or Duplicate bills like we have in Tally". The upload
models held both answers and the bill endpoint sent neither. Payment and
receipt vouchers never stored the ownership at all, so their stored flag
reads "not ours" for every bill.
"""

from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.module.zoho.models import (
    ExpenseBill, JournalBill, PaymentBill, ReceiptBill, SalesBill, VendorBill,
)
from apps.organizations.models import Organization, OrgMembership
from apps.users.models import User

OURS = {"name": "Warning Traders", "gst_number": "27AAACW1234A1Z5", "address": ""}
THEIRS = {"name": "Someone Else Ltd", "gst_number": "29ZZZZZ9999Z1Z9", "address": ""}
BLANK = {"name": "", "gst_number": "", "address": ""}

# route prefix, model, side of the bill that should be the organisation
KINDS = [
    ("vendor", VendorBill, "to"),
    ("expense", ExpenseBill, "to"),
    ("journal", JournalBill, "to"),
    ("payment", PaymentBill, "to"),
    ("sales", SalesBill, "from"),
    ("receipt", ReceiptBill, "from"),
]


class ZohoBillWarningTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="warn@example.com", password="x",
            first_name="W", last_name="N",
        )
        cls.org = Organization.objects.create(
            name="Warning Traders", gst_number=OURS["gst_number"],
            created_by=cls.user, owner=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )

    def setUp(self):
        self.client.force_authenticate(user=self.user)

    def _bill(self, model, name="BM-1", **fields):
        fields.setdefault("status", "Analysed")
        return model.objects.create(
            organization=self.org, billmunshiName=name, **fields,
        )

    def _open(self, kind, bill):
        response = self.client.get(
            reverse(f"zoho:{kind}_bill_detail", args=[self.org.id, bill.id]),
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.data

    def _row(self, kind, bill):
        response = self.client.get(
            reverse(f"zoho:{kind}_bills_list", args=[self.org.id]),
        )
        return next(
            row for row in response.data["results"]
            if str(row["id"]) == str(bill.id)
        )

    @staticmethod
    def _parties(side, party):
        other = "from" if side == "to" else "to"
        return {side: party, other: THEIRS}

    def test_our_own_bill_carries_no_warning(self):
        for kind, model, side in KINDS:
            with self.subTest(kind):
                bill = self._bill(model, analysed_data=self._parties(side, OURS))
                for data in (self._open(kind, bill), self._row(kind, bill)):
                    self.assertIs(data["bill_belong_your_org"], True)

    def test_somebody_elses_bill_is_named_in_the_clients_words(self):
        for kind, model, side in KINDS:
            with self.subTest(kind):
                bill = self._bill(
                    model, analysed_data={side: THEIRS},
                    description="GST number does not match",
                )
                opening = (
                    "This bill is issued by" if side == "from" else "is issued to"
                )
                for data in (self._open(kind, bill), self._row(kind, bill)):
                    self.assertIs(data["bill_belong_your_org"], False)
                    self.assertIn(opening, data["description"])
                    self.assertIn("Someone Else Ltd", data["description"])
                    self.assertIn(THEIRS["gst_number"], data["description"])

    def test_a_bill_nobody_has_read_is_not_called_external(self):
        for kind, model, _ in KINDS:
            with self.subTest(kind):
                bill = self._bill(model, status="Draft")
                self.assertIs(self._open(kind, bill)["bill_belong_your_org"], True)

    def test_a_bill_without_the_party_is_not_called_external(self):
        for kind, model, side in KINDS:
            with self.subTest(kind):
                bill = self._bill(model, analysed_data=self._parties(side, BLANK))
                self.assertIs(self._open(kind, bill)["bill_belong_your_org"], True)

    def test_odd_analysis_does_not_break_the_page(self):
        odd = ([], "text", {"to": None}, {"to": {"name": None}})
        for number, value in enumerate(odd):
            with self.subTest(value=value):
                bill = self._bill(VendorBill, f"BM-{number}", analysed_data=value)
                self._open("vendor", bill)

    def test_the_suppliers_gst_reason_is_kept(self):
        reason = "GST 1 belongs to existing vendor Acme — low confidence"
        bill = self._bill(
            VendorBill, analysed_data={"to": OURS}, description=reason,
        )
        data = self._open("vendor", bill)
        self.assertIs(data["bill_belong_your_org"], False)
        self.assertEqual(data["description"], reason)

    def test_the_bill_sends_the_duplicate_it_matches(self):
        match = [{"bill_id": "x", "bill_name": "BM-0", "similarity_score": 96}]
        for kind, model, side in KINDS:
            with self.subTest(kind):
                bill = self._bill(
                    model, analysed_data=self._parties(side, OURS),
                    is_duplicate=True, duplicate_score=96,
                    duplicate_matched_bills=match,
                )
                data = self._open(kind, bill)
                self.assertIs(data["is_duplicate"], True)
                self.assertEqual(data["duplicate_score"], 96)
                self.assertEqual(data["duplicate_matched_bills"], match)

    def test_analyze_keeps_the_duplicate_on_the_bill(self):
        """It was worked out, put in the one reply and then forgotten."""
        first = self._bill(ExpenseBill, "BM-FIRST")
        bill = ExpenseBill.objects.create(
            organization=self.org, billmunshiName="BM-SECOND", status="Draft",
            file=SimpleUploadedFile("b.pdf", b"%PDF-1.4"),
        )
        views = "apps.module.zoho.views.expense_bills"
        found = (True, [{
            "bill": first, "similarity_score": 97.0, "match_reasons": [],
            "invoice_number": "7", "vendor_name": "V", "total": 1, "date": "",
        }], 97.0)
        with patch(f"{views}.analyze_bill_with_openai", return_value={"to": OURS}), \
             patch(f"{views}.create_expense_zoho_objects_from_analysis"), \
             patch(f"{views}.check_duplicate_expense_bill", return_value=found):
            response = self.client.post(reverse(
                "zoho:expense_bill_analyze", args=[self.org.id, bill.id],
            ))
        self.assertEqual(response.status_code, 200, response.content)
        data = self._open("expense", bill)
        self.assertIs(data["is_duplicate"], True)
        self.assertEqual(
            data["duplicate_matched_bills"][0]["bill_name"], "BM-FIRST",
        )

    def test_the_background_job_names_the_bill_it_matched(self):
        from apps.common.services.tasks import build_duplicate_metadata

        first = self._bill(VendorBill, "BM-FIRST")
        entry = build_duplicate_metadata([{"bill": first}])[0]
        self.assertEqual(entry["bill_name"], "BM-FIRST")


class ZohoPaymentOwnershipIsStoredTests(APITestCase):
    """The flag on the record, not just the one computed when it is read.

    The detail and list endpoints work the verdict out from
    ``analysed_data`` every time they are read, which is why the tests
    above pass without anything having written it. The column itself was
    another matter: Zoho's vendor, expense, journal and sales creators all
    wrote ``bill_belong_your_org``, and the payment and receipt creator —
    one shared function for both — never validated ownership at all, so
    the stored column stayed False on every voucher. The admin list and
    any query that filters on it read that column.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="ownstore@example.com", password="x",
            first_name="O", last_name="S",
        )
        cls.org = Organization.objects.create(
            name="Warning Traders", gst_number=OURS["gst_number"],
            created_by=cls.user, owner=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )

    def _analyse(self, kind, parties, tag=""):
        """Run the real creator for one of the two voucher feeds."""
        if kind == "payment":
            from apps.module.zoho.views.payment_bills import (
                create_payment_zoho_objects_from_analysis as creator,
            )
            model = PaymentBill
        else:
            from apps.module.zoho.views.receipt_bills import (
                create_receipt_zoho_objects_from_analysis as creator,
            )
            model = ReceiptBill

        bill = model.objects.create(
            organization=self.org, billmunshiName=f"OWN-{kind}{tag}",
            status="Analysed",
        )
        creator(bill, {**parties, "invoiceNumber": "X-1", "total": 100}, self.org)
        bill.refresh_from_db()
        return bill

    def test_the_voucher_records_whose_it_is(self):
        # A payment names the vendor under ``from`` and us under ``to``;
        # a receipt the other way round.
        for kind, ours in (("payment", "to"), ("receipt", "from")):
            theirs = "from" if ours == "to" else "to"
            with self.subTest(kind=kind, document="ours"):
                bill = self._analyse(kind, {ours: OURS, theirs: THEIRS}, "-ours")
                self.assertTrue(
                    bill.bill_belong_your_org,
                    "the organisation's own voucher was stored as External",
                )
            with self.subTest(kind=kind, document="somebody else's"):
                bill = self._analyse(kind, {ours: THEIRS, theirs: OURS}, "-theirs")
                self.assertFalse(
                    bill.bill_belong_your_org,
                    "a voucher made out to another company was stored as ours",
                )
