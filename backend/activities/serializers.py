from typing import Any

from rest_framework import serializers

from .models import Activity, ActivityComment, ActivityDurability, BestEffort, DurationCurve, Lap, Merge, Tag


class ActivityDurabilitySerializer(serializers.ModelSerializer):
    class Meta:
        model = ActivityDurability
        fields = ["threshold", "window_s", "power", "start_offset_s"]


class ActivitySerializer(serializers.ModelSerializer):
    tags = serializers.SerializerMethodField()
    child_activity_ids = serializers.SerializerMethodField()
    duplicate_activity_ids = serializers.SerializerMethodField()
    threshold_history = serializers.SerializerMethodField()
    durability = serializers.SerializerMethodField()

    class Meta:
        model = Activity
        fields = [
            "id",
            "athlete_id",
            "sport",
            "environment",
            "has_gps",
            "name",
            "start_date",
            "source",
            "device",
            "moving_time",
            "distance_km",
            "distance_source",
            "power_source",
            "avg_power",
            "norm_power",
            "intensity",
            "tss",
            "avg_hr",
            "max_hr",
            "ascent",
            "max_power",
            "avg_cadence",
            "max_cadence",
            "max_speed",
            "total_descent",
            "elevation_min",
            "elevation_max",
            "calories",
            "trimp",
            "avg_left_balance_pct",
            "threshold_history",
            "start_weight_kg",
            "end_weight_kg",
            "fluids_ml",
            "avg_air_temp",
            "avg_humidity",
            "avg_heat_strain",
            "max_heat_strain",
            "avg_core_temp",
            "max_core_temp",
            "avg_skin_temp",
            "max_skin_temp",
            "aerobic_training_effect",
            "anaerobic_training_effect",
            "training_effect_label",
            "decoupling_pct",
            "ef_first",
            "ef_second",
            "steady_seconds",
            "decoupling_qualified",
            "decoupling_reasons",
            "decoupling_vi",
            "decoupling_if",
            "decoupling_avg_temp",
            "decoupling_avg_core",
            "decoupling_avg_skin",
            "decoupling_warm",
            "decoupling_hot",
            "decoupling_hr_coverage_pct",
            "decoupling_power_coverage_pct",
            "decoupling_halves",
            "durability",
            "tags",
            "workout_id",
            "bike_id",
            "shoe_id",
            "parent_activity_id",
            "child_activity_ids",
            "primary_activity_id",
            "duplicate_activity_ids",
        ]

    def get_tags(self, obj: Activity) -> list[str]:
        return list(obj.tags.order_by("name").values_list("name", flat=True))

    def get_child_activity_ids(self, obj: Activity) -> list[str]:
        if obj.sport != "multisport":
            return []
        return list(obj.child_activities.order_by("start_date").values_list("id", flat=True))

    def get_duplicate_activity_ids(self, obj: Activity) -> list[str]:
        # A duplicate can never itself be a primary (chains are rejected on update),
        # so skip the lookup for anything already linked to a primary.
        if obj.primary_activity_id:
            return []
        return list(obj.duplicate_activities.order_by("start_date").values_list("id", flat=True))

    def get_durability(self, obj: Activity) -> list[dict]:
        return ActivityDurabilitySerializer(obj.durability_rows.order_by("threshold", "window_s"), many=True).data

    def get_threshold_history(self, obj: Activity) -> list[dict]:
        # Two distinct signals, both keyed off this activity - empty for the vast majority of
        # activities:
        # (1) Entries this activity's own effort produced (source_activity == obj) - "is this
        #     activity itself a new PR."
        # (2) Entries whose current_from == this activity's own date but whose source is a
        #     DIFFERENT, earlier activity - this activity's own ingest/recompute pass is what
        #     noticed an earlier, dormant effort had become current, once its window rival aged
        #     out (see ThresholdHistory.current_from's docstring - a confirmed real scenario, not
        #     hypothetical: importing today's run can be the trigger that reveals a months-old
        #     effort just took over). Distinguished from (1) via source_activity_id - equal to
        #     obj.id for (1), a different activity's id for (2).
        from athletes.models import ThresholdHistory

        def is_current(entry: ThresholdHistory) -> bool:
            # A correction-only row (issue #493 - a backdated manual edit that never actually
            # took over) is never current - the "no later row exists" check below only catches
            # the has-a-later-row half of that; a correction-only row that's stale on arrival
            # instead (no later row at all) needs this explicit check too.
            if entry.is_correction_only:
                return False
            return not ThresholdHistory.objects.filter(
                athlete_id=obj.athlete_id, field=entry.field, effective_from__gt=entry.effective_from
            ).exists()

        def as_dict(entry: ThresholdHistory) -> dict:
            value = entry.value_pace if entry.field == "threshold_pace" else entry.value_numeric
            return {
                "field": entry.field,
                "value": value,
                "is_current": is_current(entry),
                "source_activity_id": entry.source_activity_id,
            }

        own_effort = obj.threshold_history.all()
        revealed = (
            ThresholdHistory.objects.filter(athlete_id=obj.athlete_id, current_from=obj.start_date.date())
            .exclude(source_activity_id=obj.id)
            # A decayed row (issue #480's decay core, #485) becomes current with no source
            # activity at all, same as a manual edit - it isn't "revealed" by this activity either.
            .exclude(kind="decayed")
            # Nor is a correction-only row (issue #493) - its current_from matching this
            # activity's date is a backdating coincidence, not something this activity's own
            # ingest/recompute pass actually noticed.
            .exclude(is_correction_only=True)
        )
        return [as_dict(entry) for entry in [*own_effort, *revealed]]


