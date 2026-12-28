import json
from collections.abc import Iterator
from datetime import date, timedelta

from django.db import transaction
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import User
from accounts.serializers import UserSerializer
from activities.agreement_trend_service import agreement_trend_response, compute_agreement_trend
from activities.models import Activity, ActivityDurability, BestEffort
from activities.running_power import sanitize_power
from activities.serializers import BestEffortSerializer
from core.auth_context import get_effective_athlete_id
from core.derived import DEFAULT_FITNESS_WINDOW_DAYS, compute_fitness_series
from core.exceptions import ConflictError
from core.permissions import user_may_read, user_may_write

from . import rebuild_lock, threshold_exclusions, threshold_suggestions
from .decay_load import load_by_day_for_athlete
from .models import (
    BestEffortRecomputeJob,
    RunningPowerSourceRecomputeJob,
    ThresholdHistory,
    ThresholdRebuildJob,
    ZoneSet,
)
from .serializers import (
    AthleteUpdateSerializer,
    BestEffortRecomputeJobSerializer,
    FitnessPointSerializer,
    RunningPowerSourceRecomputeJobSerializer,
    ThresholdRebuildJobSerializer,
    ZoneSetReplaceSerializer,
    ZoneSetSerializer,
)
from .tasks import run_best_effort_recompute, run_running_power_source_recompute
from .threshold_decay import DecaySettings, decay_load_ratio, decay_target
from .threshold_history import (
    FIELD_SPORT,
    ManualValueResult,
    _latest_entry,
    _row_value,
    _seconds_to_mmss,
    current_window_value,
    is_stale,
    rebuild_history_stream,
    record_manual_value,
    refresh_field,
)
from .zones import ZONE_TYPES, get_or_create_zone_set, reference_for, zone_types_affected_by

# Settings whose change can affect which Threshold suggestions are current (window/sanity/warning
# lead time all feed detection directly; ftp_calculation_method changes which window ftp's own
# candidates are drawn from) - checked against AthleteDetailView.patch's validated_data to decide
# whether a cache invalidation is needed on top of the one record_manual_value's own ftp/
# critical_run_power/threshold_pace writes already trigger.
_SUGGESTION_AFFECTING_SETTINGS = {
    "threshold_window_days",
    "threshold_sanity_pct",
    "threshold_warning_days",
    "ftp_calculation_method",
    "threshold_decay_enabled",
    "threshold_decay_tau_days",
    "threshold_decay_min_pct",
    "threshold_decay_max_pct",
}

# 4w/16w match BEST_EFFORT_TRIM_PERIOD_DAYS in uploads/processing.py exactly - the Best Efforts
# screen used to fetch the wider 3m/1y bucket and narrow it client-side to 28/112 days, but
# capping to top-N happens per the FETCHED bucket's own value ranking (see _cap_per_window), so
# narrowing afterwards could drop entries that were genuinely top-N within the narrower window
# but not within the top-N of the wider one it was fetched from (seen live: a 1km window with
# plenty of trimmed history over the year showed only 3 of the last 16 weeks' true top-10,
# because the fastest-of-the-year 10 happened to mostly predate that window). Querying the exact
# period directly avoids the mismatch.
BEST_EFFORT_PERIOD_DAYS = {"4w": 28, "3m": 90, "16w": 112, "1y": 365}
LOWER_IS_BETTER_KINDS = {"running_pace"}


def cap_per_window(efforts: list[BestEffort], lower_is_better: bool, top_n: int) -> list[BestEffort]:
    """Trim retains up to top_n rows per window in EACH tracked period independently (see
    _trim_kind_window in uploads/processing.py), so a single date-filtered read can still
    return more than top_n rows for one window - e.g. the top-10-of-112-days set and the
    top-10-of-365-days set can differ, and a query spanning both periods sees their union.
    This re-caps to the true top N by value (respecting direction) before returning,
    preserving the window-asc/value-desc order callers expect.
    """
    if top_n <= 0:  # 0 = unlimited, matching _trim_kind_window's own "0 = keep all"
        return efforts
    by_window: dict[str, list[BestEffort]] = {}
    for effort in efforts:
        by_window.setdefault(effort.window, []).append(effort)
    capped: list[BestEffort] = []
    for window_efforts in by_window.values():
        window_efforts.sort(key=lambda e: e.value, reverse=not lower_is_better)
        capped.extend(window_efforts[:top_n])
    capped.sort(key=lambda e: (e.window, -e.value))
    return capped


def _require_read(request: Request, athlete_id: str) -> None:
    sub, _ = get_effective_athlete_id(request)
    if not user_may_read(sub, athlete_id):
        raise PermissionDenied("You do not have access to that athlete's data.")


def _require_write(request: Request, athlete_id: str) -> str:
    """Returns the acting principal's own id (`sub`) - equal to `athlete_id` for a self-edit,
    different for a coach with write access acting on the athlete's behalf. Most callers don't
    need it and can ignore the return value; AthleteDetailView.patch does, to record it as the
    threshold ledger's set_by."""
    sub, _ = get_effective_athlete_id(request)
    if not user_may_write(sub, athlete_id):
        raise PermissionDenied("You do not have write access to that athlete's data.")
    return sub


def _apply_threshold_patch(
    athlete: User, data: dict, set_by: User
) -> tuple[AthleteUpdateSerializer, dict[str, ManualValueResult]]:
    """Validates and applies a partial athlete-profile update, writing a ThresholdHistory entry
    for each changed threshold field - `set_by` is the acting principal (the athlete itself for
    a self-edit, or a coach with write access acting on the athlete's behalf), threaded straight
    into record_manual_value. Also invalidates cached threshold suggestions if anything
    suggestion-affecting changed. Shared by AthleteDetailView.patch and the
    set_athlete_thresholds MCP tool, so both go through identical validation/ledger-write logic -
    don't duplicate this body at the new call site.

    `effective_from`/`rerate_activities`/`preview` (issue #493) are optional, transient keys in
    `data` alongside ftp/critical_run_power/threshold_pace - not AthleteUpdateSerializer/User
    model fields, so they're read directly here rather than via the serializer, and apply to
    whichever threshold field(s) are present in this same request. ftp/critical_run_power/
    threshold_pace are popped out of validated_data *after* the serializer validates them (so a
    bad type/range still gets a clean 400) but *before* serializer.save() runs, so
    record_manual_value is the sole writer of these 3 fields - it alone knows whether this edit
    actually became the live value (see its own docstring), and its own preview rollback must be
    the only thing deciding whether they persist."""
    serializer = AthleteUpdateSerializer(athlete, data=data, partial=True)
    serializer.is_valid(raise_exception=True)

    effective_from = parse_date(data["effective_from"]) if data.get("effective_from") else None
    if data.get("effective_from") and effective_from is None:
        raise ValidationError({"effective_from": "Must be a date in YYYY-MM-DD format."})
    rerate_activities = bool(data.get("rerate_activities", True))
    preview = bool(data.get("preview", False))

    threshold_values = {f: serializer.validated_data.pop(f) for f in FIELD_SPORT if f in serializer.validated_data}
    threshold_results: dict[str, ManualValueResult] = {}
    with transaction.atomic():
        serializer.save()
        # A manually-entered threshold functions as an initial value (or a correction) just
        # like any other ledger entry - see threshold_history.py::record_manual_value. The
        # Preferences form resubmits every field on every save regardless of whether it was
        # edited, so record_manual_value's own no-op-if-unchanged check is load-bearing here.
        # Compare a resubmitted pace against the original ledger before power can rebuild it.
        if "critical_run_power" in threshold_values and "threshold_pace" in threshold_values:
            threshold_values["critical_run_power"] = threshold_values.pop("critical_run_power")
        for field, value in threshold_values.items():
            threshold_results[field] = record_manual_value(
                athlete,
                field,
                value,
                set_by=set_by,
                effective_from=effective_from,
                rerate_activities=rerate_activities,
                preview=preview,
            )
        # A manual threshold edit above already changes what's current (so suggestions could
        # change too); a change to one of the detection-affecting settings can change the
        # suggestion list even when no threshold value itself was touched this request.
        if (set(threshold_values) | set(serializer.validated_data)) & (
            set(FIELD_SPORT) | _SUGGESTION_AFFECTING_SETTINGS
        ) and not preview:
            threshold_suggestions.invalidate(athlete.id)
    return serializer, threshold_results


