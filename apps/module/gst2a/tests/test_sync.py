"""Save, Sync and To Draft on the GST Transactions grid."""

from unittest.mock import patch

from django.urls import reverse

from apps.common.models import BillActivity
from apps.common.services import approval as approval_service
from apps.module.tally.models import (
    Ledger, ParentLedger, TallyExpenseBill, TallyPaymentBill, TallyVendorBill,
)
from apps.organizations.models import OrgMembership
from apps.users.models import User

from ..models import Gst2ARow
from .fixtures import row, total_row
from .test_import import SECOND
from .test_voucher_types import VoucherTypeTestBase


class SyncTestBase(VoucherTypeTestBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        bank = ParentLedger.objects.create(organization=cls.org, parent="Bank Accounts")
        cls.bank_ledger = Ledger.objects.create(
            organization=cls.org, name="HDFC Bank", parent=bank,
        )

    def act(self, action, *rows):
        return self.client.post(
            reverse(f"gst2a:rows-{action}", args=[self.org.id]),
            {"row_ids": [str(r.id) for r in rows]}, format="json",
        )

    def listing(self):
        return self.client.get(reverse("gst2a:rows-list", args=[self.org.id])).data


class SyncTests(SyncTestBase):
    def test_one_rate_line_queues_the_whole_invoice_as_one_voucher(self):
        self.two_rate_invoice()
        response = self.act("sync", self.rows()[0])

        self.assertEqual(response.data, {"queued": 1, "blocked": []})
        bill = TallyExpenseBill.objects.get(organization=self.org)
        self.assertEqual((bill.status, bill.tally_synced), ("Synced", False))
        self.assertEqual({r.expense_bill_id for r in self.rows()}, {bill.id})
        self.assertEqual({r["sync_state"] for r in self.listing()}, {"Queued"})
        actions = BillActivity.objects.filter(bill_id=bill.id).values_list("action", flat=True)
        self.assertIn("verified", actions)
        self.assertIn("sync_requested", actions)

    def test_syncing_twice_does_not_make_a_second_voucher(self):
        self.two_rate_invoice()
        self.act("sync", *self.rows())
        self.assertEqual(self.act("sync", *self.rows()).data["queued"], 1)
        self.assertEqual(TallyExpenseBill.objects.filter(organization=self.org).count(), 1)

    def test_a_purchase_goes_to_the_purchase_feed(self):
        self.two_rate_invoice()
        self.patch(self.rows()[0], voucher_type="Purchase")
        for stored in self.rows():
            self.patch(stored, expense_ledger=str(self.purchase_ledger.id))
        self.assertEqual(self.act("sync", *self.rows()).data["queued"], 1)
        self.assertEqual(TallyVendorBill.objects.get(organization=self.org).status, "Synced")

    def test_a_payment_needs_its_bank_ledger_and_carries_it(self):
        self.two_rate_invoice()
        self.patch(self.rows()[0], voucher_type="Payment")
        blocked = self.act("sync", *self.rows()).data
        self.assertEqual(blocked["queued"], 0)
        self.assertEqual(blocked["blocked"][0]["reason"], "Pick the bank ledger.")
        self.assertFalse(TallyPaymentBill.objects.filter(organization=self.org).exists())

        data = self.patch(self.rows()[0], payment_ledger=str(self.bank_ledger.id))
        self.assertEqual(data["payment_ledger_name"], "HDFC Bank")
        self.assertEqual({r.payment_ledger for r in self.rows()}, {self.bank_ledger})
        self.assertEqual(self.act("sync", *self.rows()).data["queued"], 1)
        bill = TallyPaymentBill.objects.get(organization=self.org)
        self.assertEqual(bill.analysed_headers.get().payment_mode, self.bank_ledger)

    def test_an_incomplete_invoice_does_not_stop_the_others(self):
        ready, blank = row(**self._ledgers()), row(**SECOND)
        self._import([ready, total_row(ready), blank, total_row(blank)])
        response = self.act("sync", *self.rows())
        self.assertEqual(response.data["queued"], 1)
        self.assertEqual(
            [b["invoice_number"] for b in response.data["blocked"]], [SECOND["invoice_number"]],
        )

    def test_a_journal_that_does_not_balance_is_kept_but_not_sent(self):
        """Cess has no place on a journal, so it would leave a gap."""
        odd = row(cess=500, invoice_value=64309, **self._ledgers())
        self._import([odd])
        response = self.act("sync", *self.rows())
        self.assertEqual(response.data["queued"], 0)
        self.assertIn("unbalanced", response.data["blocked"][0]["reason"])
        self.assertIn("500.50", response.data["blocked"][0]["reason"])
        self.assertEqual(self.listing()[0]["sync_state"], "Analysed")

    def test_an_analysed_voucher_is_queued_as_it_stands(self):
        import_obj = self.two_rate_invoice()
        self.create(import_obj)
        bill = TallyExpenseBill.objects.get(organization=self.org)
        self.assertEqual(self.act("sync", *self.rows()).data["queued"], 1)
        self.assertEqual(TallyExpenseBill.objects.get(organization=self.org).id, bill.id)

    def test_a_confirmed_voucher_is_left_alone(self):
        self.two_rate_invoice()
        self.act("sync", *self.rows())
        TallyExpenseBill.objects.filter(organization=self.org).update(tally_synced=True)
        self.assertEqual({r["sync_state"] for r in self.listing()}, {"Synced"})
        for action in ("sync", "unqueue"):
            response = self.act(action, *self.rows())
            self.assertEqual(len(response.data["blocked"]), 1, action)
        self.assertTrue(TallyExpenseBill.objects.get(organization=self.org).tally_synced)

    def test_approval_is_not_bypassed(self):
        self.two_rate_invoice()
        self.org.require_bill_approval = True
        self.org.save()
        response = self.act("sync", *self.rows())
        self.assertEqual(response.data["queued"], 0)
        self.assertIn("approval", response.data["blocked"][0]["reason"])
        bill = TallyExpenseBill.objects.get(organization=self.org)
        self.assertEqual(bill.status, "Verified")

        approver = User.objects.create_user(email="ap@gst2a.test", password="x")
        approval_service.submit(bill, actor=self.user)
        approval_service.decide(bill, approved=True, actor=approver)
        self.assertEqual(self.act("sync", *self.rows()).data["queued"], 1)

    def test_one_failure_does_not_undo_the_rest(self):
        ready = row(**self._ledgers())
        second = row(**{**SECOND, **self._ledgers()})
        self._import([ready, total_row(ready), second, total_row(second)])
        from .. import sync
        real = sync._queue

        def flaky(rows, organization, user):
            if rows[0].invoice_number == SECOND["invoice_number"]:
                raise RuntimeError("boom")
            return real(rows, organization, user)

        with patch.object(sync, "_queue", flaky):
            response = self.act("sync", *self.rows())
        self.assertEqual((response.data["queued"], len(response.data["blocked"])), (1, 1))

    def test_an_accountant_cannot_sync(self):
        self.two_rate_invoice()
        user = User.objects.create_user(email="acc@gst2a.test", password="x")
        OrgMembership.objects.create(
            organization=self.org, user=user, role=OrgMembership.ACCOUNTANT,
        )
        self.client.force_authenticate(user)
        self.assertEqual(self.act("sync", *self.rows()).status_code, 403)
        self.assertEqual(self.act("unqueue", *self.rows()).status_code, 403)

    def test_ids_are_required_and_must_be_ids(self):
        for ids in ([], ["nope"], None):
            response = self.client.post(
                reverse("gst2a:rows-sync", args=[self.org.id]), {"row_ids": ids}, format="json",
            )
            self.assertEqual(response.status_code, 400)


class SaveTests(SyncTestBase):
    def test_save_reports_and_changes_nothing(self):
        self.two_rate_invoice()
        self.assertEqual(self.act("save", *self.rows()).data, {"saved": 1, "blocked": []})
        self.patch(self.rows()[0], expense_ledger=None)
        response = self.act("save", *self.rows())
        self.assertEqual(response.data["blocked"][0]["reason"], "Pick the expense ledger.")
        self.assertFalse(TallyExpenseBill.objects.filter(organization=self.org).exists())


class DraftTests(SyncTestBase):
    def test_a_queued_invoice_can_be_corrected_and_sent_again(self):
        self.two_rate_invoice()
        self.act("sync", *self.rows())
        self.assertEqual(self.act("unqueue", self.rows()[0]).data["unqueued"], 1)

        self.assertFalse(TallyExpenseBill.objects.filter(organization=self.org).exists())
        self.assertEqual({r["sync_state"] for r in self.listing()}, {"Draft"})
        self.patch(
            self.rows()[0], voucher_type="Payment", payment_ledger=str(self.bank_ledger.id),
        )
        self.assertEqual(self.act("sync", *self.rows()).data["queued"], 1)
        self.assertEqual(TallyPaymentBill.objects.filter(organization=self.org).count(), 1)

    def test_a_trashed_voucher_is_said_and_can_be_let_go(self):
        self.two_rate_invoice()
        self.act("sync", *self.rows())
        TallyExpenseBill.objects.get(organization=self.org).move_to_trash()
        self.assertEqual({r["sync_state"] for r in self.listing()}, {"In Trash"})
        self.assertIn("Trash", self.act("sync", *self.rows()).data["blocked"][0]["reason"])
        self.assertEqual(self.act("unqueue", *self.rows()).data["unqueued"], 1)
        self.assertEqual({r["sync_state"] for r in self.listing()}, {"Draft"})

    def test_a_voucher_moved_to_another_type_keeps_its_rows(self):
        """Losing them made the invoice postable a second time."""
        import_obj = self.two_rate_invoice()
        self.create(import_obj)
        bill = TallyExpenseBill.objects.get(organization=self.org)
        response = self.client.post(
            reverse("tally:tally-bills-move", args=[self.org.id]),
            {"from": "expense", "to": "payment", "bill_ids": [str(bill.id)]}, format="json",
        )
        self.assertEqual(response.data["successful_moves"], 1, response.data)
        moved = TallyPaymentBill.objects.get(organization=self.org)
        self.assertEqual(
            {(r.payment_bill_id, r.expense_bill_id, r.voucher_type) for r in self.rows()},
            {(moved.id, None, "Payment")},
        )
        self.assertFalse(Gst2ARow.objects.pending().filter(organization=self.org).exists())
