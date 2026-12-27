"""Save, the lock, and the way back out of the queue.

Four things the client asked for after using the grid, and each one is a
rule somebody can quietly break with a plausible-looking edit:

* **Save** persists the edits and runs the *same* gate Sync runs, without
  queueing anything — the Verify button, for this grid;
* a GST head that carries an amount must have a ledger, and one that
  carries nothing must not be asked for;
* only a **posted** row is locked, never a merely queued one — every
  other feed in this product already decides it that way;
* and because the connector does not call ``tally_status`` for banking
  yet, ``unqueue`` has to be able to pull a queued row back, or the lock
  would strand it forever.
"""

from decimal import Decimal

from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.module.banking.models import BankTransaction
from apps.module.banking.services.payload import prepare_transaction_sync_data

from .test_banking import BankingFixture, build_statement_xlsx, upload

MAP = {"date": 2, "description": 4, "withdrawal": 5, "deposit": 6}


class GridTestCase(BankingFixture):
    """An analysed statement and the calls the grid makes."""

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        statement_id = self.client.post(
            self._url("statements-upload"),
            {"file": upload("icici.xlsx", build_statement_xlsx()),
             "bank_ledger": str(self.icici.id)},
            format="multipart",
        ).data["id"]
        self.client.post(
            self._url("statement-analyze", statement_id=statement_id),
            {"column_map": MAP}, format="json",
        )
        self.charge = BankTransaction.objects.get(
            organization=self.org, description="BANK CHARGES GST", row_index=3,
        )
        self.vendor_payment = BankTransaction.objects.get(
            organization=self.org,
            description="NEFT DR-AGGARWAL TRADE LINK-PAYMENT",
        )

    def _url(self, name, **kwargs):
        return reverse(f"banking:{name}", kwargs={"org_id": self.org.id, **kwargs})

    def _save(self, *patches):
        return self.client.post(
            self._url("transactions-save"),
            {"transactions": list(patches)}, format="json",
        )


