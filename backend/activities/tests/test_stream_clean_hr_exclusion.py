"""Issue #636 (part 3b): clean_stream's exclude_from_hr_metrics keeps repaired seconds out of every
HR-based stat while leaving the filled values on the stream, power stats alone, and undo giving it
all back. Mirrors backend_java's StreamCleanHrExclusionIntegrationTest."""

from datetime import UTC, datetime, timedelta
from unittest import mock

from django.test import TestCase
from rest_framework.exceptions import ValidationError

from accounts.models import User
from uploads.processing import _sliding_window_best_avg, compute_duration_curve

from .. import activity_source_service, stream_clean_service, stream_patch_service
from ..activity_post_processing import recompute_after_merge
from ..models import Activity, BestEffort, DurationCurve, Record, StreamPatch
from .helpers import _bearer_client, _make_activity


class SlidingWindowExclusionTests(TestCase):
    def test_a_window_touching_an_excluded_second_is_skipped_not_zero_filled(self):
        values = [150.0] * 10 + [100.0] * 10
        excluded = [False] * 5 + [True] + [False] * 14

        # Windows of 5 avoiding index 5: [0..4] (all 150) and [6..10], [7..11] ... the best is 150.
        assert _sliding_window_best_avg(values, 5, excluded) == 150.0
        # Windows of 8 that avoid index 5 must start at 6 or later: [6..13] = 4x150 + 4x100.
        assert _sliding_window_best_avg(values, 8, excluded) == 125.0
        # No window of 15 can avoid it.
        assert _sliding_window_best_avg(values, 15, excluded) is None

    def test_no_exclusion_behaves_as_before(self):
        values = [1.0, 5.0, 3.0, 5.0]
        assert _sliding_window_best_avg(values, 2) == _sliding_window_best_avg(values, 2, [False] * 4) == 4.0

    def test_the_whole_activity_point_is_the_mean_of_what_remains(self):
        series = [100] * 10 + [200] * 10
        curve = compute_duration_curve(series, [5], excluded=[False] * 10 + [True] * 5 + [False] * 5)

        assert curve["20"] == 133.3  # (10 x 100 + 5 x 200) / 15


