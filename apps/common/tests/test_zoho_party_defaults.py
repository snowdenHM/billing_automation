"""Party-level default line accounts on the Zoho Books vouchers.

The Tally rules, held on the Zoho side: learn at verify, learn only from
a document whose lines agree on one account, never overwrite a hand-set
row, and pre-fill the next document from what was learned.

Three things differ from Tally and are the reason this file exists
rather than more cases in ``test_party_defaults_vouchers.py``:

* **The party is two models.** A vendor bill, expense and journal key
  off ``ZohoVendor``; a sales invoice off ``ZohoCustomer``. One default
  row carries both columns and exactly one of them is set.

* **There is no item half.** ``item_name`` on a Zoho line is free text,
  not a foreign key, so there is no stock item to remember — only the
  account.

* **The write is user-only.** The GET side is read by the connector;
  the PUT must not be, because a leaked connector key would otherwise be
  able to change how every future bill is coded.

Every test drives the real view-layer entry points — the analysis
builders and the verify-time line update functions — not the service.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_api_key.models import APIKey

from apps.module.zoho.models import (
    ExpenseBill, ExpenseZohoBill, ExpenseZohoProduct,
    JournalBill, JournalZohoBill, JournalZohoProduct,
    SalesBill, SalesZohoBill, SalesZohoProduct,
    VendorBill, VendorZohoBill, VendorZohoProduct,
    ZohoChartOfAccount, ZohoCustomer, ZohoPartyAccountDefault, ZohoVendor,
)
from apps.module.zoho.views.expense_bills import (
    _update_expense_products, create_expense_zoho_objects_from_analysis,
)
from apps.module.zoho.views.journal_bills import (
    _update_journal_products, create_journal_zoho_objects_from_analysis,
)
from apps.module.zoho.views.sales_bills import (
    _update_sales_products, create_sales_zoho_objects_from_analysis,
)
from apps.module.zoho.views.vendor_bills import (
    create_vendor_zoho_objects_from_analysis,
)
from apps.organizations.models import (
    Organization, OrganizationAPIKey, OrgMembership,
)

User = get_user_model()


def _analysis(party_name, *, description="Rent for April", gst=""):
    """An extraction payload the analysis builders accept.

    ``Rent for April`` is deliberate: the keyword heuristic matches it
    to the ``Rent`` account, so a test that asserts a line landed on
    ``Office Expenses`` is asserting the party default *beat* the
    heuristic rather than merely filling a blank.
    """
    return {
        "invoiceNumber": "INV-9",
        "dateIssued": "2025-04-01",
        "dueDate": "2025-04-30",
        "from": {"name": party_name, "gst_number": gst},
        "to": {"name": party_name, "gst_number": gst},
        "items": [{"description": description, "quantity": 1, "price": 100}],
        "total": 100,
        "igst": 0,
        "cgst": 0,
        "sgst": 0,
    }


class _ZohoDefaultsBase(TestCase):
    """One organisation, one vendor, one customer, two accounts."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email=f"{cls.__name__.lower()}@zoho.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name=f"{cls.__name__} Org", owner=cls.user, created_by=cls.user,
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.user, role=OrgMembership.ADMIN,
        )
        cls.vendor = ZohoVendor.objects.create(
            organization=cls.org, contactId="v-1",
            companyName="AIRTEL BROADBAND", gstNo="",
        )
        cls.customer = ZohoCustomer.objects.create(
            organization=cls.org, contactId="c-1",
            companyName="BLUE DART RETAIL", gstNo="",
        )
        cls.rent = ZohoChartOfAccount.objects.create(
            organization=cls.org, accountId="a-1", accountName="Rent",
        )
        cls.office = ZohoChartOfAccount.objects.create(
            organization=cls.org, accountId="a-2", accountName="Office Expenses",
        )

    def _row(self, **party):
        return ZohoPartyAccountDefault.objects.filter(
            organization=self.org, **party,
        ).select_related("account").first()

    def vendor_default(self):
        return self._row(vendor=self.vendor)

    def customer_default(self):
        return self._row(customer=self.customer)


# ---------------------------------------------------------------------------
# Vendor bills
# ---------------------------------------------------------------------------

