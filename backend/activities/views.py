import json
from collections import defaultdict
from datetime import date
from typing import Any

from django.db import transaction
from django.db.models import Count, Exists, F, FloatField, Min, OuterRef, Q, Value
from django.db.models.functions import Coalesce, Mod
from django.http import HttpResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import User
from activities.running_power import sanitize_sample
from athletes import rebuild_lock, threshold_suggestions
from athletes.models import ThresholdHistory
from athletes.threshold_history import invalidate_activity_anchors, sync_profile_from_history
from core.auth_context import get_effective_athlete_id
from core.cql import compile_ast_to_q, parse, resolve_order_by
from core.exceptions import ConflictError, UnprocessableEntityError
from core.pagination import CadenceCursorPagination
from core.permissions import user_may_read, user_may_write
from courses.views import preview_settings
from gear.mileage import (
    apply_bike_change,
    apply_duplicate_change,
    apply_shoe_change,
    gear_time_seconds,
    remove_bike_totals,
    round_hours,
)
from gear.models import Bike, Shoe
from uploads.processing import (
    backfill_extended_stats,
    compute_decoupling_and_durability_for_activity,
    hr_series_for,
    rate_activity,
    recompute_after_duplicate_change,
    training_effect_label,
)
from uploads.serializers import UploadSerializer
from uploads.services import create_activity_upload
from workouts.inference import infer_workout
from workouts.match_scan import DURATION_TOLERANCE_SECONDS, rank_workouts_for_activity
from workouts.models import Workout

from . import (
    activity_source_service,
    stream_clean_service,
    stream_flag_service,
    stream_patch_service,
    stream_repair_proposal,
)
from .comments import resolve_parent_comment
from .deferred_rebuild import deferred_threshold_rebuild
from .elevation import SECTION_SPORTS, ensure_elevation, rebuild_elevation, sections_payload
from .lap_derivation import replace_laps_with_derived
from .match_preferences import apply_match_rename, apply_match_side_effects
from .merge_service import run_merge
from .models import Activity, ActivityComment, ActivityTag, DurationCurve, Record, Tag
from .overlaps import find_overlaps
from .serializers import (
    ActivityCommentCreateSerializer,
    ActivityCommentSerializer,
    ActivitySerializer,
    ActivityUpdateSerializer,
    DetachSourceSerializer,
    DurationCurveSerializer,
    LapSerializer,
    MergeActivitiesSerializer,
    RepairProposalSerializer,
    SetPrimarySourceSerializer,
    StreamCleanSerializer,
    StreamPatchSerializer,
    StreamUnpatchSerializer,
    TagAttachSerializer,
    TagNameSerializer,
    TagSerializer,
)
from .splits import SPLITS_MODES, get_activity_splits, get_custom_activity_splits
from .tag_management import rename_tag
from .unmerge_service import undo_merge

SCALAR_STREAM_FIELDS = {
    "time": "t",
    "power": "power",
    "heartrate": "heartrate",
    "cadence": "cadence",
    "altitude": "altitude",
    "distance": "distance_km",
    "speed": "speed",
    "air_temp": "air_temp",
    "humidity": "humidity",
    "core_temp": "core_temp",
    "skin_temp": "skin_temp",
    "heat_strain": "heat_strain",
}
STREAM_CHANNELS = set(SCALAR_STREAM_FIELDS) | {"latlng"}
STREAM_RESOLUTION_STEP = {"high": 1, "medium": 5, "low": 15}
# StreamsView.generate() emits these by looking a validated value up in one of these dicts
# rather than json.dumps()-ing the request-derived string directly, even though it's already
# been checked against STREAM_CHANNELS/STREAM_RESOLUTION_STEP - CodeQL's reflected-XSS query
# flags a request value reaching a streamed response regardless of validation elsewhere, since
# it doesn't trace that check. Both dicts are built once, here, from nothing but this module's
# own fixed string literals, so every value CodeQL can see originates from source code, not a
# request - the lookup key being request-derived doesn't matter, only the value's own origin.
STREAM_CHANNEL_JSON = {c: json.dumps(c) for c in STREAM_CHANNELS}
STREAM_RESOLUTION_JSON = {r: json.dumps(r) for r in STREAM_RESOLUTION_STEP}

ACTIVITY_FIELD_MAP = {
    "date": "start_date",
    "hr": "avg_hr",
    "maxhr": "max_hr",
    "tss": "tss",
    "distance": "distance_km",
    "duration": "moving_time",
    "power": "avg_power",
    "temperature": "avg_air_temp",
    "humidity": "avg_humidity",
    "avg_heat_strain": "avg_heat_strain",
    "max_heat_strain": "max_heat_strain",
    "avg_core_temp": "avg_core_temp",
    "max_core_temp": "max_core_temp",
    "avg_skin_temp": "avg_skin_temp",
    "max_skin_temp": "max_skin_temp",
    "start_weight_kg": "start_weight_kg",
    "end_weight_kg": "end_weight_kg",
    "fluids_ml": "fluids_ml",
    "sport": "sport",
    "environment": "environment",
    "name": "name",
}

# avg_hr/max_hr/avg_power are nullable (not every activity has HR or power data).
# Postgres's default NULLS ordering (NULLS FIRST for DESC, NULLS LAST for ASC) would
# otherwise put activities with no data at the very top of a descending sort - not what
# "sort by heart rate" means to a user. The value is a sentinel safely outside any real
# reading for these fields, used to push nulls to the end regardless of direction.
NULLABLE_SORT_SENTINEL = 100_000
NULLABLE_SORT_FIELDS = {
    "avg_hr",
    "max_hr",
    "avg_power",
    "avg_air_temp",
    "avg_humidity",
    "avg_heat_strain",
    "max_heat_strain",
    "avg_core_temp",
    "max_core_temp",
    "avg_skin_temp",
    "max_skin_temp",
    "start_weight_kg",
    "end_weight_kg",
    "fluids_ml",
}
# Coalesce can't infer an output_field from a bare int Value() mixed with a float column
# ("mixed types: FloatField, IntegerField") - every field in NULLABLE_SORT_FIELDS not listed
# here is an IntegerField, where the plain int sentinel already matches.
FLOAT_NULLABLE_SORT_FIELDS = {
    "avg_air_temp",
    "avg_heat_strain",
    "max_heat_strain",
    "avg_core_temp",
    "max_core_temp",
    "avg_skin_temp",
    "max_skin_temp",
    "start_weight_kg",
    "end_weight_kg",
}