class ActivityUpdateSerializer(serializers.Serializer):
    name = serializers.CharField(required=False)
    sport = serializers.ChoiceField(choices=Activity.SPORT_CHOICES, required=False)
    workout_id = serializers.CharField(required=False, allow_null=True)
    bike_id = serializers.CharField(required=False, allow_null=True)
    shoe_id = serializers.CharField(required=False, allow_null=True)
    primary_activity_id = serializers.CharField(required=False, allow_null=True)
    start_weight_kg = serializers.FloatField(required=False, allow_null=True)
    end_weight_kg = serializers.FloatField(required=False, allow_null=True)
    fluids_ml = serializers.IntegerField(required=False, allow_null=True)
    avg_air_temp = serializers.FloatField(required=False, allow_null=True)
    avg_humidity = serializers.IntegerField(required=False, allow_null=True)
    aerobic_training_effect = serializers.FloatField(required=False, allow_null=True, min_value=0.0, max_value=5.0)
    anaerobic_training_effect = serializers.FloatField(required=False, allow_null=True, min_value=0.0, max_value=5.0)


class MergeActivitiesSerializer(serializers.Serializer):
    source_id = serializers.CharField()
    fields = serializers.ListField(child=serializers.CharField(), allow_empty=False)
    null_policy = serializers.ChoiceField(choices=Merge.NULL_POLICY_CHOICES)
    offset_seconds = serializers.IntegerField(required=False, allow_null=True, default=None)
    hide_source = serializers.BooleanField(required=False, default=False)
    preview = serializers.BooleanField(required=False, default=False)
    # Issue #503 (phase 1).
    copy_mode = serializers.ChoiceField(choices=[("overwrite", "Overwrite"), ("attach", "Attach")], default="overwrite")
    # Issue #503 (phase 3): only meaningful with copy_mode="attach" and fields=["heartrate"] or
    # ["cadence"] - ignored for fields=["power"], which still classifies by device instead.
    source_kind = serializers.CharField(required=False, allow_null=True, default=None)
    # Issue #541: only meaningful when "power" is one of fields - "as_null" (the default) masks
    # a confirmed power-meter dropout the same as a missing source sample; "keep" preserves the
    # pre-#541 behavior of copying a dropout zero through like any other reading.
    zero_policy = serializers.ChoiceField(choices=[("keep", "Keep"), ("as_null", "As null")], default="as_null")
    # "queue" (default) runs the athlete-wide threshold-ledger/TSS rebuild as a ThresholdRebuildJob
    # after the merge; "skip" leaves it for the athlete to run later. See merge_service's
    # ThresholdRebuildMode - "inline" is internal only and not accepted here.
    threshold_rebuild = serializers.ChoiceField(choices=[("queue", "Queue"), ("skip", "Skip")], default="queue")


class SetPrimarySourceSerializer(serializers.Serializer):
    """POST /v1/activities/{id}/primary-source request body (issue #503 phase 1)."""

    field = serializers.CharField()
    source_id = serializers.CharField()


