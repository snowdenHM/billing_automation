# apps/module/tally/tasks.py
"""
Background tasks for Tally bill processing using Django-RQ.

Heavy lifting is delegated to ``apps.common.services.tasks`` — this module
only provides the thin Tally-specific orchestrators.
"""
import logging

from rq import get_current_job

from apps.common.services.tasks import (
    build_duplicate_metadata,
    enqueue_bill_processing,
    get_job_status,                   # re-exported for view imports
    mark_processing_done,
    mark_processing_error,
    mark_processing_stage,
    mark_processing_start,
    update_bill_duplicate_fields,
)

from .models import (
    TallyExpenseBill, TallyPaymentBill, TallyReceiptBill, TallySalesBill,
    TallyVendorBill,
)

logger = logging.getLogger(__name__)

# Re-export so existing ``from ..tasks import get_job_status`` still works.
__all__ = [
    "enqueue_vendor_bill_processing",
    "enqueue_expense_bill_processing",
    "enqueue_payment_bill_processing",
    "enqueue_sales_bill_processing",
    "enqueue_receipt_bill_processing",
    "enqueue_pdf_split_vendor",
    "enqueue_pdf_split_expense",
    "enqueue_pdf_split_payment",
    "enqueue_pdf_split_sales",
    "enqueue_pdf_split_receipt",
    "get_job_status",
    "process_vendor_bill_analysis",
    "process_expense_bill_analysis",
    "process_payment_bill_analysis",
    "process_sales_bill_analysis",
    "process_receipt_bill_analysis",
    "split_pdf_bill_vendor",
    "split_pdf_bill_expense",
    "split_pdf_bill_payment",
    "split_pdf_bill_sales",
    "split_pdf_bill_receipt",
    "process_multiple_bills",
]


# ---------------------------------------------------------------------------
# Enqueue helpers
# ---------------------------------------------------------------------------

def enqueue_vendor_bill_processing(bill_id):
    """Enqueue a vendor bill for background processing."""
    return enqueue_bill_processing(process_vendor_bill_analysis, bill_id)


def enqueue_expense_bill_processing(bill_id):
    """Enqueue an expense bill for background processing."""
    return enqueue_bill_processing(process_expense_bill_analysis, bill_id)


def enqueue_payment_bill_processing(bill_id):
    """Enqueue a payment voucher for background processing."""
    return enqueue_bill_processing(process_payment_bill_analysis, bill_id)


def enqueue_sales_bill_processing(bill_id):
    """Enqueue a sales invoice for background processing."""
    return enqueue_bill_processing(process_sales_bill_analysis, bill_id)


def enqueue_receipt_bill_processing(bill_id):
    """Enqueue a receipt voucher for background processing."""
    return enqueue_bill_processing(process_receipt_bill_analysis, bill_id)


def enqueue_pdf_split_vendor(bill_id):
    """Enqueue the page-by-page splitting of a placeholder vendor PDF."""
    return enqueue_bill_processing(split_pdf_bill_vendor, bill_id)


def enqueue_pdf_split_expense(bill_id):
    """Enqueue the page-by-page splitting of a placeholder expense PDF."""
    return enqueue_bill_processing(split_pdf_bill_expense, bill_id)


def enqueue_pdf_split_payment(bill_id):
    """Enqueue the page-by-page splitting of a placeholder payment-voucher PDF."""
    return enqueue_bill_processing(split_pdf_bill_payment, bill_id)


# ---------------------------------------------------------------------------
# PDF split task processors (async — see #14 in the upload audit)
# ---------------------------------------------------------------------------