def _tag_filter(value: str) -> Q:
    return Q(Exists(ActivityTag.objects.filter(activity=OuterRef("pk"), tag__name__iexact=value)))


def _require_read(request: Request, athlete_id: str) -> None:
    sub, _ = get_effective_athlete_id(request)
    if not user_may_read(sub, athlete_id):
        raise PermissionDenied("You do not have access to that athlete's data.")


def _require_write(request: Request, athlete_id: str) -> None:
    sub, _ = get_effective_athlete_id(request)
    if not user_may_write(sub, athlete_id):
        raise PermissionDenied("You do not have write access to that athlete's data.")


def _is_multisport_linked(activity: Activity) -> bool:
    return activity.sport in ("multisport", "transition") or activity.parent_activity_id is not None


def _resolve_primary_activity(activity: Activity, primary_id: str) -> Activity:
    """Validates marking `activity` as a duplicate of `primary_id`: same athlete, no
    self-links, no chains (neither side may already be a duplicate or have duplicates
    pointing the other way), and multisport parents/legs stay out entirely - their
    training load is already handled by the parent/child relationship."""
    if primary_id == activity.pk:
        raise ValidationError({"primary_activity_id": "An activity cannot be a duplicate of itself."})
    primary = get_object_or_404(Activity, pk=primary_id, athlete_id=activity.athlete_id)
    if primary.primary_activity_id is not None:
        raise ValidationError({"primary_activity_id": "The chosen primary is itself a duplicate of another activity."})
    if activity.duplicate_activities.exists():
        raise ValidationError({"primary_activity_id": "This activity has duplicates of its own; re-link those first."})
    if _is_multisport_linked(activity) or _is_multisport_linked(primary):
        raise ValidationError(
            {"primary_activity_id": "Multisport sessions and their legs cannot be linked as duplicates."}
        )
    return primary


def mark_duplicate(activity_id: str, primary_id: str) -> Activity:
    """Issue #498's MCP write-tool equivalent of PATCH .../primary_activity_id - reuses
    _resolve_primary_activity's exact validation, then runs the same post-resolution recompute
    the overlap backfill command uses, since a manual link can retroactively disqualify a
    duplicate-sourced best effort from the threshold ledger just like an automatic one does."""
    activity = get_object_or_404(Activity, pk=activity_id)
    primary = _resolve_primary_activity(activity, primary_id)
    activity.primary_activity = primary
    activity.save(update_fields=["primary_activity"])
    apply_duplicate_change(activity, was_duplicate=False, is_duplicate=True)
    recompute_after_duplicate_change(activity.athlete, from_date=activity.start_date.date())
    return activity


def unmark_duplicate(activity_id: str) -> Activity:
    """Reverses mark_duplicate - a no-op (not an error) if `activity_id` isn't currently a
    duplicate of anything."""
    activity = get_object_or_404(Activity, pk=activity_id)
    if activity.primary_activity_id is None:
        return activity
    activity.primary_activity = None
    activity.save(update_fields=["primary_activity"])
    apply_duplicate_change(activity, was_duplicate=True, is_duplicate=False)
    recompute_after_duplicate_change(activity.athlete, from_date=activity.start_date.date())
    return activity


def set_primary(activity_id: str) -> Activity:
    """Swaps which copy of a group is primary: `activity_id` - currently a duplicate - becomes
    the primary, and the old primary becomes its duplicate instead. Any *other* sibling still
    pointing at the old primary is re-pointed at the new one too, rather than left pointing at an
    activity that's now itself a duplicate - the same chain-prevention invariant
    _resolve_primary_activity enforces one link at a time."""
    activity = get_object_or_404(Activity, pk=activity_id)
    old_primary = activity.primary_activity
    if old_primary is None:
        raise ValidationError({"activity_id": "Activity is already the primary; nothing to swap."})
    # Issue #545: the recompute can start at the earliest of every activity whose duplicate
    # status changed here - this one, the old primary, and each re-pointed sibling.
    earliest_changed = activity.start_date.date()
    for sibling in old_primary.duplicate_activities.all():
        if sibling.pk != activity.pk:
            sibling.primary_activity = activity
            sibling.save(update_fields=["primary_activity"])
            earliest_changed = min(earliest_changed, sibling.start_date.date())
    old_primary.primary_activity = activity
    old_primary.save(update_fields=["primary_activity"])
    earliest_changed = min(earliest_changed, old_primary.start_date.date())
    activity.primary_activity = None
    activity.save(update_fields=["primary_activity"])
    apply_duplicate_change(old_primary, was_duplicate=False, is_duplicate=True)
    apply_duplicate_change(activity, was_duplicate=True, is_duplicate=False)
    recompute_after_duplicate_change(activity.athlete, from_date=earliest_changed)
    return activity


class ActivityCursorPagination(CadenceCursorPagination):
    ordering = ("-start_date", "-id")


