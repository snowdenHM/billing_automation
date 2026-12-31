"""Query budgets for the bill list endpoints.

The suite had no ``assertNumQueries`` at all, so nothing stopped an N+1
from shipping — and a list that renders 50 bills with their party and
line ledgers is exactly where one hurts.

Each endpoint is seeded twice, at N=3 and at N=12, and the two counts
must be **equal**. That comparison is the test; the pinned number is only
there so a regression names itself. A budget asserted at one size alone
passes an N+1 happily.

What this found: every Tally voucher list cost five queries per row in
spite of its prefetch. ``BaseTallyBillSerializer._header`` read the
analysed header with ``.first()``, and ``first()`` on a model with no
``Meta.ordering`` re-orders by pk, which clones the queryset and so
ignores ``prefetch_related`` entirely. Each row then re-fetched the
header twice over, its party ledger, its lines and the lines' ledger.
24 -> 9 queries at N=3, 69 -> 9 at N=12.
"""

from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.common.maintenance import get_maintenance_state
from apps.module.banking.models import BankStatement, BankTransaction
from apps.module.tally.ledger_usage import _voucher_relations
from apps.module.tally.models import Ledger, ParentLedger
from apps.module.tally.serializers.bill_base import (
    BaseBillDetailSerializer, BaseTallyBillSerializer,
)
from apps.module.tally.views.bill_move import MODULES
from apps.module.zoho.models import (
    ExpenseBill, ExpenseZohoBill, JournalBill, JournalZohoBill, PaymentBill,
    PaymentZohoBill, ReceiptBill, ReceiptZohoBill, SalesBill, SalesZohoBill,
    VendorBill, VendorZohoBill, ZohoCustomer, ZohoVendor,
)
from apps.organizations.models import OrgMembership, Organization

User = get_user_model()

SIZES = (3, 12)

TALLY_LIST_ROUTES = {
    "vendor": "tally:vendor-bills-list",
    "sales": "tally:sales-bills-list",
    "expense": "tally:expense-bills-list",
    "payment": "tally:payment-vouchers-list",
    "receipt": "tally:receipt-vouchers-list",
}

# 3 auth/org + count + page + 4 prefetches (header, party, lines, line ledger).
TALLY_LIST_QUERIES = 9

ZOHO_LISTS = {
    "vendor": (VendorBill, VendorZohoBill, "vendor", "zoho:vendor_bills_list"),
    "sales": (SalesBill, SalesZohoBill, "customer", "zoho:sales_bills_list"),
    "expense": (ExpenseBill, ExpenseZohoBill, "vendor", "zoho:expense_bills_list"),
    "journal": (JournalBill, JournalZohoBill, "vendor", "zoho:journal_bills_list"),
    "payment": (PaymentBill, PaymentZohoBill, "vendor", "zoho:payment_bills_list"),
    "receipt": (ReceiptBill, ReceiptZohoBill, "customer", "zoho:receipt_bills_list"),
}

# 3 auth/org + count + page. The Zoho list serializer reads nothing but
# the uploader, which the view already select_relateds.
ZOHO_LIST_QUERIES = 5

LEDGER_LIST_QUERIES = 5
BANKING_LIST_QUERIES = 4


