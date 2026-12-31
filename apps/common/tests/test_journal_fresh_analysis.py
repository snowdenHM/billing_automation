"""A fresh AI response, on both journal feeds.

``process_payment_analysis_data`` and its receipt copy were 385 lines
each. Three of their differences are real and none was asserted, so
sharing the body came out green with any of them flipped:

  * the side a freshly analysed TDS amount posts on. Correction 28: tax
    the party withheld out of what they owed us is receivable from the
    department, so a receipt debits it and a payment credits it.
  * which side of the document the ownership check reads. A payment is
    issued *to* us; a receipt is issued *by* us.
  * whether the model has a TCS column at all. The receipt model does
    not, so the TCS-to-TDS reset must not run there — it raises
    AttributeError on the second pass if it does.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.module.tally.models import Ledger, ParentLedger, TallyPaymentBill, TallyReceiptBill
from apps.module.tally.views.payment_bills import process_payment_analysis_data
from apps.module.tally.views.receipt_bills import process_receipt_analysis_data
from apps.organizations.models import Organization

User = get_user_model()

ORG_NAME = "Fresh Analysis Pvt Ltd"
ORG_GST = "07AAACM1234A1ZA"
STRANGER = {"name": "Someone Else Trading Co", "gst_number": "29AAACX9999X1ZX"}


class FreshJournalAnalysisTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="fresh@journal.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name=ORG_NAME, owner=cls.user, created_by=cls.user,
            gst_number=ORG_GST,
        )
        cls.group = ParentLedger.objects.create(
            organization=cls.org, parent="Indirect Expenses",
        )
        Ledger.objects.create(
            organization=cls.org, name="Office Rent", parent=cls.group,
        )

    def _payload(self, *, issuer, recipient):
        return {
            "invoiceNumber": "FA-1",
            "dateIssued": "01-04-2025",
            "from": issuer,
            "to": recipient,
            "expenses": [{"description": "April", "category": "Rent", "amount": 1000}],
            "total": 1000,
            "tds": 100,
        }

    def _ours(self):
        return {"name": ORG_NAME, "gst_number": ORG_GST}

    def _run(self, kind, payload):
        if kind == "payment":
            bill = TallyPaymentBill.objects.create(
                organization=self.org, bill_munshi_name=f"PAY-FRESH-{id(payload)}",
                uploaded_by=self.user,
            )
            return bill, process_payment_analysis_data(bill, payload, self.org)
        bill = TallyReceiptBill.objects.create(
            organization=self.org, bill_munshi_name=f"RCP-FRESH-{id(payload)}",
            uploaded_by=self.user,
        )
        return bill, process_receipt_analysis_data(bill, payload, self.org)

    def _own_document(self, kind):
        """A document this feed should accept as ours.

        Both read ``to``: what operators attach to either voucher is a
        document addressed to the organisation. See
        ``validate_receipt_bill_ownership`` for the production counts that
        settled the receipt side.
        """
        return self._payload(issuer=STRANGER, recipient=self._ours())

    # -- Correction 28 -------------------------------------------------
    def test_a_payment_credits_a_freshly_analysed_tds_amount(self):
        _bill, analyzed = self._run("payment", self._own_document("payment"))
        self.assertEqual(analyzed.tds, Decimal("100"))
        self.assertEqual(analyzed.tds_debit_or_credit, "credit")

    def test_a_receipt_debits_a_freshly_analysed_tds_amount(self):
        _bill, analyzed = self._run("receipt", self._own_document("receipt"))
        self.assertEqual(analyzed.tds, Decimal("100"))
        self.assertEqual(
            analyzed.tds_debit_or_credit, "debit",
            "Correction 28: TDS the customer withheld is receivable from "
            "the department, so it is an asset",
        )

    def test_the_gst_rows_follow_the_feeds_own_side(self):
        for kind, side in (("payment", "debit"), ("receipt", "credit")):
            with self.subTest(feed=kind):
                _bill, analyzed = self._run(kind, self._own_document(kind))
                self.assertEqual(analyzed.igst_debit_or_credit, side)
                self.assertEqual(analyzed.cgst_debit_or_credit, side)
                self.assertEqual(analyzed.sgst_debit_or_credit, side)

    # -- which side of the document is us ------------------------------
    def test_each_feed_reads_its_own_side_for_ownership(self):
        """Swap the parties and the check has to notice.

        A payment or a receipt whose ``to`` is a stranger is not ours,
        however the ``from`` reads. Reading the wrong side either passes a
        document that belongs to somebody else, or rejects the
        organisation's own — which is what the receipt feed did, reading
        ``from``, until the production counts came in: of 22 analysed
        receipts none had the organisation under ``from`` and 17 had it
        under ``to``.

        The log line was the only observable when this was written: the
        verdict was assigned to ``ownership_validation_*``, which is on no
        bill model. It now lands on ``bill_belong_your_org`` as well, and
        both are asserted here — the flag because that is what the
        frontend acts on, the log because it is what a support request is
        read from.
        """
        # The organisation on the side the feed does NOT read, a stranger on
        # the side it does.
        wrong = {
            "payment": self._payload(issuer=self._ours(), recipient=STRANGER),
            "receipt": self._payload(issuer=self._ours(), recipient=STRANGER),
        }
        for kind in ("payment", "receipt"):
            with self.subTest(feed=kind, document="someone else's"):
                with self.assertLogs(
                    "apps.module.tally.views.journal_common", level="WARNING",
                ) as caught:
                    bill, _ = self._run(kind, wrong[kind])
                self.assertTrue(
                    any("ownership validation failed" in line
                        for line in caught.output),
                    "the ownership check read the wrong side of the document",
                )
                bill.refresh_from_db()
                self.assertFalse(
                    bill.bill_belong_your_org,
                    "somebody else's document was flagged as ours",
                )

        for kind in ("payment", "receipt"):
            with self.subTest(feed=kind, document="ours"):
                with self.assertLogs(
                    "apps.module.tally.views.journal_common", level="INFO",
                ) as caught:
                    bill, _ = self._run(kind, self._own_document(kind))
                self.assertFalse(
                    any("ownership validation failed" in line
                        for line in caught.output),
                    "our own document was read as somebody else's",
                )
                bill.refresh_from_db()
                self.assertTrue(
                    bill.bill_belong_your_org,
                    "our own voucher was left flagged External, which blocks "
                    "the record until the operator dismisses the warning",
                )

    # -- the TCS column the receipt model does not have ----------------
    def test_re_analysing_a_receipt_does_not_touch_a_tcs_column(self):
        """The receipt model has no ``tds_tcs_type``.

        The second pass takes the ``not _created`` branch, which is where
        the TCS-to-TDS reset lives. Running it on a model without the
        column raises AttributeError and loses the whole analysis.
        """
        payload = self._own_document("receipt")
        bill, first = self._run("receipt", payload)
        second = process_receipt_analysis_data(bill, payload, self.org)
        self.assertEqual(first.id, second.id)
        self.assertEqual(second.tds_debit_or_credit, "debit")

    def test_re_analysing_a_payment_resets_a_stale_tcs_pick(self):
        payload = self._own_document("payment")
        bill, first = self._run("payment", payload)
        first.tds_tcs_type = "TCS"
        first.tcs_rate = Decimal("1.00")
        first.save()

        second = process_payment_analysis_data(bill, payload, self.org)
        self.assertEqual(first.id, second.id)
        self.assertEqual(
            second.tds_tcs_type, "TDS",
            "analysis reads TDS only, so a stale TCS pick must not survive",
        )
        self.assertIsNone(second.tcs_rate)

    # -- what both feeds must do the same way --------------------------
    def test_both_feeds_store_the_lines_and_the_header(self):
        for kind in ("payment", "receipt"):
            with self.subTest(feed=kind):
                bill, analyzed = self._run(kind, self._own_document(kind))
                bill.refresh_from_db()
                self.assertTrue(bill.process)
                self.assertEqual(bill.processing_error, "")
                self.assertEqual(analyzed.bill_no, "FA-1")
                self.assertEqual(analyzed.total, Decimal("1000"))
                rows = [(p.item_details, p.amount) for p in analyzed.products.all()]
                self.assertEqual(rows, [("April", Decimal("1000"))])

    def test_both_feeds_leave_the_party_for_the_operator(self):
        for kind, attr in (("payment", "vendor"), ("receipt", "customer")):
            with self.subTest(feed=kind):
                _bill, analyzed = self._run(kind, self._own_document(kind))
                self.assertIsNone(getattr(analyzed, attr))
