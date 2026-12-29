import logging
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from datetime import date, timedelta

from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from accounts.models import User
from activities.intensity_histogram import rebuild_histogram, rolling_mean_power
from activities.match_preferences import apply_match_rename, apply_match_side_effects
from activities.models import Activity, ActivityDurability, ActivityTag, BestEffort, DurationCurve, Lap, Record, Tag
from activities.overlap_detection import detect_and_resolve_overlap
from activities.running_power import sanitize_power, sanitize_sample
from athletes.models import ThresholdHistory
from athletes.threshold_history import (
    FIELD_SPORT,
    first_pace_anchor,
    rebuild_history_stream,
    rebuild_history_stream_from,
    refresh_dependent_pace,
)
from athletes.zones import first_measured_power, get_or_create_zone_set, reference_for
from gear.mileage import apply_shoe_change
from scheduling.models import ScheduledWorkout
from scheduling.serializers import ScheduledWorkoutSerializer
from webhooks.events import fire_event
from workouts.match_scan import rank_workouts_for_activity
from workouts.models import WorkoutStep

from .models import Upload
from .parsers import parse_file
from .parsers.fit import NoActivityDataError
from .parsers.types import Lap as LapDict
from .parsers.types import Sample

logger = logging.getLogger(__name__)

POWER_CURVE_DURATIONS = [5, 15, 30, 60, 300, 600, 1200, 3600]
HR_CURVE_DURATIONS = [60, 300, 600, 1200, 3600]
HR_BEST_EFFORT_WINDOWS = [
    ("1min", 60),
    ("5min", 300),
    ("10min", 600),
    ("20min", 1200),
    ("60min", 3600),
]
POWER_BEST_EFFORT_WINDOWS = [
    ("5s", 5),
    ("15s", 15),
    ("30s", 30),
    ("1min", 60),
    ("5min", 300),
    ("10min", 600),
    ("20min", 1200),
    ("60min", 3600),
]
# Aerobic decoupling / durability (see compute_decoupling / compute_durability_rows below).
# "ride" in the design spec maps to this codebase's "bike" sport value throughout.
DECOUPLING_SPORTS = ("bike", "run")
# The design spec's own original fixed warm-up trim - no longer used at compute time (see
# User.decoupling_warmup_minutes, default 5 min), kept only as a documented reference value and
# for tests exercising _steady_window_start_index directly.
DECOUPLING_WARMUP_SECONDS = 600
# VI/IF limit and minimum steady minutes are athlete-configurable (User.decoupling_vi_limit_bike/
# _run/decoupling_if_limit/decoupling_min_steady_minutes) - these are just the defaults new
# athletes get, matching the design spec's own fixed numbers. Not read directly by
# check_decoupling_qualification below; compute_decoupling resolves the athlete's actual values
# and passes them in explicitly.
DECOUPLING_MIN_STEADY_SECONDS = 3600
DECOUPLING_VI_LIMIT = {"bike": 1.06, "run": 1.04}
DECOUPLING_IF_LIMIT = 0.85
DECOUPLING_HR_COVERAGE_MIN = 0.90
DECOUPLING_POWER_COVERAGE_MIN = 0.95
# Heat-confound flags - defaults only, matching User.decoupling_warm_air_temp/_skin_temp/
# decoupling_hot_air_temp/_skin_temp (now athlete-configurable, same "module constant mirrors
# the model default, for docs" convention as DECOUPLING_VI_LIMIT etc. above). Deliberately air +
# skin only, not core temp: a long steady session drives core temp up from sustained effort
# alone, even on a cool day (a 3-hour run can cross 38 C core on a 16 C day with no heat stress
# involved), so core is informational only (Activity.decoupling_avg_core) and doesn't gate
# either flag. Both warm and hot are an OR of their two thresholds - either air or skin
# alone crossing its bar is enough (e.g. high skin temp from exertion on a cool day still
# counts as heat stress).
DECOUPLING_WARM_AIR_TEMP_C = 25.0
DECOUPLING_WARM_SKIN_TEMP_C = 33.0
DECOUPLING_HOT_AIR_TEMP_C = 30.0
DECOUPLING_HOT_SKIN_TEMP_C = 34.0
DECOUPLING_REASON_CHOICES = [
    ("sport", "Sport"),
    ("no_power", "No power stream"),
    ("variable", "Too variable"),
    ("intensity", "Too intense"),
    ("short", "Too short"),
    ("hr_coverage", "Insufficient HR coverage"),
    ("power_coverage", "Insufficient power coverage"),
    ("no_threshold", "No threshold on record"),
]

DURABILITY_WINDOWS_S = [300, 1200, 3600]
DURABILITY_THRESHOLDS = {"bike": [0, 1000, 2000, 3000], "run": [0, 60, 90]}
DURABILITY_BASIS = {"bike": "kj", "run": "minutes"}
DURABILITY_POWER_COVERAGE_MIN = 0.95

PACE_BEST_EFFORT_DISTANCES_KM = [
    ("1km", 1.0),
    ("5km", 5.0),
    ("10km", 10.0),
    ("10mile", 16.0934),
    ("half_marathon", 21.0975),
    ("30km", 30.0),
    ("marathon", 42.195),
    ("50km", 50.0),
]

# Cutoffs a window's leaderboard is independently top-N'd against, in addition to unbounded
# all-time (see _trim_kind_window). 28/112 are what the Best Efforts screen's "4 weeks"/
# "16 weeks" tabs narrow down to client-side (PERIOD_CONFIG in
# frontend/src/screens/BestEffortsScreen.tsx); 90/365 are this API's own `period=3m|1y` values
# (BEST_EFFORT_PERIOD_DAYS in athletes/views.py). Keep in sync with
# BestEffortWindows.TRIM_PERIOD_DAYS in the Java backend - see ARCHITECTURE.md section 12.
BEST_EFFORT_TRIM_PERIOD_DAYS: tuple[int, ...] = (28, 90, 112, 365)

SPORT_LABELS = {
    "bike": "Bike",
    "run": "Run",
    "swim": "Swim",
    "walk": "Walk",
    "multisport": "Multisport",
    "transition": "Transition",
}


class UploadProcessingError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def _mean(values: Sequence[float | None]) -> float | None:
    filtered = [v for v in values if v is not None]
    return sum(filtered) / len(filtered) if filtered else None


def _max(values: Sequence[float | None]) -> float | None:
    filtered = [v for v in values if v is not None]
    return max(filtered) if filtered else None


def _min(values: Sequence[float | None]) -> float | None:
    filtered = [v for v in values if v is not None]
    return min(filtered) if filtered else None


def _sanitize_environment_samples(
    air_temp_series: Sequence[float | None], humidity_series: Sequence[int | None]
) -> tuple[list[float | None], list[int | None]]:
    """Nulls out a run's air-temperature/humidity samples together wherever humidity reads
    exactly 0% - confirmed against real data as a Stryd ambient-sensor pairing-failure
    fallback, not a real reading: 0% relative humidity essentially never occurs outdoors
    (even deserts rarely go that low), and every affected activity showed flat 0.0C/0% with
    zero variance for its entire duration, not a plausible weather reading that happens to
    land on exactly zero. Found live: 25 of 572 activities with any Stryd environment data
    affected, scattered across an otherwise-normal 18-month range - an intermittent
    sensor/pairing failure, not a firmware-version cutoff.

    Air temp is dropped alongside humidity (not checked on its own) because 0C alone is a
    physically plausible cold-weather reading - it's only suspicious paired with an
    impossible humidity from the same failed sensor read.
    """
    sanitized_humidity = [None if h == 0 else h for h in humidity_series]
    sanitized_air_temp = [None if h == 0 else t for t, h in zip(air_temp_series, humidity_series, strict=True)]
    return sanitized_air_temp, sanitized_humidity


def _set_avg_max_field(
    activity: Activity, update_fields: list[str], series: Sequence[float | None], field: str
) -> None:
    """Sets avg_<field>/max_<field> on `activity` from `series`, appending the changed field
    names to `update_fields`. Shared by _ingest_activity and backfill_extended_stats for the
    CORE-sensor-derived heat_strain/core_temp/skin_temp streams - unlike Stryd's air_temp/
    humidity, a CORE sensor is commonly paired for any sport, so these are never sport-gated."""
    if not any(v is not None for v in series):
        return
    avg_value = _mean(series)
    max_value = _max(series)
    setattr(activity, f"avg_{field}", round(avg_value, 1) if avg_value is not None else None)
    setattr(activity, f"max_{field}", round(max_value, 1) if max_value is not None else None)
    update_fields.extend([f"avg_{field}", f"max_{field}"])


def _select_running_power_source(samples: list[Sample], source_format: str, athlete: User) -> tuple[list[Sample], str]:
    """Resolves each running sample's power to *only* the athlete's preferred source
    (User.running_power_source) for Record.power/this activity's own stats - the other candidate
    isn't used as a fallback for a momentary gap. Builds a *new* list of sample dicts (`{**s,
    ...}`), leaving `samples` itself untouched - see the call site in _ingest_activity, which
    separately keeps the other candidate too, reading it from this function's own input rather
    than its return value (activity_source_service.create_parse_time_running_power_source, issue
    #503 phase 2). uploads/parsers/fit.py keeps both `power` (native) and `power_stryd` (Stryd's
    own developer field) distinct through parsing specifically because it has no athlete context
    to choose between them; this is where that choice actually happens, now that `athlete` is in
    scope.

    Only meaningful for FIT files, where the ambiguity exists at all - a TCX/GPX file has a
    single power field with no source to distinguish, so this passes those through unchanged
    and returns "" for the activity-level tag (nothing to record).

    Returns the resolved samples and the power_source value to persist on Activity, so a later
    preference change is recognised at recompute time against *this* activity's own resolved
    source, not just applied going forward - see Activity.power_source's own docstring.
    """
    if source_format != "fit":
        return samples, ""
    preference = athlete.running_power_source
    key = "power" if preference == "native" else "power_stryd"
    resolved = [{**s, "power": s.get(key)} for s in samples]
    return resolved, preference


