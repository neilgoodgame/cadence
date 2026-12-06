"""Issue #636 (part 2): proposes replacement values for flagged stretches of a heart rate or power
stream, so the athlete can review exactly what would be written before anything is. Read-only:
nothing is persisted. Part 3's apply step calls propose() again server-side with the same inputs,
so what was reviewed is what gets written.

Fill methods:
- interpolate: a straight line between the trusted values just outside each end of the stretch.
- model: the heart rate predicted from power (hr_model_detection's fit), shifted so it meets the
  trusted values at both ends without a step.
- auto: interpolate for stretches shorter than interpolate_max_s, model for longer ones, falling
  back to interpolate when there is no usable model.

propose() is pure ({t: value} series in, proposals out) so it can be tested without the DB.
Mirrors backend_java's ActivityStreamRepairProposalService - keep the two in sync."""

from bisect import bisect_left, bisect_right
from dataclasses import asdict, dataclass
from statistics import median
from typing import Any, Literal

from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from .activity_source_service import PRIMARY_SOURCE_REF, load_field_series
from .hr_model_detection import HrModel, smooth_power
from .models import Activity
from .stream_flag_service import FlagParams, build_params, detect_stream_flags, fit_hr_model_for
from .stream_patch_service import _reject_overlap, _validate_segments

Method = Literal["auto", "interpolate", "model"]
METHODS = ("auto", "interpolate", "model")
FIELDS = ("heartrate", "power")

DEFAULT_INTERPOLATE_MAX_S = 30
# Trusted seconds each anchor is the median of; a stretch at the very start or end of the stream
# has only one side, so that side uses more seconds.
_ANCHOR_SECONDS = 5
_ONE_SIDED_ANCHOR_SECONDS = 10
# Plausible bounds for a filled value.
_HR_FLOOR = 40
_HR_CEILING = 210
_POWER_FTP_MULTIPLE = 2.5


@dataclass(frozen=True)
class SegmentProposal:
    start_t: int
    end_t: int  # inclusive
    method_used: str  # "interpolate" or "model"
    fallback: str | None  # why method_used isn't what was asked for: "no_power" or "no_model"
    anchor_left: float | None
    anchor_right: float | None
    t: list[int]
    original: list[int | None]
    proposed: list[int]
    mean_delta: float | None  # mean(proposed - original) over seconds that had an original value
    max_abs_delta: int | None


@dataclass(frozen=True)
class RepairProposal:
    field: str
    method: str
    model: HrModel | None
    segments: list[SegmentProposal]


def _anchors(series: dict[int, int], flagged: set[int], start: int, end: int) -> tuple[float | None, float | None]:
    """Median of the trusted (unflagged, present) seconds just outside each end."""
    trusted = sorted(t for t in series if t not in flagged)
    left_i, right_i = bisect_left(trusted, start), bisect_right(trusted, end)
    left, right = trusted[:left_i], trusted[right_i:]
    left_n = _ANCHOR_SECONDS if right else _ONE_SIDED_ANCHOR_SECONDS
    right_n = _ANCHOR_SECONDS if left else _ONE_SIDED_ANCHOR_SECONDS
    left_value = median(series[t] for t in left[-left_n:]) if left else None
    right_value = median(series[t] for t in right[:right_n]) if right else None
    return left_value, right_value


def _interpolate(start: int, end: int, left: float | None, right: float | None) -> list[float]:
    n = end - start + 1
    if left is None or right is None:
        return [float(right if left is None else left)] * n  # one-sided: hold flat
    # The anchors sit one second outside the stretch, so a stretch of n seconds is n + 1 steps wide.
    return [left + (right - left) * (i + 1) / (n + 1) for i in range(n)]


def _model_fill(
    start: int,
    end: int,
    left: float | None,
    right: float | None,
    model: HrModel,
    smoothed: dict[int, float],
) -> list[float] | None:
    """The model's prediction, shifted by the gap between each anchor and the prediction beside it
    (blended across the stretch), so the fill is continuous with the real data. None when power
    doesn't cover the stretch."""
    needed = range(start - (1 if left is not None else 0), end + (2 if right is not None else 1))
    if any(t not in smoothed for t in needed):
        return None

    def predicted(t: int) -> float:
        return model.predict(smoothed[t], t)

    shift_left = None if left is None else left - predicted(start - 1)
    shift_right = None if right is None else right - predicted(end + 1)
    n = end - start + 1
    out = []
    for i, t in enumerate(range(start, end + 1)):
        if shift_left is None or shift_right is None:
            shift = shift_left if shift_right is None else shift_right
        else:
            shift = shift_left + (shift_right - shift_left) * (i + 1) / (n + 1)
        out.append(predicted(t) + (shift or 0.0))
    return out


