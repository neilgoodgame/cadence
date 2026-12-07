"""The merge endpoint's threshold_rebuild option and the ThresholdRebuildJob it queues. Celery runs
eagerly under test (config/settings_test.py), so a queued job has already finished when the merge
returns. Mirrors backend_java's ThresholdRebuildJobIntegrationTest and ThresholdRebuildJobServiceTest."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

from django.test import TestCase

from accounts.models import User
from activities.models import Record
from activities.tests.helpers import _bearer_client, _make_activity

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

    def test_an_unfinished_job_sends_retry_after(self):
        job = ThresholdRebuildJob.objects.create(athlete=self.athlete, fields=["ftp"], from_date=date(2026, 3, 1))

        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/threshold-rebuild-jobs/{job.id}")

        self.assertEqual(response.json()["status"], "queued")
        self.assertEqual(response["Retry-After"], "2")

    def test_a_failing_rebuild_marks_the_job_failed_with_a_generic_message(self):
        job = ThresholdRebuildJob.objects.create(athlete=self.athlete, fields=["ftp"], from_date=date(2026, 3, 1))

        with patch(
            "uploads.processing.recompute_after_duplicate_change",
            side_effect=RuntimeError("could not execute statement [select secret_column ...]"),
        ):
            run_job(job.id)

        job.refresh_from_db()
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.error_message, FAILURE_MESSAGE)
        self.assertIsNotNone(job.completed_at)

    def test_a_finished_job_is_not_run_again(self):
        job = ThresholdRebuildJob.objects.create(
            athlete=self.athlete, fields=["ftp"], from_date=date(2026, 3, 1), status="ready"
        )

        with patch("uploads.processing.recompute_after_duplicate_change") as cascade:
            run_job(job.id)

        cascade.assert_not_called()
