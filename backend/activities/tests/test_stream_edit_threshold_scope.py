"""Issue #732: a stream edit rebuilds only the threshold ledgers that stream can change."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.test import TestCase

from accounts.models import User
from athletes.models import ExcludedThresholdCandidate, ThresholdHistory

from ..activity_post_processing import recompute_after_stream_edit
from ..models import Activity, Record

START = datetime(2026, 1, 1, 7, tzinfo=UTC)


class StreamEditThresholdScopeTests(TestCase):
    def _activity(self, *, power=250, decay=True, lthr=165, sport="run", critical_run_power=250):
        self.athlete = User.objects.create_user(
            email="stream-scope@example.cc",
            password="x",
            name="Scope",
            threshold_decay_enabled=decay,
            lthr=lthr,
            critical_run_power=critical_run_power,
        )
        activity = Activity.objects.create(
            athlete=self.athlete, sport=sport, name="Session", start_date=START, moving_time=60
        )
        Record.objects.bulk_create(
            Record(activity=activity, t=t, ts=START + timedelta(seconds=t), power=power, heartrate=150)
            for t in range(60)
        )
        return activity

    def _rebuilt(self, activity, field):
        with patch("activities.activity_post_processing.recompute_after_duplicate_change") as cascade:
            recompute_after_stream_edit(activity.id, field)
        return set(cascade.call_args.args[1])

    def test_a_heart_rate_edit_rebuilds_nothing_when_the_activity_has_power(self):
        self.assertEqual(self._rebuilt(self._activity(sport="bike"), "heartrate"), set())

    def test_a_heart_rate_edit_rebuilds_the_sport_when_heart_rate_feeds_the_decay_load(self):
        self.assertEqual(
            self._rebuilt(self._activity(power=None), "heartrate"), {"critical_run_power", "threshold_pace"}
        )

    def test_a_heart_rate_edit_on_a_run_with_power_rebuilds_nothing_when_there_is_critical_run_power(self):
        activity = self._activity()
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="critical_run_power",
            value_numeric=250,
            effective_from=START.date(),
            current_from=START.date(),
        )
        self.assertEqual(self._rebuilt(activity, "heartrate"), set())

    def test_a_heart_rate_edit_on_a_run_with_power_rebuilds_pace_when_there_is_no_critical_run_power(self):
        # Pace load is run power against critical run power: with none, it counts heart rate.
        activity = self._activity(critical_run_power=None)
        self.assertEqual(self._rebuilt(activity, "heartrate"), {"threshold_pace"})

    def test_an_excluded_activity_counts_through_its_heart_rate(self):
        activity = self._activity(sport="bike")
        ExcludedThresholdCandidate.objects.create(athlete=self.athlete, activity=activity, field="ftp")
        self.assertEqual(self._rebuilt(activity, "heartrate"), {"ftp"})

    def test_a_heart_rate_edit_rebuilds_nothing_with_decay_off(self):
        self.assertEqual(self._rebuilt(self._activity(power=None, decay=False), "heartrate"), set())

    def test_a_heart_rate_edit_rebuilds_nothing_without_an_lthr(self):
        self.assertEqual(self._rebuilt(self._activity(power=None, lthr=None), "heartrate"), set())

    def test_a_power_edit_rebuilds_the_activitys_own_sport(self):
        self.assertEqual(self._rebuilt(self._activity(sport="bike"), "power"), {"ftp"})

    def test_a_cadence_edit_rebuilds_nothing(self):
        self.assertEqual(self._rebuilt(self._activity(), "cadence"), set())
