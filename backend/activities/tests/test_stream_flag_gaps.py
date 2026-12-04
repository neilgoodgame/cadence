"""Issue #636 (part 1): the gap-bridging and spike-absorption rules, as pure functions (conftest.py's
`unit` bucket). Found on a real wrist lock (Chicago 2025, act_inll0uvbuvljov): dropped HR samples
cut an 8-min lock into sub-minimum pieces, and its release step read as a separate spike.
Mirrors backend_java's StreamFlagGapsTest."""

import pytest
from rest_framework.exceptions import ValidationError

from ..hr_model_detection import HrModel, detect_model_residuals, fit_pooled, smooth_power
from ..stream_flag_service import FlagSegment, _absorb_adjacent_spikes, build_params

# b = c = 0: the prediction is the flat intercept, whatever the power.
_FLAT_MODEL = HrModel(a=130.0, b=0.0, c=0.0, tau_s=45, r2=0.0, rmse_bpm=1.0, n_samples=1000, fit_source="activity")


def _hr_with_block(block: range, missing: range = range(0)) -> dict[int, int]:
    return {t: (170 if t in block else 130) for t in range(0, 420) if t not in missing}


def _power() -> dict[int, int]:
    return dict.fromkeys(range(0, 420), 200)


def test_model_run_extends_across_an_hr_dropout_to_the_end_of_the_artefact():
    # 220-319 off-model, HR missing 300-308: the 11 s tail after the dropout is below the 30 s
    # minimum on its own but belongs to the same run.
    hr = _hr_with_block(range(220, 320), missing=range(300, 309))

    runs = detect_model_residuals(hr, _power(), _FLAT_MODEL)

    assert [(r.start_t, r.end_t) for r in runs] == [(220, 319)]


def test_model_max_gap_zero_keeps_runs_apart():
    hr = _hr_with_block(range(220, 320), missing=range(300, 309))

    runs = detect_model_residuals(hr, _power(), _FLAT_MODEL, max_gap_s=0)

    assert [(r.start_t, r.end_t) for r in runs] == [(220, 299)]


def test_short_off_model_bursts_bridged_into_a_long_enough_run():
    hr = _hr_with_block(range(220, 240)) | dict.fromkeys(range(245, 265), 170)

    assert [(r.start_t, r.end_t) for r in detect_model_residuals(hr, _power(), _FLAT_MODEL)] == [(220, 264)]
    assert detect_model_residuals(hr, _power(), _FLAT_MODEL, max_gap_s=4) == []


def test_model_ignores_the_hr_onset_window():
    hr = {t: (90 if t < 100 else 130) for t in range(0, 420)}

    assert detect_model_residuals(hr, _power(), _FLAT_MODEL) == []


def test_hr_onset_window_is_counted_from_activity_start_not_the_first_hr_sample():
    hr = {t: (170 if t < 260 else 130) for t in range(200, 420)}  # HR picked up late

    assert [(r.start_t, r.end_t) for r in detect_model_residuals(hr, _power(), _FLAT_MODEL)] == [(200, 259)]


def test_unconfirmed_spike_widening_a_confirmed_segment_unconfirms_it():
    confirmed = FlagSegment(10, 50, True, ("cadence_lock",), 2)

    widened, _ = _absorb_adjacent_spikes([confirmed], [_spike(52, 53)], 10)
    inside, _ = _absorb_adjacent_spikes([confirmed], [_spike(20, 21)], 10)

    assert widened[0].reference_confirmed is False
    assert inside == [confirmed]


def test_pooled_intercept_ignores_a_long_bad_stretch():
    recent_power = {t: 150 + (t // 60) % 5 * 30 for t in range(0, 900)}
    smoothed = smooth_power(recent_power, 45)
    recent_hr = {t: round(100 + 0.2 * smoothed[t]) for t in recent_power}
    # 40% of the target reads 50 bpm low.
    target_hr = {t: recent_hr[t] - (50 if t >= 540 else 0) for t in recent_hr}

    model = fit_pooled([(recent_hr, recent_power)], target_hr, recent_power, set())

    assert model.a == pytest.approx(100, abs=2)


def test_nan_threshold_is_rejected():
    with pytest.raises(ValidationError):
        build_params({"tolerance_bpm": "NaN"})


def _lock(start: int, end: int) -> FlagSegment:
    return FlagSegment(start, end, False, ("cadence_lock",), 2)


def _spike(start: int, end: int) -> FlagSegment:
    return FlagSegment(start, end, False, ("spike",))


def test_spike_next_to_a_lock_widens_the_lock():
    long, spikes = _absorb_adjacent_spikes([_lock(37, 487)], [_spike(499, 502)], 12)

    assert long == [_lock(37, 502)]
    assert spikes == []


def test_spike_inside_a_lock_is_absorbed_without_adding_a_kind():
    long, spikes = _absorb_adjacent_spikes([_lock(100, 400)], [_spike(200, 200)], 10)

    assert long == [_lock(100, 400)]
    assert spikes == []


def test_spike_beyond_the_adjacency_window_stays_separate():
    long, spikes = _absorb_adjacent_spikes([_lock(37, 487)], [_spike(0, 1)], 10)

    assert long == [_lock(37, 487)]
    assert spikes == [_spike(0, 1)]


def test_adjacency_zero_absorbs_only_touching_or_overlapping_spikes():
    long, spikes = _absorb_adjacent_spikes([_lock(10, 20)], [_spike(21, 22), _spike(24, 25)], 0)

    assert long == [_lock(10, 22)]
    assert spikes == [_spike(24, 25)]


def test_spike_joins_the_nearer_of_two_segments():
    hr_model = FlagSegment(60, 80, False, ("hr_model",))
    long, _ = _absorb_adjacent_spikes([_lock(10, 50), hr_model], [_spike(55, 56)], 10)

    assert long == [_lock(10, 50), FlagSegment(55, 80, False, ("hr_model",))]


def test_new_params_default_and_validate():
    params = build_params({})
    assert (params.tolerance_bpm, params.lock_max_gap_s, params.model_max_gap_s, params.spike_adjacent_s) == (
        5.0,
        10,
        10,
        10,
    )
    assert build_params({"lock_max_gap_s": "0", "spike_adjacent_s": "30"}).spike_adjacent_s == 30