class TransactionSaveTests(GridTestCase):
    """The Save endpoint: persist, then gate."""

    # --- the gate -----------------------------------------------------

    def test_save_persists_the_edit_and_reports_the_missing_ledger(self):
        """An edit lands even when the row is not yet syncable."""
        response = self._save({"id": str(self.charge.id), "enable_gst": True,
                               "gst_rate": "18%"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["saved"], 1)

        self.charge.refresh_from_db()
        self.assertTrue(self.charge.enable_gst)
        self.assertEqual(self.charge.gst_rate, "18%")

        self.assertEqual(len(response.data["blocked"]), 1)
        self.assertEqual(
            response.data["blocked"][0]["reason"],
            "Pick a ledger for this transaction before syncing.",
        )

    def test_save_blocks_a_gst_amount_with_no_ledger(self):
        response = self._save({
            "id": str(self.charge.id),
            "ledger": str(self.charges.id),
            "enable_gst": True,
            "gst_rate": "18%",
            "cgst_ledger": str(self.cgst.id),
        })
        self.charge.refresh_from_db()
        # The split ran, so SGST carries 45.00 with no ledger behind it.
        self.assertEqual(self.charge.sgst, Decimal("45.00"))
        self.assertIsNone(self.charge.sgst_ledger_id)
        self.assertEqual(
            [b["reason"] for b in response.data["blocked"]],
            ["Pick a ledger for every GST amount before syncing."],
        )

    def test_a_zero_gst_head_needs_no_ledger(self):
        """IGST is nil on an intrastate charge; nothing may ask for it."""
        response = self._save({
            "id": str(self.charge.id),
            "ledger": str(self.charges.id),
            "enable_gst": True,
            "gst_rate": "18%",
            "cgst_ledger": str(self.cgst.id),
            "sgst_ledger": str(self.sgst.id),
        })
        self.charge.refresh_from_db()
        self.assertEqual(self.charge.igst, Decimal("0.00"))
        self.assertIsNone(self.charge.igst_ledger_id)
        self.assertEqual(response.data["blocked"], [])

    def test_a_clean_save_queues_nothing(self):
        """Save is not Sync: the row stays a Draft the bridge ignores."""
        self._save({"id": str(self.vendor_payment.id),
                    "ledger": str(self.vendor.id)})
        self.vendor_payment.refresh_from_db()
        self.assertEqual(self.vendor_payment.status, BankTransaction.Status.DRAFT)
        self.assertFalse(self.vendor_payment.tally_synced)

        feed = self.client.get(self._url("transactions-sync-list"))
        self.assertNotIn(str(self.vendor_payment.id).encode(), feed.content)

    def test_save_with_an_empty_list_is_refused(self):
        response = self.client.post(
            self._url("transactions-save"), {"transactions": []}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["error_code"], "NO_TRANSACTIONS")

    def test_save_and_sync_agree_on_what_is_blocked(self):
        """One gate, two buttons — a clean Save means a full queue."""
        patch = {"id": str(self.vendor_payment.id), "ledger": str(self.vendor.id)}
        self.assertEqual(self._save(patch).data["blocked"], [])

        queued = self.client.post(
            self._url("transactions-sync"),
            {"transaction_ids": [str(self.vendor_payment.id)]}, format="json",
        )
        self.assertEqual(queued.data["queued"], 1)
        self.assertEqual(queued.data["blocked"], [])

    # --- the Status column --------------------------------------------

    def test_sync_state_walks_draft_then_queued_then_synced(self):
        row = self.client.get(self._url("transactions-list")).data["results"]
        self.assertTrue(all(r["sync_state"] == "Draft" for r in row))

        self._save({"id": str(self.vendor_payment.id), "ledger": str(self.vendor.id)})
        self.client.post(
            self._url("transactions-sync"),
            {"transaction_ids": [str(self.vendor_payment.id)]}, format="json",
        )
        self.assertEqual(self._state(self.vendor_payment.id), "Queued")

        self.client.post(
            self._url("transactions-tally-status"),
            {str(self.vendor_payment.id): {"status": True}}, format="json",
        )
        self.assertEqual(self._state(self.vendor_payment.id), "Synced")

    def _state(self, txn_id):
        listed = self.client.get(self._url("transactions-list")).data["results"]
        return next(r["sync_state"] for r in listed if r["id"] == str(txn_id))

    # --- the lock ------------------------------------------------------

    def _queue_the_payment(self):
        self._save({"id": str(self.vendor_payment.id), "ledger": str(self.vendor.id)})
        self.client.post(
            self._url("transactions-sync"),
            {"transaction_ids": [str(self.vendor_payment.id)]}, format="json",
        )
        self.vendor_payment.refresh_from_db()

    def _post_the_payment(self):
        """Queue it, then have the bridge confirm it landed."""
        self._queue_the_payment()
        self.client.post(
            self._url("transactions-tally-status"),
            {str(self.vendor_payment.id): {"status": True}}, format="json",
        )
        self.vendor_payment.refresh_from_db()

    def test_a_queued_row_is_still_editable_and_stays_queued(self):
        """"Queued" is not the lock — the bill feeds decide it the same way.

        ``tally/views/vendor_bills.py`` lets a Synced-but-not-posted bill
        be re-verified for exactly this reason. An edit must not quietly
        drop the row out of the feed either.
        """
        self._queue_the_payment()
        response = self.client.post(
            self._url("transactions-update"),
            {"transactions": [{"id": str(self.vendor_payment.id),
                               "ledger": str(self.charges.id)}]},
            format="json",
        )
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["locked"], [])
        self.vendor_payment.refresh_from_db()
        self.assertEqual(self.vendor_payment.ledger_id, self.charges.id)
        self.assertEqual(self.vendor_payment.status, BankTransaction.Status.SYNCED)
        self.assertEqual(self._state(self.vendor_payment.id), "Queued")

    def test_a_queued_row_can_still_be_saved(self):
        self._queue_the_payment()
        response = self._save({"id": str(self.vendor_payment.id),
                               "ledger": str(self.charges.id)})
        self.assertEqual(response.data["saved"], 1)
        self.assertEqual(response.data["locked"], [])
        self.assertEqual(response.data["blocked"], [])

    def test_a_posted_row_refuses_edits(self):
        """``tally_synced`` is the lock, and the only one."""
        self._post_the_payment()
        response = self.client.post(
            self._url("transactions-update"),
            {"transactions": [{"id": str(self.vendor_payment.id),
                               "ledger": str(self.charges.id)}]},
            format="json",
        )
        self.assertEqual(response.data["count"], 0)
        self.assertEqual(response.data["locked"], [str(self.vendor_payment.id)])
        self.vendor_payment.refresh_from_db()
        self.assertEqual(self.vendor_payment.ledger_id, self.vendor.id)

    def test_a_posted_row_refuses_a_save_too(self):
        self._post_the_payment()
        response = self._save({"id": str(self.vendor_payment.id),
                               "ledger": str(self.charges.id)})
        self.assertEqual(response.data["saved"], 0)
        self.assertEqual(response.data["locked"], [str(self.vendor_payment.id)])
        self.vendor_payment.refresh_from_db()
        self.assertEqual(self.vendor_payment.ledger_id, self.vendor.id)

    # --- the way back ---------------------------------------------------

    def test_unqueue_reopens_a_queued_row_and_edits_land_again(self):
        self._queue_the_payment()
        response = self.client.post(
            self._url("transactions-unqueue"),
            {"transaction_ids": [str(self.vendor_payment.id)]}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["unqueued"], 1)
        self.assertEqual(response.data["results"][0]["sync_state"], "Draft")

        self.vendor_payment.refresh_from_db()
        self.assertEqual(self.vendor_payment.status, BankTransaction.Status.DRAFT)

        # And the bridge no longer sees it.
        feed = self.client.get(self._url("transactions-sync-list"))
        self.assertNotIn(str(self.vendor_payment.id).encode(), feed.content)

        edited = self.client.post(
            self._url("transactions-update"),
            {"transactions": [{"id": str(self.vendor_payment.id),
                               "ledger": str(self.charges.id)}]},
            format="json",
        )
        self.assertEqual(edited.data["count"], 1)
        self.vendor_payment.refresh_from_db()
        self.assertEqual(self.vendor_payment.ledger_id, self.charges.id)

    def test_unqueue_refuses_a_row_tally_has_already_posted(self):
        self._queue_the_payment()
        self.client.post(
            self._url("transactions-tally-status"),
            {str(self.vendor_payment.id): {"status": True}}, format="json",
        )
        response = self.client.post(
            self._url("transactions-unqueue"),
            {"transaction_ids": [str(self.vendor_payment.id)]}, format="json",
        )
        self.assertEqual(response.data["unqueued"], 0)
        self.assertEqual(
            response.data["blocked"],
            [{"id": str(self.vendor_payment.id), "reason": "Already posted to Tally."}],
        )
        self.vendor_payment.refresh_from_db()
        self.assertEqual(self.vendor_payment.status, BankTransaction.Status.SYNCED)
        self.assertTrue(self.vendor_payment.tally_synced)

    def test_unqueue_with_an_empty_list_is_refused(self):
        response = self.client.post(
            self._url("transactions-unqueue"), {"transaction_ids": []}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["error_code"], "NO_TRANSACTIONS")

    def test_another_orgs_row_is_not_reopened(self):
        """``unqueue`` scopes to the org, as every banking route does."""
        from apps.organizations.models import Organization

        other_user = type(self.user).objects.create_user(
            email="other-unqueue@tally.test", password="x-test-pass-123",
        )
        other = Organization.objects.create(
            name="Other Co", owner=other_user, created_by=other_user,
        )
        foreign = BankTransaction.objects.create(
            organization=other, statement=self.charge.statement,
            bank_ledger=self.icici, status=BankTransaction.Status.SYNCED,
            row_hash="foreign-row-hash",
        )
        response = self.client.post(
            self._url("transactions-unqueue"),
            {"transaction_ids": [str(foreign.id)]}, format="json",
        )
        self.assertEqual(response.data["unqueued"], 0)
        foreign.refresh_from_db()
        self.assertEqual(foreign.status, BankTransaction.Status.SYNCED)