class AthleteDetailView(APIView):
    def get(self, request: Request, id: str) -> Response:
        _require_read(request, id)
        athlete = get_object_or_404(User, pk=id)
        return Response(UserSerializer(athlete).data)

    def patch(self, request: Request, id: str) -> Response:
        sub = _require_write(request, id)
        athlete = get_object_or_404(User, pk=id)
        set_by = athlete if sub == id else get_object_or_404(User, pk=sub)

        serializer, threshold_results = _apply_threshold_patch(athlete, request.data, set_by)

        preview = bool(request.data.get("preview", False))
        # became_current, not just changed - a correction-only edit (issue #493) doesn't actually
        # move the live zone reference, so it shouldn't claim a zone was recomputed. Nothing to
        # report at all during preview - nothing was actually saved.
        changed_fields = set(serializer.validated_data.keys())
        if not preview:
            changed_fields |= {f for f, r in threshold_results.items() if r.became_current}
        recomputed = [] if preview else zone_types_affected_by(changed_fields)
        existing = set(ZoneSet.objects.filter(athlete=athlete, type__in=recomputed).values_list("type", flat=True))

        data = UserSerializer(athlete).data
        data["zones_recomputed"] = [zt for zt in recomputed if zt in existing]
        data["threshold_edit_results"] = {
            field: {
                "changed": result.changed,
                "became_current": result.became_current,
                "is_correction_only": result.is_correction_only,
                "rerated_count": result.rerated_count,
                "would_rerate": [
                    {
                        "activity_id": diff.activity_id,
                        "date": diff.date.isoformat(),
                        "old_intensity": diff.old_intensity,
                        "new_intensity": diff.new_intensity,
                        "old_tss": diff.old_tss,
                        "new_tss": diff.new_tss,
                    }
                    for diff in result.would_rerate
                ],
                "would_requalify": [
                    {
                        "current_from": diff.current_from.isoformat(),
                        "old_activity_id": diff.old_activity_id,
                        "new_activity_id": diff.new_activity_id,
                        "old_value": diff.old_value,
                        "new_value": diff.new_value,
                    }
                    for diff in result.would_requalify
                ],
            }
            for field, result in threshold_results.items()
        }
        return Response(data)


class ZoneSetListView(APIView):
    def get(self, request: Request, id: str) -> Response:
        _require_read(request, id)
        athlete = get_object_or_404(User, pk=id)
        zone_sets = [get_or_create_zone_set(athlete, zone_type) for zone_type in ZONE_TYPES]

        # Optional: scope bike_power/run_power/pace's reference to one activity's own threshold
        # snapshot instead of the athlete's current profile - see zones.py::reference_for. Must
        # belong to this same athlete, same ownership check as any other athlete-scoped read.
        activity_id = request.query_params.get("activity_id")
        activity = None
        if activity_id:
            activity = get_object_or_404(Activity, pk=activity_id, athlete_id=id)

        return Response({"data": ZoneSetSerializer(zone_sets, many=True, context={"activity": activity}).data})


class ZoneSetDetailView(APIView):
    def put(self, request: Request, id: str, type: str) -> Response:
        if type not in ZONE_TYPES:
            raise ValidationError(
                {"error": {"type": "invalid_request_error", "param": "type", "message": "Unknown zone type."}}
            )
        _require_write(request, id)
        athlete = get_object_or_404(User, pk=id)

        serializer = ZoneSetReplaceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        ZoneSet.objects.update_or_create(
            athlete=athlete, type=type, defaults={"zones": serializer.validated_data["zones"]}
        )
        return Response({"type": type, "reference": reference_for(athlete, type), "updated": True})


def _parse_range_date(raw: str | None, name: str) -> date | None:
    """Strict YYYY-MM-DD parse for the best-efforts range params. fromisoformat alone also
    accepts ISO 8601 basic form ("20260803") on Python >= 3.11, which the contract doesn't -
    the round-trip check rejects it while Java's LocalDate.parse (ISO_LOCAL_DATE) does too."""
    if raw is None:
        return None
    try:
        parsed = date.fromisoformat(raw)
    except ValueError:
        raise ValidationError({name: "Must be a YYYY-MM-DD date."}) from None
    if parsed.isoformat() != raw:
        raise ValidationError({name: "Must be a YYYY-MM-DD date."})
    return parsed


