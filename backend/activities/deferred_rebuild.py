"""Issue #652: turns the athlete-wide threshold-ledger/TSS rebuild that follows a stream change
(unmerge, primary-source swap, detach, stream patch/unpatch/clean) into one queued
ThresholdRebuildJob, as a merge's has been since issue #648 - inline it can outlast CloudFront's
120s origin timeout.

A view or MCP tool opens ``deferred_threshold_rebuild(preview=...)`` around the action. While it is
open, activity_post_processing.recompute_after_merge records what it would have rebuilt (the
athlete, the fields, the earliest date) here instead of rebuilding; several records - unmerge
re-derives the target and the un-hidden source - become one job, from the earliest date. The job is
queued when the scope closes, after the action's own transaction has committed - as
queue_threshold_rebuild requires, and as merge_service queues a merge's. Nothing is queued for a
preview (rolled back with transaction.set_rollback, so the scope is told) or an action that raised.
Internal callers (ingest, batch undo) open no scope and keep rebuilding inline. Mirrors
backend_java's DeferredThresholdRebuild.
"""

import contextvars
import logging
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date

logger = logging.getLogger(__name__)

THRESHOLD_FIELDS = ("ftp", "critical_run_power", "threshold_pace")
REBUILD_QUEUED = "queued"
REBUILD_NOT_NEEDED = "not_needed"

# A preview's response: it changes nothing, so there is no rebuild to report.
PREVIEW_FIELDS = {"threshold_rebuild": None, "threshold_rebuild_job_id": None}


@dataclass
class _Pending:
    athlete: object
    activity: object
    fields: set[str] = field(default_factory=set)
    from_date: date | None = None


class DeferredRebuild:
    """One open scope. ``response_fields()`` says what the action queued, once the scope closed."""

    def __init__(self, preview: bool) -> None:
        self._preview = preview
        self._pending: list[_Pending] = []
        self._job_id: str | None = None

    def record(self, activity, fields: Iterable[str] | None, from_date: date) -> None:
        selected = set(THRESHOLD_FIELDS if fields is None else fields)
        if not selected:
            return
        pending = next((p for p in self._pending if p.athlete.pk == activity.athlete_id), None)
        if pending is None:
            # One job is one athlete's: another athlete's change (none of the actions makes one
            # today) gets a job of its own.
            pending = _Pending(athlete=activity.athlete, activity=activity)
            self._pending.append(pending)
        pending.fields |= selected
        if pending.from_date is None or from_date < pending.from_date:
            pending.from_date = from_date
            pending.activity = activity

    def _queue(self) -> None:
        from athletes.threshold_rebuild import queue_threshold_rebuild

        pending, self._pending = self._pending, []
        if self._preview:
            return
        for each in pending:
            try:
                job = queue_threshold_rebuild(each.athlete, each.activity, each.fields, each.from_date)
            except Exception:
                # The action has already committed, so it isn't failed with it (a 500 for a change
                # that was applied): logged, as queue_threshold_rebuild logs a broker failure, and the
                # response says nothing was queued. backend_java queues inside the action's
                # transaction instead, so there the same failure rolls the action back.
                logger.exception("Could not queue the threshold rebuild for activity %s", each.activity.pk)
                continue
            if job is not None:
                self._job_id = job.id

    def response_fields(self) -> dict[str, str | None]:
        """threshold_rebuild / threshold_rebuild_job_id for the action's response."""
        if self._preview:
            return dict(PREVIEW_FIELDS)
        if self._job_id is not None:
            return {"threshold_rebuild": REBUILD_QUEUED, "threshold_rebuild_job_id": self._job_id}
        return {"threshold_rebuild": REBUILD_NOT_NEEDED, "threshold_rebuild_job_id": None}


_current: contextvars.ContextVar[DeferredRebuild | None] = contextvars.ContextVar(
    "deferred_threshold_rebuild", default=None
)


@contextmanager
def deferred_threshold_rebuild(*, preview: bool = False) -> Iterator[DeferredRebuild]:
    """A scope inside another just joins it. Read response_fields() after the block."""
    outer = _current.get()
    if outer is not None:
        yield outer
        return
    scope = DeferredRebuild(preview)
    token = _current.set(scope)
    try:
        yield scope
    except BaseException:
        # The action failed, and its transaction rolled back: nothing to rebuild.
        scope._pending = []
        raise
    finally:
        _current.reset(token)
    scope._queue()


def defer(activity, fields: Iterable[str] | None, from_date: date) -> bool:
    """Records the rebuild into the open scope and returns True - or returns False, recording
    nothing, when none is open, for the caller to rebuild inline as before."""
    scope = _current.get()
    if scope is None:
        return False
    scope.record(activity, fields, from_date)
    return True
