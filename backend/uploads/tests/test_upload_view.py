from datetime import UTC, datetime

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from accounts.models import User
from activities.models import Activity, ActivitySource, BestEffort, DurationCurve, Lap, Record
from athletes.models import ThresholdHistory
from athletes.zones import reference_for

from ..fixtures_helpers import build_gpx, build_tcx
from .helpers import FIXTURES_DIR, _bearer_client, _delegated_client


class ActivityUploadViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")

    def test_upload_gpx_returns_202_then_ready_on_poll(self):
        start = datetime(2026, 6, 1, 8, 0, tzinfo=UTC)
        content = build_gpx(start, sport="running", duration_s=30, hr=150)
        client = _bearer_client(self.athlete)

        response = client.post("/v1/activities", {"file": SimpleUploadedFile("run.gpx", content)}, format="multipart")
        self.assertEqual(response.status_code, 202)
        body = response.json()
        self.assertEqual(body["object"], "upload")
        self.assertEqual(body["status"], "queued")
        upload_id = body["id"]
        self.assertEqual(response["Location"], f"/v1/uploads/{upload_id}")

        poll = client.get(f"/v1/uploads/{upload_id}")
        self.assertEqual(poll.status_code, 200)
        poll_body = poll.json()
        self.assertEqual(poll_body["status"], "ready")
        self.assertIsNotNone(poll_body["activity_id"])

        activity = Activity.objects.get(pk=poll_body["activity_id"])
        self.assertEqual(activity.sport, "run")
        self.assertEqual(activity.environment, "outdoor")
        self.assertEqual(Record.objects.filter(activity=activity).count(), 30)

    def test_duplicate_upload_returns_409_referencing_existing_activity(self):
        start = datetime(2026, 6, 2, 8, 0, tzinfo=UTC)
        content = build_gpx(start, duration_s=20)
        client = _bearer_client(self.athlete)

        first = client.post("/v1/activities", {"file": SimpleUploadedFile("a.gpx", content)}, format="multipart")
        first_upload_id = first.json()["id"]
        activity_id = client.get(f"/v1/uploads/{first_upload_id}").json()["activity_id"]

        second = client.post("/v1/activities", {"file": SimpleUploadedFile("a.gpx", content)}, format="multipart")
        self.assertEqual(second.status_code, 409)
        body = second.json()
        self.assertEqual(body["status"], "duplicate")
        self.assertEqual(body["activity_id"], activity_id)

    def test_unsupported_extension_returns_400(self):
        response = _bearer_client(self.athlete).post(
            "/v1/activities", {"file": SimpleUploadedFile("workout.csv", b"a,b,c")}, format="multipart"
        )
        self.assertEqual(response.status_code, 400)

    def test_missing_file_returns_400(self):
        response = _bearer_client(self.athlete).post("/v1/activities", {}, format="multipart")
        self.assertEqual(response.status_code, 400)

    def test_outsider_cannot_upload_for_another_athlete(self):
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        content = build_gpx(datetime(2026, 6, 3, 8, 0, tzinfo=UTC), duration_s=10)
        response = client.post("/v1/activities", {"file": SimpleUploadedFile("x.gpx", content)}, format="multipart")
        self.assertEqual(response.status_code, 403)


class HrBasedTssIngestionTests(TestCase):
    def test_powerless_run_and_refresh_preserve_profile_only_values_with_decay(self):
        from athletes.threshold_history import refresh_field

        athlete = User.objects.create_user(
            email="legacy-769@example.cc",
            password="x",
            name="Runner",
            threshold_decay_enabled=True,
            critical_run_power=250,
            threshold_pace="4:30",
        )
        content = build_gpx(datetime(2026, 6, 13, 6, tzinfo=UTC), sport="running", duration_s=60, hr=140)
        client = _bearer_client(athlete)
        response = client.post("/v1/activities", {"file": SimpleUploadedFile("run.gpx", content)}, format="multipart")
        self.assertTrue(client.get(f"/v1/uploads/{response.json()['id']}").json()["activity_id"])
        athlete.refresh_from_db()
        self.assertEqual((athlete.critical_run_power, athlete.threshold_pace), (250, "4:30"))
        for field in ("critical_run_power", "threshold_pace"):
            refresh_field(athlete, field)
        athlete.refresh_from_db()
        self.assertEqual((athlete.critical_run_power, athlete.threshold_pace), (250, "4:30"))

    def test_gpx_run_without_power_uses_hr_zone_fallback(self):
        athlete = User.objects.create_user(email="hr@example.cc", password="x", name="HR Athlete", lthr=160)
        start = datetime(2026, 6, 13, 6, 0, tzinfo=UTC)
        content = build_gpx(start, sport="running", duration_s=600, hr=160)
        client = _bearer_client(athlete)

        response = client.post("/v1/activities", {"file": SimpleUploadedFile("run.gpx", content)}, format="multipart")
        upload_id = response.json()["id"]
        poll = client.get(f"/v1/uploads/{upload_id}").json()
        activity = Activity.objects.get(pk=poll["activity_id"])

        self.assertIsNone(activity.norm_power)
        self.assertEqual(activity.tss, 16)  # round(600/3600 * 98)

        curve = DurationCurve.objects.get(activity=activity, metric="heartrate")
        self.assertEqual(curve.points, {"60": 160.0, "300": 160.0, "600": 160.0})