class DetachSourceSerializer(serializers.Serializer):
    """POST /v1/activities/{id}/detach-source request body (issue #542). preview defaults False
    here - REST callers opt in explicitly; the MCP tool defaults it True instead, matching
    merge_activities' own REST-vs-MCP preview-default split."""

    source_id = serializers.CharField()
    preview = serializers.BooleanField(required=False, default=False)


class StreamPatchSerializer(serializers.Serializer):
    """POST /v1/activities/{id}/streams/patch request body (issue #540, phase 6)."""

    field = serializers.CharField()
    from_source = serializers.CharField()
    # [[start_t, end_t], ...] inclusive pairs, or the literal string "flagged" - see
    # validate_segments. kind/reference are only meaningful (and required) for "flagged"; ignored
    # otherwise.
    segments = serializers.JSONField()
    kind = serializers.ChoiceField(
        choices=[("contact_loss", "Contact loss"), ("cadence_lock", "Cadence lock")],
        required=False,
        allow_null=True,
        default=None,
    )
    reference = serializers.CharField(required=False, allow_null=True, default=None)
    preview = serializers.BooleanField(required=False, default=False)

    def validate_segments(self, value):
        if value == "flagged":
            return value
        malformed = not isinstance(value, list) or not all(
            isinstance(seg, list) and len(seg) == 2 and all(isinstance(x, int) for x in seg) for seg in value
        )
        if malformed:
            raise serializers.ValidationError("segments must be 'flagged' or a list of [start_t, end_t] pairs.")
        return [tuple(seg) for seg in value]


class RepairProposalSerializer(serializers.Serializer):
    """POST /v1/activities/{id}/streams/repair-proposal request body (issue #636, part 2). A POST
    only because the body can be large; the endpoint is read-only. kind and params only apply when
    segments is "flagged" (kind is then required)."""

    field = serializers.CharField()
    segments = serializers.JSONField()
    kind = serializers.ChoiceField(
        choices=[(k, k) for k in ("contact_loss", "cadence_lock", "hr_model", "spike", "all")],
        required=False,
        allow_null=True,
        default=None,
    )
    params = serializers.DictField(required=False, allow_null=True, default=None)
    method = serializers.ChoiceField(choices=["auto", "interpolate", "model"], required=False, default="auto")
    interpolate_max_s = serializers.IntegerField(required=False, default=30)

    def validate_segments(self, value):
        if value == "flagged":
            return value
        malformed = not isinstance(value, list) or not all(
            isinstance(seg, list) and len(seg) == 2 and all(isinstance(x, int) for x in seg) for seg in value
        )
        if malformed:
            raise serializers.ValidationError("segments must be 'flagged' or a list of [start_t, end_t] pairs.")
        return [tuple(seg) for seg in value]


class StreamCleanSerializer(RepairProposalSerializer):
    """POST /v1/activities/{id}/streams/clean request body (issue #636, part 3): the proposal body
    plus preview, and optionally the stats of the proposal the caller reviewed - if the data has
    since changed so that they no longer match, the request is refused (409)."""

    preview = serializers.BooleanField(required=False, default=False)
    exclude_from_hr_metrics = serializers.BooleanField(required=False, default=False)
    proposal_stats = serializers.ListField(child=serializers.DictField(), required=False, allow_null=True, default=None)


class StreamUnpatchSerializer(serializers.Serializer):
    """POST /v1/activities/{id}/streams/unpatch request body (issue #540, phase 6). patch_id is
    optional, same "required only if more than one active" rule as POST .../unmerge's merge_id."""

    patch_id = serializers.CharField(required=False, allow_null=True, default=None)


