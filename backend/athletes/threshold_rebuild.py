"""Runs the athlete-wide threshold-ledger/TSS rebuild (uploads.processing
.recompute_after_duplicate_change) as a ThresholdRebuildJob after the change that needs it,
instead of inside that change's request.

Why: a merge used to run this rebuild synchronously. From an activity months old it re-reads
every later activity's streams, which took about two minutes on staging - past CloudFront's 120s
origin timeout - so the merge committed but the browser got a 504. Now the merge returns the job
id in seconds; the client either moves on or polls
GET /v1/athletes/{id}/threshold-rebuild-jobs/{job_id} to show a progress bar.

The job runs as a Celery task (athletes.tasks.run_threshold_rebuild), the same as
BestEffortRecomputeJob, holding the athlete's rebuild lock (athletes/rebuild_lock.py) for its whole
run, so it never overlaps another rewrite of the same ledgers - or a second run of the same job,
which waits for the first and then finds it ready (see run_job). It commits the ledgers, then
re-rates TSS in short batches, so it never holds activity row locks for minutes. Unlike
backend_java's ThresholdRebuildJobService it doesn't resume unfinished jobs at startup: this
backend isn't deployed, and the task is acks_late with reject_on_worker_lost, so Celery redelivers
it if a worker dies mid-rebuild (athletes/tasks.py). A broker that's down when the job is queued
fails the job rather than the already-committed merge. Mirrors backend_java's
ThresholdRebuildJobService otherwise - keep the two in sync.
"""

import logging
import time
from collections.abc import Iterable
from contextlib import ExitStack
from datetime import date, timedelta

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.utils import timezone

from accounts.models import User
from activities.models import Activity
from core.exceptions import ConflictError

from . import rebuild_lock
from .models import ThresholdRebuildJob
from .rebuild_lock import background_wait

logger = logging.getLogger(__name__)

THRESHOLD_FIELDS = ("ftp", "critical_run_power", "threshold_pace")

# Progress rows are written at most this often (plus on every phase change and at the end of each
# phase), so a rebuild over thousands of activities isn't also thousands of writes.
PROGRESS_WRITE_INTERVAL_SECONDS = 1.0

# Shown to the athlete; the real cause is logged. An exception message can carry SQL or internal
# ids, so it isn't passed through.
FAILURE_MESSAGE = "The rebuild failed. Run it again from Preferences > Best efforts."

# Activities re-rated per transaction - small enough that a merge made meanwhile, which writes its
# own target's row, never waits long behind the job's row locks.
TSS_BATCH_SIZE = 50

# A job that gave up waiting for the athlete's rebuild lock is tried again after this.
LOCK_RETRY_DELAY_SECONDS = 60

# How long a job waits for the athlete's rebuild lock before giving the worker back and trying
# again LOCK_RETRY_DELAY_SECONDS later - not the 30 minutes other background work waits: a worker
# blocked that long is one fewer for every other athlete's jobs. As backend_java's LOCK_WAIT.
LOCK_WAIT_SECONDS = 30

# ...but not once it is this old: by then the lock is held by something stuck (or leaked), not a
# rebuild that will finish, so the job is marked failed rather than retried forever. As
# backend_java's LOCK_RETRY_DEADLINE.
LOCK_RETRY_DEADLINE = timedelta(hours=2)


