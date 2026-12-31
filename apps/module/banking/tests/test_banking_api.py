"""The Banking endpoints, driven end to end.

Upload a statement, map its columns, analyse it, pick a ledger, queue the
batch, and read the XML the Tally bridge would pull. The service-level
tests next door hold the rules; this holds the wiring.
"""

from decimal import Decimal
from xml.etree import ElementTree as ET

from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.module.banking.models import BankStatement, BankTransaction

from . import pdf_fixtures as pdfs
from .test_banking import BankingFixture, build_statement_xlsx, upload

MAP = {"date": 2, "description": 4, "withdrawal": 5, "deposit": 6}


class BankingApiTests(BankingFixture):
    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _url(self, name, **kwargs):
        return reverse(f"banking:{name}", kwargs={"org_id": self.org.id, **kwargs})

    def test_upload_preview_analyze_update_sync(self):
        # --- upload ---
        response = self.client.post(
            self._url("statements-upload"),
            {"file": upload("icici.xlsx", build_statement_xlsx()),
             "bank_ledger": str(self.icici.id)},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        statement_id = response.data["id"]
        self.assertEqual(response.data["status"], "Draft")

        # --- preview: the header row and a guess at the columns ---
        preview = self.client.get(
            self._url("statement-preview", statement_id=statement_id)
        )
        self.assertEqual(preview.status_code, status.HTTP_200_OK, preview.data)
        self.assertEqual(preview.data["headers"][4], "Transaction Remarks")
        self.assertEqual(len(preview.data["rows"]), 5)
        self.assertEqual(preview.data["column_map_source"], "guessed")

        # --- analyse with the operator's own mapping ---
        analysed = self.client.post(
            self._url("statement-analyze", statement_id=statement_id),
            {"column_map": MAP}, format="json",
        )
        self.assertEqual(analysed.status_code, status.HTTP_200_OK, analysed.data)
        self.assertEqual(analysed.data["created"], 5)
        self.assertEqual(analysed.data["status"], "Analysed")

        # The mapping is now remembered, so the NEXT statement of the same
        # shape is offered it without being asked. Previewing the same
        # statement again would only read the map stored on the statement.
        second = self.client.post(
            self._url("statements-upload"),
            {"file": upload("icici-aug.xlsx", build_statement_xlsx(rows=[
                ["1", "01-08-2026", "01-08-2026", "", "AUGUST ROW",
                 "", "100.00", "100.00"],
            ])), "bank_ledger": str(self.icici.id)},
            format="multipart",
        )
        again = self.client.get(
            self._url("statement-preview", statement_id=second.data["id"])
        )
        self.assertEqual(again.data["column_map_source"], "remembered")
        self.assertEqual(again.data["column_map"], MAP)

        # --- the grid ---
        listed = self.client.get(self._url("transactions-list"))
        self.assertEqual(listed.data["count"], 5)

        transfer = BankTransaction.objects.get(
            organization=self.org, description="TRF TO HDFC CURRENT A/C",
        )
        charges = BankTransaction.objects.get(
            organization=self.org, description="BANK CHARGES GST", row_index=3,
        )

        # --- pick ledgers; the transfer becomes a Contra on its own ---
        patched = self.client.post(
            self._url("transactions-update"),
            {"transactions": [
                {"id": str(transfer.id), "ledger": str(self.hdfc.id)},
                {"id": str(charges.id), "ledger": str(self.charges.id),
                 "enable_gst": True, "gst_rate": "18%",
                 "cgst_ledger": str(self.cgst.id), "sgst_ledger": str(self.sgst.id)},
            ]},
            format="json",
        )
        self.assertEqual(patched.status_code, status.HTTP_200_OK, patched.data)
        transfer.refresh_from_db()
        charges.refresh_from_db()
        self.assertEqual(transfer.voucher_type, "Contra")
        self.assertFalse(transfer.voucher_type_locked)
        # 590 inclusive of 18% -> 500 + 45 + 45, computed server-side.
        self.assertEqual(charges.taxable_value, Decimal("500.00"))
        self.assertEqual((charges.cgst, charges.sgst), (Decimal("45.00"), Decimal("45.00")))

        # --- an operator override is never re-classified away ---
        self.client.post(
            self._url("transactions-update"),
            {"transactions": [{"id": str(transfer.id), "voucher_type": "Payment"}]},
            format="json",
        )
        self.client.post(
            self._url("transactions-update"),
            {"transactions": [{"id": str(transfer.id), "ledger": str(self.hdfc.id)}]},
            format="json",
        )
        transfer.refresh_from_db()
        self.assertEqual(transfer.voucher_type, "Payment")
        self.assertTrue(transfer.voucher_type_locked)

        # --- queue the batch ---
        ready = list(
            BankTransaction.objects.filter(organization=self.org, ledger__isnull=False)
        )
        queued = self.client.post(
            self._url("transactions-sync"),
            {"transaction_ids": [str(t.id) for t in ready]}, format="json",
        )
        self.assertEqual(queued.status_code, status.HTTP_200_OK, queued.data)
        self.assertEqual(queued.data["queued"], len(ready))
        self.assertEqual(queued.data["blocked"], [])

        # --- what the bridge pulls ---
        feed = self.client.get(self._url("transactions-sync-list"))
        self.assertEqual(feed.status_code, status.HTTP_200_OK)
        root = ET.fromstring(feed.content)
        self.assertEqual(root.tag, "data")
        self.assertEqual(len(root.findall("bill")), len(ready))
        for bill in root.findall("bill"):
            self.assertIn(
                bill.findtext("voucher_type"), ("Receipt", "Payment", "Contra"),
            )
            for entry in bill.find("ledgers"):
                self.assertGreater(Decimal(entry.findtext("amount")), 0)
                self.assertIn(entry.findtext("debit_or_credit"), ("debit", "credit"))

        # --- the bridge reports back ---
        one = root.find("bill").findtext("id")
        callback = self.client.post(
            self._url("transactions-tally-status"),
            {one: {"status": True, "message": "Voucher 42 created"}}, format="json",
        )
        self.assertEqual(callback.data["updated"], 1)
        self.assertTrue(BankTransaction.objects.get(id=one).tally_synced)

        # --- a posted row is no longer editable or deletable ---
        self.assertEqual(
            self.client.delete(
                self._url("transaction-delete", transaction_id=one)
            ).status_code,
            status.HTTP_409_CONFLICT,
        )
        self.assertEqual(
            self.client.delete(
                self._url("statement-delete", statement_id=statement_id)
            ).status_code,
            status.HTTP_409_CONFLICT,
        )

    def _uploaded(self):
        response = self.client.post(
            self._url("statements-upload"),
            {"file": upload("icici.xlsx", build_statement_xlsx()),
             "bank_ledger": str(self.icici.id)},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return response.data["id"]

    def test_an_analysed_statement_cannot_be_analysed_again(self):
        statement_id = self._uploaded()
        analyze = self._url("statement-analyze", statement_id=statement_id)
        self.assertEqual(
            self.client.post(analyze, {"column_map": MAP}, format="json").status_code,
            status.HTTP_200_OK,
        )
        again = self.client.post(analyze, {"column_map": MAP}, format="json")
        self.assertEqual(again.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(again.data["error_code"], "STATEMENT_ALREADY_ANALYSED")
        self.assertEqual(
            BankTransaction.objects.filter(statement_id=statement_id).count(), 5,
        )

    def test_an_analysed_statement_can_still_be_deleted(self):
        """A wrongly analysed statement is not a life sentence."""
        statement_id = self._uploaded()
        self.client.post(
            self._url("statement-analyze", statement_id=statement_id),
            {"column_map": MAP}, format="json",
        )
        response = self.client.delete(
            self._url("statement-delete", statement_id=statement_id),
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(
            BankTransaction.objects.filter(statement_id=statement_id).exists(),
        )

    def test_a_statement_with_a_posted_row_cannot_be_deleted(self):
        statement_id = self._uploaded()
        self.client.post(
            self._url("statement-analyze", statement_id=statement_id),
            {"column_map": MAP}, format="json",
        )
        BankTransaction.objects.filter(statement_id=statement_id).update(
            tally_synced=True,
        )
        response = self.client.delete(
            self._url("statement-delete", statement_id=statement_id),
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["error_code"], "STATEMENT_HAS_SYNCED_ROWS")
        self.assertEqual(
            BankTransaction.objects.filter(statement_id=statement_id).count(), 5,
        )

    def test_a_failed_analysis_can_be_retried_and_a_draft_deleted(self):
        statement_id = self._uploaded()
        analyze = self._url("statement-analyze", statement_id=statement_id)
        wrong = self.client.post(analyze, {"column_map": {"date": 2}}, format="json")
        self.assertEqual(wrong.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.client.post(analyze, {"column_map": MAP}, format="json").status_code,
            status.HTTP_200_OK,
        )
        draft = self._uploaded()
        self.assertEqual(
            self.client.delete(self._url("statement-delete", statement_id=draft)).status_code,
            status.HTTP_204_NO_CONTENT,
        )

    def test_the_list_says_who_uploaded_and_when(self):
        self._uploaded()
        listed = self.client.get(self._url("statements-list")).data["results"][0]
        self.assertEqual(listed["uploaded_by_name"], self.user.email)
        self.assertTrue(listed["created_at"])
        self.user.first_name, self.user.last_name = "Asha", "Rao"
        self.user.save()
        listed = self.client.get(self._url("statements-list")).data["results"][0]
        self.assertEqual(listed["uploaded_by_name"], "Asha Rao")
        # The person's account may be gone by the time the list is read.
        BankStatement.objects.update(uploaded_by=None)
        listed = self.client.get(self._url("statements-list")).data["results"][0]
        self.assertIsNone(listed["uploaded_by_name"])

    def test_upload_without_a_bank_account_is_refused(self):
        response = self.client.post(
            self._url("statements-upload"),
            {"file": upload("icici.xlsx", build_statement_xlsx())},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["error_code"], "BANK_LEDGER_REQUIRED")

    def test_reupload_of_the_same_file_is_flagged(self):
        content = build_statement_xlsx()
        for _ in range(2):
            response = self.client.post(
                self._url("statements-upload"),
                {"file": upload("icici.xlsx", content),
                 "bank_ledger": str(self.icici.id)},
                format="multipart",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        second = BankStatement.objects.order_by("-created_at").first()
        self.assertTrue(second.is_duplicate)
        self.assertIn("Same file as", second.duplicate_description)

    def test_a_file_named_pdf_that_is_not_one_is_refused_at_the_door(self):
        response = self.client.post(
            self._url("statements-upload"),
            {"file": upload("statement.pdf", b"<html>Session expired</html>"),
             "bank_ledger": str(self.icici.id)},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["error_code"], "INVALID_FILE")

    def test_an_image_is_still_refused_at_the_door(self):
        response = self.client.post(
            self._url("statements-upload"),
            {"file": upload("statement.png", b"\x89PNG\r\n\x1a\n"),
             "bank_ledger": str(self.icici.id)},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["error_code"], "INVALID_FILE")

    def test_upload_preview_analyze_a_pdf_statement(self):
        response = self.client.post(
            self._url("statements-upload"),
            {"file": upload("icici.pdf", pdfs.whitespace_statement()),
             "bank_ledger": str(self.icici.id)},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        statement_id = response.data["id"]

        preview = self.client.get(
            self._url("statement-preview", statement_id=statement_id)
        )
        self.assertEqual(preview.status_code, status.HTTP_200_OK, preview.data)
        self.assertEqual(preview.data["headers"][0], "Txn Date")
        self.assertEqual(preview.data["column_map"]["withdrawal"], 2)
        self.assertEqual(
            preview.data["rows"][0][1], "NEFT DR-AGGARWAL TRADE LINK-PAYMENT",
        )

        analyze = self.client.post(
            self._url("statement-analyze", statement_id=statement_id),
            {"column_map": preview.data["column_map"]}, format="json",
        )
        self.assertEqual(analyze.status_code, status.HTTP_200_OK, analyze.data)
        self.assertEqual(analyze.data["created"], 4)
        self.assertEqual(analyze.data["status"], "Analysed")

        rows = BankTransaction.objects.filter(
            statement_id=statement_id,
        ).order_by("row_index")
        self.assertEqual(
            [str(r.withdrawal) for r in rows],
            ["5000.00", "0.00", "143193.55", "590.00"],
        )

    def test_analyzing_a_scanned_pdf_returns_a_short_reason(self):
        response = self.client.post(
            self._url("statements-upload"),
            {"file": upload("scan.pdf", pdfs.scanned_statement()),
             "bank_ledger": str(self.icici.id)},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        statement_id = response.data["id"]

        preview = self.client.get(
            self._url("statement-preview", statement_id=statement_id)
        )
        self.assertEqual(preview.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(preview.data["error_code"], "STATEMENT_UNREADABLE")
        self.assertIn("no text", preview.data["message"].lower())

        analyze = self.client.post(
            self._url("statement-analyze", statement_id=statement_id),
            {}, format="json",
        )
        self.assertEqual(analyze.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("no text", analyze.data["message"].lower())

    def test_statement_template_downloads(self):
        response = self.client.get(self._url("statements-template"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("spreadsheetml", response["Content-Type"])

    def test_another_orgs_statement_is_not_visible(self):
        from apps.organizations.models import Organization

        other_user = type(self.user).objects.create_user(
            email="other@tally.test", password="x-test-pass-123",
        )
        other = Organization.objects.create(
            name="Other Co", owner=other_user, created_by=other_user,
        )
        BankStatement.objects.create(
            organization=other, bank_ledger=self.icici,
            file=upload("other.xlsx", build_statement_xlsx()),
        )
        listed = self.client.get(self._url("statements-list"))
        self.assertEqual(listed.data["count"], 0)
