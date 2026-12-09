"""The merge endpoint's threshold_rebuild option and the ThresholdRebuildJob it queues. Celery runs
eagerly under test (config/settings_test.py), so a queued job has already finished when the merge
returns. Mirrors backend_java's ThresholdRebuildJobIntegrationTest and ThresholdRebuildJobServiceTest."""

import threading
import time
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from accounts.models import User
from activities.models import Activity, Record
from activities.tests.helpers import _bearer_client, _make_activity
from core.exceptions import ConflictError
from uploads.processing import recompute_tss_for_athlete

from . import rebuild_lock
from .models import ThresholdRebuildJob
from .threshold_rebuild import FAILURE_MESSAGE, run_job


class ThresholdRebuildJobTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="rebuild-job@example.cc", password="x", name="Athlete")
        self.start = datetime(2026, 3, 1, 9, 0, 0, tzinfo=UTC)

    def _activity(self, sport="bike", name="Ride"):
        activity = _make_activity(self.athlete, sport=sport, start_date=self.start, moving_time=600, name=name)
        for t in range(10):
            Record.objects.create(
                activity=activity, t=t, ts=self.start + timedelta(seconds=t), power=200 + t, cadence=85
            )
        return activity

    def _merge(self, target, source, **extra):
        body = {"source_id": source.id, "fields": ["power"], "null_policy": "keep_original", "offset_seconds": 0}
        body.update(extra)
        return _bearer_client(self.athlete).post(f"/v1/activities/{target.id}/merge", body, format="json")

    def test_merge_queues_the_rebuild_by_default_and_the_job_reports_its_outcome(self):
        target = self._activity(name="Target")
        source = self._activity(name="Source")

        response = self._merge(target, source)

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["threshold_rebuild"], "queued")
        self.assertEqual(body["threshold_rebuild_activity_count"], 2)
        job_id = body["threshold_rebuild_job_id"]
        self.assertTrue(job_id.startswith("trb_"))

        job_response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/threshold-rebuild-jobs/{job_id}"
        )
        self.assertEqual(job_response.status_code, 200)
        self.assertNotIn("Retry-After", job_response)
        job = job_response.json()
        self.assertEqual(job["object"], "threshold_rebuild_job")
        self.assertEqual(job["status"], "ready")
        self.assertEqual(job["fields"], ["ftp"])
        self.assertEqual(job["activity_id"], target.id)
        self.assertEqual(job["from_date"], "2026-03-01")
        self.assertEqual(job["phase"], "tss")
        self.assertEqual(job["error_message"], "")
        self.assertIsNotNone(job["completed_at"])

    def test_skip_saves_the_merge_without_queuing_a_job(self):
        target = self._activity(name="Target")
        source = self._activity(name="Source")

        with patch("uploads.processing.recompute_after_duplicate_change") as cascade:
            response = self._merge(target, source, threshold_rebuild="skip")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIsNotNone(body["merge_id"])
        self.assertEqual(body["threshold_rebuild"], "skipped")
        self.assertIsNone(body["threshold_rebuild_job_id"])
        self.assertFalse(ThresholdRebuildJob.objects.filter(athlete=self.athlete).exists())
        cascade.assert_not_called()
        # The target's own stats are still re-derived straight away.
        target.refresh_from_db()
        self.assertIsNotNone(target.avg_power)

    def test_a_merge_of_sports_with_no_threshold_needs_no_rebuild(self):
        target = self._activity(sport="swim", name="Target")
        source = self._activity(sport="swim", name="Source")

        response = self._merge(target, source)

        self.assertEqual(response.json()["threshold_rebuild"], "not_needed")
        self.assertIsNone(response.json()["threshold_rebuild_activity_count"])
        self.assertFalse(ThresholdRebuildJob.objects.filter(athlete=self.athlete).exists())

    def test_preview_reports_no_rebuild_and_queues_nothing(self):
        target = self._activity(name="Target")
        source = self._activity(name="Source")
        # Before the target's date, so the rebuild doesn't reach it and it isn't counted.
        earlier = self._activity(sport="run", name="Earlier")
        earlier.start_date = self.start - timedelta(days=1)
        earlier.save(update_fields=["start_date"])

        response = self._merge(target, source, preview=True)

        self.assertIsNone(response.json()["threshold_rebuild"])
        # The target and the (unhidden) source, both on the target's date.
        self.assertEqual(response.json()["threshold_rebuild_activity_count"], 2)
        self.assertFalse(ThresholdRebuildJob.objects.filter(athlete=self.athlete).exists())

    def test_a_preview_that_hides_the_source_leaves_it_out_of_the_count(self):
        target = self._activity(name="Target")
        source = self._activity(name="Source")

        response = self._merge(target, source, preview=True, hide_source=True)

        self.assertEqual(response.json()["threshold_rebuild_activity_count"], 1)

    def test_a_preview_ignores_a_hide_source_that_cannot_apply_but_the_merge_still_refuses_it(self):
        target = self._activity(name="Target")
        source = self._activity(name="Source")
        elsewhere = self._activity(name="Elsewhere")
        source.primary_activity = elsewhere
        source.save(update_fields=["primary_activity"])

        preview = self._merge(target, source, preview=True, hide_source=True)
        merge = self._merge(target, source, hide_source=True)

        self.assertEqual(preview.status_code, 200)
        self.assertEqual(merge.status_code, 400)

    def test_an_attach_preview_counts_the_rebuild_only_when_the_attach_would_swap_the_primary_stream(self):
        self.athlete.hr_source = "strap"
        self.athlete.save(update_fields=["hr_source"])
        target = _make_activity(self.athlete, sport="bike", start_date=self.start, moving_time=600, name="Target")
        source = _make_activity(self.athlete, sport="bike", start_date=self.start, moving_time=600, name="Source")
        for activity, heartrate in ((target, 140), (source, 150)):
            for t in range(10):
                Record.objects.create(activity=activity, t=t, ts=self.start + timedelta(seconds=t), heartrate=heartrate)
        body = {
            "fields": ["heartrate"],
            "null_policy": "keep_original",
            "offset_seconds": 0,
            "preview": True,
            "copy_mode": "attach",
        }

        swapping = self._merge(target, source, **body, source_kind="strap")
        not_swapping = self._merge(target, source, **body, source_kind="wrist")

        self.assertEqual(swapping.status_code, 200)
        self.assertIsNone(swapping.json()["merge_id"])
        self.assertEqual(swapping.json()["threshold_rebuild_activity_count"], 2)
        self.assertIsNone(not_swapping.json()["threshold_rebuild_activity_count"])

    def _hr_pair(self):
        self.athlete.hr_source = "strap"
        self.athlete.save(update_fields=["hr_source"])
        target = _make_activity(self.athlete, sport="bike", start_date=self.start, moving_time=600, name="Target")
        source = _make_activity(self.athlete, sport="bike", start_date=self.start, moving_time=600, name="Source")
        for activity, heartrate in ((target, 140), (source, 150)):
            for t in range(10):
                Record.objects.create(activity=activity, t=t, ts=self.start + timedelta(seconds=t), heartrate=heartrate)
        return target, source

    def test_an_attach_preview_with_hide_source_reports_the_count_with_the_source_hidden(self):
        target, source = self._hr_pair()
        body = {"fields": ["heartrate"], "offset_seconds": 0, "preview": True, "copy_mode": "attach"}

        swapping = self._merge(target, source, **body, source_kind="strap", hide_source=True).json()
        not_swapping = self._merge(target, source, **body, source_kind="wrist", hide_source=True).json()

        # Hiding the source takes it out of the count - with or without the swap.
        self.assertEqual(swapping["threshold_rebuild_activity_count"], 1)
        self.assertEqual(swapping["threshold_rebuild_activity_count_hiding_source"], 1)
        self.assertEqual(not_swapping["threshold_rebuild_activity_count"], 1)

    def test_an_attach_that_hides_the_source_without_a_swap_still_queues_its_sports_rebuild(self):
        target, source = self._hr_pair()

        response = self._merge(
            target,
            source,
            fields=["heartrate"],
            offset_seconds=0,
            copy_mode="attach",
            source_kind="wrist",
            hide_source=True,
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["threshold_rebuild"], "queued")
        job = ThresholdRebuildJob.objects.get(pk=body["threshold_rebuild_job_id"])
        self.assertEqual(job.fields, ["ftp"])

    def test_an_attach_without_a_swap_or_a_hide_needs_no_rebuild(self):
        target, source = self._hr_pair()

        body = self._merge(
            target, source, fields=["heartrate"], offset_seconds=0, copy_mode="attach", source_kind="wrist"
        ).json()

        self.assertEqual(body["threshold_rebuild"], "not_needed")
        self.assertIsNone(body["threshold_rebuild_job_id"])

    def test_inline_is_not_accepted_from_the_api(self):
        target = self._activity(name="Target")
        source = self._activity(name="Source")

        response = self._merge(target, source, threshold_rebuild="inline")

        self.assertEqual(response.status_code, 400)

    def test_another_athletes_job_is_not_found(self):
        other = User.objects.create_user(email="rebuild-job-other@example.cc", password="x", name="Other")
        target = self._activity(name="Target")
        source = self._activity(name="Source")
        job_id = self._merge(target, source).json()["threshold_rebuild_job_id"]

        response = _bearer_client(other).get(f"/v1/athletes/{other.id}/threshold-rebuild-jobs/{job_id}")

        self.assertEqual(response.status_code, 404)

    def test_a_caller_without_access_is_refused_alike_whether_or_not_the_job_exists(self):
        """Access is checked before the lookup, as Java does, so the answer says nothing about
        which job ids exist."""
        other = User.objects.create_user(email="rebuild-job-snoop@example.cc", password="x", name="Snoop")
        job = ThresholdRebuildJob.objects.create(athlete=self.athlete, fields=["ftp"], from_date=date(2026, 3, 1))
        base = f"/v1/athletes/{self.athlete.id}/threshold-rebuild-jobs"

        real = _bearer_client(other).get(f"{base}/{job.id}")
        made_up = _bearer_client(other).get(f"{base}/trb_doesnotexist")

        self.assertEqual(real.status_code, 403)
        self.assertEqual(made_up.status_code, 403)

    def test_the_affected_count_is_the_jobs_progress_total_with_a_duplicate_present(self):
        target = self._activity(name="Target")
        source = self._activity(name="Source")
        duplicate = self._activity(name="Duplicate")
        duplicate.primary_activity = target
        duplicate.save(update_fields=["primary_activity"])

        body = self._merge(target, source).json()

        job = ThresholdRebuildJob.objects.get(pk=body["threshold_rebuild_job_id"])
        self.assertEqual(job.phase, "tss")
        self.assertEqual(body["threshold_rebuild_activity_count"], 2)
        self.assertEqual(job.total_items, 2)

    def test_an_unfinished_job_sends_retry_after(self):
        job = ThresholdRebuildJob.objects.create(athlete=self.athlete, fields=["ftp"], from_date=date(2026, 3, 1))

        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/threshold-rebuild-jobs/{job.id}")

        self.assertEqual(response.json()["status"], "queued")
        self.assertEqual(response["Retry-After"], "2")

    def test_a_failing_rebuild_marks_the_job_failed_with_a_generic_message(self):
        job = ThresholdRebuildJob.objects.create(athlete=self.athlete, fields=["ftp"], from_date=date(2026, 3, 1))

        with patch(
            "uploads.processing.rebuild_ledgers",
            side_effect=RuntimeError("could not execute statement [select secret_column ...]"),
        ):
            run_job(job.id)

        job.refresh_from_db()
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.error_message, FAILURE_MESSAGE)
        self.assertIsNotNone(job.completed_at)

    def test_a_ledger_phase_that_fails_part_way_leaves_the_ledgers_as_they_were(self):
        """The ledger phase is one transaction: a failure in it rolls its writes back."""
        self.athlete.ftp = 250
        self.athlete.save(update_fields=["ftp"])
        job = ThresholdRebuildJob.objects.create(athlete=self.athlete, fields=["ftp"], from_date=date(2026, 3, 1))

        def ledger_phase_that_writes_then_fails(athlete, field, from_date):
            User.objects.filter(pk=athlete.pk).update(ftp=999)
            yield 1, 2
            raise RuntimeError("ledger failed")

        with patch("uploads.processing.rebuild_history_stream_from", side_effect=ledger_phase_that_writes_then_fails):
            run_job(job.id)

        job.refresh_from_db()
        self.assertEqual(job.status, "failed")
        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.ftp, 250)

    def test_a_conflict_inside_the_rebuild_fails_the_job_rather_than_retrying_it(self):
        """Issue #648 review: only the job's own lock wait means "try again later"; a
        ConflictError from inside the rebuild is a failure like any other."""
        job = ThresholdRebuildJob.objects.create(athlete=self.athlete, fields=["ftp"], from_date=date(2026, 3, 1))

        with (
            patch("uploads.processing.rebuild_ledgers", side_effect=ConflictError("inner conflict")),
            patch("athletes.threshold_rebuild._retry_later") as retry,
        ):
            run_job(job.id)

        retry.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, "failed")

    def test_a_failed_progress_write_is_skipped_rather_than_failing_the_rebuild(self):
        job = ThresholdRebuildJob.objects.create(athlete=self.athlete, fields=["ftp"], from_date=date(2026, 3, 1))

        def ledger_phase(athlete, fields, from_date, progress):
            progress("ftp", 1, 2)

        with (
            patch("uploads.processing.rebuild_ledgers", side_effect=ledger_phase),
            patch("athletes.threshold_rebuild.connections") as connections_,
        ):
            cursor = connections_.create_connection.return_value.cursor.return_value.__enter__.return_value
            cursor.execute.side_effect = RuntimeError("progress down")
            run_job(job.id)

        job.refresh_from_db()
        self.assertEqual(job.status, "ready")

    def test_a_tss_failure_keeps_the_rebuilt_ledgers_and_fails_the_job(self):
        """The ledgers commit before TSS is re-rated in batches (issue #648: so the job never holds
        activity rows locked for minutes). A failed batch leaves them, and the job is failed."""
        self._activity(name="Rated")
        self.athlete.ftp = 250
        self.athlete.save(update_fields=["ftp"])
        job = ThresholdRebuildJob.objects.create(athlete=self.athlete, fields=["ftp"], from_date=date(2026, 3, 1))

        def ledger_phase_that_writes(athlete, field, from_date):
            User.objects.filter(pk=athlete.pk).update(ftp=999)
            yield 1, 1

        with (
            patch("uploads.processing.rebuild_history_stream_from", side_effect=ledger_phase_that_writes),
            patch("uploads.processing.rerate_tss_batch", side_effect=RuntimeError("TSS failed")),
        ):
            run_job(job.id)

        job.refresh_from_db()
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.error_message, FAILURE_MESSAGE)
        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.ftp, 999)

    def test_tss_is_re_rated_in_batches_of_its_own(self):
        for index in range(5):
            self._activity(name=f"Batch {index}")
        job = ThresholdRebuildJob.objects.create(athlete=self.athlete, fields=["ftp"], from_date=date(2026, 3, 1))

        with (
            patch("athletes.threshold_rebuild.TSS_BATCH_SIZE", 2),
            patch("uploads.processing.rerate_tss_batch", return_value=0) as rerate,
        ):
            run_job(job.id)

        self.assertEqual([len(call.args[2]) for call in rerate.call_args_list], [2, 2, 1])
        job.refresh_from_db()
        self.assertEqual(job.status, "ready")
        self.assertEqual((job.phase, job.processed_items, job.total_items), ("tss", 5, 5))

    def test_a_tss_batch_skips_an_activity_hidden_since_its_ids_were_read(self):
        from uploads.processing import rerate_tss_batch, tss_candidate_ids_from

        kept = self._activity(name="Kept")
        hidden = self._activity(name="Hidden")
        ids = tss_candidate_ids_from(self.athlete, date(2026, 3, 1))
        self.assertIn(hidden.id, ids)
        Activity.objects.filter(pk=hidden.id).update(primary_activity=kept)

        with patch("uploads.processing.rate_activity", return_value=True) as rate:
            rerate_tss_batch(self.athlete, date(2026, 3, 1), ids)

        self.assertEqual([call.args[0].id for call in rate.call_args_list], [kept.id])

    def test_a_tss_batch_leaves_seconds_excluded_from_hr_metrics_out_as_every_re_rate_does(self):
        """Issue #648 review: the background rebuild scores HR as the manual recompute does - a
        second excluded from HR metrics (issue #636) is None, not its raw heart rate."""
        from uploads.processing import recompute_tss_for_athlete_from, rerate_tss_batch

        activity = self._activity(name="Excluded HR")
        Record.objects.filter(activity=activity).update(heartrate=150)
        Record.objects.filter(activity=activity, t__lt=3).update(hr_excluded=True)
        expected = [None, None, None] + [150] * 7

        with patch("uploads.processing.rate_activity", return_value=False) as rate:
            rerate_tss_batch(self.athlete, date(2026, 3, 1), [activity.id])
            recompute_tss_for_athlete_from(self.athlete, date(2026, 3, 1))

        self.assertEqual([call.args[3] for call in rate.call_args_list], [expected, expected])

    def test_a_broker_failure_still_returns_the_merge_and_fails_the_job(self):
        target = self._activity(name="Target")
        source = self._activity(name="Source")

        with patch("athletes.tasks.run_threshold_rebuild.delay", side_effect=ConnectionError("broker down")):
            response = self._merge(target, source)

        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.json()["merge_id"])
        job = ThresholdRebuildJob.objects.get(pk=response.json()["threshold_rebuild_job_id"])
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.error_message, FAILURE_MESSAGE)

    def test_a_preview_reports_the_count_both_with_and_without_hiding_the_source(self):
        target = self._activity(name="Target")
        source = self._activity(name="Source")

        body = self._merge(target, source, preview=True).json()

        self.assertEqual(body["threshold_rebuild_activity_count"], 2)
        self.assertEqual(body["threshold_rebuild_activity_count_hiding_source"], 1)

    def test_a_failure_before_the_rebuild_starts_still_fails_the_job(self):
        job = ThresholdRebuildJob.objects.create(athlete=self.athlete, fields=["ftp"], from_date=date(2026, 3, 1))

        with patch(
            "athletes.threshold_rebuild.connections.create_connection", side_effect=RuntimeError("too many clients")
        ):
            run_job(job.id)

        job.refresh_from_db()
        self.assertEqual(job.status, "failed")

    def test_hiding_a_source_dated_before_the_target_leaves_the_count_unchanged(self):
        """The source isn't a candidate when it's earlier than the target - nothing to take off."""
        target = self._activity(name="Target")
        source = _make_activity(
            self.athlete, sport="bike", start_date=self.start - timedelta(days=3), moving_time=600, name="Earlier"
        )

        body = self._merge(target, source, preview=True).json()

        self.assertEqual(body["threshold_rebuild_activity_count"], 1)
        self.assertEqual(body["threshold_rebuild_activity_count_hiding_source"], 1)

    def test_a_finished_job_is_not_run_again(self):
        job = ThresholdRebuildJob.objects.create(
            athlete=self.athlete, fields=["ftp"], from_date=date(2026, 3, 1), status="ready"
        )

        with patch("uploads.processing.rebuild_ledgers") as cascade:
            run_job(job.id)

        cascade.assert_not_called()


