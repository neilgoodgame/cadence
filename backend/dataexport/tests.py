import gzip
import json
from datetime import UTC, date, datetime

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from activities.models import Activity, BestEffort, Lap, Record
from athletes.models import ExcludedThresholdCandidate, ThresholdHistory, ZoneSet
from authn.oauth_utils import issue_token_pair
from courses.models import Course
from gear.models import Bike, Component, ComponentInstallation, Shoe, ShoeModel, ShoeModelVersion
from races.models import Race, RaceComment
from scheduling.models import ScheduledWorkout
from workouts.models import Workout, WorkoutStep

from .export_writer import write_export
from .import_reader import read_import
from .models import DATA_TRANSFER_STEPS


def _bearer_client(user, scope="activities:read activities:write coach"):
    # A local copy, not a cross-app import - matches the existing convention of each app
    # having its own (uploads/tests/helpers.py, activities/tests/helpers.py both do the same).
    access_token, _ = issue_token_pair(user, scope=scope)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    return client


def _verified_user(**kwargs) -> User:
    # POST /v1/export and /v1/import both now 403 an unverified athlete (see
    # dataexport/views.py's _require_email_verified) - every user in this file exercises one or
    # the other, so this file's own fixtures need email_verified=True regardless (dedicated
    # coverage for the unverified-403 case itself lives in ExportImportGateTests below).
    return User.objects.create_user(email_verified=True, **kwargs)


def _make_activity(athlete: User, **kwargs) -> Activity:
    defaults = {
        "sport": "run",
        "environment": "outdoor",
        "name": "Activity",
        "start_date": datetime(2026, 1, 1, 7, 0, tzinfo=UTC),
        "moving_time": 1800,
        "distance_km": 5.0,
        "tss": 50,
    }
    defaults.update(kwargs)
    return Activity.objects.create(athlete=athlete, **defaults)


def _seed_full_account(athlete: User) -> dict:
    bike = Bike.objects.create(athlete=athlete, name="Road bike", kind="road")
    # #690 shape: the chain is athlete-owned with an installation window on the bike.
    chain = Component.objects.create(athlete=athlete, name="Chain", type="chain", limit_km=3000)
    ComponentInstallation.objects.create(component=chain, bike=bike, installed_on=date(2026, 1, 1))

    shoe_model = ShoeModel.objects.create(manufacturer="ImportTestCo", model="Roundtrip")
    smv = ShoeModelVersion.objects.create(shoe_model=shoe_model, version="v1")
    Shoe.objects.create(athlete=athlete, shoe_model_version=smv, name="Daily trainer")

    workout = Workout.objects.create(created_by=athlete, name="VO2 intervals", sport="run")
    WorkoutStep.objects.create(workout=workout, order=0, kind="block", end_type="time", duration=300, target_type="hr")

    parent = _make_activity(
        athlete, sport="multisport", name="Triathlon", start_date=datetime(2026, 1, 1, 7, 0, tzinfo=UTC)
    )
    child = _make_activity(
        athlete,
        sport="bike",
        name="Triathlon Bike Leg",
        start_date=datetime(2026, 1, 1, 8, 0, tzinfo=UTC),
        parent_activity=parent,
        workout=workout,
    )
    Lap.objects.create(activity=child, index=0, duration=600, distance_km=5.0)
    Record.objects.create(activity=child, t=0, ts=child.start_date, power=200, heartrate=140)

    Race.objects.create(athlete=athlete, name="Local 10k", date=date(2026, 1, 1), sport="bike", activity=child)
    ScheduledWorkout.objects.create(workout=workout, athlete=athlete, date=date(2026, 1, 1), activity=child)

    threshold_entry = ThresholdHistory.objects.create(
        athlete=athlete,
        field="ftp",
        value_numeric=250,
        source_activity=child,
        effective_from=date(2026, 1, 1),
        current_from=date(2026, 1, 1),
    )

    best_effort = BestEffort.objects.create(
        athlete=athlete,
        kind="cycling_power",
        window="5min",
        value=320.0,
        unit="watts",
        date=date(2026, 1, 1),
        activity=child,
    )

    return {
        "bike": bike,
        "workout": workout,
        "parent": parent,
        "child": child,
        "threshold_entry": threshold_entry,
        "best_effort": best_effort,
    }


class ExportImportRoundTripTests(TestCase):
    def setUp(self):
        self.source = _verified_user(email="export-source@example.cc", password="x", name="Source")
        self.target = _verified_user(email="export-target@example.cc", password="x", name="Target")
        _seed_full_account(self.source)

    def test_export_then_import_recreates_data_with_remapped_ids(self):
        source_client = _bearer_client(self.source)
        start = source_client.post("/v1/export")
        self.assertEqual(start.status_code, 202)
        export_id = start.json()["id"]

        status = source_client.get(f"/v1/export/{export_id}").json()
        self.assertEqual(status["status"], "ready")

        download = source_client.get(f"/v1/export/{export_id}/download")
        content = b"".join(download.streaming_content)

        target_client = _bearer_client(self.target)
        upload = target_client.post(
            "/v1/import", {"file": SimpleUploadedFile("export.json.gz", content)}, format="multipart"
        )
        self.assertEqual(upload.status_code, 202)
        import_id = upload.json()["id"]

        result = target_client.get(f"/v1/import/{import_id}").json()
        self.assertEqual(result["status"], "ready")
        counts = result["counts"]
        self.assertEqual(counts["activities_imported"], 2)
        self.assertEqual(counts["races_imported"], 1)
        self.assertEqual(counts["workouts_imported"], 1)
        self.assertEqual(counts["scheduled_workouts_imported"], 1)
        self.assertEqual(counts["bikes_imported"], 1)
        self.assertEqual(counts["shoes_imported"], 1)
        self.assertEqual(counts["components_imported"], 1)
        self.assertEqual(counts["threshold_history_imported"], 1)
        self.assertEqual(counts["best_efforts_imported"], 1)
        self.assertEqual(counts["items_skipped"], 0)

        imported_child = Activity.objects.get(athlete=self.target, name="Triathlon Bike Leg")
        imported_parent = Activity.objects.get(athlete=self.target, name="Triathlon")
        self.assertNotEqual(imported_child.id, self.child_id())
        self.assertEqual(imported_child.parent_activity_id, imported_parent.id)
        self.assertIsNotNone(imported_child.workout_id)
        self.assertEqual(Lap.objects.filter(activity=imported_child).count(), 1)
        self.assertEqual(Record.objects.filter(activity=imported_child).count(), 1)

        imported_threshold_entry = ThresholdHistory.objects.get(athlete=self.target)
        self.assertEqual(imported_threshold_entry.field, "ftp")
        self.assertEqual(imported_threshold_entry.value_numeric, 250)
        self.assertEqual(imported_threshold_entry.source_activity_id, imported_child.id)
        self.assertEqual(imported_threshold_entry.effective_from, date(2026, 1, 1))

        imported_best_effort = BestEffort.objects.get(athlete=self.target)
        self.assertEqual(imported_best_effort.kind, "cycling_power")
        self.assertEqual(imported_best_effort.window, "5min")
        self.assertEqual(imported_best_effort.value, 320.0)
        self.assertEqual(imported_best_effort.activity_id, imported_child.id)

        imported_race = Race.objects.get(athlete=self.target)
        self.assertEqual(imported_race.activity_id, imported_child.id)

        imported_scheduled = ScheduledWorkout.objects.get(athlete=self.target)
        self.assertEqual(imported_scheduled.activity_id, imported_child.id)
        self.assertEqual(imported_scheduled.status, "completed")

    def child_id(self):
        return Activity.objects.get(athlete=self.source, name="Triathlon Bike Leg").id


