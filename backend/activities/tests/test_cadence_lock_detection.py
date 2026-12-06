"""Issue #636 (part 1): activities.cadence_lock_detection (level lock) is pure computation, so these
are plain functions - conftest.py's auto-tagging puts them in the `unit` bucket. The realistic
scenarios live in the shared fixtures (test_stream_flag_fixtures.py); these cover the edges.
Mirrors backend_java's CadenceLockDetectorTest."""

from ..cadence_lock_detection import LockRun, detect_cadence_lock


def _constant(start: int, end: int, value: int) -> dict[int, int]:
    return dict.fromkeys(range(start, end), value)


def test_hr_exactly_at_twice_cadence_for_a_minute_is_a_lock():
    runs = detect_cadence_lock(_constant(0, 60, 160), _constant(0, 60, 80))

    assert runs == [LockRun(start_t=0, end_t=59, multiplier=2)]


def test_tolerance_is_inclusive():
    hr = _constant(0, 60, 163)  # 3 bpm above 2 x 80

    assert detect_cadence_lock(hr, _constant(0, 60, 80), tolerance_bpm=3) == [LockRun(0, 59, 2)]
    assert detect_cadence_lock(hr, _constant(0, 60, 80), tolerance_bpm=2.5) == []


def test_min_duration_is_configurable():
    hr, cadence = _constant(0, 30, 160), _constant(0, 30, 80)

    assert detect_cadence_lock(hr, cadence) == []
    assert detect_cadence_lock(hr, cadence, min_duration_s=30) == [LockRun(0, 29, 2)]


def test_a_short_hr_gap_is_bridged_before_the_length_test():
    # 40 s + 9 s missing + 40 s: neither piece is a minute alone, bridged they are one lock.
    hr = _constant(0, 40, 160) | _constant(49, 89, 160)
    cadence = _constant(0, 89, 80)

    assert detect_cadence_lock(hr, cadence) == [LockRun(0, 88, 2)]
    assert detect_cadence_lock(hr, cadence, max_gap_s=8) == []


def test_max_gap_zero_is_the_strict_rolling_rule():
    hr = _constant(0, 40, 160) | _constant(41, 90, 160)

    assert detect_cadence_lock(hr, _constant(0, 90, 80), max_gap_s=0) == []


def test_runs_close_together_merge_into_one_lock():
    hr = _constant(0, 200, 160)
    for t in range(100, 105):
        hr[t] = 120  # 5 s off-lock: shorter than the merge gap
    runs = detect_cadence_lock(hr, _constant(0, 200, 80))

    assert runs == [LockRun(0, 199, 2)]


def test_the_multiplier_explaining_more_seconds_wins():
    cadence = _constant(0, 300, 80)
    hr = _constant(0, 100, 80) | _constant(100, 300, 160)  # 100 s at x1, 200 s at x2

    assert detect_cadence_lock(hr, cadence) == [LockRun(100, 299, 2)]


def test_no_cadence_means_no_lock():
    assert detect_cadence_lock(_constant(0, 120, 160), {}) == []