class ActivityListView(APIView):
    def get(self, request: Request) -> Response:
        _, athlete_id = get_effective_athlete_id(request)
        _require_read(request, athlete_id)

        # Multisport children are reachable via their parent's child_activity_ids, not the
        # list - showing legs alongside the parent would present the same session twice.
        # Duplicate recordings are likewise reachable only via their primary's
        # duplicate_activity_ids.
        qs = Activity.objects.filter(athlete_id=athlete_id, parent_activity__isnull=True, primary_activity__isnull=True)

        order_field = None
        q = request.query_params.get("q")
        if q:
            result = parse(q)
            if not result.empty:
                if result.ast:
                    qs = qs.filter(compile_ast_to_q(result.ast, ACTIVITY_FIELD_MAP, tag_filter=_tag_filter))
                if result.order:
                    order_field = resolve_order_by(result.order, ACTIVITY_FIELD_MAP)

        sport = request.query_params.get("sport")
        if sport:
            if sport not in dict(Activity.SPORT_CHOICES):
                raise ValidationError({"sport": f"Unknown sport '{sport}'."})
            qs = qs.filter(sport=sport)

        environment = request.query_params.get("environment")
        if environment:
            if environment not in dict(Activity.ENVIRONMENT_CHOICES):
                raise ValidationError({"environment": f"Unknown environment '{environment}'."})
            qs = qs.filter(environment=environment)

        # The gear screen's "activities using this bike/shoe" list - already implicitly scoped
        # to this athlete by the qs.filter(athlete_id=...) above, since bike_id/shoe_id on an
        # activity can only ever point at that same athlete's own gear (enforced at link time).
        bike_id = request.query_params.get("bike_id")
        if bike_id:
            qs = qs.filter(bike_id=bike_id)

        shoe_id = request.query_params.get("shoe_id")
        if shoe_id:
            qs = qs.filter(shoe_id=shoe_id)

        # Separate from `q`: the CQL `tag <name>` clause only ever captures a single
        # token as the value (see core/cql/parser.py), so a multi-word tag name like
        # "Heat Training" silently loses everything after the first word and matches
        # nothing. The tag filter chips drive this param directly instead of smuggling
        # the tag name through CQL text.
        tag = request.query_params.get("tag")
        if tag:
            qs = qs.filter(_tag_filter(tag))

        after = request.query_params.get("after")
        if after:
            try:
                qs = qs.filter(start_date__date__gte=after)
            except (ValueError, ValidationError) as exc:
                raise ValidationError({"after": "Expected ISO date (YYYY-MM-DD)."}) from exc

        before = request.query_params.get("before")
        if before:
            try:
                qs = qs.filter(start_date__date__lte=before)
            except (ValueError, ValidationError) as exc:
                raise ValidationError({"before": "Expected ISO date (YYYY-MM-DD)."}) from exc

        if order_field is None:
            sort_param = request.query_params.get("sort")
            if sort_param:
                raw_field = sort_param.lstrip("-")
                mapped = ACTIVITY_FIELD_MAP.get(raw_field)
                if mapped is None:
                    raise ValidationError({"sort": f"Unknown sort field '{raw_field}'."})
                order_field = f"-{mapped}" if sort_param.startswith("-") else mapped

        # Coalescing to a sentinel (rather than a raw nulls_last order_by) because DRF's
        # CursorPagination only accepts plain field-name strings for `ordering`, not F()
        # expressions - see NULLABLE_SORT_FIELDS above for why this is needed at all.
        if order_field:
            raw_order_field = order_field.lstrip("-")
            if raw_order_field in NULLABLE_SORT_FIELDS:
                descending = order_field.startswith("-")
                annotation = f"{raw_order_field}_sort"
                sentinel = -1 if descending else NULLABLE_SORT_SENTINEL
                sentinel_value = (
                    Value(float(sentinel), output_field=FloatField())
                    if raw_order_field in FLOAT_NULLABLE_SORT_FIELDS
                    else Value(sentinel)
                )
                qs = qs.annotate(**{annotation: Coalesce(raw_order_field, sentinel_value)})
                order_field = f"-{annotation}" if descending else annotation

        paginator = ActivityCursorPagination()
        if order_field:
            paginator.ordering = (order_field, "-id")
        page = paginator.paginate_queryset(qs, request, view=self)
        return paginator.get_paginated_response(ActivitySerializer(page, many=True).data)

    def post(self, request: Request) -> Response:
        _, athlete_id = get_effective_athlete_id(request)
        _require_write(request, athlete_id)

        upload, status_code = create_activity_upload(request, athlete_id)
        response = Response(UploadSerializer(upload).data, status=status_code)
        if status_code == 202:
            response["Location"] = f"/v1/uploads/{upload.id}"
            response["Retry-After"] = "2"
        return response

    @transaction.atomic
    def delete(self, request: Request) -> Response:
        _, athlete_id = get_effective_athlete_id(request)
        _require_write(request, athlete_id)

        rebuild_lock.acquire(athlete_id)
        # Snapshot only the fields losing a source before the cascade removes the evidence.
        lost = dict(
            ThresholdHistory.objects.filter(athlete_id=athlete_id, source_activity__isnull=False)
            .values("field")
            .annotate(first=Min("current_from"))
            .values_list("field", "first")
        )

        # Aggregated per-gear (not a single rounded sum) so this exactly cancels out the
        # incremental deltas apply_bike_change/apply_shoe_change already applied one activity
        # at a time. Issue #689: bikes also carry hours/ride deltas, built with the same
        # per-activity rounding rule for the same reason.
        bike_totals: dict[str, list] = defaultdict(lambda: [0, 0.0, 0])  # [km, hours, rides]
        shoe_totals: dict[str, int] = defaultdict(int)
        # PR #707 review (finding 1): duplicate-marked activities are excluded - marking
        # already backed their contribution out of the gear totals (apply_duplicate_change),
        # so including them here subtracted them a second time.
        for bike_id, distance_km, moving_time, elapsed_seconds in Activity.objects.filter(
            athlete_id=athlete_id, bike_id__isnull=False, primary_activity__isnull=True
        ).values_list("bike_id", "distance_km", "moving_time", "elapsed_seconds"):
            totals = bike_totals[bike_id]
            totals[0] += round(distance_km)
            time_seconds = gear_time_seconds(moving_time, elapsed_seconds)
            totals[1] = round(totals[1] + round_hours(time_seconds), 2)
            totals[2] += 1
        for shoe_id, distance_km in Activity.objects.filter(
            athlete_id=athlete_id, shoe_id__isnull=False, primary_activity__isnull=True
        ).values_list("shoe_id", "distance_km"):
            shoe_totals[shoe_id] += round(distance_km)
        for bike_id, (total_km, total_hours, total_rides) in bike_totals.items():
            remove_bike_totals(bike_id, total_km, total_hours, total_rides)
        for shoe_id, total in shoe_totals.items():
            apply_shoe_change(shoe_id, None, total)

        # record is range-partitioned on ts into ~126 monthly partitions, so per-activity
        # cascade deletes each visit every partition; clear the records in one set-based statement
        # first, then let the cascade handle the small per-activity tables. Uploads keep
        # their rows (activity FK is SET_NULL), so the same files can be re-imported
        # afterwards without tripping duplicate detection.
        Record.objects.filter(activity__athlete_id=athlete_id).delete()
        Activity.objects.filter(athlete_id=athlete_id).delete()
        if lost:
            athlete = User.objects.get(pk=athlete_id)
            for field, first in lost.items():
                # Decay rows have no source FK. Earlier manual history is independent.
                ThresholdHistory.objects.filter(
                    athlete_id=athlete_id, field=field, kind="decayed", current_from__gte=first
                ).delete()
                sync_profile_from_history(athlete, field, removed=True)
        # QuerySet.delete bypasses Activity.delete.
        threshold_suggestions.invalidate_after_commit(athlete_id)
        return Response(status=204)


