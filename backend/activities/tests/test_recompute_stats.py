import json
from datetime import date, timedelta

from django.test import TestCase

from accounts.models import User
from athletes.models import ThresholdHistory

from ..models import ActivityDurability, DurationCurve, Record
from .helpers import _bearer_client, _delegated_client, _make_activity


def _final_stream_event(response) -> dict:
    content = b"".join(response.streaming_content).decode()
    marker = "event: done\ndata: "
    payload = content[content.rindex(marker) + len(marker) :].split("\n\n", 1)[0]
    return json.loads(payload)


class RecomputeActivityStatsViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete", lthr=160)
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")

    def _make_activity_with_records(self):
        activity = _make_activity(self.athlete, moving_time=3600)
        for t in range(3600):
            Record.objects.create(
                activity=activity,
                t=t,
                ts=activity.start_date + timedelta(seconds=t),
                power=200,
                cadence=85,
                speed=8.0,
                altitude=100 + (t % 10),
                heartrate=160,
            )
        return activity

    def test_backfills_stats_from_stored_records(self):
        activity = self._make_activity_with_records()
        self.assertIsNone(activity.max_power)

        response = _bearer_client(self.athlete).post(f"/v1/activities/{activity.id}/recompute-stats")
        self.assertEqual(response.status_code, 200)
        body = response.json()

        self.assertEqual(body["max_power"], 200)
        self.assertEqual(body["avg_cadence"], 85)
        self.assertEqual(body["max_cadence"], 85)
        self.assertAlmostEqual(body["max_speed"], 28.8, places=1)  # 8.0 m/s -> km/h
        self.assertEqual(body["elevation_min"], 100)
        self.assertEqual(body["elevation_max"], 109)
        # A 0-9m sawtooth every 10 samples is sensor-noise-scale, not real elevation change -
        # smoothed, it nets out to near zero rather than summing every micro-fluctuation.
        self.assertLess(body["ascent"], 20)
        self.assertLess(body["total_descent"], 20)
        self.assertIsNotNone(body["calories"])
        # All samples at 100% of LTHR (160) -> Z4 Threshold -> 60 min * zone 4 = 240.
        self.assertEqual(body["trimp"], 240.0)

        activity.refresh_from_db()
        self.assertEqual(activity.max_power, 200)

    def test_missing_source_data_leaves_fields_null(self):
        activity = _make_activity(self.athlete, moving_time=60)
        Record.objects.create(activity=activity, t=0, ts=activity.start_date)

        response = _bearer_client(self.athlete).post(f"/v1/activities/{activity.id}/recompute-stats")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIsNone(body["max_power"])
        self.assertIsNone(body["avg_cadence"])
        self.assertIsNone(body["calories"])

    def test_recompute_stats_now_also_sets_tss_alongside_intensity(self):
        # Issue #481: recompute-stats used to update intensity but never tss. Real case: FTP
        # changed 232 -> 255, a 185W-NP/3.31h ride's IF should drop to 0.725 and TSS to 174.
        activity = _make_activity(
            self.athlete,
            sport="bike",
            moving_time=11916,
            tss=211,
            intensity=0.798,  # stale, as if rated at FTP 232
        )
        self.athlete.ftp = 255
        self.athlete.save(update_fields=["ftp"])
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=255,
            effective_from=activity.start_date.date(),
            current_from=activity.start_date.date(),
        )
        for t in range(11916):
            Record.objects.create(activity=activity, t=t, ts=activity.start_date + timedelta(seconds=t), power=185)

        response = _bearer_client(self.athlete).post(f"/v1/activities/{activity.id}/recompute-stats")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertAlmostEqual(body["intensity"], 0.725, delta=0.0005)
        self.assertEqual(body["tss"], 174)

    def test_outsider_cannot_recompute(self):
        activity = self._make_activity_with_records()
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.post(f"/v1/activities/{activity.id}/recompute-stats")
        self.assertEqual(response.status_code, 403)

    # Regression test for a real bug found live: a Stryd ambient-sensor pairing failure
    # reports a flat 0.0C/0% for an entire activity instead of omitting the reading - 25 of
    # a real account's 572 Stryd-equipped activities affected. _sanitize_environment_samples
    # treats that as missing data, not a real reading, but only recomputing an activity
    # actually corrects an already-stored stale 0/0 - it isn't touched by anything else.
    def test_backfill_corrects_a_stryd_zero_fallback_to_null_instead_of_leaving_it_stale(self):
        activity = _make_activity(self.athlete, moving_time=60, avg_air_temp=0.0, avg_humidity=0)
        for t in range(60):
            Record.objects.create(
                activity=activity, t=t, ts=activity.start_date + timedelta(seconds=t), air_temp=0.0, humidity=0
            )

        response = _bearer_client(self.athlete).post(f"/v1/activities/{activity.id}/recompute-stats")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["avg_air_temp"])
        self.assertIsNone(response.json()["avg_humidity"])

    def test_backfill_computes_real_air_temp_and_humidity_for_run_activities(self):
        activity = _make_activity(self.athlete, moving_time=60)
        for t in range(60):
            Record.objects.create(
                activity=activity,
                t=t,
                ts=activity.start_date + timedelta(seconds=t),
                air_temp=18.0 + (t % 3),
                humidity=55 + (t % 5),
            )

        response = _bearer_client(self.athlete).post(f"/v1/activities/{activity.id}/recompute-stats")
        self.assertEqual(response.status_code, 200)
        self.assertAlmostEqual(response.json()["avg_air_temp"], 19.0, delta=0.5)
        self.assertAlmostEqual(response.json()["avg_humidity"], 57, delta=2)

    def test_backfill_computes_heat_strain_core_and_skin_temp_for_any_sport(self):
        # Unlike air_temp/humidity (Stryd, running-only), a CORE body-temperature sensor is
        # commonly paired for any sport - this must NOT be gated to sport == "run".
        activity = _make_activity(self.athlete, sport="bike", moving_time=60)
        for t in range(60):
            Record.objects.create(
                activity=activity,
                t=t,
                ts=activity.start_date + timedelta(seconds=t),
                heat_strain=1.0 + (t % 3) * 0.5,
                core_temp=37.0 + (t % 4) * 0.1,
                skin_temp=33.0 + (t % 5) * 0.1,
            )

        response = _bearer_client(self.athlete).post(f"/v1/activities/{activity.id}/recompute-stats")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertAlmostEqual(body["avg_heat_strain"], 1.5, delta=0.2)
        self.assertEqual(body["max_heat_strain"], 2.0)
        self.assertAlmostEqual(body["avg_core_temp"], 37.15, delta=0.1)
        self.assertAlmostEqual(body["max_core_temp"], 37.3, delta=0.05)
        self.assertAlmostEqual(body["avg_skin_temp"], 33.2, delta=0.1)
        self.assertAlmostEqual(body["max_skin_temp"], 33.4, delta=0.05)

    def test_recompute_also_computes_decoupling_and_durability(self):
        # End-to-end wiring check (the computation itself - qualification, halves, durability
        # cells - is covered by uploads.tests.test_decoupling_durability): recompute-stats on a
        # real bike activity with 4200s of steady, qualifying Records should populate the
        # Activity's decoupling_* fields and write ActivityDurability rows.
        activity = _make_activity(self.athlete, sport="bike", moving_time=4200)
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=250,
            source_activity=activity,
            effective_from=date(2025, 1, 1),
            current_from=date(2025, 1, 1),
        )
        for t in range(4200):
            Record.objects.create(
                activity=activity,
                t=t,
                ts=activity.start_date + timedelta(seconds=t),
                power=200,
                heartrate=140,
            )

        response = _bearer_client(self.athlete).post(f"/v1/activities/{activity.id}/recompute-stats")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["decoupling_qualified"])
        self.assertEqual(body["steady_seconds"], 3900)  # 4200 - the default 5 min (300s) warmup trim
        self.assertIsNotNone(body["decoupling_pct"])

        activity.refresh_from_db()
        self.assertTrue(activity.decoupling_qualified)
        self.assertGreater(ActivityDurability.objects.filter(activity=activity).count(), 0)
        fresh_row = ActivityDurability.objects.get(activity=activity, threshold=0, window_s=1200)
        self.assertEqual(fresh_row.power, 200)