class ImportWorkoutAtomicityTests(TestCase):
    def test_a_bad_step_skips_the_whole_workout(self):
        athlete = _verified_user(email="atomic-style@example.cc", password="x", name="Atomic")
        good = {"kind": "block", "end_type": "time", "duration": 60, "target_type": "power"}
        bad = {**good, "target_style": "Range"}
        payload = {"workouts": [{"id": "wkt_old", "name": "Half", "sport": "bike", "steps": [good, bad]}]}
        client = _bearer_client(athlete)
        upload = client.post(
            "/v1/import",
            {"file": SimpleUploadedFile("export.json.gz", gzip.compress(json.dumps(payload).encode()))},
            format="multipart",
        )

        result = client.get(f"/v1/import/{upload.json()['id']}").json()

        self.assertEqual(result["counts"]["items_skipped"], 1)
        self.assertFalse(Workout.objects.filter(created_by=athlete).exists())


class ImportWorkoutPowerUnitTests(TestCase):
    """_import_workouts (unlike _replace_steps) builds its own steps directly from the
    imported file rather than going through the normal write path - a watts-unit power step's
    duration/TSS must still come out normalized to the *target* athlete's real FTP, not silently
    misinterpreted as a raw percentage (see workouts/calculations.py's normalize_power_units)."""

    def setUp(self):
        self.source = _verified_user(email="watts-source@example.cc", password="x", name="Source")
        self.target = _verified_user(email="watts-target@example.cc", password="x", name="Target", ftp=250)

        workout = Workout.objects.create(
            created_by=self.source, name="Watts block", sport="bike", duration=1200, tss=33
        )
        group = WorkoutStep.objects.create(workout=workout, order=0, kind="repeat", repeat=4)
        WorkoutStep.objects.create(
            workout=workout,
            parent=group,
            order=0,
            kind="block",
            end_type="time",
            duration=300,
            target_type="power",
            power_unit="watts",
            target_low=250,
            target_high=250,
        )

    def test_import_normalizes_watts_unit_step_against_the_target_athletes_real_ftp(self):
        source_client = _bearer_client(self.source)
        start = source_client.post("/v1/export")
        export_id = start.json()["id"]
        self.assertEqual(source_client.get(f"/v1/export/{export_id}").json()["status"], "ready")
        content = b"".join(source_client.get(f"/v1/export/{export_id}/download").streaming_content)

        target_client = _bearer_client(self.target)
        upload = target_client.post(
            "/v1/import", {"file": SimpleUploadedFile("export.json.gz", content)}, format="multipart"
        )
        import_id = upload.json()["id"]
        result = target_client.get(f"/v1/import/{import_id}").json()
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["counts"]["items_skipped"], 0)

        imported = Workout.objects.get(created_by=self.target, name="Watts block")
        # 250W at a 250W target FTP = 100% FTP, 4x5min -> same worked example as
        # workouts/tests.py's ComputeDurationAndTssTests.test_worked_example_repeat_group.
        self.assertEqual(imported.duration, 1200)
        self.assertEqual(imported.tss, 33)
        leaf = imported.steps.get(kind="block")
        self.assertEqual(leaf.power_unit, "watts")
        self.assertEqual(leaf.target_low, 250)  # the real, persisted value stays in watts


class ImportActivityDedupTests(TestCase):
    """Activities are deduplicated against the target athlete's existing ones by
    (date, sport, distance_km, moving_time) before creating a row - re-importing an athlete's
    own already-existing data (e.g. testing the export/import round trip against a live
    account) shouldn't duplicate every activity. Found live: exactly this corrupted a real
    account's activity history.

    Deliberately seeds only plain activities, not _seed_full_account's full equipment/workout
    set - re-importing a shoe/bike the athlete already has hits an unrelated, pre-existing gap
    (equipment import isn't savepoint-isolated per item, so a unique-constraint conflict
    aborts the whole transaction) that's out of scope for this fix."""

    def setUp(self):
        self.athlete = _verified_user(email="dedup-target@example.cc", password="x", name="Dedup")
        self.run = _make_activity(
            self.athlete,
            sport="run",
            name="Morning run",
            start_date=datetime(2026, 1, 1, 7, 0, tzinfo=UTC),
            moving_time=1800,
            distance_km=5.0,
        )
        self.ride = _make_activity(
            self.athlete,
            sport="bike",
            name="Evening ride",
            start_date=datetime(2026, 1, 2, 18, 0, tzinfo=UTC),
            moving_time=3600,
            distance_km=30.0,
        )

    def _export_then_import_into_self(self) -> dict:
        client = _bearer_client(self.athlete)
        start = client.post("/v1/export")
        export_id = start.json()["id"]
        client.get(f"/v1/export/{export_id}")
        download = client.get(f"/v1/export/{export_id}/download")
        content = b"".join(download.streaming_content)

        upload = client.post("/v1/import", {"file": SimpleUploadedFile("export.json.gz", content)}, format="multipart")
        import_id = upload.json()["id"]
        result = client.get(f"/v1/import/{import_id}").json()
        self.assertEqual(result["status"], "ready")
        return result["counts"]

    def test_reimporting_the_same_athletes_own_export_does_not_duplicate_activities(self):
        before_count = Activity.objects.filter(athlete=self.athlete).count()

        counts = self._export_then_import_into_self()

        self.assertEqual(counts["activities_imported"], 0)
        self.assertEqual(counts["items_skipped"], 2)  # both matched an existing activity
        self.assertEqual(Activity.objects.filter(athlete=self.athlete).count(), before_count)

    def test_an_activity_that_no_longer_matches_is_reimported_not_deduped(self):
        client = _bearer_client(self.athlete)
        start = client.post("/v1/export")
        export_id = start.json()["id"]
        client.get(f"/v1/export/{export_id}")
        download = client.get(f"/v1/export/{export_id}/download")
        content = b"".join(download.streaming_content)

        # self.run's own copy changed after the export was taken - the exported (stale) version
        # of it no longer matches anything currently on the athlete's account, so it must import
        # as a new activity rather than being silently treated as a duplicate.
        self.run.distance_km = 8.0
        self.run.save(update_fields=["distance_km"])
        before_count = Activity.objects.filter(athlete=self.athlete).count()

        upload = client.post("/v1/import", {"file": SimpleUploadedFile("export.json.gz", content)}, format="multipart")
        import_id = upload.json()["id"]
        result = client.get(f"/v1/import/{import_id}").json()
        self.assertEqual(result["status"], "ready")
        counts = result["counts"]

        self.assertEqual(counts["activities_imported"], 1)  # the run - no longer matches
        self.assertEqual(counts["items_skipped"], 1)  # the ride - still matches
        self.assertEqual(Activity.objects.filter(athlete=self.athlete).count(), before_count + 1)


