# apps/module/tally/views/bill_helpers.py
"""
Shared helper functions for Tally vendor and expense bill views.
Eliminates duplication by parameterizing model/serializer.
"""
import logging

from django.conf import settings
from rest_framework import status
from rest_framework.response import Response

from apps.common.bill_filters import apply_bill_search
from apps.common.models import BillActivity
from apps.common.pagination import DefaultPagination
from apps.common.services.activity import record_activity
from apps.common.utils import get_organization_from_request
from apps.subscriptions.services.quota import (
    quota_denied_response, record_bills_uploaded,
)

logger = logging.getLogger(__name__)


# ============================================================================
# Organization Error Response
# ============================================================================

def org_not_found_response(org_id):
    """Standard 404 response for organization not found / access denied."""
    return Response(
        {
            'error': 'Organization Access Denied',
            'message': f'Organization with ID {org_id} not found or you do not have access to it. '
                       'Please check the organization ID and your permissions.',
            'error_code': 'ORG_NOT_FOUND'
        },
        status=status.HTTP_404_NOT_FOUND
    )


# ============================================================================
# Bills List
# ============================================================================

def bills_list_base(request, org_id, bill_model, serializer_class, include_ownership_filter=True):
    """
    Generic list view for bills.
    
    Args:
        request: DRF request
        org_id: Organization UUID
        bill_model: Model class (TallyVendorBill or TallyExpenseBill)
        serializer_class: Serializer to use for response
        include_ownership_filter: Whether to include ownership filtering (vendor has it, expense doesn't)
    
    Returns:
        Response with paginated bill list
    """
    organization = get_organization_from_request(request, org_id)
    if not organization:
        return org_not_found_response(org_id)

    # Trashed bills are hidden here; they surface only on the Trash page.
    bills = bill_model.objects.alive().filter(organization=organization)

    # Filter by status based on query parameters
    status_param = request.query_params.get('status', '').lower()
    if status_param == 'draft':
        bills = bills.filter(status='Draft')
    elif status_param == 'analysed':
        # Include both Analysed and Verified status bills
        bills = bills.filter(status__in=['Analysed', 'Verified'])
    elif status_param == 'synced':
        bills = bills.filter(status='Synced')

    # Filter by ownership (vendor bills have this extra filter)
    if include_ownership_filter:
        ownership_param = request.query_params.get('ownership', '').lower()
        if ownership_param == 'mine':
            bills = bills.filter(bill_belong_your_org=True)
        elif ownership_param == 'others':
            bills = bills.filter(bill_belong_your_org=False)

    # Free-text search. This runs in the database rather than the browser so
    # it covers every matching bill, not just the page already downloaded.
    bills = apply_bill_search(bills, request.query_params.get('search'))

    # select_related keeps the uploader and organization columns from firing
    # a query per row. ``organization`` is needed because the serializer's
    # ownership fields touch obj.organization on every bill.
    # ``analysed_headers`` is prefetched because the list now shows the
    # bill date, which lives on that row — without it the serializer
    # fires one query per bill on every page.
    # Correction 32: the list reads the party and the line ledgers off
    # the analysed header, so both come along with it rather than firing
    # a query per row. The party is ``vendor`` on the purchase side and
    # ``customer`` on the sales side, so the name is taken from the
    # model rather than assumed — naming a relation a model does not
    # have raises rather than being ignored.
    header_model = None
    header_rel = bill_model._meta.fields_map.get('analysed_headers')
    if header_rel is not None:
        header_model = header_rel.related_model
    header_fields = (
        {f.name for f in header_model._meta.get_fields()} if header_model else set()
    )
    related = ['analysed_headers']
    for party in ('vendor', 'customer'):
        if party in header_fields:
            related.append(f'analysed_headers__{party}')
    if 'products' in header_fields:
        related.append('analysed_headers__products')
        product_model = header_model._meta.fields_map.get('products')
        product_model = product_model.related_model if product_model else None
        product_fields = (
            {f.name for f in product_model._meta.get_fields()}
            if product_model
            else set()
        )
        for ledger_field in ('chart_of_accounts', 'taxes'):
            if ledger_field in product_fields:
                related.append(f'analysed_headers__products__{ledger_field}')
                break

    bills = (
        bills.select_related('uploaded_by', 'organization')
        .prefetch_related(*related)
        .order_by('-created_at')
    )

    # Pagination
    paginator = DefaultPagination()
    page = paginator.paginate_queryset(bills, request)
    if page is not None:
        serializer = serializer_class(page, many=True, context={'request': request})
        return paginator.get_paginated_response(serializer.data)

    serializer = serializer_class(bills, many=True, context={'request': request})
    return Response(serializer.data)