def _moving_time(samples: Sequence[Sample]) -> int:
    if not samples:
        return 0
    return int(samples[-1]["t"] - samples[0]["t"] + 1)


def _total_distance_km(samples: Sequence[Sample], laps: Sequence[LapDict]) -> float:
    raw_distances = [s.get("distance_km") for s in samples]
    cumulative = [d for d in raw_distances if d is not None]
    if cumulative:
        return float(round(cumulative[-1], 3))
    if laps:
        return float(round(sum(lap["distance_km"] for lap in laps), 3))
    return 0.0


def _smoothed_altitudes(altitudes: Sequence[float], window: int = 30) -> list[float]:
    """Trailing moving average over `window` samples (~30s at the 1Hz rate these files are
    stored at). Raw per-sample altitude carries a couple of meters of sensor noise on every
    reading, and summing every single positive delta unsmoothed (as this used to) inflates
    total ascent/descent well past the real course profile: verified against a real activity
    (Leeds Marathon, a course with a documented ~400m elevation gain) where the unsmoothed
    sum came out at 515m and a 30s average brought it to 414m. This is standard practice -
    every GPS/barometric platform smooths before computing elevation gain for exactly this
    reason. 30s (rather than a longer window) since barometric altimeters, common on GPS
    watches that also record power/HR, are meaningfully less noisy than GPS-derived
    elevation - short enough to still catch real short climbs, long enough to filter sensor
    noise. Revisit this constant if activities recorded from GPS-only altitude sources turn
    out to need more smoothing than this."""
    if window <= 1:
        return list(altitudes)
    smoothed = []
    window_samples: deque[float] = deque()
    total = 0.0
    for altitude in altitudes:
        window_samples.append(altitude)
        total += altitude
        if len(window_samples) > window:
            total -= window_samples.popleft()
        smoothed.append(total / len(window_samples))
    return smoothed


def _total_ascent(samples: Sequence[Sample]) -> int | None:
    raw_altitudes = [s.get("altitude") for s in samples]
    altitudes = [a for a in raw_altitudes if a is not None]
    if len(altitudes) < 2:
        return None
    smoothed = _smoothed_altitudes(altitudes)
    gain = 0.0
    for prev, curr in zip(smoothed, smoothed[1:], strict=False):
        if curr > prev:
            gain += curr - prev
    return int(round(gain))


def _total_descent(samples: Sequence[Sample]) -> int | None:
    raw_altitudes = [s.get("altitude") for s in samples]
    altitudes = [a for a in raw_altitudes if a is not None]
    if len(altitudes) < 2:
        return None
    smoothed = _smoothed_altitudes(altitudes)
    loss = 0.0
    for prev, curr in zip(smoothed, smoothed[1:], strict=False):
        if curr < prev:
            loss += prev - curr
    return int(round(loss))


def compute_normalized_power(power_series: Sequence[float | None], window: int = 30) -> float | None:
    if not power_series:
        return None
    rolling = rolling_mean_power(power_series, window)
    mean_fourth = sum(r**4 for r in rolling) / len(rolling)
    return float(mean_fourth**0.25)


def _sliding_window_best_avg(
    values: Sequence[float], window: int, excluded: Sequence[bool] | None = None
) -> float | None:
    """Highest mean over any `window` consecutive values. With `excluded` (issue #636 part 3b), a
    window that contains any excluded second is skipped outright - those seconds are not
    zero-filled and no window spanning one counts - and None is returned if no window is left."""
    n = len(values)
    if window > n or window <= 0:
        return None
    if excluded is not None and any(excluded):
        value_prefix = [0.0]
        bad_prefix = [0]
        for value, is_excluded in zip(values, excluded, strict=True):
            value_prefix.append(value_prefix[-1] + value)
            bad_prefix.append(bad_prefix[-1] + (1 if is_excluded else 0))
        best_masked: float | None = None
        for start in range(n - window + 1):
            if bad_prefix[start + window] - bad_prefix[start]:
                continue
            avg = (value_prefix[start + window] - value_prefix[start]) / window
            if best_masked is None or avg > best_masked:
                best_masked = avg
        return best_masked
    window_sum = sum(values[:window])
    best = window_sum / window
    for i in range(window, n):
        window_sum += values[i] - values[i - window]
        avg = window_sum / window
        if avg > best:
            best = avg
    return best


def _best_pace_seconds_per_km(
    t_series: Sequence[int], distance_km_series: Sequence[float | None], target_km: float
) -> float | None:
    """The fastest pace over any contiguous span of the activity covering at least
    target_km - a classic minimum-window two-pointer scan, not a variant of
    _sliding_window_best_avg: a fixed *distance* target needs a variable-length *time*
    window, the opposite shape of a fixed-duration best-effort.

    Takes t_series (each sample's real elapsed-seconds offset) rather than assuming
    samples are 1 Hz - some devices ("smart"/adaptive recording) log a sample every few
    seconds instead of every second, and using the sample *index* gap as a stand-in for
    elapsed time silently understates duration (and so overstates pace) on those files.
    """
    # Forward-fill: a None sample (e.g. a brief GPS dropout) means "no new distance
    # recorded yet," not "reset to zero" - the same convention _total_distance_km relies on.
    cumulative: list[float] = []
    last = 0.0
    for d in distance_km_series:
        if d is not None:
            last = d
        cumulative.append(last)

    n = len(cumulative)
    best: float | None = None
    left = 0
    right = 0
    while left < n:
        if right < left:
            right = left
        while right < n and cumulative[right] - cumulative[left] < target_km:
            right += 1
        if right >= n:
            break
        duration = t_series[right] - t_series[left]
        actual_distance = cumulative[right] - cumulative[left]
        if duration > 0 and actual_distance > 0:
            pace = duration / actual_distance
            if best is None or pace < best:
                best = pace
        left += 1
    return best


def compute_duration_curve(
    series: Sequence[float | None], durations: Sequence[int], excluded: Sequence[bool] | None = None
) -> dict[str, float]:
    """`excluded` (issue #636 part 3b) marks seconds kept out of the stat: no window containing one
    counts. The final whole-activity point is then the mean over the seconds that remain, as the
    activity's own average is."""
    values = [v if v is not None else 0 for v in series]
    points: dict[str, float] = {}
    for duration in durations:
        best = _sliding_window_best_avg(values, duration, excluded)
        if best is not None:
            points[str(duration)] = round(best, 1)
    # The contract documents that a curve extends to the full activity length when it
    # exceeds the longest standard window (the API's `extends_to` field already reflects
    # this), with the final point being the whole-activity average - a "window == the
    # whole series" sliding window has exactly one position, so this is just its one value.
    n = len(values)
    if durations and n > max(durations):
        if excluded is not None and any(excluded):
            kept = [v for v, is_excluded in zip(values, excluded, strict=True) if not is_excluded]
            whole_activity_avg = sum(kept) / len(kept) if kept else None
        else:
            whole_activity_avg = _sliding_window_best_avg(values, n)
        if whole_activity_avg is not None:
            points[str(n)] = round(whole_activity_avg, 1)
    return points


def _sliding_window_best_avg_with_offset(values: Sequence[float], window: int) -> tuple[float, int] | None:
    """Like _sliding_window_best_avg, but also returns the winning window's own start index -
    durability's start_offset_s needs to know *where* the best window was, not just its value.
    """
    n = len(values)
    if window > n or window <= 0:
        return None
    window_sum = sum(values[:window])
    best = window_sum / window
    best_start = 0
    for i in range(window, n):
        window_sum += values[i] - values[i - window]
        avg = window_sum / window
        if avg > best:
            best = avg
            best_start = i - window + 1
    return best, best_start


def _steady_window_start_index(t_series: Sequence[int], warmup_seconds: int) -> int | None:
    """First record index where "active" elapsed time (see activities/lap_derivation.py's own
    active_t convention, duplicated here as a 3-line local calc rather than imported - a
    recording gap of any length contributes at most 1s, so a pause never inflates the warm-up
    cutoff, and a stop of any length already removes itself from "steady window moving time"
    simply by having no Record rows - no separate "stops >= 5 min" filter is needed on top of
    this) has advanced >= warmup_seconds past the activity's start. None if the recording never
    reaches that - too short to ever qualify.

    warmup_seconds is the athlete's own configured trim (User.decoupling_warmup_minutes * 60, or
    a matched workout's own warmup step duration - see _matched_workout_warmup_seconds) - the
    caller (compute_decoupling) resolves which one applies; this function doesn't read athlete or
    workout state directly."""
    if not t_series:
        return None
    active = t_series[0]
    for i in range(1, len(t_series)):
        active += min(t_series[i] - t_series[i - 1], 1)
        if active - t_series[0] >= warmup_seconds:
            return i
    return None


def _matched_workout_warmup_seconds(activity: Activity) -> int | None:
    """The matched workout's own warmup step duration, in seconds - None if the activity isn't
    matched to a workout, that workout's first top-level step isn't a warmup, or that step has
    no fixed duration (e.g. a distance-based warmup)."""
    if activity.workout_id is None:
        return None
    first_step = (
        WorkoutStep.objects.filter(workout_id=activity.workout_id, parent__isnull=True).order_by("order").first()
    )
    if first_step is None or first_step.kind != "warmup" or first_step.duration is None:
        return None
    return first_step.duration


def _resolve_warmup_seconds(activity: Activity, athlete: User) -> int:
    """The warm-up trim to apply before measuring the steady window - the matched workout's own
    warmup step duration when decoupling_use_workout_warmup is on and one exists, otherwise the
    athlete's flat decoupling_warmup_minutes setting."""
    if athlete.decoupling_use_workout_warmup:
        matched = _matched_workout_warmup_seconds(activity)
        if matched is not None:
            return matched
    return athlete.decoupling_warmup_minutes * 60