class LapSerializer(serializers.ModelSerializer):
    # step_* fields are flattened directly onto the lap (rather than a nested workout_step
    # object) so the frontend can render step context without an N+1 workout-step lookup per
    # lap. Null whenever workout_step_id is null (an "original"-sourced lap, an unmatched
    # activity, or an unattributed trailing/leading segment - see lap_derivation.py).
    step_kind = serializers.SerializerMethodField()
    step_target_type = serializers.SerializerMethodField()
    step_target_low = serializers.SerializerMethodField()
    step_target_high = serializers.SerializerMethodField()
    step_target_style = serializers.SerializerMethodField()
    step_power_unit = serializers.SerializerMethodField()
    # The step's own planned duration/distance - distinct from this lap's `duration`/
    # `distance_km`, which are what was actually recorded. Lets the frontend tell two laps with
    # an identical target apart when they're genuinely different steps (e.g. a 20s 100%-FTP
    # block vs a 600s 100%-FTP block) - see lapPresentation.ts::summarizeSteps.
    step_duration = serializers.SerializerMethodField()
    step_distance = serializers.SerializerMethodField()

    class Meta:
        model = Lap
        fields = [
            "index",
            "duration",
            "distance_km",
            "avg_hr",
            "avg_power",
            "workout_step_id",
            "repeat_index",
            "step_kind",
            "step_target_type",
            "step_target_low",
            "step_target_high",
            "step_target_style",
            "step_power_unit",
            "step_duration",
            "step_distance",
        ]

    def get_step_kind(self, obj: Lap) -> str | None:
        return obj.workout_step.kind if obj.workout_step_id else None

    def get_step_target_type(self, obj: Lap) -> str | None:
        return obj.workout_step.target_type if obj.workout_step_id else None

    def get_step_target_low(self, obj: Lap) -> float | None:
        return obj.workout_step.target_low if obj.workout_step_id else None

    def get_step_target_high(self, obj: Lap) -> float | None:
        return obj.workout_step.target_high if obj.workout_step_id else None

    def get_step_target_style(self, obj: Lap) -> str | None:
        return obj.workout_step.target_style if obj.workout_step_id else None

    def get_step_power_unit(self, obj: Lap) -> str | None:
        return obj.workout_step.power_unit if obj.workout_step_id else None

    def get_step_duration(self, obj: Lap) -> int | None:
        return obj.workout_step.duration if obj.workout_step_id else None

    def get_step_distance(self, obj: Lap) -> int | None:
        return obj.workout_step.distance if obj.workout_step_id else None


class TagSerializer(serializers.ModelSerializer):
    # Populated via TagListView's `.annotate(count=Count("activity_tags"))`; falls back to
    # 0 for instances returned outside that queryset (e.g. the create/attach response).
    count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Tag
        fields = ["id", "name", "origin", "color", "count"]
        read_only_fields = ["id", "origin"]


class DurationCurveSerializer(serializers.ModelSerializer):
    class Meta:
        model = DurationCurve
        fields = ["metric", "extends_to", "points"]


class BestEffortSerializer(serializers.ModelSerializer):
    activity_id = serializers.CharField(read_only=True)
    activity_name = serializers.CharField(source="activity.name", read_only=True)

    class Meta:
        model = BestEffort
        fields = ["window", "value", "unit", "date", "activity_id", "activity_name"]


class TagAttachSerializer(serializers.Serializer):
    tag_id = serializers.CharField(required=False)
    name = serializers.CharField(required=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not attrs.get("tag_id") and not attrs.get("name"):
            raise serializers.ValidationError("Provide either tag_id or name.")
        return attrs


class TagNameSerializer(serializers.Serializer):
    """A bare tag name - used for both creating a standalone tag and renaming one."""

    name = serializers.CharField(max_length=100)

    def validate_name(self, value: str) -> str:
        value = value.strip()
        if not value:
            raise serializers.ValidationError("name cannot be empty.")
        return value


class ActivityCommentSerializer(serializers.ModelSerializer):
    author_id = serializers.CharField(read_only=True)
    author_name = serializers.CharField(source="author.name", read_only=True)
    author_role = serializers.SerializerMethodField()

    class Meta:
        model = ActivityComment
        fields = ["id", "activity_id", "author_id", "author_name", "author_role", "parent_id", "text", "created"]

    def get_author_role(self, obj: ActivityComment) -> str:
        if obj.author_id == obj.activity.athlete_id:
            return "athlete"
        from accounts.models import UserRelationship

        relationship = UserRelationship.objects.filter(
            owner_id=obj.activity.athlete_id, grantee_id=obj.author_id, status=UserRelationship.STATUS_ACTIVE
        ).first()
        return relationship.role if relationship else "viewer"


class ActivityCommentCreateSerializer(serializers.Serializer):
    text = serializers.CharField(max_length=4000, trim_whitespace=True)
    # Optional - omit for a top-level comment, or an existing top-level comment's id to reply
    # to it. See views.ActivityCommentListView.post for the single-level-threading rule this
    # enforces (belongs to the same activity, and isn't itself a reply).
    parent_id = serializers.CharField(required=False, allow_null=True)

    def validate_text(self, value: str) -> str:
        if not value.strip():
            raise serializers.ValidationError("Comment text cannot be empty.")
        return value