class ImportThresholdHistoryTests(TestCase):
    """threshold_history entries carry the source athlete's own historical values verbatim -
    imported activities' zones should reflect what was actually true when they happened, not get
    re-derived against the importing athlete's own (possibly unrelated) fitness."""

    def test_imported_activity_carries_over_the_sources_own_historical_value_unchanged(self):
        source = _verified_user(email="threshold-history-source@example.cc", password="x", name="Source")
        target = _verified_user(email="threshold-history-target@example.cc", password="x", name="Target", ftp=222)
        activity = _make_activity(source, sport="bike", name="Ride")
        ThresholdHistory.objects.create(
            athlete=source,
            field="ftp",
            value_numeric=250,
            source_activity=activity,
            effective_from=date(2026, 1, 1),
            current_from=date(2026, 3, 1),
            kind="measured",
        )

        relative_path = "exports/test/threshold-history-roundtrip.json.gz"
        write_export(source.id, None, relative_path)
        read_import(target.id, relative_path)

        imported_activity = Activity.objects.get(athlete=target, name="Ride")
        imported_entry = ThresholdHistory.objects.get(athlete=target)
        self.assertEqual(imported_entry.field, "ftp")
        self.assertEqual(imported_entry.value_numeric, 250)
        self.assertEqual(imported_entry.source_activity_id, imported_activity.id)
        # current_from carries over too, distinct from effective_from - not silently collapsed
        # to it, which would reintroduce the cascading-expiry bug on the imported copy.
        self.assertEqual(imported_entry.effective_from, date(2026, 1, 1))
        self.assertEqual(imported_entry.current_from, date(2026, 3, 1))
        self.assertEqual(imported_entry.kind, "measured")  # issue #483
        # The target's own live ftp is untouched by the import - only the ledger is populated.
        target.refresh_from_db()
        self.assertEqual(target.ftp, 222)

        from django.core.files.storage import default_storage

        default_storage.delete(relative_path)

    def test_a_manually_entered_value_round_trips_with_no_source_activity(self):
        # source_activity=None (see threshold_history.py::record_manual_value) - not a malformed
        # or unmapped reference, so this must NOT be treated as a dangling link and skipped.
        source = _verified_user(email="threshold-manual-source@example.cc", password="x", name="Source")
        target = _verified_user(email="threshold-manual-target@example.cc", password="x", name="Target")
        ThresholdHistory.objects.create(
            athlete=source,
            field="ftp",
            value_numeric=260,
            source_activity=None,
            effective_from=date(2026, 1, 1),
            current_from=date(2026, 1, 1),
            kind="manual",
        )

        relative_path = "exports/test/threshold-history-manual-roundtrip.json.gz"
        write_export(source.id, None, relative_path)
        counts = read_import(target.id, relative_path)

        self.assertEqual(counts["threshold_history_imported"], 1)
        self.assertEqual(counts["items_skipped"], 0)
        imported_entry = ThresholdHistory.objects.get(athlete=target)
        self.assertEqual(imported_entry.value_numeric, 260)
        self.assertIsNone(imported_entry.source_activity_id)
        self.assertEqual(imported_entry.kind, "manual")  # issue #483

        from django.core.files.storage import default_storage

        default_storage.delete(relative_path)

    def test_a_dangling_source_activity_reference_is_still_skipped(self):
        # Unlike a manual entry (source_activity_id absent from the row entirely), this row HAS a
        # source_activity_id but no matching activity appears anywhere in the file - genuinely
        # unmappable (e.g. that specific activity failed to import), must still be skipped rather
        # than silently imported as a "manual" entry.
        import os

        from django.core.files.storage import default_storage

        target = _verified_user(email="threshold-dangling-target@example.cc", password="x", name="Target")
        relative_path = "exports/test/threshold-history-dangling.json.gz"
        full_path = default_storage.path(relative_path)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with gzip.GzipFile(full_path, mode="wb") as gz:
            gz.write(
                json.dumps(
                    {
                        "generated_at": "2026-01-01T00:00:00Z",
                        "athlete_id": "someone",
                        "equipment": {"bikes": [], "shoes": [], "components": []},
                        "workouts": [],
                        "activities": [],
                        "races": [],
                        "scheduled_workouts": [],
                        "threshold_history": [
                            {
                                "field": "ftp",
                                "value_numeric": 260,
                                "value_pace": "",
                                "source_activity_id": "act_doesnotexist",
                                "effective_from": "2026-01-01",
                            }
                        ],
                    }
                ).encode("utf-8")
            )

        counts = read_import(target.id, relative_path)

        self.assertEqual(counts["threshold_history_imported"], 0)
        self.assertEqual(counts["items_skipped"], 1)
        self.assertEqual(ThresholdHistory.objects.filter(athlete=target).count(), 0)

        default_storage.delete(relative_path)

    def test_a_file_exported_before_this_feature_existed_imports_with_an_empty_ledger(self):
        # No "threshold_history" key at all in the source document - the pre-feature shape.
        import os

        from django.core.files.storage import default_storage

        target = _verified_user(email="threshold-history-pre-feature@example.cc", password="x", name="Target")
        relative_path = "exports/test/threshold-history-pre-feature.json.gz"
        full_path = default_storage.path(relative_path)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with gzip.GzipFile(full_path, mode="wb") as gz:
            gz.write(
                json.dumps(
                    {
                        "generated_at": "2026-01-01T00:00:00Z",
                        "athlete_id": "someone",
                        "equipment": {"bikes": [], "shoes": [], "components": []},
                        "workouts": [],
                        "activities": [],
                        "races": [],
                        "scheduled_workouts": [],
                    }
                ).encode("utf-8")
            )

        counts = read_import(target.id, relative_path)
        self.assertEqual(counts["threshold_history_imported"], 0)
        self.assertEqual(ThresholdHistory.objects.filter(athlete=target).count(), 0)

        default_storage.delete(relative_path)


