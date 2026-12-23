"""Banking: a PDF statement reads into the same rows an Excel one does.

The claim this file has to defend is that PDF is *one branch*, not a
second import pipeline: ``read_table`` returns the same list-of-rows, and
header detection, the learned column mapping, the row hash and the
voucher classification are the spreadsheet path untouched. So most of
these tests assert on the rows and on the ``BankTransaction`` records,
not on pdfplumber.

The four PDF shapes that break naive parsers each get a test: a ruled
table, a whitespace-aligned one, a two-page statement whose header
repeats, and a row whose description wraps. Plus the one a parser cannot
win: a scan with no text layer, which must say so instead of reporting
zero transactions.
"""

import io
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase

from apps.module.banking.models import (
    BankTransaction, validate_statement_extension,
)
from apps.module.banking.services import pdf_table
from apps.module.banking.services.column_mapper import (
    guess_column_map, header_signature,
)
from apps.module.banking.services.importer import (
    StatementImportError, analyse_statement,
)
from apps.module.banking.services.statement_parser import (
    StatementParseError, _looks_like_header, parse_transactions, read_table,
)

from . import pdf_fixtures as pdfs
from .test_banking import BankingFixture, build_statement_xlsx

#: What every shape in this file must come out as, once parsed.
EXPECTED = [
    ("2026-07-01", "NEFT DR-AGGARWAL TRADE LINK-PAYMENT", "0.00", "5000.00"),
    ("2026-07-02", "UPI/CR/SPECTRUM CUSTOMER/INV", "12500.00", "0.00"),
    ("2026-07-03", "TRF TO HDFC CURRENT A/C", "0.00", "143193.55"),
    ("2026-07-03", "BANK CHARGES GST", "0.00", "590.00"),
]


def _read(content, filename="statement.pdf"):
    return read_table(io.BytesIO(content), filename)


def _transactions(content, filename="statement.pdf"):
    headers, rows = _read(content, filename)
    return headers, parse_transactions(rows, guess_column_map(headers))


def _as_tuples(parsed):
    return [
        (str(t["txn_date"]), t["description"], str(t["deposit"]), str(t["withdrawal"]))
        for t in parsed
    ]


class PdfColumnReconstructionTests(SimpleTestCase):
    """The grid is rebuilt from glyph positions, for every layout."""

    def test_a_ruled_table_reads_into_rows(self):
        headers, parsed = _transactions(pdfs.ruled_statement())
        self.assertEqual(headers[0], "Txn Date")
        self.assertEqual(_as_tuples(parsed), EXPECTED)

    def test_a_whitespace_aligned_table_reads_into_rows(self):
        headers, parsed = _transactions(pdfs.whitespace_statement())
        self.assertEqual(headers[2], "Withdrawal Amt (INR)")
        self.assertEqual(_as_tuples(parsed), EXPECTED)

    def test_a_ruled_page_is_read_by_its_rules_not_by_word_positions(self):
        """The two strategies are both exercised, not just the fallback.

        A ruled page and a whitespace page produce the same rows, so rows
        alone cannot tell which branch ran. Column cut points are only
        derived in the word-position branch, so their absence is the
        observable difference — and the ruled page's text sits at
        coordinates the word branch *could* cluster, which is what makes
        the assertion mean something.
        """
        import pdfplumber

        with pdfplumber.open(io.BytesIO(pdfs.ruled_statement())) as pdf:
            _rows, cuts = pdf_table._page_rows(
                pdf.pages[0], None, _looks_like_header,
            )
        self.assertIsNone(cuts, "a ruled page should not need word clustering")

        with pdfplumber.open(io.BytesIO(pdfs.whitespace_statement())) as pdf:
            _rows, cuts = pdf_table._page_rows(
                pdf.pages[0], None, _looks_like_header,
            )
        self.assertTrue(cuts, "a whitespace page must derive column boundaries")

    def test_indian_grouping_reaches_decimal_from_the_string(self):
        _headers, parsed = _transactions(pdfs.whitespace_statement())
        amount = next(t["withdrawal"] for t in parsed
                      if t["description"].startswith("TRF TO HDFC"))
        self.assertEqual(amount, Decimal("143193.55"))
        self.assertIsInstance(amount, Decimal)

    def test_a_pdf_and_an_excel_of_the_same_statement_agree(self):
        """The point of the shape: one downstream path, same answer."""
        xlsx_headers = [
            "Txn Date", "Transaction Remarks", "Withdrawal Amt (INR)",
            "Deposit Amt (INR)", "Balance (INR)",
        ]
        xlsx = build_statement_xlsx(headers=xlsx_headers, rows=pdfs.ROWS)
        _h1, from_xlsx = _transactions(xlsx, "statement.xlsx")
        _h2, from_pdf = _transactions(pdfs.whitespace_statement())
        self.assertEqual(_as_tuples(from_pdf), _as_tuples(from_xlsx))

    def test_both_formats_share_one_header_signature(self):
        """So a bank mapped from its Excel needs no second answer for its PDF."""
        xlsx_headers = [
            "Txn Date", "Transaction Remarks", "Withdrawal Amt (INR)",
            "Deposit Amt (INR)", "Balance (INR)",
        ]
        xlsx, _ = _read(build_statement_xlsx(headers=xlsx_headers, rows=pdfs.ROWS),
                        "statement.xlsx")
        pdf, _ = _read(pdfs.whitespace_statement())
        self.assertEqual(header_signature(pdf), header_signature(xlsx))


