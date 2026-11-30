"""Issue #636 (part 1): reference-free short-spike detection for heartrate and power - one-off
glitches such as a single 178 bpm second in a 155 bpm run, a 200+ bpm freeze, or 1200 W for 4 s.

Two complementary checks, unioned:
- Hampel filter: flag a second whose value is more than n_sigma robust standard deviations
  (1.4826 x MAD) from the median of a centred window_s window. Near the stream edges the window
  is truncated rather than skipped, so a spike at t=0 is still caught.
- Rate limit (heartrate only): a jump faster than max_rate_bpm_per_s that jumps back within
  _MAX_SPIKE_RUN_S seconds is a spike. A stream that *starts* inside a spike (no "before" sample)
  is handled by its first jump back. An upward jump just after a hard power step is the start of
  an effort, not a glitch, and is ignored.

Power additionally needs a level gate - Hampel alone would flag every legitimate sprint: a power
spike must also exceed 3x its 60 s rolling median and, when a threshold is known, 1.75 x FTP.

Runs longer than _MAX_RUN_S (30 s heartrate, 5 s power) are left to cadence_lock_detection/hr_model_detection. Pure
computation. Mirrors backend_java's activities/calc/SpikeDetector - keep the two in sync."""

import bisect
from dataclasses import dataclass
from statistics import median

from .flag_runs import runs_from_seconds

DEFAULT_WINDOW_S = 21
DEFAULT_N_SIGMA = 3.0
DEFAULT_MAX_RATE_BPM_PER_S = 4.5
SUPPORTED_FIELDS = ("heartrate", "power")

_MAD_SCALE = 1.4826
# A flat stretch has MAD 0, which would make every 1 bpm wobble an outlier - floor the robust
# sigma per field.
_MIN_SIGMA = {"heartrate": 3.0, "power": 15.0}
# Longest run still called a spike. Power's is short because a real sprint can sit at several
# times FTP for 10 s or more, while meter glitches last a few seconds.
_MAX_SPIKE_RUN_S = 30
_MAX_RUN_S = {"heartrate": _MAX_SPIKE_RUN_S, "power": 5}
_MERGE_GAP_S = 2
# Start-of-effort grace for the HR rate limit: an upward jump within this long after a power
# step up is a real response to a hard effort.
_EFFORT_GRACE_S = 60
_POWER_STEP_RATIO = 1.3
_POWER_STEP_MIN_W = 30
_POWER_STEP_WINDOW_S = 10
_POWER_FTP_FACTOR = 1.75
_POWER_MEDIAN_FACTOR = 3.0
_POWER_MEDIAN_WINDOW_S = 60


@dataclass(frozen=True)
class SpikeRun:
    start_t: int
    end_t: int  # inclusive


def _window_values(series: dict[int, int], ts: list[int], t: int, half: int) -> list[int]:
    lo = bisect.bisect_left(ts, t - half)
    hi = bisect.bisect_right(ts, t + half)
    return [series[x] for x in ts[lo:hi]]


def _hampel(series: dict[int, int], ts: list[int], window_s: int, n_sigma: float, min_sigma: float) -> set[int]:
    half = window_s // 2
    flagged = set()
    for t in ts:
        window = _window_values(series, ts, t, half)
        m = median(window)
        sigma = max(_MAD_SCALE * median(abs(v - m) for v in window), min_sigma)
        if abs(series[t] - m) > n_sigma * sigma:
            flagged.add(t)
    return flagged


def _power_step_seconds(power: dict[int, int]) -> list[int]:
    """Seconds where the trailing 10 s mean power rose by >30% (and >30 W) over the 10 s before."""
    if not power:
        return []
    w = _POWER_STEP_WINDOW_S
    steps = []
    for t in range(min(power) + 2 * w - 1, max(power) + 1):
        recent = [power.get(x, 0) for x in range(t - w + 1, t + 1)]
        before = [power.get(x, 0) for x in range(t - 2 * w + 1, t - w + 1)]
        recent_mean, before_mean = sum(recent) / w, sum(before) / w
        if recent_mean > _POWER_STEP_RATIO * before_mean and recent_mean - before_mean > _POWER_STEP_MIN_W:
            steps.append(t)
    return steps