# Regression coverage for the "export from Java, import into Python (or vice versa), everything
# matches with no post-import recompute" goal: best_efforts carries over the source athlete's
# own already-capped rows verbatim instead of needing BestEffortRecomputeView re-run afterward.
class BestEffortExportImportTests(TestCase):
    def test_a_dangling_activity_reference_is_skipped(self):
        # A hand-crafted file whose best_efforts row points at an activity_id that isn't
        # anywhere in this same file (the real-world case: that specific activity failed to
        # import) - genuinely unmappable, must be skipped rather than imported with a bogus
        # activity_id or crashing the whole import.
        import os

        from django.core.files.storage import default_storage

        target = _verified_user(email="best-effort-dangling-target@example.cc", password="x", name="Target")
        relative_path = "exports/test/best-effort-dangling.json.gz"
        full_path = default_storage.path(relative_path)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with gzip.GzipFile(full_path, mode="wb") as gz:
            gz.write(
                json.dumps(
                    {
                        "generated_at": "2026-01-01T00:00:00Z",
                        "athlete_id": "someone",
                        "equipment": {"bikes": [], "shoes": [], "components": []},
                        "workouts": [],
                        "activities": [],
                        "races": [],
                        "scheduled_workouts": [],
                        "threshold_history": [],
                        "best_efforts": [
                            {
                                "kind": "cycling_power",
                                "window": "5min",
                                "value": 300.0,
                                "unit": "watts",
                                "date": "2026-01-01",
                                "activity_id": "act_doesnotexist",
                            }
                        ],
                    }
                ).encode("utf-8")
            )

        counts = read_import(target.id, relative_path)

        self.assertEqual(counts["best_efforts_imported"], 0)
        self.assertEqual(counts["items_skipped"], 1)
        self.assertEqual(BestEffort.objects.filter(athlete=target).count(), 0)

        default_storage.delete(relative_path)

    def test_reimporting_the_same_athletes_own_export_does_not_duplicate_or_crash(self):
        # The deduped activity (ImportActivityDedupTests' pattern) means activity_id_map can
        # point a second import's best-effort row at an *existing* activity, colliding with the
        # (athlete, kind, window, activity) row already created the first time around -
        # ignore_conflicts=True must swallow that, not raise IntegrityError.
        source = _verified_user(email="best-effort-reimport-source@example.cc", password="x", name="Source")
        activity = _make_activity(source, sport="run", name="Tempo run")
        BestEffort.objects.create(
            athlete=source,
            kind="running_power",
            window="20min",
            value=280.0,
            unit="watts",
            date=date(2026, 1, 1),
            activity=activity,
        )

        relative_path = "exports/test/best-effort-reimport.json.gz"
        write_export(source.id, None, relative_path)
        read_import(source.id, relative_path)
        counts = read_import(source.id, relative_path)

        self.assertEqual(counts["best_efforts_imported"], 1)
        self.assertEqual(BestEffort.objects.filter(athlete=source, kind="running_power", window="20min").count(), 1)

        from django.core.files.storage import default_storage

        default_storage.delete(relative_path)


class ThresholdExclusionExportImportTests(TestCase):
    """Issue #616: an exclusion must survive export/import, or the next ledger rebuild on the
    importing account would bring the excluded (known-bad) anchor straight back."""

    def _export(self, athlete, sport=None, name="exclusions"):
        from django.core.files.storage import default_storage

        relative_path = f"exports/test/{name}.json.gz"
        write_export(athlete.id, sport, relative_path)
        self.addCleanup(default_storage.delete, relative_path)
        return relative_path

    def _section(self, relative_path):
        from django.core.files.storage import default_storage

        with gzip.GzipFile(default_storage.path(relative_path)) as gz:
            return json.load(gz)["threshold_exclusions"]

    def _source(self, email):
        source = _verified_user(email=email, password="x", name="Source")
        ride = _make_activity(source, sport="bike", name="Bad power ride")
        run = _make_activity(
            source, sport="run", name="Bad pace run", start_date=datetime(2026, 1, 2, 7, 0, tzinfo=UTC)
        )
        ExcludedThresholdCandidate.objects.create(athlete=source, field="ftp", activity=ride, set_by=source)
        ExcludedThresholdCandidate.objects.create(athlete=source, field="threshold_pace", activity=run)
        return source, ride, run

    def test_exclusions_round_trip_onto_the_new_activities(self):
        source, ride, run = self._source("exclusion-roundtrip-source@example.cc")
        target = _verified_user(email="exclusion-roundtrip-target@example.cc", password="x", name="Target")
        path = self._export(source, name="exclusion-roundtrip")

        self.assertEqual(
            self._section(path),
            sorted(
                [{"field": "ftp", "activity_id": ride.id}, {"field": "threshold_pace", "activity_id": run.id}],
                key=lambda e: e["field"],
            ),
        )

        read_import(target.id, path)

        imported = {
            (e.field, e.activity.name, e.set_by_id) for e in ExcludedThresholdCandidate.objects.filter(athlete=target)
        }
        self.assertEqual(imported, {("ftp", "Bad power ride", None), ("threshold_pace", "Bad pace run", None)})
        self.assertFalse(ExcludedThresholdCandidate.objects.filter(athlete=target, activity__athlete=source).exists())

    def test_a_sport_filtered_export_carries_only_that_sports_exclusions(self):
        source, ride, _ = self._source("exclusion-sport-filter@example.cc")

        path = self._export(source, sport="bike", name="exclusion-sport-filter")

        self.assertEqual(self._section(path), [{"field": "ftp", "activity_id": ride.id}])

    def test_reimporting_the_same_athletes_own_export_does_not_duplicate_or_crash(self):
        source, _, _ = self._source("exclusion-reimport@example.cc")
        path = self._export(source, name="exclusion-reimport")

        read_import(source.id, path)
        read_import(source.id, path)

        self.assertEqual(ExcludedThresholdCandidate.objects.filter(athlete=source).count(), 2)

    def test_an_unmapped_activity_or_unknown_field_is_skipped(self):
        from django.core.files.storage import default_storage

        target = _verified_user(email="exclusion-dangling-target@example.cc", password="x", name="Target")
        relative_path = "exports/test/exclusion-dangling.json.gz"
        full_path = default_storage.path(relative_path)
        import os

        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with gzip.GzipFile(full_path, mode="wb") as gz:
            gz.write(
                json.dumps(
                    {
                        "activities": [],
                        "threshold_exclusions": [
                            {"field": "ftp", "activity_id": "act_doesnotexist"},
                            {"field": "weight", "activity_id": "act_doesnotexist"},
                        ],
                    }
                ).encode("utf-8")
            )
        self.addCleanup(default_storage.delete, relative_path)

        counts = read_import(target.id, relative_path)

        self.assertEqual(counts["items_skipped"], 2)
        self.assertFalse(ExcludedThresholdCandidate.objects.filter(athlete=target).exists())