def _split_pdf_placeholder(bill_id, *, model_class, enqueue_analysis_fn):
    """Render the placeholder's PDF into per-page bills.

    Called by ``django-rq`` from ``enqueue_pdf_split_*``. On success the
    placeholder bill is deleted and one new bill is created per page,
    each individually enqueued for AI analysis (mirrors what the
    inline path used to do — just off the request thread).
    """
    from io import BytesIO

    from apps.common.services.pdf_processing import split_pdf_to_bills

    try:
        placeholder = model_class.objects.get(id=bill_id)
    except model_class.DoesNotExist:
        logger.warning("PDF placeholder %s not found — skipping split", bill_id)
        return

    try:
        placeholder.file.seek(0)
        pdf_bytes = placeholder.file.read()
        # Wrap so ``split_pdf_to_bills`` can call ``.seek(0)`` / ``.read()``.
        buf = BytesIO(pdf_bytes)
        buf.name = placeholder.file.name
        page_bills = split_pdf_to_bills(
            buf,
            placeholder.organization,
            placeholder.file_type,
            placeholder.uploaded_by,
            model_class,
        )
        # Kick off analysis for each new per-page bill.
        for page_bill in page_bills:
            try:
                job = enqueue_analysis_fn(str(page_bill.id))
                page_bill.job_id = job.id
                page_bill.is_processing = True
                page_bill.save(update_fields=["job_id", "is_processing"])
            except Exception as enqueue_err:
                logger.error(
                    "Failed to enqueue analysis for split-page bill %s: %s",
                    page_bill.id, enqueue_err,
                )

        # Placeholder no longer needed — the per-page bills carry the data.
        try:
            placeholder.file.delete(save=False)
        except Exception:
            pass
        placeholder.delete()
        logger.info(
            "PDF split complete for placeholder %s: %d page-bills created",
            bill_id, len(page_bills),
        )
    except Exception as exc:
        logger.exception("PDF split failed for placeholder %s: %s", bill_id, exc)
        placeholder.is_processing = False
        placeholder.processing_error = f"PDF split failed: {exc}"
        placeholder.save(update_fields=["is_processing", "processing_error"])


def split_pdf_bill_vendor(bill_id, **kwargs):
    """RQ entry point: split a placeholder vendor PDF into per-page bills."""
    return _split_pdf_placeholder(
        bill_id,
        model_class=TallyVendorBill,
        enqueue_analysis_fn=enqueue_vendor_bill_processing,
    )


def split_pdf_bill_expense(bill_id, **kwargs):
    """RQ entry point: split a placeholder expense PDF into per-page bills."""
    return _split_pdf_placeholder(
        bill_id,
        model_class=TallyExpenseBill,
        enqueue_analysis_fn=enqueue_expense_bill_processing,
    )


def split_pdf_bill_payment(bill_id, **kwargs):
    """RQ entry point: split a placeholder payment-voucher PDF into per-page bills."""
    return _split_pdf_placeholder(
        bill_id,
        model_class=TallyPaymentBill,
        enqueue_analysis_fn=enqueue_payment_bill_processing,
    )


def enqueue_pdf_split_receipt(bill_id):
    """Enqueue the page-by-page splitting of a placeholder receipt-voucher PDF."""
    return enqueue_bill_processing(split_pdf_bill_receipt, bill_id)


def split_pdf_bill_receipt(bill_id, **kwargs):
    """RQ entry point: split a placeholder receipt-voucher PDF into per-page bills."""
    return _split_pdf_placeholder(
        bill_id,
        model_class=TallyReceiptBill,
        enqueue_analysis_fn=enqueue_receipt_bill_processing,
    )


def enqueue_pdf_split_sales(bill_id):
    """Enqueue the page-by-page splitting of a placeholder sales-invoice PDF."""
    return enqueue_bill_processing(split_pdf_bill_sales, bill_id)


def split_pdf_bill_sales(bill_id, **kwargs):
    """RQ entry point: split a placeholder sales-invoice PDF into per-page bills."""
    return _split_pdf_placeholder(
        bill_id,
        model_class=TallySalesBill,
        enqueue_analysis_fn=enqueue_sales_bill_processing,
    )


# ---------------------------------------------------------------------------
# Task processors
# ---------------------------------------------------------------------------

def _requeue_analysis(model_class):
    """The enqueue function for whichever bill type is being split.

    Looked up by model rather than passed down, so the splitter stays
    free of the module-specific task functions.
    """
    mapping = {
        TallyVendorBill: enqueue_vendor_bill_processing,
        TallyExpenseBill: enqueue_expense_bill_processing,
        TallyPaymentBill: enqueue_payment_bill_processing,
        TallySalesBill: enqueue_sales_bill_processing,
        TallyReceiptBill: enqueue_receipt_bill_processing,
    }
    return mapping[model_class]


