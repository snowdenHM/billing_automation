"""An AI response that cannot be read is a failed analysis, not an empty one.

``parse_openai_json_response`` used to answer an unreadable response with a
stand-in payload — ``invoiceNumber: "PARSE_ERROR"``, a party named
``VENDOR_PARSE_ERROR``, zero total, no line items. Every caller on both
platforms stored it as though the analysis had succeeded, so the operator got
a voucher marked Analysed that carried no amount and no lines, with nothing
anywhere saying the model's answer had been unreadable.

It was worse than silent. The stand-in leaves ``to`` empty, and the ownership
check is lenient about an absent party, so the voucher was also flagged as the
organisation's own. One is on production as ``20261230TR00004``: its stored
party name is the literal string ``VENDOR_PARSE_ERROR`` and
``bill_belong_your_org`` is True.

All six Tally and Zoho feeds reach the same parser, so this is pinned once.
"""

import json

from django.test import SimpleTestCase

from apps.common.services.bill_analysis import (
    ensure_gst_fields, parse_openai_json_response,
)

GOOD = {
    "invoiceNumber": "INV-1",
    "from": {"name": "Sharma Traders", "gst_number": "07AAACS1111A1Z1"},
    "to": {"name": "ABC Pvt limited", "gst_number": "06AADCK7940H1ZG"},
    "total": 1000,
}


class ParseFailureTests(SimpleTestCase):

    def test_plain_json_parses(self):
        self.assertEqual(parse_openai_json_response(json.dumps(GOOD)), GOOD)

    def test_json_in_a_markdown_fence_parses(self):
        for fence in ("```json\n%s\n```", "```\n%s\n```"):
            with self.subTest(fence=fence):
                raw = fence % json.dumps(GOOD)
                self.assertEqual(parse_openai_json_response(raw), GOOD)

    def test_json_with_chatter_around_it_parses(self):
        raw = "Here is the data you asked for:\n" + json.dumps(GOOD) + "\nHope that helps!"
        self.assertEqual(parse_openai_json_response(raw), GOOD)

    def test_an_unreadable_response_raises(self):
        """The whole point: it must not come back as a payload."""
        for raw in (
            "I'm sorry, I can't read this document.",
            "",
            "{ this is not json",
            "null-ish nonsense without a single brace",
        ):
            with self.subTest(raw=raw[:30]):
                with self.assertRaises(ValueError) as caught:
                    parse_openai_json_response(raw)
                self.assertIn(
                    "could not be read as JSON", str(caught.exception),
                    "the reason has to name what went wrong — it is what the "
                    "operator and a support request both see",
                )

    def test_no_stand_in_payload_survives_anywhere(self):
        """The sentinels must not be reachable from any response at all."""
        for raw in ("not json", "```json\nnot json\n```", "<html>502</html>"):
            with self.subTest(raw=raw[:20]):
                try:
                    result = parse_openai_json_response(raw)
                except ValueError:
                    continue
                self.fail(
                    f"an unreadable response produced a payload: {result!r}"
                )

    def test_ensure_gst_fields_no_longer_unwraps_a_fallback(self):
        """It used to reach into ``fallback_data``; there is no such key now."""
        data = {"from": {"name": "X"}, "to": {"name": "Y"}}
        out = ensure_gst_fields(data)
        self.assertEqual(out["from"]["gst_number"], "")
        self.assertEqual(out["to"]["gst_number"], "")

    def test_a_response_that_parses_to_a_non_dict_is_passed_through(self):
        """A bare list still parses as JSON; the callers reject it, not this."""
        self.assertEqual(parse_openai_json_response("[1, 2]"), [1, 2])