def queue_threshold_rebuild(
    athlete: User,
    activity: Activity | None,
    fields: Iterable[str],
    from_date: date,
    *,
    dispatch_after_commit: bool = False,
) -> ThresholdRebuildJob | None:
    """Records a queued rebuild of ``fields`` from ``from_date`` and hands it to Celery. Returns
    None, queuing nothing, when ``fields`` is empty - the rebuild would be a no-op. Call it after
    the change's own transaction has committed, so the task sees that change; pass
    ``dispatch_after_commit=True`` when the caller cannot commit first - the task is then
    dispatched only once that transaction commits, or immediately when no transaction is open.
    Same contract as backend_java's ThresholdRebuildJobService.queue: the runner re-reads the job
    row, so dispatching inside an open transaction can hand a worker a job that does not exist
    yet - silently, since a missing job is a no-op."""
    selected = set(fields)
    ordered = [field for field in THRESHOLD_FIELDS if field in selected]
    if not ordered:
        return None
    job = ThresholdRebuildJob.objects.create(athlete=athlete, activity=activity, fields=ordered, from_date=from_date)

    from .tasks import run_threshold_rebuild  # tasks imports this module

    def _dispatch() -> None:
        try:
            run_threshold_rebuild.delay(job.id)
        except Exception:
            # The broker is down. The merge has already committed, so it isn't failed with it: the job
            # is marked failed instead (the dialog says to rebuild from Preferences), rather than left
            # queued forever with nothing to run it.
            logger.exception("Could not queue threshold rebuild job %s", job.id)
            _mark_failed(job.id)
            job.refresh_from_db()

    if dispatch_after_commit:
        # Issue #656: used by the batch finalizer, which commits its one-shot claim together with
        # the job row (see uploads.tasks._maybe_finalize_batch).
        transaction.on_commit(_dispatch)
    else:
        _dispatch()
    return job


_FINISHED = ("ready", "failed")


def run_job(job_id: str) -> None:
    """Raises no Exception: any failure, including before the rebuild starts (say, the database
    refusing a connection), marks the job failed rather than leaving it queued. Takes the athlete's
    rebuild lock before looking at the job at all and holds it until the job is marked ready - so
    a job run twice (Celery delivering the task again, say) waits for the first run, finds the job
    ready, and does nothing: no progress reset to zero and no second rebuild. As backend_java's
    ThresholdRebuildJobService.execute."""
    try:
        _run_job(job_id)
    except Exception:
        logger.exception("Threshold rebuild job %s failed before it could start", job_id)
        _mark_failed(job_id)