class BestEffortListView(APIView):
    def get(self, request: Request, id: str) -> Response:
        _require_read(request, id)

        kind = request.query_params.get("kind")
        if kind not in dict(BestEffort.KIND_CHOICES):
            raise ValidationError(
                {"kind": "Must be one of cycling_hr, cycling_power, running_hr, running_pace, running_power."}
            )

        period = request.query_params.get("period", "all")
        if period not in ("4w", "3m", "16w", "1y", "all"):
            raise ValidationError({"period": "Must be one of 4w, 3m, 16w, 1y, all."})

        raw_start = request.query_params.get("start_date")
        raw_end = request.query_params.get("end_date")
        if (raw_start is None) != (raw_end is None):
            missing = "start_date" if raw_start is None else "end_date"
            raise ValidationError({missing: "start_date and end_date must be provided together."})
        if raw_start is not None:
            # An explicit period (even the default value "all") can't be combined with a range.
            if "period" in request.query_params:
                raise ValidationError({"period": "period cannot be combined with start_date/end_date."})
            start_date = _parse_range_date(raw_start, "start_date")
            end_date = _parse_range_date(raw_end, "end_date")
            if start_date > end_date:
                raise ValidationError({"start_date": "start_date must not be after end_date."})
        else:
            start_date = end_date = None

        qs = (
            BestEffort.objects.filter(athlete_id=id, kind=kind, activity__primary_activity__isnull=True)
            .select_related("activity")
            .order_by("window", "-value")
        )
        if start_date is not None:
            qs = qs.filter(date__gte=start_date, date__lte=end_date)
        elif period in BEST_EFFORT_PERIOD_DAYS:
            cutoff = timezone.now().date() - timedelta(days=BEST_EFFORT_PERIOD_DAYS[period])
            qs = qs.filter(date__gte=cutoff)

        athlete = get_object_or_404(User, pk=id)
        capped = cap_per_window(list(qs), kind in LOWER_IS_BETTER_KINDS, athlete.best_effort_top_n_for_kind(kind))

        return Response(
            {
                "kind": kind,
                "period": None if start_date is not None else period,
                "start_date": start_date.isoformat() if start_date is not None else None,
                "end_date": end_date.isoformat() if end_date is not None else None,
                "data": BestEffortSerializer(capped, many=True).data,
            }
        )


# The design spec's wire vocabulary calls cycling "ride" throughout (query param, JSON sport
# field, the durability section's own top-level key) - this codebase's Activity.sport has
# always called it "bike". Translated at this endpoint's edge only, not renamed everywhere.
_DURABILITY_WIRE_SPORT = {"bike": "ride", "run": "run"}
_DURABILITY_INTERNAL_SPORT = {"ride": "bike", "run": "run"}


def _durability_whole_window_ef(activity: Activity) -> float | None:
    """Whole-steady-window EF (avg power / avg HR), derived from the two stored halves rather
    than a separately-stored field - a sample-count-weighted combination of two partitions'
    own averages is exactly the whole-window average, not an approximation."""
    halves = activity.decoupling_halves or []
    if len(halves) != 2:
        return None
    weighted_power = weighted_hr = total_weight = 0.0
    for half in halves:
        if (
            half.get("power") is None
            or half.get("hr") is None
            or half.get("start_s") is None
            or half.get("end_s") is None
        ):
            return None
        weight = half["end_s"] - half["start_s"] + 1
        weighted_power += half["power"] * weight
        weighted_hr += half["hr"] * weight
        total_weight += weight
    if total_weight <= 0 or weighted_hr <= 0:
        return None
    return round((weighted_power / total_weight) / (weighted_hr / total_weight), 3)


def _durability_rolling_series(points: list[dict]) -> list[dict]:
    """One point per session date - value = mean of that sport's sessions in (date - 28d,
    date]. O(n^2) in the number of qualified sessions, which is at most a few hundred even at
    `period=all` for a very active athlete - fine for a per-request computation."""
    rolling = []
    for point in points:
        window_start = point["date"] - timedelta(days=28)
        window = [p for p in points if window_start < p["date"] <= point["date"]]
        rolling.append(
            {
                "date": point["date"].isoformat(),
                "decoupling_pct": round(sum(p["decoupling_pct"] for p in window) / len(window), 1),
                "ef": round(
                    sum(p["ef"] for p in window if p["ef"] is not None)
                    / max(1, sum(1 for p in window if p["ef"] is not None)),
                    3,
                )
                if any(p["ef"] is not None for p in window)
                else None,
            }
        )
    return rolling


def _durability_section(athlete: User, internal_sport: str, start=None, end=None) -> dict:
    """`start`/`end` bound `activity_date` on either or both sides - either may be None.
    AthleteDurabilityView only ever needs a lower bound (its `period` enum converted to a
    cutoff, open-ended up to now); races/blocks.py's training-block durability calls this
    directly with both bounds set to the block's own date range, rather than going through
    a public query parameter."""
    basis = "kj" if internal_sport == "bike" else "minutes"
    thresholds = [0, 1000, 2000, 3000] if internal_sport == "bike" else [0, 60, 90]
    windows = [300, 1200, 3600]

    qs = ActivityDurability.objects.filter(athlete=athlete, sport=internal_sport).select_related("activity")
    if start:
        qs = qs.filter(activity_date__gte=start)
    if end:
        qs = qs.filter(activity_date__lte=end)

    best_by_cell: dict[tuple[int, int], ActivityDurability] = {}
    for row in qs:
        key = (row.threshold, row.window_s)
        if key not in best_by_cell or row.power > best_by_cell[key].power:
            best_by_cell[key] = row

    cells = []
    for threshold in thresholds:
        for window_s in windows:
            best = best_by_cell.get((threshold, window_s))
            if best is None:
                continue
            fresh = best_by_cell.get((0, window_s))
            pct = 100 if threshold == 0 else (round(best.power / fresh.power * 100) if fresh and fresh.power else None)
            cells.append(
                {
                    "window_s": window_s,
                    "threshold": threshold,
                    "power": best.power,
                    "pct_of_fresh": pct,
                    "activity_id": best.activity_id,
                    "activity_name": best.activity.name,
                    "date": best.activity_date.isoformat(),
                }
            )
    return {"basis": basis, "thresholds": thresholds, "windows": windows, "cells": cells}