class SportFilterTests(TestCase):
    def setUp(self):
        self.athlete = _verified_user(email="sport-filter@example.cc", password="x", name="Athlete")
        _seed_full_account(self.athlete)
        _make_activity(
            self.athlete, sport="run", name="Standalone Run", start_date=datetime(2026, 1, 2, 7, 0, tzinfo=UTC)
        )

    def test_bike_filter_excludes_run_and_multisport_parent_but_keeps_matching_leg(self):
        relative_path = "exports/test/sport-filter.json.gz"
        write_export(self.athlete.id, "bike", relative_path)

        from django.core.files.storage import default_storage

        with default_storage.open(relative_path, "rb") as raw, gzip.GzipFile(fileobj=raw) as gz:
            doc = json.loads(gz.read())

        names = {entry["activity"]["name"] for entry in doc["activities"]}
        self.assertEqual(names, {"Triathlon Bike Leg"})
        self.assertEqual(len(doc["workouts"]), 0)  # the only workout is sport=run
        self.assertEqual(len(doc["races"]), 1)  # the seeded race is sport=bike
        # Equipment is always exported in full, regardless of the sport filter.
        self.assertEqual(len(doc["equipment"]["bikes"]), 1)
        self.assertEqual(len(doc["equipment"]["shoes"]), 1)

        default_storage.delete(relative_path)

    def test_bike_filter_includes_a_linked_race_whose_own_sport_was_never_set(self):
        # Reproduces linking to an *existing* race via the UI (as opposed to "mark this
        # activity as a race", which sets sport at creation) - the race's own sport stays
        # blank even though it's now tied to a bike activity.
        unsported_bike_activity = _make_activity(
            self.athlete, sport="bike", name="Another Ride", start_date=datetime(2026, 1, 3, 7, 0, tzinfo=UTC)
        )
        Race.objects.create(
            athlete=self.athlete,
            name="Linked, sport never set",
            date=date(2026, 1, 3),
            activity=unsported_bike_activity,
        )

        relative_path = "exports/test/sport-filter-linked-race.json.gz"
        write_export(self.athlete.id, "bike", relative_path)

        from django.core.files.storage import default_storage

        with default_storage.open(relative_path, "rb") as raw, gzip.GzipFile(fileobj=raw) as gz:
            doc = json.loads(gz.read())

        race_names = {r["name"] for r in doc["races"]}
        self.assertIn("Linked, sport never set", race_names)

        default_storage.delete(relative_path)

    def test_a_race_with_no_sport_and_no_linked_activity_is_still_excluded_by_a_sport_filter(self):
        Race.objects.create(athlete=self.athlete, name="Unlinked, no sport", date=date(2026, 1, 4))

        relative_path = "exports/test/sport-filter-unlinked-race.json.gz"
        write_export(self.athlete.id, "bike", relative_path)

        from django.core.files.storage import default_storage

        with default_storage.open(relative_path, "rb") as raw, gzip.GzipFile(fileobj=raw) as gz:
            doc = json.loads(gz.read())

        race_names = {r["name"] for r in doc["races"]}
        self.assertNotIn("Unlinked, no sport", race_names)

        default_storage.delete(relative_path)


class ProgressStepTests(TestCase):
    """write_export/read_import's on_step callback - the ExportJob/ImportJob.current_step
    field these feed is what the frontend's progress dialog polls for."""

    def setUp(self):
        self.athlete = _verified_user(email="progress-steps@example.cc", password="x", name="Athlete")
        _seed_full_account(self.athlete)

    def test_write_export_calls_on_step_for_every_section_in_order(self):
        relative_path = "exports/test/progress-steps.json.gz"
        seen: list[str] = []

        write_export(self.athlete.id, None, relative_path, on_step=seen.append)

        self.assertEqual(seen, [key for key, _ in DATA_TRANSFER_STEPS])

        from django.core.files.storage import default_storage

        default_storage.delete(relative_path)

    def test_read_import_calls_on_step_for_every_section_in_order(self):
        relative_path = "exports/test/progress-steps-source.json.gz"
        write_export(self.athlete.id, None, relative_path)

        target = _verified_user(email="progress-steps-target@example.cc", password="x", name="Target")
        seen: list[str] = []

        read_import(target.id, relative_path, on_step=seen.append)

        self.assertEqual(seen, [key for key, _ in DATA_TRANSFER_STEPS])

        from django.core.files.storage import default_storage

        default_storage.delete(relative_path)


class ProgressItemsTests(TestCase):
    """write_export/read_import's on_total/on_progress callbacks - the ExportJob/ImportJob
    total_items/processed_items fields these feed drive the fine-grained "N of M" progress bar,
    same pattern as the FIT-archive-import batch progress bar. Scoped *per section* - e.g. while
    on_step is "activities", on_total/on_progress report activities specifically, not a blend
    across every kind of data - so each one resets at the start of every new section."""

    def setUp(self):
        self.athlete = _verified_user(email="progress-items@example.cc", password="x", name="Athlete")
        _seed_full_account(self.athlete)
        # _seed_full_account: 2 activities, 1 race, 1 workout, 1 scheduled_workout, 1 bike,
        # 1 shoe, 1 component, 1 threshold_history entry, 1 best_effort. Equipment is one
        # section (bikes+shoes+components combined) = 3.
        self.expected_totals_by_step = {
            "equipment": 3,
            "workouts": 1,
            "activities": 2,
            "races": 1,
            "scheduled_workouts": 1,
            "threshold_history": 1,
            "best_efforts": 1,
        }

    def test_write_export_calls_on_total_and_on_progress_per_section(self):
        relative_path = "exports/test/progress-items.json.gz"
        events: list[tuple[str, int]] = []

        write_export(
            self.athlete.id,
            None,
            relative_path,
            on_step=lambda step: events.append(("step", step)),
            on_total=lambda total: events.append(("total", total)),
            on_progress=lambda processed: events.append(("progress", processed)),
        )

        for step, total in self.expected_totals_by_step.items():
            # Each section's on_total fires with just that section's own count, and its final
            # on_progress (the flush at the section's end) reaches that same count - never a
            # blend with any other section's items.
            self.assertIn(("step", step), events)
            self.assertIn(("total", total), events)
            step_index = events.index(("step", step))
            total_index = events.index(("total", total), step_index)
            self.assertEqual(events[total_index + 1], ("progress", total))

        from django.core.files.storage import default_storage

        default_storage.delete(relative_path)

    def test_read_import_calls_on_total_and_on_progress_per_section(self):
        relative_path = "exports/test/progress-items-source.json.gz"
        write_export(self.athlete.id, None, relative_path)
        target = _verified_user(email="progress-items-target@example.cc", password="x", name="Target")
        events: list[tuple[str, int]] = []

        read_import(
            target.id,
            relative_path,
            on_step=lambda step: events.append(("step", step)),
            on_total=lambda total: events.append(("total", total)),
            on_progress=lambda processed: events.append(("progress", processed)),
        )

        for step, total in self.expected_totals_by_step.items():
            self.assertIn(("step", step), events)
            self.assertIn(("total", total), events)
            step_index = events.index(("step", step))
            total_index = events.index(("total", total), step_index)
            self.assertEqual(events[total_index + 1], ("progress", total))

        from django.core.files.storage import default_storage

        default_storage.delete(relative_path)

    def test_read_import_skips_on_total_for_a_file_with_no_counts_block(self):
        # A file exported before the "counts" field existed - on_total should simply never
        # fire rather than crash or report a bogus 0.
        import gzip as gzip_module

        from django.core.files.storage import default_storage

        relative_path = "exports/test/progress-items-no-counts.json.gz"
        full_path = default_storage.path(relative_path)
        import os

        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with gzip_module.GzipFile(full_path, mode="wb") as gz:
            gz.write(
                json.dumps(
                    {
                        "generated_at": "2026-01-01T00:00:00Z",
                        "athlete_id": self.athlete.id,
                        "equipment": {"bikes": [], "shoes": [], "components": []},
                        "workouts": [],
                        "activities": [],
                        "races": [],
                        "scheduled_workouts": [],
                    }
                ).encode("utf-8")
            )

        target = _verified_user(email="progress-items-nocounts@example.cc", password="x", name="Target")
        totals: list[int] = []

        read_import(target.id, relative_path, on_total=totals.append)

        self.assertEqual(totals, [])

        default_storage.delete(relative_path)