def check_decoupling_qualification(
    sport: str,
    power_series: Sequence[float | None],
    hr_series: Sequence[float | None],
    threshold: int | None,
    vi_limit: float,
    if_limit: float,
    min_steady_seconds: int,
) -> dict:
    """The steady-session qualification table from the Aerobic decoupling & durability spec,
    applied to an already-trimmed "steady window" (post-warm-up, post-stop - see
    _steady_window_start_index). Returns every failing reason (not just the first), plus the
    raw VI/IF/steady-seconds numbers themselves - the UI's checks row shows all four with real
    values even on a not-scored session (see Activity.decoupling_vi's own docstring).

    vi_limit/if_limit/min_steady_seconds are the athlete's own configured thresholds (User.
    decoupling_vi_limit_bike/_run/decoupling_if_limit/decoupling_min_steady_minutes) - the
    caller (compute_decoupling) resolves which one applies; this function doesn't read athlete
    state directly, keeping it a pure function of its arguments like the rest of this module."""
    reasons: list[str] = []
    steady_seconds = len(power_series)

    avg_power = _mean(power_series)
    norm_power = compute_normalized_power(power_series) if any(p is not None for p in power_series) else None
    vi = round(norm_power / avg_power, 2) if norm_power is not None and avg_power else None
    if vi is None or vi > vi_limit:
        reasons.append("variable")

    if_ = round(norm_power / threshold, 2) if norm_power is not None and threshold else None
    if threshold is None:
        reasons.append("no_threshold")
    if if_ is None or if_ > if_limit:
        if threshold is not None:
            reasons.append("intensity")

    if steady_seconds < min_steady_seconds:
        reasons.append("short")

    hr_coverage = sum(1 for h in hr_series if h is not None) / steady_seconds if steady_seconds else 0.0
    if hr_coverage < DECOUPLING_HR_COVERAGE_MIN:
        reasons.append("hr_coverage")

    power_coverage = sum(1 for p in power_series if p is not None) / steady_seconds if steady_seconds else 0.0
    if power_coverage < DECOUPLING_POWER_COVERAGE_MIN:
        reasons.append("power_coverage")

    return {
        "qualified": not reasons,
        "reasons": reasons,
        "vi": vi,
        "if": if_,
        "steady_seconds": steady_seconds,
        "hr_coverage": hr_coverage,
        "power_coverage": power_coverage,
    }


def compute_decoupling(
    activity: Activity,
    athlete: User,
    power_series: Sequence[float | None],
    hr_series: Sequence[float | None],
    t_series: Sequence[int],
    air_temp_series: Sequence[float | None],
    core_temp_series: Sequence[float | None],
    skin_temp_series: Sequence[float | None],
) -> dict:
    """Aerobic decoupling (Pw:HR) for one bike/run activity with a power stream - the full
    computation from the design spec: trims warm-up, splits the remainder into two equal
    halves by sample count (this codebase treats every series as ~1Hz throughout - duration
    curves, TSS, NP all do the same), and compares each half's efficiency factor (avg power /
    avg HR). decoupling_pct/ef_first/ef_second/halves are only populated when qualified - see
    Activity.decoupling_pct's own docstring. VI/IF/steady_seconds/hot/temps are populated
    whenever there's a steady window to measure, qualified or not.

    Returns a dict matching Activity's decoupling_* field names (minus the "decoupling_"
    prefix for the ones that share it) - callers assign and save.
    """
    empty = {
        "decoupling_pct": None,
        "ef_first": None,
        "ef_second": None,
        "steady_seconds": None,
        "decoupling_qualified": False,
        "decoupling_reasons": ["sport"],
        "decoupling_vi": None,
        "decoupling_if": None,
        "decoupling_avg_temp": None,
        "decoupling_avg_core": None,
        "decoupling_avg_skin": None,
        "decoupling_warm": False,
        "decoupling_hot": False,
        "decoupling_hr_coverage_pct": None,
        "decoupling_power_coverage_pct": None,
        "decoupling_halves": [],
    }
    if activity.sport not in DECOUPLING_SPORTS:
        return empty
    if not any(p is not None for p in power_series):
        return {**empty, "decoupling_reasons": ["no_power"]}

    warmup_seconds = _resolve_warmup_seconds(activity, athlete)
    start = _steady_window_start_index(t_series, warmup_seconds)
    if start is None:
        return {**empty, "decoupling_reasons": ["short"], "steady_seconds": 0}

    window_power = power_series[start:]
    window_hr = hr_series[start:]
    window_t = t_series[start:]
    window_air = air_temp_series[start:]
    window_core = core_temp_series[start:]
    window_skin = skin_temp_series[start:]

    zone_type = "bike_power" if activity.sport == "bike" else "run_power"
    threshold = reference_for(athlete, zone_type, activity)
    vi_limit = athlete.decoupling_vi_limit_bike if activity.sport == "bike" else athlete.decoupling_vi_limit_run
    check = check_decoupling_qualification(
        activity.sport,
        window_power,
        window_hr,
        threshold,
        vi_limit,
        athlete.decoupling_if_limit,
        athlete.decoupling_min_steady_minutes * 60,
    )

    avg_temp = _mean(window_air)
    avg_core = _mean(window_core)
    avg_skin = _mean(window_skin)
    warm = (avg_temp is not None and avg_temp >= athlete.decoupling_warm_air_temp) or (
        avg_skin is not None and avg_skin >= athlete.decoupling_warm_skin_temp
    )
    hot = (avg_temp is not None and avg_temp >= athlete.decoupling_hot_air_temp) or (
        avg_skin is not None and avg_skin >= athlete.decoupling_hot_skin_temp
    )

    result = {
        **empty,
        "steady_seconds": check["steady_seconds"],
        "decoupling_qualified": check["qualified"],
        "decoupling_reasons": check["reasons"],
        "decoupling_vi": check["vi"],
        "decoupling_if": check["if"],
        "decoupling_avg_temp": round(avg_temp, 1) if avg_temp is not None else None,
        "decoupling_avg_core": round(avg_core, 1) if avg_core is not None else None,
        "decoupling_avg_skin": round(avg_skin, 1) if avg_skin is not None else None,
        "decoupling_warm": warm,
        "decoupling_hot": hot,
        "decoupling_hr_coverage_pct": round(check["hr_coverage"] * 100),
        "decoupling_power_coverage_pct": round(check["power_coverage"] * 100),
    }
    if not check["qualified"]:
        return result

    mid = len(window_power) // 2
    halves = []
    efs = []
    for half_power, half_hr, half_t in (
        (window_power[:mid], window_hr[:mid], window_t[:mid]),
        (window_power[mid:], window_hr[mid:], window_t[mid:]),
    ):
        half_avg_power = _mean(half_power)
        half_avg_hr = _mean(half_hr)
        ef = round(half_avg_power / half_avg_hr, 3) if half_avg_power and half_avg_hr else None
        efs.append(ef)
        halves.append(
            {
                "start_s": half_t[0] - window_t[0] if half_t else None,
                "end_s": half_t[-1] - window_t[0] if half_t else None,
                "power": round(half_avg_power) if half_avg_power is not None else None,
                "hr": round(half_avg_hr) if half_avg_hr is not None else None,
                "ef": ef,
            }
        )

    ef_first, ef_second = efs
    if ef_first is None or ef_second is None or ef_first == 0:
        # Coverage gates above make this vanishingly unlikely in practice, but a half with no
        # valid power/HR pairing at all can't produce a real decoupling number.
        result["decoupling_qualified"] = False
        result["decoupling_reasons"] = ["hr_coverage" if ef_first is None or ef_second is None else "variable"]
        return result

    decoupling_pct = round((ef_first - ef_second) / ef_first * 100, 1)
    result.update(
        {
            "decoupling_pct": decoupling_pct,
            "ef_first": ef_first,
            "ef_second": ef_second,
            "decoupling_halves": halves,
        }
    )
    return result


def compute_durability_rows(
    activity: Activity,
    athlete: User,
    power_series: Sequence[float | None],
    t_series: Sequence[int],
) -> list[dict]:
    """Best mean-max power once tired - see ActivityDurability's own docstring. Unlike
    decoupling, this doesn't need the steady-session rule (it's about fatigued bests, not
    aerobic drift), but does gate on overall power coverage. Returns plain dicts (not saved
    model instances) matching ActivityDurability's fields minus activity/athlete/activity_date
    - compute_decoupling_and_durability_for_activity below does the actual bulk_create.
    """
    if activity.sport not in DECOUPLING_SPORTS or not any(p is not None for p in power_series):
        return []

    n = len(power_series)
    power_coverage = sum(1 for p in power_series if p is not None) / n if n else 0.0
    if power_coverage < DURABILITY_POWER_COVERAGE_MIN:
        return []

    values = [p if p is not None else 0 for p in power_series]
    basis = DURABILITY_BASIS[activity.sport]
    if basis == "kj":
        # Each ~1Hz sample contributes power(W) * 1s = power joules; kJ is that / 1000.
        cumulative = []
        total = 0.0
        for p in values:
            total += p / 1000
            cumulative.append(total)
    else:
        # Elapsed moving time, in minutes - a recording gap contributes no rows, so sample
        # index already *is* moving time (see _steady_window_start_index's own note on this).
        cumulative = [(i + 1) / 60 for i in range(n)]

    rows: list[dict] = []
    for threshold in DURABILITY_THRESHOLDS[activity.sport]:
        reach_idx = 0
        if threshold > 0:
            reach_idx = next((i for i, c in enumerate(cumulative) if c >= threshold), None)
            if reach_idx is None:
                continue
        remaining = values[reach_idx:]
        for window_s in DURABILITY_WINDOWS_S:
            if window_s > len(remaining):
                continue
            best = _sliding_window_best_avg_with_offset(remaining, window_s)
            if best is None:
                continue
            best_power, best_start = best
            absolute_start = reach_idx + best_start
            rows.append(
                {
                    "sport": activity.sport,
                    "basis": basis,
                    "threshold": threshold,
                    "window_s": window_s,
                    "power": round(best_power),
                    "start_offset_s": t_series[absolute_start] - t_series[0],
                }
            )
    return rows


