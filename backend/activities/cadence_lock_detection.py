"""Issue #636 (part 1, replaces #540 phase 6's correlation detector): detects a wrist HR stream
locked onto step rate ("cadence lock" - the optical sensor loses the pulse and reports arm-swing
rhythm instead). Detection is by *level*, not correlation: the common real lock is a steady one
(flat HR sitting on flat cadence), which a correlation test can't see because neither series
varies. Mirrors backend_java's activities/calc/CadenceLockDetector - keep the two in sync.

Reference-free and pure: it only reports what it found. Confirmation against a second HR source
is applied by stream_flag_service, uniformly across the reference-free detectors."""

from dataclasses import dataclass

from .flag_runs import merge_close_runs, runs_from_seconds

# 5, not 3: on real wrist locks (Chicago 2025, act_inll0uvbuvljov) HR drifts 4-6 bpm off step
# rate for seconds at a time while still plainly locked, and 3 bpm split one 8-min lock into three.
DEFAULT_TOLERANCE_BPM = 5.0
DEFAULT_MIN_DURATION_S = 60
# Steps per minute = cadence x multiplier: x2 when cadence is stored per leg (Garmin's run
# cadence), x1 when a device already reports steps/min. Ordered so a tie keeps x2, the common case.
_MULTIPLIERS = (2, 1)
# Locked stretches separated by at most this many unlocked (or missing-HR) seconds are one lock - a
# one-off spike, a dropped sample or a single noisy second shouldn't split a 15-min lock.
DEFAULT_MAX_GAP_S = 10


@dataclass(frozen=True)
class LockRun:
    start_t: int
    end_t: int  # inclusive
    multiplier: int  # the step-rate multiplier HR was locked to (1 or 2)


def _locked_runs(
    hr: dict[int, int],
    cadence: dict[int, int],
    multiplier: int,
    tolerance_bpm: float,
    min_duration_s: int,
    max_gap_s: int,
) -> list[tuple[int, int]]:
    """Stretches where |hr - cadence*multiplier| <= tolerance_bpm, with gaps of up to max_gap_s
    out-of-tolerance or missing-HR seconds bridged, at least min_duration_s long. Bridging comes
    *before* the length test, so a lock broken into sub-minute pieces by a few dropped samples is
    still one lock. With max_gap_s=0 this is exactly the centred rolling form
    `(hr - steps).abs().rolling(min_duration_s, center=True).max() <= tolerance_bpm` expanded back
    to the seconds its passing windows cover."""
    within = [t for t in hr if t in cadence and abs(hr[t] - cadence[t] * multiplier) <= tolerance_bpm]
    bridged = merge_close_runs(runs_from_seconds(within), max_gap_s)
    return [(s, e) for s, e in bridged if e - s + 1 >= min_duration_s]


def detect_cadence_lock(
    hr: dict[int, int],
    cadence: dict[int, int],
    tolerance_bpm: float = DEFAULT_TOLERANCE_BPM,
    min_duration_s: int = DEFAULT_MIN_DURATION_S,
    max_gap_s: int = DEFAULT_MAX_GAP_S,
) -> list[LockRun]:
    """Flags runs where HR sits within tolerance_bpm of step rate for at least min_duration_s.
    Gaps of up to max_gap_s seconds are bridged (see _locked_runs). Tries each multiplier and keeps
    the one that explains more locked seconds."""
    best_multiplier, best_runs, best_seconds = _MULTIPLIERS[0], [], 0
    for multiplier in _MULTIPLIERS:
        runs = _locked_runs(hr, cadence, multiplier, tolerance_bpm, min_duration_s, max_gap_s)
        seconds = sum(e - s + 1 for s, e in runs)
        if seconds > best_seconds:
            best_multiplier, best_runs, best_seconds = multiplier, runs, seconds
    return [LockRun(s, e, best_multiplier) for s, e in best_runs]