class PdfJunkAndRepetitionTests(SimpleTestCase):
    """Headers repeat, descriptions wrap, pages carry junk."""

    def test_a_repeated_header_is_not_emitted_as_a_transaction(self):
        headers, rows = _read(pdfs.two_page_statement())
        cleaned = [[str(c or "").strip() for c in row] for row in rows]
        self.assertNotIn(headers, cleaned)
        parsed = parse_transactions(rows, guess_column_map(headers))
        self.assertEqual(_as_tuples(parsed), EXPECTED)

    def test_page_two_is_read_even_without_its_own_header(self):
        """Page 1's column boundaries carry over; otherwise page 2 is lost."""
        _headers, parsed = _transactions(
            pdfs.two_page_statement(header_on_page_two=False)
        )
        self.assertEqual(_as_tuples(parsed), EXPECTED)

    def test_a_wrapped_description_joins_the_row_above_it(self):
        _headers, parsed = _transactions(
            pdfs.whitespace_statement(wrapped_after=2)
        )
        self.assertEqual(len(parsed), len(EXPECTED))
        wrapped = next(t for t in parsed if t["description"].startswith("TRF TO HDFC"))
        self.assertEqual(
            wrapped["description"],
            "TRF TO HDFC CURRENT A/C REF 9988776655 BRANCH MUMBAI ANDHERI",
        )
        self.assertEqual(wrapped["withdrawal"], Decimal("143193.55"))

    def test_a_page_footer_is_not_glued_onto_the_row_above_it(self):
        """The narrow continuation rule's reason for being narrow."""
        _headers, parsed = _transactions(pdfs.whitespace_statement())
        self.assertEqual(_as_tuples(parsed), EXPECTED)
        for txn in parsed:
            self.assertNotIn("computer generated", txn["description"])
            self.assertNotIn("Page 1 of", txn["description"])

    def test_a_long_preamble_does_not_hide_the_header(self):
        """More junk lines above the table than read_table scans for."""
        content = pdfs.whitespace_statement(junk_lines=20)
        headers, parsed = _transactions(content)
        self.assertEqual(headers[0], "Txn Date")
        self.assertEqual(_as_tuples(parsed), EXPECTED)


class PdfFailureTests(SimpleTestCase):
    """A PDF we cannot read says why, in one sentence."""

    def test_a_scan_with_no_text_layer_is_refused_with_a_reason(self):
        with self.assertRaises(StatementParseError) as caught:
            _read(pdfs.scanned_statement())
        message = str(caught.exception)
        self.assertIn("no text", message.lower())
        # One sentence, by product rule.
        self.assertLessEqual(message.count("."), 2)

    def test_a_scan_does_not_quietly_produce_zero_rows(self):
        with self.assertRaises(StatementParseError):
            _read(pdfs.scanned_statement())

    def test_a_pdf_with_text_but_no_table_offers_the_template(self):
        content = pdfs.build_pdf([{"texts": [
            (40, 500, 10, "Dear customer, your statement is attached."),
            (40, 480, 10, "Please contact the branch for any discrepancy."),
        ]}])
        with self.assertRaises(StatementParseError) as caught:
            _read(content)
        self.assertIn("template", str(caught.exception).lower())

    def test_a_corrupt_pdf_fails_as_a_parse_error_not_a_stack_trace(self):
        with self.assertRaises(StatementParseError):
            _read(b"%PDF-1.4\nnot really a pdf at all\n")


