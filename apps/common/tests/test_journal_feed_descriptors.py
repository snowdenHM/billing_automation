"""Each journal feed's descriptor must describe its own models.

``JournalFeed`` replaced a dozen hardcoded constants per copy with one
object the shared views read. That is only safe while the object is
true: a flag claiming a column the model does not have, or a line model
pointing at the wrong bill, sends the shared body down a branch that
cannot work.

Some of those flags are not reachable from behaviour. ``has_reverse_charge``
is the clearest: with it wrongly True on the receipt feed every guarded
block is a no-op until a payload happens to carry an RCM key, and then
the verify runs reverse-charge bookkeeping against a voucher that has no
reverse-charge column. Checking the descriptor against the model closes
that gap for every flag at once, including the ones a payload cannot
reach.
"""

from django.test import SimpleTestCase

from apps.module.tally.views.expense_bills import EXPENSE_FEED
from apps.module.tally.views.payment_bills import PAYMENT_FEED
from apps.module.tally.views.receipt_bills import RECEIPT_FEED

FEEDS = (EXPENSE_FEED, PAYMENT_FEED, RECEIPT_FEED)


def field_names(model):
    return {f.name for f in model._meta.get_fields()}


class JournalFeedDescriptorTests(SimpleTestCase):

    def test_every_feed_is_listed_here(self):
        """A fourth feed must not be added without reaching these checks."""
        kinds = sorted(f.kind for f in FEEDS)
        self.assertEqual(kinds, ["expense", "payment", "receipt"])

    def test_the_party_column_exists_on_the_analysed_model(self):
        for feed in FEEDS:
            with self.subTest(feed=feed.kind):
                names = field_names(feed.analysed_model)
                self.assertIn(feed.party_attr, names)
                self.assertIn(f"{feed.party_attr}_amount", names)
                self.assertIn(f"{feed.party_attr}_debit_or_credit", names)

    def test_the_mode_column_exists_where_the_feed_claims_one(self):
        for feed in FEEDS:
            with self.subTest(feed=feed.kind):
                if not feed.mode_attr:
                    continue
                self.assertIn(feed.mode_attr, field_names(feed.analysed_model))

    def test_the_line_models_point_back_with_the_named_fk(self):
        for feed in FEEDS:
            with self.subTest(feed=feed.kind):
                for model in (feed.product_model, feed.consolidated_model,
                              feed.gst_line_model):
                    if model is None:
                        continue
                    self.assertIn(
                        feed.fk_name, field_names(model),
                        f"{model.__name__} does not point back with "
                        f"{feed.fk_name!r}",
                    )
                    self.assertIs(
                        model._meta.get_field(feed.fk_name).related_model,
                        feed.analysed_model,
                        f"{model.__name__}.{feed.fk_name} points at another feed",
                    )

    def test_the_tcs_flag_matches_the_model(self):
        for feed in FEEDS:
            with self.subTest(feed=feed.kind):
                has_column = "tds_tcs_type" in field_names(feed.analysed_model)
                self.assertEqual(
                    feed.has_tcs, has_column,
                    "has_tcs disagrees with the model: the TCS reset either "
                    "runs where there is no column, or is skipped where "
                    "there is one",
                )

    def test_the_reverse_charge_flag_matches_the_model(self):
        for feed in FEEDS:
            with self.subTest(feed=feed.kind):
                has_column = "is_reverse_charge" in field_names(feed.analysed_model)
                self.assertEqual(
                    feed.has_reverse_charge, has_column,
                    "has_reverse_charge disagrees with the model: RCM "
                    "bookkeeping would run against a voucher that cannot "
                    "record it",
                )

    def test_the_sides_are_a_side(self):
        for feed in FEEDS:
            with self.subTest(feed=feed.kind):
                for name in ("line_side", "party_side", "tds_side"):
                    self.assertIn(
                        getattr(feed, name), ("debit", "credit"),
                        f"{name} is not a Dr/Cr side",
                    )

    def test_the_party_and_the_money_are_opposite_sides(self):
        """A voucher the operator has not touched must still balance.

        The lines post on one side and the party row on the other. Two
        feeds agreeing on a side would mean every freshly analysed
        voucher is refused by the balance guard.
        """
        for feed in FEEDS:
            with self.subTest(feed=feed.kind):
                self.assertNotEqual(
                    feed.line_side, feed.party_side,
                    "the lines and the party row post on the same side",
                )

    def test_the_ownership_field_is_a_side_of_the_document(self):
        for feed in FEEDS:
            with self.subTest(feed=feed.kind):
                self.assertIn(feed.ownership_field, ("to", "from"))

    def test_each_feed_names_its_own_keys_and_route(self):
        for feed in FEEDS:
            with self.subTest(feed=feed.kind):
                if feed.items_key:
                    self.assertTrue(feed.items_key.startswith(feed.kind))
                if feed.mode_attr:
                    self.assertTrue(feed.mode_attr.startswith(feed.kind))
                # The route is the frontend's, not the feed's own name.
                # The expense feed IS the Journal Entry screen — the
                # permalink in the Tally narration has to match App.jsx
                # or it 404s, which it once did.
                expected_route = {
                    "expense": "journal-entry",
                    "payment": "payment-voucher",
                    "receipt": "receipt-voucher",
                }[feed.kind]
                if feed.route:
                    self.assertEqual(feed.route, expected_route)
                self.assertEqual(feed.code, feed.kind.upper())
                self.assertEqual(feed.label, feed.kind.capitalize())

    def test_every_feed_fills_the_hooks_the_shared_views_call(self):
        """A None here is a TypeError at the first real request.

        The shared bodies call these without checking. The expense feed
        reached this file with five of them unset because it had been
        wired up one function at a time.
        """
        hooks = (
            "update_analysed", "structured_data", "request_serializer",
            "analysed_serializer", "process_existing", "analyze_with_ai",
            "check_duplicate", "sync_request_serializer", "sync_payload",
        )
        for feed in FEEDS:
            for hook in hooks:
                with self.subTest(feed=feed.kind, hook=hook):
                    self.assertIsNotNone(
                        getattr(feed, hook),
                        f"{feed.kind} leaves {hook} unset",
                    )

    def test_no_two_feeds_share_a_model(self):
        for attr in ("bill_model", "analysed_model", "product_model",
                     "consolidated_model", "gst_line_model"):
            seen = [getattr(f, attr) for f in FEEDS if getattr(f, attr) is not None]
            with self.subTest(attr=attr):
                self.assertEqual(
                    len(seen), len(set(seen)),
                    f"two feeds were given the same {attr}",
                )