def compute_decoupling_and_durability_for_activity(activity: Activity, athlete: User) -> None:
    """Shared by ingest and both recompute paths (single-activity and bulk) - re-reads the
    activity's own stored Record rows rather than taking series as arguments, since every
    caller except _ingest_activity only has the activity object, not in-memory samples.
    Idempotent: deletes and reinserts ActivityDurability rows every time, same convention as
    _write_duration_curves' update_or_create for the Activity-level decoupling fields.
    """
    records = list(
        activity.records.order_by("t").values(
            "t", "power", "heartrate", "hr_excluded", "air_temp", "core_temp", "skin_temp"
        )
    )
    power_series = sanitize_power((r["power"] for r in records), activity.sport, athlete.max_running_power_watts)
    if activity.sport == "run" and not activity.matches_running_power_preference(athlete):
        power_series = [None] * len(power_series)
    hr_series = [None if r["hr_excluded"] else r["heartrate"] for r in records]
    t_series = [r["t"] for r in records]
    air_temp_series = [r["air_temp"] for r in records]
    core_temp_series = [r["core_temp"] for r in records]
    skin_temp_series = [r["skin_temp"] for r in records]

    decoupling = compute_decoupling(
        activity, athlete, power_series, hr_series, t_series, air_temp_series, core_temp_series, skin_temp_series
    )
    for field, value in decoupling.items():
        setattr(activity, field, value)
    activity.save(update_fields=list(decoupling.keys()))

    durability_rows = compute_durability_rows(activity, athlete, power_series, t_series)
    ActivityDurability.objects.filter(activity=activity).delete()
    if durability_rows:
        ActivityDurability.objects.bulk_create(
            [
                ActivityDurability(activity=activity, athlete=athlete, activity_date=activity.start_date.date(), **row)
                for row in durability_rows
            ]
        )


def hr_series_for(activity: Activity) -> list[float | None]:
    """The activity's heart rate per second, with seconds excluded from HR metrics (issue #636
    part 3b - see Record.hr_excluded) as None, which every HR stat skips. Use this, not a raw
    Record.heartrate read, anywhere a stat is derived from heart rate."""
    rows = activity.records.order_by("t").values_list("heartrate", "hr_excluded")
    return [None if excluded else heartrate for heartrate, excluded in rows]


def compute_time_in_zone_seconds(athlete: User, heartrate_series: Sequence[float | None]) -> dict[str, int] | None:
    zone_set = get_or_create_zone_set(athlete, "heart_rate")
    threshold = reference_for(athlete, "heart_rate")
    if not threshold:
        return None
    seconds_per_zone = {zone["name"]: 0 for zone in zone_set.zones}
    for hr in heartrate_series:
        if hr is None:
            continue
        pct = hr / threshold * 100
        for zone in zone_set.zones:
            if zone["low_pct"] <= pct <= zone["high_pct"]:
                seconds_per_zone[zone["name"]] += 1
                break
    return seconds_per_zone


def _power_based_tss(norm_power: float | None, threshold_power: int | None, moving_time_seconds: int) -> int | None:
    if not norm_power or not threshold_power:
        return None
    intensity = norm_power / threshold_power
    # IF > 1.5 indicates corrupt power data (e.g. Garmin Running Power field overriding
    # a Stryd developer field in the FIT file, producing physically impossible wattage).
    if intensity > 1.5:
        return None
    return round((moving_time_seconds * norm_power * intensity) / (threshold_power * 3600) * 100)


def _hr_based_tss(athlete: User, heartrate_series: Sequence[float | None], moving_time_seconds: int) -> int:
    """Coarse hrTSS fallback when no power-based threshold is set: each HR
    zone is weighted by its %-of-threshold midpoint, since we have no LTHR-
    relative intensity-factor equivalent without a power meter.
    """
    zones_seconds = compute_time_in_zone_seconds(athlete, heartrate_series)
    if not zones_seconds:
        return 0
    zone_set = get_or_create_zone_set(athlete, "heart_rate")
    tss = 0.0
    for zone in zone_set.zones:
        seconds = zones_seconds.get(zone["name"], 0)
        midpoint_pct = (zone["low_pct"] + zone["high_pct"]) / 2
        tss += (seconds / 3600) * midpoint_pct
    return round(tss)


def _rating_power(athlete: User, activity: Activity) -> int | None:
    if activity.sport == "bike":
        return reference_for(athlete, "bike_power", activity) or first_measured_power(athlete, "ftp")
    if activity.sport == "run":
        return reference_for(athlete, "run_power", activity) or first_measured_power(athlete, "critical_run_power")
    return None


def compute_tss(
    activity: Activity, athlete: User, norm_power: float | None, heartrate_series: Sequence[float | None]
) -> int:
    if activity.sport == "run" and not activity.matches_running_power_preference(athlete):
        norm_power = None
    return _score_tss(activity, athlete, norm_power, heartrate_series, _rating_power(athlete, activity))


def _score_tss(
    activity: Activity,
    athlete: User,
    norm_power: float | None,
    heartrate_series: Sequence[float | None],
    threshold_power: int | None,
) -> int:
    power_tss = _power_based_tss(norm_power, threshold_power, activity.moving_time)
    if power_tss is not None:
        return power_tss
    return _hr_based_tss(athlete, heartrate_series, activity.moving_time)


def rate_activity(
    activity: Activity, athlete: User, power_series: Sequence[float | None], heartrate_series: Sequence[float | None]
) -> bool:
    """Computes and writes `intensity` and `tss` together - used by ingest (_ingest_activity),
    "Recompute TSS" and "Recompute stats" alike, so the three can't drift apart (issue #481:
    "Recompute stats" used to update intensity but never tss). Mutates `activity` in place and
    returns whether either value actually changed (the caller decides whether/how to persist -
    see backfill_extended_stats, whose bulk callers only count/save activities that actually
    changed). Does NOT touch avg_power/norm_power/other derived stats - those stay exactly where
    they are today.
    """
    if activity.sport == "run" and not activity.matches_running_power_preference(athlete):
        # Same gate compute_tss applies internally for tss - applied here too, upfront, so
        # intensity sees the same gated series rather than being derived from a power source
        # the athlete currently excludes.
        power_series = [None] * len(power_series)
    elif activity.sport == "run":
        power_series = sanitize_power(power_series, activity.sport, athlete.max_running_power_watts)
    norm_power = compute_normalized_power(power_series) if any(p is not None for p in power_series) else None

    threshold = _rating_power(athlete, activity)
    new_intensity = round(norm_power / threshold, 3) if norm_power and threshold else None
    new_tss = _score_tss(activity, athlete, norm_power, heartrate_series, threshold)

    changed = False
    if new_intensity != activity.intensity:
        activity.intensity = new_intensity
        changed = True
    if new_tss != activity.tss:
        activity.tss = new_tss
        changed = True
    return changed


@transaction.atomic
def rerate_first_measurements(
    athlete: User, before: dict[str, int | None], *, refresh_pace: bool = True, until: date | None = None
) -> None:
    """Compare watts, not the source. An upload can promote an older effort or a multisport leg."""
    from athletes import rebuild_lock
    from athletes.threshold_history import refresh_dependent_pace

    rebuild_lock.acquire(athlete.id)
    for field, previous in before.items():
        if first_measured_power(athlete, field) == previous:
            continue
        if refresh_pace:
            refresh_dependent_pace(athlete, field, date.today())
        cutoff = ThresholdHistory.objects.filter(athlete=athlete, field=field).order_by("current_from").first()
        candidates = Activity.objects.filter(
            Exists(Record.objects.filter(activity_id=OuterRef("pk"), power__isnull=False)),
            athlete=athlete,
            sport=FIELD_SPORT[field],
            parent_activity__isnull=True,
            primary_activity__isnull=True,
        )
        if cutoff:
            candidates = candidates.filter(start_date__date__lt=cutoff.current_from)
        if until is not None:
            candidates = candidates.filter(start_date__date__lt=until)
        for activity in candidates:
            rerate_activity(activity, athlete)


def rerate_activity(activity: Activity, athlete: User) -> bool:
    """Re-rates one stored activity's TSS/intensity from its records and saves it if they changed;
    returns whether they did. The one path every bulk re-rate (recompute_tss_for_athlete,
    recompute_tss_for_athlete_from, the background rebuild's rerate_tss_batch) goes through, so
    they can't score the same activity differently - HR via hr_series_for, so seconds excluded
    from HR metrics (issue #636) stay out of HR-based TSS. As backend_java's
    TssRecomputeService.rate."""
    power_series = list(activity.records.order_by("t").values_list("power", flat=True))
    if not rate_activity(activity, athlete, power_series, hr_series_for(activity)):
        return False
    activity.save(update_fields=["intensity", "tss"])
    return True


@transaction.atomic  # holds the athlete's rebuild lock to the end (rebuild_lock.acquire), as Java's @Transactional
def recompute_tss_for_athlete(athlete: User) -> int:
    """Bulk equivalent of rate_activity - re-rates every one of the athlete's activities (same
    candidate set athletes.views.RecomputeAthleteTssView already uses) and returns how many
    actually changed. Shared so the overlap backfill command's post-apply recompute (issue #498 -
    a rebuilt threshold history can shift which value was in effect on a given date) can't drift
    from the "Recompute TSS" action it reuses, same reason rate_activity itself is a shared
    helper (issue #481)."""
    from activities.models import Activity
    from athletes import rebuild_lock

    rebuild_lock.acquire(athlete.id)
    candidates = Activity.objects.filter(athlete=athlete, parent_activity__isnull=True).exclude(
        sport__in=("multisport", "transition")
    )
    updated = 0
    for activity in candidates:
        if rerate_activity(activity, athlete):
            updated += 1
    return updated


def _tss_candidates_from(
    athlete: User, start: date, sport: str | None = None, fallback_before: dict[str, date] | None = None
):
    """The activities a from-date re-rate covers: no multisport legs or containers (a container's
    TSS is the sum of its legs'), and no duplicates (issue #648 - as backend_java's
    ActivityRepository.findRecomputeCandidatesAfter; a duplicate is out of the fitness trend
    anyway). A changed first measurement can affect earlier rides and runs without a power reference.
    The merge preview and job use the same criteria."""
    dates = Q(start_date__date__gte=start)
    if fallback_before:
        has_power = Exists(Record.objects.filter(activity_id=OuterRef("pk"), power__isnull=False))
        for fallback_sport, cutoff in fallback_before.items():
            dates |= Q(has_power, sport=fallback_sport, start_date__date__lt=cutoff)
    candidates = Activity.objects.filter(
        dates, athlete=athlete, parent_activity__isnull=True, primary_activity__isnull=True
    ).exclude(sport__in=("multisport", "transition"))
    if sport is not None:
        candidates = candidates.filter(sport=sport)
    return candidates