class _ListBudgetBase(APITestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="budget@billmunshi.test", password="x-test-pass-123",
            first_name="Asha", last_name="Rao",
        )
        cls.org = Organization.objects.create(
            name="Budget Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        cls.parents = ParentLedger.objects.create(
            organization=cls.org, parent="Sundry Creditors",
        )
        cls.party = Ledger.objects.create(
            organization=cls.org, name="MAPLE FURNISHERS", parent=cls.parents,
        )
        cls.line = Ledger.objects.create(
            organization=cls.org, name="PURCHASE A/C", parent=cls.parents,
        )
        cls.other_line = Ledger.objects.create(
            organization=cls.org, name="FREIGHT A/C", parent=cls.parents,
        )

    def setUp(self):
        self.client.force_authenticate(user=self.user)
        # The maintenance-mode row is read once and then held in the
        # shared cache. Prime it here so the first measured request is
        # not charged for a warm-up every other request never pays.
        get_maintenance_state()

    def query_count(self, route, **params):
        """(number of queries, response) for one GET, measured warm.

        One unmeasured request first. Several things in this stack are
        read once per process and then held — the maintenance row is
        only the one we found by name — so a cold request is charged a
        warm-up that no other request pays, and the pinned numbers
        below then depend on which tests happened to run first. Pinning
        a cold count made this file fail in suite order and pass in
        isolation, which is worse than having no pin at all.

        The warm-up cannot hide an N+1: a per-row query is paid on
        every request, warm or cold.
        """
        url = reverse(route, args=[self.org.id])
        self.client.get(url, params)
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200, response.data)
        return len(ctx.captured_queries), response

    def seed_tally(self, key, n):
        """*n* analysed vouchers of type *key*, each with a party and lines.

        Every row carries the relations the list columns read, so a
        per-row query shows up as one.
        """
        spec = MODULES[key]
        spec["bill"].objects.filter(organization=self.org).delete()
        field = "taxes" if spec["shape"] == "item" else "chart_of_accounts"
        for i in range(n):
            bill = spec["bill"].objects.create(
                organization=self.org, status="Analysed",
                bill_munshi_name=f"20260101TB{i:05d}", uploaded_by=self.user,
            )
            header = spec["analysed"].objects.create(
                organization=self.org, selected_bill=bill,
                bill_no=f"INV-{i}", total=Decimal("1180.00"),
                igst=Decimal("180.00"),
                **{spec["party"]: self.party},
            )
            # Two lines on every other voucher, so the "n ledgers" branch
            # of ``get_ledger_name`` is exercised at both sizes.
            ledgers = [self.line] if i % 2 else [self.line, self.other_line]
            for ledger in ledgers:
                spec["product"].objects.create(
                    organization=self.org, item_details="Line",
                    amount=Decimal("1000.00"),
                    **{spec["fk"]: header, field: ledger},
                )

    def seed_zoho(self, key, n):
        bill_model, header_model, party_field, _ = ZOHO_LISTS[key]
        bill_model.objects.filter(organization=self.org).delete()
        party_model = ZohoCustomer if party_field == "customer" else ZohoVendor
        for i in range(n):
            bill = bill_model.objects.create(
                organization=self.org, billmunshiName=f"ZB-{n}-{i:05d}",
                status="Analysed", uploaded_by=self.user,
            )
            party = party_model.objects.create(
                organization=self.org, contactId=f"{key}-{n}-{i}",
                companyName=f"SUPPLIER {i}", gstNo="",
            )
            header_model.objects.create(
                organization=self.org, selectBill=bill, bill_no=f"INV-{i}",
                **{party_field: party},
            )


class TallyVoucherListBudgetTests(_ListBudgetBase):
    """The five Tally voucher feeds."""

    def test_query_count_does_not_grow_with_the_number_of_bills(self):
        for key, route in TALLY_LIST_ROUTES.items():
            with self.subTest(voucher=key):
                counts = {}
                for n in SIZES:
                    self.seed_tally(key, n)
                    counts[n], response = self.query_count(route)
                    self.assertEqual(len(response.data["results"]), n)
                self.assertEqual(
                    counts[3], counts[12],
                    f"{key} list costs {counts[3]} queries for 3 bills and "
                    f"{counts[12]} for 12 — one per row somewhere",
                )

    def test_query_count_is_pinned(self):
        for key, route in TALLY_LIST_ROUTES.items():
            for n in SIZES:
                with self.subTest(voucher=key, bills=n):
                    self.seed_tally(key, n)
                    with self.assertNumQueries(TALLY_LIST_QUERIES):
                        self.client.get(reverse(route, args=[self.org.id]))

    def test_a_bill_with_no_analysed_header_costs_nothing_extra(self):
        """The header columns are null on a draft; they must stay free."""
        for key, route in TALLY_LIST_ROUTES.items():
            with self.subTest(voucher=key):
                self.seed_tally(key, 3)
                for i in range(9):
                    MODULES[key]["bill"].objects.create(
                        organization=self.org, status="Draft",
                        bill_munshi_name=f"20260101DR{i:05d}",
                        uploaded_by=self.user,
                    )
                with self.assertNumQueries(TALLY_LIST_QUERIES):
                    self.client.get(reverse(route, args=[self.org.id]))


def _legacy_header(obj):
    """``_header`` as it stood before the prefetch fix."""
    if not hasattr(obj, "_cached_header"):
        manager = getattr(obj, "analysed_headers", None)
        obj._cached_header = manager.first() if manager is not None else None
    return obj._cached_header


def _legacy_voucher_date(self, obj):
    """``get_voucher_date`` as it stood before the prefetch fix."""
    header = getattr(obj, "analysed_headers", None)
    if header is None:
        return None
    row = header.first()
    if row is None:
        return None
    return getattr(row, "voucher_date", None) or timezone.localdate()


