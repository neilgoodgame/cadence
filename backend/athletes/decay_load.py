"""The load term for threshold decay (issue #485, docs/plans/threshold-decay.md section 2.3):
intensity-filtered training load, measured against the anchor, feeding threshold_decay.simulate's
`load_by_day` input. `activity_load`/`decay_load_series` are pure, reading only the per-activity
histograms activities.intensity_histogram already builds - no Record re-reads needed, which is
exactly why that histogram stores seconds-per-watt rather than a raw series.

`load_by_day_for_athlete` is the one DB-touching piece here, and deliberately thin: it's read-only
(no locking, no writes beyond histogram lazy-backfill, which is already idempotent) and doesn't
decide *which* anchor value to measure against - the caller (deferred to the next #485 slice,
which wires this into the real recompute paths) passes in whatever anchor was in effect at the
relevant point in time, since that's a wiring-layer decision this module has no business making.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from accounts.models import User
from activities.intensity_histogram import ensure_histogram, rebuild_histogram
from activities.models import Activity, ActivityIntensityHistogram

from .models import ThresholdHistory
from .threshold_history import FIELD_SPORT, _excluded_activity_ids
from .zones import first_measured_power, reference_for

# field -> the zone_type whose percentages are relative to that field - the inverse of
# athletes.zones.THRESHOLD_FIELD_BY_ZONE_TYPE, restricted to the three fields FIELD_SPORT covers
# (heart_rate/lthr has no per-activity history to resolve against - see reference_for's own
# docstring - and isn't a threshold-decay field at all).
_ZONE_TYPE_BY_FIELD = {"ftp": "bike_power", "critical_run_power": "run_power", "threshold_pace": "pace"}

# How far above Z2 counts toward the load (0.75 x anchor) - resolved open question 9 of the design
# doc: ship the hard cutoff, not the smooth-ramp alternative; the histogram means switching later
# needs no reprocessing.
DEFAULT_CUTOFF = 0.75
# HR fallback cutoff for activities without trusted power - proposed, uncalibrated (open question
# 8); used as-is per the doc's own recommendation to check it against real HR+power rides before
# this feeds anything user-visible, which is deferred to a later slice.
DEFAULT_HR_CUTOFF = 0.85
LOAD_EWMA_DAYS = 42


def activity_load(
    power_30s_histogram: dict | None,
    heartrate_histogram: dict | None,
    anchor_value: float,
    lthr: float | None,
    cutoff: float = DEFAULT_CUTOFF,
    hr_cutoff: float = DEFAULT_HR_CUTOFF,
) -> float:
    """One activity's contribution to the decay load - `Sigma_watt seconds_at_watt * w(watt/R) *
    (watt/R)^2 * 100/3600` (the section 2.3 formula, computed directly from the histogram rather
    than a raw series), falling back to the heart-rate histogram against `lthr` only when there's
    no usable power histogram. Histogram keys may be ints (freshly built) or strings (after a
    JSONField round trip) - coerced to int either way, same value either way."""
    if power_30s_histogram and anchor_value:
        total = 0.0
        for watt, seconds in power_30s_histogram.items():
            ratio = int(watt) / anchor_value
            if ratio >= cutoff:
                total += (ratio**2) * 100 / 3600 * seconds
        return total
    if heartrate_histogram and lthr:
        total = 0.0
        for bpm, seconds in heartrate_histogram.items():
            ratio = int(bpm) / lthr
            if ratio >= hr_cutoff:
                total += (ratio**2) * 100 / 3600 * seconds
        return total
    return 0.0


def _load_power_field(field: str) -> str:
    """The power field whose anchor, and whose detection exclusions, a field's decay load is
    measured with. threshold_pace has no pace histogram: per section 2.3 of the decay plan it uses
    the same run load as critical_run_power - run power against the critical-run-power anchor,
    with the HR fallback for runs whose power isn't trusted. A pace exclusion (usually bad GPS)
    says nothing about the power, so critical_run_power's exclusions apply."""
    return "critical_run_power" if field == "threshold_pace" else field


def load_power_reference(athlete: User, field: str, anchor_value: float, anchor_date: date) -> float | None:
    """The watts `field`'s decay load is measured against for an anchor of `anchor_value` set on
    `anchor_date`. For the power fields that's the anchor itself. For threshold_pace it's the
    critical-run-power anchor in effect on that date (the latest measured or manual row on or
    before it), else the first measured running power, else None - in which case activity_load
    takes the HR fallback for every run. Issue #732 review: the pace anchor (seconds per km) used
    to be passed in as if it were watts."""
    if field != "threshold_pace":
        return anchor_value
    row = (
        ThresholdHistory.objects.filter(
            athlete=athlete,
            field="critical_run_power",
            is_correction_only=False,
            effective_from__lte=anchor_date,
        )
        .exclude(kind="decayed")
        .order_by("-effective_from", "-id")
        .first()
    )
    value = row.value_numeric if row is not None else None
    return value or first_measured_power(athlete, "critical_run_power")


def _has_any_power_reference(athlete: User, field: str) -> bool:
    if field != "threshold_pace":
        return True
    # A later manual entry cannot supply power for earlier pace anchors.
    from .threshold_history import first_pace_anchor

    first = first_pace_anchor(athlete)
    if first is not None:
        return load_power_reference(athlete, field, 0, first) is not None
    return first_measured_power(athlete, "critical_run_power") is not None


def heartrate_feeds_load(athlete: User, activity: Activity, field: str) -> bool:
    """Whether `activity`'s heart rate counts towards `field`'s decay load - activity_load's HR
    fallback, which applies only without usable power (none recorded, excluded from detection of
    the field whose power the load uses, or - for threshold_pace - no critical run power to
    measure it against), and only for a decay-enabled athlete with an LTHR. Issue #732: this is
    the one way a heart-rate edit can change a threshold ledger."""
    if not athlete.threshold_decay_enabled or not athlete.lthr:
        return False
    power_field = _load_power_field(field)
    return (
        not ensure_histogram(activity).power_30s
        or activity.id in _excluded_activity_ids(athlete, power_field)
        or not _has_any_power_reference(athlete, field)
    )


def above_z2_load_for_activity(
    activity: Activity,
    athlete: User,
    field: str,
    reference: int | None = None,
    excluded_ids: set[str] | None = None,
) -> float | None:
    """Issue #487: activity_load() for exactly one activity, resolving its own histogram and
    reference threshold - the per-activity number list_activity_above_z2_load exposes directly,
    and the per-day building block compute_above_z2_fitness_series sums into a CTL/ATL series.
    athlete is taken explicitly rather than read off activity.athlete - list_activity_above_z2_load
    calls this once per activity in a (possibly large) queryset, and the caller already has the
    athlete loaded, so reading it off each activity instead would re-fetch the same User row once
    per activity (an N+1 query pattern); matches load_by_day_for_athlete's own convention, and the
    Java mirror's equivalent fix for an analogous lazy-association problem. reference overrides
    the activity's own in-effect anchor (reference_for) when given, e.g. to ask "what if FTP had
    been X the whole time" for calibration - never applies to the HR fallback's own lthr, which
    (like load_by_day_for_athlete) always reads the athlete's current stored value. Returns None
    (not 0.0) when there's no histogram data at all, or no reference to measure it against -
    activity_load() itself conflates either of those with "zero load above cutoff", this wrapper
    doesn't.

    For field="threshold_pace", reference_for resolves a pace-in-seconds number - if the same
    activity also has a power histogram, activity_load's power branch would divide watts by that
    pace number, which is nonsensical. load_by_day_for_athlete measures pace load against the
    critical-run-power anchor instead (load_power_reference, issue #732 review); this per-activity
    wrapper, which feeds list_activity_above_z2_load rather than decay, still has the old
    behaviour."""
    histogram = ensure_histogram(activity)
    # Same HR fallback as load_by_day_for_athlete for an activity excluded from this field's
    # threshold detection (issue #616).
    # A caller listing many activities passes `excluded_ids`, loaded once, to avoid one query each.
    if excluded_ids is None:
        excluded_ids = _excluded_activity_ids(athlete, field)
    power = None if activity.id in excluded_ids else histogram.power_30s
    if not power and not histogram.heartrate:
        return None
    effective_reference = (
        reference if reference is not None else reference_for(athlete, _ZONE_TYPE_BY_FIELD[field], activity)
    )
    if not effective_reference:
        return None
    return activity_load(power, histogram.heartrate, effective_reference, athlete.lthr)


def decay_load_series(daily_loads: dict[date, float], through: date | None = None) -> dict[date, float]:
    """The 42-day EWMA of daily load - same recurrence as core.derived.compute_fitness_series's
    CTL (`x += (new - x) / days`, walked day by day from a true 0 baseline), duplicated locally
    rather than reused: that function is hardwired to TSS-by-day queries, not a reusable
    EWMA(dict, days) helper (matches this codebase's own convention of small local duplicates over
    reaching into another module's implementation detail - see threshold_history.py's and
    TssCalculator's own docstrings for the same call). Walks every day from the earliest to the
    latest key in `daily_loads`, or to `through` if that is later, treating a missing day as zero
    load. Without `through` the series stops at the last activity, so a rest day after it would
    read as no load at all rather than a slightly lower one (issue #732)."""
    if not daily_loads:
        return {}
    start, end = min(daily_loads), max(daily_loads)
    if through is not None:
        end = max(end, through)
    result: dict[date, float] = {}
    load = 0.0
    d = start
    one_day = timedelta(days=1)
    while d <= end:
        load += (daily_loads.get(d, 0.0) - load) / LOAD_EWMA_DAYS
        result[d] = load
        d += one_day
    return result


@dataclass(frozen=True)
class LoadInput:
    """One activity's inputs to the decay load: its date, its 30 s power histogram (None when its
    power isn't trusted for this field - see load_inputs) and its heart-rate histogram."""

    day: date
    power_30s: dict | None
    heartrate: dict | None


def load_inputs(athlete: User, field: str, start: date, end: date) -> list[LoadInput]:
    """Every qualifying activity (same sport/primary_activity__isnull filter current_window_value
    already uses) in `[start, end]`, with its histograms - read once, so a resimulation that meets
    several anchors can measure each one's load from the same list (load_by_day_from_inputs)
    rather than re-reading overlapping ranges per anchor (issue #732 review). Stored histograms
    come in one query; a missing one is built (rebuild_histogram) - idempotent, same as
    ensure_histogram's own lazy build, so no locking is needed here.

    An activity excluded from threshold detection for the field whose power the load uses (issue
    #616) has untrustworthy power, so it counts through its heart rate instead - activity_load's
    own fallback for an activity without usable power. The session still counts as training,
    provided the athlete has an LTHR: without one the HR path has no reference, so it adds no load,
    the same as any other activity without usable power."""
    activities = list(
        Activity.objects.filter(
            athlete=athlete,
            sport=FIELD_SPORT[field],
            primary_activity__isnull=True,
            start_date__date__gte=start,
            start_date__date__lte=end,
        ).order_by("start_date")
    )
    stored: dict[str, ActivityIntensityHistogram] = {}
    for offset in range(0, len(activities), 1000):
        ids = [activity.id for activity in activities[offset : offset + 1000]]
        stored.update((h.activity_id, h) for h in ActivityIntensityHistogram.objects.filter(activity_id__in=ids))
    excluded_ids = _excluded_activity_ids(athlete, _load_power_field(field))
    inputs = []
    for activity in activities:
        histogram = stored.get(activity.id)
        if histogram is None:
            # Reuse the owner of this queryset for the running power cap and source preference.
            activity.athlete = athlete
            histogram = rebuild_histogram(activity)
        power = None if activity.id in excluded_ids else histogram.power_30s
        inputs.append(LoadInput(activity.start_date.date(), power, histogram.heartrate))
    return inputs


def load_by_day_from_inputs(
    inputs: list[LoadInput], reference: float | None, lthr: float | None, start: date, end: date
) -> dict[date, float]:
    """`load_by_day` for threshold_decay.simulate from already-read inputs: each input dated in
    `[start, end]`, summed per day via activity_load against `reference` (watts - see
    load_power_reference), then smoothed via decay_load_series."""
    daily_loads: dict[date, float] = {}
    for item in inputs:
        if start <= item.day <= end:
            load = activity_load(item.power_30s, item.heartrate, reference, lthr)
            daily_loads[item.day] = daily_loads.get(item.day, 0.0) + load
    return decay_load_series(daily_loads, through=end)


def load_by_day_for_athlete(
    athlete: User,
    field: str,
    anchor_value: float,
    lthr: float | None,
    start: date,
    end: date,
    anchor_date: date | None = None,
) -> dict[date, float]:
    """`load_by_day` for threshold_decay.simulate, for real: load_inputs for `[start, end]`, measured
    against the anchor by load_by_day_from_inputs.

    `anchor_value` is in the field's native units; load_power_reference turns it into the watts
    the load is measured against. threshold_pace needs `anchor_date` for that (it looks up the
    critical-run-power anchor in effect then), so it's required for that field."""
    if field == "threshold_pace" and anchor_date is None:
        raise ValueError("threshold_pace decay load needs anchor_date to find its power reference")
    reference = load_power_reference(athlete, field, anchor_value, anchor_date) if anchor_date else anchor_value
    return load_by_day_from_inputs(load_inputs(athlete, field, start, end), reference, lthr, start, end)
