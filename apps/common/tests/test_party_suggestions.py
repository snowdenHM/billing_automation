"""What this organisation picks for this party, and what may be offered.

Correction N3. The reader proposes a ledger or a mode, the operator
corrects it, and until now the correction was thrown away — so the same
vendor's bill arrived wrong again next month and was fixed again by
hand.

A suggestion is only as good as its restraint, so the limits are what is
tested hardest:

* one pick is a datapoint, not a habit, and offers nothing;
* a tie is two habits, and offers nothing;
* a field already carrying a value is never argued with;
* one organisation's habits never reach another's bill, and one party's
  never reach another party's.

The last of those is the one with history: a permission class on this
project once compared nothing but the key, and let a request cross
tenants. Every read here filters on the organisation, and the test
proves it rather than trusting it.
"""

import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.common.models import PartyFieldChoice
from apps.common.services.suggestions import (
    LEARNABLE,
    MIN_SUPPORT,
    learnable_fields,
    remember_party_choices,
    suggest_party_choices,
)
from apps.module.tally.models import (
    Ledger,
    ParentLedger,
    TallyPaymentAnalyzedBill,
    TallyPaymentBill,
)
from apps.module.zoho.models import (
    PaymentBill,
    PaymentZohoBill,
    ZohoChartOfAccount,
    ZohoVendor,
)
from apps.module.zoho.serializers.payment_bills import (
    ZohoPaymentBillDetailSerializer,
)
from apps.organizations.models import Organization

User = get_user_model()