class TallyListBodyUnchangedTests(_ListBudgetBase):
    """The fix is performance only: the bytes on the wire are the same.

    Both implementations are run against the same rows in one test and
    their rendered responses compared byte for byte, so this is a proof
    rather than an eyeballed diff.
    """

    def test_body_is_byte_identical_to_the_pre_fix_implementation(self):
        for key, route in TALLY_LIST_ROUTES.items():
            with self.subTest(voucher=key):
                self.seed_tally(key, 12)
                # A dateless draft and a header-less bill too, so the
                # null branches are compared as well as the filled ones.
                MODULES[key]["bill"].objects.create(
                    organization=self.org, status="Draft",
                    bill_munshi_name="20260101DR00001", uploaded_by=self.user,
                )
                url = reverse(route, args=[self.org.id])

                with CaptureQueriesContext(connection) as fixed_ctx:
                    fixed = self.client.get(url).content
                with mock.patch.object(
                    BaseTallyBillSerializer, "_header",
                    staticmethod(_legacy_header),
                ), mock.patch.object(
                    BaseTallyBillSerializer, "get_voucher_date",
                    _legacy_voucher_date,
                ):
                    with CaptureQueriesContext(connection) as legacy_ctx:
                        legacy = self.client.get(url).content

                self.assertEqual(fixed, legacy)
                # And the patch really took: the old code is still the
                # slow one, so an equal body is not an equal code path.
                self.assertGreater(
                    len(legacy_ctx.captured_queries),
                    len(fixed_ctx.captured_queries),
                )


class ZohoVoucherListBudgetTests(_ListBudgetBase):
    """The six Zoho bill feeds."""

    def test_query_count_does_not_grow_with_the_number_of_bills(self):
        for key, (_, _, _, route) in ZOHO_LISTS.items():
            with self.subTest(voucher=key):
                counts = {}
                for n in SIZES:
                    self.seed_zoho(key, n)
                    counts[n], response = self.query_count(route)
                    self.assertEqual(len(response.data["results"]), n)
                self.assertEqual(counts[3], counts[12])

    def test_query_count_is_pinned(self):
        for key, (_, _, _, route) in ZOHO_LISTS.items():
            for n in SIZES:
                with self.subTest(voucher=key, bills=n):
                    self.seed_zoho(key, n)
                    with self.assertNumQueries(ZOHO_LIST_QUERIES):
                        self.client.get(reverse(route, args=[self.org.id]))


class TallyLedgerListBudgetTests(_ListBudgetBase):
    """The chart of accounts, plain and with the opt-in usage column."""

    def seed_ledgers(self, n):
        Ledger.objects.filter(organization=self.org).exclude(
            id__in=[self.party.id, self.line.id, self.other_line.id],
        ).delete()
        for i in range(n):
            Ledger.objects.create(
                organization=self.org, name=f"LEDGER {i}", parent=self.parents,
            )

    def test_plain_list_does_not_grow_with_the_number_of_ledgers(self):
        counts = {}
        for n in SIZES:
            self.seed_ledgers(n)
            counts[n], _ = self.query_count("tally:ledger-list")
        self.assertEqual(counts[3], counts[12])
        self.assertEqual(counts[12], LEDGER_LIST_QUERIES)

    def test_plain_list_is_pinned(self):
        self.seed_ledgers(12)
        with self.assertNumQueries(LEDGER_LIST_QUERIES):
            self.client.get(reverse("tally:ledger-list", args=[self.org.id]))

    def test_usage_column_costs_one_query_per_relation_not_per_row(self):
        """``?with_usage=1`` deliberately walks every FK that points at a
        ledger — one grouped query each, which is how a ledger used as
        both party and line counts once. That cost is a per-relation one,
        so it must not move with the number of ledgers or of vouchers;
        the shape is pinned instead of a bare number."""
        counts = {}
        for n in SIZES:
            self.seed_ledgers(n)
            self.seed_tally("vendor", n)
            counts[n], _ = self.query_count(
                "tally:ledger-list", with_usage="1", with_defaults="1",
            )
        self.assertEqual(counts[3], counts[12])
        # Plain list, one query per discovered relation, plus the config,
        # its two parent-group sets, the party defaults and the two org
        # re-resolutions the opt-in branches make.
        self.assertEqual(
            counts[12], LEDGER_LIST_QUERIES + len(_voucher_relations()) + 6,
        )


class BankingTransactionListBudgetTests(_ListBudgetBase):
    """The banking transactions grid."""

    def seed_transactions(self, n):
        BankTransaction.objects.filter(organization=self.org).delete()
        BankStatement.objects.filter(organization=self.org).delete()
        statement = BankStatement.objects.create(
            organization=self.org, statement_name=f"HDFC {n}",
            bank_ledger=self.line, uploaded_by=self.user,
        )
        for i in range(n):
            BankTransaction.objects.create(
                organization=self.org, statement=statement,
                bank_ledger=self.line, row_index=i, description=f"NEFT {i}",
                withdrawal=Decimal("1000.00"), ledger=self.party,
                row_hash=f"hash-{n}-{i}",
            )

    def test_query_count_does_not_grow_with_the_number_of_rows(self):
        counts = {}
        for n in SIZES:
            self.seed_transactions(n)
            counts[n], response = self.query_count("banking:transactions-list")
            self.assertEqual(len(response.data["results"]), n)
        self.assertEqual(counts[3], counts[12])

    def test_query_count_is_pinned(self):
        for n in SIZES:
            with self.subTest(rows=n):
                self.seed_transactions(n)
                with self.assertNumQueries(BANKING_LIST_QUERIES):
                    self.client.get(
                        reverse("banking:transactions-list", args=[self.org.id]),
                    )


