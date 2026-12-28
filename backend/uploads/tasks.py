import logging
from typing import Any

from celery import shared_task
from django.db import transaction
from django.utils import timezone

from activities.serializers import ActivitySerializer
from webhooks.events import fire_event

from .models import Upload, UploadBatch
from .processing import (
    UploadProcessingError,
    ingest_upload,
    threshold_fields_affected_by_demoted_duplicate,
)
from .serializers import UploadBatchSerializer

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=3)  # type: ignore[untyped-decorator]
def process_upload(self: Any, upload_id: str) -> None:
    upload = Upload.objects.select_related("athlete", "batch").get(pk=upload_id)

    # Issue #656: batch staging now saves every child before dispatching any (see
    # services.create_batch_from_files), so the staging-time duplicate check cannot see a
    # same-file sibling yet - none of them has been ingested at that point. Re-run the check
    # here against processing state: a zip that repeats one of its own files still ingests it
    # once. Batch children only: single uploads and whole-batch repeats keep the staging-time
    # check. backend_java runs the same check at the head of its per-file job
    # (ParseFileTasklet), with identical results - its jobs are strictly serialized, so there
    # the check is deterministic where this one depends on the earlier copy's worker having
    # committed first.
    if upload.batch_id and upload.batch.on_duplicate == "skip":
        existing = (
            Upload.objects.filter(athlete_id=upload.athlete_id, file_hash=upload.file_hash, status="ready")
            .exclude(pk=upload.pk)
            .exclude(activity__isnull=True)
            .order_by("-received_at")
            .first()
        )
        if existing is not None:
            upload.status = "duplicate"
            upload.activity = existing.activity
            upload.completed_at = timezone.now()
            upload.save(update_fields=["status", "activity", "completed_at"])
            _maybe_finalize_batch(upload.batch_id)
            return

    upload.status = "processing"
    upload.save(update_fields=["status"])

    try:
        activity = ingest_upload(upload)
    except UploadProcessingError as exc:
        # Garmin account exports mix metadata-stub FITs (no activity data) in with real
        # activities; failing them would drown a bulk import in errors, so batch children
        # are skipped instead. A deliberate single-file upload still fails loudly.
        if exc.code == "no_activity_data" and upload.batch_id:
            upload.status = "skipped"
        else:
            upload.status = "failed"
            upload.error_code = exc.code
            upload.error_message = exc.message
        upload.completed_at = timezone.now()
        upload.save(update_fields=["status", "error_code", "error_message", "completed_at"])
    else:
        upload.status = "ready"
        upload.activity = activity
        upload.progress = 1.0
        upload.completed_at = timezone.now()
        upload.save(update_fields=["status", "activity", "progress", "completed_at"])
        fire_event("activity.created", upload.athlete_id, ActivitySerializer(activity).data)
        if upload.overlap_action == "marked" and not upload.batch_id:
            _recompute_after_ingest_mark(upload, activity)

    if upload.batch_id:
        _maybe_finalize_batch(upload.batch_id)


def _recompute_after_ingest_mark(upload: Upload, activity: Any) -> None:
    """Runs after the upload is already ready (see processing.ingest_upload's comment for why it
    isn't inline). Scoped to the threshold fields the demoted duplicate actually sourced; the
    new activity, if it is the demoted side, was never a ledger source, so nothing is rebuilt.
    Issue #653: queued as a ThresholdRebuildJob, as a merge's rebuild is (issue #648), rather than
    run inside this task. Mirrors backend_java's DuplicateRecomputeTasklet. Failures are logged,
    never raised: the upload itself has already succeeded."""
    try:
        from activities.models import Activity
        from athletes.threshold_rebuild import queue_threshold_rebuild

        activity.refresh_from_db(fields=["primary_activity"])
        demoted_id = upload.overlap_other_activity_id if activity.primary_activity_id is None else None
        if not demoted_id:
            return
        # A demoted activity deleted in the meantime took its threshold history with it (on_delete
        # CASCADE), so there is nothing of its to rebuild.
        demoted = Activity.objects.filter(pk=demoted_id).first()
        if demoted is None:
            return
        fields = threshold_fields_affected_by_demoted_duplicate(demoted_id, activity.sport)
        # Issue #545: the rebuild can start at the demoted activity's own date - its duplicate
        # status is the only thing that changed. No fields: nothing is queued.
        queue_threshold_rebuild(upload.athlete, demoted, fields, demoted.start_date.date())
    except Exception:
        logger.exception("Post-upload duplicate recompute failed for upload %s", upload.pk)


