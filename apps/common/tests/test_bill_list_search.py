"""The list page's search box covers the columns it shows.

Client report: "search option not working". The box was wired end to end
— debounced in React, forwarded as ``?search=``, read by every list view
through ``apply_bill_search`` — but it only looked at the document name,
the status, the uploader and any processing error. The two columns an
accountant actually searches by, **Vendor name** and **Invoice no.**,
live on the analysed header rather than the bill, so typing a supplier's
name or an invoice number returned nothing at all. From the user's seat
that is a dead search box.

The header relation is named differently in each module
(``analysed_headers`` on Tally, ``<type>zohobill`` on Zoho) and the party
is ``vendor`` or ``customer`` depending on the side of the ledger, so the
lookups are resolved from the model rather than enumerated — these tests
pin that resolution for all eleven list models, and drive the endpoints
for the five Tally vouchers plus Zoho purchase.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.common.bill_filters import apply_bill_search, header_search_lookups
from apps.module.tally.models import Ledger, ParentLedger
from apps.module.tally.views.bill_move import MODULES
from apps.module.zoho.models import (
    ExpenseBill, JournalBill, PaymentBill, ReceiptBill, SalesBill, VendorBill,
    VendorZohoBill, ZohoVendor,
)
from apps.organizations.models import OrgMembership, Organization

User = get_user_model()

# The list route behind each Tally voucher type in MODULES.
TALLY_LIST_ROUTES = {
    "vendor": "tally:vendor-bills-list",
    "sales": "tally:sales-bills-list",
    "expense": "tally:expense-bills-list",
    "payment": "tally:payment-vouchers-list",
    "receipt": "tally:receipt-vouchers-list",
}

ZOHO_BILL_MODELS = [
    VendorBill, SalesBill, ExpenseBill, PaymentBill, ReceiptBill, JournalBill,
]


class HeaderLookupResolutionTests(APITestCase):
    """Every list model resolves a party-name and an invoice-no lookup."""

    def test_every_tally_voucher_resolves_both_columns(self):
        for key, spec in MODULES.items():
            with self.subTest(voucher=key):
                lookups = header_search_lookups(spec["bill"])
                self.assertIn("analysed_headers__bill_no__icontains", lookups)
                self.assertIn(
                    f"analysed_headers__{spec['party']}__name__icontains",
                    lookups,
                    f"{key} does not search the party column it displays",
                )

    def test_every_zoho_voucher_resolves_both_columns(self):
        for model in ZOHO_BILL_MODELS:
            with self.subTest(model=model.__name__):
                lookups = header_search_lookups(model)
                self.assertTrue(
                    any(l.endswith("bill_no__icontains") for l in lookups),
                    f"{model.__name__} does not search the invoice number",
                )
                # Zoho contacts keep the name under ``companyName``.
                self.assertTrue(
                    any(l.endswith("companyName__icontains") for l in lookups),
                    f"{model.__name__} does not search the party column",
                )

    def test_resolved_lookups_are_valid_orm_paths(self):
        """A typo'd lookup only shows up when the query is compiled."""
        models = [spec["bill"] for spec in MODULES.values()] + ZOHO_BILL_MODELS
        for model in models:
            for lookup in header_search_lookups(model):
                with self.subTest(model=model.__name__, lookup=lookup):
                    # Forces SQL compilation without needing any rows.
                    str(model.objects.filter(**{lookup: "x"}).query)