class AthleteDurabilityView(APIView):
    """GET /v1/athletes/{id}/durability?sport=all|ride|run&period=4w|16w|1y|all - aerobic
    decoupling sessions (trend + rolling average) and durability (best power once tired) for
    the Best Efforts screen's Durability view. Same permission model as best efforts (self +
    coach with a grant)."""

    def get(self, request: Request, id: str) -> Response:
        _require_read(request, id)
        athlete = get_object_or_404(User, pk=id)

        sport_param = request.query_params.get("sport", "all")
        if sport_param not in ("all", "ride", "run"):
            raise ValidationError({"sport": "Must be one of all, ride, run."})
        period = request.query_params.get("period", "16w")
        if period not in ("4w", "16w", "1y", "all"):
            raise ValidationError({"period": "Must be one of 4w, 16w, 1y, all."})

        internal_sports = [_DURABILITY_INTERNAL_SPORT[sport_param]] if sport_param != "all" else ["bike", "run"]
        cutoff = (
            timezone.now().date() - timedelta(days=BEST_EFFORT_PERIOD_DAYS[period])
            if period in BEST_EFFORT_PERIOD_DAYS
            else None
        )

        activities_qs = Activity.objects.filter(
            athlete=athlete, sport__in=internal_sports, parent_activity__isnull=True, decoupling_qualified=True
        )
        if cutoff:
            activities_qs = activities_qs.filter(start_date__date__gte=cutoff)

        qualified = list(activities_qs.order_by("start_date"))

        points = [
            {
                "activity_id": a.id,
                "name": a.name,
                "date": a.start_date.date(),
                "sport": _DURABILITY_WIRE_SPORT[a.sport],
                "internal_sport": a.sport,
                "decoupling_pct": a.decoupling_pct,
                "ef": _durability_whole_window_ef(a),
                "ef_first": a.ef_first,
                "ef_second": a.ef_second,
                "steady_seconds": a.steady_seconds,
                "hot": a.decoupling_hot,
                "avg_temp": a.decoupling_avg_temp,
                "avg_core": a.decoupling_avg_core,
            }
            for a in qualified
        ]

        rolling = {
            _DURABILITY_WIRE_SPORT[sport]: _durability_rolling_series(
                [p for p in points if p["internal_sport"] == sport]
            )
            for sport in internal_sports
        }

        today = timezone.now().date()
        last28 = [p for p in points if (today - p["date"]).days <= 28]
        prev28 = [p for p in points if 28 < (today - p["date"]).days <= 56]
        last28_cool = [p for p in last28 if not p["hot"]]

        def _avg(values: list[float]) -> float | None:
            return round(sum(values) / len(values), 1) if values else None

        def _avg3(values: list[float]) -> float | None:
            return round(sum(values) / len(values), 3) if values else None

        summary = {
            "count": len(points),
            "last28_avg": _avg([p["decoupling_pct"] for p in last28]),
            "prev28_avg": _avg([p["decoupling_pct"] for p in prev28]),
            "last28_cool_avg": _avg([p["decoupling_pct"] for p in last28_cool]),
            "last28_ef": _avg3([p["ef"] for p in last28 if p["ef"] is not None]),
            "prev28_ef": _avg3([p["ef"] for p in prev28 if p["ef"] is not None]),
        }

        sessions = [{k: v for k, v in p.items() if k != "internal_sport"} for p in points]
        for s in sessions:
            s["date"] = s["date"].isoformat()

        durability = {
            _DURABILITY_WIRE_SPORT[sport]: _durability_section(athlete, sport, start=cutoff)
            for sport in internal_sports
        }

        return Response(
            {
                "sessions": sessions,
                "rolling": rolling,
                "summary": summary,
                "durability": durability,
            }
        )


# The 4w/3m periods are deliberately excluded here (unlike BEST_EFFORT_PERIOD_DAYS above) - they
# flag almost everything recent, which is exactly what the Dashboard "Top efforts this week" card
# is trying to avoid drowning the athlete in. See ActivityBestEffortRanksView's docstring.
RECENT_TOP_EFFORT_PERIODS = ("16w", "1y", "all")


class ActivityBestEffortRanksView(APIView):
    """Backs the Dashboard's "Top efforts this week" card: for a caller-supplied batch of
    activity ids, which ones were good enough to rank top-3 in any of the athlete's best-effort
    leaderboards (16-week, 1-year, or all-time - 4w/3m excluded, see RECENT_TOP_EFFORT_PERIODS).

    Deliberately takes activity ids rather than a "how many days back" parameter: "which
    activities count as recent" is a local-date/timezone-sensitive judgement the frontend
    already has to make correctly for its own display (the This Week calendar), so it's the
    caller's job to decide that and pass in exactly the activities it cares about - this view
    only ever answers "what are these specific activities' ranks", with no date logic of its
    own to drift out of sync with the frontend's.

    An "entry" is one activity x one best-effort category (kind + window). Only kinds/windows
    that at least one of the given activities actually holds a BestEffort row for are ever
    queried at all - for each of those, this takes the exact same (capped, top-N) row set
    BestEffortListView would return for that period, ranks it by value (respecting direction),
    and keeps the ranks belonging to the requested activities. The same (activity, kind,
    window) triple can appear across multiple periods - its `ranks` dict accumulates one entry
    per period it showed up in, `None` for a period it didn't reach the top-N of at all (not "0
    rank", a real absence). Only entries with at least one period's rank <= 3 are returned -
    sorting/grouping/headline-period selection all happen client-side (see the design handoff's
    TopEffortsCard.tsx).

    Retention caveat: trim keeps best_effort_top_n rows per window *per period* independently
    (see cap_per_window's own docstring), so ranks 1-3 are always recoverable as long as
    best_effort_top_n >= 3. An athlete with it set to 1-2 just gets ranked out of whatever
    smaller set actually exists - not an error case, nothing extra to handle here.
    """

    def get(self, request: Request, id: str) -> Response:
        _require_read(request, id)
        athlete = get_object_or_404(User, pk=id)

        activity_ids = [a for a in request.query_params.get("activity_ids", "").split(",") if a]
        if not activity_ids:
            return Response({"data": []})

        # Only the (kind, window) pairs these specific activities actually hold a row for are
        # worth ranking at all - a kind none of them touched needs no query, and a window one
        # of them touched still needs every *other* athlete row for that window to rank
        # correctly against, hence the second, unfiltered-by-activity query below.
        target_rows = list(BestEffort.objects.filter(athlete_id=id, activity_id__in=activity_ids))
        if not target_rows:
            return Response({"data": []})
        target_ids = {row.activity_id for row in target_rows}
        windows_by_kind: dict[str, set[str]] = {}
        for row in target_rows:
            windows_by_kind.setdefault(row.kind, set()).add(row.window)

        entries: dict[tuple[str, str, str], dict] = {}
        for kind, windows_needed in windows_by_kind.items():
            lower_is_better = kind in LOWER_IS_BETTER_KINDS
            for period in RECENT_TOP_EFFORT_PERIODS:
                qs = BestEffort.objects.filter(
                    athlete_id=id, kind=kind, activity__primary_activity__isnull=True
                ).select_related("activity")
                if period in BEST_EFFORT_PERIOD_DAYS:
                    cutoff = timezone.now().date() - timedelta(days=BEST_EFFORT_PERIOD_DAYS[period])
                    qs = qs.filter(date__gte=cutoff)
                capped = cap_per_window(list(qs), lower_is_better, athlete.best_effort_top_n_for_kind(kind))

                by_window: dict[str, list[BestEffort]] = {}
                for effort in capped:
                    if effort.window in windows_needed:
                        by_window.setdefault(effort.window, []).append(effort)

                for window_efforts in by_window.values():
                    # Rank order is direction-aware and computed fresh here, not inherited from
                    # cap_per_window's own return order - that function's final sort is always
                    # value-desc for display purposes, which is actually *reverse* rank order
                    # for a lower-is-better kind (pace); BestEffortsScreen.tsx has always had to
                    # re-sort ascending for exactly this reason (see RunPaceCard).
                    window_efforts.sort(key=lambda e: e.value, reverse=not lower_is_better)
                    for rank, effort in enumerate(window_efforts, start=1):
                        if effort.activity_id not in target_ids:
                            continue
                        key = (effort.activity_id, effort.kind, effort.window)
                        entry = entries.get(key)
                        if entry is None:
                            entry = {
                                "activity_id": effort.activity_id,
                                "date": effort.date.isoformat(),
                                "sport": effort.activity.sport,
                                "kind": effort.kind,
                                "window": effort.window,
                                "value": effort.value,
                                "unit": effort.unit,
                                "ranks": dict.fromkeys(RECENT_TOP_EFFORT_PERIODS),
                            }
                            entries[key] = entry
                        entry["ranks"][period] = rank

        data = [e for e in entries.values() if any(r is not None and r <= 3 for r in e["ranks"].values())]
        return Response({"data": data})