# Measured, not guessed. Before the prefetch these were 21 at three lines
# and 30 at twelve on every feed; a twelve-line journal voucher now costs 18
# instead of 30. The journal feeds pay one more than the invoice ones.
TALLY_DETAIL_QUERIES = {
    "vendor": 17,
    "sales": 17,
    "expense": 18,
    "payment": 18,
    "receipt": 18,
}

TALLY_DETAIL_ROUTES = {
    "vendor": "tally:vendor-bill-detail",
    "sales": "tally:sales-bill-detail",
    "expense": "tally:expense-bill-detail",
    "payment": "tally:payment-voucher-detail",
    "receipt": "tally:receipt-voucher-detail",
}


class TallyVoucherDetailBudgetTests(_ListBudgetBase):
    """The detail endpoints, scaled by the number of lines on one bill.

    The list budgets above scale by the number of bills; the detail page
    renders exactly one, so an N+1 there hides behind the lines instead.
    The detail serializer reads more per bill than the list one does —
    the analysed header, the party, every line with its ledger, and the
    ``suggestions`` block — so a per-line query is the shape to watch.

    Same rule as the lists: the two sizes must be **equal**. The pinned
    number only names a regression.
    """

    def seed_one_bill(self, key, lines):
        """One analysed voucher of type *key* carrying *lines* lines."""
        spec = MODULES[key]
        spec["bill"].objects.filter(organization=self.org).delete()
        field = "taxes" if spec["shape"] == "item" else "chart_of_accounts"
        bill = spec["bill"].objects.create(
            organization=self.org, status="Analysed",
            bill_munshi_name="20260101TB00001", uploaded_by=self.user,
        )
        header = spec["analysed"].objects.create(
            organization=self.org, selected_bill=bill,
            bill_no="INV-1", total=Decimal("1180.00"),
            igst=Decimal("180.00"),
            **{spec["party"]: self.party},
        )
        for i in range(lines):
            spec["product"].objects.create(
                organization=self.org, item_details=f"Line {i}",
                amount=Decimal("1000.00"),
                **{
                    spec["fk"]: header,
                    # Alternating ledgers so the lines disagree, which is
                    # the branch the party-default rule reads.
                    field: self.line if i % 2 else self.other_line,
                },
            )
        return bill

    def detail_query_count(self, key, route, lines):
        bill = self.seed_one_bill(key, lines)
        url = reverse(route, args=[self.org.id, bill.id])
        self.client.get(url)  # warm, for the reason in ``query_count``
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.data)
        return len(ctx.captured_queries)

    def test_query_count_does_not_grow_with_the_number_of_lines(self):
        for key, route in TALLY_DETAIL_ROUTES.items():
            with self.subTest(voucher=key):
                counts = {
                    n: self.detail_query_count(key, route, n) for n in SIZES
                }
                self.assertEqual(
                    counts[3], counts[12],
                    f"{key} detail costs {counts[3]} queries for 3 lines and "
                    f"{counts[12]} for 12 — one per line somewhere",
                )

    def test_query_count_is_pinned(self):
        for key, route in TALLY_DETAIL_ROUTES.items():
            for n in SIZES:
                with self.subTest(voucher=key, lines=n):
                    self.assertEqual(
                        self.detail_query_count(key, route, n),
                        TALLY_DETAIL_QUERIES[key],
                    )

    def test_body_is_byte_identical_without_the_prefetch(self):
        """The prefetch is performance only: same bytes on the wire.

        ``_header_queryset`` is reverted to the plain lookup it replaced
        and both responses compared, so this is a proof rather than an
        eyeballed diff.
        """
        def _plain(self_, obj):
            return self_.analyzed_bill_model.objects.filter(selected_bill=obj)

        for key, route in TALLY_DETAIL_ROUTES.items():
            with self.subTest(voucher=key):
                bill = self.seed_one_bill(key, 12)
                url = reverse(route, args=[self.org.id, bill.id])
                fast = self.client.get(url).content
                with mock.patch.object(
                    BaseBillDetailSerializer, "_header_queryset", _plain
                ):
                    plain = self.client.get(url).content
                self.assertEqual(fast, plain)