class ExportCountsTests(TestCase):
    def setUp(self):
        self.athlete = _verified_user(email="export-counts@example.cc", password="x", name="Athlete")
        _seed_full_account(self.athlete)

    def test_unfiltered_export_counts_match_the_full_seeded_account(self):
        relative_path = "exports/test/counts-full.json.gz"
        write_export(self.athlete.id, None, relative_path)

        from django.core.files.storage import default_storage

        with default_storage.open(relative_path, "rb") as raw, gzip.GzipFile(fileobj=raw) as gz:
            doc = json.loads(gz.read())

        self.assertEqual(
            doc["counts"],
            {
                "activities": 2,
                "courses": 0,
                "races": 1,
                "workouts": 1,
                "scheduled_workouts": 1,
                "threshold_history": 1,
                "best_efforts": 1,
                "bikes": 1,
                "shoes": 1,
                "components": 1,
            },
        )
        # And they genuinely match what's in the rest of the same file, not just a hardcoded number.
        self.assertEqual(doc["counts"]["activities"], len(doc["activities"]))
        self.assertEqual(doc["counts"]["courses"], len(doc["courses"]))
        self.assertEqual(doc["counts"]["races"], len(doc["races"]))
        self.assertEqual(doc["counts"]["workouts"], len(doc["workouts"]))
        self.assertEqual(doc["counts"]["scheduled_workouts"], len(doc["scheduled_workouts"]))
        self.assertEqual(doc["counts"]["threshold_history"], len(doc["threshold_history"]))
        self.assertEqual(doc["counts"]["best_efforts"], len(doc["best_efforts"]))
        self.assertEqual(doc["counts"]["bikes"], len(doc["equipment"]["bikes"]))
        self.assertEqual(doc["counts"]["shoes"], len(doc["equipment"]["shoes"]))
        self.assertEqual(doc["counts"]["components"], len(doc["equipment"]["components"]))

        default_storage.delete(relative_path)

    def test_sport_filtered_export_counts_reflect_the_filtered_scope(self):
        relative_path = "exports/test/counts-bike.json.gz"
        write_export(self.athlete.id, "bike", relative_path)

        from django.core.files.storage import default_storage

        with default_storage.open(relative_path, "rb") as raw, gzip.GzipFile(fileobj=raw) as gz:
            doc = json.loads(gz.read())

        # Multisport parent excluded (own sport is "multisport"), workout/scheduled_workout are
        # sport=run so drop to 0 - the ftp threshold_history entry maps to sport=bike so it
        # stays 1, same for the cycling_power best effort (its activity is sport=bike) -
        # equipment stays full regardless of the filter.
        self.assertEqual(
            doc["counts"],
            {
                "activities": 1,
                "courses": 0,
                "races": 1,
                "workouts": 0,
                "scheduled_workouts": 0,
                "threshold_history": 1,
                "best_efforts": 1,
                "bikes": 1,
                "shoes": 1,
                "components": 1,
            },
        )

        default_storage.delete(relative_path)


class CourseAndRaceCommentExportImportTests(TestCase):
    """Courses and race comments are new to this export/import round trip (not covered by
    _seed_full_account above) - exercised standalone here rather than folded into that shared
    fixture, so existing counts-based assertions elsewhere don't need updating every time this
    area grows."""

    def setUp(self):
        self.source = _verified_user(email="course-export-source@example.cc", password="x", name="Source")
        self.target = _verified_user(email="course-export-target@example.cc", password="x", name="Target")

        from django.core.files.storage import default_storage

        self.course = Course.objects.create(
            athlete=self.source,
            name="Valencia Marathon",
            location_name="Valencia, Spain",
            source="gpx",
            distance_km=42.2,
            is_loop=False,
            route_polyline=[[39.47, -0.38], [39.48, -0.37]],
            elevation_profile=[[0, 10], [42.2, 12]],
            elevation_quality="ok",
            elevation_series=[10.0 + 0.25 * i for i in range(60)],
        )
        self.course.gpx_filename = "valencia.gpx"
        self.course.gpx_file = default_storage.save(
            f"courses/{self.source.id}/{self.course.id}.gpx", SimpleUploadedFile("valencia.gpx", b"<gpx>fixture</gpx>")
        )
        self.course.save(update_fields=["gpx_filename", "gpx_file"])

        self.race = Race.objects.create(
            athlete=self.source,
            name="Valencia Marathon",
            date=date(2026, 12, 6),
            sport="run",
            priority="A",
            course=self.course,
            distance_km=42.2,
            target_power=250,
        )
        top_level = RaceComment.objects.create(
            race=self.race, author=self.source, role="athlete", text="Feeling ready for this one."
        )
        RaceComment.objects.create(
            race=self.race, author=self.source, role="coach", text="Great block.", parent=top_level, week=10
        )

    def test_course_and_race_comments_survive_a_round_trip(self):
        from django.core.files.storage import default_storage

        relative_path = "exports/test/course-roundtrip.json.gz"
        write_export(self.source.id, None, relative_path)
        counts = read_import(self.target.id, relative_path)

        self.assertEqual(counts["courses_imported"], 1)
        self.assertEqual(counts["races_imported"], 1)
        self.assertEqual(counts["race_comments_imported"], 2)

        imported_course = Course.objects.get(athlete=self.target)
        self.assertEqual(imported_course.name, "Valencia Marathon")
        self.assertEqual(imported_course.distance_km, 42.2)
        self.assertNotEqual(imported_course.id, self.course.id)
        self.assertEqual(imported_course.elevation_quality, "ok")
        self.assertEqual(imported_course.elevation_series, self.course.elevation_series)

        with default_storage.open(imported_course.gpx_file, "rb") as f:
            self.assertEqual(f.read(), b"<gpx>fixture</gpx>")

        imported_race = Race.objects.get(athlete=self.target)
        self.assertEqual(imported_race.priority, "A")
        self.assertEqual(imported_race.course_id, imported_course.id)
        self.assertEqual(imported_race.target_power, 250)

        comments = list(RaceComment.objects.filter(race=imported_race).order_by("created_at"))
        self.assertEqual(len(comments), 2)
        top, reply = comments
        self.assertIsNone(top.parent_id)
        self.assertEqual(reply.parent_id, top.id)
        self.assertEqual(reply.week, 10)
        # Author identity isn't carried over - every imported comment is attributed to the
        # importing athlete (see import_reader._import_race_comments).
        self.assertEqual(top.author_id, self.target.id)
        self.assertEqual(reply.author_id, self.target.id)
        self.assertEqual(reply.role, "coach")

        default_storage.delete(relative_path)