class FitnessListView(APIView):
    def get(self, request: Request, id: str) -> Response:
        _require_read(request, id)

        to_param = request.query_params.get("to")
        to_date = parse_date(to_param) if to_param else timezone.now().date()
        if to_date is None:
            raise ValidationError({"to": "Must be a date in YYYY-MM-DD format."})

        from_param = request.query_params.get("from")
        from_date = parse_date(from_param) if from_param else to_date - timedelta(days=DEFAULT_FITNESS_WINDOW_DAYS)
        if from_date is None:
            raise ValidationError({"from": "Must be a date in YYYY-MM-DD format."})

        if from_date > to_date:
            raise ValidationError({"from": "Must not be after 'to'."})

        series = compute_fitness_series(id, from_date, to_date)
        return Response({"data": FitnessPointSerializer(series, many=True).data})


class AgreementTrendView(APIView):
    """Issue #540 (phase 5): GET /v1/athletes/{id}/streams/agreement - per-activity agreement
    statistics (bias/MAE/RMSE/Pearson r/tolerance/lag/dropouts) between two device-class tags
    for field, across the athlete's activities in a date range. See
    agreement_trend_service.compute_agreement_trend for the computation."""

    def get(self, request: Request, id: str) -> Response:
        _require_read(request, id)

        field = request.query_params.get("field", "")
        device_a = request.query_params.get("device_a", "")
        device_b = request.query_params.get("device_b", "")
        sport_param = request.query_params.get("sport")

        to_param = request.query_params.get("to_date")
        to_date = parse_date(to_param) if to_param else timezone.now().date()
        if to_date is None:
            raise ValidationError({"to_date": "Must be a date in YYYY-MM-DD format."})

        from_param = request.query_params.get("from_date")
        from_date = parse_date(from_param) if from_param else to_date - timedelta(days=DEFAULT_FITNESS_WINDOW_DAYS)
        if from_date is None:
            raise ValidationError({"from_date": "Must be a date in YYYY-MM-DD format."})

        if from_date > to_date:
            raise ValidationError({"from_date": "Must not be after to_date."})

        exclude_dropouts = request.query_params.get("exclude_dropouts", "true").lower() == "true"
        include_duplicates = request.query_params.get("include_duplicates", "false").lower() == "true"

        points, skipped = compute_agreement_trend(
            id,
            field,
            device_a,
            device_b,
            sport_param,
            from_date,
            to_date,
            exclude_dropouts=exclude_dropouts,
            include_duplicates=include_duplicates,
        )
        return Response(
            agreement_trend_response(field, device_a, device_b, sport_param, from_date, to_date, points, skipped)
        )


class RecomputeAthleteTssView(APIView):
    def post(self, request: Request, id: str) -> Response:
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, id):
            raise PermissionDenied("You do not have write access to that athlete's data.")
        athlete = get_object_or_404(User, pk=id)

        from uploads.processing import recompute_tss_for_athlete

        updated = recompute_tss_for_athlete(athlete)
        return Response({"updated": updated})


def _recompute_stats_stream(athlete: User) -> Iterator[str]:
    from uploads.processing import backfill_extended_stats, compute_decoupling_and_durability_for_activity

    candidates = Activity.objects.filter(
        athlete=athlete,
        parent_activity__isnull=True,
    ).exclude(sport__in=("multisport", "transition"))

    activities = list(candidates.order_by("start_date"))
    total = len(activities)
    updated = 0

    for i, activity in enumerate(activities):
        update_fields = backfill_extended_stats(activity, athlete)
        if update_fields:
            activity.save(update_fields=update_fields)
            updated += 1
        if activity.sport in ("bike", "run"):
            compute_decoupling_and_durability_for_activity(activity, athlete)
        yield f"data: {json.dumps({'current': i + 1, 'total': total})}\n\n"

    yield f"event: done\ndata: {json.dumps({'updated': updated})}\n\n"


class RecomputeAthleteStatsView(APIView):
    """Bulk equivalent of activities.views.RecomputeActivityStatsView - backfills max
    power, cadence, elevation, calories, and TRIMP across every one of the athlete's
    activities from stored Record rows, for activities ingested before that computation
    existed (or, e.g., recorded with a since-fixed formula). Streamed like
    BestEffortRecomputeView, not a single synchronous response: an athlete can have
    thousands of activities, each with its own per-second Record rows, and a single
    multi-minute request with no progress feedback risks a client/proxy timeout with
    nothing to show for it (seen live on the Java backend's now-fixed synchronous
    equivalent, against 2,600+ activities).
    """

    def post(self, request: Request, id: str) -> StreamingHttpResponse:
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, id):
            raise PermissionDenied("You do not have write access to that athlete's data.")
        athlete = get_object_or_404(User, pk=id)
        response = StreamingHttpResponse(_recompute_stats_stream(athlete), content_type="text/event-stream")
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response


def _recompute_curves_stream(athlete: User) -> Iterator[str]:
    from uploads.processing import _write_duration_curves

    candidates = (
        Activity.objects.filter(athlete=athlete, parent_activity__isnull=True)
        .exclude(sport__in=("multisport", "transition"))
        .order_by("start_date")
    )

    activities = list(candidates)
    total = len(activities)

    for i, activity in enumerate(activities):
        records = list(activity.records.order_by("t").values("power", "heartrate", "hr_excluded"))
        if records:
            power_series = sanitize_power(
                (r["power"] for r in records), activity.sport, athlete.max_running_power_watts
            )
            hr_series = [r["heartrate"] for r in records]
            hr_excluded = [r["hr_excluded"] for r in records]
            _write_duration_curves(activity, power_series, hr_series, hr_excluded)
        yield f"data: {json.dumps({'current': i + 1, 'total': total})}\n\n"

    yield f"event: done\ndata: {json.dumps({'processed': total})}\n\n"


