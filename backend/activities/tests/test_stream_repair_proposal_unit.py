"""Issue #636 (part 2): stream_repair_proposal.propose as a pure function (conftest.py's `unit`
bucket). Mirrors backend_java's StreamRepairProposalTest."""

import pytest
from rest_framework.exceptions import ValidationError

from ..hr_model_detection import HrModel
from ..stream_repair_proposal import propose

# HR = 60 + 0.4 x P~ with a 1 s smoothing constant, so P~ is power lagged by about a second.
_MODEL = HrModel(a=60.0, b=0.4, c=0.0, tau_s=1, r2=0.9, rmse_bpm=2.0, n_samples=1000, fit_source="activity")


def _run(series, segments, power=None, model=None, method="auto", max_s=30, low=40, high=210):
    return propose(series, power, segments, model, method, max_s, low, high)


def test_interpolation_is_a_straight_line_between_the_anchors():
    series = dict.fromkeys(range(0, 100), 100) | dict.fromkeys(range(200, 300), 200)

    [segment] = _run(series, [(100, 199)], method="interpolate")

    assert (segment.anchor_left, segment.anchor_right) == (100, 200)
    assert segment.proposed == [round(100 + 100 * (i + 1) / 101) for i in range(100)]
    assert segment.original == [None] * 100
    assert segment.method_used == "interpolate" and segment.fallback is None


def test_a_stretch_at_the_start_is_held_flat_at_the_median_of_the_first_trusted_seconds():
    series = {t: 150 + (t % 3) for t in range(5, 60)}

    [segment] = _run(series, [(0, 4)], method="interpolate")

    assert segment.anchor_left is None
    assert segment.proposed == [151] * 5  # median of 151, 152, 150, ... over the first 10 seconds after


def test_a_stretch_at_the_end_is_held_flat_at_the_median_of_the_last_trusted_seconds():
    series = dict.fromkeys(range(0, 55), 130)

    [segment] = _run(series, [(55, 60)], method="interpolate")

    assert segment.anchor_right is None
    assert segment.proposed == [130] * 6


def test_no_trusted_values_on_either_side_is_rejected():
    with pytest.raises(ValidationError):
        _run(dict.fromkeys(range(10, 20), 150), [(10, 19)])


def test_anchors_skip_seconds_inside_other_flagged_stretches():
    series = dict.fromkeys(range(0, 40), 100) | dict.fromkeys(range(40, 60), 999) | dict.fromkeys(range(60, 120), 100)

    first, second = _run(series, [(40, 49), (50, 59)], method="interpolate")

    assert second.anchor_left == 100  # not the first stretch's 999
    assert first.proposed == [100] * 10


def test_model_fill_is_continuous_with_the_data_at_both_ends():
    power = {t: 100 + t for t in range(0, 400)}
    # Real HR sits 10 bpm above the model everywhere except the flagged stretch.
    series = {t: round(60 + 0.4 * (100 + t - 1) + 10) for t in range(0, 400) if not 150 <= t <= 249}

    [segment] = _run(series, [(150, 249)], power=power, model=_MODEL, method="model")

    assert segment.method_used == "model"
    assert abs(segment.proposed[0] - segment.anchor_left) <= 1
    assert abs(segment.proposed[-1] - segment.anchor_right) <= 1


def test_a_start_of_stream_model_fill_is_matched_on_the_right_only():
    power = {t: 100 + t for t in range(0, 200)}
    series = {t: round(60 + 0.4 * (100 + t - 1) + 5) for t in range(10, 200)}

    [segment] = _run(series, [(0, 9)], power=power, model=_MODEL, method="model")

    assert segment.anchor_left is None
    assert abs(segment.proposed[-1] - series[10]) <= 2


def test_values_are_clamped_to_the_plausible_band():
    power = (
        dict.fromkeys(range(0, 100), 100) | dict.fromkeys(range(100, 160), 300) | dict.fromkeys(range(160, 300), 100)
    )
    model = HrModel(0.0, 1.0, 0.0, 1, 0.9, 2.0, 1000, "activity")
    series = {t: 100 for t in range(0, 300) if not 100 <= t < 160}

    [segment] = _run(series, [(100, 159)], power=power, model=model, method="model", high=190)

    assert max(segment.proposed) == 190


def test_auto_without_power_falls_back_to_interpolation_but_an_explicit_model_is_rejected():
    series = {t: 120 for t in range(0, 200) if not 80 <= t < 120}

    [segment] = _run(series, [(80, 119)])

    assert (segment.method_used, segment.fallback) == ("interpolate", "no_power")
    with pytest.raises(ValidationError):
        _run(series, [(80, 119)], method="model")


def test_auto_with_power_but_no_trustworthy_fit_reports_no_model():
    series = {t: 120 for t in range(0, 200) if not 80 <= t < 120}

    [segment] = _run(series, [(80, 119)], power=dict.fromkeys(range(200), 200), model=None)

    assert (segment.method_used, segment.fallback) == ("interpolate", "no_model")


def test_auto_switches_to_the_model_at_the_interpolation_limit():
    power = dict.fromkeys(range(0, 300), 200)
    series = {t: 140 for t in range(0, 300) if not 100 <= t < 130 and not 200 <= t < 229}

    thirty, twenty_nine = _run(series, [(100, 129), (200, 228)], power=power, model=_MODEL)

    assert (thirty.end_t - thirty.start_t + 1, thirty.method_used) == (30, "model")
    assert (twenty_nine.end_t - twenty_nine.start_t + 1, twenty_nine.method_used) == (29, "interpolate")


def test_stats_compare_proposed_with_the_original_values_that_existed():
    series = dict.fromkeys(range(0, 20), 100) | {10: 180, 11: 190}
    series |= dict.fromkeys(range(20, 40), 100)

    [segment] = _run(series, [(10, 11)], method="interpolate")

    assert segment.original == [180, 190]
    assert segment.proposed == [100, 100]
    assert (segment.mean_delta, segment.max_abs_delta) == (-85.0, 90)


def test_mcp_segments_parser_accepts_flagged_or_int_pairs_and_rejects_garbage():
    import pytest
    from rest_framework.exceptions import ValidationError

    from activities.mcp import _parse_segments

    assert _parse_segments("flagged") == "flagged"
    assert _parse_segments([[1, 5], (10, 12)]) == [(1, 5), (10, 12)]
    for bad in ("garbage", [[1]], [[1, 2, 3]], [["a", "b"]], [[1.5, 2]], [[True, 2]], 5, None):
        with pytest.raises(ValidationError):
            _parse_segments(bad)