class StatementExtensionTests(SimpleTestCase):
    """The door: a .pdf that is not a PDF is still refused."""

    def _file(self, name, content):
        return SimpleUploadedFile(name, content, content_type="application/pdf")

    def test_a_real_pdf_is_allowed(self):
        validate_statement_extension(
            self._file("statement.pdf", pdfs.whitespace_statement())
        )

    def test_a_pdf_named_file_that_is_not_a_pdf_is_refused(self):
        with self.assertRaises(ValidationError) as caught:
            validate_statement_extension(
                self._file("statement.pdf", b"<html>Session expired</html>")
            )
        self.assertIn("not a valid PDF", str(caught.exception))

    def test_an_xlsx_named_file_that_is_not_a_zip_is_refused(self):
        with self.assertRaises(ValidationError):
            validate_statement_extension(
                self._file("statement.xlsx", b"%PDF-1.4 actually a pdf")
            )

    def test_an_empty_pdf_is_refused(self):
        with self.assertRaises(ValidationError):
            validate_statement_extension(self._file("statement.pdf", b""))

    def test_an_unsupported_extension_is_still_refused(self):
        with self.assertRaises(ValidationError):
            validate_statement_extension(
                self._file("statement.docx", b"PK\x03\x04")
            )

    def test_validation_leaves_the_stream_readable(self):
        """A consumed stream saves a zero-byte statement."""
        handle = self._file("statement.pdf", pdfs.whitespace_statement())
        validate_statement_extension(handle)
        handle.seek(0)
        self.assertTrue(handle.read(5).startswith(b"%PDF-"))


class PdfImportTests(BankingFixture):
    """End to end: a PDF upload becomes BankTransaction rows."""

    def _statement(self, content, name="icici-statement.pdf"):
        from apps.module.banking.models import BankStatement

        statement = BankStatement.objects.create(
            organization=self.org,
            bank_ledger=self.icici,
            file=SimpleUploadedFile(name, content, content_type="application/pdf"),
            original_filename=name,
        )
        return statement

    def test_analysing_a_pdf_creates_transactions(self):
        statement = self._statement(pdfs.whitespace_statement())
        headers, _rows = _read(pdfs.whitespace_statement())
        result = analyse_statement(statement, guess_column_map(headers))

        self.assertEqual(result["created"], len(EXPECTED))
        rows = list(
            BankTransaction.objects
            .filter(statement=statement)
            .order_by("row_index")
        )
        self.assertEqual(
            [(str(r.txn_date), r.description, str(r.deposit), str(r.withdrawal))
             for r in rows],
            EXPECTED,
        )

    def test_a_pdf_and_its_excel_twin_are_the_same_rows_so_the_second_is_a_duplicate(self):
        """Duplicate protection is by what the movement is, not by format."""
        headers, _rows = _read(pdfs.whitespace_statement())
        column_map = guess_column_map(headers)

        first = self._statement(pdfs.whitespace_statement())
        self.assertEqual(
            analyse_statement(first, column_map)["created"], len(EXPECTED),
        )

        xlsx_headers = [
            "Txn Date", "Transaction Remarks", "Withdrawal Amt (INR)",
            "Deposit Amt (INR)", "Balance (INR)",
        ]
        second = self._statement(
            build_statement_xlsx(headers=xlsx_headers, rows=pdfs.ROWS),
            name="icici-statement.xlsx",
        )
        result = analyse_statement(second, column_map)
        self.assertEqual(result["created"], 0)
        self.assertEqual(result["duplicates"], len(EXPECTED))

    def test_a_pdf_remembers_its_column_mapping_like_an_excel_export(self):
        from apps.module.banking.models import BankColumnMapping

        statement = self._statement(pdfs.whitespace_statement())
        headers, _rows = _read(pdfs.whitespace_statement())
        analyse_statement(statement, guess_column_map(headers))

        remembered = BankColumnMapping.objects.filter(
            organization=self.org, header_signature=header_signature(headers),
        ).first()
        self.assertIsNotNone(remembered)
        self.assertEqual(remembered.column_map.get("withdrawal"), 2)

    def test_analysing_a_scanned_pdf_reports_the_reason(self):
        statement = self._statement(pdfs.scanned_statement(), name="scan.pdf")
        with self.assertRaises(StatementImportError) as caught:
            analyse_statement(statement, {"date": 0, "description": 1, "withdrawal": 2})
        self.assertIn("no text", str(caught.exception).lower())


