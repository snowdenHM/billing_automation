# apps/module/zoho/views/bill_view_helpers.py
"""
Shared helper functions for Zoho expense and journal bill views.
Eliminates duplication by parameterizing model / serializer / label.
"""

import logging
import os

from django.core.files.storage import default_storage
from django.db import transaction
from rest_framework import status
from rest_framework.response import Response

from apps.common.bill_filters import apply_bill_search
from apps.common.pagination import DefaultPagination
from apps.common.utils import get_organization_from_request
from apps.common.models import BillActivity
from apps.common.services.activity import record_activity
from apps.common.services.duplicate_detection import update_bill_duplicate_metadata
from apps.subscriptions.services.quota import (
    quota_denied_response, record_bills_uploaded,
)

logger = logging.getLogger(__name__)


# ============================================================================
# Bills List
# ============================================================================

def zoho_bills_list_base(request, org_id, *, bill_model, list_serializer):
    """
    Generic list view for Zoho bills.

    Args:
        request: DRF request
        org_id: Organization UUID
        bill_model: ExpenseBill or JournalBill
        list_serializer: ZohoExpenseBillSerializer or ZohoJournalBillSerializer
    """
    organization = get_organization_from_request(request, org_id=org_id)
    if not organization:
        return Response({"detail": "Organization not found"}, status=status.HTTP_404_NOT_FOUND)

    # `.alive()` — a bill in the trash must not appear on any list.
    bills = bill_model.objects.alive().filter(organization=organization)

    status_param = request.query_params.get('status', '').lower()
    if status_param == 'draft':
        bills = bills.filter(status='Draft')
    elif status_param == 'analysed':
        bills = bills.filter(status__in=['Analysed', 'Verified'])
    elif status_param == 'synced':
        bills = bills.filter(status='Synced')

    # Free-text search runs in the database so it covers every matching
    # bill, not just the page already downloaded. Zoho names the document
    # field in camelCase.
    bills = apply_bill_search(
        bills, request.query_params.get('search'), name_field='billmunshiName'
    )

    bills = bills.select_related('uploaded_by', 'organization').order_by('-created_at')

    paginator = DefaultPagination()
    paginated_bills = paginator.paginate_queryset(bills, request)

    if paginated_bills is not None:
        serializer = list_serializer(paginated_bills, many=True)
        return paginator.get_paginated_response(serializer.data)

    serializer = list_serializer(bills, many=True)
    return Response({"results": serializer.data})


# ============================================================================
# Bills Upload
# ============================================================================

