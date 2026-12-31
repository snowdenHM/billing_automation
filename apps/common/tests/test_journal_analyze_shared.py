"""The analyse endpoint of the three journal feeds, now one function.

``payment_bill_analyze`` and ``receipt_bill_analyze`` were 114-line
copies of each other and had no test at all, so the shared extraction
would have come out green whatever it did. These drive the endpoint for
real: the feed descriptor has to supply the right bill model, the right
request serializer and the right wording, or the response is wrong.

The AI itself is not called — the paths here are the three the operator
actually meets when something is off (bad request, wrong id, already
analysed). The pure helpers the two feeds now share are exercised
directly below them.
"""

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from django.test import SimpleTestCase

from apps.module.tally.models import (
    Ledger, ParentLedger, TallyPaymentBill, TallyReceiptBill,
)
from apps.module.tally.views.journal_common import (
    classify_money_mode,
    extract_journal_lines_from_properties,
    is_blank_ledger,
    resolve_journal_tax_ledger,
)
from apps.organizations.models import Organization, OrgMembership

User = get_user_model()


class JournalAnalyzeEndpointTests(APITestCase):
    """One shared view, two feeds, two sets of wording."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="analyze@journal.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Journal Analyze Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        cls.payment = TallyPaymentBill.objects.create(
            organization=cls.org, bill_munshi_name="PAY-ANALYZE-1",
            uploaded_by=cls.user, process=True,
        )
        cls.receipt = TallyReceiptBill.objects.create(
            organization=cls.org, bill_munshi_name="RCP-ANALYZE-1",
            uploaded_by=cls.user, process=True,
        )

    def setUp(self):
        self.client.force_authenticate(user=self.user)

    def url(self, name):
        return reverse(f"tally:{name}", args=[self.org.id])

    FEEDS = (
        ("payment-voucher-analyze", "Payment", "payment"),
        ("receipt-voucher-analyze", "Receipt", "receipt"),
    )

    def test_a_request_without_a_bill_id_is_refused(self):
        for name, _label, _kind in self.FEEDS:
            with self.subTest(feed=name):
                response = self.client.post(self.url(name), {}, format="json")
                self.assertEqual(
                    response.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY,
                )
                self.assertEqual(
                    response.data["error_code"], "INVALID_ANALYSIS_REQUEST",
                )

    def test_an_unknown_bill_is_a_404(self):
        unknown = "00000000-0000-0000-0000-000000000001"
        for name, _label, _kind in self.FEEDS:
            with self.subTest(feed=name):
                response = self.client.post(
                    self.url(name), {"bill_id": unknown}, format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_the_other_feeds_bill_is_not_found_either(self):
        """The feed descriptor must bring its own bill model.

        A payment id posted to the receipt endpoint has to miss. If both
        feeds shared one model the analysis would run on the wrong bill.
        """
        response = self.client.post(
            self.url("receipt-voucher-analyze"),
            {"bill_id": str(self.payment.id)}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        response = self.client.post(
            self.url("payment-voucher-analyze"),
            {"bill_id": str(self.receipt.id)}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_an_analysed_bill_says_so_in_its_own_words(self):
        for name, label, kind in self.FEEDS:
            bill = self.payment if kind == "payment" else self.receipt
            with self.subTest(feed=name):
                response = self.client.post(
                    self.url(name), {"bill_id": str(bill.id)}, format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(
                    response.data["error_code"], "EXPENSE_BILL_ALREADY_PROCESSED",
                    "the frontend reads this code — it must not drift",
                )
                self.assertEqual(
                    response.data["message"], f"{label} Bill Already Analyzed",
                )
                self.assertIn(f"This {kind} bill", response.data["data"])


class MoneyModeTests(APITestCase):
    """Bank vs Cash comes off the ledger's parent group."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="mode@journal.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Mode Org", owner=cls.user, created_by=cls.user,
        )
        cls.bank_group = ParentLedger.objects.create(
            organization=cls.org, parent="Bank Accounts",
        )
        cls.cash_group = ParentLedger.objects.create(
            organization=cls.org, parent="Cash-in-Hand",
        )
        cls.other_group = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        cls.bank = Ledger.objects.create(
            organization=cls.org, name="HDFC Bank", parent=cls.bank_group,
        )
        cls.cash = Ledger.objects.create(
            organization=cls.org, name="Petty Cash", parent=cls.cash_group,
        )
        cls.other = Ledger.objects.create(
            organization=cls.org, name="Bank Charges", parent=cls.other_group,
        )
        # ``parent`` is NOT NULL in the table, so this one stays
        # unsaved — the guard exists for a ledger handed in from code.
        cls.orphan = Ledger(organization=cls.org, name="No Parent", parent=None)

    def test_a_bank_group_reads_bank(self):
        self.assertEqual(classify_money_mode(self.bank), "Bank")

    def test_a_cash_group_reads_cash(self):
        self.assertEqual(classify_money_mode(self.cash), "Cash")

    def test_any_other_group_reads_back_its_own_name(self):
        self.assertEqual(classify_money_mode(self.other), "Indirect Expenses")

    def test_no_ledger_and_no_parent_read_blank(self):
        self.assertEqual(classify_money_mode(None), "")
        self.assertEqual(classify_money_mode(self.orphan), "")

    def test_a_tax_ledger_resolves_by_uuid_before_name(self):
        picked = resolve_journal_tax_ledger(
            {"ledger_id": str(self.bank.id)}, "tds", self.org,
        )
        self.assertEqual(picked, self.bank)

    def test_a_blank_sentinel_clears_the_slot_instead_of_creating_a_ledger(self):
        before = Ledger.objects.filter(organization=self.org).count()
        self.assertIsNone(
            resolve_journal_tax_ledger({"ledger": "No Tax Ledger"}, "tds", self.org)
        )
        self.assertEqual(
            Ledger.objects.filter(organization=self.org).count(), before,
            "a blank sentinel spawned a ledger",
        )


class PropertiesExtractionTests(SimpleTestCase):
    """The schema-shaped payload all three feeds may still be storing."""

    def test_lines_come_out_of_the_expenses_block(self):
        rows = extract_journal_lines_from_properties({
            "properties": {"expenses": {"items": [
                {"description": {"const": "Courier"},
                 "category": {"const": "Freight"},
                 "amount": {"const": 250}},
            ]}}
        }, alt_key="payments")
        self.assertEqual(rows, [
            {"description": "Courier", "category": "Freight", "amount": 250},
        ])

    def test_an_older_payload_under_the_feeds_own_key_still_parses(self):
        rows = extract_journal_lines_from_properties({
            "properties": {"receipts": {"items": [
                {"amount": {"const": 90}},
            ]}}
        }, alt_key="receipts")
        self.assertEqual(rows, [
            {"description": "", "category": "", "amount": 90},
        ])

    def test_junk_gives_an_empty_list_rather_than_an_exception(self):
        self.assertEqual(extract_journal_lines_from_properties(None), [])
        self.assertEqual(
            extract_journal_lines_from_properties({"properties": {"expenses": 7}}), [],
        )

    def test_the_blank_sentinels_are_case_insensitive(self):
        self.assertTrue(is_blank_ledger("No Tax Ledger"))
        self.assertTrue(is_blank_ledger(""))
        self.assertTrue(is_blank_ledger(None))
        self.assertFalse(is_blank_ledger("HDFC Bank"))
