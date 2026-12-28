from datetime import UTC, datetime, timedelta

from django.test import TestCase

from accounts.models import User
from activities.activity_post_processing import (
    recompute_duration_curve_and_best_efforts,
    recompute_power_hr_and_decoupling,
)
from activities.intensity_histogram import ensure_histogram
from activities.models import Activity, BestEffort, DurationCurve, Record
from athletes.models import ThresholdHistory
from athletes.threshold_history import current_window_value
from uploads.models import Upload
from uploads.processing import _ingest_activity

from .helpers import _bearer_client, _json


class RunningPowerCapTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(
            email="run-cap-628@example.cc",
            password="x",
            name="Runner",
            critical_run_power=300,
            decoupling_warmup_minutes=0,
        )
        self.start = datetime(2026, 1, 1, tzinfo=UTC)

    def _spiky_activity(self, sport, seconds):
        activity = Activity.objects.create(
            athlete=self.athlete, sport=sport, start_date=self.start, moving_time=seconds, name="Spiky session"
        )
        activity.records.bulk_create(
            Record(activity=activity, t=t, ts=self.start + timedelta(seconds=t), power=2000 if t < 60 else 300)
            for t in range(seconds)
        )
        return activity

    def test_cycling_retains_high_power_in_histogram_and_durability(self):
        ride = self._spiky_activity("bike", 300)
        self.assertIn(2000, ensure_histogram(ride).power_30s)
        recompute_power_hr_and_decoupling(ride.id)
        self.assertEqual(ride.durability_rows.get(threshold=0, window_s=300).power, 640)

    def test_historical_spikes_are_missing_across_calculations(self):
        # Same historical stream as Java's RunningPowerCapIntegrationTest (#628, #752).
        run = self._spiky_activity("run", 3600)
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="critical_run_power",
            value_numeric=300,
            effective_from=self.start.date(),
            current_from=self.start.date(),
        )
        # Read before recomputation populates the histogram from the derived stats path.
        self.assertEqual(max(ensure_histogram(run).power_30s), 300)
        recompute_duration_curve_and_best_efforts(run.id)
        recompute_power_hr_and_decoupling(run.id)
        run.refresh_from_db()
        self.assertEqual(run.decoupling_power_coverage_pct, 98)
        fresh = run.durability_rows.filter(threshold=0).values_list("window_s", "power")
        self.assertEqual(dict(fresh), {300: 300, 1200: 300, 3600: 295})
        self.assertEqual(run.norm_power, 299)
        self.assertEqual(run.tss, 99)
        self.assertEqual(BestEffort.objects.get(activity=run, kind="running_power", window="1min").value, 300)
        points = DurationCurve.objects.get(activity=run, metric="power").points
        self.assertEqual(points["60"], 300)
        self.assertEqual(points["3600"], 295)
        candidate = current_window_value(self.athlete, "critical_run_power", self.start.date())
        self.assertEqual(candidate.implied_value, 295)
        run.records.update(power=2000)
        self.assertIsNone(current_window_value(self.athlete, "critical_run_power", self.start.date()))

    def test_ingest_and_stream_honor_cap_only_for_runs(self):
        self.athlete.max_running_power_watts = 725
        self.athlete.save()
        for sport in ("run", "bike"):
            parsed = {
                "sport": sport,
                "environment": "outdoor",
                "has_gps": False,
                "start_date": self.start,
                "source": "fit",
                "samples": [{"t": t, "power": power, "power_stryd": power} for t, power in enumerate([725, 726, None])],
            }
            activity = _ingest_activity(Upload(), parsed, self.athlete, None, False)
            expected = [725, None, None] if sport == "run" else [725, 726, None]
            self.assertEqual(list(activity.records.order_by("t").values_list("power", flat=True)), expected)
            activity.records.filter(t=1).update(power=726)
            response = _bearer_client(self.athlete).get(f"/v1/activities/{activity.id}/streams?fields=power")
            self.assertEqual(_json(response)["fields"]["power"], expected)
            self.assertEqual(activity.records.get(t=1).power, 726)