class RecomputeAthleteCurvesView(APIView):
    """Backfills duration curves for every eligible activity - mirrors
    backend_java's DurationCurveRecomputeService/CurveController#recompute. Nothing else ever
    computes a duration curve for an activity that already exists (in particular, ImportReader-
    equivalent restores raw Record rows but never recomputes curves from them), so every
    activity restored from an export has none until this runs. Streamed like
    RecomputeAthleteStatsView, same reasoning.
    """

    def post(self, request: Request, id: str) -> StreamingHttpResponse:
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, id):
            raise PermissionDenied("You do not have write access to that athlete's data.")
        athlete = get_object_or_404(User, pk=id)
        response = StreamingHttpResponse(_recompute_curves_stream(athlete), content_type="text/event-stream")
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response


_THRESHOLD_FIELDS = ("ftp", "critical_run_power", "threshold_pace")


def _validate_threshold_field(field: str | None) -> str:
    if field not in _THRESHOLD_FIELDS:
        raise ValidationError({"field": "Must be one of ftp, critical_run_power, threshold_pace."})
    return field


def _decay_object(athlete: User, field: str, current: ThresholdHistory) -> dict | None:
    """issue #485: anchor_value/anchor_effective_from/decaying_since/target for a currently-
    decaying field - None otherwise. Keyed off the CURRENT row's own kind (checked by the
    caller, threshold_summary_for_field), not the athlete's live threshold_decay_enabled flag,
    so a now-disabled athlete with a leftover decayed row from when decay was on still gets a
    correctly-computed object."""
    anchor = _latest_entry(athlete, field, include_decayed=False)
    if anchor is None:
        # Shouldn't happen if current.kind == "decayed" (a decayed row can only exist after a
        # non-decayed anchor was resimulated from), but guard it anyway rather than raising.
        return None
    anchor_value = _row_value(field, anchor)
    settings = DecaySettings(
        window_days=athlete.threshold_window_days,
        sanity_pct=athlete.threshold_sanity_pct,
        tau_days=athlete.threshold_decay_tau_days,
        min_pct=athlete.threshold_decay_min_pct,
        max_pct=athlete.threshold_decay_max_pct,
        enabled=athlete.threshold_decay_enabled,
    )
    today = date.today()
    decaying_since = anchor.effective_from + timedelta(days=athlete.threshold_window_days + 1)
    load_by_day = load_by_day_for_athlete(
        athlete,
        field,
        anchor_value,
        athlete.lthr,
        anchor.effective_from - timedelta(days=settings.window_days),
        today,
        anchor_date=anchor.effective_from,
    )
    ratio = decay_load_ratio(load_by_day, anchor.effective_from, today)
    successor = current_window_value(athlete, field, as_of=today)
    target = decay_target(field, anchor_value, successor.implied_value if successor else None, ratio, settings)
    # An expired successor can leave the fallback above current effort. Slower pace takes more seconds.
    current_value = _row_value(field, current)
    target = max(target, current_value) if field == "threshold_pace" else min(target, current_value)
    return {
        "anchor_value": _seconds_to_mmss(anchor_value) if field == "threshold_pace" else round(anchor_value),
        "anchor_effective_from": anchor.effective_from,
        "decaying_since": decaying_since,
        "target": _seconds_to_mmss(target) if field == "threshold_pace" else round(target),
    }


def threshold_summary_for_field(athlete: User, field: str) -> dict:
    # Excludes correction-only rows (issue #493 - a backdated manual edit that never actually
    # took over) from current - same exclusion as _latest_entry.
    current = (
        ThresholdHistory.objects.filter(athlete=athlete, field=field)
        .exclude(is_correction_only=True)
        .order_by("-effective_from", "-id")
        .first()
    )
    if current is None:
        return {
            "value": None,
            "previous_value": None,
            "source_activity_id": None,
            "set_by_user_id": None,
            "effective_from": None,
            "stale": True,
            "kind": None,
            "decay": None,
        }
    # issue #485: "previous" additionally skips decayed rows, so it always means the last real
    # measurement/correction, not a daily-shifting decayed value (plan-485/README.md's resolved
    # design decision) - a separate, bounded query rather than slicing [:2] off one queryset.
    previous = (
        ThresholdHistory.objects.filter(athlete=athlete, field=field, effective_from__lt=current.effective_from)
        .exclude(is_correction_only=True)
        .exclude(kind="decayed")
        .order_by("-effective_from", "-id")
        .first()
    )

    def _value(entry: ThresholdHistory) -> int | str:
        return entry.value_pace if field == "threshold_pace" else entry.value_numeric

    return {
        "value": _value(current),
        "previous_value": _value(previous) if previous is not None else None,
        "source_activity_id": current.source_activity_id,
        "set_by_user_id": current.set_by_id,
        "effective_from": current.effective_from,
        "stale": is_stale(athlete, field),
        "kind": current.kind,
        "decay": _decay_object(athlete, field, current) if current.kind == "decayed" else None,
    }


class AthleteThresholdsView(APIView):
    """GET /v1/athletes/<id>/thresholds - current FTP/critical_run_power/threshold_pace plus
    each one's previous value and whether its source activity has aged out of the athlete's
    rolling window (see athletes/threshold_history.py). A plain cache read plus a date
    comparison - no recompute happens here, so it's cheap enough for the dashboard to call on
    every view. A stale field is never silently corrected; the dashboard offers a manual
    refresh (see RefreshThresholdView) instead."""

    def get(self, request: Request, id: str) -> Response:
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, id):
            raise PermissionDenied("You do not have access to that athlete's data.")
        athlete = get_object_or_404(User, pk=id)
        return Response({field: threshold_summary_for_field(athlete, field) for field in _THRESHOLD_FIELDS})


class ThresholdHistoryListView(APIView):
    """GET /v1/athletes/<id>/threshold-history?field=... - the full ledger for one field, most
    recent first, each entry linking to the activity whose effort set it. Backs the history
    screen the dashboard's per-field links lead to."""

    def get(self, request: Request, id: str) -> Response:
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, id):
            raise PermissionDenied("You do not have access to that athlete's data.")
        athlete = get_object_or_404(User, pk=id)
        field = _validate_threshold_field(request.query_params.get("field"))

        entries = ThresholdHistory.objects.filter(athlete=athlete, field=field).order_by("-effective_from", "-id")
        data = [
            {
                "value": entry.value_pace if field == "threshold_pace" else entry.value_numeric,
                "source_activity_id": entry.source_activity_id,
                "set_by_user_id": entry.set_by_id,
                "effective_from": entry.effective_from,
                "current_from": entry.current_from,
                "kind": entry.kind,
                "is_correction_only": entry.is_correction_only,
                "created_at": entry.created_at,
            }
            for entry in entries
        ]
        return Response({"field": field, "data": data})


