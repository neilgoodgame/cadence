from datetime import UTC, date, datetime

from django.test import SimpleTestCase, TestCase

from accounts.models import User
from activities.models import Activity
from athletes.models import ThresholdHistory

from ..processing import (
    _best_pace_seconds_per_km,
    _min,
    _sanitize_environment_samples,
    _select_running_power_source,
    _total_ascent,
    _total_descent,
    compute_calories,
    compute_duration_curve,
    compute_edwards_trimp,
    compute_normalized_power,
    compute_tss,
    training_effect_label,
)


class SelectRunningPowerSourceTests(SimpleTestCase):
    def _athlete(self, running_power_source="stryd"):
        return User(running_power_source=running_power_source)

    def test_stryd_preference_ignores_native_even_when_present(self):
        samples = [{"power": 400, "power_stryd": 250}]
        resolved, tag = _select_running_power_source(samples, "fit", self._athlete("stryd"))
        self.assertEqual(resolved[0]["power"], 250)
        self.assertEqual(tag, "stryd")

    def test_native_preference_ignores_stryd_even_when_present(self):
        samples = [{"power": 400, "power_stryd": 250}]
        resolved, tag = _select_running_power_source(samples, "fit", self._athlete("native"))
        self.assertEqual(resolved[0]["power"], 400)
        self.assertEqual(tag, "native")

    def test_stryd_preference_with_only_native_data_yields_no_power_at_all(self):
        # The exact real-world case this feature exists for: a Garmin-native-only run under
        # the default "stryd" preference must not fall back to the native reading.
        samples = [{"power": 364, "power_stryd": None}]
        resolved, tag = _select_running_power_source(samples, "fit", self._athlete("stryd"))
        self.assertIsNone(resolved[0]["power"])
        self.assertEqual(tag, "stryd")

    def test_non_fit_source_is_passed_through_untagged(self):
        # TCX/GPX have a single power field with no native-vs-Stryd ambiguity to resolve.
        samples = [{"power": 250}]
        resolved, tag = _select_running_power_source(samples, "tcx", self._athlete("stryd"))
        self.assertEqual(resolved[0]["power"], 250)
        self.assertEqual(tag, "")


class ComputeNormalizedPowerTests(SimpleTestCase):
    def test_constant_power_equals_average(self):
        result = compute_normalized_power([200] * 100)
        assert result is not None
        self.assertAlmostEqual(result, 200, places=3)

    def test_short_series_falls_back_to_plain_mean(self):
        self.assertEqual(compute_normalized_power([100, 200, 300]), 200)

    def test_empty_series_returns_none(self):
        self.assertIsNone(compute_normalized_power([]))


class SanitizeEnvironmentSamplesTests(SimpleTestCase):
    def test_drops_humidity_readings_that_are_exactly_zero(self):
        _, humidity = _sanitize_environment_samples([5.0, 0.0, 6.0], [55, 0, 60])
        self.assertEqual(humidity, [55, None, 60])

    def test_drops_the_air_temp_sample_alongside_a_zero_humidity_reading(self):
        # 0C alone is a plausible cold-weather reading - only suspicious paired with the
        # impossible 0% humidity from the same failed sensor read.
        air_temp, _ = _sanitize_environment_samples([5.0, 0.0, 6.0], [55, 0, 60])
        self.assertEqual(air_temp, [5.0, None, 6.0])

    def test_keeps_a_genuinely_cold_air_temp_when_humidity_is_real(self):
        air_temp, _ = _sanitize_environment_samples([0.0], [45])
        self.assertEqual(air_temp, [0.0])

    def test_leaves_none_humidity_samples_alone(self):
        _, humidity = _sanitize_environment_samples([None, 6.0], [None, 60])
        self.assertEqual(humidity, [None, 60])


class ComputeDurationCurveTests(SimpleTestCase):
    def test_picks_best_window_average(self):
        series = [100] * 10 + [300] * 5 + [100] * 10
        points = compute_duration_curve(series, [5])
        self.assertEqual(points["5"], 300.0)

    def test_omits_windows_longer_than_series(self):
        points = compute_duration_curve([100] * 10, [5, 20])
        self.assertIn("5", points)
        self.assertNotIn("20", points)

    def test_extends_to_full_series_when_longer_than_the_standard_windows(self):
        # An activity over an hour: the curve should add one more point at the full
        # length, valued as the whole-activity average - exactly what the API's
        # extends_to field on the resulting DurationCurve documents happening.
        series = [200] * 3600 + [100] * 1800  # 1h at 200, then 30 more min at 100
        points = compute_duration_curve(series, [5, 60, 3600])
        self.assertIn("5400", points)
        self.assertAlmostEqual(points["5400"], (200 * 3600 + 100 * 1800) / 5400, places=1)

    def test_does_not_extend_when_series_is_no_longer_than_the_standard_windows(self):
        points = compute_duration_curve([100] * 3600, [5, 60, 3600])
        self.assertEqual(set(points), {"5", "60", "3600"})


