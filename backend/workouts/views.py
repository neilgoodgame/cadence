from typing import Any

from django.db.models import Avg, Count
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from activities.models import Activity, Lap, Record, Tag
from activities.serializers import TagAttachSerializer, TagSerializer
from athletes.zones import reference_for
from core.auth_context import get_effective_athlete_id
from core.permissions import user_may_read, user_may_write

from .calculations import compute_chart_preview, compute_duration_and_tss, normalize_power_units
from .match_scan import scannability_error, total_planned_distance_meters
from .models import Workout, WorkoutFolder, WorkoutMatchScan, WorkoutStep, WorkoutTag
from .serializers import (
    WorkoutCreateSerializer,
    WorkoutDetailSerializer,
    WorkoutFolderSerializer,
    WorkoutMatchComparisonSerializer,
    WorkoutMatchScanCreateSerializer,
    WorkoutMatchScanSerializer,
    WorkoutMatchSerializer,
    WorkoutSerializer,
    WorkoutUpdateSerializer,
    clean_step_tree,
    remembered_target_styles,
)
from .tasks import run_workout_match_scan_task

MATCH_METHODS = ("auto", "manual", "all")
SORT_OPTIONS = {
    "recent": ["-updated_at"],
    "name": ["name"],
    "duration": ["-duration"],
    "tss": ["-tss"],
}


def _closeness(actual: float, planned: float) -> float | None:
    if not planned:
        return None
    return round(max(0.0, min(1.0, 1 - abs(actual - planned) / planned)), 2)


def _is_auto_matched(activity: Activity) -> bool:
    return activity.tags.filter(name="Auto-matched", origin="auto").exists()


def _require_read(request: Request, athlete_id: str) -> None:
    sub, _ = get_effective_athlete_id(request)
    if not user_may_read(sub, athlete_id):
        raise PermissionDenied("You do not have access to that athlete's data.")


def _require_write(request: Request, athlete_id: str) -> None:
    sub, _ = get_effective_athlete_id(request)
    if not user_may_write(sub, athlete_id):
        raise PermissionDenied("You do not have write access to that athlete's data.")


def _create_steps(workout: Workout, steps_data: list[dict[str, Any]], parent: WorkoutStep | None = None) -> None:
    for index, step in enumerate(steps_data):
        row = WorkoutStep.objects.create(
            workout=workout,
            parent=parent,
            order=index,
            kind=step["kind"],
            end_type=step.get("end_type"),
            duration=step.get("duration"),
            distance=step.get("distance"),
            target_type=step.get("target_type"),
            target_low=step.get("target_low"),
            target_high=step.get("target_high"),
            target_style=step.get("target_style"),
            power_unit=step.get("power_unit") or "pct_ftp",
            target2_type=step.get("target2_type") or "none",
            target2_low=step.get("target2_low"),
            target2_high=step.get("target2_high"),
            repeat=step.get("repeat") or 1,
            note=step.get("note") or "",
        )
        if step["kind"] == "repeat":
            _create_steps(workout, step.get("children") or [], parent=row)


def _replace_steps(workout: Workout, steps_data: list[dict[str, Any]]) -> None:
    cleaned = clean_step_tree(steps_data, remembered_target_styles(workout.steps.all()))
    workout.steps.all().delete()
    _create_steps(workout, cleaned)
    zone_type = "bike_power" if workout.sport == "bike" else "run_power"
    power_reference = reference_for(workout.created_by, zone_type)
    pace_reference = reference_for(workout.created_by, "pace")
    normalized = normalize_power_units(cleaned, power_reference)
    duration, tss = compute_duration_and_tss(normalized, workout.sport, pace_reference)
    workout.duration = duration
    workout.tss = tss
    workout.chart_preview = compute_chart_preview(normalized, workout.sport, pace_reference)
    workout.save(update_fields=["duration", "tss", "chart_preview", "updated_at"])


def _resolve_folder(folder_id: str | None, athlete_id: str) -> WorkoutFolder | None:
    if not folder_id:
        return None
    return get_object_or_404(WorkoutFolder, pk=folder_id, created_by_id=athlete_id)


def _attach_tags_by_name(workout: Workout, athlete_id: str, names: list[str]) -> None:
    """Create-time convenience, mirroring tag_activity's own get-or-create-by-name (same shared
    Tag catalog) - lets create_workout/POST accept plain tag names instead of requiring a
    separate attach call per tag right after creation."""
    for name in names:
        tag, _created = Tag.objects.get_or_create(athlete_id=athlete_id, name=name, defaults={"origin": "manual"})
        WorkoutTag.objects.get_or_create(workout=workout, tag=tag)