def power_fallback_before(athlete: User, fields: Iterable[str], start: date) -> dict[str, date]:
    """Exclusive cutoffs for earlier activities rated on the first measured power, independent of decay.
    Use current_from including corrections, just like reference_for. A retry must still cover
    these activities if the ledger committed before the TSS batches finished.
    """
    selected = set(fields)
    cutoffs = {}
    for field in ("ftp", "critical_run_power"):
        if field in selected:
            first = (
                ThresholdHistory.objects.filter(athlete=athlete, field=field, current_from__lt=start)
                .order_by("current_from")
                .values_list("current_from", flat=True)
                .first()
            )
            cutoffs[FIELD_SPORT[field]] = first or start
    return cutoffs


def count_tss_candidates_from(
    athlete: User, start: date, excluding_id: str | None = None, *, fields: Iterable[str] = ()
) -> int:
    """The merge preview counts the same dated and earlier candidates as the job."""
    candidates = _tss_candidates_from(athlete, start, fallback_before=power_fallback_before(athlete, fields, start))
    if excluding_id is not None:
        candidates = candidates.exclude(pk=excluding_id)
    return candidates.count()


@transaction.atomic  # as recompute_tss_for_athlete
def recompute_tss_for_athlete_from(
    athlete: User,
    start: date,
    sport: str | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    fallback_before: dict[str, date] | None = None,
) -> int:
    """Re-rate the dated range and any earlier rides and runs using the first measured power (#759, #761)."""
    from athletes import rebuild_lock

    rebuild_lock.acquire(athlete.id)
    activities = list(_tss_candidates_from(athlete, start, sport, fallback_before))
    total = len(activities)
    if on_progress is not None:
        on_progress(0, total)
    updated = 0
    for processed, activity in enumerate(activities, start=1):
        if rerate_activity(activity, athlete):
            updated += 1
        if on_progress is not None:
            on_progress(processed, total)
    return updated


@transaction.atomic  # one rebuild lock (rebuild_lock.acquire) over the whole cascade, as Java's @Transactional
def recompute_after_duplicate_change(
    athlete: User,
    fields: Iterable[str] | None = None,
    from_date: date | None = None,
    progress: Callable[[str, int, int], None] | None = None,
) -> None:
    """Issue #498: shared by mark_duplicate/unmark_duplicate/set_primary (activities/views.py),
    resolve_duplicates_batch/undo_batch (activities/duplicate_batches.py), and the ingest-time and
    batch-finalize auto-mark paths (uploads/tasks.py) - the same cascade the overlap backfill
    command's apply mode runs per affected athlete: rebuild every threshold field's ledger
    (duplicate-sourced best efforts are no longer, or newly are, eligible candidates), then
    re-rate TSS/intensity against the rebuilt ledger. The fitness trend reads Activity.tss live
    and already excludes duplicates, so there's no separate series to rebuild.

    ``fields`` scopes the rebuild: None (the default) rebuilds all three, an empty collection
    does nothing at all (no ledger row can have changed, so there is nothing to re-rate against).

    Dated rebuilds start at the changed activity, except that earlier pace anchors and run
    ratings may depend on measured power before the first power entry (#759).
    `from_date=None` (the default) keeps the historical
    full-history behaviour - use it only when no changed activity's date is known. A caller that
    changes several activities (a batch, a set_primary's re-pointed siblings) should pass the
    minimum of their dates and rebuild once. Mirrors backend_java's ActivityService
    .recomputeAfterDuplicateChange - keep the two in sync when changing either.

    ``progress(phase, current, total)``, if given, is called as the rebuild goes: ``phase`` is the
    threshold field while its ledger rebuilds, then "tss" for the re-rate (with from_date only) -
    athletes/threshold_rebuild.py's job progress.

    Lives here rather than in activities/views.py (where it originated) because this module
    needs it too, and activities/views.py already imports recompute_tss_for_athlete from here -
    the reverse import would be circular."""
    selected = ("ftp", "critical_run_power", "threshold_pace") if fields is None else tuple(fields)
    if not selected:
        return
    fallback_before = rebuild_ledgers(athlete, selected, from_date, progress)
    if from_date is None:
        recompute_tss_for_athlete(athlete)
    else:
        on_progress = None if progress is None else (lambda current, total: progress("tss", current, total))
        recompute_tss_for_athlete_from(athlete, from_date, on_progress=on_progress, fallback_before=fallback_before)


@transaction.atomic  # the ledger half of recompute_after_duplicate_change, under the athlete's rebuild lock
def rebuild_ledgers(
    athlete: User,
    fields: Iterable[str],
    from_date: date | None = None,
    progress: Callable[[str, int, int], None] | None = None,
) -> dict[str, date]:
    """Rebuild ledgers and return per-sport cutoffs for earlier ratings before the ledger starts.
    The caller re-rates TSS separately, in batches for background jobs (#648).
    """
    from athletes import rebuild_lock, threshold_suggestions

    rebuild_lock.acquire(athlete.id)
    selected = set(fields)
    dated_power = from_date is not None and athlete.threshold_decay_enabled and "critical_run_power" in selected
    for field in ("ftp", "critical_run_power", "threshold_pace"):
        if field not in selected:
            continue
        # The first measurement can change even when the profile stays the same. Replay once from
        # the earlier of that anchor and the requested date, including newly eligible runs.
        start = from_date
        if field == "threshold_pace" and dated_power:
            first = first_pace_anchor(athlete)
            if first:
                start = min(first, from_date)
        stream = (
            rebuild_history_stream(athlete, field)
            if start is None
            else rebuild_history_stream_from(athlete, field, start)
        )
        for current, total in stream:
            if progress is not None:
                progress(field, current, total)

    if dated_power and "threshold_pace" not in selected:
        refresh_dependent_pace(athlete, "critical_run_power", date.today())
    if selected:
        # A reader could repopulate the cache from the old ledger until commit.
        transaction.on_commit(lambda: threshold_suggestions.invalidate(athlete.id))
    return power_fallback_before(athlete, selected, from_date) if from_date else {}


def tss_candidate_ids_from(athlete: User, start: date, fallback_before: dict[str, date] | None = None) -> list[str]:
    """recompute_tss_for_athlete_from's activities, ids only and in date order - the job re-rates
    them in batches (issue #648). As backend_java's ActivityRepository.findRecomputeCandidateIdsAfter.
    ``start`` is never None: the job's from_date column is NOT NULL."""
    return list(
        _tss_candidates_from(athlete, start, fallback_before=fallback_before)
        .order_by("start_date")
        .values_list("id", flat=True)
    )


@transaction.atomic  # one short transaction per batch, under the athlete's rebuild lock
def rerate_tss_batch(
    athlete: User, start: date, activity_ids: list[str], fallback_before: dict[str, date] | None = None
) -> int:
    """Re-rates the given activities' TSS/intensity against the current ledger, in one
    transaction; returns how many changed. The background rebuild's TSS half (issue #648). The
    candidate criteria are applied again, so an activity hidden as a duplicate since
    tss_candidate_ids_from read the ids is left alone - as backend_java's
    ActivityRepository.findRecomputeCandidatesAfterIn."""
    from athletes import rebuild_lock

    rebuild_lock.acquire(athlete.id)
    updated = 0
    for activity in (
        _tss_candidates_from(athlete, start, fallback_before=fallback_before)
        .filter(pk__in=activity_ids)
        .order_by("start_date")
    ):
        if rerate_activity(activity, athlete):
            updated += 1
    return updated


def threshold_fields_affected_by_demoted_duplicate(demoted_activity_id: str, sport: str) -> list[str]:
    """Which threshold fields need rebuilding after ``demoted_activity_id`` became a duplicate:
    only those its sport can define, and only where it is currently a *measured* ledger source.
    A duplicate that never defined a threshold can't change any window's winner (a newly
    ingested activity that is itself the demoted side was already excluded from the ledger by the
    duplicate filter), so nothing needs rebuilding."""
    candidates = [field for field, field_sport in FIELD_SPORT.items() if field_sport == sport]
    if not candidates:
        return []
    return list(
        ThresholdHistory.objects.filter(source_activity_id=demoted_activity_id, kind="measured", field__in=candidates)
        .values_list("field", flat=True)
        .distinct()
    )


def compute_edwards_trimp(athlete: User, heartrate_series: Sequence[float | None]) -> float | None:
    """Edwards' TRIMP: sum over HR zones of (minutes in zone * zone number 1-5). Chosen
    over Banister's original formula because it needs no resting-HR baseline - it reuses
    the same HR zone set already computed for hrTSS.
    """
    zone_set = get_or_create_zone_set(athlete, "heart_rate")
    zones_seconds = compute_time_in_zone_seconds(athlete, heartrate_series)
    if not zones_seconds:
        return None
    trimp = 0.0
    for zone_number, zone in enumerate(zone_set.zones, start=1):
        seconds = zones_seconds.get(zone["name"], 0)
        trimp += (seconds / 60) * zone_number
    return round(trimp, 1)


KJ_PER_KCAL = 4.184


def compute_calories(power_series: Sequence[float | None], moving_time_seconds: int) -> int | None:
    """Power-based estimate only: work_kJ / 0.24 (a standard cycling efficiency
    approximation) converts mechanical work into metabolic energy expenditure, still in
    kJ - dividing by KJ_PER_KCAL converts that into kcal. Deliberately not falling back
    to an HR-based estimate for power-less activities, which would be a much rougher
    guess.
    """
    avg_power = _mean(power_series)
    if avg_power is None:
        return None
    work_kj = avg_power * moving_time_seconds / 1000
    metabolic_kj = work_kj / 0.24
    return round(metabolic_kj / KJ_PER_KCAL)


