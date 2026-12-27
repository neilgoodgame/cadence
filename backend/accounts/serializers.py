from dataclasses import asdict
from datetime import date
from typing import Any

from rest_framework import serializers

from .models import PersonalAccessToken, User, UserRelationship


class UserSerializer(serializers.ModelSerializer):
    course_section_settings = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "name",
            "email",
            "age",
            "weight_kg",
            "ftp",
            "critical_run_power",
            "threshold_pace",
            "lthr",
            "max_hr",
            "resting_hr",
            "is_coach",
            "is_admin",
            "best_effort_top_n",
            "best_effort_top_n_running_pace",
            "best_effort_top_n_power",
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
            "email_verified",
            "race_block_weeks",
            "race_key_session_cap",
            "race_block_week_defaults",
            "course_section_settings",
        ]

    def get_course_section_settings(self, user: User) -> dict:
        return asdict(user.section_settings())


class VerifyEmailSerializer(serializers.Serializer):
    token = serializers.CharField()


class RegisterSerializer(serializers.Serializer):
    name = serializers.CharField()
    email = serializers.EmailField(required=False)
    password = serializers.CharField(required=False, min_length=10, write_only=True)
    provider = serializers.ChoiceField(choices=["strava", "google", "apple"], required=False)
    id_token = serializers.CharField(required=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs.get("provider"):
            if not attrs.get("id_token"):
                raise serializers.ValidationError("id_token is required for social signup.")
        elif not attrs.get("email") or not attrs.get("password"):
            raise serializers.ValidationError("email and password are required for email signup.")
        return attrs


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)


class CoachedAthleteSerializer(serializers.Serializer):
    relationship_id = serializers.CharField()
    user_id = serializers.CharField()
    name = serializers.CharField()
    role = serializers.CharField()
    compliance = serializers.FloatField()
    tsb = serializers.IntegerField()
    last_activity_at = serializers.DateTimeField(allow_null=True)


class ShareSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    handle = serializers.CharField(allow_null=True)
    role = serializers.CharField()
    status = serializers.CharField()
    since = serializers.DateField()
    is_virtual = serializers.BooleanField()


class CreateShareSerializer(serializers.Serializer):
    invitee = serializers.CharField()
    role = serializers.ChoiceField(choices=[UserRelationship.ROLE_VIEWER, UserRelationship.ROLE_COACH])


class UpdateShareSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=[UserRelationship.ROLE_VIEWER, UserRelationship.ROLE_COACH])


class RosterEntrySerializer(serializers.Serializer):
    athlete_id = serializers.CharField()
    name = serializers.CharField()
    compliance = serializers.FloatField()
    tsb = serializers.IntegerField()
    flags = serializers.IntegerField()


class CoachAthleteSerializer(serializers.Serializer):
    athlete_id = serializers.CharField()
    ctl = serializers.IntegerField()
    atl = serializers.IntegerField()
    tsb = serializers.IntegerField()
    next_workout = serializers.CharField(allow_null=True)


class AccessTokenSerializer(serializers.ModelSerializer):
    created = serializers.SerializerMethodField()
    delegated_athlete_id = serializers.CharField(allow_null=True)

    class Meta:
        model = PersonalAccessToken
        fields = ["id", "name", "prefix", "scopes", "created", "expires_at", "last_used", "delegated_athlete_id"]

    def get_created(self, obj: PersonalAccessToken) -> date:
        return obj.created.date()


class CreateAccessTokenSerializer(serializers.Serializer):
    name = serializers.CharField()
    scopes = serializers.ListField(child=serializers.CharField(), allow_empty=False)
    expires_at = serializers.DateField(required=False, allow_null=True)
    # Optional - only meaningful when it differs from the caller's own id, minting a token
    # delegated to an athlete the caller actively coaches (or views). See
    # accounts.delegation.require_active_coach_access.
    athlete_id = serializers.CharField(required=False, allow_null=True)


class CreateVirtualCoachSerializer(serializers.Serializer):
    name = serializers.CharField()
    scopes = serializers.ListField(child=serializers.CharField(), allow_empty=False)


class OAuthClientCredentialsSerializer(serializers.Serializer):
    client_id = serializers.CharField()
    client_secret = serializers.CharField()


class VirtualCoachCreatedSerializer(serializers.Serializer):
    share = ShareSerializer()
    email = serializers.CharField()
    password = serializers.CharField()
    token = serializers.SerializerMethodField()
    oauth_client = OAuthClientCredentialsSerializer()

    def get_token(self, obj: dict[str, Any]) -> dict[str, Any]:
        payload = AccessTokenSerializer(obj["token"]).data
        payload["secret"] = obj["secret"]
        return payload