class AthleteRebuildLockTests(TransactionTestCase):
    """Issue #648: rebuild_lock keeps two athlete-wide rebuilds of one athlete from overlapping. The
    "other rebuild" is a session-level advisory lock on the same key, held on a connection of the
    test's own - the same key a running ThresholdRebuildJob holds. A
    TransactionTestCase, so the two connections really are separate sessions."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="rebuild-lock@example.cc", password="x", name="Athlete")
        self.other = connections.create_connection(DEFAULT_DB_ALIAS)
        # The background test releases it from a timer thread.
        self.other.inc_thread_sharing()
        with self.other.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", [f"threshold-rebuild:{self.athlete.id}"])

    def tearDown(self):
        self.other.close()
        self.other.dec_thread_sharing()

    def _release(self):
        with self.other.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_unlock(hashtextextended(%s, 0))", [f"threshold-rebuild:{self.athlete.id}"]
            )

    def test_a_request_gives_up_with_a_conflict_while_another_rebuild_holds_the_lock(self):
        with patch.object(rebuild_lock, "REQUEST_WAIT_SECONDS", 0.5), self.assertRaises(ConflictError):
            with transaction.atomic():
                recompute_tss_for_athlete(self.athlete)
        self._release()
        with transaction.atomic():
            self.assertEqual(recompute_tss_for_athlete(self.athlete), 0)

    def test_background_work_waits_for_the_other_rebuild_to_finish(self):
        timer = threading.Timer(0.5, self._release)
        timer.start()
        started = time.monotonic()
        # A short ceiling, so a release that never comes fails the test rather than hanging it.
        with (
            patch.object(rebuild_lock, "BACKGROUND_WAIT_SECONDS", 10),
            rebuild_lock.background_wait(),
            transaction.atomic(),
        ):
            recompute_tss_for_athlete(self.athlete)
        timer.join()
        self.assertGreaterEqual(time.monotonic() - started, 0.4)

    def test_an_inline_merge_takes_the_lock_before_writing_anything(self):
        """Ingest-time auto-merge: waiting for the lock only once the merge had written the
        target's rows could deadlock against a background rebuild that needs them (issue #648)."""
        from activities.merge_service import run_merge

        start = datetime(2026, 3, 1, 9, 0, 0, tzinfo=UTC)
        target = _make_activity(self.athlete, sport="bike", start_date=start, moving_time=600, name="Target")
        source = _make_activity(self.athlete, sport="bike", start_date=start, moving_time=600, name="Source")
        for activity, power in ((target, 150), (source, 250)):
            for t in range(10):
                Record.objects.create(activity=activity, t=t, ts=start + timedelta(seconds=t), power=power)

        with (
            patch.object(rebuild_lock, "REQUEST_WAIT_SECONDS", 0.5),
            patch("activities.merge_service.apply_merge_fields") as apply_fields,
            self.assertRaises(ConflictError),
        ):
            run_merge(target.id, source.id, ["power"], "keep_original", offset_seconds=0)

        apply_fields.assert_not_called()

    def test_a_threshold_refresh_is_a_ledger_writer_and_waits_for_the_lock(self):
        from .threshold_history import refresh_field

        with patch.object(rebuild_lock, "REQUEST_WAIT_SECONDS", 0.5), self.assertRaises(ConflictError):
            refresh_field(self.athlete, "ftp")

    def test_a_celery_task_waits_as_background_work_does(self):
        from celery.signals import task_postrun, task_prerun

        self.assertFalse(rebuild_lock._background.get())
        task_prerun.send(sender=None, task_id="task-1", task=None, args=(), kwargs={})
        try:
            self.assertTrue(rebuild_lock._background.get())
        finally:
            task_postrun.send(sender=None, task_id="task-1", task=None, args=(), kwargs={}, retval=None, state="")
        self.assertFalse(rebuild_lock._background.get())

    def test_a_rebuild_called_outside_a_transaction_still_takes_the_lock(self):
        # recompute_tss_for_athlete opens its own transaction, as Java's @Transactional does, so an
        # upload task or the manual recompute calling it bare can't overlap the other rebuild.
        with patch.object(rebuild_lock, "REQUEST_WAIT_SECONDS", 0.5), self.assertRaises(ConflictError):
            recompute_tss_for_athlete(self.athlete)
        self._release()
        self.assertEqual(recompute_tss_for_athlete(self.athlete), 0)

    def test_acquire_outside_a_transaction_refuses_rather_than_doing_nothing(self):
        self._release()
        with self.assertRaises(RuntimeError):
            rebuild_lock.acquire(self.athlete.id)
        # Unless the athlete's session lock is held - the manual recompute's stream.
        with rebuild_lock.session_lock(self.athlete.id):
            rebuild_lock.acquire(self.athlete.id)
        with self.assertRaises(RuntimeError):
            rebuild_lock.acquire(self.athlete.id)

    def test_a_second_run_of_a_job_waits_for_the_first_and_then_does_nothing(self):
        """Celery delivering the task again while the first run is going: the second run waits for
        the rebuild lock rather than resetting the first's progress, then finds the job ready."""
        job = ThresholdRebuildJob.objects.create(
            athlete=self.athlete,
            fields=["ftp"],
            from_date=date(2026, 3, 1),
            status="processing",
            phase="ftp",
            processed_items=40,
            total_items=100,
        )

        def first_run_finishes():
            ThresholdRebuildJob.objects.filter(pk=job.pk).update(status="ready", processed_items=100)
            self._release()

        timer = threading.Timer(0.5, first_run_finishes)
        timer.start()
        with (
            patch("athletes.threshold_rebuild.LOCK_WAIT_SECONDS", 10),
            patch("uploads.processing.rebuild_ledgers") as cascade,
        ):
            run_job(job.id)
        timer.join()

        cascade.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, "ready")
        self.assertEqual(job.processed_items, 100)

    def test_the_manual_history_recompute_is_a_409_up_front_while_another_rebuild_runs(self):
        url = f"/v1/athletes/{self.athlete.id}/recompute-threshold-history?field=ftp"
        with patch.object(rebuild_lock, "REQUEST_WAIT_SECONDS", 0.5):
            busy = _bearer_client(self.athlete).post(url)
        self.assertEqual(busy.status_code, 409)

        self._release()
        done = _bearer_client(self.athlete).post(url)
        self.assertEqual(done.status_code, 200)
        self.assertIn("event: done", b"".join(done.streaming_content).decode())
        done.close()
        # The stream let go of the lock: another rebuild can take it straight away.
        with patch.object(rebuild_lock, "REQUEST_WAIT_SECONDS", 0.5), transaction.atomic():
            self.assertEqual(recompute_tss_for_athlete(self.athlete), 0)

    def test_a_run_that_gives_up_on_the_lock_leaves_the_job_alone(self):
        """A redelivered task waiting out the whole lock wait while the first run is still going
        mustn't mark that run's job failed."""
        job = ThresholdRebuildJob.objects.create(
            athlete=self.athlete, fields=["ftp"], from_date=date(2026, 3, 1), status="processing"
        )

        with patch("athletes.threshold_rebuild.LOCK_WAIT_SECONDS", 0.5):
            run_job(job.id)

        job.refresh_from_db()
        self.assertEqual(job.status, "processing")
        self._release()

    def test_a_run_that_gives_up_on_the_lock_past_the_retry_deadline_fails_the_job(self):
        """Issue #648 review: a lock that never comes free (stuck or leaked) doesn't keep the job
        queued forever."""
        from athletes.threshold_rebuild import LOCK_RETRY_DEADLINE

        job = ThresholdRebuildJob.objects.create(athlete=self.athlete, fields=["ftp"], from_date=date(2026, 3, 1))
        ThresholdRebuildJob.objects.filter(pk=job.id).update(
            created_at=timezone.now() - LOCK_RETRY_DEADLINE - timedelta(minutes=1)
        )

        with patch("athletes.threshold_rebuild.LOCK_WAIT_SECONDS", 0.5):
            run_job(job.id)

        job.refresh_from_db()
        self.assertEqual(job.status, "failed")
        self._release()

    def test_the_history_stream_reports_an_error_if_it_loses_the_lock_after_the_check(self):
        url = f"/v1/athletes/{self.athlete.id}/recompute-threshold-history?field=ftp"
        with (
            patch.object(rebuild_lock, "wait_until_free"),
            patch.object(rebuild_lock, "REQUEST_WAIT_SECONDS", 0.5),
        ):
            response = _bearer_client(self.athlete).post(url)
            body = b"".join(response.streaming_content).decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn("event: error", body)
        self.assertNotIn("event: done", body)
        self._release()

    def test_a_failed_unlock_closes_the_connection_so_the_lock_does_not_leak(self):
        """Issue #648 review: a session lock whose unlock fails mustn't stay held on a connection
        that lives on - closing it ends the session, and the lock with it."""
        other_athlete = User.objects.create_user(email="rebuild-lock-unlock@example.cc", password="x", name="Other")
        key = f"threshold-rebuild:{other_athlete.id}"
        failing_unlock = patch.object(rebuild_lock, "_key", side_effect=RuntimeError("unlock failed"))
        with rebuild_lock.session_lock(other_athlete.id):
            failing_unlock.start()
        failing_unlock.stop()

        with self.other.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", [key])
            self.assertTrue(cursor.fetchone()[0])
            cursor.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", [key])
        self._release()

    def test_a_failed_inner_unlock_leaves_no_outer_lock_counted_as_held(self):
        """Closing the connection after a failed unlock ends the outer session lock too, so it
        mustn't still be counted - or acquire() outside a transaction would skip a lock that's gone."""
        other_athlete = User.objects.create_user(email="rebuild-lock-nested-fail@example.cc", password="x", name="O")
        failing_unlock = patch.object(rebuild_lock, "_key", side_effect=RuntimeError("unlock failed"))
        with rebuild_lock.session_lock(other_athlete.id):
            with rebuild_lock.session_lock(other_athlete.id):
                failing_unlock.start()
            failing_unlock.stop()
            self.assertEqual(rebuild_lock._session_held(), {})
            with self.assertRaises(RuntimeError):
                rebuild_lock.acquire(other_athlete.id)
        self._release()

    def test_nested_session_locks_for_one_athlete_keep_the_outer_one_held(self):
        """Issue #648 review: Postgres session locks stack, so the inner block's exit must leave
        the outer one's bookkeeping alone - or the outer block's own acquire() would raise."""
        other_athlete = User.objects.create_user(email="rebuild-lock-nested@example.cc", password="x", name="Other")
        with rebuild_lock.session_lock(other_athlete.id):
            with rebuild_lock.session_lock(other_athlete.id):
                rebuild_lock.acquire(other_athlete.id)
            rebuild_lock.acquire(other_athlete.id)
        with self.assertRaises(RuntimeError):
            rebuild_lock.acquire(other_athlete.id)
        self._release()

    def test_wait_until_free_closes_the_connection_when_its_unlock_fails(self):
        """Issue #648 review: it used to unlock with a bare execute, so a failed unlock was a 500
        and left the lock held on the worker's long-lived connection."""
        other_athlete = User.objects.create_user(email="rebuild-lock-wuf@example.cc", password="x", name="Other")
        key = f"threshold-rebuild:{other_athlete.id}"
        calls = []

        def key_that_fails_to_unlock(athlete_id):
            calls.append(athlete_id)
            if len(calls) > 1:
                raise RuntimeError("unlock failed")
            return f"threshold-rebuild:{athlete_id}"

        with patch.object(rebuild_lock, "_key", side_effect=key_that_fails_to_unlock):
            rebuild_lock.wait_until_free(other_athlete.id)  # does not raise

        self.assertIsNone(connections[DEFAULT_DB_ALIAS].connection)
        with self.other.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", [key])
            self.assertTrue(cursor.fetchone()[0])
            cursor.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", [key])
        self._release()

    def test_athletes_with_distinct_ids_get_distinct_lock_keys(self):
        """The key is a 64-bit hash (hashtextextended), not hashtext's 32-bit one."""
        with connections[DEFAULT_DB_ALIAS].cursor() as cursor:
            cursor.execute("SELECT pg_typeof(hashtextextended(%s, 0))::text", ["threshold-rebuild:x"])
            self.assertEqual(cursor.fetchone()[0], "bigint")
        self._release()

    def test_another_athlete_does_not_wait(self):
        other_athlete = User.objects.create_user(email="rebuild-lock-other@example.cc", password="x", name="Other")
        with transaction.atomic():
            self.assertEqual(recompute_tss_for_athlete(other_athlete), 0)
        self._release()