def backfill_extended_stats(activity: Activity, athlete: User, avg_left_balance_pct: float | None = None) -> list[str]:
    """Backfills avg/max power, avg/max HR, cadence, max speed, elevation (min/max/ascent/
    descent), calories, TRIMP, and (run only) air temp/humidity for `activity` from its stored
    per-second Record rows, rather than re-parsing the original upload file. Shared by the
    per-activity and per-athlete recompute-stats endpoints, and (issue #525) by
    activities.activity_post_processing's merge/ingest orchestration. Mutates `activity` in
    place and returns the field names that changed; the caller is responsible for saving.

    avg_left_balance_pct can NOT be backfilled from stored Record rows: the FIT
    left_right_balance field is deliberately never persisted per-sample (the UI only shows one
    aggregate split, not a stream - see uploads/parsers/fit.py's _left_balance_pct), so it's
    simply unrecoverable for anything not re-ingested from the original file. A caller that has
    it fresh from a parse (ingest only) passes it here; every other caller omits it and the
    field is left untouched, same as before this parameter existed.
    """
    records = list(
        activity.records.order_by("t").values(
            "power",
            "cadence",
            "speed",
            "altitude",
            "heartrate",
            "hr_excluded",
            "air_temp",
            "humidity",
            "heat_strain",
            "core_temp",
            "skin_temp",
        )
    )

    power_series = sanitize_power((r["power"] for r in records), activity.sport, athlete.max_running_power_watts)
    if activity.sport == "run" and not activity.matches_running_power_preference(athlete):
        # This run's stored power came from the source the athlete currently excludes -
        # max_power/calories below must not be derived from it, same reasoning as
        # compute_tss's own gate.
        power_series = [None] * len(power_series)
    cadence_series = [r["cadence"] for r in records]
    speed_series = [r["speed"] for r in records]
    altitude_series = [r["altitude"] for r in records]
    hr_series = [None if r["hr_excluded"] else r["heartrate"] for r in records]

    update_fields = []

    max_power = _max(power_series)
    if max_power is not None:
        activity.max_power = round(max_power)
        update_fields.append("max_power")

    avg_power = _mean(power_series)
    if avg_power is not None:
        activity.avg_power = round(avg_power)
        update_fields.append("avg_power")
    norm_power = compute_normalized_power(power_series) if any(p is not None for p in power_series) else None
    if norm_power is not None:
        activity.norm_power = round(norm_power)
        update_fields.append("norm_power")

    # Issue #525: unlike the fields above, avg_hr/max_hr were never backfilled here even though
    # Record.heartrate is stored (merging a heartrate stream onto an activity previously never
    # updated them) - closed as part of unifying this function with the ingest-time computation,
    # which has always set these two.
    avg_hr = _mean(hr_series)
    max_hr = _max(hr_series)
    if avg_hr is not None:
        activity.avg_hr = round(avg_hr)
        update_fields.append("avg_hr")
    if max_hr is not None:
        activity.max_hr = max_hr
        update_fields.append("max_hr")

    if avg_left_balance_pct is not None:
        activity.avg_left_balance_pct = avg_left_balance_pct
        update_fields.append("avg_left_balance_pct")

    # Its own table, not an Activity field - no update_fields entry needed. power_series is
    # already gated for running-power-source exclusion above (line ~958), same series NP just used.
    rebuild_histogram(activity, power_series, hr_series)

    # intensity + tss together, via the same shared helper ingest and "Recompute TSS" use - so
    # this backfill path can't drift out of sync with either of them again (issue #481: this
    # used to update intensity but never tss).
    if rate_activity(activity, athlete, power_series, hr_series):
        update_fields.extend(["intensity", "tss"])

    if any(c is not None for c in cadence_series):
        avg_cadence = _mean(cadence_series)
        max_cadence = _max(cadence_series)
        activity.avg_cadence = round(avg_cadence) if avg_cadence is not None else None
        activity.max_cadence = round(max_cadence) if max_cadence is not None else None
        update_fields.extend(["avg_cadence", "max_cadence"])

    max_speed_ms = _max(speed_series)
    if max_speed_ms is not None:
        activity.max_speed = round(max_speed_ms * 3.6, 1)
        update_fields.append("max_speed")

    if any(a is not None for a in altitude_series):
        elevation_min = _min(altitude_series)
        elevation_max = _max(altitude_series)
        activity.elevation_min = round(elevation_min) if elevation_min is not None else None
        activity.elevation_max = round(elevation_max) if elevation_max is not None else None
        activity.ascent = _total_ascent([{"altitude": a} for a in altitude_series])
        activity.total_descent = _total_descent([{"altitude": a} for a in altitude_series])
        update_fields.extend(["elevation_min", "elevation_max", "ascent", "total_descent"])

    calories = compute_calories(power_series, activity.moving_time)
    if calories is not None:
        activity.calories = calories
        update_fields.append("calories")

    trimp = compute_edwards_trimp(athlete, hr_series)
    if trimp is not None:
        activity.trimp = trimp
        update_fields.append("trimp")

    # Stryd-derived, run only - same scope _ingest_activity's ingest-time computation uses.
    # Checked against the *raw* series (not sanitized) so a 0/0-fallback activity - where
    # sanitizing removes every sample - is recognized as "had data, now corrected to null"
    # rather than silently skipped and left showing its stale 0/0.
    if activity.sport == "run":
        raw_air_temp_series = [r["air_temp"] for r in records]
        raw_humidity_series = [r["humidity"] for r in records]
        air_temp_series, humidity_series = _sanitize_environment_samples(raw_air_temp_series, raw_humidity_series)
        if any(v is not None for v in raw_air_temp_series):
            avg_air_temp = _mean(air_temp_series)
            activity.avg_air_temp = round(avg_air_temp, 1) if avg_air_temp is not None else None
            update_fields.append("avg_air_temp")
        if any(v is not None for v in raw_humidity_series):
            avg_humidity = _mean(humidity_series)
            activity.avg_humidity = round(avg_humidity) if avg_humidity is not None else None
            update_fields.append("avg_humidity")

    _set_avg_max_field(activity, update_fields, [r["heat_strain"] for r in records], "heat_strain")
    _set_avg_max_field(activity, update_fields, [r["core_temp"] for r in records], "core_temp")
    _set_avg_max_field(activity, update_fields, [r["skin_temp"] for r in records], "skin_temp")

    return update_fields


def training_effect_label(aerobic_training_effect: float | None) -> str:
    """Maps Garmin's 0.0-5.0 aerobic training effect to its benefit label.

    Per Garmin's documented scale: 0.0-0.9 No Benefit, 1.0-1.9 Minor Benefit,
    2.0-2.9 Maintaining, 3.0-3.9 Improving, 4.0-4.9 Highly Improving, 5.0
    Overreaching.
    """
    if aerobic_training_effect is None:
        return ""
    if aerobic_training_effect < 1.0:
        return "No Benefit"
    if aerobic_training_effect < 2.0:
        return "Minor Benefit"
    if aerobic_training_effect < 3.0:
        return "Maintaining"
    if aerobic_training_effect < 4.0:
        return "Improving"
    if aerobic_training_effect < 5.0:
        return "Highly Improving"
    return "Overreaching"


def _write_duration_curves(
    activity: Activity,
    power_series: Sequence[float | None],
    hr_series: Sequence[float | None],
    hr_excluded: Sequence[bool] | None = None,
) -> None:
    n = len(power_series)
    if any(p is not None for p in power_series):
        points = compute_duration_curve(power_series, POWER_CURVE_DURATIONS)
        if points:
            DurationCurve.objects.update_or_create(
                activity=activity, metric="power", defaults={"extends_to": n, "points": points}
            )
    points = (
        compute_duration_curve(hr_series, HR_CURVE_DURATIONS, hr_excluded)
        if any(h is not None for h in hr_series)
        else {}
    )
    if points:
        DurationCurve.objects.update_or_create(
            activity=activity, metric="heartrate", defaults={"extends_to": n, "points": points}
        )
    else:
        # No HR left to rate (e.g. every window touches an excluded second): drop a stale row.
        DurationCurve.objects.filter(activity=activity, metric="heartrate").delete()


def _trim_kind_window(athlete_id: str, kind: str, window: str, lower_is_better: bool, top_n: int) -> None:
    """Deletes (not just hides) anything outside the athlete's top N for this kind/window in
    EVERY period it tracks - a row survives if it's in the top N all-time, OR in the top N of
    any cutoff in BEST_EFFORT_TRIM_PERIOD_DAYS (as of today, not the activity's own date - this
    keeps a rolling "last 28 days" window rolling even when replaying old activities during a
    recompute). This is why the Best Efforts screen's period filters can show a recent effort
    that isn't an all-time record: it only needs to be a record within ITS OWN period.

    Storage is still bounded, just not to a single top_n anymore: at most
    top_n * (len(BEST_EFFORT_TRIM_PERIOD_DAYS) + 1) rows per (athlete, kind, window), and
    typically far fewer since the periods overlap and mostly keep the same rows.
    """
    if top_n == 0:
        return
    # issue #498: a duplicate-sourced row is excluded here too, not just from the read-side
    # listing queries - otherwise it could rank ahead of and evict a genuinely different
    # activity's row from the top-N, since both are dupes of the exact same ride and so always
    # carry nearly identical values. Left un-deleted rather than filtered out of existence: same
    # "keep the hidden copy, don't delete it" reversibility the activity row itself gets.
    qs = BestEffort.objects.filter(
        athlete_id=athlete_id, kind=kind, window=window, activity__primary_activity__isnull=True
    )
    order = "value" if lower_is_better else "-value"
    ranked = list(qs.order_by(order).values_list("id", "date"))
    if len(ranked) <= top_n:
        return

    keeper_ids: set[int] = {row_id for row_id, _row_date in ranked[:top_n]}
    today = timezone.now().date()
    for days in BEST_EFFORT_TRIM_PERIOD_DAYS:
        cutoff = today - timedelta(days=days)
        kept_in_period = 0
        for row_id, row_date in ranked:
            if row_date < cutoff:
                continue
            keeper_ids.add(row_id)
            kept_in_period += 1
            if kept_in_period == top_n:
                break

    qs.exclude(id__in=keeper_ids).delete()


