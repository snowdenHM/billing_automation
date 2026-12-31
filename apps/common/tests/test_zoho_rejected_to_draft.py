"""A file Zoho refuses as a non-bill must be kept in Draft, not vanish.

Correction 23 asked for the file to be stored rather than thrown away,
and put it in Trash. Correction 44 keeps the storing and drops the
trashing: the client asked for refused documents to stay in Draft,
because a document that is not a tax invoice is often still something
they want against the supplier, and hunting for it in Trash was worse
than seeing it in the list.

Screening is a judgement, not a fact. A handwritten bill or a poor scan
reads as "other" often enough that a wrong call has to cost a click
rather than the document.

What must hold, and what this file checks:

* the row exists, is NOT trashed, and carries the reason it is there;
* it is NOT queued for analysis — a refused file must not reach the
  reader;
* it does NOT consume the organisation's upload quota;
* the response still tells the user, and says Draft rather than
  "not uploaded".
"""

import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.module.zoho.models import VendorBill
from apps.organizations.models import Organization, OrgMembership

User = get_user_model()

NOT_A_BILL = {
    "is_bill": False,
    "document_type": "bank_statement",
    "confidence": 0.93,
    "reason": "No invoice number or supplier block found.",
}
A_BILL = {"is_bill": True, "document_type": "invoice", "confidence": 0.97, "reason": ""}

UPLOAD = "apps.module.zoho.views.bill_view_helpers"


def a_file(name="statement.pdf"):
    return SimpleUploadedFile(name, b"%PDF-1.4 not a bill", content_type="application/pdf")


class ZohoRejectedUploadTests(APITestCase):
    """The upload endpoint, driven with the classifier's verdict forced."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            email=f"owner-{uuid.uuid4().hex[:6]}@reject.test", password="x-test-pass-123"
        )
        cls.org = Organization.objects.create(
            name="Reject Org", owner=cls.owner, created_by=cls.owner
        )
        OrgMembership.objects.create(
            organization=cls.org, user=cls.owner, role=OrgMembership.ADMIN
        )

    def setUp(self):
        self.client.force_authenticate(self.owner)
        self.url = reverse("zoho:vendor_bills_upload", args=[self.org.id])

    def post(self, verdict, name="statement.pdf"):
        with patch("apps.common.services.document_classification.classify_document",
                   return_value=verdict), \
             patch(f"{UPLOAD}.record_bills_uploaded") as quota, \
             patch("apps.module.zoho.tasks.enqueue_vendor_bill_analysis"):
            response = self.client.post(
                self.url, {"file": a_file(name), "fileType": "Single Invoice/File"},
                format="multipart",
            )
        return response, quota

    # -- the row ------------------------------------------------------
    def test_a_refused_file_is_kept_in_draft(self):
        response, _ = self.post(NOT_A_BILL)
        self.assertIn(response.status_code, (200, 201, 400), response.data)

        bills = VendorBill.objects.all()
        self.assertEqual(
            bills.count(), 1,
            "the refused file was not stored — there is nothing for the user "
            "to restore if the screening call was wrong",
        )
        bill = bills.first()
        self.assertFalse(
            bill.is_deleted,
            "the refused file was moved to Trash — Correction 44 keeps it "
            "in Draft where its uploader can see it",
        )
        self.assertEqual(bill.status, "Draft")

    def test_the_draft_row_says_why_it_was_not_read(self):
        self.post(NOT_A_BILL)
        bill = VendorBill.objects.first()
        self.assertIn("not a bill", (bill.processing_error or "").lower())
        self.assertIn("draft", (bill.processing_error or "").lower())
        self.assertIn(
            "bank statement", (bill.processing_error or "").lower(),
            "the reason does not name what the file was read as",
        )
        self.assertFalse(bill.is_processing)

    def test_it_is_not_queued_for_analysis(self):
        """A refused file must not reach the reader."""
        with patch("apps.common.services.document_classification.classify_document",
                   return_value=NOT_A_BILL), \
             patch(f"{UPLOAD}.record_bills_uploaded"), \
             patch("apps.module.zoho.tasks.enqueue_vendor_bill_analysis") as task:
            self.client.post(
                self.url, {"file": a_file(), "fileType": "Single Invoice/File"},
                format="multipart",
            )
        self.assertFalse(task.called,
                         "a file refused as a non-bill was still sent to analysis")
        bill = VendorBill.objects.first()
        self.assertFalse(bill.is_processing)
        self.assertIsNone(bill.job_id or None)

    def test_it_does_not_consume_the_upload_quota(self):
        _, quota = self.post(NOT_A_BILL)
        for call in quota.call_args_list:
            self.assertEqual(
                call.args[1] if len(call.args) > 1 else 0, 0,
                "a refused file was counted against the plan's bill quota",
            )

    # -- what the user is told ---------------------------------------
    def test_the_response_tells_the_user_it_is_in_draft(self):
        response, _ = self.post(NOT_A_BILL)
        body = str(response.data).lower()
        self.assertIn("draft", body, response.data)
        self.assertNotIn(
            "not uploaded", body,
            "the message still says the file was not uploaded — it is stored "
            "in Draft now, and the user has to be told where to look",
        )

    def test_it_does_not_show_up_on_the_trash_screen(self):
        """Correction 44: Draft is where it lives, so Trash must be empty."""
        self.post(NOT_A_BILL)
        bill = VendorBill.objects.first()

        listing = self.client.get(reverse("zoho:trash-list", args=[self.org.id]))
        self.assertEqual(listing.status_code, 200, listing.data)
        ids = [str(row.get("id")) for row in (listing.data.get("results") or [])]
        self.assertNotIn(
            str(bill.id), ids,
            "the refused file is in Trash — it is meant to stay in Draft",
        )