class PartySuggestionTests(TestCase):
    """Driven through the real models, because the field set is derived."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email=f"owner-{uuid.uuid4().hex[:6]}@suggest.test",
            password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Suggest Org", owner=cls.user, created_by=cls.user
        )
        cls.other_org = Organization.objects.create(
            name="Other Org", owner=cls.user, created_by=cls.user
        )

    #: ``None`` is a party in its own right in these tests (the voucher
    #: that has none yet), so the default cannot be spelled ``None``.
    DEFAULT = object()

    def setUp(self):
        self.parent = ParentLedger.objects.create(
            organization=self.org, parent="Sundry Creditors"
        )
        self.other_parent = ParentLedger.objects.create(
            organization=self.other_org, parent="Sundry Creditors"
        )
        self.vendor = self._ledger("Acme Supplies")
        self.vendor2 = self._ledger("Other Supplier")
        self.hdfc = self._ledger("HDFC Bank")
        self.icici = self._ledger("ICICI Bank")

    # -- fixtures -----------------------------------------------------
    def _ledger(self, name, organization=None):
        organization = organization or self.org
        return Ledger.objects.create(
            organization=organization,
            name=name,
            parent=(
                self.parent if organization == self.org else self.other_parent
            ),
        )

    def _voucher(self, *, vendor=DEFAULT, mode=None, organization=None):
        organization = organization or self.org
        bill = TallyPaymentBill.objects.create(
            organization=organization,
            uploaded_by=self.user,
            bill_munshi_name=f"BM-{uuid.uuid4().hex[:6]}",
        )
        return TallyPaymentAnalyzedBill.objects.create(
            organization=organization,
            selected_bill=bill,
            vendor=self.vendor if vendor is self.DEFAULT else vendor,
            payment_mode=mode,
        )

    def _learn(self, mode, times=1, vendor=DEFAULT, organization=None):
        """Verify ``times`` vouchers that all picked ``mode``."""
        for _ in range(times):
            voucher = self._voucher(
                vendor=vendor, mode=mode, organization=organization
            )
            remember_party_choices(
                voucher, module="tally", bill_type="payment"
            )

    def _suggest(self, voucher=None):
        return suggest_party_choices(
            voucher or self._voucher(mode=None),
            module="tally", bill_type="payment",
        )

    # -- the field set is derived, not listed -------------------------
    def test_the_field_set_comes_from_the_model(self):
        """A hand-written list per voucher type is how fields get dropped."""
        voucher = self._voucher()
        derived = learnable_fields(voucher)
        self.assertIn("payment_mode", derived)
        self.assertIn("voucher", derived)
        self.assertNotIn(
            "receipt_mode", derived,
            "a payment voucher has no receipt mode — the set was not "
            "intersected with the model's own fields",
        )
        self.assertTrue(set(derived) <= set(LEARNABLE))

    # -- restraint ----------------------------------------------------
    def test_one_pick_offers_nothing(self):
        self._learn(self.hdfc, times=1)
        self.assertEqual(
            self._suggest(), {},
            "a single pick was offered as a habit",
        )

    def test_a_field_with_a_default_is_not_learned(self):
        """It is never empty, so a suggestion could never be offered."""
        self.assertNotIn(
            "tds_debit_or_credit", LEARNABLE,
            "a field carrying a model default is learned but can never be "
            "offered, so the rows are written and never read",
        )
        self.assertNotIn("vendor_debit_or_credit", LEARNABLE)

    def test_two_picks_are_offered(self):
        self._learn(self.hdfc, times=MIN_SUPPORT)
        offered = self._suggest()
        self.assertIn("payment_mode", offered, offered)
        self.assertEqual(offered["payment_mode"]["value"], str(self.hdfc.pk))
        self.assertEqual(offered["payment_mode"]["label"], "HDFC Bank")
        self.assertEqual(offered["payment_mode"]["times"], MIN_SUPPORT)

    def test_a_tie_offers_nothing(self):
        self._learn(self.hdfc, times=2)
        self._learn(self.icici, times=2)
        self.assertEqual(
            self._suggest(), {},
            "two equally strong habits were resolved by guessing",
        )

    def test_the_clear_leader_wins(self):
        self._learn(self.hdfc, times=3)
        self._learn(self.icici, times=2)
        offered = self._suggest()
        self.assertEqual(offered["payment_mode"]["value"], str(self.hdfc.pk))

    def test_a_filled_field_is_never_argued_with(self):
        self._learn(self.hdfc, times=3)
        already = self._voucher(mode=self.icici)
        self.assertEqual(
            suggest_party_choices(already, module="tally", bill_type="payment"),
            {},
            "a suggestion was offered against a value already on the voucher",
        )

    # -- scope --------------------------------------------------------
    def test_one_party_does_not_teach_another(self):
        self._learn(self.hdfc, times=3, vendor=self.vendor)
        for_other = self._voucher(vendor=self.vendor2, mode=None)
        self.assertEqual(
            suggest_party_choices(for_other, module="tally", bill_type="payment"),
            {},
            "a habit learned from one supplier reached another's bill",
        )

    def test_one_organisation_does_not_teach_another(self):
        self._learn(self.hdfc, times=3)
        other_vendor = self._ledger("Acme Supplies", organization=self.other_org)
        for_other_org = self._voucher(
            vendor=other_vendor, mode=None, organization=self.other_org
        )
        self.assertEqual(
            suggest_party_choices(
                for_other_org, module="tally", bill_type="payment"
            ),
            {},
            "one client's habits reached another client's voucher",
        )

    def test_a_voucher_with_no_party_learns_and_offers_nothing(self):
        orphan = self._voucher(vendor=None, mode=self.hdfc)
        self.assertEqual(
            remember_party_choices(orphan, module="tally", bill_type="payment"), 0
        )
        self.assertEqual(
            suggest_party_choices(orphan, module="tally", bill_type="payment"), {}
        )

    # -- counting -----------------------------------------------------
    def test_picking_the_same_value_counts_rather_than_duplicates(self):
        self._learn(self.hdfc, times=4)
        rows = PartyFieldChoice.objects.filter(
            organization=self.org, field="payment_mode"
        )
        self.assertEqual(rows.count(), 1, "the same pick was stored four times")
        self.assertEqual(rows.first().times_chosen, 4)

    def test_a_write_failure_cannot_fail_a_verify(self):
        """The memory is an optimisation; a verify that went through stands."""
        class Broken:
            _meta = None

            def __getattr__(self, name):
                raise RuntimeError("boom")

        self.assertEqual(
            remember_party_choices(Broken(), module="tally", bill_type="payment"),
            0,
        )


class ZohoSuggestionReadTests(TestCase):
    """The Zoho half, which has its own models and its own field names.

    Capture and read are one service, but the voucher is a different
    model with different column names, so the read side is proved here
    rather than assumed from the Tally tests. Checked through the detail
    serializer because that is the only thing that sends suggestions to
    the page — deliberately not the sync payload builder.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email=f"zoho-{uuid.uuid4().hex[:6]}@suggest.test",
            password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Zoho Suggest Org", owner=cls.user, created_by=cls.user
        )

    def setUp(self):
        self.vendor = ZohoVendor.objects.create(
            organization=self.org, contactId="c-1", companyName="Acme Supplies"
        )
        self.account = ZohoChartOfAccount.objects.create(
            organization=self.org, accountId="a-1", accountName="HDFC Current"
        )

    def _voucher(self, *, account=None):
        bill = PaymentBill.objects.create(
            organization=self.org,
            uploaded_by=self.user,
            billmunshiName=f"BM-{uuid.uuid4().hex[:6]}",
        )
        analysed = PaymentZohoBill.objects.create(
            organization=self.org,
            selectBill=bill,
            vendor=self.vendor,
            paid_through_account=account,
        )
        bill.zoho_bill = analysed
        return bill, analysed

    def test_the_detail_serializer_offers_what_was_learned(self):
        taught, analysed = self._voucher(account=self.account)
        for _ in range(MIN_SUPPORT):
            remember_party_choices(analysed, module="zoho", bill_type="payment")

        fresh, _ = self._voucher(account=None)
        data = ZohoPaymentBillDetailSerializer(
            fresh, context={"organization": self.org}
        ).data
        offered = data.get("suggestions") or {}
        self.assertIn(
            "paid_through_account", offered,
            "the Zoho detail serializer sends no suggestions, so the page "
            "has nothing to offer however much was learned",
        )
        self.assertEqual(
            offered["paid_through_account"]["label"], "HDFC Current"
        )

    def test_it_offers_nothing_once_the_field_is_set(self):
        _, analysed = self._voucher(account=self.account)
        for _ in range(MIN_SUPPORT):
            remember_party_choices(analysed, module="zoho", bill_type="payment")

        filled, _ = self._voucher(account=self.account)
        data = ZohoPaymentBillDetailSerializer(
            filled, context={"organization": self.org}
        ).data
        self.assertEqual(data.get("suggestions"), {})

    def test_a_tally_habit_does_not_cross_into_zoho(self):
        """The two modules are different vouchers with different ledgers."""
        _, analysed = self._voucher(account=self.account)
        for _ in range(MIN_SUPPORT):
            remember_party_choices(analysed, module="zoho", bill_type="payment")

        rows = PartyFieldChoice.objects.filter(module="tally")
        self.assertFalse(
            rows.exists(),
            "a Zoho verify wrote a Tally memory, so one module's ledgers "
            "would be offered on the other's voucher",
        )