class BestPaceSecondsPerKmTests(SimpleTestCase):
    def test_constant_pace_returns_that_pace(self):
        # 1 km every 300 seconds, 10 km total -> 300 sec/km throughout.
        series = [i / 300 for i in range(3001)]
        t = list(range(len(series)))
        self.assertAlmostEqual(_best_pace_seconds_per_km(t, series, 1.0), 300.0, places=1)

    def test_finds_the_genuinely_fastest_window_not_the_first_one(self):
        # Hand-traced in the plan: 0, 0.5, 1.5, 2.5, 3.0 km at t=0..4. The fastest 1km
        # split is the single second from t=1 to t=2 (exactly 1.0 km in 1 second),
        # not the first qualifying window found (t=0 to t=2, 1.5km in 2 seconds).
        series = [0, 0.5, 1.5, 2.5, 3.0]
        t = list(range(len(series)))
        self.assertAlmostEqual(_best_pace_seconds_per_km(t, series, 1.0), 1.0, places=3)

    def test_returns_none_when_target_distance_is_never_reached(self):
        series = [i / 300 for i in range(601)]  # 2 km total
        t = list(range(len(series)))
        self.assertIsNone(_best_pace_seconds_per_km(t, series, 5.0))

    def test_forward_fills_gaps_instead_of_treating_them_as_a_reset(self):
        # A None sample (brief GPS dropout) should read as "distance unchanged," not zero -
        # same convention _total_distance_km already relies on. The full 2.0 km span
        # (index 0 to 4) takes 4 seconds, so the pace is 4 / 2.0 = 2.0 sec/km.
        series = [0, 0.5, None, None, 2.0]
        t = list(range(len(series)))
        self.assertAlmostEqual(_best_pace_seconds_per_km(t, series, 2.0), 2.0, places=3)

    def test_uses_real_elapsed_time_not_sample_index_for_sparse_recording(self):
        # Some devices ("smart"/adaptive recording) log a sample every few seconds
        # instead of every second. 2 km covered over samples at t=0, 60, 120 (real
        # elapsed time 120s) must come out as 60 sec/km - not 2 sec/km, which is what
        # you'd get from mistaking the 2-sample gap (index 0 to index 2) for 2 seconds.
        t = [0, 60, 120]
        series = [0, 1.0, 2.0]
        self.assertAlmostEqual(_best_pace_seconds_per_km(t, series, 2.0), 60.0, places=3)


class ComputeTssTests(TestCase):
    def test_power_based_tss_one_hour_at_ftp_equals_100(self):
        # compute_tss reads the ThresholdHistory value effective as of the activity's own date
        # (via reference_for), not the athlete's live profile - athlete.ftp is set too, but only
        # to confirm it's NOT what gets read.
        athlete = User.objects.create_user(email="ftp@example.cc", password="x", name="FTP Athlete", ftp=999)
        activity = Activity.objects.create(
            athlete=athlete, sport="bike", moving_time=3600, start_date=datetime(2026, 1, 1, 7, 0, tzinfo=UTC)
        )
        ThresholdHistory.objects.create(
            athlete=athlete,
            field="ftp",
            value_numeric=200,
            source_activity=activity,
            effective_from=date(2025, 12, 1),
            current_from=date(2025, 12, 1),
        )
        tss = compute_tss(activity, athlete, norm_power=200, heartrate_series=[])
        self.assertEqual(tss, 100)

    def test_hr_based_fallback_uses_zone_midpoint(self):
        athlete = User.objects.create_user(email="lthr@example.cc", password="x", name="LTHR Athlete", lthr=160)
        activity = Activity.objects.create(
            athlete=athlete, sport="bike", moving_time=3600, start_date=datetime(2026, 1, 1, 7, 0, tzinfo=UTC)
        )
        tss = compute_tss(activity, athlete, norm_power=None, heartrate_series=[160] * 3600)
        # All samples sit at exactly 100% of LTHR -> Z4 Threshold (91-105%),
        # whose midpoint is 98% -> a full hour there is 98 hrTSS exactly.
        self.assertEqual(tss, 98)

    def test_run_falls_back_to_hr_when_power_source_no_longer_matches_preference(self):
        # The athlete has since switched away from trusting this run's power source (e.g.
        # they now exclude native/Garmin power) - compute_tss must not score it against a
        # power-based threshold even though norm_power/threshold_power are both present.
        athlete = User.objects.create_user(
            email="power-source-mismatch@example.cc",
            password="x",
            name="Athlete",
            critical_run_power=999,
            lthr=160,
            running_power_source="stryd",
        )
        activity = Activity.objects.create(
            athlete=athlete,
            sport="run",
            moving_time=3600,
            power_source="native",
            start_date=datetime(2026, 1, 1, 7, 0, tzinfo=UTC),
        )
        ThresholdHistory.objects.create(
            athlete=athlete,
            field="critical_run_power",
            value_numeric=999,
            effective_from=activity.start_date.date(),
            current_from=activity.start_date.date(),
        )
        hr_series = [160] * 3600
        # 300/999 would give a very different (power-based) TSS if the gate didn't fire -
        # comparing against the explicit norm_power=None call (same hr_series) proves the
        # mismatched power was actually ignored, not just coincidentally similar.
        gated_tss = compute_tss(activity, athlete, norm_power=300, heartrate_series=hr_series)
        explicit_hr_tss = compute_tss(activity, athlete, norm_power=None, heartrate_series=hr_series)
        self.assertEqual(gated_tss, explicit_hr_tss)