class WorkoutListView(APIView):
    def get(self, request: Request) -> Response:
        sub, athlete_id = get_effective_athlete_id(request)
        _require_read(request, athlete_id)

        workouts = Workout.objects.filter(created_by_id=athlete_id)

        folder_id = request.query_params.get("folder_id")
        if folder_id:
            workouts = workouts.filter(folder_id=folder_id)
        tag = request.query_params.get("tag")
        if tag:
            workouts = workouts.filter(workout_tags__tag__name=tag)
        sport = request.query_params.get("sport")
        if sport:
            workouts = workouts.filter(sport=sport)
        search = request.query_params.get("search")
        if search:
            workouts = workouts.filter(name__icontains=search)

        sort = request.query_params.get("sort", "recent")
        if sort == "used":
            workouts = workouts.annotate(uses=Count("scheduled_workouts")).order_by("-uses")
        else:
            if sort not in SORT_OPTIONS:
                raise ValidationError({"sort": "Must be one of recent, name, duration, tss, used."})
            workouts = workouts.order_by(*SORT_OPTIONS[sort])

        return Response({"data": WorkoutSerializer(workouts, many=True).data})

    def post(self, request: Request) -> Response:
        sub, athlete_id = get_effective_athlete_id(request)
        _require_write(request, athlete_id)

        serializer = WorkoutCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        workout = Workout.objects.create(
            created_by_id=athlete_id,
            name=serializer.validated_data["name"],
            sport=serializer.validated_data["sport"],
            folder=_resolve_folder(serializer.validated_data.get("folder_id"), athlete_id),
        )
        _attach_tags_by_name(workout, athlete_id, serializer.validated_data.get("tags", []))
        _replace_steps(workout, serializer.validated_data["steps"])

        return Response(WorkoutSerializer(workout).data, status=201)


