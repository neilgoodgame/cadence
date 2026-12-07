"""Issue #540 (phase 6) / #636 (part 1): GET .../streams/flags - one read-only endpoint in front of
several pure-computation detectors, with one request/response shape:

- contact_loss: field="power" -> dropout_detection; heartrate/cadence -> implausible_jump_detection
  (both need a reference to confirm anything, unchanged from #540).
- cadence_lock (heartrate): cadence_lock_detection - HR sitting at step rate.
- hr_model (heartrate, needs power): hr_model_detection - HR far from a power-driven prediction.
- spike (heartrate or power): spike_detection - Hampel filter plus a rate limit.
- all: every kind that applies to the field, merged into one list with kinds[] per segment.

cadence_lock, hr_model and spike are reference-free. When a reference stream is given, this module
applies one rule to all three: a segment the reference disagrees with is reference_confirmed; a
segment the reference *agrees* with is dropped (the primary was right after all); with no or too
little reference data the segment stays, unconfirmed.

Never persists - flags are always recomputed fresh. stream_patch_service.py (POST streams/patch)
calls back into this module for its `segments: "flagged"` case. Mirrors backend_java's
ActivityStreamFlagService - keep the two in sync.
"""

from dataclasses import asdict, dataclass, fields
from dataclasses import field as dataclass_field
from datetime import timedelta
from statistics import median
from typing import Any, Literal

from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from . import hr_model_detection, spike_detection
from .activity_source_service import PRIMARY_SOURCE_REF, load_field_series, validate_field
from .cadence_lock_detection import DEFAULT_MAX_GAP_S as LOCK_MAX_GAP_S
from .cadence_lock_detection import DEFAULT_MIN_DURATION_S as LOCK_MIN_DURATION_S
from .cadence_lock_detection import DEFAULT_TOLERANCE_BPM, detect_cadence_lock
from .dropout_detection import detect_dropouts
from .hr_model_detection import HrModel
from .implausible_jump_detection import detect_implausible_jumps
from .models import Activity

Kind = Literal["contact_loss", "cadence_lock", "hr_model", "spike", "all"]
KINDS = ("contact_loss", "cadence_lock", "hr_model", "spike", "all")
# Order kinds are listed in on a merged segment - contact_loss first, so when a run matches both
# contact_loss and spike (a 200+ bpm freeze is both) it reads as contact loss.
_KIND_ORDER = ("contact_loss", "cadence_lock", "hr_model", "spike")

# Reference rule for the reference-free kinds: the reference must cover at least this share of a
# segment to say anything, and "disagrees" means a median |primary - reference| above
# _REFERENCE_HR_DISAGREEMENT_BPM (heartrate) or _REFERENCE_POWER_RATIO x the reference's own
# median (power).
_REFERENCE_MIN_COVERAGE = 0.5
_REFERENCE_HR_DISAGREEMENT_BPM = 15.0
_REFERENCE_POWER_RATIO = 0.25

# Pooled-fit fallback for hr_model: the athlete's same-sport activities in this window before the
# target, at most this many.
_RECENT_WINDOW = timedelta(days=30)
_RECENT_MAX_ACTIVITIES = 10

# Step-rate lock only means anything on foot: on a bike, HR near 2 x crank cadence is ordinary.
_FOOT_SPORTS = ("run", "walk")

# kind="all": a spike within this many seconds of (or overlapping) a cadence_lock or hr_model
# segment is the edge of that artefact - the lock's release step, or the jump as it engages - so it
# extends that segment instead of being listed as a separate spike.
DEFAULT_SPIKE_ADJACENT_S = 10