def zoho_bills_upload_base(
    request, org_id, *,
    bill_model, list_serializer, upload_serializer,
    label,
    split_pdf_fn,
    # Legacy sync-mode-only args — pass ``None`` (default) when using the
    # async ``enqueue_analysis_fn`` path (recommended for new callers).
    check_duplicate_fn=None,
    analyze_fn=None,
    create_objects_fn=None,
    enqueue_analysis_fn=None,
    pdf_split_task_fn=None,
):
    """
    Generic upload view for Zoho bills (handles single + multi upload, PDF split,
    auto-analysis, and duplicate detection).

    Args:
        request: DRF request
        org_id: Organization UUID
        bill_model: ExpenseBill or JournalBill
        list_serializer: Serializer for response (many=True)
        upload_serializer: Upload validation serializer
        label: 'Expense' or 'journal' — used in log messages
        check_duplicate_fn: callable(bill, org) -> (is_dup, dups, max_sim)
        split_pdf_fn: callable(pdf_file, org, file_type, uploaded_by) -> [bills]
        analyze_fn: callable(file_content, file_extension) -> analyzed_data
        create_objects_fn: callable(bill, analyzed_data, org) -> zoho_bill
        enqueue_analysis_fn: Optional callable(bill_id, org_id) -> job (for background processing)
    """
    tag = label.upper()

    files_data = []
    logger.debug(f"[{tag} DEBUG] Request data keys: {list(request.data.keys())}")

    if 'files' in request.data:
        files_data = (
            request.data.getlist('files')
            if hasattr(request.data, 'getlist')
            else request.data.get('files', [])
        )
        if not isinstance(files_data, list):
            files_data = [files_data] if files_data else []
        logger.debug(f"[{tag} DEBUG] Found 'files' field with {len(files_data)} file(s)")
    elif 'file' in request.data:
        single_file = request.data.get('file')
        if single_file:
            files_data = [single_file]
        logger.debug(f"[{tag} DEBUG] Found 'file' field with {len(files_data)} file(s)")

    logger.debug(f"[{tag} DEBUG] Total files collected: {len(files_data)}")

    for i, f in enumerate(files_data):
        logger.debug(
            f"[{tag} DEBUG] File {i + 1}: "
            f"{getattr(f, 'name', 'Unknown')} - Size: {getattr(f, 'size', 'Unknown')}"
        )

    serializer_data = {
        'files': files_data,
        # Accept both ``fileType`` (canonical for Zoho) and ``file_type``
        # (backend-canonical / Tally naming). Same fix pattern as #5.
        'fileType': (
            request.data.get('fileType')
            or request.data.get('file_type')
            or 'Single Invoice/File'
        ),
    }

    serializer = upload_serializer(data=serializer_data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    organization = get_organization_from_request(request, org_id=org_id)
    if not organization:
        return Response({'error': 'Organization not found'}, status=status.HTTP_400_BAD_REQUEST)

    files = serializer.validated_data['files']
    file_type = serializer.validated_data['fileType']
    created_bills = []

    if not files:
        return Response({'error': 'No files provided for upload'}, status=status.HTTP_400_BAD_REQUEST)

    # Subscription bill quota — same check, same place, as the Tally
    # upload base: after validation, before any write.
    quota_denied = quota_denied_response(organization, len(files))
    if quota_denied is not None:
        logger.info(
            "Refused %s upload of %s file(s) for organisation %s: %s",
            label, len(files), organization.id,
            quota_denied.data.get("error_code"),
        )
        return quota_denied

    # Track file paths so we can delete orphans if the atomic block
    # rolls back — Django's FileField writes to disk before commit.
    uploaded_file_paths = []
    async_pdf_bill_ids = set()

    try:
        with transaction.atomic():
            upload_warnings = []
            rejected_files = []

            from apps.common.services.content_hash import (
                compute_file_hash, find_hash_duplicate,
            )
            from apps.common.services.document_classification import (
                classify_document, describe_rejection,
            )
            from apps.common.services.tasks import mark_processing_error

            for i, uploaded_file in enumerate(files):
                logger.debug(
                    f"[{tag} DEBUG] Processing file {i + 1}/{len(files)}: "
                    f"{uploaded_file.name}"
                )
                file_extension = uploaded_file.name.lower().split('.')[-1]

                # Exact-duplicate short-circuit via SHA-256 content hash
                # (see #8 in the upload audit).
                content_hash = compute_file_hash(uploaded_file)
                existing_hash_dup = find_hash_duplicate(
                    bill_model, organization, content_hash,
                )
                if existing_hash_dup:
                    upload_warnings.append({
                        'uploaded_file': uploaded_file.name,
                        'warning_type': 'exact_duplicate',
                        'existing_bills': [{
                            'bill_name': existing_hash_dup.billmunshiName,
                            'bill_id': str(existing_hash_dup.id),
                            'match_type': 'sha256_content_hash',
                            'reason': 'Byte-for-byte identical file already uploaded',
                        }],
                        'warning': (
                            f'"{uploaded_file.name}" is byte-for-byte identical to '
                            f'"{existing_hash_dup.billmunshiName}" — kept in Draft, not analysed.'
                        ),
                    })
                    logger.info(
                        "Exact-duplicate detected for %s (hash=%s) — "
                        "stored in Draft, not analysed",
                        uploaded_file.name, content_hash[:12],
                    )
                    # Correction 44: the file used to be dropped, so the
                    # user saw a warning and no row and read it as a
                    # failed upload. Kept in Draft with the reason on it,
                    # and — like a refused document — deliberately out of
                    # ``created_bills`` so it is neither analysed nor
                    # counted against the plan.
                    duplicate_bill = bill_model.objects.create(
                        file=uploaded_file,
                        fileType=file_type,
                        status='Draft',
                        organization=organization,
                        uploaded_by=request.user,
                        content_hash=content_hash,
                    )
                    if duplicate_bill.file:
                        uploaded_file_paths.append(duplicate_bill.file.name)
                    record_activity(
                        duplicate_bill, BillActivity.Action.UPLOADED,
                        actor=getattr(request, 'user', None),
                        organization=organization,
                        summary=f"Uploaded {uploaded_file.name}"[:255],
                        metadata={"file_type": file_type},
                    )
                    mark_processing_error(
                        duplicate_bill,
                        "Duplicate of a bill already uploaded — "
                        "left in Draft, not analysed.",
                    )
                    upload_warnings[-1]['bill_id'] = str(duplicate_bill.id)
                    continue

                # Screen the document before it is queued for analysis, so
                # a non-bill never reaches the reader. Runs after the hash
                # check so re-uploading a known file costs nothing.
                uploaded_file.seek(0)
                verdict = classify_document(uploaded_file.read(), file_extension)
                uploaded_file.seek(0)

                if not verdict['is_bill']:
                    # Correction 44: a refused file is kept in Draft.
                    # Correction 23 below stored it and then trashed it;
                    # the client asked for it to stay visible instead,
                    # because a document that is not a tax invoice is
                    # often still worth keeping.
                    #
                    # Correction 23: a refused file is kept, not dropped.
                    # It used to be screened before the row was created, so
                    # the file was never stored — and screening is a
                    # judgement, not a fact. A handwritten bill or a poor
                    # scan read as "other" left the user with nothing to
                    # restore and no copy on this side, which is what the
                    # client reported. Tally already stored it and trashed
                    # it; Zoho now does the same, so the two modules behave
                    # alike and a wrong call costs a click rather than the
                    # document.
                    #
                    # Deliberately kept out of ``created_bills``: it must
                    # not be queued for analysis and must not consume the
                    # organisation's upload quota.
                    rejected_bill = bill_model.objects.create(
                        file=uploaded_file,
                        fileType=file_type,
                        status='Draft',
                        organization=organization,
                        uploaded_by=request.user,
                        content_hash=content_hash,
                    )
                    if rejected_bill.file:
                        uploaded_file_paths.append(rejected_bill.file.name)

                    detected = (
                        verdict.get('document_type') or 'other'
                    ).replace('_', ' ')
                    reason = (
                        f"Looks like a {detected}, not a bill — left in Draft."
                    )
                    if verdict.get('reason'):
                        reason = f"{reason}\n{verdict['reason']}"
                    # Its own first timeline entry. Without it the feed
                    # would show an analysis failure on a bill it never
                    # recorded as uploaded.
                    record_activity(
                        rejected_bill, BillActivity.Action.UPLOADED,
                        actor=getattr(request, 'user', None),
                        organization=organization,
                        summary=f"Uploaded {uploaded_file.name}"[:255],
                        metadata={"file_type": file_type},
                    )
                    mark_processing_error(rejected_bill, reason)

                    rejection = describe_rejection(uploaded_file.name, verdict)
                    # describe_rejection says "it was not uploaded", which
                    # was true when the file was thrown away. It is stored
                    # now, so the user is told where to find it.
                    rejection['bill_id'] = str(rejected_bill.id)
                    rejection['message'] = (
                        f'"{uploaded_file.name}" looks like a '
                        f'{rejection["detected_type"]}, not a bill — kept in '
                        f"Draft."
                    )
                    rejected_files.append(rejection)

                    logger.info(
                        "[%s] Rejected %s — detected as %s (confidence %.2f), "
                        "kept in Draft as %s",
                        tag, uploaded_file.name,
                        verdict['document_type'], verdict['confidence'],
                        rejected_bill.id,
                    )
                    continue

                # Check for potential file-level duplicates (same name /
                # similar size). Advisory only; AI-based dedup runs later.
                similar_files = bill_model.objects.alive().filter(
                    organization=organization, file__isnull=False
                ).exclude(status='Draft')

                potential_duplicate_files = []
                for existing_bill in similar_files:
                    if not (existing_bill.file and existing_bill.file.name):
                        continue
                    existing_filename = os.path.basename(existing_bill.file.name)
                    uploaded_filename = uploaded_file.name

                    if existing_filename.lower() == uploaded_filename.lower():
                        potential_duplicate_files.append({
                            'bill': existing_bill,
                            'match_type': 'exact_filename',
                            'reason': 'Same filename detected',
                        })
                    elif (
                        existing_filename.lower().replace('.pdf', '').replace('.jpg', '').replace('.png', '')
                        == uploaded_filename.lower().replace('.pdf', '').replace('.jpg', '').replace('.png', '')
                    ):
                        potential_duplicate_files.append({
                            'bill': existing_bill,
                            'match_type': 'similar_filename',
                            'reason': 'Similar filename detected',
                        })
                    elif (
                        existing_bill.file
                        and hasattr(existing_bill.file.storage, 'exists')
                        and existing_bill.file.storage.exists(existing_bill.file.name)
                        and hasattr(existing_bill.file, 'size')
                        and hasattr(uploaded_file, 'size')
                    ):
                        try:
                            existing_size = existing_bill.file.size
                            uploaded_size = uploaded_file.size
                            if (
                                existing_size > 0
                                and uploaded_size > 0
                                and abs(existing_size - uploaded_size) / max(existing_size, uploaded_size) < 0.05
                            ):
                                potential_duplicate_files.append({
                                    'bill': existing_bill,
                                    'match_type': 'similar_size',
                                    'reason': 'Similar file size detected',
                                })
                        except (FileNotFoundError, OSError) as e:
                            logger.error(
                                f"[{tag} DEBUG] Error accessing file for bill "
                                f"{existing_bill.billmunshiName}: {e}"
                            )
                            continue

                if potential_duplicate_files:
                    upload_warnings.append({
                        'uploaded_file': uploaded_file.name,
                        'potential_duplicates': len(potential_duplicate_files),
                        'warning': (
                            f'File "{uploaded_file.name}" may be a duplicate of existing bills'
                        ),
                        'existing_bills': [
                            {
                                'bill_name': dup['bill'].billmunshiName,
                                'bill_id': str(dup['bill'].id),
                                'match_type': dup['match_type'],
                                'reason': dup['reason'],
                            }
                            for dup in potential_duplicate_files[:3]
                        ],
                    })

                # Handle PDF splitting for multiple invoice files
                if file_type == 'Multiple Invoice/File' and file_extension == 'pdf':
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
                        pdf_bills = split_pdf_fn(
                            uploaded_file, organization, file_type, request.user,
                        )
                    for b in pdf_bills:
                        if b.file:
                            uploaded_file_paths.append(b.file.name)
                        if pdf_split_task_fn is not None:
                            async_pdf_bill_ids.add(str(b.id))
                        b.content_hash = content_hash
                        b.save(update_fields=["content_hash"])
                    created_bills.extend(pdf_bills)
                else:
                    bill = bill_model.objects.create(
                        file=uploaded_file,
                        fileType=file_type,
                        status='Draft',
                        organization=organization,
                        uploaded_by=request.user,
                        content_hash=content_hash,
                    )
                    if bill.file:
                        uploaded_file_paths.append(bill.file.name)
                    created_bills.append(bill)

            # First event on every bill's timeline. Recorded here rather
            # than in each voucher type's view so a type added later cannot
            # start its history half way through. ``record_activity`` is
            # best-effort by design, so a logging failure cannot fail an
            # upload that already succeeded.
            for created in created_bills:
                record_activity(
                    created, BillActivity.Action.UPLOADED,
                    actor=getattr(request, 'user', None),
                    organization=organization,
                    summary=f"Uploaded {getattr(created.file, 'name', '').rsplit('/', 1)[-1]}"[:255],
                    metadata={"file_type": getattr(created, "fileType", "")},
                )

            # Inside the atomic block: a rollback must un-count these
            # bills along with the rows themselves.
            record_bills_uploaded(organization, len(created_bills))

            # Defer enqueue to ``transaction.on_commit`` so jobs only fire
            # after the DB row is truly durable. Prevents ghost jobs on
            # rollback (#9 in the upload audit).
            if enqueue_analysis_fn:
                bill_ids_to_enqueue = [
                    str(b.id) for b in created_bills
                    if str(b.id) not in async_pdf_bill_ids
                ]
                org_id_str = str(organization.id)

                def _enqueue_after_commit():
                    for bid in bill_ids_to_enqueue:
                        try:
                            job = enqueue_analysis_fn(bid, org_id_str)
                            bill_model.objects.filter(id=bid).update(
                                job_id=job.id, is_processing=True,
                            )
                            logger.info(
                                "Queued %s bill %s (job=%s) after commit",
                                label, bid, job.id,
                            )
                        except Exception as enqueue_err:
                            logger.error(
                                "Failed to enqueue %s bill %s: %s",
                                label, bid, enqueue_err,
                            )

                transaction.on_commit(_enqueue_after_commit)

        # -------- outside the atomic block --------
        # Response building for the async path. Actual enqueue already
        # scheduled via ``transaction.on_commit`` above so job IDs are
        # not yet populated at response time; the frontend polls for them.
        if enqueue_analysis_fn:
            # Nothing survived screening — tell the user plainly rather than
            # returning a "success" with zero bills.
            if rejected_files and not created_bills:
                return Response({
                    'error': 'No Bills Uploaded',
                    'detail': (
                        'None of the uploaded files look like bills. '
                        'Moved to Trash.'
                    ),
                    'rejected_files': rejected_files,
                    'files_rejected': len(rejected_files),
                }, status=status.HTTP_400_BAD_REQUEST)

            processing_jobs = [
                {
                    'bill_id': str(bill.id),
                    'bill_name': bill.billmunshiName,
                    'job_id': None,
                    'status': 'queued_for_processing',
                }
                for bill in created_bills
            ]

            response_serializer = list_serializer(
                created_bills, many=True, context={'request': request},
            )
            logger.info(
                f"Successfully processed {len(files)} files and created "
                f"{len(created_bills)} {label} bills "
                f"({len(rejected_files)} rejected as non-bills)"
            )

            accepted = len(files) - len(rejected_files)
            response_data = {
                'message': (
                    f'Successfully uploaded {accepted} file(s) and created '
                    f'{len(created_bills)} {label} bill(s). '
                    'Processing started in background.'
                ),
                'files_uploaded': accepted,
                'bills_created': len(created_bills),
                'bills': response_serializer.data,
                'processing_jobs': processing_jobs,
                'note': (
                    'Bills are being processed in the background. '
                    'The page will automatically refresh to show results.'
                ),
            }

            if rejected_files:
                response_data['rejected_files'] = rejected_files
                response_data['files_rejected'] = len(rejected_files)
                response_data['rejection_message'] = (
                    f"{len(rejected_files)} file(s) were not bills — "
                    "moved to Trash."
                )

            if upload_warnings:
                response_data['upload_warnings'] = upload_warnings
                response_data['warning_message'] = (
                    f"{len(upload_warnings)} file(s) may be duplicates "
                    "by filename and size."
                )

            return Response(response_data, status=status.HTTP_201_CREATED)

        # Synchronous processing mode (legacy)
        # Auto-analyze uploaded bills and check for duplicates
        analysis_results = []
        all_duplicate_warnings = []

        for bill in created_bills:
            if bill.status == 'Draft':
                try:
                    bill.file.seek(0)
                    file_content = bill.file.read()
                    file_ext = bill.file.name.split('.')[-1].lower()

                    analyzed_data = analyze_fn(file_content, file_ext)

                    bill.analysed_data = analyzed_data
                    bill.status = 'Analysed'
                    bill.process = True
                    bill.save()

                    create_objects_fn(bill, analyzed_data, organization)

                    is_duplicate, duplicate_bills, max_similarity = check_duplicate_fn(bill, organization)
                    # Kept on the bill, so opening it warns as well.
                    update_bill_duplicate_metadata(bill, duplicate_bills, max_similarity)

                    analysis_result = {
                        'bill_id': str(bill.id),
                        'bill_name': bill.billmunshiName,
                        'analysis_successful': True,
                        'duplicate_detected': is_duplicate,
                    }

                    if is_duplicate:
                        dup_warnings = _build_duplicate_warnings(duplicate_bills, max_similarity, bill, label)
                        analysis_result.update(dup_warnings['result_fields'])
                        all_duplicate_warnings.extend(dup_warnings['warnings'])

                    analysis_results.append(analysis_result)

                except Exception as analysis_error:
                    logger.error(f"Auto-analysis failed for {label} bill {bill.billmunshiName}: {analysis_error}")
                    analysis_results.append({
                        'bill_id': str(bill.id),
                        'bill_name': bill.billmunshiName,
                        'analysis_successful': False,
                        'error': str(analysis_error),
                        'duplicate_detected': False,
                    })

        response_serializer = list_serializer(created_bills, many=True, context={'request': request})

        logger.info(f"Successfully processed {len(files)} files and created {len(created_bills)} {label} bills")

        response_data = {
            'message': f'Successfully uploaded {len(files)} file(s) and created {len(created_bills)} {label} bill(s)',
            'files_uploaded': len(files),
            'bills_created': len(created_bills),
            'bills': response_serializer.data,
            'auto_analysis_results': analysis_results,
        }

        # The legacy path reported nothing about refused files, so a
        # screened-out upload simply went missing from the response.
        if rejected_files:
            response_data['rejected_files'] = rejected_files
            response_data['files_rejected'] = len(rejected_files)
            response_data['rejection_message'] = (
                f"{len(rejected_files)} file(s) were not bills — "
                "moved to Trash."
            )

        _attach_upload_warnings(response_data, upload_warnings, all_duplicate_warnings, label)
        return Response(response_data, status=status.HTTP_201_CREATED)

    except Exception as e:
        logger.error(f"Error uploading {label} bills: {e}")
        import traceback
        logger.error(f"Traceback: {traceback.format_exc()}")
        # Atomic block rolled back — clean up orphan files on disk (#10).
        for path in uploaded_file_paths:
            try:
                if default_storage.exists(path):
                    default_storage.delete(path)
                    logger.info(
                        "Cleaned up orphan Zoho upload after rollback: %s", path,
                    )
            except Exception as cleanup_err:
                logger.warning(
                    "Failed to delete orphan Zoho upload %s: %s",
                    path, cleanup_err,
                )
        return Response({'detail': f'Error processing files: {e}'}, status=status.HTTP_400_BAD_REQUEST)


# ============================================================================
# Bill Detail
# ============================================================================

def zoho_bill_detail_base(
    request, org_id, bill_id, *,
    bill_model, zoho_bill_model, detail_serializer,
    label,
    prefetch_related=None,
    select_related=None,
):
    """
    Generic detail view for Zoho bills.

    Args:
        bill_model: ExpenseBill / JournalBill
        zoho_bill_model: ExpenseZohoBill / JournalZohoBill
        detail_serializer: ZohoExpenseBillDetailSerializer / ZohoJournalBillDetailSerializer
        label: 'Expense' / 'journal'
        prefetch_related: list of prefetch strings for zoho_bill query
        select_related: list of select_related strings for zoho_bill query
    """
    logger.info(f"[DEBUG] {label}_bill_detail_view - Starting for org_id: {org_id}, bill_id: {bill_id}")

    organization = get_organization_from_request(request, org_id=org_id)
    if not organization:
        return Response({"detail": "Organization not found"}, status=status.HTTP_404_NOT_FOUND)

    try:
        bill = bill_model.objects.alive().get(id=bill_id, organization=organization)

        # Neighbouring bills in the verification queue, ordered the same way
        # the list page shows them. Positional so that Back is the exact
        # inverse of Next.
        from apps.common.services.bill_navigation import get_adjacent_bill_ids

        bill.previous_bill, bill.next_bill = get_adjacent_bill_ids(bill)

        # Get related ZohoBill
        try:
            qs = zoho_bill_model.objects.all()
            if select_related:
                qs = qs.select_related(*select_related)
            if prefetch_related:
                qs = qs.prefetch_related(*prefetch_related)
            zoho_bill = qs.get(selectBill=bill, organization=organization)
            bill.zoho_bill = zoho_bill
        except zoho_bill_model.DoesNotExist:
            bill.zoho_bill = None

        serializer = detail_serializer(bill, context={'request': request, 'organization': organization})
        return Response(serializer.data)

    except bill_model.DoesNotExist:
        return Response({"detail": f"{label} bill not found"}, status=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        logger.debug(f"{label}_bill_detail_view - Unexpected error: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return Response({"detail": "Internal server error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ============================================================================
# Bill Analyze
# ============================================================================

def zoho_bill_analyze_base(
    request, org_id, bill_id, *,
    bill_model, label,
    check_duplicate_fn, analyze_fn, create_objects_fn,
):
    """
    Generic analyze view for Zoho bills (Draft → Analysed).
    """
    organization = get_organization_from_request(request, org_id=org_id)
    if not organization:
        return Response({"detail": "Organization not found"}, status=status.HTTP_404_NOT_FOUND)

    try:
        bill = bill_model.objects.alive().get(id=bill_id, organization=organization)

        if bill.status != 'Draft':
            return Response(
                {"detail": "Bill must be in 'Draft' status to analyze"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            bill.file.seek(0)
            file_content = bill.file.read()
            file_extension = bill.file.name.split('.')[-1].lower()
        except Exception as e:
            logger.error(f"Error reading bill file: {e}")
            return Response({"detail": "Error reading the bill file"}, status=status.HTTP_400_BAD_REQUEST)

        analyzed_data = analyze_fn(file_content, file_extension)

        bill.analysed_data = analyzed_data
        bill.status = 'Analysed'
        bill.process = True
        bill.save()

        create_objects_fn(bill, analyzed_data, organization)

        is_duplicate, duplicate_bills, max_similarity = check_duplicate_fn(bill, organization)
        # Kept on the bill, so opening it warns as well.
        update_bill_duplicate_metadata(bill, duplicate_bills, max_similarity)

        response_data = {
            "detail": f"{label} bill analyzed successfully",
            "analyzed_data": analyzed_data,
        }

        if is_duplicate:
            dup_warnings = _build_duplicate_warnings(duplicate_bills, max_similarity, bill, label)
            response_data.update(dup_warnings['result_fields'])
            response_data["duplicate_warning"] = True

        return Response(response_data)

    except bill_model.DoesNotExist:
        return Response({"detail": f"{label} bill not found"}, status=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        logger.error(f"Analysis failed: {e}")
        return Response({"detail": f"Analysis failed: {e}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ============================================================================
# Bill Delete
# ============================================================================

def zoho_bill_delete_base(request, org_id, bill_id, *, bill_model, label):
    """Move a Zoho bill to the trash.

    This is what the delete button on every Zoho bill list now calls. The
    row and its uploaded file are both left intact so the bill stays fully
    restorable; nothing is destroyed until either an admin deletes it
    permanently from Trash or the purge collects it after the retention
    window. Previously this destroyed the row and unlinked the file
    outright, which is the asymmetry with Tally this replaces.
    """
    from apps.module.zoho.trash import trash_blocked_reason

    organization = get_organization_from_request(request, org_id=org_id)
    if not organization:
        return Response({"detail": "Organization not found"}, status=status.HTTP_404_NOT_FOUND)

    try:
        # `.alive()` so trashing something already in the trash reads as
        # "not found" rather than silently resetting its retention clock.
        bill = bill_model.objects.alive().get(id=bill_id, organization=organization)
    except bill_model.DoesNotExist:
        return Response({"detail": f"{label} bill not found"}, status=status.HTTP_404_NOT_FOUND)

    # A bill that has actually reached Zoho Books is a posted accounting
    # record and stays put, whatever the client sends.
    blocked = trash_blocked_reason(bill)
    if blocked:
        return Response(
            {
                "detail": blocked,
                "error": "Bill cannot be deleted",
                "message": blocked,
                "error_code": "BILL_ALREADY_SYNCED",
            },
            status=status.HTTP_409_CONFLICT,
        )

    try:
        actor = getattr(request, 'user', None)
        bill.move_to_trash(user=actor)
        record_activity(
            bill, BillActivity.Action.TRASHED,
            actor=actor,
            organization=organization,
            summary="Moved to Trash",
        )
        return Response(status=status.HTTP_204_NO_CONTENT)
    except Exception as e:
        logger.error(f"Error trashing {label} bill: {e}")
        return Response(
            {"detail": f"Failed to delete {label} bill: {e}"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


# ============================================================================
# Internal Helpers
# ============================================================================

def _build_duplicate_warnings(duplicate_bills, max_similarity, bill, label):
    """Build duplicate-warning payload for upload/analyze responses."""
    warnings = []
    for dup in duplicate_bills:
        warnings.append({
            "duplicate_bill_id": str(dup['bill'].id),
            "duplicate_bill_name": dup['bill'].billmunshiName,
            "similarity_score": round(dup['similarity_score'], 2),
            "match_reasons": dup['match_reasons'],
            "invoice_number": dup['invoice_number'],
            "vendor_name": dup['vendor_name'],
            "total": dup['total'],
            "date": dup['date'],
            "status": dup['bill'].status,
        })

    result_fields = {
        "duplicate_count": len(duplicate_bills),
        "max_similarity": round(max_similarity, 2),
        "duplicate_bills": warnings,
        "warning_message": (
            f"{bill.billmunshiName} is {round(max_similarity, 1)}% similar to "
            f"{len(duplicate_bills)} existing bill(s)."
        ),
    }

    return {'warnings': warnings, 'result_fields': result_fields}


def _attach_upload_warnings(response_data, upload_warnings, all_duplicate_warnings, label):
    """Attach upload + duplicate warnings to the upload response."""
    if not upload_warnings and not all_duplicate_warnings:
        return

    warnings_count = len(upload_warnings) + len(all_duplicate_warnings)
    warning_messages = []

    if upload_warnings:
        warning_messages.append(
            f"{len(upload_warnings)} file(s) may be duplicates by filename and size"
        )
        response_data['upload_warnings'] = upload_warnings

    if all_duplicate_warnings:
        warning_messages.append(
            f"{len(all_duplicate_warnings)} duplicate(s) found in the "
            f"{label} bill content"
        )
        response_data['duplicate_warnings'] = all_duplicate_warnings

    response_data.update({
        'total_warnings': warnings_count,
        'warning_message': " · ".join(warning_messages),
    })

    logger.warning(
        f"{label} bills - Total warnings: {warnings_count} "
        f"(Upload: {len(upload_warnings)}, Content: {len(all_duplicate_warnings)})"
    )