class WideColumnTests(SimpleTestCase):
    """A narration is wider than the word "Narration" above it.

    The column cuts started life midway between two header labels. A
    header label is usually much narrower than the column beneath it, so
    on a real statement that midpoint lands *inside* the narration, and
    the tail of the payee's name is lopped off into the reference column:

        ['04/07/26', 'NEFT DR-KOTAK0000958-RAMESH', 'TEXTILES N123456789', ...]

    The amount still balances and the voucher still posts, so nothing
    looks wrong — but the narration is what the party matcher reads to
    pre-fill the ledger, and half a name matches nobody.

    A cut now moves into the empty corridor between the two columns,
    which is the only place a separator can honestly sit.
    """

    SIZE = 8
    CHAR = 0.5
    # An HDFC-shaped export: a wide Narration under a short label, a
    # reference column after it, and right-aligned amounts.
    COLUMNS = [
        (40, "Date", False),
        (95, "Narration", False),
        (320, "Chq/Ref No", False),
        (395, "Value Dt", False),
        (455, "Withdrawal Amt.", True),
        (560, "Deposit Amt.", True),
        (660, "Closing Balance", True),
    ]
    ROWS = [
        ["04/07/26", "NEFT DR-KOTAK0000958-RAMESH TEXTILES", "N123456789",
         "04/07/26", "18,750.00", "", "2,31,480.55"],
        ["05/07/26", "UPI-9876543210-PAYMENT FROM DEEPAK", "UPI5567",
         "05/07/26", "", "1,43,193.55", "3,74,674.10"],
    ]

    def _place(self, y, values):
        out = []
        for (x, label, right_aligned), value in zip(self.COLUMNS, values):
            if not value:
                continue
            if right_aligned:
                x += (len(label) - len(str(value))) * self.SIZE * self.CHAR
            out.append((x, y, self.SIZE, str(value)))
        return out

    def _pdf(self):
        texts = self._place(520, [column[1] for column in self.COLUMNS])
        for index, row in enumerate(self.ROWS):
            texts += self._place(520 - 24 * (index + 1), row)
        return pdfs.build_pdf([{"texts": texts, "lines": []}])

    def test_a_narration_wider_than_its_header_is_not_cut_in_half(self):
        headers, rows = _read(self._pdf(), "hdfc.pdf")
        self.assertEqual(len(headers), 7)
        self.assertEqual(
            [row[1] for row in rows],
            ["NEFT DR-KOTAK0000958-RAMESH TEXTILES",
             "UPI-9876543210-PAYMENT FROM DEEPAK"],
        )

    def test_the_column_after_a_wide_one_keeps_its_own_value(self):
        """The tail of the narration must not arrive here either."""
        _headers, rows = _read(self._pdf(), "hdfc.pdf")
        self.assertEqual([row[2] for row in rows], ["N123456789", "UPI5567"])

    def test_right_aligned_amounts_still_land_in_their_own_columns(self):
        """Moving the cuts must not disturb what already worked."""
        _headers, parsed = _transactions(self._pdf(), "hdfc.pdf")
        self.assertEqual(
            _as_tuples(parsed),
            [
                ("2026-07-04", "NEFT DR-KOTAK0000958-RAMESH TEXTILES",
                 "0.00", "18750.00"),
                ("2026-07-05", "UPI-9876543210-PAYMENT FROM DEEPAK",
                 "143193.55", "0.00"),
            ],
        )