class VendorBillPartyDefaultTests(_ZohoDefaultsBase, APITestCase):
    """Verify is a view, not a helper, so this one goes over HTTP."""

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(user=self.user)

    def _bill(self, name="zoho-vendor-1"):
        return VendorBill.objects.create(
            organization=self.org, billmunshiName=name, status="Analysed",
        )

    def _analyzed(self, accounts, *, vendor=True):
        bill = self._bill(f"zoho-vendor-{id(accounts)}")
        analyzed = VendorZohoBill.objects.create(
            organization=self.org, selectBill=bill,
            vendor=self.vendor if vendor else None,
            bill_no="INV-1", bill_date="2025-04-01",
        )
        for account in accounts:
            VendorZohoProduct.objects.create(
                organization=self.org, zohoBill=analyzed,
                item_name="line", item_details="line",
                chart_of_accounts=account, amount="100",
            )
        return bill, analyzed

    def _verify(self, bill, analyzed):
        """Drive the real verify view over its real route."""
        payload = {
            "bill_id": str(bill.id),
            "zoho_bill": {
                "vendor": str(analyzed.vendor_id) if analyzed.vendor_id else None,
                "bill_no": analyzed.bill_no,
                "bill_date": "2025-04-01",
                "products": [
                    {
                        "id": str(p.id),
                        "item_name": p.item_name,
                        "item_details": p.item_details,
                        "chart_of_accounts": str(p.chart_of_accounts_id),
                        "amount": p.amount,
                    }
                    for p in analyzed.products.all()
                ],
            },
        }
        return self.client.post(
            reverse("zoho:vendor_bill_verify", args=[self.org.id, bill.id]),
            payload, format="json",
        )

    def test_an_unambiguous_bill_teaches_the_account(self):
        self._verify(*self._analyzed([self.rent, self.rent]))
        row = self.vendor_default()
        self.assertIsNotNone(row, "verifying an unambiguous vendor bill taught nothing")
        self.assertEqual(row.account, self.rent)
        self.assertEqual(row.source, ZohoPartyAccountDefault.Source.LEARNED)

    def test_a_mixed_bill_teaches_nothing(self):
        self._verify(*self._analyzed([self.rent, self.office]))
        self.assertIsNone(
            self.vendor_default(), "a bill whose lines disagree taught an account",
        )

    def test_the_default_auto_fills_a_re_analysed_bill(self):
        ZohoPartyAccountDefault.objects.create(
            organization=self.org, vendor=self.vendor, account=self.office,
        )
        analyzed = create_vendor_zoho_objects_from_analysis(
            self._bill("zoho-vendor-next"),
            _analysis(self.vendor.companyName), self.org,
        )
        self.assertIsNotNone(analyzed, "analysis produced no bill")
        self.assertEqual(
            {p.chart_of_accounts for p in analyzed.products.all()},
            {self.office},
            "the party default did not pre-fill the analysed lines",
        )

    def test_a_party_less_bill_neither_fills_nor_overwrites(self):
        ZohoPartyAccountDefault.objects.create(
            organization=self.org, vendor=self.vendor, account=self.office,
        )
        analyzed = create_vendor_zoho_objects_from_analysis(
            self._bill("zoho-vendor-nobody"),
            _analysis("Nobody We Know"), self.org,
        )
        self.assertIsNone(analyzed.vendor, "an unknown supplier matched a vendor")
        self.assertEqual(
            {p.chart_of_accounts for p in analyzed.products.all()},
            {self.rent},
            "a bill with no party took another party's default",
        )

        self._verify(*self._analyzed([self.rent, self.rent], vendor=False))
        row = self.vendor_default()
        self.assertEqual(
            row.account, self.office,
            "verifying a party-less bill overwrote a party's default",
        )


# ---------------------------------------------------------------------------
# Expense, journal and sales
# ---------------------------------------------------------------------------

