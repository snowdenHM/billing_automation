"""A voucher is handed to the Tally bridge once, not on every poll.

The feed used to serve every row with ``status=Synced, tally_synced=False``
and nothing took a row out of that set but the bridge's own callback —
``transactions/tally_status/``, which the connector does not implement for
banking yet. So the same voucher went out on every poll, and Tally would
receive it again each time. Both vouchers balance; nothing downstream
notices; the client's books carry the charge twice.

Of the two ways to be wrong, this is the safer one. A voucher that did
not arrive is visible — the row still reads Sent and the operator can send
it again on purpose. A duplicate voucher is invisible.

None of this changes anything for a bridge that does call back: a
confirmed row leaves the feed on ``tally_synced``, exactly as before.
"""

from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.module.banking.models import BankTransaction

from .test_banking import BankingFixture, build_statement_xlsx, upload

MAP = {"date": 2, "description": 4, "withdrawal": 5, "deposit": 6}


class ServeOnceTests(BankingFixture):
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
        self.payment = BankTransaction.objects.get(
            organization=self.org,
            description="NEFT DR-AGGARWAL TRADE LINK-PAYMENT",
        )
        self.payment.ledger = self.vendor
        self.payment.voucher_type = BankTransaction.VoucherType.PAYMENT
        self.payment.save(update_fields=["ledger", "voucher_type"])

    def _url(self, name, **kwargs):
        return reverse(f"banking:{name}", kwargs={"org_id": self.org.id, **kwargs})

    def _queue(self):
        return self.client.post(
            self._url("transactions-sync"),
            {"transaction_ids": [str(self.payment.id)]}, format="json",
        )

    def _feed(self):
        response = self.client.get(self._url("transactions-sync-list"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.content.decode()

    def _vouchers(self, xml):
        return xml.count("<bill>")

    # --- the bug ------------------------------------------------------

    def test_a_queued_voucher_is_served_once_and_then_not_again(self):
        self._queue()
        self.assertEqual(self._vouchers(self._feed()), 1)
        self.assertEqual(
            self._vouchers(self._feed()), 0,
            "the bridge would have posted this voucher to Tally twice",
        )

    def test_the_hand_over_is_stamped_on_the_row(self):
        self._queue()
        self.payment.refresh_from_db()
        self.assertIsNone(self.payment.handed_over_at)
        self._feed()
        self.payment.refresh_from_db()
        self.assertIsNotNone(self.payment.handed_over_at)

    def test_the_row_reads_sent_once_it_has_gone(self):
        self._queue()
        self._feed()
        rows = self.client.get(self._url("transactions-list")).data["results"]
        state = {r["id"]: r["sync_state"] for r in rows}[str(self.payment.id)]
        self.assertEqual(state, "Sent")

    # --- the way back -------------------------------------------------

    def test_re_queueing_sends_it_again_because_the_operator_asked(self):
        """The safety stop must not become a trap."""
        self._queue()
        self._feed()
        self.client.post(
            self._url("transactions-unqueue"),
            {"transaction_ids": [str(self.payment.id)]}, format="json",
        )
        self.payment.refresh_from_db()
        self.assertIsNone(self.payment.handed_over_at)

        self._queue()
        self.assertEqual(self._vouchers(self._feed()), 1)

    def test_queueing_alone_clears_an_old_hand_over(self):
        self._queue()
        self._feed()
        self._queue()
        self.payment.refresh_from_db()
        self.assertIsNone(self.payment.handed_over_at)

    # --- nothing changes for a bridge that calls back -----------------

    def test_a_confirmed_voucher_leaves_the_feed_as_it_always_did(self):
        self._queue()
        self._feed()
        self.client.post(
            self._url("transactions-tally-status"),
            {str(self.payment.id): {"status": True, "message": None}},
            format="json",
        )
        self.payment.refresh_from_db()
        self.assertTrue(self.payment.tally_synced)
        self.assertEqual(self._vouchers(self._feed()), 0)

    # --- what must not be stamped -------------------------------------

    def test_a_row_left_out_of_the_envelope_is_not_marked_as_sent(self):
        """An unbuildable row stays in the feed; the operator can fix it."""
        other = BankTransaction.objects.exclude(id=self.payment.id).filter(
            organization=self.org,
        ).first()
        BankTransaction.objects.filter(id=other.id).update(
            ledger=None, status=BankTransaction.Status.SYNCED,
        )
        self._queue()
        self._feed()
        other.refresh_from_db()
        self.assertIsNone(
            other.handed_over_at,
            "a voucher that was never built was recorded as handed over",
        )