class RefreshThresholdView(APIView):
    """POST /v1/athletes/<id>/thresholds/refresh?field=... - the dashboard's manual "refresh
    now" action for a stale field: re-runs the same cheap current-window computation the ingest
    hook uses, on demand rather than waiting for the next activity. Returns the updated summary
    for every field (same shape as AthleteThresholdsView), since a manual refresh is rare enough
    that recomputing all three is negligible and simplest for the frontend to consume."""

    def post(self, request: Request, id: str) -> Response:
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, id):
            raise PermissionDenied("You do not have write access to that athlete's data.")
        athlete = get_object_or_404(User, pk=id)
        field = _validate_threshold_field(request.query_params.get("field"))

        refresh_field(athlete, field)
        athlete.refresh_from_db()
        threshold_suggestions.invalidate(athlete.id)
        return Response({f: threshold_summary_for_field(athlete, f) for f in _THRESHOLD_FIELDS})


def _recompute_threshold_history_stream(athlete: User, field: str) -> Iterator[str]:
    # `field` is only ever used to filter/branch, never echoed back into the emitted text -
    # same convention as the sibling _recompute_stream's `kind` above, which keeps a validated
    # but still request-controlled string out of the response body entirely (CodeQL flags the
    # dataflow from request.query_params through here as a reflected-XSS pattern even though
    # _validate_threshold_field's whitelist check already makes it safe).
    # Outside a transaction, rebuild_history_stream's own transaction-scoped lock can't hold, so
    # this holds the session lock instead - taken, used and released here, on this one thread's
    # connection, since a session lock belongs to the connection that took it. The view has
    # already checked the lock was free (a 409 otherwise); losing a race for it since then is an
    # error event rather than a silent wait.
    total = 0
    try:
        with rebuild_lock.session_lock(athlete.id, background=False):
            for current, total in rebuild_history_stream(athlete, field):
                yield f"data: {json.dumps({'current': current, 'total': total})}\n\n"
    except ConflictError:
        yield f"event: error\ndata: {json.dumps({'message': rebuild_lock.BUSY_MESSAGE})}\n\n"
        return
    threshold_suggestions.invalidate(athlete.id)
    yield f"event: done\ndata: {json.dumps({'total': total})}\n\n"


class RecomputeThresholdHistoryView(APIView):
    """POST /v1/athletes/<id>/recompute-threshold-history?field=... - rebuilds the entire
    history ledger for one field from scratch, replaying the athlete's activities oldest-first
    (see athletes/threshold_history.py::rebuild_history_stream). For bootstrapping history on an
    existing account, or after changing the window/sanity-check settings. Streamed like the
    other bulk recomputes - an athlete can have thousands of activities."""

    def post(self, request: Request, id: str) -> StreamingHttpResponse:
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, id):
            raise PermissionDenied("You do not have write access to that athlete's data.")
        athlete = get_object_or_404(User, pk=id)
        field = _validate_threshold_field(request.query_params.get("field"))

        # Before the response starts, with a request's short wait: a rebuild already running for
        # this athlete (a merge's background job, say) is a 409 now, as in backend_java, rather
        # than a stream that waits silently for minutes and is cut off by CloudFront's timeout.
        rebuild_lock.wait_until_free(athlete.id)
        response = StreamingHttpResponse(
            _recompute_threshold_history_stream(athlete, field), content_type="text/event-stream"
        )
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response


class BestEffortExcludeView(APIView):
    def delete(self, request: Request, id: str, activity_id: str) -> Response:
        _require_read(request, id)
        kind = request.query_params.get("kind")
        if not kind or kind not in dict(BestEffort.KIND_CHOICES):
            raise ValidationError(
                {"kind": "Must be one of cycling_hr, cycling_power, running_hr, running_pace, running_power."}
            )
        BestEffort.objects.filter(athlete_id=id, kind=kind, activity_id=activity_id).delete()
        return Response(status=204)


class BestEffortRecomputeView(APIView):
    # Runs via Celery + polling, not a synchronous StreamingHttpResponse (the original
    # implementation) - a full account (thousands of activities) can take longer than
    # gunicorn's sync-worker timeout, which streaming alone doesn't avoid since the
    # request is still held open for the whole duration either way. See
    # athletes/tasks.py's run_best_effort_recompute for the actual work.
    def post(self, request: Request, id: str) -> Response:
        _require_write(request, id)
        athlete = get_object_or_404(User, pk=id)
        kind = request.query_params.get("kind") or None
        if kind and kind not in dict(BestEffort.KIND_CHOICES):
            raise ValidationError(
                {"kind": "Must be one of cycling_hr, cycling_power, running_hr, running_pace, running_power."}
            )

        job = BestEffortRecomputeJob.objects.create(athlete=athlete, kind=kind or "")
        run_best_effort_recompute.delay(job.id)

        response = Response(BestEffortRecomputeJobSerializer(job).data, status=202)
        response["Location"] = f"/v1/athletes/{id}/best-efforts/recompute/{job.id}"
        response["Retry-After"] = "5"
        return response


class BestEffortRecomputeJobDetailView(APIView):
    def get(self, request: Request, id: str, job_id: str) -> Response:
        job = get_object_or_404(BestEffortRecomputeJob, pk=job_id, athlete_id=id)
        _require_read(request, job.athlete_id)

        response = Response(BestEffortRecomputeJobSerializer(job).data)
        if job.status in ("queued", "processing"):
            response["Retry-After"] = "5"
        return response


class ThresholdRebuildJobDetailView(APIView):
    """Progress of a ThresholdRebuildJob - what the merge dialog polls when the athlete chooses
    to wait for the rebuild. Retry-After (seconds) while the job is unfinished. Mirrors
    backend_java's ThresholdRebuildJobController."""

    def get(self, request: Request, id: str, job_id: str) -> Response:
        # Access first, as Java does: looking the job up first would answer 404 or 403 depending
        # on whether the id exists, telling a caller without access which job ids are real.
        _require_read(request, id)
        job = get_object_or_404(ThresholdRebuildJob, pk=job_id, athlete_id=id)

        response = Response(ThresholdRebuildJobSerializer(job).data)
        if job.status in ("queued", "processing"):
            response["Retry-After"] = "2"
        return response


class RunningPowerSourceRecomputeView(APIView):
    # Issue #503 (phase 2): PATCHing running_power_source alone never retroactively changes an
    # already-imported run (see Activity.power_source's own docstring) - this is the separate,
    # explicit action that does. Runs via Celery + polling, same reasoning/shape as
    # BestEffortRecomputeView above - unbounded (every historical run), so it needs the same
    # "don't hold the request open" treatment. See athletes/tasks.py's
    # recompute_running_power_source for the actual work.
    def post(self, request: Request, id: str) -> Response:
        _require_write(request, id)
        athlete = get_object_or_404(User, pk=id)

        job = RunningPowerSourceRecomputeJob.objects.create(athlete=athlete)
        run_running_power_source_recompute.delay(job.id)

        response = Response(RunningPowerSourceRecomputeJobSerializer(job).data, status=202)
        response["Location"] = f"/v1/athletes/{id}/running-power-source/recompute/{job.id}"
        response["Retry-After"] = "5"
        return response