class _LineUpdateDefaultsMixin:
    """The three voucher types whose verify is a module-level function.

    Subclasses supply the models, the line-update function and the
    analysis builder; the four guarantees are identical for all of them.
    """

    upload_model = None
    bill_model = None
    product_model = None
    party_field = "vendor"
    update_fn = None
    analysis_fn = None

    def _upload(self, name):
        return self.upload_model.objects.create(
            organization=self.org, billmunshiName=name, status="Analysed",
        )

    def _party(self):
        return self.vendor if self.party_field == "vendor" else self.customer

    def _current_default(self):
        return (
            self.vendor_default() if self.party_field == "vendor"
            else self.customer_default()
        )

    def _analyzed(self, accounts, *, with_party=True):
        analyzed = self.bill_model.objects.create(
            organization=self.org, selectBill=self._upload(f"zp-{id(accounts)}"),
            bill_no="INV-1",
            **{self.party_field: self._party() if with_party else None},
        )
        for account in accounts:
            self.product_model.objects.create(
                organization=self.org, zohoBill=analyzed,
                item_details="line", chart_of_accounts=account, amount="100",
            )
        return analyzed

    def _verify(self, analyzed):
        products = [
            {
                "id": str(p.id),
                "item_details": p.item_details,
                "chart_of_accounts": str(p.chart_of_accounts_id),
                "amount": p.amount,
            }
            for p in analyzed.products.all()
        ]
        type(self).update_fn(analyzed, products, self.org)

    def _analyse(self, name, party_name):
        return type(self).analysis_fn(
            self._upload(name), _analysis(party_name), self.org,
        )

    def test_an_unambiguous_voucher_teaches_the_account(self):
        self._verify(self._analyzed([self.rent, self.rent]))
        row = self._current_default()
        self.assertIsNotNone(row, "verifying an unambiguous voucher taught nothing")
        self.assertEqual(row.account, self.rent)

    def test_a_mixed_voucher_teaches_nothing(self):
        self._verify(self._analyzed([self.rent, self.office]))
        self.assertIsNone(
            self._current_default(),
            "a voucher whose lines disagree taught an account",
        )

    def test_the_default_auto_fills_a_re_analysed_voucher(self):
        ZohoPartyAccountDefault.objects.create(
            organization=self.org, account=self.office,
            **{self.party_field: self._party()},
        )
        analyzed = self._analyse("zp-next", self._party().companyName)
        self.assertIsNotNone(analyzed, "analysis produced no voucher")
        self.assertEqual(
            {p.chart_of_accounts for p in analyzed.products.all()},
            {self.office},
            "the party default did not pre-fill the analysed lines",
        )

    def test_a_party_less_voucher_neither_fills_nor_overwrites(self):
        ZohoPartyAccountDefault.objects.create(
            organization=self.org, account=self.office,
            **{self.party_field: self._party()},
        )
        analyzed = self._analyse("zp-nobody", "Nobody We Know")
        self.assertIsNone(
            getattr(analyzed, self.party_field), "an unknown name matched a contact",
        )
        self.assertEqual(
            {p.chart_of_accounts for p in analyzed.products.all()},
            {self.rent},
            "a voucher with no party took another party's default",
        )

        self._verify(self._analyzed([self.rent, self.rent], with_party=False))
        self.assertEqual(
            self._current_default().account, self.office,
            "verifying a party-less voucher overwrote a party's default",
        )


class ExpensePartyDefaultTests(_LineUpdateDefaultsMixin, _ZohoDefaultsBase):
    upload_model = ExpenseBill
    bill_model = ExpenseZohoBill
    product_model = ExpenseZohoProduct
    update_fn = staticmethod(_update_expense_products)
    analysis_fn = staticmethod(create_expense_zoho_objects_from_analysis)


class JournalPartyDefaultTests(_LineUpdateDefaultsMixin, _ZohoDefaultsBase):
    upload_model = JournalBill
    bill_model = JournalZohoBill
    product_model = JournalZohoProduct
    update_fn = staticmethod(_update_journal_products)
    analysis_fn = staticmethod(create_journal_zoho_objects_from_analysis)


class SalesPartyDefaultTests(_LineUpdateDefaultsMixin, _ZohoDefaultsBase):
    """The one customer-side voucher: the party is read from ``to``."""

    upload_model = SalesBill
    bill_model = SalesZohoBill
    product_model = SalesZohoProduct
    party_field = "customer"
    update_fn = staticmethod(_update_sales_products)
    analysis_fn = staticmethod(create_sales_zoho_objects_from_analysis)


# ---------------------------------------------------------------------------
# Who may write a default
# ---------------------------------------------------------------------------