@dataclass(frozen=True)
class FlagParams:
    """Every tunable detector threshold, echoed back on every response so a caller can see exactly
    what produced the segments. Optional overrides arrive as request params of the same names."""

    tolerance_bpm: float = DEFAULT_TOLERANCE_BPM
    lock_min_duration_s: int = LOCK_MIN_DURATION_S
    lock_max_gap_s: int = LOCK_MAX_GAP_S
    tau_s: int = hr_model_detection.DEFAULT_TAU_S
    residual_bpm: float = hr_model_detection.DEFAULT_RESIDUAL_BPM
    model_min_duration_s: int = hr_model_detection.DEFAULT_MIN_DURATION_S
    model_max_gap_s: int = hr_model_detection.DEFAULT_MAX_GAP_S
    window_s: int = spike_detection.DEFAULT_WINDOW_S
    n_sigma: float = spike_detection.DEFAULT_N_SIGMA
    max_rate_bpm_per_s: float = spike_detection.DEFAULT_MAX_RATE_BPM_PER_S
    spike_adjacent_s: int = DEFAULT_SPIKE_ADJACENT_S


PARAM_NAMES = tuple(f.name for f in fields(FlagParams))

# Inclusive (min, max) for each override.
_PARAM_RANGES: dict[str, tuple[float, float]] = {
    "tolerance_bpm": (0.5, 20),
    "lock_min_duration_s": (10, 3600),
    "lock_max_gap_s": (0, 300),
    "tau_s": (10, 180),
    "residual_bpm": (3, 60),
    "model_min_duration_s": (5, 3600),
    "model_max_gap_s": (0, 300),
    "window_s": (5, 61),
    "n_sigma": (1, 10),
    "max_rate_bpm_per_s": (1, 30),
    "spike_adjacent_s": (0, 300),
}


def build_params(overrides: dict[str, Any] | None) -> FlagParams:
    """Validates and applies overrides (strings from a query string, or numbers from MCP); keys
    that are absent or None keep their defaults. An even window_s is rounded up to odd so the
    Hampel window stays centred."""
    values: dict[str, Any] = {}
    for f in fields(FlagParams):
        raw = (overrides or {}).get(f.name)
        if raw is None or raw == "":
            continue
        cast = int if f.type in (int, "int") else float
        try:
            value = cast(raw)
        except (TypeError, ValueError):
            raise ValidationError({f.name: f"{f.name} must be a number."}) from None
        low, high = _PARAM_RANGES[f.name]
        if not low <= value <= high:
            raise ValidationError({f.name: f"{f.name} must be between {low:g} and {high:g}."})
        values[f.name] = value
    if values.get("window_s", 1) % 2 == 0:
        values["window_s"] += 1
    return FlagParams(**values)


@dataclass(frozen=True)
class FlagSegment:
    """One flagged [start_t, end_t] inclusive span, normalized from whichever detector produced it
    - the one shape stream_patch_service.py and the REST response both deal in. kinds lists every
    detector that flagged (part of) it; multiplier is the step-rate multiplier for a cadence lock.
    reference_confirmed is always True for contact_loss (its detectors drop anything they can't
    confirm); for the reference-free kinds see the module docstring."""

    start_t: int
    end_t: int
    reference_confirmed: bool
    kinds: tuple[str, ...] = ()
    multiplier: int | None = None


@dataclass(frozen=True)
class StreamFlagsResult:
    field: str
    kind: Kind
    segments: list[FlagSegment]
    params: FlagParams = dataclass_field(default_factory=FlagParams)
    model: HrModel | None = None
    skipped: tuple[str, ...] = ()  # kinds kind="all" couldn't run (e.g. hr_model with no power)


class _Streams:
    """Lazily loaded series for one request, so kind="all" reads each stream once."""

    def __init__(self, activity: Activity, reference_ref: str | None):
        self.activity = activity
        self.reference_ref = reference_ref
        self._cache: dict[tuple[str, str], dict[int, int]] = {}

    def primary(self, field: str) -> dict[int, int]:
        return self._load(field, PRIMARY_SOURCE_REF)

    def reference(self, field: str) -> dict[int, int] | None:
        return self._load(field, self.reference_ref) if self.reference_ref else None

    def _load(self, field: str, ref: str) -> dict[int, int]:
        if (field, ref) not in self._cache:
            self._cache[(field, ref)] = load_field_series(self.activity, field, ref)
        return self._cache[(field, ref)]