# Regression coverage for a real gap found live during a Django-vs-Java parity audit: Java's
# equivalent gate (UserService.requireEmailVerified, wired into POST /v1/export and /v1/import
# in #237) had no Django counterpart at all - email_verified didn't even exist as a field here.
class ExportImportGateTests(TestCase):
    def setUp(self):
        self.unverified = User.objects.create_user(email="gate-unverified@example.cc", password="x", name="Athlete")

    def test_export_rejects_an_unverified_athlete(self):
        response = _bearer_client(self.unverified).post("/v1/export")
        self.assertEqual(response.status_code, 403)

    def test_import_rejects_an_unverified_athlete(self):
        response = _bearer_client(self.unverified).post(
            "/v1/import", {"file": SimpleUploadedFile("export.json.gz", b"")}, format="multipart"
        )
        self.assertEqual(response.status_code, 403)


# Covers the opt-in "profile"/"zones" sections added alongside the Heart Rate Zones dashboard
# card going silently blank for a freshly-imported account (lthr/max_hr/etc. have no automatic
# source - see athletes/zones.py's reference_for - and export/import never carried them before
# this). Deliberately overwrites the importing athlete's own values when present (unlike every
# other section in this file) - see _import_profile/_import_zones for why that's the point.
class ProfileAndZonesExportImportTests(TestCase):
    def setUp(self):
        self.source = _verified_user(
            email="profile-export-source@example.cc",
            password="x",
            name="Source",
            age=34,
            weight_kg=70.5,
            ftp=260,
            critical_run_power=280,
            threshold_pace="4:35",
            lthr=165,
            max_hr=185,
            resting_hr=48,
        )
        ZoneSet.objects.create(
            athlete=self.source,
            type="heart_rate",
            zones=[{"name": "Z1", "low_pct": 0, "high_pct": 60}, {"name": "Z2", "low_pct": 61, "high_pct": 100}],
        )
        # Target already has its own real values - the test for include_profile=False below
        # needs something that would visibly change if the gate didn't actually gate.
        self.target = _verified_user(
            email="profile-export-target@example.cc",
            password="x",
            name="Target",
            lthr=150,
        )

    def test_include_profile_false_by_default_omits_profile_and_zones(self):
        relative_path = "exports/test/profile-omitted.json.gz"
        write_export(self.source.id, None, relative_path)
        read_import(self.target.id, relative_path)

        self.target.refresh_from_db()
        self.assertEqual(self.target.lthr, 150)
        self.assertFalse(ZoneSet.objects.filter(athlete=self.target).exists())

        from django.core.files.storage import default_storage

        default_storage.delete(relative_path)

    def test_include_profile_true_carries_profile_and_zones_onto_the_importing_athlete(self):
        relative_path = "exports/test/profile-included.json.gz"
        write_export(self.source.id, None, relative_path, include_profile=True)
        read_import(self.target.id, relative_path)

        self.target.refresh_from_db()
        self.assertEqual(self.target.age, 34)
        self.assertEqual(self.target.weight_kg, 70.5)
        self.assertEqual(self.target.ftp, 260)
        self.assertEqual(self.target.critical_run_power, 280)
        self.assertEqual(self.target.threshold_pace, "4:35")
        self.assertEqual(self.target.lthr, 165)
        self.assertEqual(self.target.max_hr, 185)
        self.assertEqual(self.target.resting_hr, 48)

        zone_set = ZoneSet.objects.get(athlete=self.target, type="heart_rate")
        self.assertEqual(
            zone_set.zones,
            [{"name": "Z1", "low_pct": 0, "high_pct": 60}, {"name": "Z2", "low_pct": 61, "high_pct": 100}],
        )

        from django.core.files.storage import default_storage

        default_storage.delete(relative_path)


class ImportGearTotalsTests(TestCase):
    """PR #707 review (finding 3): imported activities get their bike link at row creation,
    bypassing the PATCH/delete paths' per-link deltas, so the import re-adds the same
    hours/rides in one aggregated pass afterwards - skipping activities it marks as
    duplicates (deferred primary links), so a later clear-all cancels the import's
    contribution exactly. Mirrors backend_java's
    ImportReaderIntegrationTest.importedBikeLinkedActivitiesGetTheirHoursAndRidesAndDeleteAllCancelsThem."""

    def setUp(self):
        self.source = _verified_user(email="import-gear-source@example.cc", password="x", name="Source")
        self.target = _verified_user(email="import-gear-target@example.cc", password="x", name="Target")

    def test_import_adds_bike_hours_and_rides_and_clear_all_cancels_them(self):
        bike = Bike.objects.create(athlete=self.source, name="Gear roundtrip bike", kind="road")
        # #690: a chain fitted to the bike from 2026-01-01 - its export entry carries that
        # installation window, and on the target the new component backfills from it.
        chain = Component.objects.create(athlete=self.source, name="Gear chain", type="chain")
        ComponentInstallation.objects.create(component=chain, bike=bike, installed_on=date(2026, 1, 1))
        primary = _make_activity(
            self.source,
            sport="bike",
            name="Gear primary",
            start_date=datetime(2026, 1, 2, 7, 0, tzinfo=UTC),
            distance_km=40.0,
            moving_time=4200,
            elapsed_seconds=4200,
            bike=bike,
        )
        _make_activity(
            self.source,
            sport="bike",
            name="Gear duplicate",
            start_date=datetime(2026, 1, 2, 8, 0, tzinfo=UTC),
            distance_km=41.0,
            moving_time=4500,
            elapsed_seconds=4500,
            bike=bike,
            primary_activity=primary,
        )

        relative_path = "exports/test/import-gear.json.gz"
        write_export(self.source.id, None, relative_path)
        read_import(self.target.id, relative_path)

        imported_duplicate = Activity.objects.get(athlete=self.target, name="Gear duplicate")
        self.assertIsNotNone(imported_duplicate.primary_activity_id)  # the deferred link applied
        target_bike = Bike.objects.get(athlete=self.target)
        self.assertEqual(target_bike.rides, 1)  # only the visible primary counts
        self.assertAlmostEqual(target_bike.hours, 1.17)  # 4200 s; the 4500 s duplicate adds nothing

        # #690: the imported chain took its window from the file (mapped bike, same dates)
        # and backfilled exactly the visible ride's contributions - once, and without the
        # duplicate's, matching what the incremental link path would have produced.
        target_chain = Component.objects.get(athlete=self.target)
        self.assertEqual(target_chain.type, "chain")
        self.assertEqual((target_chain.km, round(target_chain.hours, 2), target_chain.rides), (40, 1.17, 1))
        window = target_chain.installations.get()
        self.assertEqual(str(window.installed_on), "2026-01-01")
        self.assertIsNone(window.removed_on)
        self.assertEqual(window.bike_id, target_bike.id)

        client = _bearer_client(self.target)
        response = client.delete("/v1/activities")
        self.assertEqual(response.status_code, 204)

        target_bike.refresh_from_db()
        self.assertEqual(target_bike.rides, 0)
        self.assertAlmostEqual(target_bike.hours, 0.0)  # the backout cancels the import exactly
        target_chain.refresh_from_db()
        self.assertEqual((target_chain.km, round(target_chain.hours, 2), target_chain.rides), (0, 0.0, 0))

        from django.core.files.storage import default_storage

        default_storage.delete(relative_path)


