"""Issue #652: unmerge, primary-source swap, detach and stream patch/unpatch/clean queue the
athlete-wide threshold-ledger/TSS rebuild as a ThresholdRebuildJob (deferred_rebuild), as a merge
does, instead of running it inside the request. Mirrors backend_java's
DeferredThresholdRebuildIntegrationTest."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase

from accounts.models import User
from athletes.models import ThresholdRebuildJob

from ..activity_post_processing import recompute_after_merge
from ..deferred_rebuild import deferred_threshold_rebuild
from ..models import Record
from .helpers import _bearer_client, _make_activity


class DeferredRebuildTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="deferred-rebuild@example.cc", password="x", name="A")
        self.start = datetime(2026, 6, 1, 18, 0, 0, tzinfo=UTC)

    def _activity(self, start=None, name="Run"):
        start = start or self.start
        activity = _make_activity(self.athlete, sport="run", start_date=start, moving_time=300, name=name)
        Record.objects.bulk_create(
            Record(
                activity=activity,
                t=t,
                ts=start + timedelta(seconds=t),
                heartrate=200 if 100 <= t < 110 else 130,
            )
            for t in range(300)
        )
        return activity

    def test_a_stream_clean_queues_one_rebuild_job_and_a_preview_queues_none(self):
        activity = self._activity()
        # Issue #732: heart rate only reaches a threshold ledger through the decay load, and only
        # for an activity without usable power - so that is what this one is.
        User.objects.filter(pk=self.athlete.pk).update(threshold_decay_enabled=True, lthr=165)
        client = _bearer_client(self.athlete)
        clean = f"/v1/activities/{activity.id}/streams/clean"
        body = {"field": "heartrate", "segments": [[100, 109]]}

        previewed = client.post(clean, {**body, "preview": True}, format="json").json()
        self.assertIsNone(previewed["threshold_rebuild"])
        self.assertIsNone(previewed["threshold_rebuild_job_id"])
        self.assertFalse(ThresholdRebuildJob.objects.exists())

        applied = client.post(clean, body, format="json").json()
        self.assertEqual(applied["threshold_rebuild"], "queued")
        job = ThresholdRebuildJob.objects.get(pk=applied["threshold_rebuild_job_id"])
        self.assertEqual(job.activity_id, activity.id)
        self.assertEqual(job.from_date, date(2026, 6, 1))
        self.assertEqual(job.fields, ["critical_run_power", "threshold_pace"])

        undone = client.post(f"/v1/activities/{activity.id}/streams/unpatch", {}, format="json").json()
        self.assertEqual(undone["threshold_rebuild"], "queued")
        self.assertNotEqual(undone["threshold_rebuild_job_id"], applied["threshold_rebuild_job_id"])

    def test_several_changes_in_one_action_are_one_job_from_the_earliest_date(self):
        """Unmerge re-derives the target and the un-hidden source - one rebuild, not two."""
        later = self._activity(name="Later")
        earlier = self._activity(start=self.start - timedelta(days=10), name="Earlier")

        with patch("activities.activity_post_processing.recompute_after_duplicate_change") as inline:
            with deferred_threshold_rebuild() as rebuild:
                recompute_after_merge(later.id)
                recompute_after_merge(earlier.id)

        inline.assert_not_called()
        job = ThresholdRebuildJob.objects.get()
        self.assertEqual(rebuild.response_fields()["threshold_rebuild_job_id"], job.id)
        self.assertEqual(job.from_date, date(2026, 5, 22))
        self.assertEqual(job.activity_id, earlier.id)

    def test_the_job_is_queued_only_once_the_action_has_committed(self):
        """The Celery task has to see the change, so nothing is queued inside the action's own
        transaction - only when the scope closes after it."""
        activity = self._activity()
        with deferred_threshold_rebuild() as rebuild:
            with transaction.atomic():
                recompute_after_merge(activity.id)
                self.assertFalse(ThresholdRebuildJob.objects.exists())
            self.assertFalse(ThresholdRebuildJob.objects.exists())
        self.assertEqual(rebuild.response_fields()["threshold_rebuild"], "queued")
        self.assertTrue(ThresholdRebuildJob.objects.exists())

    def test_a_job_that_cannot_be_queued_does_not_fail_the_committed_action(self):
        activity = self._activity()
        with (
            patch("athletes.threshold_rebuild.queue_threshold_rebuild", side_effect=RuntimeError("db down")),
            self.assertLogs("activities.deferred_rebuild", level="ERROR"),
            deferred_threshold_rebuild() as rebuild,
        ):
            recompute_after_merge(activity.id)
        self.assertEqual(rebuild.response_fields()["threshold_rebuild"], "not_needed")

    def test_an_action_that_fails_queues_nothing(self):
        activity = self._activity()
        with self.assertRaises(RuntimeError), deferred_threshold_rebuild():
            recompute_after_merge(activity.id)
            raise RuntimeError("the action failed after recording its rebuild")
        self.assertFalse(ThresholdRebuildJob.objects.exists())

    def test_without_a_scope_the_rebuild_still_runs_inline(self):
        """Internal callers (ingest, batch undo) open no scope: unchanged."""
        activity = self._activity()
        with patch("activities.activity_post_processing.recompute_after_duplicate_change") as inline:
            recompute_after_merge(activity.id)
        inline.assert_called_once()
        self.assertFalse(ThresholdRebuildJob.objects.exists())
