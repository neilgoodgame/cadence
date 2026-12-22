"""Issue #732's reported scenario, end to end: an HR-only clean_stream repair on an old run leaves a
Stryd athlete's critical run power ledger, stale flag and run IF/TSS alone when power supplies the
decay load, and the ledger built incrementally equals two clean replays of the same inputs.
Mirrors backend_java's HeartRateRepairKeepsRunThresholdIntegrationTest.

Times are relative to today so "day 330" is now: clean_stream's cascade runs through the real
date. Day 0 is an ordinary run whose heart rate has a bad segment; day 10 sets a 330 W anchor; 270
W and 268 W efforts follow on days 265 and 285 (the issue's fixture)."""

from datetime import UTC, date, datetime, timedelta

from django.test import TestCase

from accounts.models import User
from athletes.models import ThresholdHistory
from athletes.threshold_decay_recompute import resimulate_suffix
from athletes.threshold_history import is_stale
from uploads.processing import recompute_tss_for_athlete

from .. import stream_clean_service
from ..models import Activity, Record

FIELD = "critical_run_power"
RUNS = {0: 240, 10: 330, 265: 270, 285: 268}
LAST_DAY = 330
BAD_HR = range(1000, 1060)


class HeartRateRepairKeepsRunThresholdTests(TestCase):
    def setUp(self):
        self.day0 = date.today() - timedelta(days=LAST_DAY)
        self.athlete = User.objects.create_user(
            email="hr-repair-732@example.cc",
            password="x",
            name="Runner",
            running_power_source="stryd",
            lthr=165,
            threshold_decay_enabled=True,
            threshold_window_days=112,
            threshold_sanity_pct=50,
            threshold_decay_tau_days=28,
            threshold_decay_min_pct=3,
            threshold_decay_max_pct=12,
        )
        self.runs = {}
        # Incremental: each run as it lands, then the daily job, one day at a time.
        for n in range(LAST_DAY + 1):
            today = self.day0 + timedelta(days=n)
            if n in RUNS:
                self.runs[n] = self._run(today, RUNS[n], bad_hr=n == 0)
            resimulate_suffix(self.athlete, FIELD, today, end=today)
        recompute_tss_for_athlete(self.athlete)

    def _run(self, day, power, bad_hr=False):
        start = datetime(day.year, day.month, day.day, 7, tzinfo=UTC)
        activity = Activity.objects.create(
            athlete=self.athlete, sport="run", name="Run", start_date=start, moving_time=3600, power_source="stryd"
        )
        Record.objects.bulk_create(
            Record(
                activity=activity,
                t=t,
                ts=start + timedelta(seconds=t),
                power=power,
                heartrate=215 if bad_hr and t in BAD_HR else 150,
            )
            for t in range(3600)
        )
        return activity

    def _ledger(self):
        rows = ThresholdHistory.objects.filter(athlete=self.athlete, field=FIELD).order_by("current_from", "id")
        return [(r.kind, r.value_numeric, r.effective_from, r.current_from, r.source_activity_id) for r in rows]

    def _ratings(self):
        return {
            a.id: (a.intensity, a.tss)
            for a in Activity.objects.filter(athlete=self.athlete).exclude(id=self.runs[0].id)
        }

    def test_an_hr_only_repair_leaves_the_power_threshold_alone(self):
        ledger, ratings, stale = self._ledger(), self._ratings(), is_stale(self.athlete, FIELD)
        day0_rating = Activity.objects.values_list("intensity", "tss").get(pk=self.runs[0].id)
        self.assertTrue(all(intensity and tss for intensity, tss in [*ratings.values(), day0_rating]))
        # Once the 330 W anchor expires (day 123), the 270 W effort governs from day 265: the value
        # eases towards it (tau 28 days) with no floor under it, and is 272 W by day 330 - not the
        # 290 W the old floor held it at (#732).
        self.assertEqual(ledger[-1][0], "decayed")
        self.assertEqual(ledger[-1][1], 272)
        self.assertIn(("measured", 330, self.day0 + timedelta(days=10)), [row[:3] for row in ledger])

        result = stream_clean_service.clean_stream(self.runs[0].id, "heartrate", [(BAD_HR.start, BAD_HR.stop - 1)])

        self.assertIsNotNone(result.patch_id)
        self.assertEqual(set(self.runs[0].records.filter(t__in=BAD_HR).values_list("heartrate", flat=True)), {150})
        self.assertEqual(self._ledger(), ledger)
        self.assertEqual(is_stale(self.athlete, FIELD), stale)
        self.assertEqual(self._ratings(), ratings)
        # The repaired run itself is re-rated, but its power and threshold didn't change.
        self.assertEqual(Activity.objects.values_list("intensity", "tss").get(pk=self.runs[0].id), day0_rating)

    def test_incremental_processing_equals_two_clean_replays(self):
        incremental = self._ledger()
        for _ in range(2):
            resimulate_suffix(self.athlete, FIELD, self.day0, end=self.day0 + timedelta(days=LAST_DAY))
            self.assertEqual(self._ledger(), incremental)
