from dataclasses import replace
from typing import Any

from rest_framework import serializers

from accounts.models import User
from core.race_distances import RACE_DISTANCE_BUCKETS
from courses.sections import ALGORITHMS, SectionSettings

from .models import BestEffortRecomputeJob, RunningPowerSourceRecomputeJob, ThresholdRebuildJob, ZoneSet
from .zones import reference_for


class SectionSettingsSerializer(serializers.Serializer):
    """Partial: any subset of the settings, merged into the athlete's current ones. Ranges are
    checked on the merged result by SectionSettings.validate, so a pair like flat/steep is
    checked together."""

    algorithm = serializers.ChoiceField(choices=list(ALGORITHMS), required=False)
    flat_max_pct = serializers.FloatField(required=False)
    steep_min_pct = serializers.FloatField(required=False)
    fit_tolerance_m = serializers.FloatField(required=False)
    min_section_m = serializers.FloatField(required=False)
    keep_min_rise_m = serializers.FloatField(required=False)
    spike_window_m = serializers.FloatField(required=False)
    smoothing_window_m = serializers.FloatField(required=False)
    resample_step_m = serializers.FloatField(required=False)


class AthleteUpdateSerializer(serializers.ModelSerializer):
    best_effort_top_n = serializers.IntegerField(required=False, min_value=0, max_value=50)
    # Issue #597: running_pace has no "unset" concept - it's a plain 0-50 value, same shape as
    # best_effort_top_n itself. power is nullable: -1 explicitly clears the override back to
    # null (defer to best_effort_top_n) - PATCH can't otherwise distinguish "not sent" from
    # "sent as null" - handled in update() below rather than saved literally.
    best_effort_top_n_running_pace = serializers.IntegerField(required=False, min_value=0, max_value=50)
    best_effort_top_n_power = serializers.IntegerField(required=False, allow_null=True, min_value=-1, max_value=50)
    default_shoe_limit_km = serializers.IntegerField(required=False, min_value=0, max_value=5000)
    threshold_window_days = serializers.IntegerField(required=False, min_value=1, max_value=365)
    threshold_sanity_pct = serializers.IntegerField(required=False, min_value=1, max_value=100)
    threshold_decay_enabled = serializers.BooleanField(required=False)
    threshold_decay_tau_days = serializers.IntegerField(required=False, min_value=7, max_value=90)
    threshold_decay_min_pct = serializers.IntegerField(required=False, min_value=0, max_value=10)
    threshold_decay_max_pct = serializers.IntegerField(required=False, min_value=0, max_value=30)
    course_section_settings = SectionSettingsSerializer(required=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        min_pct = attrs.get("threshold_decay_min_pct", getattr(self.instance, "threshold_decay_min_pct", None))
        max_pct = attrs.get("threshold_decay_max_pct", getattr(self.instance, "threshold_decay_max_pct", None))
        if min_pct is not None and max_pct is not None and min_pct > max_pct:
            # Blame whichever of the two fields this request actually sent - a PATCH that only
            # sends max_pct (and conflicts with an already-stored min_pct) shouldn't report the
            # error against a field the client never touched.
            field = (
                "threshold_decay_max_pct"
                if "threshold_decay_max_pct" in attrs and "threshold_decay_min_pct" not in attrs
                else "threshold_decay_min_pct"
            )
            raise serializers.ValidationError(
                {field: "threshold_decay_min_pct must not exceed threshold_decay_max_pct."}
            )
        return attrs

    def validate_course_section_settings(self, value: dict[str, Any]) -> SectionSettings:
        merged = replace(self.instance.section_settings(), **value)
        error = merged.validation_error()
        if error is not None:
            raise serializers.ValidationError(error)
        return merged

    def validate_race_block_week_defaults(self, value: dict[str, Any]) -> dict[str, Any]:
        from races.serializers import MAX_BLOCK_PLAN_WEEKS

        known_keys = {bucket.key for bucket in RACE_DISTANCE_BUCKETS}
        for key, weeks in value.items():
            if key not in known_keys:
                raise serializers.ValidationError(f'Unknown race distance bucket "{key}".')
            if not isinstance(weeks, int) or not (1 <= weeks <= MAX_BLOCK_PLAN_WEEKS):
                raise serializers.ValidationError(f'"{key}" must be an integer between 1 and {MAX_BLOCK_PLAN_WEEKS}.')
        return {**self.instance.race_block_week_defaults, **value}

    def validate_max_running_power_watts(self, value: int) -> int:
        return max(400, min(2000, value))

    def update(self, instance: User, validated_data: dict[str, Any]) -> User:
        settings = validated_data.pop("course_section_settings", None)
        if settings is not None:
            instance.set_section_settings(settings)
        if "best_effort_top_n_power" in validated_data:
            power_override = validated_data.pop("best_effort_top_n_power")
            instance.best_effort_top_n_power = None if power_override == -1 else power_override
        return super().update(instance, validated_data)

    class Meta:
        model = User
        fields = [
            "name",
            "age",
            "weight_kg",
            "ftp",
            "critical_run_power",
            "threshold_pace",
            "lthr",
            "max_hr",
            "resting_hr",
            "best_effort_top_n",
            "best_effort_top_n_running_pace",
            "best_effort_top_n_power",
            "ftp_calculation_method",
            "max_running_power_watts",
            "running_power_source",
            "bike_power_source",
            "hr_source",
            "cadence_source",
            "overlap_handling",
            "rename_matched_activities",
            "append_match_date_to_name",
            "copy_matched_workout_tags",
            "lap_source",
            "default_shoe_limit_km",
            "threshold_window_days",
            "threshold_sanity_pct",
            "threshold_warning_days",
            "threshold_decay_enabled",
            "threshold_decay_tau_days",
            "threshold_decay_min_pct",
            "threshold_decay_max_pct",
            "decoupling_vi_limit_bike",
            "decoupling_vi_limit_run",
            "decoupling_if_limit",
            "decoupling_min_steady_minutes",
            "decoupling_warmup_minutes",
            "decoupling_use_workout_warmup",
            "decoupling_warm_air_temp",
            "decoupling_warm_skin_temp",
            "decoupling_hot_air_temp",
            "decoupling_hot_skin_temp",
            "course_section_settings",
            "race_block_weeks",
            "race_key_session_cap",
            "race_block_week_defaults",
        ]
        extra_kwargs = {
            field: {"required": False}
            for field in [
                "name",
                "age",
                "weight_kg",
                "ftp",
                "critical_run_power",
                "threshold_pace",
                "lthr",
                "max_hr",
                "resting_hr",
                "ftp_calculation_method",
                "running_power_source",
                "bike_power_source",
                "hr_source",
                "cadence_source",
                "overlap_handling",
                "rename_matched_activities",
                "append_match_date_to_name",
                "copy_matched_workout_tags",
                "lap_source",
                "threshold_warning_days",
                "decoupling_vi_limit_bike",
                "decoupling_vi_limit_run",
                "decoupling_if_limit",
                "decoupling_min_steady_minutes",
                "decoupling_warmup_minutes",
                "decoupling_use_workout_warmup",
                "decoupling_warm_air_temp",
                "decoupling_warm_skin_temp",
                "decoupling_hot_air_temp",
                "decoupling_hot_skin_temp",
                "race_block_weeks",
                "race_key_session_cap",
                "race_block_week_defaults",
            ]
        }


class ZoneSerializer(serializers.Serializer):
    name = serializers.CharField()
    low_pct = serializers.FloatField()
    high_pct = serializers.FloatField()


class ZoneSetSerializer(serializers.Serializer):
    type = serializers.CharField()
    reference = serializers.SerializerMethodField()
    zones = ZoneSerializer(many=True)

    def get_reference(self, obj: ZoneSet) -> int | None:
        return reference_for(obj.athlete, obj.type, activity=self.context.get("activity"))


class ZoneSetReplaceSerializer(serializers.Serializer):
    zones = ZoneSerializer(many=True)


class FitnessPointSerializer(serializers.Serializer):
    date = serializers.DateField()
    ctl = serializers.FloatField()
    atl = serializers.FloatField()
    tsb = serializers.FloatField()


class BestEffortRecomputeJobSerializer(serializers.ModelSerializer):
    object = serializers.SerializerMethodField()

    class Meta:
        model = BestEffortRecomputeJob
        fields = [
            "id",
            "object",
            "status",
            "kind",
            "total_items",
            "processed_items",
            "error_message",
            "created_at",
            "completed_at",
        ]

    def get_object(self, obj: BestEffortRecomputeJob) -> str:
        return "best_effort_recompute_job"


class ThresholdRebuildJobSerializer(serializers.ModelSerializer):
    """GET /v1/athletes/{id}/threshold-rebuild-jobs/{job_id}. phase/processed_items/total_items
    describe the step in progress - each threshold field's ledger in turn, then "tss"; the counts
    restart at each phase."""

    object = serializers.SerializerMethodField()

    class Meta:
        model = ThresholdRebuildJob
        fields = [
            "id",
            "object",
            "status",
            "phase",
            "processed_items",
            "total_items",
            "error_message",
            "activity_id",
            "fields",
            "from_date",
            "created_at",
            "started_at",
            "completed_at",
        ]

    def get_object(self, obj: ThresholdRebuildJob) -> str:
        return "threshold_rebuild_job"


class RunningPowerSourceRecomputeJobSerializer(serializers.ModelSerializer):
    object = serializers.SerializerMethodField()

    class Meta:
        model = RunningPowerSourceRecomputeJob
        fields = [
            "id",
            "object",
            "status",
            "total_items",
            "processed_items",
            "swapped_items",
            "skipped_items",
            "error_message",
            "created_at",
            "completed_at",
        ]

    def get_object(self, obj: RunningPowerSourceRecomputeJob) -> str:
        return "running_power_source_recompute_job"