class HrExclusionTests(TestCase):
    def setUp(self):
        self.start = datetime(2026, 6, 1, 18, 0, 0, tzinfo=UTC)

    def _activity(self, email):
        athlete = User.objects.create_user(email=email, password="x", name="Athlete")
        activity = _make_activity(athlete, sport="run", start_date=self.start, moving_time=300)

        def hr(t):
            if 100 <= t < 110:
                return 200  # the glitch
            return 150 if 60 <= t < 160 else 100

        Record.objects.bulk_create(
            Record(
                activity=activity,
                t=t,
                ts=self.start + timedelta(seconds=t),
                heartrate=hr(t),
                power=200 + (t % 7),
            )
            for t in range(300)
        )
        return activity

    def _clean(self, activity, **kwargs):
        return stream_clean_service.clean_stream(activity.id, "heartrate", [(100, 109)], method="interpolate", **kwargs)

    def _excluded_ts(self, activity):
        return list(activity.records.filter(hr_excluded=True).order_by("t").values_list("t", flat=True))

    def _hr_curve_60(self, activity):
        return DurationCurve.objects.get(activity=activity, metric="heartrate").points["60"]

    def test_an_excluded_repair_keeps_the_values_but_flags_the_seconds(self):
        activity = self._activity("hrx-flag@example.cc")

        result = self._clean(activity, exclude_from_hr_metrics=True)

        assert result.exclude_from_hr_metrics is True
        assert self._excluded_ts(activity) == list(range(100, 110))
        assert set(activity.records.filter(t__gte=100, t__lt=110).values_list("heartrate", flat=True)) == {150}
        assert StreamPatch.objects.get(pk=result.patch_id).exclude_from_hr_metrics is True

    def test_hr_stats_skip_the_excluded_seconds_but_power_stats_do_not(self):
        counted = self._activity("hrx-counted@example.cc")
        skipped = self._activity("hrx-skipped@example.cc")
        self._clean(counted)
        self._clean(skipped, exclude_from_hr_metrics=True)
        counted.refresh_from_db()
        skipped.refresh_from_db()

        # Filled to 150, a 60 s window of 150 exists across the block. Excluded, every window touching
        # it is skipped, and the best clean one is 10x100 + 50x150 = 141.7.
        assert self._hr_curve_60(counted) == 150.0
        assert self._hr_curve_60(skipped) == 141.7
        kept = [h for t, h in skipped.records.order_by("t").values_list("t", "heartrate") if not 100 <= t < 110]
        assert skipped.avg_hr == round(sum(kept) / len(kept))
        assert (skipped.avg_power, skipped.max_power, skipped.norm_power) == (
            counted.avg_power,
            counted.max_power,
            counted.norm_power,
        )

    def test_undo_gives_the_seconds_and_the_original_stats_back(self):
        activity = self._activity("hrx-undo@example.cc")
        before = list(activity.records.order_by("t").values_list("heartrate", flat=True))
        recompute_after_merge(activity.id)  # the helper's stored stats are placeholders; start from real ones
        original = Activity.objects.get(pk=activity.id)
        original_curve = self._hr_curve_60(activity)
        result = self._clean(activity, exclude_from_hr_metrics=True)

        stream_patch_service.unpatch_stream(activity.id, result.patch_id)

        assert self._excluded_ts(activity) == []
        assert list(activity.records.order_by("t").values_list("heartrate", flat=True)) == before
        restored = Activity.objects.get(pk=activity.id)
        assert (restored.avg_hr, restored.max_hr) == (original.avg_hr, original.max_hr)
        assert self._hr_curve_60(activity) == original_curve

    def test_preview_flags_nothing(self):
        activity = self._activity("hrx-preview@example.cc")

        result = self._clean(activity, exclude_from_hr_metrics=True, preview=True)

        assert result.patch_id is None
        assert self._excluded_ts(activity) == []

    def test_only_a_heartrate_repair_can_be_excluded(self):
        activity = self._activity("hrx-power@example.cc")

        with self.assertRaises(ValidationError):
            stream_clean_service.clean_stream(activity.id, "power", [(100, 109)], exclude_from_hr_metrics=True)

    def test_swapping_the_primary_heart_rate_source_gives_the_seconds_back(self):
        activity = self._activity("hrx-swap@example.cc")
        other = _make_activity(activity.athlete, sport="run", start_date=self.start, moving_time=300)
        Record.objects.bulk_create(
            Record(activity=other, t=t, ts=self.start + timedelta(seconds=t), heartrate=140) for t in range(300)
        )
        attach = activity_source_service.attach_stream(
            activity.id, other.id, "heartrate", offset_seconds=0, preview=False, source_kind="strap"
        )
        self._clean(activity, exclude_from_hr_metrics=True)
        assert len(self._excluded_ts(activity)) == 10

        activity_source_service.set_primary_source(activity.id, "heartrate", attach.source_id)

        assert self._excluded_ts(activity) == []
        assert StreamPatch.objects.get(activity_id=activity.id).undone_at is not None

    def test_the_flag_shows_in_the_listing_and_on_the_rest_response(self):
        activity = self._activity("hrx-rest@example.cc")
        client = _bearer_client(activity.athlete)

        applied = client.post(
            f"/v1/activities/{activity.id}/streams/clean",
            {"field": "heartrate", "segments": [[100, 109]], "method": "interpolate", "exclude_from_hr_metrics": True},
            format="json",
        )
        listed = client.get(f"/v1/activities/{activity.id}/streams/patches")

        assert applied.status_code == 200 and applied.json()["exclude_from_hr_metrics"] is True
        assert listed.json()["data"][0]["exclude_from_hr_metrics"] is True

    def test_the_single_activity_recompute_tss_endpoint_skips_excluded_seconds(self):
        activity = self._activity("hrx-tss@example.cc")
        self._clean(activity, exclude_from_hr_metrics=True)

        with mock.patch("activities.views.rate_activity", return_value=False) as rate:
            response = _bearer_client(activity.athlete).post(f"/v1/activities/{activity.id}/recompute-tss")

        assert response.status_code == 200
        hr_series = rate.call_args.args[3]
        assert hr_series[100:110] == [None] * 10
        assert hr_series[99] == 150 and hr_series[110] == 150

    def test_a_recompute_with_no_usable_hr_drops_the_stale_curve_and_efforts(self):
        activity = self._activity("hrx-stale@example.cc")
        recompute_after_merge(activity.id)
        assert DurationCurve.objects.filter(activity=activity, metric="heartrate").exists()
        assert BestEffort.objects.filter(activity=activity, unit="bpm").exists()

        activity.records.update(hr_excluded=True)
        recompute_after_merge(activity.id)

        assert not DurationCurve.objects.filter(activity=activity, metric="heartrate").exists()
        assert not BestEffort.objects.filter(activity=activity, unit="bpm").exists()