def _update_power_best_efforts(
    activity: Activity, athlete: User, kind: str, power_series: Sequence[float | None]
) -> None:
    values = [p if p is not None else 0 for p in power_series]
    top_n = athlete.best_effort_top_n_for_kind(kind)
    for window_label, seconds in POWER_BEST_EFFORT_WINDOWS:
        if seconds > len(values):
            continue
        best_avg = _sliding_window_best_avg(values, seconds)
        if best_avg is None:
            continue
        BestEffort.objects.update_or_create(
            athlete=athlete,
            kind=kind,
            window=window_label,
            activity=activity,
            defaults={
                "value": round(best_avg, 1),
                "unit": "watts",
                "date": activity.start_date.date(),
            },
        )
        _trim_kind_window(athlete.id, kind, window_label, False, top_n)


def _update_hr_best_efforts(
    activity: Activity,
    athlete: User,
    kind: str,
    hr_series: Sequence[float | None],
    hr_excluded: Sequence[bool] | None = None,
) -> None:
    values = [h if h is not None else 0 for h in hr_series]
    top_n = athlete.best_effort_top_n_for_kind(kind)
    for window_label, seconds in HR_BEST_EFFORT_WINDOWS:
        if seconds > len(values):
            continue
        best_avg = _sliding_window_best_avg(values, seconds, hr_excluded)
        if best_avg is None:
            # Every window touches an excluded second: drop a stale effort from before the repair.
            BestEffort.objects.filter(athlete=athlete, kind=kind, window=window_label, activity=activity).delete()
            continue
        BestEffort.objects.update_or_create(
            athlete=athlete,
            kind=kind,
            window=window_label,
            activity=activity,
            defaults={
                "value": round(best_avg, 1),
                "unit": "bpm",
                "date": activity.start_date.date(),
            },
        )
        _trim_kind_window(athlete.id, kind, window_label, False, top_n)


def _update_pace_best_efforts(
    activity: Activity, athlete: User, t_series: Sequence[int], distance_km_series: Sequence[float | None]
) -> None:
    top_n = athlete.best_effort_top_n_for_kind("running_pace")
    for label, target_km in PACE_BEST_EFFORT_DISTANCES_KM:
        pace_sec_per_km = _best_pace_seconds_per_km(t_series, distance_km_series, target_km)
        if pace_sec_per_km is None:
            continue
        BestEffort.objects.update_or_create(
            athlete=athlete,
            kind="running_pace",
            window=label,
            activity=activity,
            defaults={
                "value": round(pace_sec_per_km, 1),
                "unit": "sec_per_km",
                "date": activity.start_date.date(),
            },
        )
        _trim_kind_window(athlete.id, "running_pace", label, True, top_n)


def compute_kind_best_efforts(
    activity: Activity,
    athlete: User,
    kind: str,
    power_series: Sequence[float | None],
    t_series: Sequence[int],
    distance_km_series: Sequence[float | None],
    hr_series: Sequence[float | None] | None = None,
    hr_excluded: Sequence[bool] | None = None,
) -> None:
    if hr_series is None:
        hr_series = []
    has_hr = any(h is not None for h in hr_series) or bool(hr_excluded and any(hr_excluded))
    if kind == "cycling_power":
        if activity.sport == "bike" and athlete.ftp:
            _update_power_best_efforts(activity, athlete, "cycling_power", power_series)
    elif kind == "cycling_hr":
        if activity.sport == "bike" and has_hr:
            _update_hr_best_efforts(activity, athlete, "cycling_hr", hr_series, hr_excluded)
    elif kind == "running_power":
        if (
            activity.sport == "run"
            and athlete.critical_run_power
            and activity.matches_running_power_preference(athlete)
            and any(p for p in power_series)
        ):
            _update_power_best_efforts(activity, athlete, "running_power", power_series)
    elif kind == "running_pace":
        if activity.sport == "run":
            _update_pace_best_efforts(activity, athlete, t_series, distance_km_series)
    elif kind == "running_hr":
        if activity.sport == "run" and has_hr:
            _update_hr_best_efforts(activity, athlete, "running_hr", hr_series, hr_excluded)


def trim_best_efforts(athlete: User) -> None:
    """Trim existing records to the athlete's current per-kind top-N (see
    User.best_effort_top_n_for_kind) without re-reading activity data. Use this when a limit
    has decreased; _trim_kind_window already no-ops when its own top_n is 0, so a mix of some
    kinds unlimited and others capped trims exactly the capped ones."""
    for window_label, _ in HR_BEST_EFFORT_WINDOWS:
        _trim_kind_window(
            athlete.id, "cycling_hr", window_label, False, athlete.best_effort_top_n_for_kind("cycling_hr")
        )
        _trim_kind_window(
            athlete.id, "running_hr", window_label, False, athlete.best_effort_top_n_for_kind("running_hr")
        )
    for window_label, _ in POWER_BEST_EFFORT_WINDOWS:
        _trim_kind_window(
            athlete.id, "cycling_power", window_label, False, athlete.best_effort_top_n_for_kind("cycling_power")
        )
        _trim_kind_window(
            athlete.id, "running_power", window_label, False, athlete.best_effort_top_n_for_kind("running_power")
        )
    for label, _ in PACE_BEST_EFFORT_DISTANCES_KM:
        _trim_kind_window(athlete.id, "running_pace", label, True, athlete.best_effort_top_n_for_kind("running_pace"))


def update_best_efforts(
    activity: Activity,
    athlete: User,
    power_series: Sequence[float | None],
    t_series: Sequence[int],
    distance_km_series: Sequence[float | None],
    hr_series: Sequence[float | None] | None = None,
    hr_excluded: Sequence[bool] | None = None,
) -> None:
    if hr_series is None:
        hr_series = []
    has_hr = any(h is not None for h in hr_series) or bool(hr_excluded and any(hr_excluded))
    if activity.sport == "bike":
        if athlete.ftp:
            _update_power_best_efforts(activity, athlete, "cycling_power", power_series)
        if has_hr:
            _update_hr_best_efforts(activity, athlete, "cycling_hr", hr_series, hr_excluded)
    elif activity.sport == "run":
        if (
            athlete.critical_run_power
            and activity.matches_running_power_preference(athlete)
            and any(p for p in power_series)
        ):
            _update_power_best_efforts(activity, athlete, "running_power", power_series)
        _update_pace_best_efforts(activity, athlete, t_series, distance_km_series)
        if has_hr:
            _update_hr_best_efforts(activity, athlete, "running_hr", hr_series, hr_excluded)


def _resolve_workout_match_candidate(candidates: list[ScheduledWorkout], activity: Activity) -> ScheduledWorkout | None:
    """Picks which of several same-day, same-sport, still-planned candidates this activity
    actually belongs to. A single candidate needs no disambiguation - the common case, and the
    only one that existed before this function did. With more than one, ranks their workouts by
    correlation against the activity's actual power stream (rank_workouts_for_activity) and
    takes the best; if none of them produce a usable correlation (no power-scannable candidate,
    or the activity has no power data), leaves the ambiguity for a human rather than guessing -
    a silent wrong auto-match is worse than a visibly-unmatched pair, since the wrong guess looks
    resolved (tagged "Auto-matched") while an unmatched pair gets noticed.
    """
    if len(candidates) == 1:
        return candidates[0]

    candidate_ids = ", ".join(c.id for c in candidates)
    ranked = rank_workouts_for_activity([c.workout for c in candidates], activity)
    if not ranked:
        logger.warning(
            "Ambiguous workout match for activity %s: %d same-day/sport candidates (%s), none "
            "correlated - leaving unmatched for manual resolution.",
            activity.id,
            len(candidates),
            candidate_ids,
        )
        return None

    best_workout, correlation, _coverage, _implied_ftp = ranked[0]
    winner = next(c for c in candidates if c.workout_id == best_workout.id)
    logger.warning(
        "Ambiguous workout match for activity %s: %d same-day/sport candidates (%s), resolved "
        "to %s via correlation (r=%.3f).",
        activity.id,
        len(candidates),
        candidate_ids,
        winner.id,
        correlation,
    )
    return winner


def attempt_workout_match(activity: Activity, athlete: User) -> None:
    with transaction.atomic():
        candidates = list(
            ScheduledWorkout.objects.select_for_update()
            .filter(
                athlete=athlete,
                date=activity.start_date.date(),
                status="planned",
                activity__isnull=True,
                workout__sport=activity.sport,
            )
            .select_related("workout")
        )
        if not candidates:
            return
        candidate = _resolve_workout_match_candidate(candidates, activity)
        if candidate is None:
            return
        candidate.activity = activity
        candidate.status = "completed"
        candidate.save(update_fields=["activity", "status"])
    activity.workout = candidate.workout
    update_fields = ["workout"]
    apply_match_rename(activity, candidate.workout.name, athlete, update_fields)
    activity.save(update_fields=update_fields)
    # Auto-matched specifically marks a match the system made without a human confirming it -
    # kept local to this ingest-time path, not part of apply_match_side_effects (which also
    # runs when a human explicitly accepts a Scan-for-matches candidate).
    tag, _created = Tag.objects.get_or_create(athlete=athlete, name="Auto-matched", defaults={"origin": "auto"})
    ActivityTag.objects.get_or_create(activity=activity, tag=tag)
    apply_match_side_effects(activity, candidate.workout, athlete)
    fire_event("scheduled_workout.matched", athlete.id, ScheduledWorkoutSerializer(candidate).data)