class TcxPowerIngestionTests(TestCase):
    def test_tcx_ride_computes_np_tss_and_best_effort(self):
        athlete = User.objects.create_user(email="power@example.cc", password="x", name="Power Athlete", ftp=200)
        start = datetime(2026, 6, 14, 7, 0, tzinfo=UTC)
        later = start.replace(day=15).date()
        ThresholdHistory.objects.create(
            athlete=athlete, field="ftp", kind="measured", value_numeric=200, effective_from=later, current_from=later
        )
        content = build_tcx(start, sport="Biking", duration_s=300, power=200, hr=140, distance_m=1500)
        client = _bearer_client(athlete)

        response = client.post("/v1/activities", {"file": SimpleUploadedFile("ride.tcx", content)}, format="multipart")
        upload_id = response.json()["id"]
        poll = client.get(f"/v1/uploads/{upload_id}").json()
        activity = Activity.objects.get(pk=poll["activity_id"])

        self.assertEqual(activity.avg_power, 200)
        self.assertEqual(activity.norm_power, 200)
        self.assertEqual(activity.intensity, 1.0)
        self.assertEqual(activity.tss, 8)  # round(300*200*1 / (200*3600) * 100)
        # The later measurement supplies the rating, but there is still no zone reference
        # on the day of this short ride.
        self.assertIsNone(reference_for(athlete, "bike_power", activity))

        curve = DurationCurve.objects.get(activity=activity, metric="power")
        for key in ("5", "15", "30", "60", "300"):
            self.assertEqual(curve.points[key], 200.0)

        effort = BestEffort.objects.get(athlete=athlete, kind="cycling_power", window="1min")
        self.assertEqual(effort.value, 200.0)
        self.assertEqual(effort.activity_id, activity.id)