def _run_job(job_id: str) -> None:
    job = ThresholdRebuildJob.objects.filter(pk=job_id).only("athlete_id", "status").first()
    if job is None or job.status in _FINISHED:
        return

    from uploads.processing import rebuild_ledgers, rerate_tss_batch, tss_candidate_ids_from

    last_phase: str | None = None
    last_write = 0.0
    latest: tuple[str | None, int, int | None] = (None, 0, None)

    # Progress goes over a connection of its own: the ledger phase runs in one transaction, so
    # writes through the default connection would only become visible to a poller when it
    # commits. Same reason backend_java's ProgressWriter uses a REQUIRES_NEW transaction.
    progress_connection = connections.create_connection(DEFAULT_DB_ALIAS)
    progress_sql = (
        f"UPDATE {ThresholdRebuildJob._meta.db_table} SET phase = %s, processed_items = %s, total_items = %s "
        "WHERE id = %s"
    )

    def progress(phase: str, current: int, total: int) -> None:
        nonlocal last_phase, last_write, latest
        latest = (phase, current, total)
        now = time.monotonic()
        if phase == last_phase and current < total and now - last_write < PROGRESS_WRITE_INTERVAL_SECONDS:
            return
        last_phase, last_write = phase, now
        try:
            with progress_connection.cursor() as cursor:
                cursor.execute(progress_sql, [phase, current, total, job_id])
        except Exception:
            # Progress is only for the progress bar: a failed write is skipped, not allowed to
            # fail a rebuild minutes in. The final update writes the latest progress anyway.
            logger.warning("Could not record threshold rebuild job %s's progress", job_id, exc_info=True)

    started = time.monotonic()
    try:
        # The athlete's rebuild lock for the whole run, as a session lock on this worker's own
        # connection: it lasts across the ledger transaction and every TSS batch, and the
        # transaction-scoped acquire() inside them is re-entrant on it. Waits LOCK_WAIT_SECONDS for
        # any other rebuild of this athlete's, including this job run elsewhere.
        with ExitStack() as held:
            try:
                held.enter_context(rebuild_lock.session_lock(job.athlete_id, wait_seconds=LOCK_WAIT_SECONDS))
            except ConflictError:
                # Another rebuild still holds the lock - most likely this same job, running on
                # another worker after Celery delivered it again. Not failed (that would contradict
                # the run still going) and not dropped (it may just have been a long manual
                # rebuild): tried again shortly. Only the lock's own wait is caught here - a
                # ConflictError from inside the rebuild fails the job like any other error.
                logger.warning(
                    "Threshold rebuild job %s could not get athlete %s's rebuild lock; retrying in %ss",
                    job_id,
                    job.athlete_id,
                    LOCK_RETRY_DELAY_SECONDS,
                )
                _retry_later(job_id)
                return
            current = ThresholdRebuildJob.objects.filter(pk=job_id).values_list("status", flat=True).first()
            if current is None or current in _FINISHED:
                return
            started_at = timezone.now()
            ThresholdRebuildJob.objects.filter(pk=job_id).update(
                status="processing", started_at=started_at, phase=None, processed_items=0, total_items=None
            )
            job = ThresholdRebuildJob.objects.select_related("athlete").get(pk=job_id)
            logger.info(
                "Threshold rebuild job %s started: athlete %s, fields %s, from %s",
                job_id,
                job.athlete_id,
                job.fields,
                job.from_date,
            )
            # The ledgers in one transaction, then TSS in batches of TSS_BATCH_SIZE, each committed
            # on its own - so no activity row stays locked for more than a batch, and a merge made
            # meanwhile (which writes its own target's row) waits a moment at most rather than for
            # the whole job. A failure part-way keeps what was committed; the job is marked failed
            # and the athlete is told to rebuild from Preferences. As backend_java's job.
            with background_wait():
                fallback_before = rebuild_ledgers(job.athlete, job.fields, job.from_date, progress)
                ids = tss_candidate_ids_from(job.athlete, job.from_date, fallback_before)
                total = len(ids)
                progress("tss", 0, total)
                for offset in range(0, total, TSS_BATCH_SIZE):
                    batch = ids[offset : offset + TSS_BATCH_SIZE]
                    rerate_tss_batch(job.athlete, job.from_date, batch, fallback_before)
                    progress("tss", offset + len(batch), total)
            # The final progress too - the progress connection's last write may have been
            # throttled away.
            ThresholdRebuildJob.objects.filter(pk=job_id).update(
                status="ready",
                completed_at=timezone.now(),
                error_message="",
                phase=latest[0],
                processed_items=latest[1],
                total_items=latest[2],
            )
    except BaseException as error:
        # BaseException, as Java catches Throwable: a worker shutting down mid-rebuild
        # (SystemExit/KeyboardInterrupt) still leaves the job failed rather than processing forever.
        logger.exception("Threshold rebuild job %s failed after %.0f ms", job_id, (time.monotonic() - started) * 1000)
        _mark_failed(job_id)
        if not isinstance(error, Exception):
            raise
        return
    finally:
        progress_connection.close()
    logger.info("Threshold rebuild job %s finished in %.0f ms", job_id, (time.monotonic() - started) * 1000)


def _retry_later(job_id: str) -> None:
    created_at = ThresholdRebuildJob.objects.filter(pk=job_id).values_list("created_at", flat=True).first()
    if created_at is None:
        return
    if created_at < timezone.now() - LOCK_RETRY_DEADLINE:
        logger.error(
            "Threshold rebuild job %s could not get the athlete's rebuild lock within %s; marking it failed",
            job_id,
            LOCK_RETRY_DEADLINE,
        )
        _mark_failed(job_id)
        return
    if settings.CELERY_TASK_ALWAYS_EAGER:
        # Tests: a countdown would run straight away, and a test holding the lock wants the job
        # left alone - as backend_java's inline mode.
        return
    from .tasks import run_threshold_rebuild

    try:
        run_threshold_rebuild.apply_async(args=[job_id], countdown=LOCK_RETRY_DELAY_SECONDS)
    except Exception:
        logger.exception("Could not requeue threshold rebuild job %s", job_id)
        _mark_failed(job_id)


def _mark_failed(job_id: str) -> None:
    try:
        ThresholdRebuildJob.objects.filter(pk=job_id).exclude(status__in=_FINISHED).update(
            status="failed", error_message=FAILURE_MESSAGE, completed_at=timezone.now()
        )
    except Exception:
        logger.exception("Could not mark threshold rebuild job %s failed", job_id)
