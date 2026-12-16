"""Issue #699 review: unit locks for _record_lookup_window's exact bounds and no-window
branches (mirrors backend_java's RecordLookupWindowTest). The integration tests only see that
*a* ts range reaches SQL; a window that quietly grew to cover everything would keep the pruned
shape while pruning nothing. No database needed - the activity is never saved."""

from datetime import UTC, datetime, timedelta

from ..models import Activity
from ..stream_patch_service import _MAX_PLAUSIBLE_DURATION_SECONDS, _record_lookup_window

START = datetime(2026, 6, 6, 16, 8, 33, tzinfo=UTC)


def _activity(moving_time, elapsed_seconds, start=START):
    # Unsaved model instance: the window builder only reads the three timing fields.
    return Activity(start_date=start, moving_time=moving_time, elapsed_seconds=elapsed_seconds)


class TestRecordLookupWindow:
    def test_none_activity_and_missing_start_give_no_window(self):
        assert _record_lookup_window(None) is None
        a = _activity(3600, None)
        a.start_date = None
        assert _record_lookup_window(a) is None

    def test_untrustworthy_durations_give_no_window(self):
        # No duration at all, a corrupt negative one, and one longer than any real activity.
        assert _record_lookup_window(_activity(0, None)) is None
        assert _record_lookup_window(_activity(-5, None)) is None
        assert _record_lookup_window(_activity(_MAX_PLAUSIBLE_DURATION_SECONDS + 1, None)) is None
        assert _record_lookup_window(_activity(0, -1)) is None

    def test_window_reaches_one_hour_beyond_twice_the_wall_clock_duration(self):
        window = _record_lookup_window(_activity(20313, 20313))
        assert window is not None
        assert window[0] == START - timedelta(hours=1)
        assert window[1] == START + timedelta(seconds=2 * 20313, hours=1)

    def test_null_elapsed_falls_back_to_moving_time(self):
        with_elapsed = _record_lookup_window(_activity(1800, 3600))
        null_elapsed = _record_lookup_window(_activity(1800, None))
        assert null_elapsed is not None
        assert null_elapsed[1] == START + timedelta(seconds=2 * 1800, hours=1)
        assert with_elapsed[1] > null_elapsed[1]

    def test_moderate_pause_drift_stays_inside_and_bigger_spreads_belong_to_fallback(self):
        window = _record_lookup_window(_activity(2000, None))
        # 1:30 wall spread over 2000 moving seconds stays inside 2 x 2000 s + 1 h; a 3 h spread
        # does not - the short-result fallback in _record_seconds_at covers that instead.
        assert window[1] > START + timedelta(minutes=90)
        assert window[1] < START + timedelta(hours=3)