def _in_effort_grace(t: int, step_seconds: list[int]) -> bool:
    i = bisect.bisect_left(step_seconds, t - _EFFORT_GRACE_S)
    return i < len(step_seconds) and step_seconds[i] <= t


def _rate_spikes(series: dict[int, int], ts: list[int], max_rate: float, power: dict[int, int] | None) -> set[int]:
    """Jump away -> hold -> jump back within _MAX_SPIKE_RUN_S. open_t/open_sign track the
    unanswered jump; a stream that starts high and jumps down within _MAX_SPIKE_RUN_S (with no
    jump before it) started inside a spike."""
    step_seconds = _power_step_seconds(power) if power else []
    flagged: set[int] = set()
    open_t: int | None = None
    open_sign = 0
    seen_jump = False
    first_t = ts[0]
    for prev, t in zip(ts, ts[1:], strict=False):
        if open_t is not None and t - open_t > _MAX_SPIKE_RUN_S:
            open_t, open_sign = None, 0  # never came back: a level shift, not a spike
        if t - prev != 1:
            continue
        delta = series[t] - series[prev]
        if abs(delta) <= max_rate:
            continue
        sign = 1 if delta > 0 else -1
        if open_t is not None:
            if sign == -open_sign:  # jumped back: [open_t, t) was the spike
                flagged.update(x for x in range(open_t, t) if x in series)
                open_t, open_sign = None, 0
        elif not seen_jump and sign < 0 and t - first_t <= _MAX_SPIKE_RUN_S:
            # The stream's first jump is a drop soon after the start: it began inside a spike.
            flagged.update(x for x in range(first_t, t) if x in series)
        elif not (sign > 0 and _in_effort_grace(t, step_seconds)):
            open_t, open_sign = t, sign
        seen_jump = True
    if open_t is not None and ts[-1] - open_t < _MAX_SPIKE_RUN_S:
        flagged.update(x for x in ts if x >= open_t)  # the stream ends inside a spike
    return flagged


def _power_spikes(
    power: dict[int, int], ts: list[int], candidates: set[int], threshold_power: float | None
) -> set[int]:
    """Power seconds pass the level gate when they're above 3x their 60 s rolling median (and
    1.75 x threshold_power when known). A consecutive run of such elevated seconds is a spike
    when it contains a Hampel candidate and lasts at most _MAX_RUN_S["power"] - measured on the
    whole elevated run, because Hampel alone only flags the edges of a longer real sprint."""
    half = _POWER_MEDIAN_WINDOW_S // 2
    elevated = []
    for t in ts:
        if power[t] <= _POWER_MEDIAN_FACTOR * median(_window_values(power, ts, t, half)):
            continue
        if threshold_power is not None and power[t] <= _POWER_FTP_FACTOR * threshold_power:
            continue
        elevated.append(t)
    flagged = set()
    for start, end in runs_from_seconds(elevated):
        seconds = range(start, end + 1)
        if end - start + 1 <= _MAX_RUN_S["power"] and any(t in candidates for t in seconds):
            flagged.update(seconds)
    return flagged


def detect_spikes(
    series: dict[int, int],
    field: str,
    power: dict[int, int] | None = None,
    threshold_power: float | None = None,
    window_s: int = DEFAULT_WINDOW_S,
    n_sigma: float = DEFAULT_N_SIGMA,
    max_rate_bpm_per_s: float = DEFAULT_MAX_RATE_BPM_PER_S,
) -> list[SpikeRun]:
    """field="heartrate": Hampel plus the rate rule; power (optional) only feeds the
    start-of-effort grace. field="power": Hampel plus the level gate; threshold_power (FTP or
    critical run power, optional) tightens the gate."""
    if field not in SUPPORTED_FIELDS:
        raise ValueError(f"spike detection supports {SUPPORTED_FIELDS}, not {field!r}")
    ts = sorted(series)
    if len(ts) < 2:
        return []
    flagged = _hampel(series, ts, window_s, n_sigma, _MIN_SIGMA[field])
    if field == "heartrate":
        flagged |= _rate_spikes(series, ts, max_rate_bpm_per_s, power)
    else:
        flagged = _power_spikes(series, ts, flagged, threshold_power)
    runs = runs_from_seconds(flagged, max_gap_s=_MERGE_GAP_S + 1)
    return [SpikeRun(s, e) for s, e in runs if e - s + 1 <= _MAX_RUN_S[field]]