# ============================================================================
# Bill Delete
# ============================================================================

def bill_delete_base(request, org_id, bill_id, bill_model):
    """
    Move a bill to the trash.

    This is what the delete button on every bill list now calls. The row
    and its uploaded file are both left intact so the bill stays fully
    restorable; nothing is destroyed until either an admin deletes it
    permanently from Trash or ``purge_trashed_bills`` collects it after
    the retention window.

    Args:
        request: DRF request
        org_id: Organization UUID
        bill_id: Bill UUID to trash
        bill_model: Model class (TallyVendorBill, TallyExpenseBill or TallyPaymentBill)

    Returns:
        204 No Content on success, 404 if not found
    """
    organization = get_organization_from_request(request, org_id)
    if not organization:
        return org_not_found_response(org_id)

    try:
        # `.alive()` so trashing something already in the trash reads as
        # "not found" rather than silently resetting its retention clock.
        bill = bill_model.objects.alive().get(id=bill_id, organization=organization)
    except bill_model.DoesNotExist:
        return Response(
            {'error': 'Bill not found'},
            status=status.HTTP_404_NOT_FOUND
        )

    # A bill that has actually reached Tally is a posted accounting record
    # and stays put, whatever the client sends.
    from apps.module.tally.trash import trash_blocked_reason

    blocked = trash_blocked_reason(bill)
    if blocked:
        return Response(
            {
                'error': 'Bill cannot be deleted',
                'message': blocked,
                'error_code': 'BILL_ALREADY_SYNCED',
            },
            status=status.HTTP_409_CONFLICT,
        )

    actor = getattr(request, 'user', None)
    bill.move_to_trash(user=actor)
    record_activity(
        bill, BillActivity.Action.TRASHED,
        actor=actor, summary="Moved to Trash",
    )

    return Response(status=status.HTTP_204_NO_CONTENT)


# ============================================================================
# Bill Detail
# ============================================================================

def bill_detail_base(request, org_id, bill_id, bill_model, serializer_class):
    """
    Generic detail view for bills.
    
    Args:
        request: DRF request
        org_id: Organization UUID
        bill_id: Bill UUID
        bill_model: Model class
        serializer_class: Detail serializer to use
    
    Returns:
        Response with bill details
    """
    organization = get_organization_from_request(request, org_id)
    if not organization:
        return org_not_found_response(org_id)

    try:
        bill = bill_model.objects.alive().get(id=bill_id, organization=organization)
    except bill_model.DoesNotExist:
        return Response(
            {'error': 'Bill not found'},
            status=status.HTTP_404_NOT_FOUND
        )

    # Serializer wrapper — a broken analyzed_bill row (stale schema, corrupt
    # analysed_data JSON, deleted FK) used to 500 the whole detail page.
    # Log the trace and return the minimum viable payload so the FE detail
    # screen can still render + let the operator delete/re-analyze.
    import logging as _logging
    _log = _logging.getLogger(__name__)
    try:
        serializer = serializer_class(bill, context={'request': request})
        return Response(serializer.data)
    except Exception as exc:
        _log.exception(
            "bill_detail_base serialize failed for bill %s (org %s): %s",
            bill_id, org_id, exc,
        )
        return Response(
            {
                'id': str(bill.id),
                'bill_munshi_name': getattr(bill, 'bill_munshi_name', ''),
                'status': getattr(bill, 'status', ''),
                'file': getattr(bill, 'file', None) and str(bill.file),
                'analyzed_bill': None,
                'error': str(exc),
                'error_code': 'BILL_DETAIL_SERIALIZE_FAILED',
            },
            status=status.HTTP_200_OK,
        )