class RealFitIngestionTests(TestCase):
    """End-to-end ingestion of real device FIT files through the HTTP upload pipeline."""

    def setUp(self):
        self.athlete = User.objects.create_user(
            email="realfit@example.cc", password="x", name="Real Fit Athlete", ftp=250, critical_run_power=280
        )

    def _upload_fixture(self, name):
        content = (FIXTURES_DIR / name).read_bytes()
        client = _bearer_client(self.athlete)
        response = client.post("/v1/activities", {"file": SimpleUploadedFile(name, content)}, format="multipart")
        self.assertEqual(response.status_code, 202)
        upload_id = response.json()["id"]
        poll = client.get(f"/v1/uploads/{upload_id}").json()
        self.assertEqual(poll["status"], "ready", poll)
        return Activity.objects.get(pk=poll["activity_id"])

    def test_cycling_indoor_ingests_with_power_based_tss(self):
        activity = self._upload_fixture("cycling_indoor.fit")
        self.assertEqual(activity.sport, "bike")
        self.assertEqual(activity.environment, "indoor")
        self.assertEqual(Record.objects.filter(activity=activity).count(), 4283)
        self.assertEqual(Lap.objects.filter(activity=activity).count(), 8)
        self.assertIsNotNone(activity.norm_power)
        self.assertGreater(activity.norm_power, 0)
        self.assertGreater(activity.tss, 0)
        self.assertTrue(DurationCurve.objects.filter(activity=activity, metric="power").exists())
        self.assertTrue(BestEffort.objects.filter(athlete=self.athlete, kind="cycling_power").exists())
        # A real, sufficiently-long ride creates a threshold-history entry sourced from this
        # activity's own effort - the exact value depends on the fixture's real power data, so
        # just check it resolved to something rather than hardcoding the number.
        ftp = reference_for(self.athlete, "bike_power", activity)
        self.assertIsNotNone(ftp)
        self.assertGreater(ftp, 0)
        self.assertIsNone(reference_for(self.athlete, "run_power", activity))

    def test_cycling_indoor_ingests_core_sensor_fields_but_no_avg_air_temp(self):
        activity = self._upload_fixture("cycling_indoor.fit")
        self.assertTrue(Record.objects.filter(activity=activity, core_temp__isnull=False).exists())
        self.assertTrue(Record.objects.filter(activity=activity, skin_temp__isnull=False).exists())
        self.assertTrue(Record.objects.filter(activity=activity, heat_strain__isnull=False).exists())
        # Bike rides never carry a Stryd footpod, so the run-only avg fields stay null.
        self.assertIsNone(activity.avg_air_temp)
        self.assertIsNone(activity.avg_humidity)

    def test_cycling_indoor_derives_avg_max_heat_strain_core_and_skin_temp_from_core_sensor(self):
        # Unlike avg_air_temp/avg_humidity above, these are NOT run-only - a CORE sensor is
        # commonly paired for indoor cycling too, and this fixture proves it.
        activity = self._upload_fixture("cycling_indoor.fit")
        self.assertIsNotNone(activity.avg_heat_strain)
        self.assertIsNotNone(activity.max_heat_strain)
        self.assertIsNotNone(activity.avg_core_temp)
        self.assertIsNotNone(activity.max_core_temp)
        self.assertIsNotNone(activity.avg_skin_temp)
        self.assertIsNotNone(activity.max_skin_temp)
        self.assertGreaterEqual(activity.max_heat_strain, activity.avg_heat_strain)
        self.assertGreaterEqual(activity.max_core_temp, activity.avg_core_temp)
        self.assertGreaterEqual(activity.max_skin_temp, activity.avg_skin_temp)

    def test_cycling_indoor_derives_garmin_training_effect(self):
        activity = self._upload_fixture("cycling_indoor.fit")
        self.assertAlmostEqual(activity.aerobic_training_effect, 4.2, places=1)
        self.assertAlmostEqual(activity.anaerobic_training_effect, 0.0, places=1)
        self.assertEqual(activity.training_effect_label, "Highly Improving")

    def test_training_effect_is_exposed_on_the_api_response(self):
        activity = self._upload_fixture("cycling_indoor.fit")
        response = _bearer_client(self.athlete).get(f"/v1/activities/{activity.id}")
        body = response.json()
        self.assertAlmostEqual(body["aerobic_training_effect"], 4.2, places=1)
        self.assertAlmostEqual(body["anaerobic_training_effect"], 0.0, places=1)
        self.assertEqual(body["training_effect_label"], "Highly Improving")

    def test_running_outdoor_marathon_derives_avg_air_temp_and_humidity_from_stryd(self):
        activity = self._upload_fixture("running_outdoor_marathon.fit")
        self.assertTrue(Record.objects.filter(activity=activity, air_temp__isnull=False).exists())
        self.assertTrue(Record.objects.filter(activity=activity, humidity__isnull=False).exists())
        self.assertFalse(Record.objects.filter(activity=activity, core_temp__isnull=False).exists())
        self.assertAlmostEqual(activity.avg_air_temp, 17.9, places=1)
        self.assertEqual(activity.avg_humidity, 58)

    def test_running_outdoor_marathon_training_effect_at_the_overreaching_boundary(self):
        activity = self._upload_fixture("running_outdoor_marathon.fit")
        self.assertAlmostEqual(activity.aerobic_training_effect, 5.0, places=1)
        self.assertEqual(activity.training_effect_label, "Overreaching")

    def test_running_treadmill_ingests_with_stryd_power(self):
        activity = self._upload_fixture("running_treadmill.fit")
        self.assertEqual(activity.sport, "run")
        self.assertEqual(activity.environment, "indoor")
        self.assertEqual(Record.objects.filter(activity=activity).count(), 5299)
        self.assertIsNotNone(activity.norm_power)
        self.assertGreater(activity.tss, 0)
        self.assertTrue(BestEffort.objects.filter(athlete=self.athlete, kind="running_power").exists())
        critical_run_power = reference_for(self.athlete, "run_power", activity)
        self.assertIsNotNone(critical_run_power)
        self.assertGreater(critical_run_power, 0)
        self.assertIsNone(reference_for(self.athlete, "bike_power", activity))

    def test_running_treadmill_derives_avg_env_fields_from_stryd_and_stores_core_records(self):
        activity = self._upload_fixture("running_treadmill.fit")
        self.assertTrue(Record.objects.filter(activity=activity, core_temp__isnull=False).exists())
        self.assertTrue(Record.objects.filter(activity=activity, skin_temp__isnull=False).exists())
        self.assertTrue(Record.objects.filter(activity=activity, heat_strain__isnull=False).exists())
        self.assertAlmostEqual(activity.avg_air_temp, 20.8, places=1)
        self.assertEqual(activity.avg_humidity, 35)

    def test_running_treadmill_under_native_preference_ignores_the_stryd_only_files_power_entirely(self):
        # This device is Stryd-only (no native power meter at all - see
        # RealFitFixtureParserTests in test_parsers.py) - under the "native" preference, its
        # power must be completely ignored end to end, not fall back to the only data present.
        self.athlete.running_power_source = "native"
        self.athlete.save(update_fields=["running_power_source"])

        activity = self._upload_fixture("running_treadmill.fit")

        self.assertEqual(activity.power_source, "native")
        self.assertFalse(Record.objects.filter(activity=activity, power__isnull=False).exists())
        self.assertIsNone(activity.norm_power)
        self.assertFalse(BestEffort.objects.filter(athlete=self.athlete, kind="running_power").exists())
        self.assertIsNone(reference_for(self.athlete, "run_power", activity))

    def test_parse_time_dual_keep_creates_nothing_when_the_other_candidate_is_entirely_absent_but_something_when_it_isnt(
        self,
    ):
        # running_treadmill.fit is Stryd-only - there's genuinely no native candidate in this
        # file. Under the "stryd" preference (stryd primary, native is "the other" candidate),
        # create_parse_time_running_power_source must not create anything - the file never had
        # the other candidate at all. Under "native" preference, though, stryd itself becomes
        # "the other" candidate - and the file DOES have that - so a source/stream must be
        # created, even though native (now primary) has no data of its own (see the preceding
        # test for that half).
        stryd_preference_activity = self._upload_fixture("running_treadmill.fit")
        self.assertFalse(ActivitySource.objects.filter(activity=stryd_preference_activity).exists())

        # A separate athlete, not the same one re-uploading - the same file twice for one
        # athlete would trip #498's overlap detection (409), unrelated to what's under test here.
        self.athlete = User.objects.create_user(
            email="realfit-native-preference@example.cc",
            password="x",
            name="Native Preference Athlete",
            running_power_source="native",
        )
        native_preference_activity = self._upload_fixture("running_treadmill.fit")

        sources = list(ActivitySource.objects.filter(activity=native_preference_activity))
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0].source_kind, "stryd")
        self.assertEqual(sources[0].origin, "file")

    def test_patch_avg_air_temp_ignored_after_stryd_ingestion(self):
        activity = self._upload_fixture("running_treadmill.fit")
        client = _bearer_client(self.athlete)
        response = client.patch(f"/v1/activities/{activity.id}", {"avg_air_temp": 99.0}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertAlmostEqual(response.json()["avg_air_temp"], 20.8, places=1)


class ThresholdHistoryIngestionTests(TestCase):
    """recompute_for_activity (athletes/threshold_history.py) wired into the real ingestion
    pipeline, end to end - not just unit-tested against synthetic series (see
    athletes.tests.ThresholdHistoryAlgorithmTests for the algorithm's own thorough unit
    coverage). Uses build_tcx for exact, controlled power values - a real FIT fixture's implied
    value isn't something to hardcode assertions against."""

    def test_a_qualifying_ride_creates_a_threshold_history_entry_sourced_from_it(self):
        athlete = User.objects.create_user(email="threshold-ingest@example.cc", password="x", name="Athlete", ftp=200)
        start = datetime(2026, 6, 20, 7, 0, tzinfo=UTC)
        client = _bearer_client(athlete)
        short = build_tcx(start.replace(day=18), sport="Biking", duration_s=300, power=200, hr=140, distance_m=1500)
        response = client.post("/v1/activities", {"file": SimpleUploadedFile("short.tcx", short)}, format="multipart")
        poll = client.get(f"/v1/uploads/{response.json()['id']}").json()
        early = Activity.objects.get(pk=poll["activity_id"])
        self.assertIsNone(early.intensity)
        # Exactly the 20-minute FTP-test window at 220W implies FTP = round(0.95*220) = 209 - a
        # plausible ~4.5% bump from the athlete's existing 200, well within the default 30%
        # sanity band.
        content = build_tcx(start, sport="Biking", duration_s=1200, power=220, hr=140, distance_m=6000)
        client = _bearer_client(athlete)
        response = client.post("/v1/activities", {"file": SimpleUploadedFile("ride.tcx", content)}, format="multipart")
        upload_id = response.json()["id"]
        poll = client.get(f"/v1/uploads/{upload_id}").json()
        activity = Activity.objects.get(pk=poll["activity_id"])

        entry = ThresholdHistory.objects.get(athlete=athlete, field="ftp")
        self.assertEqual(entry.value_numeric, 209)
        self.assertEqual(entry.source_activity_id, activity.id)
        self.assertEqual(entry.current_from, start.date())
        self.assertEqual(entry.current_from, entry.effective_from)

        athlete.refresh_from_db()
        self.assertEqual(athlete.ftp, 209)
        early.refresh_from_db()
        self.assertEqual((early.tss, early.intensity), (8, 0.957))

    def test_a_qualifying_first_ever_run_bootstraps_critical_run_power_and_gets_its_own_best_effort(self):
        # Issue #525: critical_run_power starts unset (no fixture default, unlike
        # RealFitIngestionTests' athlete) - this run must be the one to establish it. If the
        # threshold check ran after update_best_efforts (as a reordering mistake once did, caught
        # by backend_java's RunningPowerSourceIngestionTest), this run's own running_power best
        # effort would be silently skipped, since update_best_efforts' running_power branch
        # requires athlete.critical_run_power to already be truthy.
        athlete = User.objects.create_user(email="threshold-ingest-bootstrap@example.cc", password="x", name="Athlete")
        start = datetime(2026, 6, 20, 7, 0, tzinfo=UTC)
        content = build_tcx(start, sport="Running", duration_s=3600, power=250, hr=150, distance_m=12000)
        client = _bearer_client(athlete)
        response = client.post("/v1/activities", {"file": SimpleUploadedFile("run.tcx", content)}, format="multipart")
        upload_id = response.json()["id"]
        poll = client.get(f"/v1/uploads/{upload_id}").json()
        activity = Activity.objects.get(pk=poll["activity_id"])

        athlete.refresh_from_db()
        self.assertEqual(athlete.critical_run_power, 250)
        self.assertTrue(BestEffort.objects.filter(athlete=athlete, kind="running_power", activity=activity).exists())

    def test_too_short_a_ride_creates_no_entry(self):
        athlete = User.objects.create_user(
            email="threshold-ingest-short@example.cc", password="x", name="Athlete", ftp=200
        )
        start = datetime(2026, 6, 20, 7, 0, tzinfo=UTC)
        content = build_tcx(start, sport="Biking", duration_s=300, power=220, hr=140, distance_m=1500)
        client = _bearer_client(athlete)
        response = client.post("/v1/activities", {"file": SimpleUploadedFile("ride.tcx", content)}, format="multipart")
        upload_id = response.json()["id"]
        client.get(f"/v1/uploads/{upload_id}")

        self.assertFalse(ThresholdHistory.objects.filter(athlete=athlete, field="ftp").exists())

    def test_an_implausible_outlier_is_rejected(self):
        athlete = User.objects.create_user(
            email="threshold-ingest-outlier@example.cc", password="x", name="Athlete", ftp=200
        )
        start = datetime(2026, 6, 20, 7, 0, tzinfo=UTC)
        # 500W implies FTP ~475 - a 137% jump, well past the default 30% sanity band (likely
        # corrupt power data, e.g. a sensor fault).
        content = build_tcx(start, sport="Biking", duration_s=1200, power=500, hr=170, distance_m=12000)
        client = _bearer_client(athlete)
        response = client.post("/v1/activities", {"file": SimpleUploadedFile("ride.tcx", content)}, format="multipart")
        upload_id = response.json()["id"]
        client.get(f"/v1/uploads/{upload_id}")

        self.assertFalse(ThresholdHistory.objects.filter(athlete=athlete, field="ftp").exists())
        athlete.refresh_from_db()
        self.assertEqual(athlete.ftp, 200)  # unchanged