def _contact_loss_segments(streams: _Streams, field: str) -> list[FlagSegment]:
    validate_field(field)
    primary = streams.primary(field)
    reference_series = streams.reference(field)
    kinds = ("contact_loss",)

    if field == "power":
        # Same single-stream fallback activity_source_service._detect_power_dropouts already
        # uses: cadence is only loaded when there's no reference to confirm against.
        cadence_series = streams.primary("cadence") if reference_series is None else None
        _, runs = detect_dropouts(primary, reference_series, cadence_series)
        return [FlagSegment(run.start_t, run.start_t + run.length - 1, True, kinds) for run in runs]

    _, jump_runs = detect_implausible_jumps(primary, field, reference_series)
    return [FlagSegment(run.start_t, run.start_t + run.length - 1, True, kinds) for run in jump_runs]


def _require_field(kind: str, field: str, allowed: tuple[str, ...]) -> None:
    if field not in allowed:
        quoted = " or ".join(f"'{f}'" for f in allowed)
        raise ValidationError({"field": f"kind={kind} only supports field={quoted}."})


def _apply_reference(segments: list[FlagSegment], streams: _Streams, field: str) -> list[FlagSegment]:
    reference = streams.reference(field)
    if reference is None:
        return segments
    primary = streams.primary(field)
    kept = []
    for segment in segments:
        ts = [t for t in range(segment.start_t, segment.end_t + 1) if t in primary and t in reference]
        if len(ts) < _REFERENCE_MIN_COVERAGE * (segment.end_t - segment.start_t + 1):
            kept.append(segment)  # too little reference to judge: keep, unconfirmed
            continue
        difference = median(abs(primary[t] - reference[t]) for t in ts)
        if field == "heartrate":
            threshold = _REFERENCE_HR_DISAGREEMENT_BPM
        else:
            threshold = _REFERENCE_POWER_RATIO * median(reference[t] for t in ts)
        if difference > threshold:
            kept.append(FlagSegment(segment.start_t, segment.end_t, True, segment.kinds, segment.multiplier))
        # else: the reference agrees with the primary - not an artefact, dropped
    return kept


def _cadence_lock_segments(streams: _Streams, field: str, params: FlagParams) -> list[FlagSegment]:
    _require_field("cadence_lock", field, ("heartrate",))
    if streams.activity.sport not in _FOOT_SPORTS:
        return []
    runs = detect_cadence_lock(
        streams.primary("heartrate"),
        streams.primary("cadence"),
        params.tolerance_bpm,
        params.lock_min_duration_s,
        params.lock_max_gap_s,
    )
    segments = [FlagSegment(r.start_t, r.end_t, False, ("cadence_lock",), r.multiplier) for r in runs]
    return _apply_reference(segments, streams, "heartrate")


def _threshold_power(activity: Activity) -> float | None:
    athlete = activity.athlete
    value = athlete.critical_run_power if activity.sport == "run" else athlete.ftp
    return float(value) if value else None


def _spike_segments(streams: _Streams, field: str, params: FlagParams) -> list[FlagSegment]:
    _require_field("spike", field, spike_detection.SUPPORTED_FIELDS)
    power = streams.primary("power")
    runs = spike_detection.detect_spikes(
        streams.primary(field),
        field,
        power=power or None,
        threshold_power=_threshold_power(streams.activity) if field == "power" else None,
        window_s=params.window_s,
        n_sigma=params.n_sigma,
        max_rate_bpm_per_s=params.max_rate_bpm_per_s,
    )
    segments = [FlagSegment(r.start_t, r.end_t, False, ("spike",)) for r in runs]
    return _apply_reference(segments, streams, field)


def _recent_series(activity: Activity) -> list[tuple[dict[int, int], dict[int, int]]]:
    recent = (
        Activity.objects.filter(
            athlete_id=activity.athlete_id,
            sport=activity.sport,
            start_date__gte=activity.start_date - _RECENT_WINDOW,
            start_date__lt=activity.start_date,
            primary_activity__isnull=True,
        )
        .exclude(pk=activity.primary_activity_id)
        .order_by("-start_date")[:_RECENT_MAX_ACTIVITIES]
    )
    series = []
    for other in recent:
        hr = load_field_series(other, "heartrate", PRIMARY_SOURCE_REF)
        power = load_field_series(other, "power", PRIMARY_SOURCE_REF)
        if hr and power:
            series.append((hr, power))
    return series


