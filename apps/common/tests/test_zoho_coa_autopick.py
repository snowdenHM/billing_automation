"""Choosing a chart-of-accounts head for a line nobody has picked one for.

Reported from production on 2026-12-23. A Zoho vendor bill refused to
sync: "Involved account types are not applicable". Once the error was
made to name what it sent, the account on the line was **Accounts
Payable** - which Zoho posts the bill's own credit side to and will not
accept on a line.

The operator never chose it. `find_appropriate_zoho_coa_ledger` ended
with `all_coa.first()`: no keyword match, no usage history and no head
named expense or general, and it assigned whatever Zoho happened to
return first. In a default Zoho chart that is Accounts Payable.

A guess that produces a voucher nobody can post is worse than no guess.
These tests hold the line at: never a control account, and no last-resort
pick at all.
"""

from django.test import TestCase

from apps.module.zoho.models import (
    VendorZohoBill, VendorZohoProduct, ZohoChartOfAccount,
)
from apps.module.zoho.views.helpers import find_appropriate_zoho_coa_ledger
from apps.organizations.models import Organization
from apps.users.models import User


class CoaAutoPickTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="coapick@example.com", password="x",
            first_name="C", last_name="P",
        )
        cls.org = Organization.objects.create(
            name="Pick Co", created_by=cls.user, owner=cls.user,
        )

    def _account(self, name, account_type="", account_id=None):
        return ZohoChartOfAccount.objects.create(
            organization=self.org,
            accountId=account_id or name.lower().replace(" ", "-"),
            accountName=name,
            accountType=account_type,
        )

    # --- the reported failure -------------------------------------------

    def test_the_control_account_is_never_assigned_on_its_own(self):
        """The exact production case: Accounts Payable first in the table,
        nothing else matching, and it used to be chosen."""
        self._account("Accounts Payable", "accounts_payable")
        self._account("Trade Receivables", "accounts_receivable")

        picked = find_appropriate_zoho_coa_ledger(
            self.org, "Housekeeping equipment", "vendor",
        )
        self.assertIsNone(picked)

    def test_nothing_is_picked_when_nothing_matches(self):
        """An empty field is ringed in the picker and gets filled in. A
        wrong head posts silently to the wrong place."""
        self._account("Share Capital", "equity")
        self._account("Loan from Director", "long_term_liability")

        self.assertIsNone(
            find_appropriate_zoho_coa_ledger(self.org, "zxcvbnm", "vendor"),
        )

    def test_a_bank_head_is_not_put_on_a_bill_line(self):
        self._account("HDFC Current Account", "bank")
        self._account("Petty Cash", "cash")

        self.assertIsNone(
            find_appropriate_zoho_coa_ledger(self.org, "something", "vendor"),
        )

    # --- what must keep working ------------------------------------------

    def test_a_keyword_still_finds_the_right_head(self):
        self._account("Accounts Payable", "accounts_payable")
        rent = self._account("Rent Paid", "expense")

        self.assertEqual(
            find_appropriate_zoho_coa_ledger(self.org, "Office rent for June", "vendor"),
            rent,
        )

    def test_the_generic_expense_head_is_still_used(self):
        self._account("Accounts Payable", "accounts_payable")
        general = self._account("General Expenses", "expense")

        self.assertEqual(
            find_appropriate_zoho_coa_ledger(self.org, "unmatched wording", "vendor"),
            general,
        )

    def test_a_head_synced_before_types_were_stored_is_still_usable(self):
        """Every existing row carries a blank type until the chart is
        re-synced; the guard must not empty the whole list meanwhile."""
        old_row = self._account("Printing And Stationery")

        self.assertEqual(
            find_appropriate_zoho_coa_ledger(self.org, "printing charges", "vendor"),
            old_row,
        )

    # --- the journal-only keywords ---------------------------------------

    def test_a_purchase_line_is_not_matched_on_payable(self):
        """"payable" used to be in the shared keyword list, so a line
        worded "payable to Acme" picked the creditors control account."""
        self._account("Accounts Payable", "accounts_payable")
        self._account("General Expenses", "expense")

        picked = find_appropriate_zoho_coa_ledger(
            self.org, "Amount payable to Acme", "vendor",
        )
        self.assertNotEqual(getattr(picked, "accountName", None), "Accounts Payable")

    def test_a_control_account_loses_even_when_a_keyword_names_it(self):
        """Isolates the type exclusion from the removal of the blind
        last-resort pick. A journal legitimately matches "payable", so the
        keyword path runs; only the exclusion can stop the control account
        winning it."""
        # Both names contain the keyword, so the keyword path matches
        # either; the control account is created first, so without the
        # exclusion it is the one returned.
        self._account("Accounts Payable", "accounts_payable")
        clearing = self._account("Payable Clearing", "other_current_liability")

        self.assertEqual(
            find_appropriate_zoho_coa_ledger(self.org, "payable to Acme", "journal"),
            clearing,
        )

    def test_an_income_head_is_not_matched_on_a_purchase_line(self):
        """Isolates the journal-only keyword split. Neither head is a type
        the exclusion touches, so only the split can keep "sales" from
        putting an income head on a purchase line."""
        self._account("Sales", "income")
        general = self._account("General Expenses", "expense")

        self.assertEqual(
            find_appropriate_zoho_coa_ledger(
                self.org, "sales promotion material", "vendor",
            ),
            general,
        )

    def test_a_journal_may_still_reach_those_heads_by_keyword(self):
        """A journal genuinely posts to receivables and income."""
        receivable = self._account("Trade Receivable", "other_current_asset")

        self.assertEqual(
            find_appropriate_zoho_coa_ledger(self.org, "receivable from Acme", "journal"),
            receivable,
        )

    # --- the usage fallback ----------------------------------------------

    def test_a_control_account_already_on_old_lines_does_not_become_the_habit(self):
        """Bills posted before this fix carry the bad head. Left alone, the
        "most commonly used" rule would keep choosing it for ever."""
        payable = self._account("Accounts Payable", "accounts_payable")
        bill = VendorZohoBill.objects.create(organization=self.org)
        for _ in range(3):
            VendorZohoProduct.objects.create(
                organization=self.org, zohoBill=bill,
                chart_of_accounts=payable,
            )

        picked = find_appropriate_zoho_coa_ledger(
            self.org, "no keyword here", "vendor",
        )
        self.assertIsNone(picked)


