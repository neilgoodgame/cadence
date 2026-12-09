import zipfile
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.db.models import QuerySet
from django.test import TestCase
from rest_framework.exceptions import ValidationError

from accounts.models import User
from activities.models import Activity

from ..fixtures_helpers import build_gpx, build_tcx, build_zip
from ..models import Upload, UploadBatch
from ..processing import UploadProcessingError
from ..services import create_batch_from_files
from .helpers import _bearer_client, _delegated_client


class ActivityBatchUploadViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")

    def test_batch_upload_processes_all_files(self):
        start = datetime(2026, 6, 4, 7, 0, tzinfo=UTC)
        zip_bytes = build_zip(
            {
                "ride1.tcx": build_tcx(start, duration_s=30, power=180),
                "ride2.tcx": build_tcx(start + timedelta(hours=2), duration_s=30, power=190),
            }
        )
        client = _bearer_client(self.athlete)
        response = client.post(
            "/v1/activities/batch", {"file": SimpleUploadedFile("rides.zip", zip_bytes)}, format="multipart"
        )
        self.assertEqual(response.status_code, 202)
        body = response.json()
        self.assertEqual(body["object"], "upload_batch")
        batch_id = body["id"]
        self.assertEqual(response["Location"], f"/v1/uploads/batches/{batch_id}")

        poll = client.get(f"/v1/uploads/batches/{batch_id}")
        poll_body = poll.json()
        self.assertEqual(poll_body["status"], "completed")
        self.assertEqual(
            poll_body["counts"], {"total": 2, "ready": 2, "processing": 0, "failed": 0, "duplicate": 0, "skipped": 0}
        )
        self.assertEqual(poll_body["progress"], 1.0)
        self.assertEqual(Activity.objects.filter(athlete=self.athlete).count(), 2)

    def test_duplicate_file_within_batch_is_skipped(self):
        start = datetime(2026, 6, 5, 7, 0, tzinfo=UTC)
        content = build_tcx(start, duration_s=20, power=150)
        zip_bytes = build_zip({"a.tcx": content, "b.tcx": content})
        client = _bearer_client(self.athlete)

        response = client.post(
            "/v1/activities/batch",
            {"file": SimpleUploadedFile("dupes.zip", zip_bytes), "on_duplicate": "skip"},
            format="multipart",
        )
        batch_id = response.json()["id"]
        poll = client.get(f"/v1/uploads/batches/{batch_id}").json()

        self.assertEqual(poll["counts"]["ready"], 1)
        self.assertEqual(poll["counts"]["duplicate"], 1)
        self.assertEqual(Activity.objects.filter(athlete=self.athlete).count(), 1)

        statuses = {u["filename"]: u["status"] for u in poll["uploads"]}
        self.assertEqual(statuses["a.tcx"], "ready")
        self.assertEqual(statuses["b.tcx"], "duplicate")

    def test_on_duplicate_replace_is_rejected(self):
        # Issue #665: replace mode was deleted (it removed the matched activity during
        # staging, skipped the gear-mileage backout, and no backend ever fully implemented
        # it). The request now 400s at validation - before any batch or upload row exists.
        start = datetime(2026, 6, 6, 7, 0, tzinfo=UTC)
        content = build_tcx(start, duration_s=20, power=160)
        client = _bearer_client(self.athlete)

        response = client.post(
            "/v1/activities/batch",
            {"file": SimpleUploadedFile("r.zip", build_zip({"ride.tcx": content})), "on_duplicate": "replace"},
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(UploadBatch.objects.count(), 0)
        self.assertEqual(Upload.objects.count(), 0)

    def test_no_activity_data_file_is_skipped_in_batch(self):
        zip_bytes = build_zip({"stub.tcx": build_tcx(datetime(2026, 6, 5, 10, 0, tzinfo=UTC), duration_s=20)})
        client = _bearer_client(self.athlete)

        with patch(
            "uploads.tasks.ingest_upload",
            side_effect=UploadProcessingError("no_activity_data", "FIT file contains no record messages."),
        ):
            response = client.post(
                "/v1/activities/batch", {"file": SimpleUploadedFile("stubs.zip", zip_bytes)}, format="multipart"
            )

        batch_id = response.json()["id"]
        poll = client.get(f"/v1/uploads/batches/{batch_id}").json()
        self.assertEqual(poll["status"], "completed")
        self.assertEqual(
            poll["counts"], {"total": 1, "ready": 0, "processing": 0, "failed": 0, "duplicate": 0, "skipped": 1}
        )
        self.assertEqual(poll["uploads"][0]["status"], "skipped")
        self.assertIsNone(poll["uploads"][0]["error"])

    def test_no_activity_data_single_upload_still_fails(self):
        content = build_gpx(datetime(2026, 6, 5, 11, 0, tzinfo=UTC), duration_s=20)
        client = _bearer_client(self.athlete)

        with patch(
            "uploads.tasks.ingest_upload",
            side_effect=UploadProcessingError("no_activity_data", "FIT file contains no record messages."),
        ):
            response = client.post(
                "/v1/activities", {"file": SimpleUploadedFile("stub.gpx", content)}, format="multipart"
            )

        upload = client.get(f"/v1/uploads/{response.json()['id']}").json()
        self.assertEqual(upload["status"], "failed")
        self.assertEqual(upload["error"]["code"], "no_activity_data")

    def test_all_duplicates_batch_completes_and_fires_webhook(self):
        start = datetime(2026, 6, 5, 9, 0, tzinfo=UTC)
        content = build_tcx(start, duration_s=20, power=150)
        client = _bearer_client(self.athlete)
        client.post(
            "/v1/activities/batch",
            {"file": SimpleUploadedFile("first.zip", build_zip({"ride.tcx": content}))},
            format="multipart",
        )

        with patch("uploads.tasks.fire_event") as mock_fire:
            response = client.post(
                "/v1/activities/batch",
                {"file": SimpleUploadedFile("again.zip", build_zip({"ride.tcx": content})), "on_duplicate": "skip"},
                format="multipart",
            )

        body = response.json()
        self.assertEqual(body["status"], "completed")
        self.assertEqual(
            body["counts"], {"total": 1, "ready": 0, "processing": 0, "failed": 0, "duplicate": 1, "skipped": 0}
        )
        events = [call.args[0] for call in mock_fire.call_args_list]
        self.assertIn("upload_batch.completed", events)

    def test_bad_zip_returns_400(self):
        response = _bearer_client(self.athlete).post(
            "/v1/activities/batch", {"file": SimpleUploadedFile("bad.zip", b"not a zip")}, format="multipart"
        )
        self.assertEqual(response.status_code, 400)

    def test_zip_with_no_supported_files_returns_400(self):
        zip_bytes = build_zip({"readme.txt": b"hello"})
        response = _bearer_client(self.athlete).post(
            "/v1/activities/batch", {"file": SimpleUploadedFile("empty.zip", zip_bytes)}, format="multipart"
        )
        self.assertEqual(response.status_code, 400)

    def test_batch_file_count_limit(self):
        zip_bytes = build_zip({f"f{i}.gpx": b"" for i in range(50001)})
        response = _bearer_client(self.athlete).post(
            "/v1/activities/batch", {"file": SimpleUploadedFile("toomany.zip", zip_bytes)}, format="multipart"
        )
        self.assertEqual(response.status_code, 400)

    def test_outsider_cannot_batch_upload(self):
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        zip_bytes = build_zip({"a.tcx": build_tcx(datetime(2026, 6, 7, 7, 0, tzinfo=UTC), duration_s=5)})
        response = client.post(
            "/v1/activities/batch", {"file": SimpleUploadedFile("x.zip", zip_bytes)}, format="multipart"
        )
        self.assertEqual(response.status_code, 403)


class UploadPollingPermissionTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")

    def test_outsider_cannot_poll_upload(self):
        content = build_gpx(datetime(2026, 6, 8, 7, 0, tzinfo=UTC), duration_s=5)
        client = _bearer_client(self.athlete)
        upload_id = client.post(
            "/v1/activities", {"file": SimpleUploadedFile("a.gpx", content)}, format="multipart"
        ).json()["id"]

        outsider_client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = outsider_client.get(f"/v1/uploads/{upload_id}")
        self.assertEqual(response.status_code, 403)

    def test_outsider_cannot_poll_batch(self):
        zip_bytes = build_zip({"a.tcx": build_tcx(datetime(2026, 6, 9, 7, 0, tzinfo=UTC), duration_s=5)})
        client = _bearer_client(self.athlete)
        batch_id = client.post(
            "/v1/activities/batch", {"file": SimpleUploadedFile("z.zip", zip_bytes)}, format="multipart"
        ).json()["id"]

        outsider_client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = outsider_client.get(f"/v1/uploads/batches/{batch_id}")
        self.assertEqual(response.status_code, 403)


class PartialStagingFailureTests(TestCase):
    """Issue #656 review (PR #658 round 2): when the staging loop dies partway through a batch,
    the children already staged must not be left queued with nobody to process them. The zip is
    unpacked lazily into create_batch_from_files, so a BadZipFile/CRC error on entry N lands
    mid-loop; the service now fails the undispatchable staged children, dispatches the healthy
    ones, and gives the batch its finalize before re-raising. Here the corrupt entry never
    becomes an Upload row at all (the stream raises before its create), so the batch is just the
    one healthy child - processed inline by eager Celery - and still settles. backend_java's
    UploadService.createBatchUpload has the same guard for its staging loop.
    """

    def setUp(self):
        self.athlete = User.objects.create_user(email="staging-fail@example.cc", password="x", name="Staging Fail")
        self.start = datetime(2026, 6, 20, 7, 0, tzinfo=UTC)

    def test_staging_failure_dispatches_staged_children_and_finalizes(self):
        def files_with_corrupt_tail():
            yield "a.tcx", build_tcx(self.start, duration_s=20, power=150)
            raise zipfile.BadZipFile("Corrupt zip file: bad CRC")

        with self.assertRaises(zipfile.BadZipFile):
            create_batch_from_files(self.athlete.pk, "half.zip", "skip", files_with_corrupt_tail())

        batch = UploadBatch.objects.get(filename="half.zip")
        self.assertEqual(batch.status, "completed")
        self.assertEqual(Activity.objects.filter(athlete=self.athlete).count(), 1)
        upload = Upload.objects.get(batch=batch, filename="a.tcx")
        self.assertEqual(upload.status, "ready")

    def test_a_cleanup_failure_does_not_hide_the_staging_failure(self):
        # PR #658 review (round 3): dispatch + sweep must not run bare in a finally - a
        # cleanup error there would replace the staging failure as the reported cause
        # (chained in Python, replaced outright in Java's catch). Dead broker here: the
        # caller still gets the BadZipFile and the cleanup failure is logged separately.
        # The batch does stay processing - the cleanup abandoned - which is the trade-off
        # both backends' comments document.
        def files_with_corrupt_tail():
            yield "a.tcx", build_tcx(self.start, duration_s=20, power=150)
            raise zipfile.BadZipFile("Corrupt zip file: bad CRC")

        dispatched = []

        class DeadBroker:
            def delay(self, upload_id):
                dispatched.append(upload_id)
                raise RuntimeError("broker down")

        with (
            patch("uploads.services.process_upload_task", DeadBroker()),
            self.assertLogs("uploads.services", level="ERROR"),
        ):
            with self.assertRaises(zipfile.BadZipFile):
                create_batch_from_files(self.athlete.pk, "half2.zip", "skip", files_with_corrupt_tail())

        self.assertEqual(len(dispatched), 1)  # cleanup attempted its dispatch, then died
        batch = UploadBatch.objects.get(filename="half2.zip")
        self.assertEqual(batch.status, "processing")  # abandoned cleanup, by design

    def test_a_failing_mark_failed_update_does_not_hide_the_staging_failure(self):
        # Issue #661: the cleanup's mark-failed update ran unguarded, before the guarded
        # dispatch - a database dead enough to fail staging can fail this too, and its
        # DatabaseError would be what the caller sees instead of the BadZipFile. The new
        # guard is also separate from the dispatch's, not shared: the plausible-real case
        # for this test is staging having died in storage with a healthy database behind
        # it, so after logging the update failure the cleanup must still dispatch the
        # healthy child (eager Celery runs it here) and sweep the batch to completion.
        def files_with_corrupt_tail():
            yield "a.tcx", build_tcx(self.start, duration_s=20, power=150)
            raise zipfile.BadZipFile("Corrupt zip file: bad CRC")

        real_update = QuerySet.update

        def dying_update(qs, **kwargs):
            # Scoped to the cleanup's mark-failed update: the finalizer claims its batch
            # with its own QuerySet.update (tasks._maybe_finalize_batch), so an
            # unscoped patch would fail the sweep's finalize too and hide the fact that
            # the healthy child settled.
            if kwargs.get("error_code") == "staging_failed":
                raise DatabaseError("db down")
            return real_update(qs, **kwargs)

        with (
            patch.object(QuerySet, "update", autospec=True, side_effect=dying_update),
            self.assertLogs("uploads.services", level="ERROR"),
        ):
            with self.assertRaises(zipfile.BadZipFile):
                create_batch_from_files(self.athlete.pk, "half3.zip", "skip", files_with_corrupt_tail())

        batch = UploadBatch.objects.get(filename="half3.zip")
        self.assertEqual(batch.status, "completed")  # dispatch + sweep still ran
        upload = Upload.objects.get(batch=batch, filename="a.tcx")
        self.assertEqual(upload.status, "ready")  # dispatched despite the failed update
        self.assertEqual(Activity.objects.filter(athlete=self.athlete).count(), 1)


class ReplaceRejectedAtServiceTests(TestCase):
    """Issue #665: the request path is covered by the HTTP tests above; this pins the
    service-level guard, which is what a direct caller of create_batch_from_files - the
    Garmin sync, or code not written yet - would hit. Same rule at both layers: replace
    raises before any batch row exists."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="replace-reject@example.cc", password="x", name="R Reject")

    def test_service_guard_rejects_replace_before_creating_a_batch(self):
        with self.assertRaises(ValidationError):
            create_batch_from_files(self.athlete.pk, "repl.zip", "replace", [("a.tcx", b"x")])
        self.assertEqual(UploadBatch.objects.count(), 0)
        self.assertEqual(Upload.objects.count(), 0)