def ingest_upload(upload: Upload) -> Activity:
    """Creates the activity (or activities) for an upload and runs the full derived-data
    pipeline. A multisport FIT file arrives from the parser parent-first; the parent is
    ingested without TSS/curves/best-efforts/workout-matching (its stream mixes sports),
    each leg is ingested in full and linked via parent_activity, and the parent's TSS is
    then set to the sum of its legs'. Returns the parent (or the sole activity).
    """
    try:
        parsed_activities = parse_file(default_storage.path(upload.stored_path), upload.filename)
    except NoActivityDataError as exc:
        raise UploadProcessingError("no_activity_data", str(exc)) from exc
    except Exception as exc:
        raise UploadProcessingError("corrupt_file", str(exc)) from exc

    if not parsed_activities or not parsed_activities[0]["samples"]:
        raise UploadProcessingError("empty_file", "No samples found in file.")

    athlete = upload.athlete
    multisport = parsed_activities[0]["sport"] == "multisport"
    # Issue #498: a batch upload resolves its on_overlap once at batch-creation time -
    # UploadBatch.on_overlap is never blank past that point. A single-file upload instead
    # carries its own optional on_overlap (blank unless the request set one), falling back to
    # the athlete's overlap_handling default when it didn't.
    overlap_mode = upload.batch.on_overlap if upload.batch_id else (upload.on_overlap or athlete.overlap_handling)

    from athletes.zones import first_measurements

    before = None if upload.batch_id else first_measurements(athlete)
    primary = _ingest_activity(
        upload, parsed_activities[0], athlete, parent=None, multisport=multisport, overlap_mode=overlap_mode
    )
    if multisport:
        children = [
            _ingest_activity(upload, parsed, athlete, parent=primary, multisport=True, overlap_mode=overlap_mode)
            for parsed in parsed_activities[1:]
        ]
        # The parent's training load is the sum of its legs' - computing TSS over the
        # mixed-sport stream directly would need a single threshold that doesn't exist.
        primary.tss = sum(child.tss or 0 for child in children)
        primary.save(update_fields=["tss"])
    if before is not None:
        rerate_first_measurements(athlete, before)
    return primary


def _ingest_activity(
    upload: Upload, parsed: dict, athlete: User, parent: Activity | None, multisport: bool, overlap_mode: str = "off"
) -> Activity:
    samples = parsed["samples"]
    laps = parsed.get("laps", [])
    sport = parsed["sport"]

    # Dropped here, before a Record row or the activity-level average is built from them,
    # rather than left for a later recompute to clean up - see
    # _sanitize_environment_samples's docstring for the failure mode.
    power_source = ""
    other_running_power_t_series: list[int] | None = None
    other_running_power_values: list[int | None] | None = None
    other_running_power_kind = ""
    if sport == "run":
        sanitized_air_temp, sanitized_humidity = _sanitize_environment_samples(
            [s.get("air_temp") for s in samples], [s.get("humidity") for s in samples]
        )
        samples = [
            {**s, "air_temp": sanitized_air_temp[i], "humidity": sanitized_humidity[i]} for i, s in enumerate(samples)
        ]
        # Issue #503 (phase 2): capture the *other* candidate before _select_running_power_source
        # collapses `samples` down to the preferred one below - the discarded key only still
        # exists here. Call site for the actual ActivitySource/ActivityStream creation is after
        # the Activity row is saved (an ActivitySource FK requires it to already exist).
        if parsed.get("source", "") == "fit":
            preference = athlete.running_power_source
            other_key = "power_stryd" if preference == "native" else "power"
            other_running_power_kind = "stryd" if preference == "native" else "native"
            other_running_power_t_series = [s["t"] for s in samples]
            other_running_power_values = [s.get(other_key) for s in samples]
        samples, power_source = _select_running_power_source(samples, parsed.get("source", ""), athlete)

    if multisport:
        # The shoe travels with the run/walk legs; the parent spans sports it wasn't worn for.
        wears_shoe = parent is not None and sport in ("run", "walk")
    else:
        wears_shoe = True

    activity = Activity.objects.create(
        athlete=athlete,
        sport=sport,
        environment=parsed["environment"],
        has_gps=parsed["has_gps"],
        name=f"{SPORT_LABELS.get(sport, 'Activity')} on {parsed['start_date']:%Y-%m-%d}",
        start_date=parsed["start_date"],
        source=parsed.get("source", ""),
        device=parsed.get("device", ""),
        moving_time=(moving_time := _moving_time(samples)),
        # Prefer the device's own wall-clock elapsed time (includes pauses) - falls back to
        # the record stream's own span when the file didn't carry one (GPX/TCX, or a FIT
        # with no session message at all) - see fit.py's _session_meta docstring.
        elapsed_seconds=parsed.get("elapsed_seconds") or moving_time,
        distance_km=_total_distance_km(samples, laps),
        distance_source=parsed.get("distance_source", "gps" if parsed["has_gps"] else "manual"),
        power_source=power_source,
        ascent=_total_ascent(samples),
        total_descent=_total_descent(samples),
        parent_activity=parent,
        # Upload-level metadata describes the session as a whole, so it lives on the
        # parent (or sole) activity rather than being duplicated onto each leg.
        start_weight_kg=upload.weight_before_kg if parent is None else None,
        end_weight_kg=upload.weight_after_kg if parent is None else None,
        fluids_ml=upload.fluids_ml if parent is None else None,
        shoe_id=upload.shoe_id if wears_shoe else None,
    )
    apply_shoe_change(None, activity.shoe_id, activity.distance_km)

    if other_running_power_t_series is not None:
        # Local import - activities.activity_source_service imports activity_post_processing,
        # which imports back from this module, so a top-level import here would be circular.
        # Same reasoning as overlap_detection.py's own local import of merge_service.
        from activities.activity_source_service import create_parse_time_running_power_source

        create_parse_time_running_power_source(
            activity, other_running_power_t_series, other_running_power_values, other_running_power_kind
        )

    Record.objects.bulk_create(
        [
            Record(
                activity=activity,
                t=s["t"],
                ts=activity.start_date + timedelta(seconds=s["t"]),
                power=sanitize_sample(s.get("power"), athlete.max_running_power_watts)
                if sport == "run"
                else s.get("power"),
                heartrate=s.get("heartrate"),
                cadence=s.get("cadence"),
                altitude=s.get("altitude"),
                lat=s.get("lat"),
                lng=s.get("lng"),
                speed=s.get("speed"),
                distance_km=s.get("distance_km"),
                air_temp=s.get("air_temp"),
                humidity=s.get("humidity"),
                skin_temp=s.get("skin_temp"),
                core_temp=s.get("core_temp"),
                heat_strain=s.get("heat_strain"),
            )
            for s in samples
        ],
        batch_size=5000,
    )

    Lap.objects.bulk_create(
        [
            Lap(
                activity=activity,
                index=lap["index"],
                duration=lap["duration"],
                distance_km=lap["distance_km"],
                avg_hr=lap.get("avg_hr"),
                avg_power=lap.get("avg_power"),
            )
            for lap in laps
        ]
    )

    # Issue #525: avg_left_balance_pct and the device-reported training-effect fields are the
    # only things here that are genuinely parse-time-only - unrecoverable from stored Record rows
    # afterward (see activity_post_processing.recompute_power_hr_and_decoupling's own docstring
    # for why). Computed directly from the in-memory samples/parsed dict and saved once here;
    # everything else below used to be duplicated inline in this function and is now the one
    # real implementation in activity_post_processing.process_new_activity, re-run from the
    # Record rows just bulk-created above instead.
    left_balance_series = [s.get("left_balance_pct") for s in samples]
    avg_left_balance_pct = None
    if any(v is not None for v in left_balance_series):
        avg_left_balance = _mean(left_balance_series)
        avg_left_balance_pct = round(avg_left_balance, 1) if avg_left_balance is not None else None

    aerobic_te = parsed.get("aerobic_training_effect")
    anaerobic_te = parsed.get("anaerobic_training_effect")
    if aerobic_te is not None or anaerobic_te is not None:
        activity.aerobic_training_effect = aerobic_te
        activity.anaerobic_training_effect = anaerobic_te
        activity.training_effect_label = training_effect_label(aerobic_te)
        activity.save(update_fields=["aerobic_training_effect", "anaerobic_training_effect", "training_effect_label"])

    # Local import - activities.activity_post_processing imports this module at the top level
    # (recompute_after_duplicate_change etc.), so a top-level import here would be circular. Same
    # reasoning as the running-power-source import above.
    from activities.activity_post_processing import process_new_activity

    # Unconditional, including for a multisport parent (the old step 7 above this used to skip
    # entirely for one): duration-curve/best-efforts already excludes multisport/transition
    # sport internally; decoupling (folded into recompute_power_hr_and_decoupling) excludes
    # anything but bike/run internally; workout-match and the threshold check are both provable
    # no-ops for sport "multisport" (no ScheduledWorkout or ThresholdHistory field is ever
    # defined for it); and whatever this sets on the parent's own tss/intensity is immediately
    # superseded by the sum-of-legs assignment in ingest_upload, right after this returns. A
    # multisport parent's own avg/max power, avg/max HR, histogram, etc - which it does need,
    # same as any other activity - come from this same call, same as everything else.
    process_new_activity(activity.id, avg_left_balance_pct)
    activity.refresh_from_db()

    # Issue #498: only ever meaningful for a single-activity upload in practice - a multisport
    # parent/leg is excluded inside the detection itself (see _is_multisport_linked there). At
    # most one pair is kept on the upload (see MAX_PAIRS_PER_ACTIVITY's own comment for why more
    # than one is already a rare edge case worth bounding, not fully reporting).
    overlaps = detect_and_resolve_overlap(activity, overlap_mode)
    if overlaps:
        upload.overlap_other_activity_id = overlaps[0]["other_activity_id"]
        upload.overlap_action = overlaps[0]["action"]
        upload.save(update_fields=["overlap_other_activity", "overlap_action"])
        # A duplicate auto-marked here can retroactively disqualify a best effort from the
        # threshold ledger just like a manual mark_duplicate does (see
        # recompute_after_duplicate_change). That rebuild is deliberately NOT run inline: it
        # replays the athlete's whole history and used to hold the upload in "processing" for
        # minutes. uploads/tasks.py's process_upload runs it (scoped) after the upload is marked
        # ready; for a batch child, _maybe_finalize_batch runs it once for the whole batch.

    return activity