class VoucherDateTests(GridTestCase):
    """The date a row posts under: today, unless the operator says otherwise."""

    def _sync(self, txn):
        return self.client.post(
            self._url("transactions-sync"),
            {"transaction_ids": [str(txn.id)]}, format="json",
        )

    def _payload_date(self, txn):
        txn.refresh_from_db()
        return prepare_transaction_sync_data(txn, self.org)["voucher_date"]

    def test_syncing_stamps_today_and_leaves_the_statement_date_alone(self):
        self.assertEqual(self._sync(self.vendor_payment).data["queued"], 1)

        today = timezone.localdate()
        self.assertEqual(self._payload_date(self.vendor_payment), today.strftime("%d-%m-%Y"))
        self.assertEqual(self.vendor_payment.voucher_date, today)
        self.assertNotEqual(self.vendor_payment.txn_date, today)

    def test_a_chosen_date_is_the_one_sent(self):
        response = self._save({"id": str(self.vendor_payment.id), "voucher_date": "2026-08-05"})
        self.assertEqual(response.data["results"][0]["voucher_date"], "2026-08-05")
        self._sync(self.vendor_payment)
        self.assertEqual(self._payload_date(self.vendor_payment), "05-08-2026")

    def test_clearing_the_date_goes_back_to_the_default(self):
        self._save({"id": str(self.vendor_payment.id), "voucher_date": "2026-08-05"})
        self._save({"id": str(self.vendor_payment.id), "voucher_date": ""})
        self.vendor_payment.refresh_from_db()
        self.assertIsNone(self.vendor_payment.voucher_date)

    def test_a_date_that_is_not_one_is_refused(self):
        for bad in ("2026-02-31", "05/08/2026", "soon"):
            response = self._save({"id": str(self.vendor_payment.id), "voucher_date": bad})
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, bad)

    def test_a_row_queued_before_the_column_keeps_the_statement_date(self):
        self.assertEqual(
            self._payload_date(self.vendor_payment),
            self.vendor_payment.txn_date.strftime("%d-%m-%Y"),
        )