class MinTests(SimpleTestCase):
    def test_ignores_nones(self):
        self.assertEqual(_min([None, 5, 2, None, 8]), 2)

    def test_empty_or_all_none_returns_none(self):
        self.assertIsNone(_min([]))
        self.assertIsNone(_min([None, None]))


class TotalAscentDescentTests(SimpleTestCase):
    def test_sensor_noise_on_flat_ground_does_not_accumulate(self):
        # +/-1m back-and-forth noise around a flat baseline for several minutes - there's no
        # real net elevation change here. Unsmoothed, this used to sum every single positive
        # micro-fluctuation (see _smoothed_altitudes' docstring for the real-world case this
        # was found from: a 515m-vs-actual-~400m Leeds Marathon ascent).
        noise_cycle = [0, 1, 0, -1]
        altitudes = [100 + noise_cycle[i % len(noise_cycle)] for i in range(200)]
        samples = [{"altitude": a} for a in altitudes]
        self.assertLess(_total_ascent(samples), 10)
        self.assertLess(_total_descent(samples), 10)

    def test_sustained_climb_survives_smoothing(self):
        # A genuine, sustained 99.5m climb over 200 samples must still register close to the
        # true gain - smoothing should filter noise, not real elevation change.
        altitudes = [100 + i * 0.5 for i in range(200)]
        samples = [{"altitude": a} for a in altitudes]
        self.assertGreater(_total_ascent(samples), 80)

    def test_fewer_than_two_altitude_samples_returns_none(self):
        self.assertIsNone(_total_ascent([{"altitude": 100}]))
        self.assertIsNone(_total_descent([{"altitude": 100}]))
        self.assertIsNone(_total_descent([{"altitude": None}, {"altitude": None}]))


class ComputeCaloriesTests(SimpleTestCase):
    def test_power_based_estimate(self):
        # 200W for 3600s -> 720 kJ of work -> /0.24 efficiency -> 3000 kJ metabolic
        # energy -> /4.184 kJ-per-kcal -> ~717 kcal.
        self.assertEqual(compute_calories([200] * 3600, 3600), 717)

    def test_no_power_data_returns_none(self):
        self.assertIsNone(compute_calories([None, None], 3600))


class ComputeEdwardsTrimpTests(TestCase):
    def test_one_hour_at_threshold_zone_weights_by_zone_number(self):
        athlete = User.objects.create_user(email="trimp@example.cc", password="x", name="Trimp Athlete", lthr=160)
        # All samples at 100% of LTHR -> Z4 Threshold (zone 4) -> 60 min * 4 = 240.
        trimp = compute_edwards_trimp(athlete, [160] * 3600)
        self.assertEqual(trimp, 240.0)

    def test_no_lthr_returns_none(self):
        athlete = User.objects.create_user(email="notrimp@example.cc", password="x", name="No Threshold Athlete")
        self.assertIsNone(compute_edwards_trimp(athlete, [140] * 600))


class TrainingEffectLabelTests(SimpleTestCase):
    def test_none_returns_empty_string(self):
        self.assertEqual(training_effect_label(None), "")

    def test_boundaries_map_to_garmins_documented_scale(self):
        cases = [
            (0.0, "No Benefit"),
            (0.9, "No Benefit"),
            (1.0, "Minor Benefit"),
            (1.9, "Minor Benefit"),
            (2.0, "Maintaining"),
            (2.9, "Maintaining"),
            (3.0, "Improving"),
            (3.9, "Improving"),
            (4.0, "Highly Improving"),
            (4.9, "Highly Improving"),
            (5.0, "Overreaching"),
        ]
        for value, label in cases:
            self.assertEqual(training_effect_label(value), label, f"value={value}")