class SetDefaultEndpointTests(_ZohoDefaultsBase, APITestCase):
    """The PUT the contacts screen calls, and who is allowed to call it."""

    def setUp(self):
        super().setUp()
        api_obj, self.api_key = APIKey.objects.create_key(name="connector")
        OrganizationAPIKey.objects.create(
            api_key=api_obj, organization=self.org,
            name="connector", created_by=self.user,
        )

    def vendor_url(self):
        return reverse("zoho:vendor_default", args=[self.org.id, self.vendor.id])

    def customer_url(self):
        return reverse("zoho:customer_default", args=[self.org.id, self.customer.id])

    def test_a_user_sets_a_vendor_default(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.put(
            self.vendor_url(), {"account_id": str(self.office.id)}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content[:200])
        self.assertEqual(response.data, {
            "default_account_id": str(self.office.id),
            "default_account_name": "Office Expenses",
            "default_source": "manual",
        })
        self.assertEqual(self.vendor_default().account, self.office)

    def test_a_user_sets_a_customer_default(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.put(
            self.customer_url(), {"account_id": str(self.rent.id)}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content[:200])
        self.assertEqual(response.data["default_source"], "manual")
        self.assertEqual(self.customer_default().account, self.rent)

    def test_a_null_account_deletes_the_row(self):
        ZohoPartyAccountDefault.objects.create(
            organization=self.org, vendor=self.vendor, account=self.office,
        )
        self.client.force_authenticate(user=self.user)
        response = self.client.put(
            self.vendor_url(), {"account_id": None}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["default_account_id"])
        self.assertIsNone(self.vendor_default())

    def test_a_hand_set_default_is_not_overwritten_by_learning(self):
        self.client.force_authenticate(user=self.user)
        self.client.put(
            self.vendor_url(), {"account_id": str(self.office.id)}, format="json",
        )
        analyzed = ExpenseZohoBill.objects.create(
            organization=self.org, vendor=self.vendor,
            selectBill=ExpenseBill.objects.create(
                organization=self.org, billmunshiName="zp-manual", status="Analysed",
            ),
        )
        ExpenseZohoProduct.objects.create(
            organization=self.org, zohoBill=analyzed,
            item_details="line", chart_of_accounts=self.rent, amount="100",
        )
        _update_expense_products(
            analyzed,
            [{
                "id": str(p.id), "item_details": p.item_details,
                "chart_of_accounts": str(p.chart_of_accounts_id), "amount": p.amount,
            } for p in analyzed.products.all()],
            self.org,
        )
        row = self.vendor_default()
        self.assertEqual(row.account, self.office, "learning overwrote a hand-set default")
        self.assertEqual(row.source, "manual")

    # -- the connector key must not reach it ---------------------------
    def test_the_connector_api_key_cannot_write_a_default(self):
        """A leaked key must not be able to recode every future bill."""
        self.client.credentials(HTTP_AUTHORIZATION=f"Api-Key {self.api_key}")
        for url in (self.vendor_url(), self.customer_url()):
            response = self.client.put(
                url, {"account_id": str(self.office.id)}, format="json",
            )
            self.assertIn(
                response.status_code,
                (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
                f"an org API key wrote a party default ({response.status_code})",
            )
        self.assertIsNone(self.vendor_default())
        self.assertIsNone(self.customer_default())


class ContactListDefaultsTests(_ZohoDefaultsBase, APITestCase):
    """``?with_defaults=1`` adds three keys; without it nothing changes."""

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(user=self.user)
        ZohoPartyAccountDefault.objects.create(
            organization=self.org, vendor=self.vendor, account=self.office,
            source=ZohoPartyAccountDefault.Source.MANUAL,
        )

    def _results(self, name, args, **params):
        response = self.client.get(reverse(name, args=args), params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content[:200])
        return response.data["results"]

    def test_the_flag_adds_the_three_keys(self):
        row = self._results(
            "zoho:vendors_list", [self.org.id], with_defaults="1",
        )[0]
        self.assertEqual(row["default_account_id"], str(self.office.id))
        self.assertEqual(row["default_account_name"], "Office Expenses")
        self.assertEqual(row["default_source"], "manual")

    def test_without_the_flag_the_row_is_unchanged(self):
        row = self._results("zoho:vendors_list", [self.org.id])[0]
        for key in ("default_account_id", "default_account_name", "default_source"):
            self.assertNotIn(
                key, row, "the connector's view of a vendor row changed",
            )

    def test_a_customer_with_no_default_reads_as_null(self):
        row = self._results(
            "zoho:customers_list", [self.org.id], with_defaults="1",
        )[0]
        self.assertIsNone(row["default_account_id"])
        self.assertIsNone(row["default_source"])
