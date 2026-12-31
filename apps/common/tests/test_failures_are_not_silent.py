"""Three handlers that used to swallow a write failure.

Each one left the system claiming work was saved when it was not:

* the fallback consolidated line on Tally sales/purchase verify — built
  from the operator's own payload, lost with a log line and a 200;
* ``_process_tally_bill``'s last-resort ``mark_processing_error`` — a
  bare ``except: pass``, so a bill whose failure could not be recorded
  stayed ``is_processing=True`` with an empty ``processing_error``: still
  analysing, for ever, with nothing anywhere saying why;
* the per-child enqueue after a batch split — the original is deleted
  straight after, so a child nobody queued is the only copy left, sitting
  in Draft with no job and no error, indistinguishable from one waiting
  its turn.
"""

from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.module.tally.models import (
    TallySalesAnalyzedBill, TallySalesConsolidatedProduct,
    TallyVendorAnalyzedBill, TallyVendorBill, TallyVendorConsolidatedProduct,
)
from apps.module.tally.views.sales_bills import update_analyzed_bill_data
from apps.module.tally.views.vendor_bills import (
    update_analyzed_bill_data as update_analyzed_vendor_bill_data,
)
from apps.organizations.models import Organization

User = get_user_model()

# The fallback branch only runs when ``consolidate`` is on, no
# ``consolidate_prod`` array came with the payload, and a line in
# ``products`` looks like the consolidated one.
_FALLBACK_PAYLOAD = {
    "consolidate": True,
    "products": [{
        "item_name": "Consolidated Items",
        "item_details": "Consolidated 3 items: pens, paper, ink",
        "quantity": 1,
        "price": 100,
        "amount": 300,
    }],
}


class _OrgBase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email=f"{cls.__name__.lower()}@silent.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name=f"{cls.__name__} Org", owner=cls.user, created_by=cls.user,
        )


class FallbackConsolidatedLineTests(_OrgBase):

    def test_sales_verify_fails_rather_than_drop_the_line(self):
        bill = TallySalesAnalyzedBill.objects.create(organization=self.org)
        with patch.object(
            TallySalesConsolidatedProduct.objects, "create",
            side_effect=RuntimeError("database said no"),
        ):
            with self.assertRaises(
                Exception,
                msg="the operator's consolidated line was dropped and verify "
                    "answered as though it had saved",
            ):
                update_analyzed_bill_data(bill, dict(_FALLBACK_PAYLOAD), self.org)

    def test_purchase_verify_fails_rather_than_drop_the_line(self):
        bill = TallyVendorAnalyzedBill.objects.create(organization=self.org)
        with patch.object(
            TallyVendorConsolidatedProduct.objects, "create",
            side_effect=RuntimeError("database said no"),
        ):
            with self.assertRaises(
                Exception,
                msg="the operator's consolidated line was dropped and verify "
                    "answered as though it had saved",
            ):
                update_analyzed_vendor_bill_data(
                    bill, dict(_FALLBACK_PAYLOAD), self.org,
                )

    def test_a_good_fallback_payload_still_writes_the_line(self):
        """The guard must not break the write it protects."""
        bill = TallySalesAnalyzedBill.objects.create(organization=self.org)
        update_analyzed_bill_data(bill, dict(_FALLBACK_PAYLOAD), self.org)
        rows = TallySalesConsolidatedProduct.objects.filter(
            sales_bill_analyzed=bill,
        )
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.first().item_name, "Consolidated Items")


class UnrecordableFailureIsLoggedTests(_OrgBase):

    def _bill(self):
        return TallyVendorBill.objects.create(
            organization=self.org, file="bills/x.pdf", status="Draft",
        )

    def test_a_failure_that_cannot_be_recorded_still_names_itself(self):
        from apps.module.tally import tasks

        bill = self._bill()
        with patch.object(
            tasks, "mark_processing_start", side_effect=RuntimeError("boom"),
        ), patch.object(
            tasks, "mark_processing_error",
            side_effect=RuntimeError("cannot write either"),
        ):
            with self.assertLogs("apps.module.tally.tasks", level="ERROR") as logs:
                with self.assertRaises(RuntimeError):
                    tasks.process_vendor_bill_analysis(str(bill.pk))

        self.assertTrue(
            any("Could not record the failure" in line for line in logs.output),
            "the bill is stuck mid-analysis and nothing in the log says why",
        )
        self.assertTrue(
            any("cannot write either" in line for line in logs.output),
            "the swallowed exception never reached the log",
        )


class SplitChildQueueFailureTests(_OrgBase):

    def _bill(self, name):
        return TallyVendorBill.objects.create(
            organization=self.org, bill_munshi_name=name,
            file="bills/stack.pdf", status="Draft",
        )

    def test_a_child_that_could_not_be_queued_carries_the_reason(self):
        from apps.common.services.extraction import batch

        parent = self._bill("stack")
        child = self._bill("stack-part-1")
        groups = [{"pages": [0], "reason": "a"}, {"pages": [1], "reason": "b"}]

        with patch.object(batch, "_pdf_page_count", return_value=(2, b"%PDF")), \
             patch("apps.common.extraction_config.get_extraction_config",
                   return_value=SimpleNamespace(split_batches=True)), \
             patch("apps.common.services.extraction.ocr.ocr_document",
                   return_value=SimpleNamespace(
                       ok=True, error=None,
                       pages=[{"text": "one"}, {"text": "two"}])), \
             patch("apps.common.services.extraction.pages.group_pages",
                   return_value=groups), \
             patch("apps.common.services.pdf_processing.split_pdf_by_groups",
                   return_value=[child]):
            split = batch.maybe_split(
                parent,
                enqueue_analysis_fn=lambda _pk: (_ for _ in ()).throw(
                    RuntimeError("redis is down"),
                ),
            )

        self.assertTrue(split, "the split did not run, so nothing was proved")
        child.refresh_from_db()
        self.assertTrue(
            child.processing_error,
            "the split bill was never queued and carries no sign of it — it "
            "sits in Draft looking like a bill waiting its turn",
        )
        self.assertFalse(child.is_processing)