class ComponentImportTests(TestCase):
    """Issue #690: the import takes both file shapes. Pre-#690 component entries have no
    "installations" key - carried km/limit_km/name/model, fitted to the mapped bike at
    import day (and skipped when that bike is not in the file). New-shape entries restore
    their windows where the bike maps and recompute totals from those windows (no carried
    km). Mirrors backend_java's GearService.importComponents cases."""

    def setUp(self):
        self.target = _verified_user(email="component-import@example.cc", password="x", name="Target")

    def _import(self, doc: dict, relative_path: str) -> dict:
        import os

        from django.core.files.storage import default_storage

        full_path = default_storage.path(relative_path)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with gzip.GzipFile(full_path, mode="wb") as gz:
            gz.write(json.dumps(doc).encode("utf-8"))

        counts = read_import(self.target.id, relative_path)

        default_storage.delete(relative_path)
        return counts

    def test_legacy_entry_imports_with_carried_km_and_a_today_fitted_window(self):
        doc = {
            "generated_at": "2026-01-01T00:00:00Z",
            "athlete_id": "someone",
            "equipment": {
                "bikes": [{"id": "bike_old", "name": "Road", "kind": "road", "distance_km": 100}],
                "shoes": [],
                "components": [
                    {
                        "id": "cmp_old",
                        "name": "Chain",
                        "km": 100,
                        "limit_km": 3000,
                        "model": "KMC X11",
                        "bike_id": "bike_old",
                    }
                ],
            },
            "workouts": [],
            "activities": [],
            "races": [],
            "scheduled_workouts": [],
        }

        counts = self._import(doc, "exports/test/component-legacy.json.gz")

        self.assertEqual(counts["components_imported"], 1)
        self.assertEqual(counts["items_skipped"], 0)
        component = Component.objects.get(athlete=self.target)
        self.assertEqual(component.type, "other")  # a legacy file has no type - the #690 default
        self.assertEqual(component.km, 100)  # carried over, not recomputed
        self.assertEqual(component.limit_km, 3000)
        self.assertEqual(component.model, "KMC X11")
        window = component.installations.get()
        self.assertEqual(window.installed_on, timezone.localdate())
        self.assertIsNone(window.removed_on)
        self.assertEqual(window.bike_id, Bike.objects.get(athlete=self.target, name="Road").id)

    def test_legacy_entry_without_a_mapping_bike_is_skipped(self):
        # Pre-#690 rule kept: a component whose bike is not in the file cannot be placed.
        doc = {
            "generated_at": "2026-01-01T00:00:00Z",
            "athlete_id": "someone",
            "equipment": {
                "bikes": [],
                "shoes": [],
                "components": [{"id": "cmp_old", "name": "Chain", "km": 100, "bike_id": "bike_ghost"}],
            },
            "workouts": [],
            "activities": [],
            "races": [],
            "scheduled_workouts": [],
        }

        counts = self._import(doc, "exports/test/component-legacy-orphan.json.gz")

        self.assertEqual(counts["components_imported"], 0)
        self.assertEqual(counts["items_skipped"], 1)
        self.assertEqual(Component.objects.filter(athlete=self.target).count(), 0)

    def test_new_shape_backfills_totals_from_the_windows(self):
        # One ride inside the chain's open window, one inside the power meter's closed one.
        # Both components are new for this target, so each backfills over all visible rides
        # in its windows; the bike gets its hours/rides from the same rows, once each.
        doc = {
            "generated_at": "2026-01-01T00:00:00Z",
            "athlete_id": "someone",
            "equipment": {
                "bikes": [{"id": "bike_old", "name": "Road", "kind": "road", "distance_km": 0}],
                "shoes": [],
                "components": [
                    {
                        "id": "cmp_chain",
                        "type": "chain",
                        "brand": "Shimano",
                        "name": "Chain",
                        "km": 999,  # ignored for new-shape entries (Java parity)
                        "limit_km": 4000,
                        "installations": [{"bike_id": "bike_old", "installed_on": "2026-01-01", "removed_on": None}],
                    },
                    {
                        "id": "cmp_pm",
                        "type": "groupset",  # unknown -> "other" (Java parity)
                        "name": "Vague part",
                        "retired_on": "2026-03-01",
                        "installations": [
                            {"bike_id": "bike_old", "installed_on": "2026-01-01", "removed_on": "2026-03-01"}
                        ],
                    },
                ],
            },
            "workouts": [],
            "activities": [
                {
                    "activity": {
                        "id": "act_old",
                        "sport": "bike",
                        "name": "Backfill ride",
                        "start_date": "2026-02-10T08:00:00+00:00",
                        "distance_km": 40.4,
                        "moving_time": 5400,
                        "bike_id": "bike_old",
                    }
                }
            ],
            "races": [],
            "scheduled_workouts": [],
        }

        counts = self._import(doc, "exports/test/component-newshape.json.gz")

        self.assertEqual(counts["components_imported"], 2)
        self.assertEqual(counts["activities_imported"], 1)
        self.assertEqual(counts["items_skipped"], 0)

        chain = Component.objects.get(athlete=self.target, name="Chain")
        self.assertEqual((chain.km, round(chain.hours, 2), chain.rides), (40, 1.5, 1))
        pm = Component.objects.get(athlete=self.target, name="Vague part")
        self.assertEqual(pm.type, "other")
        self.assertEqual(str(pm.retired_on), "2026-03-01")
        self.assertEqual((pm.km, round(pm.hours, 2), pm.rides), (40, 1.5, 1))

        bike = Bike.objects.get(athlete=self.target)
        self.assertEqual((bike.distance_km, round(bike.hours, 2), bike.rides), (0, 1.5, 1))