class RunningPowerSourceRecomputeJobDetailView(APIView):
    def get(self, request: Request, id: str, job_id: str) -> Response:
        job = get_object_or_404(RunningPowerSourceRecomputeJob, pk=job_id, athlete_id=id)
        _require_read(request, job.athlete_id)

        response = Response(RunningPowerSourceRecomputeJobSerializer(job).data)
        if job.status in ("queued", "processing"):
            response["Retry-After"] = "5"
        return response


class BestEffortTrimView(APIView):
    def post(self, request: Request, id: str) -> Response:
        _require_write(request, id)
        athlete = get_object_or_404(User, pk=id)
        from uploads.processing import trim_best_efforts

        trim_best_efforts(athlete)
        return Response(status=204)


class ThresholdSuggestionListView(APIView):
    """GET /v1/athletes/<id>/threshold-suggestions - a cached (24h, explicitly invalidated on
    anything that could change it - see threshold_suggestions.invalidate) list of actionable
    threshold suggestions: a qualifying effort the sanity band rejected ("rejected"), or a
    current value about to age out of the window with nothing dismissing it ("upcoming_drop"/
    "race_will_refresh"). See threshold_suggestions.py for the assembly logic."""

    def get(self, request: Request, id: str) -> Response:
        _require_read(request, id)
        athlete = get_object_or_404(User, pk=id)
        return Response({"data": threshold_suggestions.list_suggestions(athlete)})


class ThresholdSuggestionAcceptView(APIView):
    """POST .../threshold-suggestions/<suggestion_id>/accept - accepts a "rejected" candidate as
    real, recording it as a genuine ledger entry (bypassing the sanity band for this activity
    from now on). DELETE undoes it, reverting to the normal windowed recompute."""

    def post(self, request: Request, id: str, suggestion_id: str) -> Response:
        _require_write(request, id)
        athlete = get_object_or_404(User, pk=id)
        entry = threshold_suggestions.accept(athlete, suggestion_id)
        if entry is None:
            raise NotFound("No such suggestion.")
        return Response(
            {
                "value": entry.value_pace if entry.field == "threshold_pace" else entry.value_numeric,
                "source_activity_id": entry.source_activity_id,
                "effective_from": entry.effective_from,
                "current_from": entry.current_from,
                "created_at": entry.created_at,
            }
        )

    def delete(self, request: Request, id: str, suggestion_id: str) -> Response:
        _require_write(request, id)
        athlete = get_object_or_404(User, pk=id)
        field, activity_id = _parse_suggestion_id(suggestion_id, expected_kind="rejected")
        threshold_suggestions.undo_accept(athlete, field, activity_id)
        return Response(status=204)


def _truthy(value) -> bool:
    """Lenient on purpose: a preview flag that's misread saves the change for real, so any common
    spelling of true counts (True, 1, "1", "true", "yes") - matching Jackson's coercion on Java."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 1
    return isinstance(value, str) and value.lower() in ("1", "true", "yes")


class ThresholdExclusionListView(APIView):
    """Issue #616. GET .../threshold-exclusions lists the athlete's exclusions (optionally only
    one field's, or one activity's). POST excludes an activity from one field's threshold
    detection and rebuilds that field's ledger from the activity's date; `preview: true` returns
    the same effect without saving anything."""

    def get(self, request: Request, id: str) -> Response:
        _require_read(request, id)
        athlete = get_object_or_404(User, pk=id)
        rows = threshold_exclusions.list_exclusions(
            athlete, field=request.query_params.get("field"), activity_id=request.query_params.get("activity_id")
        )
        return Response({"data": [threshold_exclusions.exclusion_wire(row) for row in rows]})

    def post(self, request: Request, id: str) -> Response:
        sub = _require_write(request, id)
        athlete = get_object_or_404(User, pk=id)
        activity_id = request.data.get("activity_id")
        if not activity_id:
            raise ValidationError({"activity_id": "This field is required."})
        set_by = athlete if sub == id else get_object_or_404(User, pk=sub)
        effect = threshold_exclusions.exclude(
            athlete,
            request.data.get("field"),
            activity_id,
            set_by=set_by,
            preview=_truthy(request.data.get("preview", False)),
        )
        return Response(threshold_exclusions.effect_wire(effect))


class ThresholdExclusionDetailView(APIView):
    """Issue #616. DELETE .../threshold-exclusions/{field}/{activity_id} removes an exclusion, so
    the activity counts again, and rebuilds that field's ledger from its date. `?preview=true`
    returns the effect without saving anything."""

    def delete(self, request: Request, id: str, field: str, activity_id: str) -> Response:
        _require_write(request, id)
        athlete = get_object_or_404(User, pk=id)
        effect = threshold_exclusions.include(
            athlete, field, activity_id, preview=_truthy(request.query_params.get("preview", "false"))
        )
        return Response(threshold_exclusions.effect_wire(effect))


class ThresholdSuggestionDismissView(APIView):
    """POST .../threshold-suggestions/<suggestion_id>/dismiss - silences one specific suggestion
    occurrence (see ThresholdSuggestionDismissal.key's docstring for what makes an occurrence
    "specific" - a dismissal never silences a genuinely different future one). DELETE undoes it."""

    def post(self, request: Request, id: str, suggestion_id: str) -> Response:
        _require_write(request, id)
        athlete = get_object_or_404(User, pk=id)
        if not threshold_suggestions.dismiss(athlete, suggestion_id):
            raise NotFound("No such suggestion.")
        return Response(status=204)

    def delete(self, request: Request, id: str, suggestion_id: str) -> Response:
        _require_write(request, id)
        athlete = get_object_or_404(User, pk=id)
        field, kind, key = _parse_dismiss_suggestion_id(suggestion_id)
        threshold_suggestions.undo_dismiss(athlete, field, kind, key)
        return Response(status=204)


def _parse_suggestion_id(suggestion_id: str, expected_kind: str) -> tuple[str, str]:
    """field:kind:key -> (field, key), raising 404 (not 400 - this is a resource lookup, not a
    body-validation failure) for a malformed id or the wrong kind for this action."""
    parts = suggestion_id.split(":", 2)
    if len(parts) != 3 or parts[0] not in _THRESHOLD_FIELDS or parts[1] != expected_kind:
        raise NotFound("No such suggestion.")
    return parts[0], parts[2]


def _parse_dismiss_suggestion_id(suggestion_id: str) -> tuple[str, str, str]:
    parts = suggestion_id.split(":", 2)
    if len(parts) != 3 or parts[0] not in _THRESHOLD_FIELDS or parts[1] not in ("rejected", "upcoming_drop"):
        raise NotFound("No such suggestion.")
    return parts[0], parts[1], parts[2]