class ActivityOverlapListView(APIView):
    """Issue #498's detection backbone: pairs of this athlete's activities whose recorded
    intervals intersect - see overlaps.find_overlaps's docstring for the full design."""

    def get(self, request: Request) -> Response:
        _, athlete_id = get_effective_athlete_id(request)
        _require_read(request, athlete_id)
        qp = request.query_params

        sport = qp.get("sport")
        if sport and sport not in dict(Activity.SPORT_CHOICES):
            raise ValidationError({"sport": f"Unknown sport '{sport}'."})
        environment = qp.get("environment")
        if environment and environment not in dict(Activity.ENVIRONMENT_CHOICES):
            raise ValidationError({"environment": f"Unknown environment '{environment}'."})

        def _bool(name: str) -> bool:
            return qp.get(name, "false").lower() == "true"

        def _int(name: str) -> int | None:
            value = qp.get(name)
            return int(value) if value is not None else None

        def _float(name: str) -> float | None:
            value = qp.get(name)
            return float(value) if value is not None else None

        def _date(name: str) -> date | None:
            value = qp.get(name)
            if value is None:
                return None
            try:
                return date.fromisoformat(value)
            except ValueError as exc:
                raise ValidationError({name: "Expected ISO date (YYYY-MM-DD)."}) from exc

        limit = max(1, min(_int("limit") or 50, 200))
        result = find_overlaps(
            athlete_id,
            activity_id=qp.get("activityId"),
            sport=sport,
            cross_sport=_bool("crossSport"),
            device=qp.get("device"),
            other_device=qp.get("otherDevice"),
            environment=environment,
            from_date=_date("from"),
            to_date=_date("to"),
            min_duration_seconds=_int("minDurationSeconds"),
            other_has=qp.getlist("otherHas"),
            min_overlap_pct=_float("minOverlapPct"),
            max_start_delta_seconds=_int("maxStartDeltaSeconds"),
            include_resolved=_bool("includeResolved"),
            cursor=qp.get("cursor"),
            limit=limit,
        )
        return Response(result)