def propose(
    series: dict[int, int],
    power: dict[int, int] | None,
    segments: list[tuple[int, int]],
    model: HrModel | None,
    method: Method,
    interpolate_max_s: int,
    low: int,
    high: int | None,
) -> list[SegmentProposal]:
    """segments must be sorted and non-overlapping. power and model are only used for heartrate;
    pass None for a field with no model. Values are rounded and clamped to [low, high]."""
    flagged = {t for start, end in segments for t in range(start, end + 1)}
    smoothed = smooth_power(power, model.tau_s) if power and model else {}
    proposals = []
    for start, end in segments:
        left, right = _anchors(series, flagged, start, end)
        if left is None and right is None:
            raise ValidationError({"segments": f"No trusted values around [{start}, {end}] to fill from."})

        asked = method
        if method == "auto":
            asked = "interpolate" if end - start + 1 < interpolate_max_s else "model"
        fallback = None
        values: list[float] | None = None
        if asked == "model":
            values = _model_fill(start, end, left, right, model, smoothed) if model else None
            if values is None:
                if method == "model":
                    raise ValidationError(
                        {"method": "method=model needs a power stream and a trustworthy fit covering the segment."}
                    )
                fallback = "no_power" if not power else "no_model"
        used = "model" if values is not None else "interpolate"
        if values is None:
            values = _interpolate(start, end, left, right)

        proposed = [max(low, round(v)) if high is None else max(low, min(high, round(v))) for v in values]
        ts = list(range(start, end + 1))
        original = [series.get(t) for t in ts]
        deltas = [p - o for p, o in zip(proposed, original, strict=True) if o is not None]
        proposals.append(
            SegmentProposal(
                start,
                end,
                used,
                fallback,
                left,
                right,
                ts,
                original,
                proposed,
                round(sum(deltas) / len(deltas), 1) if deltas else None,
                max(abs(d) for d in deltas) if deltas else None,
            )
        )
    return proposals


def _clamp_bounds(activity: Activity, field: str) -> tuple[int, int | None]:
    athlete = activity.athlete
    if field == "heartrate":
        low = max(_HR_FLOOR, athlete.resting_hr or 0)
        return low, athlete.max_hr or _HR_CEILING
    threshold = athlete.critical_run_power if activity.sport == "run" else athlete.ftp
    return 0, round(_POWER_FTP_MULTIPLE * threshold) if threshold else None


def _resolve_segments(
    activity_id: str, field: str, segments: Any, kind: str | None, params: FlagParams
) -> tuple[list[tuple[int, int]], HrModel | None]:
    if segments == "flagged":
        if kind is None:
            raise ValidationError({"kind": "kind is required when segments='flagged'."})
        flags = detect_stream_flags(activity_id, field, kind, None, params)
        return [(s.start_t, s.end_t) for s in flags.segments], flags.model
    return [tuple(s) for s in segments], None


def propose_repair(
    activity_id: str,
    field: str,
    segments: Any,
    kind: str | None = None,
    params: dict[str, Any] | None = None,
    method: str = "auto",
    interpolate_max_s: int = DEFAULT_INTERPOLATE_MAX_S,
) -> RepairProposal:
    """segments is "flagged" (detected live now with kind and params, which are then required and
    optional respectively) or explicit [start_t, end_t] pairs. Read-only."""
    if field not in FIELDS:
        raise ValidationError({"field": "field must be 'heartrate' or 'power'."})
    if method not in METHODS:
        raise ValidationError({"method": f"method must be one of {', '.join(METHODS)}."})
    if not 1 <= interpolate_max_s <= 600:
        raise ValidationError({"interpolate_max_s": "interpolate_max_s must be between 1 and 600."})
    if field == "power" and method == "model":
        raise ValidationError({"method": "power can only be filled with method=interpolate (or auto)."})

    activity = get_object_or_404(Activity, pk=activity_id)
    flag_params = build_params(params)
    resolved, flagged_model = _resolve_segments(activity_id, field, segments, kind, flag_params)
    resolved.sort()
    if any(start < 0 or end < start for start, end in resolved):
        raise ValidationError({"segments": "Each segment needs 0 <= start_t <= end_t."})
    if any(a_end >= b_start for (_, a_end), (b_start, _) in zip(resolved, resolved[1:], strict=False)):
        raise ValidationError({"segments": "Segments must not overlap."})
    _validate_segments(resolved)
    _reject_overlap(activity_id, field, resolved)

    series = load_field_series(activity, field, PRIMARY_SOURCE_REF)
    power = model = None
    if field == "heartrate" and method != "interpolate":
        power = load_field_series(activity, "power", PRIMARY_SOURCE_REF) or None
        wants_model = method == "model" or any(end - start + 1 >= interpolate_max_s for start, end in resolved)
        if power and wants_model:
            model = flagged_model or fit_hr_model_for(activity, flag_params)

    low, high = _clamp_bounds(activity, field)
    proposals = propose(series, power, resolved, model, method, interpolate_max_s, low, high)  # type: ignore[arg-type]
    return RepairProposal(field, method, model, proposals)


def repair_proposal_response(result: RepairProposal) -> dict:
    return {
        "field": result.field,
        "method": result.method,
        "model": asdict(result.model) if result.model else None,
        "segments": [
            {
                "start_t": s.start_t,
                "end_t": s.end_t,
                "method_used": s.method_used,
                "fallback": s.fallback,
                "anchors": {"left": s.anchor_left, "right": s.anchor_right},
                "t": s.t,
                "original": s.original,
                "proposed": s.proposed,
                "stats": {"mean_delta": s.mean_delta, "max_abs_delta": s.max_abs_delta},
            }
            for s in result.segments
        ],
    }