class RecomputeActivityTssViewTests(TestCase):
    """recompute-tss reads the ThresholdHistory value effective as of the activity's own date,
    not the athlete's current profile - the actual bug this feature fixes (see
    athletes/zones.py::reference_for)."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="tss-recompute@example.cc", password="x", name="Athlete", ftp=300)

    def test_recompute_uses_the_historical_value_not_the_current_ftp(self):
        activity = _make_activity(self.athlete, sport="bike", moving_time=3600, tss=0)
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=200,
            source_activity=activity,
            effective_from=date(2025, 12, 1),
            current_from=date(2025, 12, 1),
        )
        for t in range(3600):
            Record.objects.create(activity=activity, t=t, ts=activity.start_date + timedelta(seconds=t), power=200)

        response = _bearer_client(self.athlete).post(f"/v1/activities/{activity.id}/recompute-tss")
        self.assertEqual(response.status_code, 200)
        # 200W at a 200W historical FTP for a full hour = 100 TSS, not the ~44 a re-rate against
        # the athlete's current 300 FTP would silently have produced.
        self.assertEqual(response.json()["tss"], 100)
        activity.refresh_from_db()
        self.assertEqual(activity.tss, 100)


class RecomputeAthleteStatsViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="bulk-athlete@example.cc", password="x", name="Athlete", lthr=160)
        self.outsider = User.objects.create_user(email="bulk-outsider@example.cc", password="x", name="Outsider")

    def _make_activity_with_records(self, **kwargs):
        activity = _make_activity(self.athlete, moving_time=3600, **kwargs)
        for t in range(3600):
            Record.objects.create(
                activity=activity,
                t=t,
                ts=activity.start_date + timedelta(seconds=t),
                power=200,
                cadence=85,
                speed=8.0,
                altitude=100 + (t % 10),
                heartrate=160,
            )
        return activity

    def test_backfills_stats_across_all_of_the_athletes_activities(self):
        first = self._make_activity_with_records()
        second = self._make_activity_with_records(name="Evening Run")
        self.assertIsNone(first.max_power)
        self.assertIsNone(second.max_power)

        response = _bearer_client(self.athlete).post(f"/v1/athletes/{self.athlete.id}/recompute-stats")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(_final_stream_event(response)["updated"], 2)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.max_power, 200)
        self.assertEqual(second.max_power, 200)
        self.assertIsNotNone(first.calories)
        self.assertIsNotNone(second.calories)

    def test_does_not_touch_other_athletes_activities(self):
        other_athlete = User.objects.create_user(email="bulk-other@example.cc", password="x", name="Other")
        other_activity = _make_activity(other_athlete)

        response = _bearer_client(self.athlete).post(f"/v1/athletes/{self.athlete.id}/recompute-stats")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(_final_stream_event(response)["updated"], 0)

        other_activity.refresh_from_db()
        self.assertIsNone(other_activity.max_power)

    def test_activities_with_no_records_are_not_counted_as_updated(self):
        # No lthr on this athlete (unlike self.athlete) so compute_edwards_trimp also has
        # nothing to compute - otherwise trimp still resolves to 0.0 (a real "zero time in
        # any zone" value, distinct from "nothing to backfill") even with zero records. tss=0
        # (not _make_activity's usual filler default of 50) - with no records and no ftp, the
        # correctly-rated tss for this activity actually is 0, so this must already be it, or
        # rate_activity's own fix (issue #481) would legitimately count it as changed.
        no_lthr_athlete = User.objects.create_user(email="bulk-no-lthr@example.cc", password="x", name="No LTHR")
        _make_activity(no_lthr_athlete, tss=0)

        response = _bearer_client(no_lthr_athlete).post(f"/v1/athletes/{no_lthr_athlete.id}/recompute-stats")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(_final_stream_event(response)["updated"], 0)

    def test_outsider_cannot_bulk_recompute(self):
        self._make_activity_with_records()
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.post(f"/v1/athletes/{self.athlete.id}/recompute-stats")
        self.assertEqual(response.status_code, 403)

    def test_streams_progress_after_each_activity(self):
        self._make_activity_with_records()
        self._make_activity_with_records(name="Evening Run")
        self._make_activity_with_records(name="Long Ride")

        response = _bearer_client(self.athlete).post(f"/v1/athletes/{self.athlete.id}/recompute-stats")
        content = b"".join(response.streaming_content).decode()
        progress_events = [
            json.loads(block[len("data: ") :]) for block in content.split("\n\n") if block.startswith("data: ")
        ]

        self.assertEqual(len(progress_events), 3)
        self.assertEqual(progress_events[0], {"current": 1, "total": 3})
        self.assertEqual(progress_events[-1], {"current": 3, "total": 3})


# Regression coverage for a real gap found live: Django's scheduling MCP tools were missing
# move_workout/unschedule_workout (see scheduling/mcp.py), which prompted a broader Django-vs-Java
# parity audit - this endpoint (backend_java's CurveController#recompute) turned out to be
# entirely missing here. Nothing else in this backend recomputes duration curves for an activity
# that already exists (in particular, dataexport's import restores raw Record rows but never
# recomputes curves from them - same gap RecomputeAthleteStatsView exists to backfill for stats).
class RecomputeAthleteCurvesViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="curves-athlete@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="curves-outsider@example.cc", password="x", name="Outsider")

    def _make_activity_with_records(self, **kwargs):
        activity = _make_activity(self.athlete, moving_time=3600, **kwargs)
        for t in range(3600):
            Record.objects.create(
                activity=activity, t=t, ts=activity.start_date + timedelta(seconds=t), power=200, heartrate=140
            )
        return activity

    def test_backfills_curves_across_all_of_the_athletes_activities(self):
        activity = self._make_activity_with_records()
        self.assertFalse(DurationCurve.objects.filter(activity=activity).exists())

        response = _bearer_client(self.athlete).post(f"/v1/athletes/{self.athlete.id}/curves/recompute")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(_final_stream_event(response)["processed"], 1)

        power_curve = DurationCurve.objects.get(activity=activity, metric="power")
        self.assertEqual(power_curve.points["5"], 200.0)
        self.assertTrue(DurationCurve.objects.filter(activity=activity, metric="heartrate").exists())

    def test_does_not_touch_other_athletes_activities(self):
        other_athlete = User.objects.create_user(email="curves-other@example.cc", password="x", name="Other")
        other_activity = _make_activity(other_athlete)

        response = _bearer_client(self.athlete).post(f"/v1/athletes/{self.athlete.id}/curves/recompute")
        self.assertEqual(response.status_code, 200)

        self.assertFalse(DurationCurve.objects.filter(activity=other_activity).exists())

    def test_outsider_cannot_bulk_recompute(self):
        self._make_activity_with_records()
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.post(f"/v1/athletes/{self.athlete.id}/curves/recompute")
        self.assertEqual(response.status_code, 403)

    def test_streams_progress_after_each_activity(self):
        self._make_activity_with_records()
        self._make_activity_with_records(name="Evening Run")

        response = _bearer_client(self.athlete).post(f"/v1/athletes/{self.athlete.id}/curves/recompute")
        content = b"".join(response.streaming_content).decode()
        progress_events = [
            json.loads(block[len("data: ") :]) for block in content.split("\n\n") if block.startswith("data: ")
        ]

        self.assertEqual(len(progress_events), 2)
        self.assertEqual(progress_events[-1], {"current": 2, "total": 2})