class WorkoutDetailView(APIView):
    def get(self, request: Request, id: str) -> Response:
        sub, _ = get_effective_athlete_id(request)
        workout = get_object_or_404(Workout, pk=id)
        if not user_may_read(sub, workout.created_by_id):
            raise PermissionDenied("You do not have access to that athlete's data.")
        return Response(WorkoutDetailSerializer(workout).data)

    def patch(self, request: Request, id: str) -> Response:
        sub, _ = get_effective_athlete_id(request)
        workout = get_object_or_404(Workout, pk=id)
        if not user_may_write(sub, workout.created_by_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")

        serializer = WorkoutUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        update_fields = []
        if "name" in serializer.validated_data:
            workout.name = serializer.validated_data["name"]
            update_fields.append("name")
        if "folder_id" in serializer.validated_data:
            workout.folder = _resolve_folder(serializer.validated_data["folder_id"], workout.created_by_id)
            update_fields.append("folder")
        if update_fields:
            workout.save(update_fields=[*update_fields, "updated_at"])

        if "steps" in serializer.validated_data:
            _replace_steps(workout, serializer.validated_data["steps"])

        return Response(WorkoutSerializer(workout).data)

    def delete(self, request: Request, id: str) -> Response:
        sub, _ = get_effective_athlete_id(request)
        workout = get_object_or_404(Workout, pk=id)
        if not user_may_write(sub, workout.created_by_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")
        workout.delete()
        return Response(status=204)


class WorkoutTagView(APIView):
    """Attach a tag to a workout - mirrors ActivityTagView exactly, against the same shared
    Tag catalog (see activities/views.py)."""

    def post(self, request: Request, id: str) -> Response:
        workout = get_object_or_404(Workout, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, workout.created_by_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")

        serializer = TagAttachSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        if data.get("tag_id"):
            tag = get_object_or_404(Tag, pk=data["tag_id"], athlete_id=workout.created_by_id)
        else:
            tag, _created = Tag.objects.get_or_create(
                athlete_id=workout.created_by_id, name=data["name"], defaults={"origin": "manual"}
            )

        WorkoutTag.objects.get_or_create(workout=workout, tag=tag)
        return Response({"workout_id": workout.id, "tag": TagSerializer(tag).data}, status=201)


class WorkoutUntagView(APIView):
    """Detach a tag from a workout - mirrors ActivityUntagView exactly."""

    def delete(self, request: Request, id: str, tag_id: str) -> Response:
        workout = get_object_or_404(Workout, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, workout.created_by_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")

        link = get_object_or_404(WorkoutTag, workout=workout, tag_id=tag_id)
        if link.tag.origin == "auto":
            raise PermissionDenied("Auto-applied tags cannot be removed.")
        link.delete()
        return Response(status=204)


class WorkoutFolderListView(APIView):
    def get(self, request: Request) -> Response:
        sub, athlete_id = get_effective_athlete_id(request)
        _require_read(request, athlete_id)
        folders = WorkoutFolder.objects.filter(created_by_id=athlete_id).annotate(count=Count("workouts"))
        return Response({"data": WorkoutFolderSerializer(folders, many=True).data})

    def post(self, request: Request) -> Response:
        sub, athlete_id = get_effective_athlete_id(request)
        _require_write(request, athlete_id)

        name = (request.data.get("name") or "").strip()
        if not name:
            raise ValidationError({"name": "This field is required."})
        if WorkoutFolder.objects.filter(created_by_id=athlete_id, name=name).exists():
            raise ValidationError({"name": "A folder with this name already exists."})

        folder = WorkoutFolder.objects.create(created_by_id=athlete_id, name=name)
        folder.count = 0
        return Response(WorkoutFolderSerializer(folder).data, status=201)


class WorkoutFolderDetailView(APIView):
    def patch(self, request: Request, id: str) -> Response:
        sub, _ = get_effective_athlete_id(request)
        folder = get_object_or_404(WorkoutFolder, pk=id)
        if not user_may_write(sub, folder.created_by_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")

        name = request.data.get("name")
        if name is not None:
            name = name.strip()
            if (
                WorkoutFolder.objects.filter(created_by_id=folder.created_by_id, name=name)
                .exclude(pk=folder.pk)
                .exists()
            ):
                raise ValidationError({"name": "A folder with this name already exists."})
            folder.name = name
            folder.save(update_fields=["name"])

        folder.count = folder.workouts.count()
        return Response(WorkoutFolderSerializer(folder).data)

    def delete(self, request: Request, id: str) -> Response:
        sub, _ = get_effective_athlete_id(request)
        folder = get_object_or_404(WorkoutFolder, pk=id)
        if not user_may_write(sub, folder.created_by_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")
        folder.delete()
        return Response(status=204)


class WorkoutMatchListView(APIView):
    def get(self, request: Request, id: str) -> Response:
        sub, _ = get_effective_athlete_id(request)
        workout = get_object_or_404(Workout, pk=id)
        if not user_may_read(sub, workout.created_by_id):
            raise PermissionDenied("You do not have access to that athlete's data.")

        method = request.query_params.get("method", "all")
        if method not in MATCH_METHODS:
            raise ValidationError({"method": "Must be one of auto, manual, all."})

        matches = []
        for activity in Activity.objects.filter(workout_id=id).order_by("-start_date"):
            is_auto = _is_auto_matched(activity)
            activity_method = "auto" if is_auto else "manual"
            if method != "all" and activity_method != method:
                continue
            matches.append(
                {
                    "activity_id": activity.id,
                    "name": activity.name,
                    "date": activity.start_date.date(),
                    "method": activity_method,
                    "confidence": _closeness(activity.moving_time, workout.duration) if is_auto else None,
                    "compliance": _closeness(activity.tss, workout.tss),
                    "tss": activity.tss,
                    "moving_time": activity.moving_time,
                    "distance_km": activity.distance_km,
                    "avg_power": activity.avg_power,
                }
            )
        return Response({"data": WorkoutMatchSerializer(matches, many=True).data})


def build_match_comparison_rows(workout_id: str) -> list[dict[str, Any]]:
    """Richer per-match data for the workout comparison screen (avg HR, aerobic efficiency,
    environment/core-temp averages, work-block-only power) - shared by WorkoutMatchComparisonView
    and the get_workout_matches MCP tool (workouts/mcp.py), so both expose identical data. Split
    out from WorkoutMatchListView's plain match list above so that view's lighter-weight callers
    (MatchedWorkoutCard, the workout detail screen's "linked activities" list) don't pay for the
    extra aggregate queries this needs. Both extra data sources are fetched as one batch query
    across every matched activity at once, not a per-activity loop, so cost doesn't scale with
    match count. Caller is responsible for the read-permission check - this assumes the workout
    id has already been validated as readable."""
    activities = list(Activity.objects.filter(workout_id=workout_id).order_by("start_date"))
    activity_ids = [a.id for a in activities]

    # Duration-weighted average of avg_power/avg_hr across each activity's work-block laps -
    # not a bare mean-of-laps, since block laps can differ in length. Power and HR are
    # tracked independently (a lap missing one shouldn't skew the other's duration total).
    power_totals: dict[str, list[float]] = {}
    hr_totals: dict[str, list[float]] = {}
    for row in Lap.objects.filter(activity_id__in=activity_ids, workout_step__kind="block").values(
        "activity_id", "avg_power", "avg_hr", "duration"
    ):
        duration = row["duration"]
        if not duration:
            continue
        if row["avg_power"] is not None:
            totals = power_totals.setdefault(row["activity_id"], [0.0, 0])
            totals[0] += row["avg_power"] * duration
            totals[1] += duration
        if row["avg_hr"] is not None:
            totals = hr_totals.setdefault(row["activity_id"], [0.0, 0])
            totals[0] += row["avg_hr"] * duration
            totals[1] += duration
    work_block_avg_power = {
        activity_id: round(weighted_sum / total_duration)
        for activity_id, (weighted_sum, total_duration) in power_totals.items()
        if total_duration
    }
    work_block_avg_hr = {
        activity_id: round(weighted_sum / total_duration)
        for activity_id, (weighted_sum, total_duration) in hr_totals.items()
        if total_duration
    }

    avg_core_temp = {
        row["activity_id"]: round(row["avg_core_temp"], 1)
        for row in Record.objects.filter(activity_id__in=activity_ids)
        .values("activity_id")
        .annotate(avg_core_temp=Avg("core_temp"))
        if row["avg_core_temp"] is not None
    }

    rows = []
    for activity in activities:
        ef = (
            round(activity.avg_power / activity.avg_hr, 3)
            if activity.avg_power is not None and activity.avg_hr
            else None
        )
        rows.append(
            {
                "activity_id": activity.id,
                "name": activity.name,
                "date": activity.start_date.date(),
                "moving_time": activity.moving_time,
                "avg_power": activity.avg_power,
                "avg_hr": activity.avg_hr,
                "ef": ef,
                "work_block_avg_power": work_block_avg_power.get(activity.id),
                "work_block_avg_hr": work_block_avg_hr.get(activity.id),
                "avg_core_temp": avg_core_temp.get(activity.id),
                "avg_air_temp": activity.avg_air_temp,
                "avg_humidity": activity.avg_humidity,
                "tss": activity.tss,
            }
        )
    return rows


class WorkoutMatchComparisonView(APIView):
    """See build_match_comparison_rows above for the shared query logic."""

    def get(self, request: Request, id: str) -> Response:
        sub, _ = get_effective_athlete_id(request)
        workout = get_object_or_404(Workout, pk=id)
        if not user_may_read(sub, workout.created_by_id):
            raise PermissionDenied("You do not have access to that athlete's data.")

        rows = build_match_comparison_rows(id)
        return Response({"data": WorkoutMatchComparisonSerializer(rows, many=True).data})


DEFAULT_MATCH_SCAN_EXCLUDED_STEP_KINDS = ["warmup", "cool"]


class WorkoutMatchScanCreateView(APIView):
    def post(self, request: Request, id: str) -> Response:
        sub, _ = get_effective_athlete_id(request)
        workout = get_object_or_404(Workout, pk=id)
        if not user_may_write(sub, workout.created_by_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")

        body_serializer = WorkoutMatchScanCreateSerializer(data=request.data)
        body_serializer.is_valid(raise_exception=True)
        excluded_step_kinds = body_serializer.validated_data.get(
            "excluded_step_kinds", DEFAULT_MATCH_SCAN_EXCLUDED_STEP_KINDS
        )
        duration_basis = body_serializer.validated_data.get("duration_basis", "time")
        smooth_power = body_serializer.validated_data.get("smooth_power", False)
        correlation_basis = body_serializer.validated_data.get("correlation_basis", "power")

        error = scannability_error(
            workout, excluded_kinds=frozenset(excluded_step_kinds), correlation_basis=correlation_basis
        )
        if error:
            raise ValidationError({"workout": error})
        if duration_basis == "distance" and total_planned_distance_meters(workout) <= 0:
            raise ValidationError({"duration_basis": "This workout has no determinable planned distance to scan by."})

        # At most one active scan per workout - a re-POST while one is queued/processing just
        # hands back that scan's id rather than starting a duplicate, loosely mirroring
        # dataexport.ExportJob's one-active-job-per-athlete constraint. Its kind/basis/smoothing
        # selection is whatever the FIRST of the concurrent requests set - a second request's
        # selection is ignored in that case, same as any other field would be.
        existing = WorkoutMatchScan.objects.filter(workout_id=id, status__in=["queued", "processing"]).first()
        scan = existing or WorkoutMatchScan.objects.create(
            workout=workout,
            excluded_step_kinds=excluded_step_kinds,
            duration_basis=duration_basis,
            smooth_power=smooth_power,
            correlation_basis=correlation_basis,
        )
        if not existing:
            run_workout_match_scan_task.delay(scan.id)

        response = Response(WorkoutMatchScanSerializer(scan).data, status=202)
        response["Location"] = f"/v1/workouts/{id}/match-scans/{scan.id}"
        response["Retry-After"] = "5"
        return response


class WorkoutMatchScanDetailView(APIView):
    def get(self, request: Request, id: str, scan_id: str) -> Response:
        sub, _ = get_effective_athlete_id(request)
        scan = get_object_or_404(WorkoutMatchScan.objects.select_related("workout"), pk=scan_id, workout_id=id)
        if not user_may_read(sub, scan.workout.created_by_id):
            raise PermissionDenied("You do not have access to that athlete's data.")

        response = Response(WorkoutMatchScanSerializer(scan).data)
        if scan.status in ("queued", "processing"):
            response["Retry-After"] = "5"
        return response
