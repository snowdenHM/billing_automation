"""The mismatch message names the wrong feed when that is what happened.

Production, 1 Jan 2027: of 29 sales vouchers, 13 were flagged external
and 11 of those named the organisation as the *buyer* — purchase bills
uploaded to the sales screen. The old message said only "doesn't agree
with the organization name or GST no.", which is true of a stranger's
bill and of your own purchase bill alike, so the operator could not tell
which they were looking at.

Shapes here are the real ones from that probe.
"""

from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.common.services.ownership import validate_bill_ownership

ORG = SimpleNamespace(name="HostBooks Limited", gst_number="06AADCK7940H1ZG")

BUYER = " — your organization is the buyer, so this looks like a purchase bill."
SELLER = " — your organization is the seller, so this looks like a sales bill."


def payload(frm="", to="", frm_gst="", to_gst=""):
    return {
        "from": {"name": frm, "gst_number": frm_gst, "address": ""},
        "to": {"name": to, "gst_number": to_gst, "address": ""},
    }


class WrongFeedNoteTests(SimpleTestCase):

    def _reason(self, data, check_field, **kwargs):
        result = validate_bill_ownership(
            data, ORG, check_field=check_field, bill_type="bill", **kwargs
        )
        self.assertFalse(result["is_valid"], result["reason"])
        return result["reason"]

    def test_a_purchase_bill_in_the_sales_feed_says_so(self):
        """20261230TS00002: from SINGH TRADERS, to HOSTBOOKS LIMITED."""
        reason = self._reason(
            payload(frm="SINGH TRADERS", to="HOSTBOOKS LIMITED"), "from",
        )
        self.assertTrue(reason.endswith(BUYER), reason)
        self.assertIn("SINGH TRADERS", reason)

    def test_a_sales_bill_in_the_purchase_feed_says_so(self):
        """The mirror: the org is the seller on a feed that reads ``to``."""
        reason = self._reason(
            payload(frm="HostBooks Limited", to="SUNIL STORE"), "to",
        )
        self.assertTrue(reason.endswith(SELLER), reason)

    def test_an_ocr_garbled_own_name_still_counts(self):
        """20261230TS00004: to 'M/S. Hostbooks Limited'."""
        reason = self._reason(
            payload(frm="Speed Way International", to="M/S. Hostbooks Limited"),
            "from",
        )
        self.assertTrue(reason.endswith(BUYER), reason)

    def test_a_third_partys_document_gets_no_note(self):
        """20261222TS00001: SZF EXPORTS -> SUNIL STORE. Neither side is ours."""
        reason = self._reason(
            payload(frm="SZF EXPORTS PVT. LTD.", to="SUNIL STORE"), "from",
        )
        self.assertNotIn("looks like", reason)

    def test_an_empty_other_side_gets_no_note(self):
        """``allow_empty`` must not leak in: no ``to`` is not "you are the buyer"."""
        reason = self._reason(
            payload(frm="Razorpay Software Limited"), "from", allow_empty=True,
        )
        self.assertNotIn("looks like", reason)

    def test_the_note_never_changes_the_verdict(self):
        """Message only. The same payload scores the same with and without."""
        data = payload(frm="SINGH TRADERS", to="HOSTBOOKS LIMITED")
        with_note = validate_bill_ownership(data, ORG, check_field="from")
        without = validate_bill_ownership(
            data, ORG, check_field="from", _explain_other=False,
        )
        self.assertEqual(with_note["is_valid"], without["is_valid"])
        self.assertEqual(with_note["confidence"], without["confidence"])
        self.assertEqual(
            with_note["validation_details"], without["validation_details"],
        )

    def test_a_bill_that_is_ours_is_untouched(self):
        result = validate_bill_ownership(
            payload(frm="HostBooks Limited", to="SUNIL STORE"),
            ORG, check_field="from",
        )
        self.assertTrue(result["is_valid"])
        self.assertNotIn("looks like", result["reason"])