class _ListSearchBase(APITestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="searcher@billmunshi.test", password="x-test-pass-123",
            first_name="Priya", last_name="Nair",
        )
        cls.org = Organization.objects.create(
            name="Search Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )

    def setUp(self):
        self.client.force_authenticate(user=self.user)

    def get(self, route, **params):
        response = self.client.get(reverse(route, args=[self.org.id]), params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def names(self, payload, field):
        return {row[field] for row in payload["results"]}


class TallyListSearchTests(_ListSearchBase):
    """The five Tally voucher lists, driven through their endpoints."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        parties = ParentLedger.objects.create(
            organization=cls.org, parent="Sundry Creditors",
        )
        cls.maple = Ledger.objects.create(
            organization=cls.org, name="MAPLE FURNISHERS", parent=parties,
        )
        cls.zenith = Ledger.objects.create(
            organization=cls.org, name="ZENITH SUPPLY CO", parent=parties,
        )

    def seed(self, key):
        """Two analysed vouchers of type *key*, with distinct parties."""
        spec = MODULES[key]
        for party, bill_no, doc in (
            (self.maple, "INV-901", "20260101TB00001"),
            (self.zenith, "INV-902", "20260101TB00002"),
        ):
            bill = spec["bill"].objects.create(
                organization=self.org, status="Analysed",
                bill_munshi_name=doc, uploaded_by=self.user,
            )
            spec["analysed"].objects.create(
                organization=self.org, selected_bill=bill,
                bill_no=bill_no, total=Decimal("1000.00"),
                **{spec["party"]: party},
            )

    def test_absent_search_returns_the_whole_list(self):
        """The default must not be narrowed by the new filtering."""
        for key, route in TALLY_LIST_ROUTES.items():
            with self.subTest(voucher=key):
                self.seed(key)
                self.assertEqual(self.get(route)["count"], 2)
                # An empty box is the same as no box at all.
                self.assertEqual(self.get(route, search="")["count"], 2)
                self.assertEqual(self.get(route, search="   ")["count"], 2)

    def test_party_name_finds_only_that_party(self):
        for key, route in TALLY_LIST_ROUTES.items():
            with self.subTest(voucher=key):
                self.seed(key)
                payload = self.get(route, search="maple")
                self.assertEqual(payload["count"], 1, payload["results"])
                self.assertEqual(
                    self.names(payload, "vendor_name"), {"MAPLE FURNISHERS"},
                )

    def test_partial_party_name_matches_case_insensitively(self):
        self.seed("vendor")
        payload = self.get(TALLY_LIST_ROUTES["vendor"], search="zEnItH sUp")
        self.assertEqual(payload["count"], 1)
        self.assertEqual(self.names(payload, "vendor_name"), {"ZENITH SUPPLY CO"})

    def test_invoice_number_finds_only_that_invoice(self):
        for key, route in TALLY_LIST_ROUTES.items():
            with self.subTest(voucher=key):
                self.seed(key)
                payload = self.get(route, search="INV-902")
                self.assertEqual(payload["count"], 1, payload["results"])
                self.assertEqual(self.names(payload, "invoice_no"), {"INV-902"})

    def test_document_name_status_and_uploader_still_match(self):
        route = TALLY_LIST_ROUTES["vendor"]
        self.seed("vendor")
        self.assertEqual(self.get(route, search="TB00002")["count"], 1)
        self.assertEqual(self.get(route, search="Analysed")["count"], 2)
        self.assertEqual(self.get(route, search="Priya")["count"], 2)
        self.assertEqual(self.get(route, search="searcher@")["count"], 2)

    def test_a_term_matching_nothing_returns_nothing(self):
        for key, route in TALLY_LIST_ROUTES.items():
            with self.subTest(voucher=key):
                self.seed(key)
                self.assertEqual(self.get(route, search="qqzzxx")["count"], 0)

    def test_a_row_matching_several_columns_appears_once(self):
        """A term hitting the party, the invoice and the document name at
        once must still yield one row per bill, not one per match."""
        spec = MODULES["vendor"]
        bill = spec["bill"].objects.create(
            organization=self.org, status="Analysed",
            bill_munshi_name="MAPLE-INV-904", uploaded_by=self.user,
        )
        spec["analysed"].objects.create(
            organization=self.org, selected_bill=bill,
            bill_no="MAPLE-904", vendor=self.maple, total=Decimal("1.00"),
        )

        payload = self.get(TALLY_LIST_ROUTES["vendor"], search="maple")
        ids = [row["id"] for row in payload["results"]]
        self.assertEqual(len(ids), len(set(ids)), ids)
        self.assertEqual(ids.count(str(bill.id)), 1)

    def test_search_composes_with_the_status_tab(self):
        spec = MODULES["vendor"]
        self.seed("vendor")
        draft = spec["bill"].objects.create(
            organization=self.org, status="Draft",
            bill_munshi_name="20260101TB00003", uploaded_by=self.user,
        )
        spec["analysed"].objects.create(
            organization=self.org, selected_bill=draft,
            bill_no="INV-903", vendor=self.maple, total=Decimal("1.00"),
        )
        route = TALLY_LIST_ROUTES["vendor"]
        self.assertEqual(self.get(route, search="maple")["count"], 2)
        self.assertEqual(
            self.get(route, search="maple", status="draft")["count"], 1,
        )


class ZohoListSearchTests(_ListSearchBase):
    """Zoho shares the component, the box and the filter."""

    def seed(self):
        for company, bill_no, doc in (
            ("MAPLE FURNISHERS", "INV-901", "ZB-0001"),
            ("ZENITH SUPPLY CO", "INV-902", "ZB-0002"),
        ):
            bill = VendorBill.objects.create(
                organization=self.org, billmunshiName=doc,
                status="Analysed", uploaded_by=self.user,
            )
            vendor = ZohoVendor.objects.create(
                organization=self.org, contactId=f"c-{bill_no}",
                companyName=company, gstNo="",
            )
            VendorZohoBill.objects.create(
                organization=self.org, selectBill=bill, vendor=vendor,
                bill_no=bill_no,
            )

    def test_absent_search_returns_the_whole_list(self):
        self.seed()
        self.assertEqual(self.get("zoho:vendor_bills_list")["count"], 2)
        self.assertEqual(
            self.get("zoho:vendor_bills_list", search="")["count"], 2,
        )

    def test_party_name_and_invoice_number_narrow_the_list(self):
        self.seed()
        route = "zoho:vendor_bills_list"
        self.assertEqual(self.get(route, search="zenith")["count"], 1)
        self.assertEqual(self.get(route, search="INV-901")["count"], 1)
        self.assertEqual(self.get(route, search="ZB-0002")["count"], 1)
        self.assertEqual(self.get(route, search="qqzzxx")["count"], 0)


class ApplyBillSearchUnitTests(APITestCase):
    """The filter itself, away from any endpoint."""

    @classmethod
    def setUpTestData(cls):
        user = User.objects.create_user(
            email="unit@billmunshi.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Unit Org", owner=user, created_by=user,
        )
        parties = ParentLedger.objects.create(
            organization=cls.org, parent="Sundry Creditors",
        )
        cls.party = Ledger.objects.create(
            organization=cls.org, name="MAPLE FURNISHERS", parent=parties,
        )
        spec = MODULES["vendor"]
        cls.bill = spec["bill"].objects.create(
            organization=cls.org, status="Analysed",
            bill_munshi_name="20260101TB00001",
        )
        spec["analysed"].objects.create(
            organization=cls.org, selected_bill=cls.bill,
            bill_no="INV-901", vendor=cls.party, total=Decimal("1.00"),
        )

    def queryset(self):
        return MODULES["vendor"]["bill"].objects.filter(organization=self.org)

    def test_blank_terms_return_the_queryset_untouched(self):
        for term in (None, "", "   ", "\t\n"):
            with self.subTest(term=repr(term)):
                self.assertEqual(
                    apply_bill_search(self.queryset(), term).count(), 1,
                )

    def test_a_bill_with_no_analysed_header_is_still_searchable_by_name(self):
        """The header join must be a LEFT JOIN, not an inner one."""
        bare = MODULES["vendor"]["bill"].objects.create(
            organization=self.org, status="Draft",
            bill_munshi_name="20260101TB00009",
        )
        found = apply_bill_search(self.queryset(), "TB00009")
        self.assertEqual([b.id for b in found], [bare.id])