def _fit_hr_model(streams: _Streams, params: FlagParams) -> HrModel | None:
    """The activity's own fit when it's trustworthy, else a pooled fit on recent activities when
    that is, else None. Seconds already flagged as a lock or a spike are left out of the fit."""
    hr, power = streams.primary("heartrate"), streams.primary("power")
    exclude: set[int] = set()
    for segment in _cadence_lock_segments(streams, "heartrate", params) + _spike_segments(streams, "heartrate", params):
        exclude.update(range(segment.start_t, segment.end_t + 1))

    own = hr_model_detection.fit_activity(hr, power, exclude, params.tau_s, params.residual_bpm)
    if hr_model_detection.is_trustworthy(own, params.residual_bpm):
        return own
    pooled = hr_model_detection.fit_pooled(_recent_series(streams.activity), hr, power, exclude, params.tau_s)
    return pooled if hr_model_detection.is_trustworthy(pooled, params.residual_bpm) else None


def fit_hr_model_for(activity: Activity, params: FlagParams) -> HrModel | None:
    """The trusted HR-from-power model for activity, or None when it has no power stream, is a
    multisport session (one fit can't span several sports), or no fit is trustworthy. Used by
    stream_repair_proposal, which fills a flagged stretch from the model's prediction."""
    streams = _Streams(activity, None)
    if activity.sport == "multisport" or not streams.primary("power") or not streams.primary("heartrate"):
        return None
    return _fit_hr_model(streams, params)


def _hr_model_segments(streams: _Streams, field: str, params: FlagParams) -> tuple[list[FlagSegment], HrModel | None]:
    _require_field("hr_model", field, ("heartrate",))
    if streams.activity.sport == "multisport":
        return [], None  # one fit can't span several sports; the legs are checked on their own
    if not streams.primary("power"):
        raise ValidationError({"kind": "kind=hr_model needs a power stream on this activity."})
    model = _fit_hr_model(streams, params)
    if model is None:
        return [], None
    runs = hr_model_detection.detect_model_residuals(
        streams.primary("heartrate"),
        streams.primary("power"),
        model,
        params.residual_bpm,
        params.model_min_duration_s,
        params.model_max_gap_s,
    )
    segments = [FlagSegment(r.start_t, r.end_t, False, ("hr_model",)) for r in runs]
    return _apply_reference(segments, streams, "heartrate"), model


def merge_segments(segments: list[FlagSegment]) -> list[FlagSegment]:
    """Overlapping or touching segments merge into one: kinds unioned in _KIND_ORDER, confirmed
    only if every part was, multiplier kept from whichever part had one."""
    merged: list[FlagSegment] = []
    for segment in sorted(segments, key=lambda s: (s.start_t, s.end_t)):
        if merged and segment.start_t <= merged[-1].end_t + 1:
            last = merged[-1]
            kinds = set(last.kinds) | set(segment.kinds)
            merged[-1] = FlagSegment(
                last.start_t,
                max(last.end_t, segment.end_t),
                last.reference_confirmed and segment.reference_confirmed,
                tuple(k for k in _KIND_ORDER if k in kinds),
                last.multiplier if last.multiplier is not None else segment.multiplier,
            )
        else:
            merged.append(segment)
    return merged


