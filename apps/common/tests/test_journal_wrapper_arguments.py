"""No journal view may name another journal feed's symbol.

The three journal-shaped Tally views (the Journal Entry — called
"expense" in the code — plus payment and receipt) keep one thin wrapper
each over the shared bodies in ``bill_helpers``. Those wrappers are
nothing but argument lists: the bill model, its serializers, the Celery
task, the filename prefix, the AI prompt. They were written by copying
one feed's file and renaming, which is exactly how a voucher ends up
enqueued on another feed's task or analysed with another feed's prompt
while every test stays green.

This reads the source rather than calling the views, because that is the
only way to catch an argument that is wrong but still valid: passing
``TallyPaymentBill`` to the receipt list view returns a tidy 200 with the
wrong organisation's vouchers in it.
"""

import pathlib
import re

from django.test import SimpleTestCase

# apps/common/tests/this.py -> parents[2] is apps/
VIEWS = pathlib.Path(__file__).resolve().parents[2] / "module" / "tally" / "views"

FEEDS = ("expense", "payment", "receipt")

# One pattern per symbol family that is spelled with the feed's name in
# it. ``{k}`` is the feed, ``{K}`` the capitalised form.
OWNED = (
    "Tally{K}Bill",
    "Tally{K}AnalyzedBill",
    "{K}BillUploadSerializer",
    "Tally{K}BillSerializer",
    "enqueue_{k}_bill_processing",
    "split_pdf_bill_{k}",
    "process_pdf_splitting_{k}",
    "BM-{K}-Page",
)


class JournalWrapperArgumentTests(SimpleTestCase):

    def source(self, feed):
        return (VIEWS / f"{feed}_bills.py").read_text()

    def test_no_feed_names_another_feeds_symbol(self):
        for feed in FEEDS:
            src = self.source(feed)
            for other in FEEDS:
                if other == feed:
                    continue
                for pattern in OWNED:
                    symbol = pattern.format(k=other, K=other.capitalize())
                    with self.subTest(feed=feed, symbol=symbol):
                        self.assertNotIn(
                            symbol, src,
                            f"{feed}_bills.py names {symbol}, which belongs "
                            f"to the {other} feed. A wrapper copied from "
                            f"another feed sends its vouchers to the wrong "
                            f"model, task or queue and still returns 200.",
                        )

    def test_each_feed_names_its_own(self):
        """The check above is only worth anything if the symbols are there."""
        for feed in FEEDS:
            src = self.source(feed)
            for pattern in OWNED:
                symbol = pattern.format(k=feed, K=feed.capitalize())
                with self.subTest(feed=feed, symbol=symbol):
                    self.assertIn(
                        symbol, src,
                        f"{feed}_bills.py no longer names {symbol}. If the "
                        f"wrapper moved to the shared body, move this row "
                        f"with it rather than dropping the check.",
                    )

    def test_the_prompt_each_feed_analyses_with(self):
        """Two of the three share a prompt, and that is deliberate.

        A payment voucher is read with the expense prompt because no
        payment-specific prompt exists: the model returns line items
        under ``expenses`` and the number under ``invoiceNumber``, which
        is the shape ``extract_journal_line_items`` consumes. If someone
        adds ``get_payment_bill_prompt`` they have to wire the readers to
        match, so this pins which prompt each feed actually calls.
        """
        expected = {
            "expense": "get_expense_bill_prompt",
            "payment": "get_expense_bill_prompt",
            "receipt": "get_receipt_bill_prompt",
        }
        for feed, prompt in expected.items():
            with self.subTest(feed=feed):
                src = self.source(feed)
                called = re.findall(r"get_(\w+)_bill_prompt\(\)", src)
                self.assertEqual(
                    sorted(set(called)), [prompt.split("_")[1]],
                    f"the {feed} feed analyses with a different prompt than "
                    f"its readers were written for",
                )

    def test_the_ownership_field_each_feed_reads(self):
        """Which side of the document carries the organisation's own name.

        On a Journal Entry and a payment the organisation is the one being
        billed, so it is the document's ``to``. On a receipt the
        organisation issued the document, so it is the ``from``. Reading
        the wrong side passes another company's bill as the org's own.
        """
        expected = {"expense": "to", "payment": "to", "receipt": "from"}
        for feed, field in expected.items():
            with self.subTest(feed=feed):
                src = self.source(feed)
                found = re.findall(r"check_field='(\w+)'", src)
                self.assertEqual(
                    found, [field],
                    f"the {feed} feed reads the wrong side of the document "
                    f"for the organisation's own name",
                )