class ActivityDetailView(APIView):
    def get(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have access to that athlete's data.")
        return Response(ActivitySerializer(activity).data)

    def patch(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, activity.athlete_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")

        serializer = ActivityUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        # PR #707 review (finding 2): mirror of backend_java's ActivityService gate - a
        # duplicate-marked activity contributes nothing to gear totals (marking already
        # retracted it), so moving its gear links while it stays marked must not re-introduce
        # or double-retract that contribution; un-marking later restores the totals onto
        # whatever bike/shoe is linked then. Captured before any field below can change it.
        was_duplicate = activity.primary_activity_id is not None

        update_fields = []
        if "name" in data:
            activity.name = data["name"]
            update_fields.append("name")
        if "sport" in data:
            activity.sport = data["sport"]
            update_fields.append("sport")
        newly_matched_workout = None
        if "workout_id" in data:
            workout_id = data["workout_id"]
            previous_workout_id = activity.workout_id
            if workout_id is None:
                activity.workout = None
            else:
                activity.workout = get_object_or_404(Workout, pk=workout_id, created_by_id=activity.athlete_id)
                # Accepting a Scan-for-matches candidate is this same PATCH, just with only
                # workout_id in the body - a genuinely new match applies the athlete's match
                # preferences (rename/copy-tags/regenerate-laps) exactly like ingest-time
                # auto-match already does (see activities/match_preferences.py). Re-submitting
                # the same workout_id is a no-op, not a fresh match.
                if workout_id != previous_workout_id:
                    newly_matched_workout = activity.workout
            update_fields.append("workout")
            if newly_matched_workout is not None:
                apply_match_rename(activity, newly_matched_workout.name, activity.athlete, update_fields)
        old_bike_id, new_bike_id = None, None
        if "bike_id" in data:
            bike_id = data["bike_id"]
            old_bike_id = activity.bike_id
            activity.bike = (
                None if bike_id is None else get_object_or_404(Bike, pk=bike_id, athlete_id=activity.athlete_id)
            )
            new_bike_id = activity.bike_id
            update_fields.append("bike")
        old_shoe_id, new_shoe_id = None, None
        if "shoe_id" in data:
            shoe_id = data["shoe_id"]
            old_shoe_id = activity.shoe_id
            activity.shoe = (
                None if shoe_id is None else get_object_or_404(Shoe, pk=shoe_id, athlete_id=activity.athlete_id)
            )
            new_shoe_id = activity.shoe_id
            update_fields.append("shoe")
        old_primary_activity_id = None
        if "primary_activity_id" in data:
            primary_id = data["primary_activity_id"]
            old_primary_activity_id = activity.primary_activity_id
            activity.primary_activity = None if primary_id is None else _resolve_primary_activity(activity, primary_id)
            update_fields.append("primary_activity")
        if "start_weight_kg" in data:
            activity.start_weight_kg = data["start_weight_kg"]
            update_fields.append("start_weight_kg")
        if "end_weight_kg" in data:
            activity.end_weight_kg = data["end_weight_kg"]
            update_fields.append("end_weight_kg")
        if "fluids_ml" in data:
            activity.fluids_ml = data["fluids_ml"]
            update_fields.append("fluids_ml")
        if "avg_air_temp" in data or "avg_humidity" in data:
            stryd_computed = activity.sport == "run" and activity.records.filter(air_temp__isnull=False).exists()
            if not stryd_computed:
                if "avg_air_temp" in data:
                    activity.avg_air_temp = data["avg_air_temp"]
                    update_fields.append("avg_air_temp")
                if "avg_humidity" in data:
                    activity.avg_humidity = data["avg_humidity"]
                    update_fields.append("avg_humidity")

        if "aerobic_training_effect" in data or "anaerobic_training_effect" in data:
            # Unlike avg_air_temp/avg_humidity above, there's no "real device data" to protect -
            # a FIT-embedded total_training_effect is Garmin-device-only to begin with, and a
            # Zwift-originated file routed through Garmin Connect often carries a meaningless 0.0
            # placeholder rather than Connect's own (better) cloud-computed value, which never
            # gets written back into the downloadable FIT at all. So this is always directly
            # user-editable, not gated behind "only if currently null".
            if "aerobic_training_effect" in data:
                activity.aerobic_training_effect = data["aerobic_training_effect"]
                activity.training_effect_label = training_effect_label(data["aerobic_training_effect"])
                update_fields.extend(["aerobic_training_effect", "training_effect_label"])
            if "anaerobic_training_effect" in data:
                activity.anaerobic_training_effect = data["anaerobic_training_effect"]
                update_fields.append("anaerobic_training_effect")

        if update_fields:
            activity.save(update_fields=update_fields)
        if not was_duplicate:
            if "bike_id" in data:
                apply_bike_change(
                    old_bike_id,
                    new_bike_id,
                    activity.distance_km,
                    gear_time_seconds(activity.moving_time, activity.elapsed_seconds),
                )
            if "shoe_id" in data:
                apply_shoe_change(old_shoe_id, new_shoe_id, activity.distance_km)
        if "primary_activity_id" in data:
            apply_duplicate_change(
                activity,
                was_duplicate=old_primary_activity_id is not None,
                is_duplicate=activity.primary_activity_id is not None,
            )
        if newly_matched_workout is not None:
            apply_match_side_effects(activity, newly_matched_workout, activity.athlete)
        return Response(ActivitySerializer(activity).data)

    @transaction.atomic
    def delete(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, activity.athlete_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")
        invalidate_activity_anchors(activity)
        if activity.sport == "multisport":
            for leg in activity.child_activities.all():
                invalidate_activity_anchors(leg)
        # PR #707 review (finding 1): while marked as a duplicate the activity contributes
        # nothing to gear totals (marking retracted it), so deleting it must not subtract
        # again - that was a double-retract, visible as negative rides/hours since #689.
        if activity.primary_activity_id is None:
            bike_time_seconds = gear_time_seconds(activity.moving_time, activity.elapsed_seconds)
            apply_bike_change(activity.bike_id, None, activity.distance_km, bike_time_seconds)
            apply_shoe_change(activity.shoe_id, None, activity.distance_km)
        activity.delete()
        return Response(status=204)


class RecomputeActivityTssView(APIView):
    def post(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, activity.athlete_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")
        athlete = activity.athlete
        power_series = list(activity.records.order_by("t").values_list("power", flat=True))
        hr_series = hr_series_for(activity)
        if rate_activity(activity, athlete, power_series, hr_series):
            activity.save(update_fields=["intensity", "tss"])
        return Response(ActivitySerializer(activity).data)


class RecomputeActivityStatsView(APIView):
    """Single-activity wrapper around uploads.processing.backfill_extended_stats - see
    RecomputeAthleteStatsView (athletes/views.py) for the per-athlete bulk equivalent.
    """

    def post(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, activity.athlete_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")
        update_fields = backfill_extended_stats(activity, activity.athlete)
        if update_fields:
            activity.save(update_fields=update_fields)
        if activity.sport in ("bike", "run"):
            compute_decoupling_and_durability_for_activity(activity, activity.athlete)
        return Response(ActivitySerializer(activity).data)


class ActivityMergeView(APIView):
    """Issue #501 (phase 1): POST .../merge, targeting the activity in the URL. See
    merge_service.run_merge for the actual orchestration - this view only handles auth and
    request/response shape. ``preview=true`` runs the real merge inside a rolled-back
    transaction, so its result can never disagree with a later real merge of the same request.
    """

    def post(self, request: Request, id: str) -> Response:
        target = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, target.athlete_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")

        serializer = MergeActivitiesSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        source = get_object_or_404(Activity, pk=data["source_id"])
        if not user_may_write(sub, source.athlete_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")

        result = run_merge(
            target_id=id,
            source_id=data["source_id"],
            fields=data["fields"],
            null_policy=data["null_policy"],
            offset_seconds=data["offset_seconds"],
            hide_source=data["hide_source"],
            preview=data["preview"],
            copy_mode=data["copy_mode"],
            source_kind=data["source_kind"],
            zero_policy=data["zero_policy"],
            threshold_rebuild=data["threshold_rebuild"],
        )
        return Response(result)


class ActivityUnmergeView(APIView):
    """Issue #501 (phase 1): POST .../unmerge, undoing one of the activity's active merges - the
    only one, unless an optional "merge_id" body field (issue #542) picks a specific one among
    several. See unmerge_service.undo_merge for the actual orchestration."""

    def post(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, activity.athlete_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")
        # Issue #652: the athlete-wide rebuild is queued as a job, not run inside this request.
        with deferred_threshold_rebuild() as rebuild:
            undo_merge(id, merge_id=request.data.get("merge_id"))
        activity.refresh_from_db()
        return Response({**ActivitySerializer(activity).data, **rebuild.response_fields()})


class ActivitySourcesView(APIView):
    """Issue #503 (phase 1): GET .../sources - every non-primary stream kept alongside the
    activity. See activity_source_service.list_sources for the actual lookup."""

    def get(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have read access to that athlete's data.")
        sources = activity_source_service.list_sources(id)
        return Response([summary._asdict() for summary in sources])


class StreamComparisonView(APIView):
    """Issue #503 (phase 4): GET .../streams/compare - agreement statistics between two of the
    activity's stored streams for field. See activity_source_service.compare_streams for the
    actual computation."""

    def get(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have read access to that athlete's data.")

        field = request.query_params.get("field", "")
        source_a = request.query_params.get("a", "")
        source_b = request.query_params.get("b", "")
        zone_breakdown = request.query_params.get("zone_breakdown", "false").lower() == "true"
        exclude_dropouts = request.query_params.get("exclude_dropouts", "true").lower() == "true"
        result = activity_source_service.compare_streams(
            id, field, source_a, source_b, zone_breakdown, exclude_dropouts
        )
        return Response(activity_source_service.compare_streams_response(result))


class StreamFlagsView(APIView):
    """Issue #540 (phase 6) / #636: GET .../streams/flags - detects contact-loss, cadence-lock,
    HR-model or spike runs, read-only, never persisted. Optional threshold overrides arrive as
    query params named after FlagParams' fields. See stream_flag_service.detect_stream_flags for the actual
    dispatch/computation."""

    def get(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have read access to that athlete's data.")

        field = request.query_params.get("field", "")
        kind = request.query_params.get("kind", "")
        reference = request.query_params.get("reference") or None
        params = {name: request.query_params.get(name) for name in stream_flag_service.PARAM_NAMES}
        result = stream_flag_service.detect_stream_flags(id, field, kind, reference, params)
        return Response(stream_flag_service.stream_flags_response(result))


class StreamRepairProposalView(APIView):
    """Issue #636 (part 2): POST .../streams/repair-proposal - proposes replacement values for
    flagged stretches. Read-only (a POST only because the body can be large). See
    stream_repair_proposal.propose_repair."""

    def post(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have read access to that athlete's data.")

        serializer = RepairProposalSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        result = stream_repair_proposal.propose_repair(
            id,
            data["field"],
            data["segments"],
            kind=data["kind"],
            params=data["params"],
            method=data["method"],
            interpolate_max_s=data["interpolate_max_s"],
        )
        return Response(stream_repair_proposal.repair_proposal_response(result))


class StreamPatchView(APIView):
    """Issue #540 (phase 6): POST .../streams/patch - applies (or previews) a StreamPatch. See
    stream_patch_service.patch_stream for the actual orchestration."""

    def post(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, activity.athlete_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")

        serializer = StreamPatchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        with deferred_threshold_rebuild(preview=data["preview"]) as rebuild:
            result = stream_patch_service.patch_stream(
                id,
                data["field"],
                data["from_source"],
                data["segments"],
                kind=data["kind"],
                reference=data["reference"],
                preview=data["preview"],
            )
        return Response({**stream_patch_service.stream_patch_response(result), **rebuild.response_fields()})


class StreamCleanView(APIView):
    """Issue #636 (part 3): POST .../streams/clean - applies (or previews) a repair of a single-source
    stream. See stream_clean_service.clean_stream."""

    def post(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, activity.athlete_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")

        serializer = StreamCleanSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        with deferred_threshold_rebuild(preview=data["preview"]) as rebuild:
            result = stream_clean_service.clean_stream(
                id,
                data["field"],
                data["segments"],
                kind=data["kind"],
                params=data["params"],
                method=data["method"],
                interpolate_max_s=data["interpolate_max_s"],
                proposal_stats=data["proposal_stats"],
                preview=data["preview"],
                exclude_from_hr_metrics=data["exclude_from_hr_metrics"],
            )
        return Response({**stream_clean_service.stream_clean_response(result), **rebuild.response_fields()})


class StreamPatchListView(APIView):
    """Issue #636 (part 3): GET .../streams/patches - every patch on the activity, applied or undone."""

    def get(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have read access to that athlete's data.")
        patches = stream_clean_service.list_patches(id, request.query_params.get("field") or None)
        return Response({"object": "list", "data": patches})


class StreamUnpatchView(APIView):
    """Issue #540 (phase 6): POST .../streams/unpatch - undoes an active StreamPatch. See
    stream_patch_service.unpatch_stream for the actual orchestration."""

    def post(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, activity.athlete_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")

        serializer = StreamUnpatchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        with deferred_threshold_rebuild() as rebuild:
            patch = stream_patch_service.unpatch_stream(id, data["patch_id"])
        return Response({"patch_id": patch.id, "undone_at": patch.undone_at, **rebuild.response_fields()})


class ActivityPrimarySourceView(APIView):
    """Issue #503 (phase 1): POST .../primary-source - swaps the activity's current primary
    stream for field with the named source's. See activity_source_service.set_primary_source for
    the actual orchestration."""

    def post(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, activity.athlete_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")

        serializer = SetPrimarySourceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        with deferred_threshold_rebuild() as rebuild:
            activity_source_service.set_primary_source(id, data["field"], data["source_id"])
        activity.refresh_from_db()
        return Response({**ActivitySerializer(activity).data, **rebuild.response_fields()})


class ActivityDetachSourceView(APIView):
    """Issue #542: POST .../detach-source - removes an attached source that was never part of a
    tracked Merge at all (e.g. a pre-fix orphaned attach), swapping back to the previous primary
    first if needed. See activity_source_service.detach_source for the actual orchestration."""

    def post(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, activity.athlete_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")

        serializer = DetachSourceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        with deferred_threshold_rebuild(preview=data["preview"]) as rebuild:
            needs_restore = activity_source_service.detach_source(id, data["source_id"], data["preview"])
        activity.refresh_from_db()
        response = ActivitySerializer(activity).data
        response["needs_restore"] = needs_restore
        response.update(rebuild.response_fields())
        return Response(response)


class LapListView(APIView):
    def get(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have access to that athlete's data.")
        return Response({"data": LapSerializer(activity.laps.select_related("workout_step"), many=True).data})


class RegenerateActivityLapsView(APIView):
    """Manual, on-demand equivalent of attempt_workout_match's lap_source="matched_workout"
    branch - always derives from the matched workout regardless of the athlete's current
    lap_source preference (that preference only governs a *new* import's default), so an
    already-matched activity (auto-matched before this feature existed, or linked manually via
    ActivityDetailView.patch's workout_id, which never touches laps) can opt in on demand.
    """

    def post(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, activity.athlete_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")
        if activity.workout_id is None:
            raise ValidationError({"workout_id": "This activity isn't linked to a workout."})
        if not replace_laps_with_derived(activity, activity.workout):
            raise ValidationError(
                {"workout_id": "Laps can't be derived from this workout (a manual-ended step, or no recorded data)."}
            )
        return Response({"data": LapSerializer(activity.laps.select_related("workout_step"), many=True).data})


class InferWorkoutView(APIView):
    def get(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have access to that athlete's data.")
        if activity.sport not in dict(Workout.SPORT_CHOICES):
            raise ValidationError({"sport": "Only bike and run activities can be inferred into a workout."})
        if not activity.laps.exists():
            raise ValidationError({"laps": "This activity has no laps to infer a workout from."})

        auto_detect_repeats = request.query_params.get("auto_detect_repeats", "true").lower() == "true"
        return Response(infer_workout(activity, auto_detect_repeats=auto_detect_repeats))


class ActivityWorkoutMatchCandidatesView(APIView):
    """Ranks the athlete's own workout library against this activity's actual power stream - the
    reverse direction of WorkoutMatchScan (that scans an athlete's activities for a given
    workout; this scans an athlete's workouts for a given activity). Cheap enough to run
    synchronously: one activity's record stream, fetched once by rank_workouts_for_activity,
    against however many workouts survive the duration/scannability pre-filters - unlike the
    forward direction, which has to fetch full record streams for potentially dozens of
    candidate activities. Purely a suggestion list - applying a match is still the existing
    manual ActivityDetailView.patch's workout_id."""

    def get(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have access to that athlete's data.")

        tolerance_param = request.query_params.get("toleranceSeconds")
        if tolerance_param is None:
            tolerance_seconds = DURATION_TOLERANCE_SECONDS
        else:
            try:
                tolerance_seconds = int(tolerance_param)
            except ValueError:
                raise ValidationError({"toleranceSeconds": "Must be an integer."}) from None
            if tolerance_seconds < 0:
                raise ValidationError({"toleranceSeconds": "Must not be negative."})

        candidates = Workout.objects.filter(created_by_id=activity.athlete_id, sport=activity.sport)
        ranked = rank_workouts_for_activity(list(candidates), activity, tolerance_seconds=tolerance_seconds)
        return Response(
            {
                "data": [
                    {
                        "workoutId": workout.id,
                        "workoutName": workout.name,
                        "correlation": r,
                        "coverage": coverage,
                        "impliedFtp": implied_ftp,
                        "durationDiffSeconds": abs(workout.duration - activity.moving_time),
                    }
                    for workout, r, coverage, implied_ftp in ranked
                ]
            }
        )


def _require_section_sport(activity: Activity) -> None:
    if activity.sport not in SECTION_SPORTS:
        raise UnprocessableEntityError("Sections are only calculated for runs, walks and rides.")


class ActivitySectionsView(APIView):
    def get(self, request: Request, id: str) -> Response:
        """Flat / climb / descent sections of a run, walk or ride, calculated on each read with the
        owner's course section settings - or a preview's overrides from the query string."""
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have access to that athlete's data.")
        _require_section_sport(activity)
        settings = preview_settings(request, activity.athlete.section_settings())
        return Response(sections_payload(activity, ensure_elevation(activity), settings))


class ActivitySplitsView(APIView):
    def get(self, request: Request, id: str) -> Response:
        """Laps, fixed 1km/5km splits, or (elevation) one split per section of the activity's own
        recorded elevation - no race reference/delta, unlike GET /v1/races/{id}/splits."""
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have access to that athlete's data.")
        mode = request.query_params.get("mode", "laps")
        if mode not in SPLITS_MODES:
            raise ValidationError({"mode": f"Must be one of {', '.join(SPLITS_MODES)}."})
        return Response(get_activity_splits(activity, mode))

    def post(self, request: Request, id: str) -> Response:
        """Custom splits from a client-supplied list of steps - see
        activities.splits.get_custom_activity_splits."""
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have access to that athlete's data.")
        steps = request.data.get("steps") if isinstance(request.data, dict) else None
        return Response(get_custom_activity_splits(activity, steps))


class ActivityRecomputeElevationView(APIView):
    def post(self, request: Request, id: str) -> Response:
        """Rebuilds the stored elevation series from the activity's records."""
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, activity.athlete_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")
        _require_section_sport(activity)
        return Response(sections_payload(activity, rebuild_elevation(activity), None))


class StreamsView(APIView):
    def get(self, request: Request, id: str) -> HttpResponse:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have access to that athlete's data.")

        resolution = request.query_params.get("resolution", "high")
        if resolution not in STREAM_RESOLUTION_STEP:
            raise ValidationError({"resolution": f"Unknown resolution '{resolution}'."})

        fields_param = request.query_params.get("fields")
        if fields_param:
            channels = [c for c in fields_param.split(",") if c]
            unknown = [c for c in channels if c not in STREAM_CHANNELS]
            if unknown:
                raise ValidationError({"fields": f"Unknown channel(s): {', '.join(unknown)}."})
        else:
            channels = list(SCALAR_STREAM_FIELDS) + (["latlng"] if activity.has_gps else [])

        wants_latlng = "latlng" in channels and activity.has_gps
        scalar_channels = [c for c in channels if c != "latlng" and c in SCALAR_STREAM_FIELDS]

        step = STREAM_RESOLUTION_STEP[resolution]
        # Only the columns actually requested, as plain dicts via .values() rather than full
        # Record model instances - same idea as the Java backend's RecordRepository.StreamRow
        # projection (see its docstring): per-instance ORM overhead across a multi-hour
        # activity's full 1Hz record set was the dominant cost of a real OOM reproduced locally
        # (infra/scripts/stress-test-backend.sh) hammering this endpoint at full resolution.
        value_fields = {SCALAR_STREAM_FIELDS[c] for c in scalar_channels}
        if wants_latlng:
            value_fields |= {"lat", "lng"}
        if step > 1:
            # Decimated in the query itself, not by loading every 1Hz record and slicing in
            # Python - a multi-hour activity's full record set is large enough to matter, and
            # several of these firing concurrently (e.g. expanding zone bars on the Activities
            # list) has taken the backend OOM in production. offset anchors the kept-every-Nth
            # pattern to the activity's own first sample (t may not start at 0), matching what
            # records[::step] used to pick when it operated on the full ordered list.
            offset = activity.records.aggregate(first_t=Min("t"))["first_t"]
            queryset = (
                activity.records.annotate(mod_val=Mod(F("t") - offset, step)).filter(mod_val=0).order_by("t")
                if offset is not None
                else activity.records.none()
            )
        else:
            queryset = activity.records.order_by("t")

        # .iterator(): a server-side cursor that fetches in chunks instead of Django's normal
        # QuerySet evaluation, which materializes and caches the *entire* result set in memory
        # before returning the first row - the direct equivalent of the Java side's JPA
        # Stream<> + fetchSize hint, and necessary for .values() alone to actually bound memory
        # here rather than just avoiding model-instance overhead.
        rows = queryset.values(*value_fields).iterator(chunk_size=500)
        ceiling = (
            activity.athlete.max_running_power_watts if activity.sport == "run" and "power" in scalar_channels else None
        )

        def generate():
            # Still assembled one field at a time before any of it is written out - a parallel-
            # arrays response can't interleave multiple open arrays in one JSON document, so
            # every requested channel's full array has to exist before the first byte of it can
            # be written (see the PR description for the fuller tradeoff). What this does avoid:
            # per-row Record model instantiation, unrequested columns, Django caching the whole
            # queryset, and - by yielding chunks instead of returning a DRF Response - the second
            # full in-memory JSON string DRF's renderer would otherwise build on top of this.
            # dict comprehension over `channels`, not scalar_channels/wants_latlng, so key order
            # matches the request (fields=latlng,power puts latlng first in the response too,
            # same as the original implementation).
            buffers: dict[str, list[Any]] = {
                c: [] for c in channels if c in scalar_channels or (c == "latlng" and wants_latlng)
            }
            for row in rows:
                if ceiling is not None:
                    row["power"] = sanitize_sample(row["power"], ceiling)
                for channel in scalar_channels:
                    buffers[channel].append(row[SCALAR_STREAM_FIELDS[channel]])
                if wants_latlng and row["lat"] is not None and row["lng"] is not None:
                    # Drop points with no position fix entirely (a brief GPS dropout mid-activity
                    # is common) rather than a [null, null] entry - a worse contract surprise
                    # than a shorter array.
                    buffers["latlng"].append([row["lat"], row["lng"]])

            yield f'{{"object": "streams", "resolution": {STREAM_RESOLUTION_JSON[resolution]}, "fields": {{'
            for i, (name, values) in enumerate(buffers.items()):
                if i > 0:
                    yield ","
                yield f"{STREAM_CHANNEL_JSON[name]}:{json.dumps(values)}"
            yield "}}"

        return StreamingHttpResponse(generate(), content_type="application/json")


class CurvesView(APIView):
    def get(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have access to that athlete's data.")

        metric = request.query_params.get("metric", "power")
        if metric not in dict(DurationCurve.METRIC_CHOICES):
            raise ValidationError({"metric": f"Unknown metric '{metric}'."})

        curve = activity.duration_curves.filter(metric=metric).first()
        if curve is None:
            return Response({"metric": metric, "extends_to": 0, "points": {}})
        return Response(DurationCurveSerializer(curve).data)


def _combined_tag_count() -> Count:
    """Tag is shared between activities and workouts - usage counts/sort order on /v1/tags
    reflect both. distinct=True on each matters once both relations are joined in the same
    query (which annotating both in one call does) - otherwise the activity_tag/workout_tag
    cross-join would double-count either side."""
    return Count("activity_tags", distinct=True) + Count("workout_tags", distinct=True)


class TagListView(APIView):
    def get(self, request: Request) -> Response:
        _, athlete_id = get_effective_athlete_id(request)
        _require_read(request, athlete_id)
        tags = (
            Tag.objects.filter(athlete_id=athlete_id).annotate(count=_combined_tag_count()).order_by("-count", "name")
        )
        return Response({"data": TagSerializer(tags, many=True).data})

    def post(self, request: Request) -> Response:
        """Creates a standalone tag with no activities yet - for the Preferences tag manager.
        Attaching a tag to an activity by name (ActivityTagView.post) already creates one
        implicitly; this is for the case where nothing to attach to exists yet."""
        _, athlete_id = get_effective_athlete_id(request)
        _require_write(request, athlete_id)
        serializer = TagNameSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        name = serializer.validated_data["name"]
        if Tag.objects.filter(athlete_id=athlete_id, name__iexact=name).exists():
            raise ConflictError(f'A tag named "{name}" already exists.')
        tag = Tag.objects.create(athlete_id=athlete_id, name=name, origin="manual")
        return Response(TagSerializer(tag).data, status=201)


class TagDetailView(APIView):
    def patch(self, request: Request, id: str) -> Response:
        _, athlete_id = get_effective_athlete_id(request)
        _require_write(request, athlete_id)
        tag = get_object_or_404(Tag, pk=id, athlete_id=athlete_id)
        serializer = TagNameSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = rename_tag(tag, serializer.validated_data["name"])
        result = Tag.objects.annotate(count=_combined_tag_count()).get(pk=result.pk)
        return Response(TagSerializer(result).data)

    def delete(self, request: Request, id: str) -> Response:
        _, athlete_id = get_effective_athlete_id(request)
        _require_write(request, athlete_id)
        tag = get_object_or_404(Tag, pk=id, athlete_id=athlete_id)
        # Cascades: ActivityTag.tag is on_delete=CASCADE, so every link to this tag goes with it -
        # deleting a tag always fully removes it, not just when unused.
        tag.delete()
        return Response(status=204)


class ActivityTagView(APIView):
    def post(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, activity.athlete_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")

        serializer = TagAttachSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        if data.get("tag_id"):
            tag = get_object_or_404(Tag, pk=data["tag_id"], athlete_id=activity.athlete_id)
        else:
            tag, _created = Tag.objects.get_or_create(
                athlete_id=activity.athlete_id, name=data["name"], defaults={"origin": "manual"}
            )

        ActivityTag.objects.get_or_create(activity=activity, tag=tag)
        return Response({"activity_id": activity.id, "tag": TagSerializer(tag).data}, status=201)


class ActivityUntagView(APIView):
    def delete(self, request: Request, id: str, tag_id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_write(sub, activity.athlete_id):
            raise PermissionDenied("You do not have write access to that athlete's data.")

        link = get_object_or_404(ActivityTag, activity=activity, tag_id=tag_id)
        if link.tag.origin == "auto":
            raise PermissionDenied("Auto-applied tags cannot be removed.")
        link.delete()
        return Response(status=204)


class ActivityCommentListView(APIView):
    """Comments are a lightweight social feature gated by read access, not write access -
    anyone who can see an athlete's activity (the athlete, a coach, or a viewer share) can
    comment on it, same as the model docstring documents.
    """

    def get(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have access to that athlete's data.")
        comments = activity.comments.select_related("author", "activity").order_by("created")
        return Response({"data": ActivityCommentSerializer(comments, many=True).data})

    def post(self, request: Request, id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have access to that athlete's data.")

        serializer = ActivityCommentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        parent = resolve_parent_comment(activity, serializer.validated_data.get("parent_id"))

        comment = ActivityComment.objects.create(
            activity=activity, author_id=sub, parent=parent, text=serializer.validated_data["text"]
        )
        return Response(ActivityCommentSerializer(comment).data, status=201)


class ActivityCommentDetailView(APIView):
    def delete(self, request: Request, id: str, comment_id: str) -> Response:
        activity = get_object_or_404(Activity, pk=id)
        sub, _ = get_effective_athlete_id(request)
        if not user_may_read(sub, activity.athlete_id):
            raise PermissionDenied("You do not have access to that athlete's data.")

        comment = get_object_or_404(ActivityComment, pk=comment_id, activity=activity)
        if comment.author_id != sub:
            raise PermissionDenied("You can only delete your own comments.")
        comment.delete()
        return Response(status=204)