def _absorb_adjacent_spikes(
    long_segments: list[FlagSegment], spikes: list[FlagSegment], adjacent_s: int
) -> tuple[list[FlagSegment], list[FlagSegment]]:
    """Folds each spike that overlaps or lies within adjacent_s seconds of a long (cadence_lock /
    hr_model) segment into the nearest such segment, widening it; returns (long, remaining spikes)."""
    widened = list(long_segments)
    remaining = []
    for spike in spikes:
        best, best_gap = None, None
        for i, seg in enumerate(widened):
            gap = max(spike.start_t - seg.end_t - 1, seg.start_t - spike.end_t - 1, 0)
            if gap <= adjacent_s and (best_gap is None or gap < best_gap):
                best, best_gap = i, gap
        if best is None:
            remaining.append(spike)
            continue
        seg = widened[best]
        widened[best] = FlagSegment(
            min(seg.start_t, spike.start_t),
            max(seg.end_t, spike.end_t),
            # Widening with an unconfirmed spike leaves the whole segment unconfirmed; a spike
            # already inside the segment adds nothing to it.
            seg.reference_confirmed
            and (spike.reference_confirmed or (seg.start_t <= spike.start_t and spike.end_t <= seg.end_t)),
            seg.kinds,
            seg.multiplier,
        )
    return widened, remaining


def _all_segments(streams: _Streams, field: str, params: FlagParams) -> tuple[list[FlagSegment], HrModel | None, tuple]:
    validate_field(field)
    contact_loss = _contact_loss_segments(streams, field)
    long_segments: list[FlagSegment] = []
    model = None
    skipped: list[str] = []
    if field == "heartrate":
        if streams.activity.sport in _FOOT_SPORTS:
            long_segments += _cadence_lock_segments(streams, field, params)
        else:
            skipped.append("cadence_lock")
        if streams.primary("power"):
            model_segments, model = _hr_model_segments(streams, field, params)
            long_segments += model_segments
            if model is None:
                skipped.append("hr_model")
        else:
            skipped.append("hr_model")
    spikes = _spike_segments(streams, field, params) if field in spike_detection.SUPPORTED_FIELDS else []
    long_segments, spikes = _absorb_adjacent_spikes(long_segments, spikes, params.spike_adjacent_s)
    return merge_segments(contact_loss + long_segments + spikes), model, tuple(skipped)


def detect_stream_flags(
    activity_id: str,
    field: str,
    kind: str,
    reference: str | None,
    params: dict[str, Any] | FlagParams | None = None,
) -> StreamFlagsResult:
    """kind="contact_loss": field "power"/"heartrate"/"cadence". "cadence_lock"/"hr_model":
    field "heartrate". "spike": "heartrate"/"power". "all": any valid field. reference, when given,
    is a source ref ("primary" or a real ActivitySource id) - the corroborating stream; omitting it
    is allowed (weaker evidence). params overrides FlagParams' defaults."""
    if kind not in KINDS:
        raise ValidationError({"kind": f"kind must be one of {', '.join(KINDS)}."})
    flag_params = params if isinstance(params, FlagParams) else build_params(params)
    if reference == PRIMARY_SOURCE_REF and kind != "contact_loss":
        # A stream compared with itself always agrees, which would drop every segment.
        raise ValidationError({"reference": f"kind={kind} needs a reference other than 'primary'."})
    activity = get_object_or_404(Activity, pk=activity_id)
    streams = _Streams(activity, reference)
    model = None
    skipped: tuple[str, ...] = ()
    if kind == "contact_loss":
        segments = _contact_loss_segments(streams, field)
    elif kind == "cadence_lock":
        segments = _cadence_lock_segments(streams, field, flag_params)
        if activity.sport not in _FOOT_SPORTS:
            skipped = ("cadence_lock",)
    elif kind == "hr_model":
        segments, model = _hr_model_segments(streams, field, flag_params)
        if model is None:
            skipped = ("hr_model",)
    elif kind == "spike":
        segments = _spike_segments(streams, field, flag_params)
    else:
        segments, model, skipped = _all_segments(streams, field, flag_params)
    return StreamFlagsResult(field, kind, segments, flag_params, model, skipped)


def stream_flags_response(result: StreamFlagsResult) -> dict:
    return {
        "field": result.field,
        "kind": result.kind,
        "segments": [
            {
                "start_t": s.start_t,
                "end_t": s.end_t,
                "reference_confirmed": s.reference_confirmed,
                "kinds": list(s.kinds),
                "multiplier": s.multiplier,
            }
            for s in result.segments
        ],
        "params": asdict(result.params),
        "model": asdict(result.model) if result.model else None,
        "skipped": list(result.skipped),
    }
