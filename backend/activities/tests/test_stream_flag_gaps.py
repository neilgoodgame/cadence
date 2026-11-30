"""Issue #636 (part 1): the gap-bridging and spike-absorption rules, as pure functions (conftest.py's
`unit` bucket). Found on a real wrist lock (Chicago 2025, act_inll0uvbuvljov): dropped HR samples
cut an 8-min lock into sub-minimum pieces, and its release step read as a separate spike.
Mirrors backend_java's StreamFlagGapsTest."""

from ..hr_model_detection import HrModel, detect_model_residuals
from ..stream_flag_service import FlagSegment, _absorb_adjacent_spikes, build_params

# b = c = 0: the prediction is the flat intercept, whatever the power.
_FLAT_MODEL = HrModel(a=130.0, b=0.0, c=0.0, tau_s=45, r2=0.0, rmse_bpm=1.0, n_samples=1000, fit_source="activity")


def _hr_with_block(block: range, missing: range = range(0)) -> dict[int, int]:
    return {t: (170 if t in block else 130) for t in range(0, 300) if t not in missing}


def _power() -> dict[int, int]:
    return dict.fromkeys(range(0, 300), 200)


def test_model_run_extends_across_an_hr_dropout_to_the_end_of_the_artefact():
    # 100-199 off-model, HR missing 180-188: the 11 s tail after the dropout is below the 30 s
    # minimum on its own but belongs to the same run.
    hr = _hr_with_block(range(100, 200), missing=range(180, 189))

    runs = detect_model_residuals(hr, _power(), _FLAT_MODEL)

    assert [(r.start_t, r.end_t) for r in runs] == [(100, 199)]


def test_model_max_gap_zero_keeps_runs_apart():
    hr = _hr_with_block(range(100, 200), missing=range(180, 189))

    runs = detect_model_residuals(hr, _power(), _FLAT_MODEL, max_gap_s=0)

    assert [(r.start_t, r.end_t) for r in runs] == [(100, 179)]


def test_short_off_model_bursts_bridged_into_a_long_enough_run():
    hr = _hr_with_block(range(100, 120)) | dict.fromkeys(range(125, 145), 170)

    assert [(r.start_t, r.end_t) for r in detect_model_residuals(hr, _power(), _FLAT_MODEL)] == [(100, 144)]
    assert detect_model_residuals(hr, _power(), _FLAT_MODEL, max_gap_s=4) == []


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
