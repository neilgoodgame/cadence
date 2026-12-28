"""Issue #656: `_maybe_finalize_batch` claims the batch's completion with one conditional UPDATE,
so overlapping finalize calls (two Celery workers finishing a batch's last children at once, or a
child's task racing the staging sweep) can't queue two threshold rebuilds or fire
upload_batch.completed twice. The calls below are sequential - each one's transaction runs to
completion inside the test's transaction before the next starts - which is exactly the shape a
raced loser takes once it waits on the row lock: its UPDATE matches no row and it must do
nothing. Mirrors backend_java's UploadBatchFinalizerConcurrencyIntegrationTest.

The webhook fires synchronously after the finalizer's transaction block (see the comment there),
so `patch("uploads.tasks.fire_event")` sees those calls directly; the rebuild job row is created
inside the block, its Celery dispatch deferred to after the real-world commit."""

from datetime import UTC, datetime
from unittest.mock import patch

from django.db import DEFAULT_DB_ALIAS, connections
from django.test import TestCase

from accounts.models import User
from activities.tests.helpers import _make_activity
from athletes.models import ThresholdRebuildJob

from ..models import Upload, UploadBatch
from ..tasks import _maybe_finalize_batch


class FinalizeBatchClaimTests(TestCase):
    def setUp(self):
        # Django's TestCase rolls each test back, so the athlete-filtered job counts below see a
        # clean table; the athlete email and fixture names stay unique to this class anyway,
        # matching the repo-wide convention against fixture-literal collisions.
        self.athlete = User.objects.create_user(email="finalize-claim@example.cc", password="x", name="Claim Athlete")

    def _settled_marked_batch(self, tag: str) -> UploadBatch:
        """A batch with one READY marked upload - everything the finalizer needs past its
        pending-children check, without running the ingest pipeline."""
        batch = UploadBatch.objects.create(
            athlete=self.athlete,
            filename=f"{tag}.zip",
            on_duplicate="skip",
            on_overlap="mark",
            status="processing",
        )
        activity = _make_activity(self.athlete, name=f"Race {tag}", start_date=datetime(2026, 3, 10, 8, 0, tzinfo=UTC))
        Upload.objects.create(
            athlete=self.athlete,
            batch=batch,
            filename=f"{tag}.fit",
            file_hash=f"finalize-claim-{tag}",
            status="ready",
            overlap_action="marked",
            activity=activity,
        )
        return batch

    def _jobs(self):
        return ThresholdRebuildJob.objects.filter(athlete=self.athlete)

    def test_batch_measurement_can_come_from_a_multisport_leg(self):
        from datetime import timedelta

        from activities.models import Activity
        from athletes.models import ThresholdHistory

        batch = self._settled_marked_batch("multi")
        upload = batch.uploads.get()
        upload.overlap_action = ""
        upload.save()
        parent = upload.activity
        parent.sport = "multisport"
        parent.save()
        leg = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Leg", start_date=parent.start_date, parent_activity=parent
        )
        day = parent.start_date.date()
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            kind="measured",
            value_numeric=228,
            current_from=day,
            effective_from=day,
            source_activity=leg,
        )
        start = parent.start_date - timedelta(days=1)
        early = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Early", start_date=start, moving_time=60
        )
        for t in range(60):
            early.records.create(t=t, ts=start + timedelta(seconds=t), power=200)
        with self.captureOnCommitCallbacks(execute=True):
            _maybe_finalize_batch(batch.id)
        early.refresh_from_db()
        self.assertEqual(early.intensity, 0.877)

    def test_rating_failure_does_not_undo_claim_or_skip_duplicate_rebuild(self):
        batch = self._settled_marked_batch("rating-failure")
        with (
            patch("uploads.processing.rerate_first_measurements", side_effect=RuntimeError("failed")) as rate,
            patch("athletes.tasks.run_threshold_rebuild") as worker,
            self.assertLogs("uploads.tasks", level="ERROR"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            _maybe_finalize_batch(batch.id)
        rate.assert_called_once()
        worker.delay.assert_called_once()
        batch.refresh_from_db()
        self.assertEqual(batch.status, "completed")
        self.assertEqual(self._jobs().count(), 1)

    def test_finalizing_twice_queues_and_fires_exactly_once(self):
        batch = self._settled_marked_batch("twice")
        with patch("uploads.tasks.fire_event") as fire_event:
            _maybe_finalize_batch(str(batch.id))
            _maybe_finalize_batch(str(batch.id))

        self.assertEqual(self._jobs().count(), 1)
        self.assertEqual(fire_event.call_count, 1)
        batch.refresh_from_db()
        self.assertEqual(batch.status, "completed")
        self.assertIsNotNone(batch.completed_at)

    def test_a_batch_already_completed_requeues_and_refires_nothing(self):
        # The staging sweep finalizing a batch a task already finalized: the UPDATE's
        # status <> 'completed' clause is what stops the second pass, no reads involved.
        batch = self._settled_marked_batch("precompleted")
        batch.status = "completed"
        batch.save(update_fields=["status"])

        with patch("uploads.tasks.fire_event") as fire_event:
            _maybe_finalize_batch(str(batch.id))

        self.assertEqual(self._jobs().count(), 0)
        self.assertEqual(fire_event.call_count, 0)
        batch.refresh_from_db()
        self.assertIsNone(batch.completed_at)

    def test_pending_children_skip_the_claim_entirely(self):
        batch = self._settled_marked_batch("pending")
        Upload.objects.create(
            athlete=self.athlete,
            batch=batch,
            filename="pending.fit",
            file_hash="finalize-claim-pending-b",
            status="processing",
        )

        with patch("uploads.tasks.fire_event") as fire_event:
            _maybe_finalize_batch(str(batch.id))

        self.assertEqual(self._jobs().count(), 0)
        self.assertEqual(fire_event.call_count, 0)
        batch.refresh_from_db()
        self.assertEqual(batch.status, "processing")

    def test_finalizing_still_completes_the_batch_when_queueing_breaks_the_transaction(self):
        # PR #658 review: test_batch_finalize_still_completes_the_batch_when_queueing_fails
        # (test_overlap_on_import.py) patches in a RuntimeError, which never breaks the
        # transaction - a real queueing failure is a database error, and a database error
        # aborts Postgres' transaction, so every later query fails until the block unwinds to
        # a savepoint. Break it for real here (a failing statement on the same connection,
        # standing in for the job INSERT). With _queue_batch_rebuild in its own nested atomic,
        # the batch still completes and the webhook still fires; without the savepoint, the
        # serializer's children read inside the block raises and the whole finalize - claim
        # included - rolls back, leaving the batch processing.
        batch = self._settled_marked_batch("txabort")

        def aborting_queue(*args, **kwargs):
            with connections[DEFAULT_DB_ALIAS].cursor() as cursor:
                cursor.execute("SELECT cadence_test_no_such_fn_656()")

        with (
            patch("athletes.threshold_rebuild.queue_threshold_rebuild", side_effect=aborting_queue),
            patch("uploads.tasks.fire_event") as fire_event,
            self.assertLogs("uploads.tasks", level="ERROR"),
        ):
            _maybe_finalize_batch(str(batch.id))

        self.assertEqual(self._jobs().count(), 0)
        self.assertEqual(fire_event.call_count, 1)
        batch.refresh_from_db()
        self.assertEqual(batch.status, "completed")

    def test_unmarked_batch_completes_without_a_rebuild_but_still_fires(self):
        batch = self._settled_marked_batch("unmarked")
        Upload.objects.filter(batch=batch).update(overlap_action="")

        with patch("uploads.tasks.fire_event") as fire_event:
            _maybe_finalize_batch(str(batch.id))

        self.assertEqual(self._jobs().count(), 0)
        self.assertEqual(fire_event.call_count, 1)
        batch.refresh_from_db()
        self.assertEqual(batch.status, "completed")