# ============================================================================
# Processing Status
# ============================================================================

def bill_processing_status_base(request, org_id, bill_id, bill_model, bill_type_name=""):
    """
    Get processing status for a bill with job status info.
    
    Args:
        request: DRF request
        org_id: Organization UUID  
        bill_id: Bill UUID
        bill_model: Bill model class
        bill_type_name: Name for error messages (e.g., "Vendor", "Expense")
    
    Returns:
        Response with processing status, duplicate info, and job status
    """
    organization = get_organization_from_request(request, org_id)
    if not organization:
        return Response({
            'error': 'Organization not found',
            'message': f'Organization with ID {org_id} not found or access denied.'
        }, status=status.HTTP_404_NOT_FOUND)

    try:
        bill = bill_model.objects.alive().get(id=bill_id, organization=organization)

        status_data = {
            'bill_id': str(bill.id),
            'bill_name': bill.bill_munshi_name,
            'is_processing': bill.is_processing,
            'processing_error': bill.processing_error,
            'status': bill.status,
            'is_duplicate': bill.is_duplicate,
            'duplicate_description': bill.duplicate_description,
            'duplicate_score': bill.duplicate_score,
            'duplicate_matched_bills': bill.duplicate_matched_bills
        }
        
        # Get job status if job_id exists
        if bill.job_id:
            from ..tasks import get_job_status
            job_status = get_job_status(bill.job_id)
            if job_status:
                status_data['job_status'] = job_status
            else:
                status_data['job_status'] = {'status': 'unknown', 'message': 'Job status unavailable'}
        
        return Response(status_data)
        
    except bill_model.DoesNotExist:
        return Response({
            'error': 'Bill not found',
            'message': f'{bill_type_name} bill with ID {bill_id} not found in organization {org_id}.'
        }, status=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        logger.error(f"Error checking {bill_type_name.lower()} bill processing status: {str(e)}")
        return Response({
            'error': 'Status check failed',
            'message': str(e)
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ============================================================================
# Bills by Status
# ============================================================================

def bills_by_status_base(request, org_id, bill_model, serializer_class):
    """
    Get bills filtered by status query param.
    
    Args:
        request: DRF request with 'status' query param
        org_id: Organization UUID
        bill_model: Model class
        serializer_class: Serializer for bill list
    
    Returns:
        Response with filtered bills
    """
    organization = get_organization_from_request(request, org_id)
    if not organization:
        return org_not_found_response(org_id)

    bills = bill_model.objects.alive().filter(organization=organization)

    status_param = request.query_params.get('status', '').strip()
    if status_param:
        bills = bills.filter(status=status_param)
    
    bills = bills.order_by('-created_at')

    paginator = DefaultPagination()
    page = paginator.paginate_queryset(bills, request)
    if page is not None:
        serializer = serializer_class(page, many=True, context={'request': request})
        return paginator.get_paginated_response(serializer.data)

    serializer = serializer_class(bills, many=True, context={'request': request})
    return Response(serializer.data)


# ============================================================================
# Bill Upload
# ============================================================================

def bills_upload_base(
    request,
    org_id,
    bill_model,
    upload_serializer_class,
    response_serializer_class,
    pdf_split_func,
    enqueue_func,
    bill_type_label="",
    pdf_split_task_fn=None,
):
    """
    Generic upload handler for bills.
    
    Args:
        request: DRF request
        org_id: Organization UUID
        bill_model: Model class (TallyVendorBill or TallyExpenseBill)
        upload_serializer_class: Serializer for upload validation
        response_serializer_class: Serializer for response
        pdf_split_func: Function to split PDFs
        enqueue_func: Function to enqueue background processing
        bill_type_label: Label for log messages (e.g., "vendor", "expense")
    
    Returns:
        Response with created bills
    """
    # Handle both single file and multiple files seamlessly
    files_data = []

    if 'files' in request.data:
        files_data = request.data.getlist('files') if hasattr(request.data, 'getlist') else request.data.get('files', [])
        if not isinstance(files_data, list):
            files_data = [files_data] if files_data else []
    elif 'file' in request.data:
        single_file = request.data.get('file')
        if single_file:
            files_data = [single_file]

    # Accept BOTH ``file_type`` (backend canonical) and ``fileType``
    # (what the current React modal sends). Without the camelCase
    # fallback, the Tally upload path silently defaulted every request
    # to SINGLE — see #5 in the upload audit.
    incoming_file_type = (
        request.data.get('file_type')
        or request.data.get('fileType')
        or bill_model.BillType.SINGLE
    )
    serializer_data = {
        'files': files_data,
        'file_type': incoming_file_type,
    }

    serializer = upload_serializer_class(data=serializer_data)
    if not serializer.is_valid():
        return Response({
            'error': 'Invalid Upload Data',
            'message': f'The uploaded {bill_type_label} file data is invalid. Please check file format and size requirements.',
            'details': serializer.errors,
            'error_code': 'INVALID_UPLOAD_DATA'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    organization = get_organization_from_request(request, org_id)
    if not organization:
        return org_not_found_response(org_id)

    files = serializer.validated_data['files']
    file_type = serializer.validated_data['file_type']
    created_bills = []

    if not files:
        return Response({
            'error': 'No Files Provided',
            'message': f'At least one {bill_type_label} file must be provided for upload.',
            'error_code': 'NO_FILES_PROVIDED'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    # ------------------------------------------------------------------
    # Per-request limits.
    #
    # These are enforced here because Django does not enforce them for us:
    # DATA_UPLOAD_MAX_MEMORY_SIZE ignores uploaded file bytes entirely (the
    # running total is only incremented for ordinary form fields), so the
    # only limit that previously applied to a bulk upload was the 25 MB
    # PER FILE check. A ten-file, 240 MB batch sailed through and then
    # timed out mid-request.
    #
    # Rejecting the whole batch rather than trimming it keeps the outcome
    # predictable: the operator re-sends a smaller selection instead of
    # guessing which files silently did not make it.
    # ------------------------------------------------------------------
    max_files = getattr(settings, 'BILL_MAX_UPLOAD_FILES', 15)
    if len(files) > max_files:
        return Response({
            'error': 'Too Many Files',
            'message': (
                f'You selected {len(files)} files. Please upload at most '
                f'{max_files} at a time — split the batch and try again.'
            ),
            'error_code': 'TOO_MANY_FILES',
            'details': {'file_count': len(files), 'max_files': max_files},
        }, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)

    total_bytes = sum(getattr(f, 'size', 0) or 0 for f in files)
    max_total = getattr(settings, 'BILL_MAX_UPLOAD_TOTAL_BYTES', 60 * 1024 * 1024)
    if total_bytes > max_total:
        _mb = lambda b: round(b / (1024 * 1024), 1)  # noqa: E731
        return Response({
            'error': 'Upload Too Large',
            'message': (
                f'These {len(files)} files total {_mb(total_bytes)} MB. The '
                f'limit for one upload is {_mb(max_total)} MB — split the '
                f'batch and try again.'
            ),
            'error_code': 'UPLOAD_TOTAL_TOO_LARGE',
            'details': {
                'total_bytes': total_bytes,
                'total_mb': _mb(total_bytes),
                'max_total_bytes': max_total,
                'max_total_mb': _mb(max_total),
                'file_count': len(files),
            },
        }, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)

    # Subscription bill quota. Checked here — after the cheap shape and
    # size checks, before anything is written — so a refusal costs nothing
    # and leaves no half-uploaded batch behind. The whole batch is refused
    # when it would cross the limit, for the same reason the file-count
    # limit above refuses the batch rather than trimming it.
    quota_denied = quota_denied_response(organization, len(files))
    if quota_denied is not None:
        logger.info(
            "Refused %s upload of %s file(s) for organisation %s: %s",
            bill_type_label, len(files), organization.id,
            quota_denied.data.get("error_code"),
        )
        return quota_denied

    # Track file paths written to storage inside the atomic block so we
    # can delete them if the transaction rolls back. Django's ``FileField``
    # writes the file to disk during ``.save()`` — BEFORE the atomic
    # commits — so a rollback leaves orphan files on the filesystem.
    # This list is consulted only in the ``except`` branch below.
    uploaded_file_paths = []
    # Bill ids created via the async PDF path — these are placeholders
    # whose analysis is triggered by the split task after per-page
    # rendering, so the after-commit callback must SKIP them.
    async_pdf_bill_ids = set()
    # Bills stored but deliberately left unanalysed — exact duplicates.
    # Same role as ``async_pdf_bill_ids``: the enqueue step skips them.
    skipped_analysis_bill_ids = set()

    try:
        from django.core.files.storage import default_storage
        from django.db import transaction

        with transaction.atomic():
            upload_warnings = []
            # Kept (and kept in the response) for shape compatibility with
            # the frontend's uploadFeedback helper. It stays empty now that
            # screening moved to the background job — a file that turns out
            # not to be a bill surfaces later via the Error badge on its
            # Draft row rather than being refused at upload.
            rejected_files = []

            from apps.common.services.content_hash import (
                compute_file_hash, find_hash_duplicate,
            )

            for uploaded_file in files:
                file_extension = uploaded_file.name.lower().split('.')[-1]

                # Check for potential duplicates
                upload_warnings.extend(
                    _check_file_duplicates(uploaded_file, organization, bill_model, bill_type_label)
                )

                # Exact-duplicate short-circuit via SHA-256 content hash
                # (see #8 in the upload audit). If a bill with the same
                # bytes already exists in this org, mark the incoming file
                # as duplicate warning and skip re-analysis.
                content_hash = compute_file_hash(uploaded_file)
                existing_hash_dup = find_hash_duplicate(
                    bill_model, organization, content_hash,
                )
                if existing_hash_dup:
                    upload_warnings.append({
                        'file_name': uploaded_file.name,
                        'warning_type': 'exact_duplicate',
                        'existing_bill_id': str(existing_hash_dup.id),
                        'existing_bill_name': getattr(
                            existing_hash_dup, 'bill_munshi_name', None,
                        ) or getattr(existing_hash_dup, 'billmunshiName', None),
                        'message': (
                            f"'{uploaded_file.name}' is byte-for-byte "
                            f"identical to a previously uploaded bill; "
                            f"skipping re-analysis."
                        ),
                    })
                    logger.info(
                        "Exact-duplicate detected for %s (hash=%s) — "
                        "stored in Draft, not analysed",
                        uploaded_file.name, content_hash[:12],
                    )
                    # Correction 44: the file used to be dropped here, so
                    # the operator saw a warning and no row — which read as
                    # "the upload failed" and had them hunting for a bill
                    # that was never stored. It is kept in Draft now, with
                    # the reason on it, and simply not analysed: no model
                    # call is spent on bytes already read once, and the
                    # operator can delete it or press Retry themselves.
                    duplicate_bill = bill_model.objects.create(
                        file=uploaded_file,
                        file_type=file_type,
                        organization=organization,
                        uploaded_by=request.user,
                        content_hash=content_hash,
                        processing_error=(
                            "Duplicate of a bill already uploaded — "
                            "left in Draft, not analysed."
                        ),
                    )
                    if duplicate_bill.file:
                        uploaded_file_paths.append(duplicate_bill.file.name)
                    created_bills.append(duplicate_bill)
                    skipped_analysis_bill_ids.add(str(duplicate_bill.id))
                    continue

                # NOTE: document screening (is this actually a bill?) used
                # to run here. It makes an OpenAI vision call per file, so a
                # ten-file batch meant ten sequential model calls inside this
                # request AND inside the open transaction below — minutes of
                # wall clock, well past the proxy's ~100s patience. The
                # operator got a 500 while the server quietly finished and
                # committed, which is why files appeared "already uploaded"
                # on the retry.
                #
                # It now runs as the first step of the background analysis
                # job (_screen_document_is_bill in tasks.py), so this request
                # stays a plain write. A refused file is left in Draft with
                # the reason on ``processing_error`` instead of being turned
                # away here.

                # Handle PDF splitting for MULTI type. When an async task
                # function is supplied (#14 in the upload audit), persist
                # the PDF as a placeholder bill and let RQ do the page
                # rendering — otherwise fall back to the sync splitter.
                if file_type == bill_model.BillType.MULTI and file_extension == 'pdf':
                    if pdf_split_task_fn is not None:
                        from apps.common.services.pdf_processing import (
                            enqueue_pdf_split_async,
                        )
                        pdf_bills = enqueue_pdf_split_async(
                            uploaded_file,
                            organization,
                            file_type,
                            request.user,
                            bill_model,
                            pdf_split_task_fn,
                        )
                    else:
                        pdf_bills = pdf_split_func(
                            uploaded_file, organization, file_type, request.user,
                        )
                    for pdf_bill in pdf_bills:
                        if pdf_bill.file:
                            uploaded_file_paths.append(pdf_bill.file.name)
                        if pdf_split_task_fn is not None:
                            async_pdf_bill_ids.add(str(pdf_bill.id))
                            # Placeholder carries the container-PDF hash;
                            # per-page bills get their own hash from the
                            # split task.
                            pdf_bill.content_hash = content_hash
                            pdf_bill.save(update_fields=["content_hash"])
                    created_bills.extend(pdf_bills)
                else:
                    bill = bill_model.objects.create(
                        file=uploaded_file,
                        file_type=file_type,
                        organization=organization,
                        uploaded_by=request.user,
                        content_hash=content_hash,
                    )
                    if bill.file:
                        uploaded_file_paths.append(bill.file.name)
                    created_bills.append(bill)

            # Enqueue RQ jobs via ``transaction.on_commit`` so they fire
            # ONLY if the surrounding transaction actually commits — a
            # rollback silently discards the pending callbacks and no
            # ghost jobs are queued for non-existent bill rows (#9 in
            # the upload audit).
            for created in created_bills:
                record_activity(
                    created, BillActivity.Action.UPLOADED,
                    actor=request.user,
                    summary=f"Uploaded {getattr(created.file, 'name', '') .rsplit('/', 1)[-1]}"[:255],
                    organization=organization,
                    metadata={"file_type": getattr(created, "file_type", "")},
                )

            # Inside the atomic block: a rollback must un-count these
            # bills along with the rows themselves.
            # Duplicates are stored but never read, so they must not
            # spend a bill off the organisation's plan.
            record_bills_uploaded(
                organization,
                len(created_bills) - len(skipped_analysis_bill_ids),
            )

            bill_ids_to_enqueue = [
                str(b.id) for b in created_bills
                if str(b.id) not in async_pdf_bill_ids
                and str(b.id) not in skipped_analysis_bill_ids
            ]

            def _enqueue_after_commit():
                for bill_id in bill_ids_to_enqueue:
                    try:
                        job = enqueue_func(bill_id)
                        bill_model.objects.filter(id=bill_id).update(
                            job_id=job.id,
                            is_processing=True,
                        )
                        logger.info(
                            "Queued %s bill %s (job=%s) after commit",
                            bill_type_label, bill_id, job.id,
                        )
                    except Exception as enqueue_err:
                        # Redis down / RQ crash mid-enqueue. The row used to
                        # be left in Draft with no job, no is_processing and
                        # no processing_error — indistinguishable from a bill
                        # waiting its turn, so it sat there forever and the
                        # operator had no way to know. Record the reason so
                        # the Error badge shows it and Analyse becomes a
                        # Retry the user can actually act on.
                        logger.error(
                            "Failed to enqueue %s bill %s: %s",
                            bill_type_label, bill_id, enqueue_err,
                        )
                        try:
                            bill_model.objects.filter(id=bill_id).update(
                                is_processing=False,
                                processing_error=(
                                    "Could not start analysis — the background "
                                    "queue was unreachable. Press Retry to try "
                                    "again."
                                ),
                            )
                        except Exception:
                            logger.exception(
                                "Could not record enqueue failure for %s bill %s",
                                bill_type_label, bill_id,
                            )

            transaction.on_commit(_enqueue_after_commit)

        # Response reports the bills as ``queued`` — actual job_ids are
        # populated post-commit; the frontend polls the status endpoint
        # to see when the analysis is done.
        job_results = [
            {
                'bill_id': str(bill.id),
                'bill_name': bill.bill_munshi_name,
                'job_id': None,          # set post-commit by the callback
                'status': 'queued_for_processing',
            }
            for bill in created_bills
        ]

        # Nothing survived screening — say so rather than reporting success
        # with zero bills.
        if rejected_files and not created_bills:
            return Response({
                'error': 'No Bills Uploaded',
                'detail': 'None of the uploaded files look like bills or invoices.',
                'rejected_files': rejected_files,
                'files_rejected': len(rejected_files),
            }, status=status.HTTP_400_BAD_REQUEST)

        response_serializer = response_serializer_class(created_bills, many=True, context={'request': request})

        accepted = len(files) - len(rejected_files)
        response_data = {
            'message': f'Successfully uploaded {accepted} file(s) and created {len(created_bills)} {bill_type_label} bill(s). Processing started in background.',
            'files_uploaded': accepted,
            'bills_created': len(created_bills),
            'bills': response_serializer.data,
            'processing_jobs': job_results,
            'note': 'Bills are being processed in the background. Use the bill status endpoint to check progress.'
        }

        if rejected_files:
            response_data['rejected_files'] = rejected_files
            response_data['files_rejected'] = len(rejected_files)
            response_data['rejection_message'] = (
                f"{len(rejected_files)} file(s) were not bills."
            )

        if upload_warnings:
            response_data['upload_warnings'] = upload_warnings
            response_data['warning_message'] = f"{len(upload_warnings)} file(s) may be duplicates"

        return Response(response_data, status=status.HTTP_201_CREATED)

    except Exception as e:
        logger.error(f"Error uploading {bill_type_label} bills: {str(e)}")
        # The atomic block rolled back — DB rows are gone but the
        # FileField already wrote the underlying files to storage.
        # Delete any orphans so /media/bills/ doesn't accumulate
        # unowned uploads (see #10 in the audit).
        try:
            from django.core.files.storage import default_storage
            for path in uploaded_file_paths:
                try:
                    if default_storage.exists(path):
                        default_storage.delete(path)
                        logger.info("Cleaned up orphan upload after rollback: %s", path)
                except Exception as cleanup_err:
                    logger.warning(
                        "Failed to delete orphan upload %s: %s", path, cleanup_err,
                    )
        except Exception:
            pass

        return Response({
            'error': f'{bill_type_label.title()} File Upload Processing Failed',
            'message': 'There was an error processing the uploaded files.',
            'details': str(e),
            'error_code': 'UPLOAD_PROCESSING_FAILED'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def _check_file_duplicates(uploaded_file, organization, bill_model, bill_type_label=""):
    """Check for potential file-level duplicates.

    Historical shape: also matched on basename (filename minus extension)
    and file-size within 5%. Both produced constant false positives —
    phone photos of different bills routinely share a name pattern
    (``IMG_20240115_113045.jpg``) or land within a 5% size window, and
    the FE surfaced the flag as if the two invoices were the same bill.
    Kept only the hard signal: byte-for-byte identical filename. The
    real dedup (byte-identical file content) is handled separately by
    ``compute_file_hash`` in the caller.
    """
    warnings = []

    uploaded_filename = uploaded_file.name.lower()

    # Match in the database, not in Python.
    #
    # This used to pull EVERY non-draft bill in the organisation into
    # memory and compare basenames in a loop — once per uploaded file. On
    # a workspace with a few thousand bills that is a full table scan plus
    # full model instantiation per file, and it ran inside the upload
    # request while the modal sat spinning.
    #
    # Files are stored as ``bills/<org_id>/<name>``, so matching on the
    # path ending in ``/<name>`` finds the same rows. ``iendswith`` cannot
    # use an index (leading wildcard), but it still filters server-side and
    # returns the handful of matches instead of the whole table. Only the
    # three fields the warning actually needs are fetched.
    potential_duplicates = [
        {
            'bill': existing_bill,
            'match_type': 'exact_filename',
            'reason': 'Same filename detected',
        }
        for existing_bill in bill_model.objects.alive().filter(
            organization=organization,
            file__isnull=False,
        ).exclude(
            status=bill_model.BillStatus.DRAFT,
        ).filter(
            file__iendswith=f'/{uploaded_filename}',
        ).only('id', 'bill_munshi_name', 'file')[:3]
    ]

    if potential_duplicates:
        warnings.append({
            'uploaded_file': uploaded_file.name,
            'potential_duplicates': len(potential_duplicates),
            'warning': (
                f'File "{uploaded_file.name}" has the same filename as an '
                f'existing {bill_type_label} bill in this workspace.'
            ),
            'existing_bills': [
                {
                    'bill_name': dup['bill'].bill_munshi_name,
                    'bill_id': str(dup['bill'].id),
                    'match_type': dup['match_type'],
                    'reason': dup['reason'],
                } for dup in potential_duplicates[:3]
            ],
        })

    return warnings


# ============================================================================
# Bill Analyze
# ============================================================================

def bill_analyze_base(
    request,
    org_id,
    bill_model,
    analyzed_bill_model,
    analysis_request_serializer,
    analyzed_bill_serializer,
    process_analysis_func,
    process_existing_analysis_func,
    bill_type_label="",
):
    """
    Generic analyze handler for bills.
    
    Args:
        request: DRF request
        org_id: Organization UUID
        bill_model: Bill model class
        analyzed_bill_model: AnalyzedBill model class
        analysis_request_serializer: Request serializer
        analyzed_bill_serializer: Response serializer
        process_analysis_func: Function to process raw analysis data
        process_existing_analysis_func: Function to process existing analysis
        bill_type_label: Label for messages
    
    Returns:
        Response with analysis results
    """
    serializer = analysis_request_serializer(data=request.data)
    if not serializer.is_valid():
        return Response({
            'error': 'Invalid Analysis Request',
            'message': f'The {bill_type_label} bill analysis request data is invalid.',
            'details': serializer.errors,
            'error_code': 'INVALID_ANALYSIS_REQUEST'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    bill_id = serializer.validated_data['bill_id']
    organization = get_organization_from_request(request, org_id)

    try:
        bill = bill_model.objects.alive().get(id=bill_id, organization=organization)
    except bill_model.DoesNotExist:
        return Response(
            {'error': f'{bill_type_label.title()} bill not found'},
            status=status.HTTP_404_NOT_FOUND
        )

    # Check if already analyzed
    existing_analyzed = analyzed_bill_model.objects.filter(selected_bill=bill).first()
    if existing_analyzed:
        serializer = analyzed_bill_serializer(existing_analyzed)
        return Response({
            'message': f'{bill_type_label.title()} bill already analyzed',
            'analyzed_bill': serializer.data
        })

    # Check if analysed_data exists in the bill
    if not bill.analysed_data:
        return Response({
            'error': 'Analysis Data Not Available',
            'message': f'No analysis data found for this {bill_type_label} bill. Please wait for processing to complete.',
            'error_code': 'NO_ANALYSIS_DATA'
        }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    try:
        analyzed_bill = process_existing_analysis_func(bill, bill.analysed_data, organization)
        
        bill.status = bill_model.BillStatus.ANALYSED
        bill.save(update_fields=['status'])
        
        response_serializer = analyzed_bill_serializer(analyzed_bill)
        return Response({
            'message': f'{bill_type_label.title()} bill analyzed successfully',
            'analyzed_bill': response_serializer.data
        })

    except Exception as e:
        logger.error(f"Error analyzing {bill_type_label} bill: {str(e)}")
        return Response({
            'error': 'Analysis Processing Failed',
            'message': f'Error processing {bill_type_label} bill analysis.',
            'details': str(e),
            'error_code': 'ANALYSIS_PROCESSING_FAILED'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
