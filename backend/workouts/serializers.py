from collections.abc import Iterable
from typing import Any

from rest_framework import serializers

from .calculations import resolve_target_style
from .models import Workout, WorkoutFolder, WorkoutMatchScan, WorkoutStep

LEAF_KINDS = {"warmup", "block", "rec", "cool"}


# What a leaf must still have in common with a stored one to inherit its target_style.
StyleKey = tuple[str, str, str, float, float]


def remembered_target_styles(steps: Iterable[WorkoutStep]) -> dict[StyleKey, str]:
    """The stored target_style per step signature, so that replacing a tree (steps have no
    identity across a replacement) doesn't re-derive an authored style a payload leaves out.
    Signatures stored with both styles are ambiguous and dropped. Mirrors Java's
    WorkoutService."""
    styles: dict[StyleKey, set[str]] = {}
    for s in steps:
        if s.target_style:
            key = (s.kind, s.target_type, s.power_unit, s.target_low, s.target_high)
            styles.setdefault(key, set()).add(s.target_style)
    return {key: next(iter(found)) for key, found in styles.items() if len(found) == 1}


def _clean_leaf(step: dict[str, Any], remembered: dict[StyleKey, str]) -> dict[str, Any]:
    end_type = step.get("end_type")
    if end_type not in dict(WorkoutStep.END_TYPE_CHOICES):
        raise serializers.ValidationError({"end_type": "end_type must be one of time, distance, manual."})
    if end_type == "time" and not step.get("duration"):
        raise serializers.ValidationError({"duration": "duration is required when end_type is 'time'."})
    if end_type == "distance" and not step.get("distance"):
        raise serializers.ValidationError({"distance": "distance is required when end_type is 'distance'."})

    target_type = step.get("target_type")
    if target_type not in dict(WorkoutStep.TARGET_TYPE_CHOICES):
        raise serializers.ValidationError({"target_type": "target_type must be one of power, hr, pace, cadence, open."})

    target2_type = step.get("target2_type") or "none"
    if target2_type not in dict(WorkoutStep.TARGET2_TYPE_CHOICES):
        raise serializers.ValidationError({"target2_type": "target2_type must be one of cadence, none."})

    power_unit = step.get("power_unit") or "pct_ftp"
    if power_unit not in dict(WorkoutStep.POWER_UNIT_CHOICES):
        raise serializers.ValidationError({"power_unit": "power_unit must be one of pct_ftp, watts."})

    target_style = step.get("target_style")
    if target_style and target_style not in dict(WorkoutStep.TARGET_STYLE_CHOICES):
        raise serializers.ValidationError({"target_style": "target_style must be one of ramp, range."})
    if not target_style:
        key = (step["kind"], target_type, power_unit, step.get("target_low"), step.get("target_high"))
        target_style = remembered.get(key)

    return {
        "kind": step["kind"],
        "end_type": end_type,
        "duration": step.get("duration"),
        "distance": step.get("distance"),
        "target_type": target_type,
        "target_low": step.get("target_low"),
        "target_high": step.get("target_high"),
        "target_style": resolve_target_style(
            step["kind"], step.get("target_low"), step.get("target_high"), target_style
        ),
        "power_unit": power_unit,
        "target2_type": target2_type,
        "target2_low": step.get("target2_low"),
        "target2_high": step.get("target2_high"),
        "repeat": 1,
        "note": step.get("note") or "",
        "children": [],
    }


def _clean_group(step: dict[str, Any], remembered: dict[StyleKey, str]) -> dict[str, Any]:
    children = step.get("children") or []
    if not children:
        raise serializers.ValidationError({"children": "A repeat group must have at least one child step."})
    return {
        "kind": "repeat",
        "end_type": "",
        "duration": None,
        "distance": None,
        "target_type": "",
        "target_low": None,
        "target_high": None,
        "target_style": None,
        "power_unit": "pct_ftp",
        "target2_type": "none",
        "target2_low": None,
        "target2_high": None,
        "repeat": step.get("repeat") or 1,
        "note": step.get("note") or "",
        "children": [clean_step(child, remembered) for child in children],
    }


def clean_step(step: dict[str, Any], remembered: dict[StyleKey, str]) -> dict[str, Any]:
    kind = step.get("kind")
    if kind not in dict(WorkoutStep.KIND_CHOICES):
        raise serializers.ValidationError({"kind": "kind must be one of warmup, block, rec, cool, repeat."})
    if kind == "repeat":
        return _clean_group(step, remembered)
    return _clean_leaf(step, remembered)


def clean_step_tree(
    steps: list[dict[str, Any]], remembered: dict[StyleKey, str] | None = None
) -> list[dict[str, Any]]:
    """Validate and normalize a client-submitted nested step tree into the
    shape `_create_steps`/`compute_duration_and_tss` expect. Raises
    `rest_framework.exceptions.ValidationError` (caught by DRF's default
    exception handler) on any structural violation.
    """
    return [clean_step(step, remembered or {}) for step in steps]