def _screen_document_is_bill(bill, bill_type):
    """Return True when ``bill``'s file looks like a bill worth analysing.

    On a refusal the file is moved to Trash with ``processing_error`` set
    to the reason (Correction 23). It used to stay on the voucher list as
    a permanently failed row, which meant every screenshot of a bank
    statement someone uploaded by mistake had to be deleted by hand, and
    until it was it inflated the counts on the dashboard.

    Trash and not a hard delete: the file is still recoverable for the
    retention window, so a genuine bill the classifier got wrong is one
    "Restore" away rather than gone.

    Screening failures (model unreachable, unreadable file) deliberately
    return True — "we could not look" must not block a genuine bill. That
    matches the fail-open contract in apps.common.services.
    document_classification.
    """
    from apps.common.services.document_classification import classify_document

    try:
        bill.file.open('rb')
        try:
            content = bill.file.read()
        finally:
            bill.file.close()
        extension = (bill.file.name or '').lower().rsplit('.', 1)[-1]
        verdict = classify_document(content, extension)
    except Exception as exc:
        logger.warning(
            "Document screening skipped for %s bill %s (%s: %s) — continuing.",
            bill_type, bill.id, type(exc).__name__, exc,
        )
        return True

    if verdict.get('is_bill', True):
        return True

    # Not reusing describe_rejection()'s message here: it reads "...so it
    # was not uploaded", which was true when screening ran at upload time
    # and is misleading now that the file is already stored.
    detected = (verdict.get('document_type') or 'other').replace('_', ' ')
    detail = verdict.get('reason') or ''
    reason = (
        f"This looks like a {detected}, not a bill, so it was not analysed "
        f"and has been moved to Trash. Restore it from there if this was wrong."
    )
    if detail:
        reason = f"{reason}\n{detail}"

    logger.info(
        "[%s] Rejected bill %s — detected as %s (confidence %.2f)",
        bill_type, bill.id, verdict.get('document_type'),
        verdict.get('confidence') or 0.0,
    )
    mark_processing_error(bill, reason)
    # After the error is recorded, not before: the row in Trash should
    # carry the reason it is there.
    try:
        bill.move_to_trash()
    except Exception as exc:  # pragma: no cover - never block on this
        logger.warning(
            "[%s] Could not move rejected bill %s to trash (%s: %s)",
            bill_type, bill.id, type(exc).__name__, exc,
        )
    return False


def _describe(exc):
    """An exception rendered so the message alone identifies it.

    ``f"{exc}"`` alone has cost us a diagnosis already. A client's
    receipt voucher recorded "AI analysis failed: FAILED" — and nothing
    in this codebase raises the bare string "FAILED", so the class that
    did was never found. The message was all we had and it named
    nothing.

    Including the type means the next one reads
    "APIStatusError: FAILED" and says where to look. An exception with
    no message at all stops rendering as an empty string.
    """
    name = type(exc).__name__
    text = str(exc).strip()
    return f"{name}: {text}" if text else name


def _process_tally_bill(bill_id, *, model_class, get_functions, bill_type):
    """
    Generic task body for Tally bill analysis + duplicate check.

    Parameters
    ----------
    model_class : TallyVendorBill or TallyExpenseBill
    get_functions : callable returning (analyze_fn, duplicate_fn)
    bill_type : str – 'vendor' or 'expense' (for logging)
    """
    job = get_current_job()
    try:
        bill = model_class.objects.get(id=bill_id)
        organization = bill.organization
        mark_processing_start(bill)
        logger.info("Starting background analysis for %s bill %s", bill_type, bill_id)

        analyze_fn, duplicate_fn = get_functions()

        # Step -1 — is this one bill, or a stack of them in one file?
        #
        # People scan a pile of shop bills into a single PDF. Read whole it
        # becomes one voucher carrying several vendors' items; split, it
        # becomes the bills it actually is. The decision needs an OCR pass,
        # which is why it lives here and not in the upload request. When it
        # splits, this job is done — each new bill has its own queued.
        from apps.common.services.extraction.batch import maybe_split

        if maybe_split(bill, enqueue_analysis_fn=_requeue_analysis(model_class)):
            return f"Split {bill_type} bill {bill_id} into separate bills"

        # Step 0 — is this even a bill?
        #
        # This screening used to run inside the upload HTTP request, once
        # per file, and it makes an OpenAI vision call. Ten files meant ten
        # sequential model calls while the request (and its open DB
        # transaction) was held — well past the proxy's ~100s patience, so
        # the operator saw a 500 while the server quietly finished and
        # committed anyway. Running it here keeps the upload a plain write.
        #
        # Trade-off: a non-bill now becomes a Draft row before it is
        # refused, instead of being turned away at upload. That row is left
        # in Draft carrying the reason, which the Error badge surfaces, so
        # it is visible and deletable rather than silently dropped.
        mark_processing_stage(bill, "screening")
        if not _screen_document_is_bill(bill, bill_type):
            return f"Rejected {bill_type} bill {bill_id} — not a bill"

        # Step 1 — AI analysis
        mark_processing_stage(bill, "analysing")
        try:
            analyze_fn(bill, organization)
            logger.info("AI analysis completed for %s bill %s", bill_type, bill_id)
        except Exception as exc:
            # exc_info so the traceback reaches the log. Without it the
            # only record of a failure is the message, and a message that
            # names nothing — "FAILED" — leaves nowhere to start.
            logger.error(
                "AI analysis failed for %s bill %s: %s",
                bill_type, bill_id, _describe(exc), exc_info=True,
            )
            mark_processing_error(bill, f"AI analysis failed: {_describe(exc)}")
            return

        # Step 2 — duplicate check
        mark_processing_stage(bill, "duplicate_check")
        try:
            result = duplicate_fn(bill, organization)
            update_bill_duplicate_fields(bill, result, include_url=True)
            logger.info("Duplicate check completed for %s bill %s", bill_type, bill_id)
        except Exception as exc:
            logger.error(
                "Duplicate check failed for %s bill %s: %s",
                bill_type, bill_id, _describe(exc), exc_info=True,
            )
            bill.duplicate_description = f"Duplicate check failed: {exc}"
            bill.save(update_fields=["duplicate_description"])

        mark_processing_done(bill)
        logger.info("Background processing completed for %s bill %s", bill_type, bill_id)
        return f"Successfully processed {bill_type} bill {bill_id}"

    except model_class.DoesNotExist:
        logger.error("%s bill %s not found", bill_type.capitalize(), bill_id)
        raise
    except Exception as exc:
        logger.error(
            "Background processing failed for %s bill %s: %s",
            bill_type, bill_id, _describe(exc), exc_info=True,
        )
        try:
            mark_processing_error(model_class.objects.get(id=bill_id), _describe(exc))
        except Exception:
            pass
        raise