class PartyDefaultGuardTests(TestCase):
    """A control account that has already been learned for a party.

    The operator never chose it - they accepted what the bill screen had
    pre-filled, and verifying taught it. Without this guard the same
    unusable head comes back on every later bill for that vendor.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="partyguard@example.com", password="x",
            first_name="P", last_name="G",
        )
        cls.org = Organization.objects.create(
            name="Guard Co", created_by=cls.user, owner=cls.user,
        )

    def _default(self, account_type):
        from apps.module.zoho.models import ZohoPartyAccountDefault, ZohoVendor

        vendor = ZohoVendor.objects.create(
            organization=self.org, contactId="v1", companyName="Acme",
        )
        account = ZohoChartOfAccount.objects.create(
            organization=self.org, accountId="a1",
            accountName="Accounts Payable", accountType=account_type,
        )
        ZohoPartyAccountDefault.objects.create(
            organization=self.org, vendor=vendor, account=account,
        )
        return vendor, account

    def test_a_learned_control_account_is_not_offered_again(self):
        from apps.common.services.party_defaults import recall_zoho_party_account

        vendor, _ = self._default("accounts_payable")
        self.assertIsNone(
            recall_zoho_party_account(organization=self.org, party=vendor),
        )

    def test_an_ordinary_learned_account_is_still_offered(self):
        from apps.common.services.party_defaults import recall_zoho_party_account

        vendor, account = self._default("expense")
        recalled = recall_zoho_party_account(organization=self.org, party=vendor)
        self.assertIsNotNone(recalled)
        self.assertEqual(recalled.ledger_id, account.id)