def build_step_tree(workout: Workout) -> list[dict[str, Any]]:
    """Inverse of `clean_step_tree`/`_create_steps`: reconstructs the nested
    `children` shape from the flat `parent`-linked rows for API responses.
    """
    by_parent: dict[int | None, list[WorkoutStep]] = {}
    for step in workout.steps.all():
        by_parent.setdefault(step.parent_id, []).append(step)

    def build(parent_id: int | None) -> list[dict[str, Any]]:
        return [
            {
                "kind": s.kind,
                "end_type": s.end_type,
                "duration": s.duration,
                "distance": s.distance,
                "target_type": s.target_type,
                "target_low": s.target_low,
                "target_high": s.target_high,
                "target_style": s.target_style,
                "power_unit": s.power_unit,
                "target2_type": s.target2_type,
                "target2_low": s.target2_low,
                "target2_high": s.target2_high,
                "repeat": s.repeat,
                "note": s.note,
                "children": build(s.id) if s.kind == "repeat" else [],
            }
            for s in by_parent.get(parent_id, [])
        ]

    return build(None)


class WorkoutStepSerializer(serializers.Serializer):
    """Read-side only — serializes the nested dict tree built by
    `build_step_tree`. Input validation goes through `clean_step_tree` instead,
    since a `repeat` group and a leaf step have entirely different required
    fields and DRF's `ModelSerializer` doesn't nest a serializer into itself.
    """

    kind = serializers.CharField()
    end_type = serializers.CharField(allow_null=True)
    duration = serializers.IntegerField(allow_null=True)
    distance = serializers.IntegerField(allow_null=True)
    target_type = serializers.CharField(allow_null=True)
    target_low = serializers.FloatField(allow_null=True)
    target_high = serializers.FloatField(allow_null=True)
    target_style = serializers.CharField(allow_null=True)
    power_unit = serializers.CharField()
    target2_type = serializers.CharField()
    target2_low = serializers.FloatField(allow_null=True)
    target2_high = serializers.FloatField(allow_null=True)
    repeat = serializers.IntegerField()
    note = serializers.CharField()
    children = serializers.SerializerMethodField()

    def get_children(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        return WorkoutStepSerializer(obj.get("children") or [], many=True).data


class WorkoutSerializer(serializers.ModelSerializer):
    # `Workout.folder` is a FK; DRF's ModelSerializer can't auto-resolve a plain
    # "folder_id" Meta.fields entry (only "folder" is a real model field), so this
    # is declared explicitly. `getattr(workout, "folder_id")` reads the raw FK
    # column directly — no join needed.
    folder_id = serializers.CharField(allow_null=True, read_only=True)
    # tags is now a M2M through WorkoutTag (shared with activities' Tag catalog), not a plain
    # field ModelSerializer can read directly - mirrors ActivitySerializer.get_tags exactly.
    tags = serializers.SerializerMethodField()

    class Meta:
        model = Workout
        fields = ["id", "name", "sport", "type", "duration", "tss", "folder_id", "tags", "chart_preview", "updated_at"]
        read_only_fields = ["id", "type", "duration", "tss", "folder_id", "tags", "chart_preview", "updated_at"]

    def get_tags(self, obj: Workout) -> list[str]:
        return list(obj.tags.order_by("name").values_list("name", flat=True))


class WorkoutDetailSerializer(WorkoutSerializer):
    steps = serializers.SerializerMethodField()

    class Meta(WorkoutSerializer.Meta):
        fields = WorkoutSerializer.Meta.fields + ["steps"]

    def get_steps(self, workout: Workout) -> list[dict[str, Any]]:
        return WorkoutStepSerializer(build_step_tree(workout), many=True).data


class WorkoutCreateSerializer(serializers.Serializer):
    name = serializers.CharField()
    sport = serializers.ChoiceField(choices=Workout.SPORT_CHOICES)
    steps = serializers.ListField(child=serializers.DictField())
    folder_id = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    tags = serializers.ListField(child=serializers.CharField(), required=False)


class WorkoutUpdateSerializer(serializers.Serializer):
    # No tags field here - same as ActivityUpdateSerializer, tags are never settable via the
    # main PATCH, only via the dedicated attach/detach endpoints (WorkoutTagView/WorkoutUntagView).
    name = serializers.CharField(required=False)
    steps = serializers.ListField(child=serializers.DictField(), required=False)
    folder_id = serializers.CharField(required=False, allow_null=True, allow_blank=True)


class WorkoutFolderSerializer(serializers.ModelSerializer):
    count = serializers.IntegerField(read_only=True)

    class Meta:
        model = WorkoutFolder
        fields = ["id", "name", "count"]
        read_only_fields = ["id", "count"]


class WorkoutMatchSerializer(serializers.Serializer):
    activity_id = serializers.CharField()
    name = serializers.CharField()
    date = serializers.DateField()
    method = serializers.ChoiceField(choices=["auto", "manual"])
    confidence = serializers.FloatField(allow_null=True)
    compliance = serializers.FloatField(allow_null=True)
    tss = serializers.IntegerField()
    moving_time = serializers.IntegerField()
    distance_km = serializers.FloatField()
    avg_power = serializers.IntegerField(allow_null=True)


class WorkoutMatchComparisonSerializer(serializers.Serializer):
    activity_id = serializers.CharField()
    name = serializers.CharField()
    date = serializers.DateField()
    moving_time = serializers.IntegerField()
    avg_power = serializers.IntegerField(allow_null=True)
    avg_hr = serializers.IntegerField(allow_null=True)
    ef = serializers.FloatField(allow_null=True)
    work_block_avg_power = serializers.IntegerField(allow_null=True)
    work_block_avg_hr = serializers.IntegerField(allow_null=True)
    avg_core_temp = serializers.FloatField(allow_null=True)
    avg_air_temp = serializers.FloatField(allow_null=True)
    avg_humidity = serializers.IntegerField(allow_null=True)
    tss = serializers.IntegerField()


class WorkoutMatchScanCandidateSerializer(serializers.Serializer):
    activity_id = serializers.CharField()
    name = serializers.CharField()
    date = serializers.DateField()
    correlation = serializers.FloatField()
    duration_diff_seconds = serializers.IntegerField()
    distance_diff_km = serializers.FloatField(allow_null=True)
    coverage = serializers.FloatField()
    implied_ftp = serializers.IntegerField(allow_null=True)
    moving_time = serializers.IntegerField()
    distance_km = serializers.FloatField()
    avg_power = serializers.IntegerField(allow_null=True)


class WorkoutMatchScanCreateSerializer(serializers.Serializer):
    """Optional request body for POST .../match-scans - the leaf step kinds to leave OUT of the
    correlation for this one scan (not an athlete-wide preference). Omit the field entirely
    (not just an empty list) to get the default of `["warmup", "cool"]`.

    `duration_basis` ("time", the default, or "distance") picks which of the workout's planned
    totals the candidate pre-filter compares each activity against - see
    WorkoutMatchScan.duration_basis's own docstring for why "distance" exists at all.

    `smooth_power` (default `false`) smooths the power stream before correlating - see
    WorkoutMatchScan.smooth_power's own docstring for why it's opt-in.

    `correlation_basis` ("power", the default, or "laps") picks the scoring method itself - see
    WorkoutMatchScan.correlation_basis's own docstring for what "laps" does and requires."""

    excluded_step_kinds = serializers.ListField(
        child=serializers.ChoiceField(choices=sorted(LEAF_KINDS)), required=False
    )
    duration_basis = serializers.ChoiceField(choices=["time", "distance"], required=False)
    smooth_power = serializers.BooleanField(required=False)
    correlation_basis = serializers.ChoiceField(choices=["power", "laps"], required=False)


class WorkoutMatchScanSerializer(serializers.ModelSerializer):
    object = serializers.SerializerMethodField()
    candidates = serializers.SerializerMethodField()

    class Meta:
        model = WorkoutMatchScan
        fields = [
            "id",
            "object",
            "workout_id",
            "status",
            "excluded_step_kinds",
            "duration_basis",
            "smooth_power",
            "correlation_basis",
            "total_candidates",
            "processed_candidates",
            "error_message",
            "created_at",
            "completed_at",
            "candidates",
        ]

    def get_object(self, scan: "WorkoutMatchScan") -> str:
        # Matches the Java WorkoutMatchScanResponse DTO's @JsonProperty("object") - both
        # backends should emit the same Stripe-style discriminator, same as ExportJob/ImportJob.
        return "workout_match_scan"

    def get_candidates(self, scan: "WorkoutMatchScan") -> list[dict[str, Any]]:
        # Only meaningful once the scan is done - a candidate row's own correlation/coverage
        # never changes mid-scan, but the ranked LIST isn't final until every candidate has
        # been evaluated (bulk_create happens once, at the end of run_match_scan).
        if scan.status != "ready":
            return []
        rows = []
        for c in scan.candidates.select_related("activity").order_by("-correlation"):
            rows.append(
                {
                    "activity_id": c.activity_id,
                    "name": c.activity.name,
                    "date": c.activity.start_date.date(),
                    "correlation": c.correlation,
                    "duration_diff_seconds": c.duration_diff_seconds,
                    "distance_diff_km": c.distance_diff_km,
                    "coverage": c.coverage,
                    "implied_ftp": c.implied_ftp,
                    "moving_time": c.activity.moving_time,
                    "distance_km": c.activity.distance_km,
                    "avg_power": c.activity.avg_power,
                }
            )
        return WorkoutMatchScanCandidateSerializer(rows, many=True).data