def process_vendor_bill_analysis(bill_id, **kwargs):
    """Background task: AI-analyse a vendor bill, then check duplicates."""
    from .bill_processors import analyze_bill_with_ai, check_duplicate_tally_vendor_bill

    return _process_tally_bill(
        bill_id,
        model_class=TallyVendorBill,
        get_functions=lambda: (analyze_bill_with_ai, check_duplicate_tally_vendor_bill),
        bill_type="vendor",
    )


def process_expense_bill_analysis(bill_id, **kwargs):
    """Background task: AI-analyse an expense bill, then check duplicates."""
    from .bill_processors import analyze_expense_bill_with_ai, check_duplicate_tally_expense_bill

    return _process_tally_bill(
        bill_id,
        model_class=TallyExpenseBill,
        get_functions=lambda: (analyze_expense_bill_with_ai, check_duplicate_tally_expense_bill),
        bill_type="expense",
    )


def process_payment_bill_analysis(bill_id, **kwargs):
    """Background task: AI-analyse a payment voucher, then check duplicates."""
    from .bill_processors import analyze_payment_bill_with_ai, check_duplicate_tally_payment_bill

    return _process_tally_bill(
        bill_id,
        model_class=TallyPaymentBill,
        get_functions=lambda: (analyze_payment_bill_with_ai, check_duplicate_tally_payment_bill),
        bill_type="payment",
    )


def process_receipt_bill_analysis(bill_id, **kwargs):
    """Background task: AI-analyse a receipt voucher, then check duplicates."""
    from .bill_processors import check_duplicate_tally_receipt_bill
    from .views.receipt_bills import analyze_receipt_bill_with_ai

    return _process_tally_bill(
        bill_id,
        model_class=TallyReceiptBill,
        get_functions=lambda: (analyze_receipt_bill_with_ai, check_duplicate_tally_receipt_bill),
        bill_type="receipt",
    )


def process_sales_bill_analysis(bill_id, **kwargs):
    """Background task: AI-analyse a sales invoice, then check duplicates."""
    from .bill_processors import analyze_sales_bill_with_ai, check_duplicate_tally_sales_bill

    return _process_tally_bill(
        bill_id,
        model_class=TallySalesBill,
        get_functions=lambda: (analyze_sales_bill_with_ai, check_duplicate_tally_sales_bill),
        bill_type="sales",
    )


# ---------------------------------------------------------------------------
# Batch helper
# ---------------------------------------------------------------------------

def process_multiple_bills(bill_ids, bill_type="vendor"):
    """Enqueue a batch of bills for background processing."""
    logger.info("Processing batch of %d %s bills", len(bill_ids), bill_type)
    fn = process_vendor_bill_analysis if bill_type == "vendor" else process_expense_bill_analysis
    results = []
    for bill_id in bill_ids:
        try:
            job = enqueue_bill_processing(fn, bill_id)
            results.append(f"Started processing {bill_type} bill {bill_id} — Job ID: {job.id}")
        except Exception as exc:
            logger.error(
                "Failed to start processing %s bill %s: %s",
                bill_type, bill_id, _describe(exc), exc_info=True,
            )
            results.append(f"Failed to start processing {bill_type} bill {bill_id}: {exc}")
    return results