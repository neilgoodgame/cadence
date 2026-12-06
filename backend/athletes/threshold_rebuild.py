"""Runs the athlete-wide threshold-ledger/TSS rebuild (uploads.processing
.recompute_after_duplicate_change) as a ThresholdRebuildJob after the change that needs it,
instead of inside that change's request.

Why: a merge used to run this rebuild synchronously. From an activity months old it re-reads
every later activity's streams, which took about two minutes on staging - past CloudFront's 120s
origin timeout - so the merge committed but the browser got a 504. Now the merge returns the job
id in seconds; the client either moves on or polls
GET /v1/athletes/{id}/threshold-rebuild-jobs/{job_id} to show a progress bar.

The job runs as a Celery task (athletes.tasks.run_threshold_rebuild), the same as
BestEffortRecomputeJob. Unlike backend_java's ThresholdRebuildJobService it doesn't serialise
jobs per athlete or resume unfinished ones at startup: this backend isn't deployed, and Celery's
own delivery covers a worker restart for a queued task. Mirrors backend_java's
ThresholdRebuildJobService otherwise - keep the two in sync.
"""

import logging
import time
from collections.abc import Iterable
from datetime import date

from django.utils import timezone

from accounts.models import User
from activities.models import Activity

from .models import ThresholdRebuildJob

logger = logging.getLogger(__name__)

THRESHOLD_FIELDS = ("ftp", "critical_run_power", "threshold_pace")

# Progress rows are written at most this often (plus on every phase change and at the end of each
# phase), so a rebuild over thousands of activities isn't also thousands of writes.
PROGRESS_WRITE_INTERVAL_SECONDS = 1.0

# Shown to the athlete; the real cause is logged. An exception message can carry SQL or internal
# ids, so it isn't passed through.
FAILURE_MESSAGE = "The rebuild failed. Run it again from Preferences > Best efforts."


def queue_threshold_rebuild(
    athlete: User, activity: Activity | None, fields: Iterable[str], from_date: date
) -> ThresholdRebuildJob | None:
    """Records a queued rebuild of ``fields`` from ``from_date`` and hands it to Celery. Returns
    None, queuing nothing, when ``fields`` is empty - the rebuild would be a no-op. Call it after
    the change's own transaction has committed, so the task sees that change."""
    selected = set(fields)
    ordered = [field for field in THRESHOLD_FIELDS if field in selected]
    if not ordered:
        return None
    job = ThresholdRebuildJob.objects.create(athlete=athlete, activity=activity, fields=ordered, from_date=from_date)

    from .tasks import run_threshold_rebuild  # tasks imports this module

    run_threshold_rebuild.delay(job.id)
    return job


def run_job(job_id: str) -> None:
    job = ThresholdRebuildJob.objects.select_related("athlete").filter(pk=job_id).first()
    if job is None or job.status in ("ready", "failed"):
        return
    job.status = "processing"
    job.started_at = timezone.now()
    job.phase = None
    job.processed_items = 0
    job.total_items = None
    job.save(update_fields=["status", "started_at", "phase", "processed_items", "total_items"])

    from uploads.processing import recompute_after_duplicate_change

    last_phase: str | None = None
    last_write = 0.0

    def progress(phase: str, current: int, total: int) -> None:
        nonlocal last_phase, last_write
        now = time.monotonic()
        if phase == last_phase and current < total and now - last_write < PROGRESS_WRITE_INTERVAL_SECONDS:
            return
        last_phase, last_write = phase, now
        ThresholdRebuildJob.objects.filter(pk=job_id).update(phase=phase, processed_items=current, total_items=total)

    started = time.monotonic()
    logger.info(
        "Threshold rebuild job %s started: athlete %s, fields %s, from %s",
        job_id,
        job.athlete_id,
        job.fields,
        job.from_date,
    )
    try:
        recompute_after_duplicate_change(job.athlete, job.fields, from_date=job.from_date, progress=progress)
    except Exception:
        logger.exception("Threshold rebuild job %s failed after %.0f ms", job_id, (time.monotonic() - started) * 1000)
        ThresholdRebuildJob.objects.filter(pk=job_id).update(
            status="failed", error_message=FAILURE_MESSAGE, completed_at=timezone.now()
        )
        return
    ThresholdRebuildJob.objects.filter(pk=job_id).update(status="ready", completed_at=timezone.now())
    logger.info("Threshold rebuild job %s finished in %.0f ms", job_id, (time.monotonic() - started) * 1000)