def _queue_batch_rebuild(batch: UploadBatch) -> None:
    from django.db.models import Min

    from activities.models import Activity
    from athletes.threshold_rebuild import THRESHOLD_FIELDS, queue_threshold_rebuild

    earliest = (
        batch.uploads.filter(overlap_action="marked", activity__isnull=False)
        .select_related("activity")
        .order_by("activity__start_date")
        .first()
    )
    if earliest is not None:
        activity = earliest.activity
        from_date = activity.start_date.date()
    else:
        # Every marked upload's activity has since been deleted (shouldn't normally happen): no
        # date to start from, so the whole history is rebuilt, as before #653.
        activity = None
        first_start = Activity.objects.filter(athlete=batch.athlete).aggregate(first=Min("start_date"))["first"]
        if first_start is None:
            return
        from_date = first_start.date()
    # Issue #656: dispatch only after _maybe_finalize_batch's transaction commits - the job row
    # is written inside it, and a worker dispatched before that commit would find no job (and a
    # missing job is a silent no-op). This mirrors backend_java's ThresholdRebuildJobService.queue,
    # which likewise starts a job only once the caller's transaction has committed.
    queue_threshold_rebuild(batch.athlete, activity, THRESHOLD_FIELDS, from_date, dispatch_after_commit=True)


def _rerate_batch(batch: UploadBatch) -> None:
    from uploads.processing import rerate_first_measurements

    try:
        rerate_first_measurements(
            batch.athlete, {"ftp": batch.initial_ftp, "critical_run_power": batch.initial_run_power}
        )
    except Exception:
        logger.exception("Post-batch rating failed for batch %s", batch.pk)


def _maybe_finalize_batch(batch_id: str) -> None:
    if Upload.objects.filter(batch_id=batch_id, status__in=["queued", "processing"]).exists():
        return
    # Issue #656: the claim and the rebuild queueing commit as one transaction, led by one
    # conditional UPDATE. Two finalize calls can legitimately overlap (two Celery workers
    # finishing a batch's last children at once, or a child's task racing the staging sweep in
    # services.create_batch_from_files). Under READ COMMITTED the loser's UPDATE waits on the
    # row lock and then matches no row (the WHERE re-runs against the locked row's latest
    # committed version), so exactly one caller - if any - proceeds past the claim, and a worker
    # dying before the commit loses nothing: the rollback hands the batch to a later finalize.
    # Mirrors backend_java's UploadBatchFinalizer.
    with transaction.atomic():
        claimed = (
            UploadBatch.objects.filter(pk=batch_id)
            .exclude(status="completed")
            .update(status="completed", completed_at=timezone.now())
        )
        if not claimed:
            return  # no such batch, already completed, or a concurrent call won the claim
        batch = UploadBatch.objects.select_related("athlete").get(pk=batch_id)
        # Register before the duplicate rebuild dispatch. The claim must commit first,
        # and the re-rate must release its own lock before the worker starts.
        transaction.on_commit(lambda: _rerate_batch(batch))
        # Issue #498: runs once for the whole batch, rather than once per marked file (see
        # processing.ingest_upload's own call site, skipped for a batch child precisely so this
        # is the one place it happens).
        # Issue #545: one rebuild from the earliest marked upload's activity date - a
        # duplicate-status change can only alter the ledger from that date onward. Issue #653:
        # queued as a ThresholdRebuildJob rather than run here, and (issue #656) only by the
        # call that won the claim, so a racing finalize can't queue a second one.
        if batch.uploads.filter(overlap_action="marked").exists():
            try:
                # PR #658 review: its own savepoint. A database error here (an IntegrityError or
                # OperationalError inside queue_threshold_rebuild) aborts the Postgres
                # transaction, and without a savepoint to unwind to, the exception being caught
                # doesn't undo that - the next query (the serializer reading the children below)
                # would fail on the aborted transaction and the whole finalize would roll back,
                # leaving the batch processing with no later finalizer. The savepoint confines the
                # damage to the job row, like backend_java's queueInOwnTransaction.
                with transaction.atomic():
                    _queue_batch_rebuild(batch)
            except Exception:
                # The batch's uploads have all succeeded; a failed queue mustn't leave it
                # processing. The batch still completes without its rebuild, logged - like the
                # queue-failure behaviour before #656.
                logger.exception("Post-batch duplicate recompute failed for batch %s", batch.pk)
        # Read the webhook payload inside the transaction (it reads the settled children);
        # fire below, after the transaction has ended. In production the finalizer runs with no
        # surrounding transaction, so firing here commits the delivery rows before any delivery
        # worker reads them; under tests the caller's rolled-back test transaction would
        # instead swallow an on_commit-deferred fire without ever committing anything.
        payload = UploadBatchSerializer(batch).data
    fire_event("upload_batch.completed", batch.athlete_id, payload)
