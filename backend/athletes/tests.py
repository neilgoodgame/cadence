from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from accounts.models import User, UserRelationship
from activities.models import Activity, ActivityDurability, BestEffort, Record
from authn.jwt_utils import mint_jwt
from authn.oauth_utils import issue_token_pair
from races.models import Race
from uploads.processing import _trim_kind_window

from . import threshold_history, threshold_suggestions
from .models import (
    AcceptedThresholdCandidate,
    BestEffortRecomputeJob,
    RunningPowerSourceRecomputeJob,
    ThresholdHistory,
    ZoneSet,
)
from .threshold_history import (
    candidate_statuses,
    current_window_value,
    is_stale,
    rebuild_history_stream,
    rebuild_history_stream_from,
    record_manual_value,
    refresh_field,
    rejected_candidates,
    replay_from,
    replay_full_history,
    upcoming_drop,
    warning_lead_days,
)
from .views import threshold_summary_for_field
from .zones import DEFAULT_PACE_ZONES, DEFAULT_ZONES, reference_for


def _bearer_client(user, scope="activities:read activities:write workouts:write calendar:write coach gear:write"):
    access_token, _ = issue_token_pair(user, scope=scope)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token.token}")
    return client


def _delegated_client(sub, athlete_id, scopes):
    token, _claims = mint_jwt(sub=sub.id, athlete_id=athlete_id.id, scopes=scopes, expires_in=60)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


class AthleteDetailViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(
            email="athlete@example.cc", password="x", name="Athlete", ftp=250, lthr=160, threshold_pace="4:00"
        )
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")

    def test_self_can_read_own_profile(self):
        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["ftp"], 250)

    def test_outsider_without_relationship_is_forbidden(self):
        response = _bearer_client(self.outsider).get(f"/v1/athletes/{self.athlete.id}")
        self.assertEqual(response.status_code, 403)

    def test_active_viewer_can_read_via_delegated_jwt(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.outsider,
            role=UserRelationship.ROLE_VIEWER,
            status=UserRelationship.STATUS_ACTIVE,
        )
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.get(f"/v1/athletes/{self.athlete.id}")
        self.assertEqual(response.status_code, 200)

    def test_running_power_cap_defaults_and_clamps_updates(self):
        client = _bearer_client(self.athlete)
        url = f"/v1/athletes/{self.athlete.id}"
        self.assertEqual(client.get(url).json()["max_running_power_watts"], 1000)
        for requested, expected in ((300, 400), (725, 725), (2500, 2000)):
            response = client.patch(url, {"max_running_power_watts": requested}, format="json")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["max_running_power_watts"], expected)
            self.athlete.refresh_from_db()
            self.assertEqual(self.athlete.max_running_power_watts, expected)

    def test_self_can_update_thresholds(self):
        response = _bearer_client(self.athlete).patch(f"/v1/athletes/{self.athlete.id}", {"ftp": 280}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["ftp"], 280)
        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.ftp, 280)

    def test_updating_a_threshold_creates_a_manual_ledger_entry(self):
        response = _bearer_client(self.athlete).patch(f"/v1/athletes/{self.athlete.id}", {"ftp": 280}, format="json")
        self.assertEqual(response.status_code, 200)

        entry = ThresholdHistory.objects.get(athlete=self.athlete, field="ftp")
        self.assertEqual(entry.value_numeric, 280)
        self.assertIsNone(entry.source_activity_id)
        self.assertEqual(entry.effective_from, date.today())

    def test_resubmitting_the_same_value_does_not_duplicate_the_ledger_entry(self):
        # The Preferences form resubmits every field on every save regardless of whether it was
        # actually edited - re-saving with the athlete's existing ftp=250 must not insert a
        # second entry.
        client = _bearer_client(self.athlete)
        client.patch(f"/v1/athletes/{self.athlete.id}", {"ftp": 280}, format="json")
        client.patch(f"/v1/athletes/{self.athlete.id}", {"ftp": 280, "weight_kg": 70.0}, format="json")

        self.assertEqual(ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp").count(), 1)

    def test_updating_threshold_pace_creates_a_manual_ledger_entry(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"threshold_pace": "3:45"}, format="json"
        )
        self.assertEqual(response.status_code, 200)

        entry = ThresholdHistory.objects.get(athlete=self.athlete, field="threshold_pace")
        self.assertEqual(entry.value_pace, "3:45")
        self.assertIsNone(entry.source_activity_id)

    def test_update_with_no_existing_zone_set_reports_no_recompute(self):
        response = _bearer_client(self.athlete).patch(f"/v1/athletes/{self.athlete.id}", {"ftp": 280}, format="json")
        self.assertEqual(response.json()["zones_recomputed"], [])

    def test_self_edit_records_set_by_as_the_athlete(self):
        response = _bearer_client(self.athlete).patch(f"/v1/athletes/{self.athlete.id}", {"ftp": 280}, format="json")
        self.assertEqual(response.status_code, 200)

        entry = ThresholdHistory.objects.get(athlete=self.athlete, field="ftp")
        self.assertEqual(entry.set_by_id, self.athlete.id)

    def test_coach_edit_records_set_by_as_the_coach(self):
        coach = User.objects.create_user(email="coach@example.cc", password="x", name="Coach", is_coach=True)
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=coach,
            role=UserRelationship.ROLE_COACH,
            status=UserRelationship.STATUS_ACTIVE,
        )
        client = _delegated_client(coach, self.athlete, scopes=["activities:write"])

        response = client.patch(f"/v1/athletes/{self.athlete.id}", {"ftp": 280}, format="json")

        self.assertEqual(response.status_code, 200)
        entry = ThresholdHistory.objects.get(athlete=self.athlete, field="ftp")
        self.assertEqual(entry.set_by_id, coach.id)

    def test_update_with_existing_zone_set_reports_recompute(self):
        ZoneSet.objects.create(athlete=self.athlete, type="bike_power", zones=DEFAULT_ZONES)
        response = _bearer_client(self.athlete).patch(f"/v1/athletes/{self.athlete.id}", {"ftp": 280}, format="json")
        self.assertEqual(response.json()["zones_recomputed"], ["bike_power"])

    def test_self_can_update_weight(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"weight_kg": 71.5}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["weight_kg"], 71.5)
        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.weight_kg, 71.5)

    def test_self_can_update_resting_hr(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"resting_hr": 48}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["resting_hr"], 48)
        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.resting_hr, 48)

    def test_resting_hr_update_does_not_trigger_zone_recompute(self):
        # resting_hr isn't a zone reference threshold (it only feeds the Karvonen HRR%
        # stat) - unlike ftp/lthr/max_hr, changing it shouldn't report any recompute.
        ZoneSet.objects.create(athlete=self.athlete, type="heart_rate", zones=DEFAULT_ZONES)
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"resting_hr": 48}, format="json"
        )
        self.assertEqual(response.json()["zones_recomputed"], [])

    def test_self_can_update_default_shoe_limit_km(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"default_shoe_limit_km": 1000}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["default_shoe_limit_km"], 1000)
        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.default_shoe_limit_km, 1000)

    def test_default_shoe_limit_km_defaults_to_800(self):
        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}")
        self.assertEqual(response.json()["default_shoe_limit_km"], 800)

    def test_self_can_update_threshold_window_days(self):
        # Issue #482: the serializer silently dropped this field, so a Save in Preferences never
        # actually took effect.
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"threshold_window_days": 56}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["threshold_window_days"], 56)
        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.threshold_window_days, 56)

    def test_threshold_window_days_out_of_range_is_rejected(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"threshold_window_days": 366}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_self_can_update_threshold_sanity_pct(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"threshold_sanity_pct": 45}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["threshold_sanity_pct"], 45)
        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.threshold_sanity_pct, 45)

    def test_threshold_sanity_pct_out_of_range_is_rejected(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"threshold_sanity_pct": 101}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    # --- Threshold decay settings (issue #485): model fields existed since #546, exposed here ---

    def test_self_can_update_threshold_decay_enabled(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"threshold_decay_enabled": True}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["threshold_decay_enabled"])
        self.athlete.refresh_from_db()
        self.assertTrue(self.athlete.threshold_decay_enabled)

    def test_self_can_update_threshold_decay_tau_days(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"threshold_decay_tau_days": 30}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["threshold_decay_tau_days"], 30)
        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.threshold_decay_tau_days, 30)

    def test_threshold_decay_tau_days_out_of_range_is_rejected(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"threshold_decay_tau_days": 6}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"threshold_decay_tau_days": 91}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_self_can_update_threshold_decay_min_and_max_pct(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}",
            {"threshold_decay_min_pct": 5, "threshold_decay_max_pct": 15},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["threshold_decay_min_pct"], 5)
        self.assertEqual(response.json()["threshold_decay_max_pct"], 15)
        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.threshold_decay_min_pct, 5)
        self.assertEqual(self.athlete.threshold_decay_max_pct, 15)

    def test_threshold_decay_min_pct_out_of_range_is_rejected(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"threshold_decay_min_pct": 11}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_threshold_decay_max_pct_out_of_range_is_rejected(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"threshold_decay_max_pct": 31}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_threshold_decay_min_pct_exceeding_stored_max_pct_is_rejected(self):
        # The athlete's stored max_pct (default 12) is the bound when the request only sends
        # min_pct - not just the two fields sent together in the same request.
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"threshold_decay_min_pct": 10}, format="json"
        )
        self.assertEqual(response.status_code, 200)  # 10 <= stored max_pct (12) - allowed

        self.athlete.refresh_from_db()
        self.athlete.threshold_decay_max_pct = 8
        self.athlete.save(update_fields=["threshold_decay_max_pct"])
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"threshold_decay_min_pct": 9}, format="json"
        )
        self.assertEqual(response.status_code, 400)  # 9 > stored max_pct (8) - rejected
        self.assertIn("threshold_decay_min_pct", response.json()["error"]["message"])

    def test_threshold_decay_max_pct_below_stored_min_pct_is_rejected_against_max_pct(self):
        # The mirror of the test above - the request only sends max_pct this time, so the error
        # must name max_pct, not min_pct (the field it would wrongly land on if the validation
        # always blamed min_pct regardless of which field the client actually touched).
        self.athlete.threshold_decay_min_pct = 5
        self.athlete.save(update_fields=["threshold_decay_min_pct"])

        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"threshold_decay_max_pct": 3}, format="json"
        )

        self.assertEqual(response.status_code, 400)  # 3 < stored min_pct (5) - rejected
        self.assertIn("threshold_decay_max_pct", response.json()["error"]["message"])

    def test_threshold_decay_min_max_pct_rejected_when_swapped_in_the_same_request(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}",
            {"threshold_decay_min_pct": 15, "threshold_decay_max_pct": 5},
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_self_can_update_race_block_weeks(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"race_block_weeks": 20}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["race_block_weeks"], 20)

    def test_race_block_week_defaults_merges_rather_than_replaces(self):
        client = _bearer_client(self.athlete)
        response = client.patch(
            f"/v1/athletes/{self.athlete.id}", {"race_block_week_defaults": {"5k": 9}}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        defaults = response.json()["race_block_week_defaults"]
        self.assertEqual(defaults["5k"], 9)
        self.assertEqual(defaults["marathon"], 16)  # untouched, not reset

    def test_race_block_week_defaults_rejects_an_unknown_bucket(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"race_block_week_defaults": {"made_up": 9}}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_race_block_week_defaults_rejects_an_out_of_range_value(self):
        response = _bearer_client(self.athlete).patch(
            f"/v1/athletes/{self.athlete.id}", {"race_block_week_defaults": {"5k": 99}}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_viewer_cannot_write(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.outsider,
            role=UserRelationship.ROLE_VIEWER,
            status=UserRelationship.STATUS_ACTIVE,
        )
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.patch(f"/v1/athletes/{self.athlete.id}", {"ftp": 999}, format="json")
        self.assertEqual(response.status_code, 403)

    def test_coach_can_write(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.outsider,
            role=UserRelationship.ROLE_COACH,
            status=UserRelationship.STATUS_ACTIVE,
        )
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:write"])
        response = client.patch(f"/v1/athletes/{self.athlete.id}", {"ftp": 300}, format="json")
        self.assertEqual(response.status_code, 200)


class ZoneSetViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(
            email="athlete@example.cc",
            password="x",
            name="Athlete",
            ftp=250,
            lthr=160,
            critical_run_power=270,
            threshold_pace="4:00",
        )
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")

    def test_list_lazily_seeds_default_zones_for_all_four_types(self):
        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/zones")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual({z["type"] for z in data}, {"heart_rate", "bike_power", "run_power", "pace"})
        bike = next(z for z in data if z["type"] == "bike_power")
        self.assertEqual(bike["reference"], 250)
        self.assertEqual(bike["zones"], DEFAULT_ZONES)

    def test_pace_lazily_seeds_daniels_zones_not_the_generic_table(self):
        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/zones")
        pace = next(z for z in response.json()["data"] if z["type"] == "pace")
        self.assertEqual(pace["zones"], DEFAULT_PACE_ZONES)
        self.assertEqual(
            [z["name"] for z in pace["zones"]], ["Easy", "Marathon", "Threshold", "Interval", "Repetition"]
        )

    def test_pace_reference_is_seconds_from_mmss(self):
        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/zones")
        pace = next(z for z in response.json()["data"] if z["type"] == "pace")
        self.assertEqual(pace["reference"], 240)

    def test_outsider_without_relationship_cannot_list(self):
        response = _bearer_client(self.outsider).get(f"/v1/athletes/{self.athlete.id}/zones")
        self.assertEqual(response.status_code, 403)

    def test_replace_zone_set(self):
        new_zones = [{"name": "Z1", "low_pct": 0, "high_pct": 60}, {"name": "Z2", "low_pct": 61, "high_pct": 100}]
        response = _bearer_client(self.athlete).put(
            f"/v1/athletes/{self.athlete.id}/zones/bike_power", {"zones": new_zones}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"type": "bike_power", "reference": 250, "updated": True})
        zone_set = ZoneSet.objects.get(athlete=self.athlete, type="bike_power")
        self.assertEqual(zone_set.zones, new_zones)

    def test_replace_unknown_type_is_rejected(self):
        response = _bearer_client(self.athlete).put(
            f"/v1/athletes/{self.athlete.id}/zones/bananas", {"zones": []}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_replace_missing_zones_field_is_rejected(self):
        response = _bearer_client(self.athlete).put(
            f"/v1/athletes/{self.athlete.id}/zones/bike_power", {}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_viewer_cannot_replace(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.outsider,
            role=UserRelationship.ROLE_VIEWER,
            status=UserRelationship.STATUS_ACTIVE,
        )
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.put(f"/v1/athletes/{self.athlete.id}/zones/bike_power", {"zones": []}, format="json")
        self.assertEqual(response.status_code, 403)


class ReferenceForTests(TestCase):
    """Direct unit coverage of zones.py::reference_for's activity-scoping, independent of the
    HTTP layer covered by ZoneSetActivityScopeTests below."""

    def setUp(self):
        self.athlete = User.objects.create_user(
            email="reference-for@example.cc",
            password="x",
            name="Athlete",
            ftp=250,
            lthr=160,
            critical_run_power=270,
            threshold_pace="4:00",
        )

    def test_without_activity_reads_the_athletes_live_profile(self):
        self.assertEqual(reference_for(self.athlete, "bike_power"), 250)
        self.assertEqual(reference_for(self.athlete, "pace"), 240)  # "4:00" -> 240s

    def test_with_activity_reads_the_ledger_entry_effective_at_that_time(self):
        activity = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Old ride", start_date=timezone.now()
        )
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=200,
            source_activity=activity,
            effective_from=activity.start_date.date(),
            current_from=activity.start_date.date(),
        )
        self.assertEqual(reference_for(self.athlete, "bike_power", activity=activity), 200)

    def test_pace_entry_is_parsed_from_mmss_same_as_the_live_field(self):
        activity = Activity.objects.create(athlete=self.athlete, sport="run", name="Old run", start_date=timezone.now())
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="threshold_pace",
            value_pace="4:30",
            source_activity=activity,
            effective_from=activity.start_date.date(),
            current_from=activity.start_date.date(),
        )
        self.assertEqual(reference_for(self.athlete, "pace", activity=activity), 270)

    def test_heart_rate_ignores_activity_and_always_reads_live(self):
        activity = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Old ride", start_date=timezone.now()
        )
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=200,
            source_activity=activity,
            effective_from=activity.start_date.date(),
            current_from=activity.start_date.date(),
        )
        self.assertEqual(reference_for(self.athlete, "heart_rate", activity=activity), 160)

    def test_no_ledger_entry_returns_none_rather_than_falling_back_to_the_live_profile(self):
        # An activity with no history entry effective at its own date (e.g. predating this
        # feature) should read as "unknown," not silently fall back to the athlete's current
        # FTP - that fallback-to-live behavior is exactly what activity-scoping exists to avoid.
        activity = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="No history", start_date=timezone.now()
        )
        self.assertIsNone(reference_for(self.athlete, "bike_power", activity=activity))

    def test_a_row_only_becomes_current_from_its_current_from_date_not_its_effective_from_date(self):
        # The exact real-world bug this field exists to fix: a worse row dated *after* a still-
        # better one (still well inside the window) must not win just because effective_from <=
        # the target date trivially holds for the worse row's own activity date too.
        better_activity = Activity.objects.create(
            athlete=self.athlete, sport="run", name="Lee Valley", start_date=datetime(2023, 8, 26, tzinfo=UTC)
        )
        worse_activity = Activity.objects.create(
            athlete=self.athlete, sport="run", name="Big Half", start_date=datetime(2023, 9, 3, tzinfo=UTC)
        )
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="threshold_pace",
            value_pace="4:20",
            source_activity=better_activity,
            effective_from=date(2023, 8, 26),
            current_from=date(2023, 8, 26),
        )
        # Only becomes current on 2023-12-22, once the better entry above ages out of the window.
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="threshold_pace",
            value_pace="4:26",
            source_activity=worse_activity,
            effective_from=date(2023, 9, 3),
            current_from=date(2023, 12, 22),
        )
        self.assertEqual(
            reference_for(self.athlete, "pace", activity=worse_activity), 260
        )  # "4:20" -> 260s, not "4:26"


class ZoneSetActivityScopeTests(TestCase):
    """?activity_id= scopes bike_power/run_power/pace's reference to the ledger entry effective
    at that activity's own date instead of the athlete's current (possibly since-changed) profile."""

    def setUp(self):
        self.athlete = User.objects.create_user(
            email="zone-scope@example.cc", password="x", name="Athlete", ftp=250, lthr=160
        )
        self.old_bike_activity = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Old ride", start_date=timezone.now()
        )
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=200,
            source_activity=self.old_bike_activity,
            effective_from=self.old_bike_activity.start_date.date(),
            current_from=self.old_bike_activity.start_date.date(),
        )
        # The athlete's FTP has since gone up - the old activity's own ledger entry should win.
        self.athlete.ftp = 250
        self.athlete.save(update_fields=["ftp"])

    def test_without_activity_id_uses_the_athletes_current_profile(self):
        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/zones")
        bike = next(z for z in response.json()["data"] if z["type"] == "bike_power")
        self.assertEqual(bike["reference"], 250)

    def test_with_activity_id_uses_that_activitys_own_ledger_entry(self):
        response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/zones?activity_id={self.old_bike_activity.id}"
        )
        bike = next(z for z in response.json()["data"] if z["type"] == "bike_power")
        self.assertEqual(bike["reference"], 200)

    def test_heart_rate_reference_is_unaffected_by_activity_id(self):
        # lthr has no history ledger of its own - always live, with or without activity_id.
        response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/zones?activity_id={self.old_bike_activity.id}"
        )
        hr = next(z for z in response.json()["data"] if z["type"] == "heart_rate")
        self.assertEqual(hr["reference"], 160)

    def test_activity_id_belonging_to_another_athlete_404s(self):
        other = User.objects.create_user(email="zone-scope-other@example.cc", password="x", name="Other")
        other_activity = Activity.objects.create(
            athlete=other, sport="bike", name="Not yours", start_date=timezone.now()
        )
        response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/zones?activity_id={other_activity.id}"
        )
        self.assertEqual(response.status_code, 404)


class RecomputeAthleteTssViewTests(TestCase):
    """The bulk 'Recompute TSS' action - the actual bug this ledger feature fixes: it used
    to silently re-rate every historical activity against the athlete's CURRENT FTP."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="bulk-tss@example.cc", password="x", name="Athlete", ftp=300)

    def test_before_history_only_measurements_can_supply_power(self):
        from uploads.processing import recompute_tss_for_athlete, rerate_first_measurements

        for sport, field in [("bike", "ftp"), ("run", "critical_run_power")]:
            for decay in (False, True):
                with self.subTest(sport=sport, decay=decay):
                    athlete = User.objects.create_user(
                        email=f"history-{sport}-{decay}@example.cc",
                        password="x",
                        name="Athlete",
                        threshold_decay_enabled=decay,
                        **{field: 300},
                    )
                    start = timezone.now() - timedelta(days=5)
                    early = Activity.objects.create(
                        athlete=athlete, sport=sport, name="Early", start_date=start, moving_time=3600
                    )
                    for t in range(60):
                        early.records.create(t=t, ts=start + timedelta(seconds=t), power=200)
                    recompute_tss_for_athlete(athlete)
                    early.refresh_from_db()
                    self.assertEqual((early.tss, early.intensity), (0, None))
                    for offset, kind, watts, expected in [
                        (1, "manual", 250, (0, None)),
                        (2, "measured", 300, (44, 0.667)),
                        (3, "measured", 350, (44, 0.667)),
                    ]:
                        day = start.date() + timedelta(days=offset)
                        source = Activity.objects.create(
                            athlete=athlete, sport=sport, name="Upload", start_date=start + timedelta(days=offset)
                        )
                        ThresholdHistory.objects.create(
                            source_activity=source if kind == "measured" else None,
                            athlete=athlete,
                            field=field,
                            kind=kind,
                            value_numeric=watts,
                            effective_from=day,
                            current_from=day,
                        )
                        setattr(athlete, field, watts)
                        athlete.save(update_fields=[field])
                        if watts == 300:
                            rerate_first_measurements(athlete, {field: None})
                        else:
                            recompute_tss_for_athlete(athlete)
                        early.refresh_from_db()
                        self.assertEqual((early.tss, early.intensity), expected)

    def test_recompute_uses_each_activitys_own_historical_value_not_the_current_profile(self):
        from activities.models import Record

        activity = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Old ride", start_date=timezone.now(), moving_time=3600, tss=0
        )
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=200,  # what FTP actually was when this ride happened
            source_activity=activity,
            effective_from=activity.start_date.date(),
            current_from=activity.start_date.date(),
        )
        for t in range(3600):
            Record.objects.create(activity=activity, t=t, ts=activity.start_date + timedelta(seconds=t), power=200)

        response = _bearer_client(self.athlete).post(f"/v1/athletes/{self.athlete.id}/recompute-tss")
        self.assertEqual(response.status_code, 200)

        activity.refresh_from_db()
        # 200W normalized power at a 200W historical FTP = 100 TSS for a 1-hour ride - NOT the
        # ~44 TSS a re-rate against the athlete's current 300 FTP would have silently produced.
        self.assertEqual(activity.tss, 100)


class BestEffortListViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")

        recent_activity = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Ride", start_date=timezone.now(), moving_time=300, distance_km=10
        )
        BestEffort.objects.create(
            athlete=self.athlete,
            kind="cycling_power",
            window="5min",
            value=300,
            unit="watts",
            date=date.today(),
            activity=recent_activity,
        )

        old_activity = Activity.objects.create(
            athlete=self.athlete,
            sport="bike",
            name="Old Ride",
            start_date=timezone.now() - timedelta(days=400),
            moving_time=300,
            distance_km=10,
        )
        BestEffort.objects.create(
            athlete=self.athlete,
            kind="cycling_power",
            window="20min",
            value=250,
            unit="watts",
            date=date.today() - timedelta(days=400),
            activity=old_activity,
        )

    def test_list_requires_kind(self):
        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/best-efforts")
        self.assertEqual(response.status_code, 400)

    def test_list_all_period_returns_everything(self):
        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/best-efforts?kind=cycling_power")
        body = response.json()
        self.assertEqual(body["kind"], "cycling_power")
        self.assertEqual(body["period"], "all")
        windows = {e["window"] for e in body["data"]}
        self.assertEqual(windows, {"5min", "20min"})
        names = {e["activity_name"] for e in body["data"]}
        self.assertEqual(names, {"Ride", "Old Ride"})

    def test_period_filters_by_date(self):
        response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/best-efforts?kind=cycling_power&period=1y"
        )
        windows = {e["window"] for e in response.json()["data"]}
        self.assertEqual(windows, {"5min"})

    def test_unknown_kind_400(self):
        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/best-efforts?kind=bogus")
        self.assertEqual(response.status_code, 400)

    def test_period_filter_returns_a_recent_non_all_time_record(self):
        # Two old, fast efforts occupy the all-time top-2 for this window; a slower but recent
        # one is 3rd all-time. Trimming with top_n=2 must still retain it (it's a top-2 record
        # within the last 90 days), and the period=3m filter should then return it.
        old1 = Activity.objects.create(
            athlete=self.athlete, sport="run", name="Old fast run 1", start_date=timezone.now() - timedelta(days=1000)
        )
        BestEffort.objects.create(
            athlete=self.athlete,
            kind="running_pace",
            window="10km",
            value=200.0,
            unit="sec_per_km",
            date=date.today() - timedelta(days=1000),
            activity=old1,
        )
        old2 = Activity.objects.create(
            athlete=self.athlete, sport="run", name="Old fast run 2", start_date=timezone.now() - timedelta(days=900)
        )
        BestEffort.objects.create(
            athlete=self.athlete,
            kind="running_pace",
            window="10km",
            value=210.0,
            unit="sec_per_km",
            date=date.today() - timedelta(days=900),
            activity=old2,
        )
        recent_activity = Activity.objects.create(
            athlete=self.athlete, sport="run", name="Recent slower run", start_date=timezone.now() - timedelta(days=10)
        )
        BestEffort.objects.create(
            athlete=self.athlete,
            kind="running_pace",
            window="10km",
            value=280.0,
            unit="sec_per_km",
            date=date.today() - timedelta(days=10),
            activity=recent_activity,
        )

        _trim_kind_window(self.athlete.id, "running_pace", "10km", True, top_n=2)

        response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/best-efforts?kind=running_pace&period=3m"
        )
        activity_ids = {e["activity_id"] for e in response.json()["data"]}
        self.assertEqual(activity_ids, {recent_activity.id})

    def test_period_filter_caps_to_top_n_per_window_across_bands(self):
        # Trim retains up to top_n rows PER PERIOD (see the Java/Python trim tests), so a read
        # spanning multiple periods can see more survivors for one window than top_n unless the
        # read endpoint re-caps. Here a 200-days-ago band (fast, wins the wider 365-day/all-time
        # periods) and a 100-days-ago band (slower, but forms its own top-N within the narrower
        # 112-day period) both survive trim - a period=1y read spans both bands' cutoffs, so
        # without a read-side cap it would return 2*top_n rows for this one window.
        # Issue #597: running_pace reads its own best_effort_top_n_running_pace, not the flat
        # field - set both so this test (deliberately kind="running_pace") still exercises
        # capping rather than running_pace's new unlimited-by-default behavior.
        self.athlete.best_effort_top_n = 3
        self.athlete.best_effort_top_n_running_pace = 3
        self.athlete.save()

        def make(value, days_ago):
            activity = Activity.objects.create(
                athlete=self.athlete,
                sport="run",
                name=f"Run -{days_ago}d",
                start_date=timezone.now() - timedelta(days=days_ago),
            )
            return BestEffort.objects.create(
                athlete=self.athlete,
                kind="running_pace",
                window="10km",
                value=value,
                unit="sec_per_km",
                date=date.today() - timedelta(days=days_ago),
                activity=activity,
            )

        for v in (100.0, 101.0, 102.0, 103.0):
            make(v, days_ago=200)
        for v in (200.0, 201.0, 202.0, 203.0):
            make(v, days_ago=100)

        _trim_kind_window(self.athlete.id, "running_pace", "10km", True, self.athlete.best_effort_top_n_running_pace)

        response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/best-efforts?kind=running_pace&period=1y"
        )
        data = response.json()["data"]
        # API always orders value desc regardless of kind (see LOWER_IS_BETTER_KINDS /
        # frontend's isPR comment) - for pace that's worst-to-best, so the *set* of values is
        # the assertion that matters here, not that they're ascending.
        self.assertEqual([e["value"] for e in data], [102.0, 101.0, 100.0])

    def test_16w_period_queries_native_112_day_window(self):
        # Before native 4w/16w periods existed, the frontend faked "16 weeks" by fetching the
        # wider "1y" bucket (already capped to top_n there) and narrowing client-side to 112
        # days - which could drop entries that are genuinely top-N within 112 days but not
        # within the top-N of the full 365-day bucket. period=16w must query that exact window
        # natively instead.
        self.athlete.best_effort_top_n = 2
        self.athlete.save()

        def make(value, days_ago):
            activity = Activity.objects.create(
                athlete=self.athlete,
                sport="run",
                name=f"Run -{days_ago}d",
                start_date=timezone.now() - timedelta(days=days_ago),
            )
            return BestEffort.objects.create(
                athlete=self.athlete,
                kind="running_pace",
                window="1km",
                value=value,
                unit="sec_per_km",
                date=date.today() - timedelta(days=days_ago),
                activity=activity,
            )

        # Two very fast efforts outside the 112-day window (but inside 365) - these would
        # dominate a naive "top-2 of the last year, then narrow to 112 days" query down to
        # nothing, since neither survives the narrowing.
        make(150.0, days_ago=200)
        make(151.0, days_ago=210)
        # Two slower-but-still-notable efforts inside the last 112 days - what "16 weeks"
        # should actually show.
        recent1 = make(280.0, days_ago=20)
        recent2 = make(285.0, days_ago=50)

        _trim_kind_window(self.athlete.id, "running_pace", "1km", True, self.athlete.best_effort_top_n)

        response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/best-efforts?kind=running_pace&period=16w"
        )
        activity_ids = {e["activity_id"] for e in response.json()["data"]}
        self.assertEqual(activity_ids, {recent1.activity_id, recent2.activity_id})

    def test_outsider_forbidden(self):
        response = _bearer_client(self.outsider).get(f"/v1/athletes/{self.athlete.id}/best-efforts?kind=cycling_power")
        self.assertEqual(response.status_code, 403)

    def test_a_duplicates_best_effort_is_excluded(self):
        # Issue #498: a same-ride-twice duplicate's own best-effort row must never be listed.
        primary = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Primary Ride", start_date=timezone.now(), moving_time=300
        )
        duplicate = Activity.objects.create(
            athlete=self.athlete,
            sport="bike",
            name="Duplicate Ride",
            start_date=timezone.now(),
            moving_time=300,
            primary_activity=primary,
        )
        BestEffort.objects.create(
            athlete=self.athlete,
            kind="cycling_power",
            window="1min",
            value=999,
            unit="watts",
            date=date.today(),
            activity=duplicate,
        )

        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/best-efforts?kind=cycling_power")
        windows = {e["window"] for e in response.json()["data"]}
        self.assertNotIn("1min", windows)

    # Issue #582: explicit date-range queries (start_date/end_date). A different kind
    # (running_pace) keeps these independent of setUp's cycling_power fixtures.

    def _make_range_fixture(self, days_ago: int):
        activity = Activity.objects.create(
            athlete=self.athlete,
            sport="run",
            name=f"Range run -{days_ago}d",
            start_date=timezone.now() - timedelta(days=days_ago),
        )
        return BestEffort.objects.create(
            athlete=self.athlete,
            kind="running_pace",
            window="5km",
            value=300.0 + days_ago,
            unit="sec_per_km",
            date=date.today() - timedelta(days=days_ago),
            activity=activity,
        )

    def test_date_range_filters_inclusively_on_both_bounds(self):
        today = date.today()
        inside_start = self._make_range_fixture(10)  # exactly on the start boundary
        inside_end = self._make_range_fixture(1)  # exactly on the end boundary
        self._make_range_fixture(11)  # one day before the start - excluded
        self._make_range_fixture(0)  # today, one day after the end - excluded

        response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/best-efforts"
            f"?kind=running_pace&start_date={today - timedelta(days=10)}&end_date={today - timedelta(days=1)}"
        )
        self.assertEqual(response.status_code, 200)
        activity_ids = {e["activity_id"] for e in response.json()["data"]}
        self.assertEqual(activity_ids, {inside_start.activity.id, inside_end.activity.id})

    def test_date_range_response_echoes_dates_and_null_period(self):
        today = date.today()
        response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/best-efforts"
            f"?kind=cycling_power&start_date={today - timedelta(days=30)}&end_date={today}"
        )
        body = response.json()
        self.assertIsNone(body["period"])
        self.assertEqual(body["start_date"], (today - timedelta(days=30)).isoformat())
        self.assertEqual(body["end_date"], today.isoformat())

    def test_period_response_includes_null_dates(self):
        response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/best-efforts?kind=cycling_power&period=1y"
        )
        body = response.json()
        self.assertEqual(body["period"], "1y")
        self.assertIsNone(body["start_date"])
        self.assertIsNone(body["end_date"])

    def test_one_sided_range_400(self):
        today = date.today()
        for qs in (f"start_date={today}", f"end_date={today}"):
            response = _bearer_client(self.athlete).get(
                f"/v1/athletes/{self.athlete.id}/best-efforts?kind=cycling_power&{qs}"
            )
            self.assertEqual(response.status_code, 400)

    def test_period_combined_with_range_400(self):
        today = date.today()
        for period in ("all", "1y"):  # the explicit default value is rejected too
            response = _bearer_client(self.athlete).get(
                f"/v1/athletes/{self.athlete.id}/best-efforts"
                f"?kind=cycling_power&period={period}&start_date={today - timedelta(days=30)}&end_date={today}"
            )
            self.assertEqual(response.status_code, 400)

    def test_malformed_range_date_400(self):
        # "20260803" (ISO 8601 basic form) and "+2026-08-03" (signed year) are rejected as
        # well - the contract is unsigned dashed YYYY-MM-DD only, matching Java's shape check.
        for bad in ("2026-13-45", "not-a-date", "20260803", "+2026-08-03"):
            response = _bearer_client(self.athlete).get(
                f"/v1/athletes/{self.athlete.id}/best-efforts?kind=cycling_power&start_date={bad}&end_date=2026-08-31"
            )
            self.assertEqual(response.status_code, 400)

    def test_unknown_period_with_range_400s_on_the_enum_error(self):
        # Doubly-invalid input: the period enum error must win on both backends (pins the
        # validation order, not just the single-error messages).
        today = date.today()
        response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/best-efforts"
            f"?kind=cycling_power&period=banana&start_date={today - timedelta(days=30)}&end_date={today}"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Must be one of 4w, 3m, 16w, 1y, all.", response.json()["error"]["message"])

    def test_start_after_end_400(self):
        today = date.today()
        response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/best-efforts"
            f"?kind=cycling_power&start_date={today}&end_date={today - timedelta(days=30)}"
        )
        self.assertEqual(response.status_code, 400)


class ActivityBestEffortRanksViewTests(TestCase):
    """Backs the Dashboard "Top efforts this week" card - see ActivityBestEffortRanksView's
    docstring for why this takes explicit activity ids rather than a "days back" cutoff."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="recent-top@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="recent-top-outsider@example.cc", password="x", name="Outsider")

    def _make_effort(self, kind, window, value, unit, days_ago, sport="run"):
        activity = Activity.objects.create(
            athlete=self.athlete,
            sport=sport,
            name=f"Activity -{days_ago}d",
            start_date=timezone.now() - timedelta(days=days_ago),
        )
        return BestEffort.objects.create(
            athlete=self.athlete,
            kind=kind,
            window=window,
            value=value,
            unit=unit,
            date=date.today() - timedelta(days=days_ago),
            activity=activity,
        )

    def _get(self, athlete, *activity_ids):
        return _bearer_client(athlete).get(
            f"/v1/athletes/{athlete.id}/best-efforts/ranks?activity_ids={','.join(activity_ids)}"
        )

    def test_outsider_forbidden(self):
        response = _bearer_client(self.outsider).get(f"/v1/athletes/{self.athlete.id}/best-efforts/ranks")
        self.assertEqual(response.status_code, 403)

    def test_no_activity_ids_returns_no_data(self):
        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/best-efforts/ranks")
        self.assertEqual(response.json()["data"], [])

    def test_a_requested_activity_ranking_top_3_is_returned_with_its_ranks_per_period(self):
        recent = self._make_effort("running_power", "5min", 342, "w", days_ago=2)

        response = self._get(self.athlete, recent.activity_id)
        data = response.json()["data"]

        self.assertEqual(len(data), 1)
        entry = data[0]
        self.assertEqual(entry["activity_id"], recent.activity_id)
        self.assertEqual(entry["sport"], "run")
        self.assertEqual(entry["kind"], "running_power")
        self.assertEqual(entry["window"], "5min")
        self.assertEqual(entry["value"], 342)
        self.assertEqual(entry["unit"], "w")
        # The sole effort for this window - rank 1 in every period it's old enough to belong to.
        self.assertEqual(entry["ranks"], {"16w": 1, "1y": 1, "all": 1})

    def test_an_entry_with_no_top_3_rank_in_any_period_is_not_returned(self):
        # Four efforts in the same window, all requested - the 4th-best never ranks <= 3
        # anywhere, even though its id was explicitly included in the request.
        efforts = [
            self._make_effort("cycling_power", "5min", v, "w", days_ago=1, sport="bike") for v in (400, 390, 380, 370)
        ]

        response = self._get(self.athlete, *(e.activity_id for e in efforts))
        data = response.json()["data"]

        self.assertEqual(len(data), 3)
        self.assertEqual({e["value"] for e in data}, {400, 390, 380})

    def test_a_duplicates_best_effort_does_not_count_against_the_ranking(self):
        # Issue #498: a duplicate-marked activity's best effort must not occupy a ranked slot -
        # otherwise its artificially-fast value (same ride as its primary) could push a
        # genuinely different activity's effort out of the top 3.
        primary = self._make_effort("cycling_power", "5min", 300, "w", days_ago=1, sport="bike")
        duplicate_activity = Activity.objects.create(
            athlete=self.athlete,
            sport="bike",
            name="Duplicate",
            start_date=timezone.now() - timedelta(days=1),
            primary_activity=primary.activity,
        )
        BestEffort.objects.create(
            athlete=self.athlete,
            kind="cycling_power",
            window="5min",
            value=1000,
            unit="w",
            date=date.today() - timedelta(days=1),
            activity=duplicate_activity,
        )
        efforts = [
            self._make_effort("cycling_power", "5min", v, "w", days_ago=1, sport="bike") for v in (400, 390, 380)
        ]

        response = self._get(self.athlete, *(e.activity_id for e in efforts))
        data = response.json()["data"]

        self.assertEqual({e["value"] for e in data}, {400, 390, 380})
        self.assertEqual({e["ranks"]["all"] for e in data}, {1, 2, 3})

    def test_an_activity_not_included_in_the_request_is_never_returned_even_if_it_would_rank_1(self):
        self._make_effort("running_power", "5min", 999, "w", days_ago=1)

        response = self._get(self.athlete)  # no activity_ids at all

        self.assertEqual(response.json()["data"], [])

    def test_an_old_activity_is_returned_if_its_id_is_explicitly_requested(self):
        # The view has no date logic of its own at all - "recent" is entirely the caller's
        # judgement, made by which ids it asks about, not something this endpoint re-derives.
        old = self._make_effort("running_power", "5min", 999, "w", days_ago=400)

        response = self._get(self.athlete, old.activity_id)

        self.assertEqual(len(response.json()["data"]), 1)

    def test_pace_ranks_the_lowest_value_as_rank_1(self):
        slow = self._make_effort("running_pace", "10km", 300.0, "sec_per_km", days_ago=1)
        mid = self._make_effort("running_pace", "10km", 250.0, "sec_per_km", days_ago=1)
        fast = self._make_effort("running_pace", "10km", 200.0, "sec_per_km", days_ago=1)

        response = self._get(self.athlete, slow.activity_id, mid.activity_id, fast.activity_id)
        by_activity = {e["activity_id"]: e["ranks"]["all"] for e in response.json()["data"]}

        self.assertEqual(by_activity[fast.activity_id], 1)
        self.assertEqual(by_activity[mid.activity_id], 2)
        self.assertEqual(by_activity[slow.activity_id], 3)

    def test_a_period_the_activity_does_not_reach_top_n_in_is_null_not_zero(self):
        self.athlete.best_effort_top_n = 1
        self.athlete.save()
        # An old, faster effort occupies the sole all-time/1y top-1 slot for this window - not
        # itself requested, but still counted when ranking the one that is. A newer, slower one
        # can still rank #1 within the narrower 16w period (nothing else competes there), but
        # must show null for 1y/all, not a real numeric rank.
        self._make_effort("cycling_power", "20min", 400, "w", days_ago=300)
        recent = self._make_effort("cycling_power", "20min", 350, "w", days_ago=1)

        response = self._get(self.athlete, recent.activity_id)
        data = response.json()["data"]

        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["activity_id"], recent.activity_id)
        self.assertEqual(data[0]["ranks"], {"16w": 1, "1y": None, "all": None})


class FitnessListViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")
        self.day1 = date(2026, 1, 1)
        self.day2 = date(2026, 1, 2)
        Activity.objects.create(
            athlete=self.athlete,
            sport="bike",
            name="Day 1",
            start_date=datetime(2026, 1, 1, 10, 0, tzinfo=UTC),
            moving_time=3600,
            distance_km=30,
            tss=100,
        )
        Activity.objects.create(
            athlete=self.athlete,
            sport="bike",
            name="Day 2",
            start_date=datetime(2026, 1, 2, 10, 0, tzinfo=UTC),
            moving_time=1800,
            distance_km=15,
            tss=50,
        )

    def test_no_activities_returns_zero_series(self):
        empty_athlete = User.objects.create_user(email="empty@example.cc", password="x", name="Empty")
        response = _bearer_client(empty_athlete).get(
            f"/v1/athletes/{empty_athlete.id}/fitness?from=2026-01-01&to=2026-01-01"
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(data, [{"date": "2026-01-01", "ctl": 0.0, "atl": 0.0, "tsb": 0.0}])

    def test_computes_ctl_atl_tsb_from_daily_tss(self):
        response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/fitness?from=2026-01-01&to=2026-01-02"
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(len(data), 2)
        self.assertEqual(data[0], {"date": "2026-01-01", "ctl": 2.4, "atl": 14.3, "tsb": -11.9})
        self.assertEqual(data[1], {"date": "2026-01-02", "ctl": 3.5, "atl": 19.4, "tsb": -15.9})

    def test_narrows_to_from_to_window(self):
        response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/fitness?from=2026-01-02&to=2026-01-02"
        )
        data = response.json()["data"]
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["date"], "2026-01-02")

    def test_invalid_date_returns_400(self):
        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/fitness?from=not-a-date")
        self.assertEqual(response.status_code, 400)

    def test_from_after_to_returns_400(self):
        response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/fitness?from=2026-01-02&to=2026-01-01"
        )
        self.assertEqual(response.status_code, 400)

    def test_outsider_forbidden(self):
        response = _bearer_client(self.outsider).get(f"/v1/athletes/{self.athlete.id}/fitness")
        self.assertEqual(response.status_code, 403)


class ThresholdHistoryAlgorithmTests(TestCase):
    """current_window_value/replay_full_history (threshold_history.py) - the pure rolling-window
    algorithm, tested independently of any endpoint. Default threshold_window_days=112,
    threshold_sanity_pct=30 unless a test overrides them."""

    def setUp(self):
        self.athlete = User.objects.create_user(
            email="threshold-history@example.cc", password="x", name="Athlete", ftp=200
        )

    def _make_power_activity(
        self, sport, start_date, power, duration_seconds=1200, name="Ride", power_source="", bike_power_source=""
    ):
        activity = Activity.objects.create(
            athlete=self.athlete,
            sport=sport,
            name=name,
            start_date=start_date,
            moving_time=duration_seconds,
            power_source=power_source,
            bike_power_source=bike_power_source,
        )
        for t in range(duration_seconds):
            Record.objects.create(activity=activity, t=t, ts=start_date + timedelta(seconds=t), power=power)
        return activity

    def _make_pace_activity(self, start_date, pace_seconds_per_km, duration_seconds=3600, name="Run"):
        activity = Activity.objects.create(
            athlete=self.athlete, sport="run", name=name, start_date=start_date, moving_time=duration_seconds
        )
        for t in range(duration_seconds + 1):
            Record.objects.create(
                activity=activity, t=t, ts=start_date + timedelta(seconds=t), distance_km=t / pace_seconds_per_km
            )
        return activity

    # --- current_window_value ---

    def test_picks_best_qualifying_activity_within_window(self):
        # Both within the default 30% sanity band around the athlete's ftp=200 (140-260) - this
        # test is about picking the best *qualifying* candidate, not sanity filtering.
        self._make_power_activity("bike", datetime(2026, 5, 1, 7, 0, tzinfo=UTC), power=230)
        strong = self._make_power_activity("bike", datetime(2026, 5, 15, 7, 0, tzinfo=UTC), power=250)

        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 6, 1))

        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.activity_id, strong.id)
        self.assertEqual(candidate.implied_value, round(0.95 * 250))

    def test_ignores_activities_outside_window(self):
        self._make_power_activity("bike", datetime(2025, 1, 1, 7, 0, tzinfo=UTC), power=400)
        recent = self._make_power_activity("bike", datetime(2026, 5, 15, 7, 0, tzinfo=UTC), power=250)

        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 6, 1))

        self.assertEqual(candidate.activity_id, recent.id)

    def test_ignores_wrong_sport(self):
        self._make_power_activity("run", datetime(2026, 5, 15, 7, 0, tzinfo=UTC), power=500)  # not a bike ride

        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 6, 1))

        self.assertIsNone(candidate)

    def test_excludes_a_duplicate_marked_activity(self):
        # Issue #498: a same-ride-twice duplicate shouldn't get a second shot at becoming a
        # threshold candidate the primary already represents - the stronger (250W) effort here
        # is marked as a duplicate, so the weaker (230W) one should win instead.
        primary = self._make_power_activity("bike", datetime(2026, 5, 1, 7, 0, tzinfo=UTC), power=230)
        duplicate = self._make_power_activity("bike", datetime(2026, 5, 15, 7, 0, tzinfo=UTC), power=250)
        duplicate.primary_activity = primary
        duplicate.save(update_fields=["primary_activity"])

        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 6, 1))

        self.assertEqual(candidate.activity_id, primary.id)
        self.assertEqual(candidate.implied_value, round(0.95 * 230))

    def test_short_activity_does_not_qualify(self):
        # 10 minutes - shorter than the 20-minute FTP test window.
        self._make_power_activity("bike", datetime(2026, 5, 15, 7, 0, tzinfo=UTC), power=400, duration_seconds=600)

        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 6, 1))

        self.assertIsNone(candidate)

    def test_excludes_outlier_via_sanity_check(self):
        # Athlete's current FTP is 200 - a 20-minute effort implying ~401 (100%+ higher, well
        # past the default 30% sanity band) is treated as implausible (e.g. corrupt power data).
        self._make_power_activity("bike", datetime(2026, 5, 15, 7, 0, tzinfo=UTC), power=422)

        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 6, 1))

        self.assertIsNone(candidate)

    def test_first_ever_value_has_no_sanity_check(self):
        athlete = User.objects.create_user(email="threshold-history-fresh@example.cc", password="x", name="Fresh")
        start_date = datetime(2026, 5, 15, 7, 0, tzinfo=UTC)
        activity = Activity.objects.create(
            athlete=athlete, sport="bike", name="Ride", start_date=start_date, moving_time=1200
        )
        for t in range(1200):
            Record.objects.create(activity=activity, t=t, ts=start_date + timedelta(seconds=t), power=500)

        candidate = current_window_value(athlete, "ftp", as_of=date(2026, 6, 1))

        self.assertIsNotNone(candidate)  # no reference yet - nothing to sanity-check against
        self.assertEqual(candidate.implied_value, round(0.95 * 500))

    def test_sixty_min_direct_uses_raw_sixty_minute_power_not_the_twenty_minute_multiplier(self):
        self.athlete.ftp_calculation_method = "sixty_min_direct"
        self.athlete.save(update_fields=["ftp_calculation_method"])
        self._make_power_activity("bike", datetime(2026, 5, 15, 7, 0, tzinfo=UTC), power=240, duration_seconds=3600)

        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 6, 1))

        # The raw 60-min average (240), not 0.95 * 240 (228) - the twenty_min_test default's math.
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.implied_value, 240)

    def test_sixty_min_direct_does_not_qualify_from_a_20_minute_effort(self):
        self.athlete.ftp_calculation_method = "sixty_min_direct"
        self.athlete.save(update_fields=["ftp_calculation_method"])
        # Long enough for twenty_min_test, too short for a real 60-minute window.
        self._make_power_activity("bike", datetime(2026, 5, 15, 7, 0, tzinfo=UTC), power=240, duration_seconds=1200)

        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 6, 1))

        self.assertIsNone(candidate)

    def test_pace_lower_is_better(self):
        self.athlete.threshold_pace = "5:00"
        self.athlete.save(update_fields=["threshold_pace"])
        self._make_pace_activity(datetime(2026, 5, 1, 7, 0, tzinfo=UTC), pace_seconds_per_km=280)  # 4:40/km
        faster = self._make_pace_activity(datetime(2026, 5, 15, 7, 0, tzinfo=UTC), pace_seconds_per_km=270)  # 4:30/km

        candidate = current_window_value(self.athlete, "threshold_pace", as_of=date(2026, 6, 1))

        self.assertEqual(candidate.activity_id, faster.id)
        self.assertAlmostEqual(candidate.implied_value, 270, delta=1)

    # --- current_window_value: manual anchor (issue #484) ---

    def test_manual_value_is_not_replaced_by_a_later_lower_activity(self):
        # record_manual_value's real caller (AthleteUpdateSerializer.save()) already keeps
        # athlete.ftp in sync with the manual row it creates - mirrored here so the sanity band
        # below checks against the manual value, not the stale setUp default.
        self.athlete.ftp = 255
        self.athlete.save(update_fields=["ftp"])
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=255,
            source_activity=None,
            effective_from=date(2026, 1, 1),
            current_from=date(2026, 1, 1),
            kind="manual",
        )
        # Implies ~220W - within the 30% sanity band around 255, but lower than it.
        self._make_power_activity("bike", datetime(2026, 2, 1, 7, 0, tzinfo=UTC), power=232)

        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 3, 1))

        self.assertIsNotNone(candidate)
        self.assertIsNone(candidate.activity_id)
        self.assertEqual(candidate.implied_value, 255)

    def test_manual_value_is_replaced_by_a_later_better_activity(self):
        self.athlete.ftp = 255
        self.athlete.save(update_fields=["ftp"])
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=255,
            source_activity=None,
            effective_from=date(2026, 1, 1),
            current_from=date(2026, 1, 1),
            kind="manual",
        )
        better = self._make_power_activity("bike", datetime(2026, 2, 1, 7, 0, tzinfo=UTC), power=300)

        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 3, 1))

        self.assertEqual(candidate.activity_id, better.id)
        self.assertEqual(candidate.implied_value, round(0.95 * 300))

    def test_manual_value_ages_out_of_window_like_any_other_entry(self):
        self.athlete.threshold_window_days = 30
        self.athlete.ftp = 255
        self.athlete.save(update_fields=["threshold_window_days", "ftp"])
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=255,
            source_activity=None,
            effective_from=date(2026, 1, 1),
            current_from=date(2026, 1, 1),
            kind="manual",
        )
        lower = self._make_power_activity("bike", datetime(2026, 2, 15, 7, 0, tzinfo=UTC), power=232)

        # More than 30 days after the manual entry - it's left the window, same as a measured one.
        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 3, 1))

        self.assertEqual(candidate.activity_id, lower.id)

    def test_a_measured_anchor_is_unaffected_by_the_manual_anchor_fix(self):
        # The anchor's own source activity is already in the activities scan and wins there on
        # its own - the manual-anchor candidate must not double-count or otherwise interfere.
        strong = self._make_power_activity("bike", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=270)
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=round(0.95 * 270),
            source_activity=strong,
            effective_from=date(2026, 1, 1),
            current_from=date(2026, 1, 1),
            kind="measured",
        )
        self._make_power_activity("bike", datetime(2026, 2, 1, 7, 0, tzinfo=UTC), power=232)

        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 3, 1))

        self.assertEqual(candidate.activity_id, strong.id)

    # --- replay_full_history ---

    def test_replay_builds_ledger_of_changes_over_time(self):
        first = self._make_power_activity("bike", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=210)
        second = self._make_power_activity("bike", datetime(2026, 2, 1, 7, 0, tzinfo=UTC), power=230)

        entries = replay_full_history(self.athlete, "ftp")

        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].activity_id, first.id)
        self.assertEqual(entries[0].value, round(0.95 * 210))
        self.assertEqual(entries[1].activity_id, second.id)
        self.assertEqual(entries[1].value, round(0.95 * 230))

    def test_replay_drops_value_when_source_ages_out(self):
        strong = self._make_power_activity("bike", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=250)
        # >112 days later - the earlier ride has aged out of the window by the time this weaker
        # (but still plausible - within the sanity band) one is processed, so it becomes the new,
        # lower current value.
        weak = self._make_power_activity("bike", datetime(2026, 8, 1, 7, 0, tzinfo=UTC), power=220)

        entries = replay_full_history(self.athlete, "ftp")

        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].activity_id, strong.id)
        self.assertEqual(entries[1].activity_id, weak.id)
        self.assertLess(entries[1].value, entries[0].value)
        # weak wins on its own processing pass here - current_from and effective_from coincide.
        self.assertEqual(entries[1].effective_from, entries[1].current_from)

    def test_replay_current_from_lags_effective_from_when_a_worse_row_only_wins_later(self):
        # The exact real-world scenario this field exists for: a worse-but-still-qualifying ride
        # sits dormant in the window behind a better one, then only becomes current once a THIRD,
        # unrelated, later activity's own processing pass notices the better one has aged out -
        # current_from must be stamped with that third activity's date, not the winner's own.
        better = self._make_power_activity("bike", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=250)
        worse = self._make_power_activity("bike", datetime(2026, 1, 9, 7, 0, tzinfo=UTC), power=220)
        # >112 days after `better` (2026-01-01), but still within 112 days of `worse` (2026-01-09)
        # - and too short (600s < the 1200s FTP test window) to contribute its own candidacy, so
        # it's purely the trigger, not itself a candidate.
        trigger = self._make_power_activity(
            "bike", datetime(2026, 4, 25, 7, 0, tzinfo=UTC), power=999, duration_seconds=600, name="Short spin"
        )

        entries = replay_full_history(self.athlete, "ftp")

        self.assertEqual([e.activity_id for e in entries], [better.id, worse.id])
        self.assertEqual(entries[1].effective_from, worse.start_date.date())
        self.assertEqual(entries[1].current_from, trigger.start_date.date())
        self.assertNotEqual(entries[1].effective_from, entries[1].current_from)

    def test_replay_excludes_outlier_from_ledger(self):
        self._make_power_activity("bike", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=210)
        self._make_power_activity("bike", datetime(2026, 1, 15, 7, 0, tzinfo=UTC), power=500)  # implausible spike

        entries = replay_full_history(self.athlete, "ftp")

        self.assertEqual(len(entries), 1)  # the spike never enters the ledger

    def test_replay_gradual_improvement_not_blocked_by_cumulative_sanity_check(self):
        # Each step is a plausible jump from the *previous* step, but the total change across all
        # steps (200 -> 285, +42.5%) would fail a naive "vs. the original value" sanity check -
        # checking each candidate against the running reference (not the very first value) must
        # not block genuine, gradual improvement like this.
        start_date = datetime(2026, 1, 1, 7, 0, tzinfo=UTC)
        powers = [210, 240, 270, 300]
        for i, power in enumerate(powers):
            self._make_power_activity("bike", start_date + timedelta(days=30 * i), power=power)

        entries = replay_full_history(self.athlete, "ftp")

        self.assertEqual(len(entries), len(powers))
        self.assertEqual(entries[-1].value, round(0.95 * powers[-1]))

    def test_current_window_value_ignores_a_stored_zero_pace_anchor(self):
        # Issue #626 on the read side. A stored threshold_pace of "0:00" is as meaningless as a 0 W
        # power and, pace being lower-is-better, actively harmful: the manual anchor added for
        # issue #484 is allowed to *suppress* later activities, so an anchor of 0 pins the
        # athlete's pace at nothing for as long as it stays in the window. This is the one way a
        # non-positive value can still reach a comparison now that the compute side is guarded -
        # threshold_pace is a CharField, so unlike the two power fields a 0 is storable.
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="threshold_pace",
            value_pace="0:00",
            effective_from=date(2026, 3, 1),
            current_from=date(2026, 3, 1),
            kind="manual",
        )
        real = self._make_pace_activity(datetime(2026, 6, 10, 7, 0, tzinfo=UTC), 300)  # 5:00/km

        candidate = current_window_value(self.athlete, "threshold_pace", as_of=date(2026, 6, 15))

        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.activity_id, real.id)

    def test_replay_never_lets_a_stored_zero_pace_pin_the_current_pace(self):
        # Same, through the rebuild path: the manual row is merged into the replay window at its
        # own date, and the 5:00 effort arrives while that window is still open, so without the
        # read-side guard the replay records nothing at all rather than the real pace.
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="threshold_pace",
            value_pace="0:00",
            effective_from=date(2026, 3, 1),
            current_from=date(2026, 3, 1),
            kind="manual",
        )
        real = self._make_pace_activity(datetime(2026, 6, 10, 7, 0, tzinfo=UTC), 300)

        entries = replay_full_history(self.athlete, "threshold_pace")

        self.assertEqual([e.activity_id for e in entries], [real.id])
        self.assertEqual(entries[0].value, 300)

    def test_replay_from_ignores_a_stored_zero_pace_anchor(self):
        # And through the tail rebuild, which is the path that reads the ledger back as seeding
        # state - it merges the same row in its pre-scan seed and again in the tail loop.
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="threshold_pace",
            value_pace="0:00",
            effective_from=date(2026, 3, 1),
            current_from=date(2026, 3, 1),
            kind="manual",
        )
        real = self._make_pace_activity(datetime(2026, 6, 10, 7, 0, tzinfo=UTC), 300)

        entries = replay_from(self.athlete, "threshold_pace", date(2026, 6, 1))

        self.assertEqual([e.activity_id for e in entries], [real.id])

    def test_replay_never_leads_with_a_zero_watt_run(self):
        # Issue #626, same two all-zero activities through the rebuild path rather than the live
        # window - this is how the staging row actually got written (a full history rebuild on
        # 2026-08-28). Before the guard the 0W run took the ledger first and then, being 0,
        # disabled the sanity band for the genuine effort behind it as well, since a reference of
        # 0 is treated as "no reference".
        self._make_power_activity("run", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=0, duration_seconds=3600)
        real = self._make_power_activity(
            "run", datetime(2026, 1, 20, 7, 0, tzinfo=UTC), power=250, duration_seconds=3600
        )

        entries = replay_full_history(self.athlete, "critical_run_power")

        self.assertEqual([e.activity_id for e in entries], [real.id])
        self.assertEqual(entries[0].value, 250)

    def test_replay_never_leads_with_a_zero_watt_ride(self):
        self.athlete.ftp = None  # so the sanity band isn't what rejects the 0 (see the #626 tests above)
        self.athlete.save(update_fields=["ftp"])
        self._make_power_activity("bike", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=0)
        real = self._make_power_activity("bike", datetime(2026, 1, 20, 7, 0, tzinfo=UTC), power=250)

        entries = replay_full_history(self.athlete, "ftp")

        self.assertEqual([e.activity_id for e in entries], [real.id])
        self.assertEqual(entries[0].value, round(0.95 * 250))

    def test_measured_promotion_screens_first_effort_in_either_order(self):
        day = datetime(2026, 1, 1, 7, tzinfo=UTC)
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            kind="manual",
            value_numeric=311,
            effective_from=day.date(),
            current_from=day.date(),
        )
        older = self._make_power_activity("bike", day + timedelta(days=61), 229)  # 218 W
        start = day + timedelta(days=119)
        probe = self._make_power_activity("bike", start, 303)  # 288 W
        short = self._make_power_activity("bike", start - timedelta(seconds=1), 100, 60)
        for offset in (-1, 1):
            with self.subTest(offset=offset):
                Activity.objects.filter(pk=short.pk).update(start_date=start + timedelta(seconds=offset))
                full = replay_full_history(self.athlete, "ftp")
                self.assertEqual(
                    [(e.activity_id, e.value, e.effective_from, e.current_from) for e in full],
                    [(older.id, 218, older.start_date.date(), start.date())],
                )
                self.assertEqual(replay_from(self.athlete, "ftp", start.date()), full)

        # A correction on the promotion date governs the probe without erasing the promotion.
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            kind="manual",
            value_numeric=260,
            is_correction_only=True,
            effective_from=start.date(),
            current_from=start.date(),
        )
        corrected = replay_full_history(self.athlete, "ftp")
        self.assertEqual([e.activity_id for e in corrected], [older.id, probe.id])
        self.assertEqual(replay_from(self.athlete, "ftp", start.date()), corrected)

    def test_manual_winner_replaces_expired_promoted_ride_as_sanity_reference(self):
        start = datetime(2026, 1, 1, 7, tzinfo=UTC)
        first = self._make_power_activity("bike", start, 337)  # 320 W
        second = self._make_power_activity("bike", start + timedelta(days=10), 316)  # 300 W
        edit = start.date() + timedelta(days=50)
        ThresholdHistory.objects.create(
            athlete=self.athlete, field="ftp", kind="manual", value_numeric=240, effective_from=edit, current_from=edit
        )
        # The short rides reveal the 300 W ride, then the older 240 W manual edit.
        for day in (113, 123):
            self._make_power_activity("bike", start + timedelta(days=day), 100, duration_seconds=60)
        # 386 W passes against 300 W but must fail against 240 W.
        self._make_power_activity("bike", start + timedelta(days=124), 406)

        full = replay_full_history(self.athlete, "ftp")
        promoted = start.date() + timedelta(days=113)
        self.assertEqual(
            [(e.activity_id, e.current_from) for e in full], [(first.id, start.date()), (second.id, promoted)]
        )
        self.assertEqual(replay_from(self.athlete, "ftp", promoted), full[1:])

    def test_manual_winner_screens_first_effort_regardless_of_short_ride_order(self):
        day = date(2026, 1, 1)
        ThresholdHistory.objects.create(
            athlete=self.athlete, field="ftp", kind="manual", value_numeric=200, effective_from=day, current_from=day
        )
        start = datetime(2026, 1, 3, 7, tzinfo=UTC)
        spike = self._make_power_activity("bike", start, 500)
        short = self._make_power_activity("bike", start - timedelta(seconds=1), 200, 60)
        for offset in (-1, 1):
            with self.subTest(offset=offset):
                Activity.objects.filter(pk=short.pk).update(start_date=start + timedelta(seconds=offset))
                self.assertEqual(replay_full_history(self.athlete, "ftp"), [])
                self.assertEqual(replay_from(self.athlete, "ftp", start.date()), [])

        # A newer correction still governs even if a short ride reveals the manual winner first.
        correction = date(2026, 1, 2)
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            kind="manual",
            value_numeric=400,
            effective_from=correction,
            current_from=correction,
            is_correction_only=True,
        )
        Activity.objects.filter(pk=short.pk).update(start_date=start - timedelta(seconds=1))
        self.assertEqual([e.activity_id for e in replay_full_history(self.athlete, "ftp")], [spike.id])

    # --- replay_full_history: correction-only row as sanity reference (issue #494) ---

    def test_replay_accepts_a_later_activity_using_a_correction_only_row_as_sanity_reference(self):
        # The #494 motivating case: a sensor-spike reading (400W -> 380 FTP) becomes the window's
        # own reference, then a backdated correction-only row fixes the real value down to 220 -
        # a later, genuinely plausible ride (implies 230) would fail the sanity band against the
        # spike (39.5% off) but passes against the correction (4.5% off), and must now qualify.
        spike = self._make_power_activity("bike", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=400)
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=220,
            source_activity=None,
            effective_from=date(2026, 1, 5),
            current_from=date(2026, 1, 5),
            kind="manual",
            is_correction_only=True,
        )
        probe = self._make_power_activity("bike", datetime(2026, 1, 10, 7, 0, tzinfo=UTC), power=242)  # implies 230
        # >112 days after the spike (so it ages out of the window) but still within 112 days of
        # probe - too short to be a candidate itself, purely the trigger that reveals the window.
        trigger_date = datetime(2026, 1, 1, 7, 0, tzinfo=UTC) + timedelta(days=113)
        self._make_power_activity("bike", trigger_date, power=999, duration_seconds=600)

        entries = replay_full_history(self.athlete, "ftp")

        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].activity_id, spike.id)
        self.assertEqual(entries[1].activity_id, probe.id)
        self.assertEqual(entries[1].value, 230)
        self.assertEqual(entries[1].effective_from, probe.start_date.date())
        self.assertEqual(entries[1].current_from, trigger_date.date())

    def test_replay_rejects_a_later_activity_using_a_correction_only_row_as_sanity_reference(self):
        # The mirror case: a ride plausible against the stale spike (380) but implausible against
        # the correction (220) must now be rejected, even though it would have qualified before
        # the correction-only row existed - and the window-max/#484 guarantee is untouched: the
        # correction itself never enters entries_out or the window.
        spike = self._make_power_activity("bike", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=400)
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=220,
            source_activity=None,
            effective_from=date(2026, 1, 5),
            current_from=date(2026, 1, 5),
            kind="manual",
            is_correction_only=True,
        )
        rejected = self._make_power_activity("bike", datetime(2026, 1, 10, 7, 0, tzinfo=UTC), power=368)  # implies 350
        trigger_date = datetime(2026, 1, 1, 7, 0, tzinfo=UTC) + timedelta(days=113)
        self._make_power_activity("bike", trigger_date, power=999, duration_seconds=600)

        entries = replay_full_history(self.athlete, "ftp")

        self.assertEqual(len(entries), 1)  # only the spike - rejected never enters the ledger
        self.assertEqual(entries[0].activity_id, spike.id)
        self.assertNotIn(rejected.id, [e.activity_id for e in entries])

    def test_replay_keeps_the_correction_only_sanity_reference_after_the_window_empties(self):
        # Risk 1: the window emptying (current_value -> None) must not reset the sanity
        # reference to None too, or _within_sanity_band's "no reference yet" passthrough would
        # silently accept anything until the next window-max arrives.
        self.athlete.threshold_window_days = 10
        self.athlete.save(update_fields=["threshold_window_days"])
        first = self._make_power_activity("bike", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=242)  # implies 230
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=220,
            source_activity=None,
            effective_from=date(2026, 1, 3),
            current_from=date(2026, 1, 3),
            kind="manual",
            is_correction_only=True,
        )
        # >10 days after `first` - the window empties here (no qualifying candidate survives).
        self._make_power_activity("bike", datetime(2026, 1, 15, 7, 0, tzinfo=UTC), power=999, duration_seconds=600)
        # If the reference had reset to None, this (implies 600 - wildly implausible against the
        # 220 correction) would wrongly qualify and become the new current value.
        rejected = self._make_power_activity("bike", datetime(2026, 1, 16, 7, 0, tzinfo=UTC), power=632)

        entries = replay_full_history(self.athlete, "ftp")

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].activity_id, first.id)
        self.assertNotIn(rejected.id, [e.activity_id for e in entries])

    # --- replay_from (issue #545) ---

    def _persist_measured_row(self, source, power, effective_from, current_from):
        return ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=round(0.95 * power),  # same implied-FTP math as the replay
            source_activity=source,
            effective_from=effective_from,
            current_from=current_from,
            kind="measured",
            is_replay_anchor=effective_from == current_from,
        )

    @staticmethod
    def _tail_from(entries, from_date):
        return [e for e in entries if e.current_from >= from_date]

    def test_replay_from_checks_pre_scan_candidates_against_the_seeded_reference_not_just_the_anchor(self):
        # The seed-boundary case an anchor-only seed gets wrong: Y (300W) is the true moving
        # reference when C (245W) arrives, but Y is older than from_date - window_days and so
        # invisible to a seed that only knows the latest row (A, 280W). Against A's value C
        # would pass the band (12.5%); against Y's it fails (18.3%) - and a full replay rejects
        # it, so replay_from must too (otherwise C later emits a ledger row the full replay never
        # writes).
        self.athlete.threshold_window_days = 10
        self.athlete.threshold_sanity_pct = 15
        self.athlete.save(update_fields=["threshold_window_days", "threshold_sanity_pct"])
        y = self._make_power_activity("bike", datetime(2026, 1, 17, 7, 0, tzinfo=UTC), power=300)
        a = self._make_power_activity("bike", datetime(2026, 1, 23, 7, 0, tzinfo=UTC), power=280)
        self._make_power_activity("bike", datetime(2026, 1, 26, 7, 0, tzinfo=UTC), power=245)  # C - borderline
        self._make_power_activity(
            "bike", datetime(2026, 1, 28, 7, 0, tzinfo=UTC), power=999, duration_seconds=600
        )  # too short
        self._make_power_activity(
            "bike", datetime(2026, 2, 3, 7, 0, tzinfo=UTC), power=999, duration_seconds=600
        )  # too short

        from_date = date(2026, 1, 30)
        full = replay_full_history(self.athlete, "ftp")
        self.assertEqual(len(full), 2)  # Y on its own date, A when Y ages out (Jan 28)
        self.assertEqual(full[1].current_from, date(2026, 1, 28))

        # The pre-change ledger state: both rows exist with current_from before from_date.
        self._persist_measured_row(y, 300, date(2026, 1, 17), date(2026, 1, 17))
        self._persist_measured_row(a, 280, date(2026, 1, 23), date(2026, 1, 28))

        from_entries = replay_from(self.athlete, "ftp", from_date)

        self.assertEqual(from_entries, self._tail_from(full, from_date))  # empty - C was rejected in both

    def test_replay_from_emits_a_cascading_expiry_row_across_the_boundary(self):
        # B (240W) never became current before from_date, so it has no ledger row of its own - a
        # seed built from rows alone can't know it exists. It must still be re-derived by the
        # scan and emit its row (effective_from before from_date, current_from after) when A
        # ages out during the tail.
        self.athlete.threshold_window_days = 10
        self.athlete.save(update_fields=["threshold_window_days"])
        a = self._make_power_activity("bike", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=250)
        self._make_power_activity("bike", datetime(2026, 1, 3, 7, 0, tzinfo=UTC), power=240)  # B - shadowed
        # Jan 12, not Jan 13: with a 10-day window B (Jan 3) ages out ON Jan 13 (the cutoff is
        # strict), so the trigger must land one day earlier for B to still be in the window.
        self._make_power_activity(
            "bike", datetime(2026, 1, 12, 7, 0, tzinfo=UTC), power=999, duration_seconds=600
        )  # too-short trigger

        from_date = date(2026, 1, 5)
        full = replay_full_history(self.athlete, "ftp")
        self.assertEqual(len(full), 2)
        self.assertEqual(full[1].effective_from, date(2026, 1, 3))
        self.assertEqual(full[1].current_from, date(2026, 1, 12))

        # The pre-change ledger state: only A's row exists.
        self._persist_measured_row(a, 250, date(2026, 1, 1), date(2026, 1, 1))

        from_entries = replay_from(self.athlete, "ftp", from_date)

        self.assertEqual(from_entries, self._tail_from(full, from_date))  # exactly B's cross-boundary row
        self.assertEqual(len(from_entries), 1)

    # --- replay_from: seeding the correction-only sanity reference (issue #494) ---

    def test_replay_from_keeps_a_later_measured_seed_when_a_manual_winner_expires(self):
        self.athlete.threshold_window_days = 14
        self.athlete.save(update_fields=["threshold_window_days"])
        first = self._make_power_activity("bike", datetime(2026, 1, 1, 7, tzinfo=UTC), 263)
        self._persist_measured_row(first, 263, date(2026, 1, 1), date(2026, 1, 1))
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=270,
            kind="manual",
            effective_from=date(2026, 1, 3),
            current_from=date(2026, 1, 3),
        )
        later = self._make_power_activity("bike", datetime(2026, 1, 5, 7, tzinfo=UTC), 274)
        # The 260 W ride becomes current only when the older 270 W manual row expires.
        self._persist_measured_row(later, 274, date(2026, 1, 5), date(2026, 1, 17))
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=200,
            kind="manual",
            is_correction_only=True,
            effective_from=date(2026, 1, 10),
            current_from=date(2026, 1, 10),
        )
        for day in (11, 17):
            self._make_power_activity("bike", datetime(2026, 1, day, 7, tzinfo=UTC), 100, duration_seconds=1)
        from_date = date(2026, 1, 25)
        probe = self._make_power_activity("bike", datetime(2026, 1, 25, 7, tzinfo=UTC), 326)

        full = replay_full_history(self.athlete, "ftp")
        self.assertEqual(
            [(e.activity_id, e.current_from.day) for e in full], [(first.id, 1), (later.id, 17), (probe.id, 25)]
        )
        self.assertEqual(replay_from(self.athlete, "ftp", from_date), [e for e in full if e.current_from >= from_date])

    def test_replay_from_preserves_correction_when_a_weaker_seed_expires(self):
        self.athlete.threshold_window_days = 14
        self.athlete.save(update_fields=["threshold_window_days"])
        for day, power in ((1, 263), (5, 274)):  # 250 W and 260 W
            start = datetime(2026, 1, day, 7, tzinfo=UTC)
            ride = self._make_power_activity("bike", start, power)
            self._persist_measured_row(ride, power, start.date(), start.date())
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=200,
            kind="manual",
            is_correction_only=True,
            effective_from=date(2026, 1, 10),
            current_from=date(2026, 1, 10),
        )
        # Both seeds are live on day 11. Expiring the weaker one on day 15 cannot change the winner.
        for day in (11, 15):
            self._make_power_activity("bike", datetime(2026, 1, day, 7, tzinfo=UTC), 100, duration_seconds=1)
        from_date = date(2026, 1, 25)
        probe = self._make_power_activity("bike", datetime(2026, 1, 25, 7, tzinfo=UTC), 189)

        tail = [e for e in replay_full_history(self.athlete, "ftp") if e.current_from >= from_date]
        self.assertEqual([(e.activity_id, e.value) for e in tail], [(probe.id, 180)])
        self.assertEqual(replay_from(self.athlete, "ftp", from_date), tail)

    def test_replay_from_seeds_the_sanity_reference_from_a_correction_only_row_more_recent_than_the_last_real_change(
        self,
    ):
        # Both the real change (S, 380) and the correction (220) land before scan_start, so this
        # exercises the new seeding comparison itself, not just the live per-activity merge - the
        # correction is the more recent of the two, so it alone must govern the probe's
        # qualification. A naive seed (falling back to the then-empty window, i.e. no reference
        # at all) would wrongly accept the probe regardless of its value - this wouldn't.
        self.athlete.threshold_window_days = 10
        self.athlete.save(update_fields=["threshold_window_days"])
        s = self._make_power_activity("bike", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=400)
        self._persist_measured_row(s, 400, date(2026, 1, 1), date(2026, 1, 1))
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=220,
            effective_from=date(2026, 1, 10),
            current_from=date(2026, 1, 10),
            kind="manual",
            is_correction_only=True,
        )
        from_date = date(2026, 1, 30)
        self._make_power_activity("bike", datetime(2026, 1, 30, 7, 0, tzinfo=UTC), power=632)  # implies 600 - rejected

        from_entries = replay_from(self.athlete, "ftp", from_date)

        self.assertEqual(from_entries, [])

    def test_replay_from_seeds_the_sanity_reference_from_a_real_change_more_recent_than_a_stale_correction(self):
        # The mirror seeding case: the correction (220) is the *stale* one here, predating a real
        # change (S2, 380) that's since superseded it - both before scan_start. The probe must be
        # checked against S2's 380, not the stale correction, and not against the window's own
        # current value either (S2 has aged out of the window itself by the probe's date, but the
        # sanity reference must stay sticky on S2's value regardless - see the Risk 1 guard this
        # mirrors at the seed boundary).
        correction = ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=220,
            effective_from=date(2026, 1, 1),
            current_from=date(2026, 1, 1),
            kind="manual",
            is_correction_only=True,
        )
        self.assertIsNotNone(correction)
        s2 = self._make_power_activity("bike", datetime(2026, 1, 10, 7, 0, tzinfo=UTC), power=400)
        self._persist_measured_row(s2, 400, date(2026, 1, 10), date(2026, 1, 10))
        from_date = date(2026, 6, 1)
        probe = self._make_power_activity("bike", datetime(2026, 6, 1, 7, 0, tzinfo=UTC), power=474)  # implies 450

        from_entries = replay_from(self.athlete, "ftp", from_date)

        self.assertEqual(len(from_entries), 1)
        self.assertEqual(from_entries[0].activity_id, probe.id)
        self.assertEqual(from_entries[0].value, 450)
        self.assertEqual(from_entries[0].effective_from, from_date)
        self.assertEqual(from_entries[0].current_from, from_date)

    def test_replay_from_seeding_skips_a_leftover_decayed_row_from_a_since_disabled_decay_period(self):
        # A decayed row is never a real window-max event this (purely windowed-max, decay-
        # unaware) replay would ever have produced itself - it's only ever written by
        # threshold_decay_recompute.py, for an athlete who had threshold_decay_enabled at the
        # time. If the athlete later disables decay, that leftover row must not get picked up as
        # the seed's "last real change" just because is_correction_only=False and it's more
        # recent than the true last real (measured/manual) row - it would seed a wildly wrong
        # reference.
        real = self._make_power_activity("bike", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=400)
        self._persist_measured_row(real, 400, date(2026, 1, 1), date(2026, 1, 1))
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=50,
            effective_from=date(2026, 1, 5),
            current_from=date(2026, 1, 5),
            kind="decayed",
        )
        self.athlete.threshold_window_days = 10
        self.athlete.save(update_fields=["threshold_window_days"])
        probe = self._make_power_activity("bike", datetime(2026, 1, 20, 7, 0, tzinfo=UTC), power=368)  # implies 350

        from_entries = replay_from(self.athlete, "ftp", date(2026, 1, 20))

        # Correctly seeded from the real row's 380 (7.9% off, within the 30% default band) - a
        # seed wrongly picking up the decayed row's 50 would reject this (600% off) instead.
        self.assertEqual(len(from_entries), 1)
        self.assertEqual(from_entries[0].activity_id, probe.id)
        self.assertEqual(from_entries[0].value, 350)

    def test_critical_run_power_excludes_an_activity_whose_power_source_no_longer_matches_preference(self):
        self.athlete.running_power_source = "stryd"
        self.athlete.save(update_fields=["running_power_source"])
        excluded = self._make_power_activity(
            "run", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=280, duration_seconds=3600, power_source="native"
        )
        candidate = current_window_value(self.athlete, "critical_run_power", as_of=date(2026, 1, 15))
        self.assertIsNone(candidate)  # the only qualifying activity is excluded

        excluded.power_source = "stryd"
        excluded.save(update_fields=["power_source"])
        candidate = current_window_value(self.athlete, "critical_run_power", as_of=date(2026, 1, 15))
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.activity_id, excluded.id)

    def test_critical_run_power_ignores_a_matching_activity_with_no_real_power_data_at_all(self):
        # A real edge case, not hypothetical: under "native" preference, a Stryd-only file (no
        # native power meter at all) resolves to a power_source that trivially *matches* the
        # preference (both "native," since that's what governed the resolution at ingest), but
        # every sample is genuinely None - _sliding_window_best_avg treats a missing sample as
        # 0W, not "no data," so this must be caught before it reaches that, or a Stryd-only
        # activity ingested under "native" preference would imply an athlete has a 0W critical
        # running power instead of no candidate at all.
        self.athlete.running_power_source = "native"
        self.athlete.save(update_fields=["running_power_source"])
        self._make_power_activity(
            "run", datetime(2026, 2, 1, 7, 0, tzinfo=UTC), power=None, duration_seconds=3600, power_source="native"
        )
        candidate = current_window_value(self.athlete, "critical_run_power", as_of=date(2026, 2, 15))
        self.assertIsNone(candidate)

    def test_critical_run_power_ignores_a_run_whose_power_samples_are_all_zero(self):
        # Issue #626, the counterpart of the test above: here the power channel isn't absent, it
        # recorded 0 for every single second, so "is any sample present" passes it through and
        # _sliding_window_best_avg answers with a best-of of exactly 0W. The athlete has no
        # critical_run_power yet either, so _within_sanity_band has nothing to compare it against
        # and waves it through too - which is the combination that filed a measured 0W as a real
        # athlete's current critical running power on staging. No candidate is the right answer.
        self._make_power_activity("run", datetime(2026, 2, 1, 7, 0, tzinfo=UTC), power=0, duration_seconds=3600)

        candidate = current_window_value(self.athlete, "critical_run_power", as_of=date(2026, 2, 15))

        self.assertIsNone(candidate)

    def test_candidate_statuses_labels_a_zero_power_run_as_too_short(self):
        # The one visible side effect of the guard, pinned down: such a run now reports as
        # "too_short" ("no qualifying effort computed either way") instead of as a computed
        # candidate worth 0W, so list_threshold_candidates stops showing a 0W "implies" line. The
        # athlete has no critical_run_power - that field's own reference value - so before the
        # guard this came out as "qualified" with an implied value of 0.
        self._make_power_activity("run", datetime(2026, 2, 1, 7, 0, tzinfo=UTC), power=0, duration_seconds=3600)

        statuses = candidate_statuses(self.athlete, "critical_run_power", date(2026, 2, 1), date(2026, 2, 15))

        self.assertEqual(len(statuses), 1)
        self.assertEqual(statuses[0].status, "too_short")
        self.assertIsNone(statuses[0].implied_value)

    def test_ftp_ignores_a_ride_whose_power_samples_are_all_zero(self):
        # Same for a bike ride - and ftp has no all-blank guard of its own at all, which is why
        # the check lives on the final value rather than on the sample pattern. ftp is cleared
        # first so the sanity band isn't what makes this pass: against the setUp athlete's 200 a
        # 0 would already be rejected as a 100% deviation, hiding the bug from this test.
        self.athlete.ftp = None
        self.athlete.save(update_fields=["ftp"])
        self._make_power_activity("bike", datetime(2026, 5, 15, 7, 0, tzinfo=UTC), power=0)

        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 6, 1))

        self.assertIsNone(candidate)

    def test_ftp_ignores_a_ride_whose_power_samples_are_all_zero_under_sixty_min_direct(self):
        # The other ftp branch computes its own best average, so it needs the same guard - a
        # 60-minute-direct athlete would otherwise get a 0W FTP from a turbo ride that recorded
        # 0 throughout, once the ride is long enough to fill the 60-minute window.
        self.athlete.ftp = None
        self.athlete.ftp_calculation_method = "sixty_min_direct"
        self.athlete.save(update_fields=["ftp", "ftp_calculation_method"])
        self._make_power_activity("bike", datetime(2026, 5, 15, 7, 0, tzinfo=UTC), power=0, duration_seconds=3600)

        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 6, 1))

        self.assertIsNone(candidate)

    def test_ftp_excludes_an_activity_whose_bike_power_source_disagrees_with_preference(self):
        self.athlete.bike_power_source = "pedals"
        self.athlete.save(update_fields=["bike_power_source"])
        self._make_power_activity(
            "bike", datetime(2026, 5, 15, 7, 0, tzinfo=UTC), power=240, bike_power_source="trainer"
        )
        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 6, 1))
        self.assertIsNone(candidate)

    def test_ftp_includes_an_activity_whose_bike_power_source_matches_preference(self):
        self.athlete.bike_power_source = "pedals"
        self.athlete.save(update_fields=["bike_power_source"])
        self._make_power_activity(
            "bike", datetime(2026, 5, 15, 7, 0, tzinfo=UTC), power=240, bike_power_source="pedals"
        )
        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 6, 1))
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.implied_value, round(0.95 * 240))

    def test_ftp_includes_an_unattached_activity_regardless_of_preference(self):
        # The common case: bike_power_source is only ever set by an attach/swap (issue #503
        # phase 1) - an activity that's never had a second source attached has a blank
        # bike_power_source, which must always match, or every FTP candidate would vanish the
        # moment an athlete sets a preference without ever actually attaching anything.
        self.athlete.bike_power_source = "pedals"
        self.athlete.save(update_fields=["bike_power_source"])
        self._make_power_activity("bike", datetime(2026, 5, 15, 7, 0, tzinfo=UTC), power=240)
        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 6, 1))
        self.assertIsNotNone(candidate)

    # Issue #504: rebuild_history_stream used to delete the *entire* ledger (every kind), then
    # write back only measured rows from the replay and set the profile field from the replay's
    # last entry - so a manual or backdated-correction row, and any profile value it implied,
    # was silently lost on every rebuild. These three cover the fix: a manual row survives and
    # the profile value comes from the existing current-row lookup, a still-valid manual row
    # correctly suppresses a lower later activity during the replay (not just in
    # current_window_value - issue #484 generalized to the bulk rebuild), and a correction-only
    # row survives without ever becoming current.

    def test_rebuild_keeps_a_manual_row_and_derives_the_profile_value_from_it(self):
        self._make_power_activity("bike", datetime(2024, 1, 1, 7, 0, tzinfo=UTC), power=200)
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=247,
            source_activity=None,
            effective_from=date(2024, 6, 1),
            current_from=date(2024, 6, 1),
            kind="manual",
        )

        for _ in rebuild_history_stream(self.athlete, "ftp"):
            pass

        ledger = ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp")
        self.assertEqual(ledger.count(), 2)
        self.assertTrue(ledger.filter(kind="manual").exists())
        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.ftp, 247)

    def test_rebuild_does_not_let_a_lower_measured_activity_override_a_still_valid_manual_row(self):
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=247,
            source_activity=None,
            effective_from=date(2024, 1, 1),
            current_from=date(2024, 1, 1),
            kind="manual",
        )
        # Within the default 112-day window and the default 30% sanity band either way, so it's
        # only the manual row's own dominance (issue #484's rule) keeping this from winning - not
        # sanity filtering or the window aging it out.
        self._make_power_activity("bike", datetime(2024, 2, 1, 7, 0, tzinfo=UTC), power=220)

        for _ in rebuild_history_stream(self.athlete, "ftp"):
            pass

        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.ftp, 247)
        current = ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp", is_correction_only=False)
        self.assertEqual(current.count(), 1)
        self.assertEqual(current.first().kind, "manual")

    def test_rebuild_excludes_a_duplicate_marked_activity(self):
        # Issue #498: the stronger (260W) effort is marked as a duplicate of the weaker (220W)
        # one - the replay must never let it contribute a ledger row at all.
        primary = self._make_power_activity("bike", datetime(2024, 1, 1, 7, 0, tzinfo=UTC), power=220)
        duplicate = self._make_power_activity("bike", datetime(2024, 1, 1, 7, 0, tzinfo=UTC), power=260)
        duplicate.primary_activity = primary
        duplicate.save(update_fields=["primary_activity"])

        for _ in rebuild_history_stream(self.athlete, "ftp"):
            pass

        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.ftp, round(0.95 * 220))
        self.assertFalse(
            ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp", source_activity=duplicate).exists()
        )

    def test_rebuild_keeps_a_correction_only_row_without_letting_it_become_current(self):
        self._make_power_activity("bike", datetime(2024, 1, 1, 7, 0, tzinfo=UTC), power=200)
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=180,
            source_activity=None,
            effective_from=date(2023, 1, 1),
            current_from=date(2023, 1, 1),
            kind="manual",
            is_correction_only=True,
        )

        for _ in rebuild_history_stream(self.athlete, "ftp"):
            pass

        ledger = ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp")
        self.assertTrue(ledger.filter(kind="manual", is_correction_only=True).exists())
        self.athlete.refresh_from_db()
        self.assertNotEqual(self.athlete.ftp, 180)

    # --- rebuild_history_stream_from (issue #545) ---

    def _measured_ledger_snapshot(self):
        rows = ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp", kind="measured").order_by(
            "current_from", "effective_from", "id"
        )
        return [f"{r.value_numeric}@{r.effective_from}->{r.current_from}" for r in rows]

    def test_rebuild_history_stream_from_retains_future_dated_winner(self):
        self.athlete.threshold_window_days = 14
        self.athlete.save(update_fields=["threshold_window_days"])
        today = timezone.now().date()
        midnight = datetime.combine(today, datetime.min.time(), tzinfo=UTC)
        self._make_power_activity("bike", midnight - timedelta(days=30), 200)
        self._make_power_activity("bike", midnight + timedelta(days=7), 240)
        list(rebuild_history_stream(self.athlete, "ftp"))
        full = self._measured_ledger_snapshot()
        self.assertEqual(len(full), 2)

        list(rebuild_history_stream_from(self.athlete, "ftp", today))

        self.assertEqual(self._measured_ledger_snapshot(), full)
        self.assertEqual(self.athlete.ftp, 228)

    def test_rebuild_history_stream_from_matches_a_full_rebuild_after_a_duplicate_change(self):
        # Issue #545's acceptance criterion: for a randomized history, rebuilding from the
        # changed activity's date yields exactly the same ledger (and cached profile value) as a
        # full rebuild. Fixed seed - the geometry is meant to be reproducible, not exhaustive;
        # the targeted seed-boundary cases live in the replay_from tests above.
        import random

        self.athlete.threshold_window_days = 42  # short window: several aging cycles inside the span
        self.athlete.save(update_fields=["threshold_window_days"])

        rng = random.Random(545)
        base = datetime(2026, 1, 1, 7, 0, tzinfo=UTC)
        qualifying = []
        for i in range(52):
            day_offset = rng.randrange(150)
            too_short = i < 6  # no qualifying effort - pure window/aging triggers
            power = 180 + rng.randrange(141)  # implied FTP lands in ~171-304
            start = base + timedelta(days=day_offset, hours=rng.randrange(6))
            activity = self._make_power_activity(
                "bike", start, power=power, duration_seconds=600 if too_short else 1200
            )
            if not too_short:
                qualifying.append(activity)

        # A backdated manual row in the middle of the history - exercises replay_from's manual
        # phantom seeding (it can win some windows, so the "manual wins without an entry" path
        # must stay in sync between the two rebuilds).
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=200,
            effective_from=date(2026, 3, 1),
            current_from=date(2026, 3, 1),
            kind="manual",
        )

        # A correction-only row too (issue #494) - exercises the new sanity-reference seeding
        # path, so replay_from must agree with a full rebuild on whether it affects which later
        # activities qualify, not just on the manual-phantom path above.
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=210,
            effective_from=date(2026, 2, 1),
            current_from=date(2026, 2, 1),
            kind="manual",
            is_correction_only=True,
        )

        # Establish the pre-change ledger, then mark a random qualifying activity as a duplicate
        # of another one (direct FK - the point is to compare the two rebuild paths, not
        # mark_duplicate's own validation).
        for _ in rebuild_history_stream(self.athlete, "ftp"):
            pass
        before = self._measured_ledger_snapshot()

        changed = rng.choice(qualifying)
        primary = rng.choice(qualifying)
        if primary.id == changed.id:
            primary = qualifying[(qualifying.index(primary) + 1) % len(qualifying)]
        from_date = changed.start_date.date()
        changed.primary_activity = primary
        changed.save(update_fields=["primary_activity"])

        # Path 1: the historical full rebuild.
        for _ in rebuild_history_stream(self.athlete, "ftp"):
            pass
        full = self._measured_ledger_snapshot()
        ftp_after_full = self.athlete.ftp

        # Reset to the pre-change state (and sanity-check the reset is exact).
        changed.primary_activity = None
        changed.save(update_fields=["primary_activity"])
        for _ in rebuild_history_stream(self.athlete, "ftp"):
            pass
        self.assertEqual(self._measured_ledger_snapshot(), before)

        # Path 2: the from-date rebuild, starting at the changed activity's own date.
        changed.primary_activity = primary
        changed.save(update_fields=["primary_activity"])
        for _ in rebuild_history_stream_from(self.athlete, "ftp", from_date):
            pass
        from_result = self._measured_ledger_snapshot()

        self.assertEqual(from_result, full)
        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.ftp, ftp_after_full)

    def test_rebuild_history_stream_from_leaves_earlier_rows_and_their_ratings_untouched(self):
        # The other half of the acceptance criterion: a duplicate change on a recent activity
        # does work proportional to the tail - rows with current_from before the changed date
        # are not even deleted, so activities rated against them keep their stored TSS/intensity.
        from uploads.processing import rate_activity

        self.athlete.threshold_window_days = 42
        self.athlete.save(update_fields=["threshold_window_days"])

        # old (230W) defines the ledger until it ages out of the 42-day window; recent (260W)
        # then takes over with its own row. Demoting recent to a duplicate must rewrite only
        # that tail (primary's weaker effort takes over) - old's row and rating stay put.
        old = self._make_power_activity("bike", datetime(2026, 1, 5, 7, 0, tzinfo=UTC), power=230)
        recent = self._make_power_activity("bike", datetime(2026, 4, 15, 7, 0, tzinfo=UTC), power=260)
        primary = self._make_power_activity("bike", datetime(2026, 4, 15, 8, 0, tzinfo=UTC), power=230)

        for _ in rebuild_history_stream(self.athlete, "ftp"):
            pass
        old_row_current_from = (
            ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp", kind="measured", source_activity=old)
            .values_list("current_from", flat=True)
            .first()
        )

        def tss_for(activity):
            power_series = list(activity.records.order_by("t").values_list("power", flat=True))
            hr_series = list(activity.records.order_by("t").values_list("heartrate", flat=True))
            rate_activity(activity, self.athlete, power_series, hr_series)
            return activity.tss

        old_tss_before = tss_for(old)
        recent.primary_activity = primary  # recent becomes a duplicate of primary
        recent.save(update_fields=["primary_activity"])

        from_date = recent.start_date.date()
        self.assertGreater(from_date, old_row_current_from)  # the old row is strictly before the change

        for _ in rebuild_history_stream_from(self.athlete, "ftp", from_date):
            pass

        # The old row survived the tail rebuild untouched...
        self.assertTrue(
            ThresholdHistory.objects.filter(
                athlete=self.athlete, field="ftp", kind="measured", source_activity=old
            ).exists()
        )
        # ...and the old activity's rating is exactly what it was (its reference didn't move).
        self.assertEqual(tss_for(old), old_tss_before)


class ThresholdHistoryListViewTests(TestCase):
    """GET /v1/athletes/<id>/threshold-history?field=... exposes current_from distinct from
    effective_from - the history screen's "effective from" date must be current_from, not
    effective_from (see ThresholdHistory.current_from's docstring for why a row's own activity
    date can differ from the date it actually became current)."""

    def setUp(self):
        self.athlete = User.objects.create_user(
            email="ledger-current-from@example.cc", password="x", name="Athlete", ftp=200
        )

    def _make_power_activity(self, start_date, power, duration_seconds=1200):
        activity = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Ride", start_date=start_date, moving_time=duration_seconds
        )
        for t in range(duration_seconds):
            Record.objects.create(activity=activity, t=t, ts=start_date + timedelta(seconds=t), power=power)
        return activity

    def test_ledger_exposes_current_from_distinct_from_effective_from(self):
        better = self._make_power_activity(datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=250)
        worse = self._make_power_activity(datetime(2026, 1, 9, 7, 0, tzinfo=UTC), power=220)
        self._make_power_activity(datetime(2026, 4, 25, 7, 0, tzinfo=UTC), power=999, duration_seconds=600)  # trigger

        for _ in rebuild_history_stream(self.athlete, "ftp"):
            pass

        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/threshold-history?field=ftp")
        entries = response.json()["data"]

        self.assertEqual(len(entries), 2)
        # Most recent first: worse (revealed later) comes before better.
        self.assertEqual(entries[0]["source_activity_id"], worse.id)
        self.assertEqual(entries[0]["effective_from"], "2026-01-09")
        self.assertEqual(entries[0]["current_from"], "2026-04-25")
        self.assertEqual(entries[1]["source_activity_id"], better.id)
        self.assertEqual(entries[1]["effective_from"], entries[1]["current_from"])
        # Issue #483: both rows came from a rebuild replay, i.e. a real activity's effort.
        self.assertEqual(entries[0]["kind"], "measured")
        self.assertEqual(entries[1]["kind"], "measured")


class RecordManualValueTests(TestCase):
    """record_manual_value - a manually-entered threshold (see AthleteDetailView.patch) is
    trusted unconditionally and functions as an initial value (or a correction) exactly like any
    other ledger entry from that point on."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="manual-threshold@example.cc", password="x", name="Athlete")

    def test_seeds_the_initial_value_when_no_entry_exists(self):
        result = record_manual_value(self.athlete, "ftp", 250, as_of=date(2026, 6, 1))

        self.assertTrue(result.changed)
        self.assertTrue(result.became_current)
        self.assertFalse(result.is_correction_only)
        entry = ThresholdHistory.objects.get(athlete=self.athlete, field="ftp")
        self.assertEqual(entry.value_numeric, 250)
        self.assertIsNone(entry.source_activity)
        self.assertEqual(entry.effective_from, date(2026, 6, 1))
        self.assertEqual(entry.kind, "manual")  # issue #483

    def test_no_op_when_the_value_matches_the_latest_entry(self):
        record_manual_value(self.athlete, "ftp", 250, as_of=date(2026, 6, 1))

        result = record_manual_value(self.athlete, "ftp", 250, as_of=date(2026, 6, 15))

        self.assertFalse(result.changed)
        self.assertEqual(ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp").count(), 1)

    def test_records_a_correction_even_though_it_is_a_decrease(self):
        # No sanity-band check for a manual entry - a human directly declaring a number is
        # trusted, unlike an automatically-detected candidate that needs outlier protection.
        record_manual_value(self.athlete, "ftp", 300, as_of=date(2026, 6, 1))

        result = record_manual_value(self.athlete, "ftp", 180, as_of=date(2026, 6, 15))

        self.assertTrue(result.changed)
        entry = ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp").order_by("-effective_from").first()
        self.assertEqual(entry.value_numeric, 180)

    def test_threshold_pace_stores_the_mmss_string(self):
        result = record_manual_value(self.athlete, "threshold_pace", "4:15", as_of=date(2026, 6, 1))

        self.assertTrue(result.changed)
        entry = ThresholdHistory.objects.get(athlete=self.athlete, field="threshold_pace")
        self.assertEqual(entry.value_pace, "4:15")
        self.assertIsNone(entry.value_numeric)

    def test_set_by_defaults_to_none(self):
        record_manual_value(self.athlete, "ftp", 250, as_of=date(2026, 6, 1))

        entry = ThresholdHistory.objects.get(athlete=self.athlete, field="ftp")
        self.assertIsNone(entry.set_by_id)

    def test_set_by_records_the_acting_user(self):
        coach = User.objects.create_user(email="rmv-coach@example.cc", password="x", name="Coach")

        record_manual_value(self.athlete, "ftp", 250, set_by=coach, as_of=date(2026, 6, 1))

        entry = ThresholdHistory.objects.get(athlete=self.athlete, field="ftp")
        self.assertEqual(entry.set_by_id, coach.id)

    def test_a_manual_entry_becomes_the_activity_scoped_reference_going_forward(self):
        record_manual_value(self.athlete, "ftp", 250, as_of=date(2026, 6, 1))
        activity = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Ride", start_date=datetime(2026, 6, 10, 7, 0, tzinfo=UTC)
        )

        self.assertEqual(reference_for(self.athlete, "bike_power", activity=activity), 250)

    def test_manual_edit_alone_rerates_activities_on_or_after_the_effective_date(self):
        # Issue #481, part 3: a manual threshold edit used to leave every already-ingested
        # activity's intensity/tss stale until someone happened to press a recompute button.
        # Real case: FTP 232 -> 255 should drop a 185W-NP/3.31h ride's IF to 0.725, TSS to 174.
        activity = Activity.objects.create(
            athlete=self.athlete,
            sport="bike",
            name="Ride",
            start_date=datetime(2026, 6, 1, 7, 0, tzinfo=UTC),
            moving_time=11916,
            tss=211,
            intensity=0.798,
        )
        for t in range(11916):
            Record.objects.create(activity=activity, t=t, ts=activity.start_date + timedelta(seconds=t), power=185)

        record_manual_value(self.athlete, "ftp", 255, as_of=date(2026, 6, 1))

        activity.refresh_from_db()
        self.assertAlmostEqual(activity.intensity, 0.725, delta=0.0005)
        self.assertEqual(activity.tss, 174)

    def test_manual_edit_does_not_rerate_activities_before_the_effective_date(self):
        # The previous ledger entry is still the one effective for this activity's own (earlier)
        # date - re-rating it would wrongly apply a value that wasn't yet in effect then.
        activity = Activity.objects.create(
            athlete=self.athlete,
            sport="bike",
            name="Earlier ride",
            start_date=datetime(2026, 5, 1, 7, 0, tzinfo=UTC),
            moving_time=3600,
            tss=50,
            intensity=0.5,
        )

        record_manual_value(self.athlete, "ftp", 255, as_of=date(2026, 6, 1))

        activity.refresh_from_db()
        self.assertEqual(activity.tss, 50)
        self.assertEqual(activity.intensity, 0.5)

    def test_manual_edit_does_not_overwrite_a_multisport_parents_summed_tss(self):
        # A multisport parent's tss is the sum of its legs, not a single-threshold rating - the
        # re-rate hook must not touch it even when its date matches the edit.
        parent = Activity.objects.create(
            athlete=self.athlete,
            sport="multisport",
            name="Multisport",
            start_date=datetime(2026, 6, 1, 7, 0, tzinfo=UTC),
            moving_time=7200,
            tss=150,
        )

        record_manual_value(self.athlete, "ftp", 255, as_of=date(2026, 6, 1))

        parent.refresh_from_db()
        self.assertEqual(parent.tss, 150)

    def test_a_manual_entry_becomes_stale_after_the_window(self):
        self.athlete.threshold_window_days = 112
        self.athlete.save(update_fields=["threshold_window_days"])
        record_manual_value(self.athlete, "ftp", 250, as_of=date(2026, 1, 1))

        self.assertFalse(is_stale(self.athlete, "ftp", as_of=date(2026, 4, 1)))  # 90 days later
        self.assertTrue(is_stale(self.athlete, "ftp", as_of=date(2026, 5, 1)))  # 120 days later

    # --- Backdating (issue #493): effective_from, "became current", correction-only rows ---

    def _make_ride(self, start_date, power=185, duration_seconds=11916, tss=211, intensity=0.798):
        activity = Activity.objects.create(
            athlete=self.athlete,
            sport="bike",
            name="Ride",
            start_date=start_date,
            moving_time=duration_seconds,
            tss=tss,
            intensity=intensity,
        )
        for t in range(duration_seconds):
            Record.objects.create(activity=activity, t=t, ts=start_date + timedelta(seconds=t), power=power)
        return activity

    def test_backdated_with_no_later_row_becomes_current_and_rerates(self):
        activity = self._make_ride(datetime(2026, 11, 1, 7, 0, tzinfo=UTC))

        result = record_manual_value(
            self.athlete, "ftp", 247, effective_from=date(2026, 11, 1), as_of=date(2026, 11, 3)
        )

        self.assertTrue(result.changed)
        self.assertTrue(result.became_current)
        self.assertFalse(result.is_correction_only)
        self.assertEqual(result.rerated_count, 1)
        entry = ThresholdHistory.objects.get(athlete=self.athlete, field="ftp")
        self.assertEqual(entry.effective_from, date(2026, 11, 1))
        self.assertEqual(entry.current_from, date(2026, 11, 1))
        self.assertFalse(entry.is_correction_only)
        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.ftp, 247)
        activity.refresh_from_db()
        self.assertAlmostEqual(activity.intensity, 185 / 247, delta=0.0005)

    def test_backdated_with_a_later_row_is_correction_only(self):
        record_manual_value(self.athlete, "ftp", 255, as_of=date(2026, 11, 3))  # the later, current row

        result = record_manual_value(
            self.athlete, "ftp", 247, effective_from=date(2026, 11, 1), as_of=date(2026, 11, 3)
        )

        self.assertTrue(result.changed)
        self.assertFalse(result.became_current)
        self.assertTrue(result.is_correction_only)
        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.ftp, 255)  # unchanged - the later row is still current
        self.assertFalse(is_stale(self.athlete, "ftp", as_of=date(2026, 11, 3)))

    def test_rerate_activities_false_leaves_ratings_unchanged_until_recompute(self):
        activity = self._make_ride(datetime(2026, 6, 1, 7, 0, tzinfo=UTC))

        result = record_manual_value(self.athlete, "ftp", 255, as_of=date(2026, 6, 1), rerate_activities=False)

        self.assertTrue(result.changed)
        self.assertEqual(result.rerated_count, 0)
        activity.refresh_from_db()
        self.assertEqual(activity.intensity, 0.798)

        from uploads.processing import rate_activity

        power_series = list(activity.records.order_by("t").values_list("power", flat=True))
        hr_series = list(activity.records.order_by("t").values_list("heartrate", flat=True))
        self.assertTrue(rate_activity(activity, self.athlete, power_series, hr_series))
        self.assertAlmostEqual(activity.intensity, 0.725, delta=0.0005)

    def test_preview_persists_nothing_and_matches_a_real_run(self):
        activity = self._make_ride(datetime(2026, 6, 1, 7, 0, tzinfo=UTC))

        preview_result = record_manual_value(self.athlete, "ftp", 255, as_of=date(2026, 6, 1), preview=True)

        self.assertEqual(ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp").count(), 0)
        activity.refresh_from_db()
        self.assertEqual(activity.intensity, 0.798)
        self.assertEqual(len(preview_result.would_rerate), 1)
        diff = preview_result.would_rerate[0]
        self.assertEqual(diff.activity_id, activity.id)
        self.assertAlmostEqual(diff.new_intensity, 0.725, delta=0.0005)

        real_result = record_manual_value(self.athlete, "ftp", 255, as_of=date(2026, 6, 1))

        self.assertEqual(real_result.rerated_count, 1)
        activity.refresh_from_db()
        self.assertAlmostEqual(activity.intensity, diff.new_intensity, delta=0.0005)

    def test_preview_reports_would_requalify_for_a_backdated_correction_only_edit(self):
        # Issue #494's decay-off half: a backdated correction-only row (Piece A's new sanity
        # reference) can make a later ride, rejected under the stale spike reference, newly
        # plausible - preview must surface that as a would_requalify entry, matching exactly
        # what a real rebuild from the correction's own date would produce (see the equivalent
        # ThresholdHistoryAlgorithmTests.test_replay_accepts_... for the replay-level version of
        # this same scenario).
        spike = self._make_ride(datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=400)
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=380,
            source_activity=spike,
            effective_from=date(2026, 1, 1),
            current_from=date(2026, 1, 1),
            kind="measured",
        )
        probe = self._make_ride(datetime(2026, 1, 10, 7, 0, tzinfo=UTC), power=242)  # implies 230
        trigger_date = datetime(2026, 1, 1, 7, 0, tzinfo=UTC) + timedelta(days=113)
        Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Short", start_date=trigger_date, moving_time=600
        )

        result = record_manual_value(
            self.athlete,
            "ftp",
            220,
            effective_from=date(2026, 1, 5),
            as_of=date(2026, 1, 5) + timedelta(days=200),  # stale on arrival -> correction-only
            preview=True,
        )

        self.assertTrue(result.is_correction_only)
        self.assertEqual(ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp", kind="manual").count(), 0)
        self.assertEqual(len(result.would_requalify), 1)
        diff = result.would_requalify[0]
        self.assertIsNone(diff.old_activity_id)
        self.assertEqual(diff.new_activity_id, probe.id)
        self.assertIsNone(diff.old_value)
        self.assertEqual(diff.new_value, 230)
        self.assertEqual(diff.current_from, trigger_date.date())

    def test_preview_reports_no_requalification_when_nothing_would_change(self):
        spike = self._make_ride(datetime(2026, 1, 1, 7, 0, tzinfo=UTC), power=400)
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=380,
            source_activity=spike,
            effective_from=date(2026, 1, 1),
            current_from=date(2026, 1, 1),
            kind="measured",
        )

        result = record_manual_value(
            self.athlete,
            "ftp",
            220,
            effective_from=date(2026, 1, 5),
            as_of=date(2026, 1, 5) + timedelta(days=200),
            preview=True,
        )

        self.assertTrue(result.is_correction_only)
        self.assertEqual(result.would_requalify, [])

    def test_future_date_is_rejected(self):
        with self.assertRaises(ValidationError):
            record_manual_value(self.athlete, "ftp", 250, effective_from=date(2026, 12, 1), as_of=date(2026, 11, 3))

    def test_date_before_first_activity_is_rejected(self):
        Activity.objects.create(
            athlete=self.athlete, sport="bike", name="First ride", start_date=datetime(2026, 1, 1, 7, 0, tzinfo=UTC)
        )

        with self.assertRaises(ValidationError):
            record_manual_value(self.athlete, "ftp", 250, effective_from=date(2025, 12, 1), as_of=date(2026, 1, 15))

    def test_date_outside_window_is_allowed_as_correction_only(self):
        self.athlete.threshold_window_days = 112
        self.athlete.save(update_fields=["threshold_window_days"])

        result = record_manual_value(
            self.athlete, "ftp", 250, effective_from=date(2025, 4, 18), as_of=date(2026, 11, 3)
        )

        self.assertTrue(result.changed)
        self.assertFalse(result.became_current)
        self.assertTrue(result.is_correction_only)

    def test_correction_only_row_does_not_block_a_later_lower_activity(self):
        # Issue #484's fix treats the latest *current* manual row as an anchor a later lower
        # activity can't replace early - a correction-only row must not get that treatment.
        self.athlete.threshold_window_days = 112
        self.athlete.save(update_fields=["threshold_window_days"])
        record_manual_value(self.athlete, "ftp", 255, as_of=date(2026, 11, 3))  # the real current anchor
        record_manual_value(
            self.athlete, "ftp", 250, effective_from=date(2025, 4, 18), as_of=date(2026, 11, 3)
        )  # correction-only - far outside the window

        self._make_ride(datetime(2026, 11, 10, 7, 0, tzinfo=UTC), power=230, duration_seconds=1200, tss=0, intensity=0)

        candidate = current_window_value(self.athlete, "ftp", as_of=date(2026, 11, 15))

        self.assertIsNone(candidate.activity_id)
        self.assertEqual(candidate.implied_value, 255)

    def test_no_op_when_value_already_in_effect_at_the_given_date(self):
        record_manual_value(self.athlete, "ftp", 250, as_of=date(2026, 1, 1))

        result = record_manual_value(self.athlete, "ftp", 250, effective_from=date(2026, 2, 1), as_of=date(2026, 11, 3))

        self.assertFalse(result.changed)
        self.assertEqual(ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp").count(), 1)


class StalenessWithDecayTests(TestCase):
    """is_stale's anchor lookup must ignore kind="decayed" rows (issue #485, phase 2) - a decayed
    row is written daily with effective_from == current_from == today, so once decay starts the
    "latest row of any kind" rule would keep pointing at a fresh decayed row and staleness could
    never flip back to True. The anchor is the last row that was actually measured or set, not
    eased down from one."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="stale-decay@example.cc", password="x", name="Athlete")
        self.athlete.threshold_window_days = 30
        self.athlete.save(update_fields=["threshold_window_days"])

    def _row(self, kind, effective_from, value):
        return ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=value,
            effective_from=effective_from,
            current_from=effective_from,
            kind=kind,
        )

    def test_is_stale_stays_true_while_a_value_is_actively_decaying(self):
        # Decay is on and the anchor (2026-01-01) has aged out of the 30-day window, but a decayed
        # row dated today (2026-03-01) sits on top of the ledger. is_stale must look at the anchor,
        # not that fresh decayed row - so it stays True for the whole duration of the glide.
        self.athlete.threshold_decay_enabled = True
        self.athlete.save(update_fields=["threshold_decay_enabled"])
        self._row("measured", date(2026, 1, 1), 250)
        self._row("decayed", date(2026, 3, 1), 245)

        self.assertTrue(is_stale(self.athlete, "ftp", as_of=date(2026, 3, 1)))

    def test_is_stale_skips_decayed_rows_to_find_the_anchor_after_decay_is_disabled(self):
        # Decay was on long enough to accumulate decayed rows, then turned off (the default). The
        # stale decayed rows are still sitting at the top of the ledger - the most recent dated
        # today (2026-03-01) - but the lookup must skip all of them to reach the real anchor
        # underneath, which has aged out.
        self._row("measured", date(2026, 1, 1), 250)
        self._row("decayed", date(2026, 2, 15), 248)
        self._row("decayed", date(2026, 3, 1), 245)

        self.assertTrue(is_stale(self.athlete, "ftp", as_of=date(2026, 3, 1)))


class DecayObjectSummaryTests(TestCase):
    """threshold_summary_for_field's decay object (issue #485, phase 3) - wiring only, not the
    decay math itself (already covered by threshold_decay.py's own golden-fixture parity tests).
    With zero activities anywhere, decay_load_ratio deterministically returns 1.0 (load_at_anchor
    < 1) and current_window_value deterministically returns None (no candidates), so decay_target
    takes its "no successor" branch: anchor * (1 - min_pct/100) in effort units, capped at current effort, without
    any activity fixtures."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="decay-object@example.cc", password="x", name="Athlete")
        self.athlete.threshold_window_days = 30
        self.athlete.threshold_decay_min_pct = 3
        self.athlete.threshold_decay_max_pct = 12
        self.athlete.save(update_fields=["threshold_window_days", "threshold_decay_min_pct", "threshold_decay_max_pct"])

    def _row(self, kind, effective_from, value):
        return ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=value,
            effective_from=effective_from,
            current_from=effective_from,
            kind=kind,
        )

    def test_decay_object_and_previous_both_skip_an_intermediate_decayed_row(self):
        # anchor (250, 40 days ago) -> an intermediate decayed row (248, 20 days ago) -> today's
        # decayed row (245, current). Both "previous" and the decay object's anchor must skip the
        # intermediate decayed row to reach the real anchor underneath.
        self.athlete.threshold_decay_enabled = True
        self.athlete.threshold_decay_min_pct = 4
        self.athlete.save(update_fields=["threshold_decay_enabled", "threshold_decay_min_pct"])
        anchor_date = date.today() - timedelta(days=40)
        self._row("measured", anchor_date, 250)
        self._row("decayed", date.today() - timedelta(days=20), 248)
        self._row("decayed", date.today(), 245)

        summary = threshold_summary_for_field(self.athlete, "ftp")

        self.assertEqual(summary["value"], 245)
        self.assertEqual(summary["previous_value"], 250)
        self.assertEqual(summary["kind"], "decayed")
        self.assertIsNotNone(summary["decay"])
        self.assertEqual(summary["decay"]["anchor_value"], 250)
        self.assertEqual(summary["decay"]["anchor_effective_from"], anchor_date)
        self.assertEqual(summary["decay"]["decaying_since"], anchor_date + timedelta(days=31))
        # No successor and no load data (ratio 1), so min_pct: 250 * (1 - 0.04) (issue #732).
        self.assertEqual(summary["decay"]["target"], 240)

    def test_expired_successor_cannot_raise_the_displayed_power_target(self):
        self._row("measured", date.today() - timedelta(days=100), 330)
        self._row("decayed", date.today(), 269)

        summary = threshold_summary_for_field(self.athlete, "ftp")
        self.assertEqual(summary["decay"]["target"], 269)

    def test_expired_successor_cannot_speed_up_the_displayed_pace_target(self):
        for kind, days, pace in [("measured", 100, "4:00"), ("decayed", 0, "5:00")]:
            day = date.today() - timedelta(days=days)
            ThresholdHistory.objects.create(
                athlete=self.athlete,
                field="threshold_pace",
                value_pace=pace,
                effective_from=day,
                current_from=day,
                kind=kind,
            )

        summary = threshold_summary_for_field(self.athlete, "threshold_pace")
        self.assertEqual(summary["decay"]["target"], "5:00")

    def test_no_decay_object_when_current_is_measured(self):
        self._row("measured", date.today() - timedelta(days=10), 250)
        self._row("measured", date.today(), 260)

        summary = threshold_summary_for_field(self.athlete, "ftp")

        self.assertEqual(summary["value"], 260)
        self.assertEqual(summary["previous_value"], 250)
        self.assertEqual(summary["kind"], "measured")
        self.assertIsNone(summary["decay"])


class RefreshFieldTests(TestCase):
    """refresh_field / _recompute_and_record - the athlete-triggered "this value is stale,
    refresh now" recompute, as distinct from record_manual_value's trusted-unconditionally
    write above."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="refresh-field@example.cc", password="x", name="Athlete")

    def _make_power_activity(self, start_date, power, duration_seconds=1200):
        activity = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Ride", start_date=start_date, moving_time=duration_seconds
        )
        for t in range(duration_seconds):
            Record.objects.create(activity=activity, t=t, ts=start_date + timedelta(seconds=t), power=power)
        return activity

    # Regression test for a real bug found live (Java backend, same algorithm): a manually-
    # entered value effective from today permanently outranks any activity-based candidate dated
    # earlier than today, however different its value - _recompute_and_record used to record it
    # anyway, appending a dead row that could never actually become current (see is_stale/the
    # dashboard summary: "current" is whichever row has the latest effective_from) and would keep
    # re-inserting itself, with a new id, every time the ingest hook or a manual refresh
    # re-evaluated the same activity. Seen for real: a stale manual FTP entry (255W) outranked a
    # genuine 225W ride-based candidate dated three weeks earlier, and every re-trigger silently
    # added another identical dead 225W row.
    def test_does_not_record_a_candidate_dated_before_the_current_entry(self):
        today = date.today()
        record_manual_value(self.athlete, "ftp", 255, as_of=today)
        # 237W best-20min * 0.95 FTP_TEST_MULTIPLIER = 225.15, rounds to 225 - deliberately
        # different from the manual 255 so a naive value-only diff check would record it. Dated
        # a month before today so it's well within the default 112-day window but still earlier
        # than the manual entry above.
        self._make_power_activity(
            datetime(today.year, today.month, today.day, 7, 0, tzinfo=UTC) - timedelta(days=30), power=237
        )

        changed = refresh_field(self.athlete, "ftp")

        self.assertFalse(changed)
        entries = ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp")
        self.assertEqual(entries.count(), 1)
        self.assertEqual(entries.get().value_numeric, 255)

    # Regression test for issue #484: current_window_value's activity-only scan couldn't see a
    # manual row at all, so the first later qualifying activity replaced it immediately, however
    # low - not "ages out after threshold_window_days" as openapi.yaml already documented.
    def test_does_not_replace_a_manual_value_with_a_later_lower_activity(self):
        today = date.today()
        record_manual_value(self.athlete, "ftp", 255, as_of=today - timedelta(days=20))
        # 237W best-20min * 0.95 = 225 - lower than the manual 255, but otherwise a perfectly
        # qualifying candidate, dated after the manual entry and still well within the window.
        self._make_power_activity(
            datetime(today.year, today.month, today.day, 7, 0, tzinfo=UTC) - timedelta(days=10), power=237
        )

        changed = refresh_field(self.athlete, "ftp")

        self.assertFalse(changed)
        entries = ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp")
        self.assertEqual(entries.count(), 1)
        self.assertEqual(entries.get().value_numeric, 255)

    def test_upload_promotes_an_older_effort_after_manual_expiry(self):
        from athletes.threshold_history import recompute_for_activity
        from athletes.zones import first_measurements
        from uploads.processing import rerate_first_measurements

        now = timezone.now()
        early = self._make_power_activity(now - timedelta(days=130), 200, 60)
        record_manual_value(self.athlete, "ftp", 255, as_of=date.today() - timedelta(days=120))
        winner = self._make_power_activity(now - timedelta(days=10), 240)
        trigger = self._make_power_activity(now, 150, 60)
        before = first_measurements(self.athlete)
        recompute_for_activity(trigger)
        rerate_first_measurements(self.athlete, before)
        self.assertTrue(ThresholdHistory.objects.filter(source_activity=winner).exists())
        early.refresh_from_db()
        self.assertEqual(early.intensity, 0.877)

    def test_a_later_better_activity_still_replaces_a_manual_value(self):
        early = self._make_power_activity(timezone.now() - timedelta(days=30), 200, 60)
        today = date.today()
        record_manual_value(self.athlete, "ftp", 255, as_of=today - timedelta(days=20))
        later = self._make_power_activity(
            datetime(today.year, today.month, today.day, 7, 0, tzinfo=UTC) - timedelta(days=10), power=300
        )

        changed = refresh_field(self.athlete, "ftp")

        self.assertTrue(changed)
        entries = ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp")
        self.assertEqual(entries.count(), 2)
        current = entries.order_by("-effective_from").first()
        self.assertEqual(current.source_activity_id, later.id)
        early.refresh_from_db()
        self.assertEqual(early.intensity, 0.702)
        self.assertEqual(current.kind, "measured")
        self.assertEqual(current.value_numeric, round(0.95 * 300))

    def test_auto_derived_entry_has_no_set_by(self):
        self._make_power_activity(datetime.now(UTC) - timedelta(days=10), power=230)

        changed = refresh_field(self.athlete, "ftp")

        self.assertTrue(changed)
        entry = ThresholdHistory.objects.get(athlete=self.athlete, field="ftp")
        self.assertIsNone(entry.set_by_id)

    # Regression test for a real bug found live: threshold_pace's implied value is a raw,
    # sub-second float (unlike ftp/critical_run_power, which round before this comparison), while
    # the "already recorded" value is reconstructed from the stored whole-second "M:SS" string -
    # so a fractional-second mismatch (near-certain on real data) made every re-trigger insert
    # another identical dead row, bumping current_from to today, even though nothing had actually
    # changed. Seen for real: a run import unrelated to running power/pace re-triggered the
    # ingest hook, which re-evaluated an already-current 15-days-old best effort and inserted a
    # duplicate ledger row for it.
    def test_does_not_record_a_duplicate_row_for_a_still_current_fractional_pace(self):
        start_date = datetime.now(UTC) - timedelta(days=14)
        activity = Activity.objects.create(
            athlete=self.athlete, sport="run", name="Run", start_date=start_date, moving_time=3600
        )
        # 274.6 s/km - deliberately not a whole number, so the raw best-pace calculation lands on
        # a fractional value that only becomes "4:35" (275s) once rounded for storage/display.
        for t in range(3601):
            Record.objects.create(activity=activity, t=t, ts=start_date + timedelta(seconds=t), distance_km=t / 274.6)

        first = refresh_field(self.athlete, "threshold_pace")
        second = refresh_field(self.athlete, "threshold_pace")

        self.assertTrue(first)
        self.assertFalse(second)
        entries = ThresholdHistory.objects.filter(athlete=self.athlete, field="threshold_pace")
        self.assertEqual(entries.count(), 1)
        self.assertEqual(entries.get().value_pace, "4:35")


class BestEffortRecomputeJobViewTests(TestCase):
    """The recompute endpoint runs via a Celery job + polling, not a synchronous
    StreamingHttpResponse (see athletes/tasks.py's run_best_effort_recompute) - a full
    account can take longer than gunicorn's sync-worker timeout otherwise. Under
    CELERY_TASK_ALWAYS_EAGER (settings_test.py), .delay() runs synchronously, so the job
    is already terminal by the time the POST response returns - these tests exercise the
    real end-to-end path (view -> task -> DB), not a mocked one."""

    def setUp(self):
        # ftp is required: _update_power_best_efforts only runs for cycling_power when
        # athlete.ftp is set (see uploads/processing.py's compute_kind_best_efforts).
        self.athlete = User.objects.create_user(email="ber-athlete@example.cc", password="x", name="Athlete", ftp=250)
        self.outsider = User.objects.create_user(email="ber-outsider@example.cc", password="x", name="Outsider")

        # A full hour, matching RecomputeAthleteTssViewTests' convention - the shortest
        # cycling_power window is 5s, but fewer than ~300+ continuous seconds risks missing
        # the 5min window by an off-by-one on t's span rather than testing anything real.
        self.activity = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Ride", start_date=timezone.now(), moving_time=3600
        )
        for t in range(3600):
            Record.objects.create(
                activity=self.activity, t=t, ts=self.activity.start_date + timedelta(seconds=t), power=250
            )

    def test_start_returns_202_and_the_job_completes_synchronously_under_eager_mode(self):
        response = _bearer_client(self.athlete).post(f"/v1/athletes/{self.athlete.id}/best-efforts/recompute")

        self.assertEqual(response.status_code, 202)
        body = response.json()
        self.assertEqual(body["object"], "best_effort_recompute_job")
        self.assertIn("Location", response.headers)

        job = BestEffortRecomputeJob.objects.get(pk=body["id"])
        self.assertEqual(job.status, "ready")
        self.assertEqual(job.processed_items, 1)
        self.assertEqual(job.total_items, 1)
        self.assertIsNotNone(job.completed_at)
        self.assertTrue(BestEffort.objects.filter(athlete=self.athlete, activity=self.activity).exists())

    def test_polling_the_job_returns_its_current_state(self):
        start = _bearer_client(self.athlete).post(f"/v1/athletes/{self.athlete.id}/best-efforts/recompute")
        job_id = start.json()["id"]

        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/best-efforts/recompute/{job_id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ready")
        # Terminal jobs don't ask the poller to keep going.
        self.assertNotIn("Retry-After", response.headers)

    def test_kind_scopes_which_activities_and_best_efforts_get_recomputed(self):
        run = Activity.objects.create(
            athlete=self.athlete, sport="run", name="Run", start_date=timezone.now(), moving_time=3600
        )
        for t in range(3600):
            Record.objects.create(activity=run, t=t, ts=run.start_date + timedelta(seconds=t), heartrate=150)

        response = _bearer_client(self.athlete).post(
            f"/v1/athletes/{self.athlete.id}/best-efforts/recompute?kind=cycling_power"
        )
        job = BestEffortRecomputeJob.objects.get(pk=response.json()["id"])

        self.assertEqual(job.kind, "cycling_power")
        self.assertEqual(job.total_items, 1)  # only the bike activity, not the run
        self.assertTrue(BestEffort.objects.filter(athlete=self.athlete, kind="cycling_power").exists())
        self.assertFalse(BestEffort.objects.filter(athlete=self.athlete, kind="running_hr").exists())

    def test_invalid_kind_400(self):
        response = _bearer_client(self.athlete).post(
            f"/v1/athletes/{self.athlete.id}/best-efforts/recompute?kind=not-a-real-kind"
        )
        self.assertEqual(response.status_code, 400)

    def test_outsider_cannot_start_or_poll(self):
        start = _bearer_client(self.outsider).post(f"/v1/athletes/{self.athlete.id}/best-efforts/recompute")
        self.assertEqual(start.status_code, 403)

        job = BestEffortRecomputeJob.objects.create(athlete=self.athlete)
        poll = _bearer_client(self.outsider).get(f"/v1/athletes/{self.athlete.id}/best-efforts/recompute/{job.id}")
        self.assertEqual(poll.status_code, 403)


class RunningPowerSourceRecomputeJobViewTests(TestCase):
    """Issue #503 (phase 2): mirrors BestEffortRecomputeJobViewTests' own structure exactly -
    same Celery job + polling shape, same CELERY_TASK_ALWAYS_EAGER reasoning (see that class's
    own docstring). Exercises the real end-to-end path (view -> task -> DB), not a mocked one."""

    def setUp(self):
        self.athlete = User.objects.create_user(
            email="rpr-athlete@example.cc", password="x", name="Athlete", running_power_source="native"
        )
        self.outsider = User.objects.create_user(email="rpr-outsider@example.cc", password="x", name="Outsider")
        self.start = datetime(2026, 6, 1, 18, 0, 0, tzinfo=UTC)

    def _run_activity(self, name, power_source):
        activity = Activity.objects.create(
            athlete=self.athlete,
            sport="run",
            name=name,
            start_date=self.start,
            moving_time=5,
            power_source=power_source,
        )
        for t in range(5):
            Record.objects.create(activity=activity, t=t, ts=self.start + timedelta(seconds=t), power=200)
        return activity

    def test_start_returns_202_and_swaps_every_mismatched_run_with_a_stored_alternate(self):
        from activities.activity_source_service import create_parse_time_running_power_source
        from activities.models import ActivitySource

        mismatched_with_alternate = self._run_activity("Run A", "stryd")
        create_parse_time_running_power_source(
            mismatched_with_alternate, [0, 1, 2, 3, 4], [250, 251, 252, 253, 254], "native"
        )
        mismatched_without_alternate = self._run_activity("Run B", "stryd")
        already_matching = self._run_activity("Run C", "native")

        response = _bearer_client(self.athlete).post(f"/v1/athletes/{self.athlete.id}/running-power-source/recompute")

        self.assertEqual(response.status_code, 202)
        body = response.json()
        self.assertEqual(body["object"], "running_power_source_recompute_job")
        self.assertIn("Location", response.headers)

        job = RunningPowerSourceRecomputeJob.objects.get(pk=body["id"])
        self.assertEqual(job.status, "ready")
        self.assertEqual(job.swapped_items, 1)
        self.assertEqual(job.skipped_items, 1)
        self.assertIsNotNone(job.completed_at)

        mismatched_with_alternate.refresh_from_db()
        self.assertEqual(mismatched_with_alternate.power_source, "native")
        self.assertEqual([r.power for r in mismatched_with_alternate.records.order_by("t")], [250, 251, 252, 253, 254])
        # The original stryd primary was snapshotted, tagged with its own kind.
        stryd_snapshot = ActivitySource.objects.exclude(
            pk=ActivitySource.objects.get(activity=mismatched_with_alternate, source_kind="native").pk
        ).get(activity=mismatched_with_alternate)
        self.assertEqual(stryd_snapshot.source_kind, "stryd")

        mismatched_without_alternate.refresh_from_db()
        self.assertEqual(mismatched_without_alternate.power_source, "stryd")  # untouched - nothing to swap to

        already_matching.refresh_from_db()
        self.assertEqual(already_matching.power_source, "native")  # untouched - never a candidate

    def test_polling_the_job_returns_its_current_state(self):
        start = _bearer_client(self.athlete).post(f"/v1/athletes/{self.athlete.id}/running-power-source/recompute")
        job_id = start.json()["id"]

        response = _bearer_client(self.athlete).get(
            f"/v1/athletes/{self.athlete.id}/running-power-source/recompute/{job_id}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ready")
        self.assertEqual(response.json()["swapped_items"], 0)
        self.assertNotIn("Retry-After", response.headers)

    def test_outsider_cannot_start_or_poll(self):
        start = _bearer_client(self.outsider).post(f"/v1/athletes/{self.athlete.id}/running-power-source/recompute")
        self.assertEqual(start.status_code, 403)

        job = RunningPowerSourceRecomputeJob.objects.create(athlete=self.athlete)
        poll = _bearer_client(self.outsider).get(
            f"/v1/athletes/{self.athlete.id}/running-power-source/recompute/{job.id}"
        )
        self.assertEqual(poll.status_code, 403)


class ThresholdSuggestionAlgorithmTests(TestCase):
    """rejected_candidates/upcoming_drop (threshold_history.py) - the Threshold suggestions
    feature's pure detection functions, tested independently of the API/caching layer (see
    ThresholdSuggestionApiTests for that). Default threshold_window_days=112,
    threshold_sanity_pct=30, threshold_warning_days=21 unless a test overrides them."""

    def setUp(self):
        self.athlete = User.objects.create_user(
            email="threshold-suggestions@example.cc", password="x", name="Athlete", ftp=200
        )

    def _at_7am(self, d: date) -> datetime:
        """A plain `date` + timedelta(seconds=...) silently drops the sub-day component (date
        arithmetic only honours timedelta.days) - every record in a loop would collide on the
        same midnight `ts`. Converts to a real datetime first, matching this class's other
        activities' own 7am-UTC start time."""
        return datetime(d.year, d.month, d.day, 7, 0, tzinfo=UTC)

    def _make_power_activity(self, sport, start_date, power, duration_seconds=1200, name="Ride"):
        activity = Activity.objects.create(
            athlete=self.athlete, sport=sport, name=name, start_date=start_date, moving_time=duration_seconds
        )
        for t in range(duration_seconds):
            Record.objects.create(activity=activity, t=t, ts=start_date + timedelta(seconds=t), power=power)
        return activity

    def _make_pace_activity(self, start_date, pace_seconds_per_km, duration_seconds=3600, name="Run"):
        activity = Activity.objects.create(
            athlete=self.athlete, sport="run", name=name, start_date=start_date, moving_time=duration_seconds
        )
        for t in range(duration_seconds + 1):
            Record.objects.create(
                activity=activity, t=t, ts=start_date + timedelta(seconds=t), distance_km=t / pace_seconds_per_km
            )
        return activity

    def _ledger_entry(self, field, value_numeric=None, value_pace="", effective_from=None, current_from=None):
        effective_from = effective_from or date(2026, 1, 1)
        return ThresholdHistory.objects.create(
            athlete=self.athlete,
            field=field,
            value_numeric=value_numeric,
            value_pace=value_pace,
            effective_from=effective_from,
            current_from=current_from or effective_from,
        )

    # --- rejected_candidates ---

    def test_rejected_candidates_only_upward_outliers(self):
        # ftp=200, sanity 30% -> band is 140-260. A 20-min power of 500W implies ~475 (way above
        # band, an improvement) - rejected and surfaced. A 20-min power of 50W implies ~47 (way
        # below band, a corrupt-low reading, not "maybe you're fitter") - rejected but NOT
        # surfaced as a suggestion.
        high = self._make_power_activity("bike", datetime(2026, 5, 1, 7, 0, tzinfo=UTC), power=500)
        self._make_power_activity("bike", datetime(2026, 5, 15, 7, 0, tzinfo=UTC), power=50)

        candidates = rejected_candidates(self.athlete, "ftp", as_of=date(2026, 6, 1))

        self.assertEqual([c.activity_id for c in candidates], [high.id])

    def test_rejected_candidates_best_first(self):
        weaker = self._make_power_activity("bike", datetime(2026, 5, 1, 7, 0, tzinfo=UTC), power=500)
        stronger = self._make_power_activity("bike", datetime(2026, 5, 15, 7, 0, tzinfo=UTC), power=550)

        candidates = rejected_candidates(self.athlete, "ftp", as_of=date(2026, 6, 1))

        self.assertEqual([c.activity_id for c in candidates], [stronger.id, weaker.id])

    def test_rejected_candidates_excludes_a_duplicate_marked_activity(self):
        high = self._make_power_activity("bike", datetime(2026, 5, 1, 7, 0, tzinfo=UTC), power=500)
        duplicate = self._make_power_activity("bike", datetime(2026, 5, 15, 7, 0, tzinfo=UTC), power=550)
        duplicate.primary_activity = high
        duplicate.save(update_fields=["primary_activity"])

        candidates = rejected_candidates(self.athlete, "ftp", as_of=date(2026, 6, 1))

        self.assertEqual([c.activity_id for c in candidates], [high.id])

    def test_rejected_candidates_excludes_an_accepted_one(self):
        activity = self._make_power_activity("bike", datetime(2026, 5, 1, 7, 0, tzinfo=UTC), power=500)
        AcceptedThresholdCandidate.objects.create(athlete=self.athlete, field="ftp", activity=activity)

        candidates = rejected_candidates(self.athlete, "ftp", as_of=date(2026, 6, 1))

        self.assertEqual(candidates, [])

    def test_accepted_candidate_survives_rebuild_history_stream(self):
        activity = self._make_power_activity("bike", datetime(2026, 5, 1, 7, 0, tzinfo=UTC), power=500)
        AcceptedThresholdCandidate.objects.create(athlete=self.athlete, field="ftp", activity=activity)

        list(rebuild_history_stream(self.athlete, "ftp"))

        entry = ThresholdHistory.objects.get(athlete=self.athlete, field="ftp")
        self.assertEqual(entry.source_activity_id, activity.id)
        self.assertEqual(entry.value_numeric, round(0.95 * 500))

    def test_rejected_candidates_pace_lower_is_better(self):
        self.athlete.threshold_pace = "5:00"
        self.athlete.save(update_fields=["threshold_pace"])
        # 30% sanity band around 300s/km is ~210-390s/km. 150s/km (2:30/km) is a huge PR -
        # rejected but an upward (faster) outlier, so it's surfaced. 500s/km (8:20/km) is
        # corrupt-slow - rejected, and correctly NOT surfaced.
        faster = self._make_pace_activity(datetime(2026, 5, 1, 7, 0, tzinfo=UTC), pace_seconds_per_km=150)
        self._make_pace_activity(datetime(2026, 5, 15, 7, 0, tzinfo=UTC), pace_seconds_per_km=500)

        candidates = rejected_candidates(self.athlete, "threshold_pace", as_of=date(2026, 6, 1))

        self.assertEqual([c.activity_id for c in candidates], [faster.id])

    # --- upcoming_drop ---

    def test_upcoming_drop_shown_exactly_at_the_lead_boundary(self):
        today = date(2026, 6, 1)
        lead = warning_lead_days(self.athlete)  # 21, default window=112 >= 84
        effective_from = today - timedelta(days=self.athlete.threshold_window_days + 1 - lead)
        self._ledger_entry("ftp", value_numeric=250, effective_from=effective_from)

        result = upcoming_drop(self.athlete, "ftp", today=today)

        self.assertIsNotNone(result)
        self.assertEqual(result["days_left"], lead)

    def test_upcoming_drop_hidden_one_day_past_the_lead_boundary(self):
        today = date(2026, 6, 1)
        lead = warning_lead_days(self.athlete)
        effective_from = today - timedelta(days=self.athlete.threshold_window_days + 1 - (lead + 1))
        self._ledger_entry("ftp", value_numeric=250, effective_from=effective_from)

        result = upcoming_drop(self.athlete, "ftp", today=today)

        self.assertIsNone(result)

    def test_warning_lead_days_scales_down_for_a_short_window(self):
        self.athlete.threshold_window_days = 56  # < 84
        self.athlete.threshold_warning_days = 21
        self.athlete.save(update_fields=["threshold_window_days", "threshold_warning_days"])

        self.assertEqual(warning_lead_days(self.athlete), 14)  # 56 // 4, not the raw 21 setting

    def test_upcoming_drop_off_setting_suppresses_everything(self):
        self.athlete.threshold_warning_days = 0
        self.athlete.save(update_fields=["threshold_warning_days"])
        today = date(2026, 6, 1)
        self._ledger_entry("ftp", value_numeric=250, effective_from=today - timedelta(days=1))

        self.assertIsNone(upcoming_drop(self.athlete, "ftp", today=today))

    def test_upcoming_drop_suppressed_for_a_small_drop(self):
        today = date(2026, 6, 1)
        lead = warning_lead_days(self.athlete)
        effective_from = today - timedelta(days=self.athlete.threshold_window_days + 1 - lead)
        self.athlete.ftp = 250
        self.athlete.save(update_fields=["ftp"])
        self._ledger_entry("ftp", value_numeric=250, effective_from=effective_from)
        # Successor implies ~247 (within the sanity band of 250) - a ~1.2%/3W drop, under both
        # the 2% and 5W small-drop thresholds.
        self._make_power_activity("bike", self._at_7am(effective_from + timedelta(days=5)), power=round(247 / 0.95))

        result = upcoming_drop(self.athlete, "ftp", today=today)

        self.assertIsNone(result)

    def test_upcoming_drop_suppressed_for_a_near_match_in_the_last_14_days(self):
        # current=1000 (an unrealistic magnitude, chosen to cleanly separate rule 1's percent-
        # AND-absolute small-drop threshold from rule 2's percent-only near-match threshold): a
        # 15W/1.5% gap fails rule 1 (15W is not < the 5W absolute floor) but passes rule 2
        # (near-match only checks <=2%), isolating which rule actually suppresses it.
        today = date(2026, 6, 1)
        lead = warning_lead_days(self.athlete)
        effective_from = today - timedelta(days=self.athlete.threshold_window_days + 1 - lead)
        self.athlete.ftp = 1000
        self.athlete.save(update_fields=["ftp"])
        self._ledger_entry("ftp", value_numeric=1000, effective_from=effective_from)
        self._make_power_activity("bike", self._at_7am(today - timedelta(days=2)), power=round(985 / 0.95))

        result = upcoming_drop(self.athlete, "ftp", today=today)

        self.assertIsNone(result)

    def test_upcoming_drop_near_match_rule_ignores_a_duplicate_marked_activity(self):
        # Same setup as the near-match test above, but the near-match activity is marked as a
        # duplicate of another activity - it must no longer suppress the warning (issue #498).
        today = date(2026, 6, 1)
        lead = warning_lead_days(self.athlete)
        effective_from = today - timedelta(days=self.athlete.threshold_window_days + 1 - lead)
        self.athlete.ftp = 1000
        self.athlete.save(update_fields=["ftp"])
        self._ledger_entry("ftp", value_numeric=1000, effective_from=effective_from)
        primary = self._make_power_activity("bike", self._at_7am(today - timedelta(days=30)), power=600)
        near_match = self._make_power_activity("bike", self._at_7am(today - timedelta(days=2)), power=round(985 / 0.95))
        near_match.primary_activity = primary
        near_match.save(update_fields=["primary_activity"])

        result = upcoming_drop(self.athlete, "ftp", today=today)

        self.assertIsNotNone(result)

    def test_upcoming_drop_pace_small_drop_uses_the_pace_specific_threshold(self):
        today = date(2026, 6, 1)
        lead = warning_lead_days(self.athlete)
        effective_from = today - timedelta(days=self.athlete.threshold_window_days + 1 - lead)
        self.athlete.threshold_pace = "5:00"  # 300s/km
        self.athlete.save(update_fields=["threshold_pace"])
        self._ledger_entry("threshold_pace", value_pace="5:00", effective_from=effective_from)
        # A 2-second/km slip (0.67%) - under both the 2% and 3s pace-specific small-drop
        # thresholds (pace uses 3s, not power fields' 5W).
        self._make_pace_activity(self._at_7am(effective_from + timedelta(days=5)), pace_seconds_per_km=302)

        result = upcoming_drop(self.athlete, "threshold_pace", today=today)

        self.assertIsNone(result)

    def test_upcoming_drop_shows_race_will_refresh_when_a_race_is_booked(self):
        today = date(2026, 6, 1)
        lead = warning_lead_days(self.athlete)
        effective_from = today - timedelta(days=self.athlete.threshold_window_days + 1 - lead)
        self._ledger_entry("critical_run_power", value_numeric=250, effective_from=effective_from)
        race = Race.objects.create(athlete=self.athlete, name="Local 10K", date=today + timedelta(days=5), sport="run")

        result = upcoming_drop(self.athlete, "critical_run_power", today=today)

        self.assertEqual(result["kind"], "race_will_refresh")
        self.assertEqual(result["race"].id, race.id)

    def test_upcoming_drop_has_null_target_value_when_there_is_no_successor(self):
        today = date(2026, 6, 1)
        lead = warning_lead_days(self.athlete)
        effective_from = today - timedelta(days=self.athlete.threshold_window_days + 1 - lead)
        self._ledger_entry("ftp", value_numeric=250, effective_from=effective_from)

        result = upcoming_drop(self.athlete, "ftp", today=today)

        self.assertEqual(result["kind"], "upcoming_drop")
        self.assertIsNone(result["target_value"])
        self.assertFalse(result["decays"])

    def test_upcoming_drop_is_decay_aware_and_never_goes_stale(self):
        # Decay is on; zero activities, so the math is fully deterministic (same reasoning as
        # DecayObjectSummaryTests in views.py, PR #565): decay_load_ratio -> 1.0 (load_at_anchor
        # < 1), current_window_value -> None -> decay_target's "no successor" branch, where the
        # ratio sets the amplitude (issue #732): anchor * (1 - min_pct/100) = 250 * 0.96 = 240 -
        # never None, unlike the decay-off case above.
        today = date(2026, 6, 1)
        lead = warning_lead_days(self.athlete)
        effective_from = today - timedelta(days=self.athlete.threshold_window_days + 1 - lead)
        self.athlete.ftp = 250
        self.athlete.threshold_decay_enabled = True
        self.athlete.threshold_decay_min_pct = 4
        self.athlete.threshold_decay_max_pct = 12
        self.athlete.save(
            update_fields=["ftp", "threshold_decay_enabled", "threshold_decay_min_pct", "threshold_decay_max_pct"]
        )
        self._ledger_entry("ftp", value_numeric=250, effective_from=effective_from)

        result = upcoming_drop(self.athlete, "ftp", today=today)

        self.assertEqual(result["kind"], "upcoming_drop")
        self.assertTrue(result["decays"])
        self.assertEqual(result["target_value"], 240)

    def test_upcoming_drop_falls_back_to_successor_when_the_anchor_row_has_no_value(self):
        # A corrupt row (shouldn't happen - the ledger's own invariant guarantees exactly one of
        # value_numeric/value_pace is set for its own field) must not crash decay_target's
        # effort conversion - falls back to the plain successor instead, same as decay-off.
        # decays must also be False here: no decay-aware target was actually computed, so the
        # frontend must not render the "starts easing... towards about" wording with a null
        # proposed value.
        today = date(2026, 6, 1)
        lead = warning_lead_days(self.athlete)
        effective_from = today - timedelta(days=self.athlete.threshold_window_days + 1 - lead)
        self.athlete.threshold_decay_enabled = True
        self.athlete.save(update_fields=["threshold_decay_enabled"])
        self._ledger_entry("ftp", effective_from=effective_from)  # value_numeric left unset

        result = upcoming_drop(self.athlete, "ftp", today=today)

        self.assertEqual(result["kind"], "upcoming_drop")
        self.assertFalse(result["decays"])
        self.assertIsNone(result["target_value"])


class ThresholdSuggestionApiTests(TestCase):
    """GET/accept/dismiss .../threshold-suggestions - the caching/formatting/dismissal-keying
    layer (threshold_suggestions.py) on top of ThresholdSuggestionAlgorithmTests' pure detection
    functions."""

    def setUp(self):
        self.athlete = User.objects.create_user(
            email="threshold-suggestions-api@example.cc", password="x", name="Athlete", ftp=200
        )
        self.outsider = User.objects.create_user(
            email="threshold-suggestions-outsider@example.cc", password="x", name="Outsider"
        )

    def _make_power_activity(self, sport, start_date, power, duration_seconds=1200, name="Ride"):
        activity = Activity.objects.create(
            athlete=self.athlete, sport=sport, name=name, start_date=start_date, moving_time=duration_seconds
        )
        for t in range(duration_seconds):
            Record.objects.create(activity=activity, t=t, ts=start_date + timedelta(seconds=t), power=power)
        return activity

    def _check_deleted_suggestion(self, *, delete_all):
        from athletes.threshold_suggestions import list_suggestions

        ride = self._make_power_activity("bike", datetime.now(UTC) - timedelta(days=5), 500)
        key = f"ftp:rejected:{ride.id}"
        self.assertIn(key, [item["id"] for item in list_suggestions(self.athlete)])

        path = "/v1/activities" if delete_all else f"/v1/activities/{ride.id}"
        with self.captureOnCommitCallbacks(execute=True):
            response = _bearer_client(self.athlete).delete(path)
            self.assertEqual(response.status_code, 204)
            self.assertIn(key, [item["id"] for item in list_suggestions(self.athlete)])
        self.assertNotIn(key, [item["id"] for item in list_suggestions(self.athlete)])

    def test_delete_refreshes_cached_suggestions(self):
        self._check_deleted_suggestion(delete_all=False)

    def test_delete_all_refreshes_cached_suggestions(self):
        self._check_deleted_suggestion(delete_all=True)

    def test_duplicate_changes_refresh_cached_suggestions(self):
        from activities.views import mark_duplicate, unmark_duplicate
        from athletes.threshold_history import recompute_for_activity
        from athletes.threshold_suggestions import list_suggestions

        start = datetime.now(UTC) - timedelta(days=5)
        # Replay needs a ledger reference to reject the outlier again on unmark.
        recompute_for_activity(self._make_power_activity("bike", start - timedelta(days=1), 210))
        primary = self._make_power_activity("bike", start, 200, 60)
        ride = self._make_power_activity("bike", start, 500)
        key = f"ftp:rejected:{ride.id}"

        def ids():
            self.athlete.refresh_from_db()
            return [item["id"] for item in list_suggestions(self.athlete)]

        self.assertIn(key, ids())
        with self.captureOnCommitCallbacks(execute=True):
            mark_duplicate(ride.id, primary.id)
        self.assertNotIn(key, ids())
        with self.captureOnCommitCallbacks(execute=True):
            unmark_duplicate(ride.id)
        self.assertIn(key, ids())

    def test_outsider_forbidden(self):
        response = _bearer_client(self.outsider).get(f"/v1/athletes/{self.athlete.id}/threshold-suggestions")
        self.assertEqual(response.status_code, 403)

    def test_upcoming_drop_suggestion_is_decay_aware(self):
        # upcoming_drop is called with no `today` override here (defaults to the real
        # date.today()), unlike the pure-function tests in ThresholdSuggestionAlgorithmTests -
        # the fixture dates must be relative to the real clock, not fixed 2026 calendar dates.
        today = date.today()
        lead = warning_lead_days(self.athlete)
        effective_from = today - timedelta(days=self.athlete.threshold_window_days + 1 - lead)
        self.athlete.ftp = 250
        self.athlete.threshold_decay_enabled = True
        self.athlete.threshold_decay_min_pct = 4
        self.athlete.threshold_decay_max_pct = 12
        self.athlete.save(
            update_fields=["ftp", "threshold_decay_enabled", "threshold_decay_min_pct", "threshold_decay_max_pct"]
        )
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=250,
            effective_from=effective_from,
            current_from=effective_from,
        )

        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/threshold-suggestions")

        upcoming = next(s for s in response.json()["data"] if s["kind"] == "upcoming_drop")
        self.assertTrue(upcoming["decays"])
        self.assertEqual(upcoming["proposed"], 240)  # no successor, no load: 250 * (1 - 0.04)

    def test_accept_records_a_real_ledger_entry_and_updates_the_profile(self):
        early = self._make_power_activity("bike", timezone.now() - timedelta(days=10), 200, 60)
        activity = self._make_power_activity("bike", timezone.now() - timedelta(days=5), power=500)
        suggestion_id = f"ftp:rejected:{activity.id}"

        response = _bearer_client(self.athlete).post(
            f"/v1/athletes/{self.athlete.id}/threshold-suggestions/{suggestion_id}/accept"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["value"], round(0.95 * 500))
        early.refresh_from_db()
        self.assertEqual(early.intensity, 0.421)
        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.ftp, round(0.95 * 500))
        self.assertTrue(
            AcceptedThresholdCandidate.objects.filter(athlete=self.athlete, field="ftp", activity=activity).exists()
        )

    def test_accepted_no_longer_appears_as_a_suggestion(self):
        activity = self._make_power_activity("bike", timezone.now() - timedelta(days=5), power=500)
        suggestion_id = f"ftp:rejected:{activity.id}"
        client = _bearer_client(self.athlete)
        client.post(f"/v1/athletes/{self.athlete.id}/threshold-suggestions/{suggestion_id}/accept")

        response = client.get(f"/v1/athletes/{self.athlete.id}/threshold-suggestions")

        self.assertEqual(response.json()["data"], [])

    def test_undo_accept_reverts_the_override(self):
        self._check_undo_accept()

    def test_undo_accept_with_decay_restores_earlier_ratings(self):
        self.athlete.threshold_decay_enabled = True
        self.athlete.save(update_fields=["threshold_decay_enabled"])
        self._check_undo_accept()

    def _check_undo_accept(self):
        early = self._make_power_activity("bike", timezone.now() - timedelta(days=70), 200, 60)
        early.moving_time = 3600
        early.save(update_fields=["moving_time"])
        # A realistic prior entry, not just a bare profile value with no backing ledger row - so
        # undo has something genuine to fall back to (an athlete with no ledger history at all
        # has no reference to sanity-check against either way, matching current_window_value's
        # own "first-ever value" convention - this test is about the *normal* case).
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            kind="manual",
            value_numeric=200,
            effective_from=date.today() - timedelta(days=60),
            current_from=date.today() - timedelta(days=60),
        )
        activity = self._make_power_activity("bike", timezone.now() - timedelta(days=5), power=500)
        suggestion_id = f"ftp:rejected:{activity.id}"
        client = _bearer_client(self.athlete)
        client.post(f"/v1/athletes/{self.athlete.id}/threshold-suggestions/{suggestion_id}/accept")

        early.refresh_from_db()
        self.assertEqual((early.tss, early.intensity), (18, 0.421))

        response = client.delete(f"/v1/athletes/{self.athlete.id}/threshold-suggestions/{suggestion_id}/accept")
        early.refresh_from_db()
        self.assertEqual((early.tss, early.intensity), (0, None))

        self.assertEqual(response.status_code, 204)
        self.assertFalse(
            AcceptedThresholdCandidate.objects.filter(athlete=self.athlete, field="ftp", activity=activity).exists()
        )
        self.athlete.refresh_from_db()
        self.assertEqual(self.athlete.ftp, 200)  # back to the prior ledger value, not left at the undone 475

    def test_dismiss_removes_it_from_the_list(self):
        activity = self._make_power_activity("bike", timezone.now() - timedelta(days=5), power=500)
        suggestion_id = f"ftp:rejected:{activity.id}"
        client = _bearer_client(self.athlete)

        response = client.post(f"/v1/athletes/{self.athlete.id}/threshold-suggestions/{suggestion_id}/dismiss")
        self.assertEqual(response.status_code, 204)

        listed = client.get(f"/v1/athletes/{self.athlete.id}/threshold-suggestions")
        self.assertEqual(listed.json()["data"], [])

    def test_undo_dismiss_brings_it_back(self):
        activity = self._make_power_activity("bike", timezone.now() - timedelta(days=5), power=500)
        suggestion_id = f"ftp:rejected:{activity.id}"
        client = _bearer_client(self.athlete)
        client.post(f"/v1/athletes/{self.athlete.id}/threshold-suggestions/{suggestion_id}/dismiss")

        response = client.delete(f"/v1/athletes/{self.athlete.id}/threshold-suggestions/{suggestion_id}/dismiss")

        self.assertEqual(response.status_code, 204)
        listed = client.get(f"/v1/athletes/{self.athlete.id}/threshold-suggestions")
        self.assertEqual(len(listed.json()["data"]), 1)

    def test_list_is_cached_until_explicitly_invalidated(self):
        client = _bearer_client(self.athlete)
        first = client.get(f"/v1/athletes/{self.athlete.id}/threshold-suggestions")
        self.assertEqual(first.json()["data"], [])

        self._make_power_activity("bike", timezone.now() - timedelta(days=5), power=500)
        still_cached = client.get(f"/v1/athletes/{self.athlete.id}/threshold-suggestions")
        self.assertEqual(still_cached.json()["data"], [])  # the new activity alone doesn't bust the cache

        threshold_suggestions.invalidate(self.athlete.id)
        after_invalidate = client.get(f"/v1/athletes/{self.athlete.id}/threshold-suggestions")
        self.assertEqual(len(after_invalidate.json()["data"]), 1)

    def test_dismiss_keying_lets_a_new_occurrence_through(self):
        lead = warning_lead_days(self.athlete)
        # lead - 5, not lead exactly, so shifting the source by 1 day below still lands within
        # the lead window rather than crossing the boundary tested separately above.
        effective_from = (timezone.now() - timedelta(days=self.athlete.threshold_window_days + 1 - (lead - 5))).date()
        entry = ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=250,
            effective_from=effective_from,
            current_from=effective_from,
        )
        client = _bearer_client(self.athlete)
        first = client.get(f"/v1/athletes/{self.athlete.id}/threshold-suggestions")
        first_ftp = next(s for s in first.json()["data"] if s["field"] == "ftp")
        client.post(f"/v1/athletes/{self.athlete.id}/threshold-suggestions/{first_ftp['id']}/dismiss")

        after_dismiss = client.get(f"/v1/athletes/{self.athlete.id}/threshold-suggestions")
        self.assertEqual([s for s in after_dismiss.json()["data"] if s["field"] == "ftp"], [])

        # The source changes (e.g. a later ingest revealed a different current entry) - a
        # genuinely new expiry date means a new dismissal key, which the old dismissal doesn't
        # cover.
        entry.effective_from = effective_from + timedelta(days=1)
        entry.current_from = entry.effective_from
        entry.save(update_fields=["effective_from", "current_from"])
        threshold_suggestions.invalidate(self.athlete.id)

        after_change = client.get(f"/v1/athletes/{self.athlete.id}/threshold-suggestions")
        self.assertEqual(len([s for s in after_change.json()["data"] if s["field"] == "ftp"]), 1)


class AthleteDurabilityViewTests(TestCase):
    """GET /v1/athletes/{id}/durability - period/sport filtering, the rolling-average window,
    pct_of_fresh, and permissions. Activities/ActivityDurability rows are created directly with
    their decoupling_* fields already set (the computation itself is covered by
    uploads.tests.test_decoupling_durability) - this class is only about the endpoint's own
    filtering/aggregation."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="durability-athlete@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="durability-outsider@example.cc", password="x", name="Outsider")

    def _qualified_activity(
        self, sport, days_ago, decoupling_pct, hot=False, ef_first=1.5, ef_second=1.4, name="Session"
    ):
        start = timezone.now() - timedelta(days=days_ago)
        activity = Activity.objects.create(
            athlete=self.athlete,
            sport=sport,
            name=name,
            start_date=start,
            moving_time=4200,
            decoupling_pct=decoupling_pct,
            ef_first=ef_first,
            ef_second=ef_second,
            steady_seconds=3600,
            decoupling_qualified=True,
            decoupling_hot=hot,
            decoupling_avg_temp=28.0 if hot else 18.0,
            decoupling_halves=[
                {"start_s": 0, "end_s": 1799, "power": 200, "hr": 128, "ef": ef_first},
                {"start_s": 1800, "end_s": 3599, "power": 200, "hr": 131, "ef": ef_second},
            ],
        )
        return activity

    def test_outsider_forbidden(self):
        response = _bearer_client(self.outsider).get(f"/v1/athletes/{self.athlete.id}/durability")
        self.assertEqual(response.status_code, 403)

    def test_sport_filter_translates_bike_to_ride_and_excludes_run(self):
        self._qualified_activity("bike", 5, 4.0)
        self._qualified_activity("run", 5, 6.0)

        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/durability?sport=ride")
        body = response.json()
        self.assertEqual(len(body["sessions"]), 1)
        self.assertEqual(body["sessions"][0]["sport"], "ride")
        self.assertIn("ride", body["rolling"])
        self.assertNotIn("run", body["rolling"])

    def test_sport_all_combines_both(self):
        self._qualified_activity("bike", 5, 4.0)
        self._qualified_activity("run", 5, 6.0)

        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/durability?sport=all")
        body = response.json()
        self.assertEqual(len(body["sessions"]), 2)
        self.assertEqual(set(body["rolling"].keys()), {"ride", "run"})

    def test_period_filter_excludes_older_sessions(self):
        self._qualified_activity("bike", 10, 4.0, name="Recent")
        self._qualified_activity("bike", 200, 5.0, name="Old")

        response = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/durability?period=4w")
        names = [s["name"] for s in response.json()["sessions"]]
        self.assertEqual(names, ["Recent"])

        response_all = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/durability?period=all")
        names_all = [s["name"] for s in response_all.json()["sessions"]]
        self.assertEqual(set(names_all), {"Recent", "Old"})

    def test_rolling_average_is_a_trailing_28_day_mean(self):
        # Two sessions 10 days apart (both within each other's 28-day trailing window), then a
        # third 40 days after the second (outside its window) - its rolling point is itself
        # alone.
        self._qualified_activity("bike", 50, 10.0, name="A")
        self._qualified_activity("bike", 40, 6.0, name="B")
        self._qualified_activity("bike", 2, 2.0, name="C")

        body = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/durability?period=all").json()
        ride_rolling = body["rolling"]["ride"]
        self.assertEqual(len(ride_rolling), 3)
        self.assertEqual(ride_rolling[0]["decoupling_pct"], 10.0)
        # B's trailing window (B.date-28d, B.date] includes A (10 days earlier) too.
        self.assertEqual(ride_rolling[1]["decoupling_pct"], 8.0)
        # C is 38 days after B - outside B's/A's reach, and alone in its own window.
        self.assertEqual(ride_rolling[2]["decoupling_pct"], 2.0)

    def test_summary_last28_and_prev28(self):
        self._qualified_activity("bike", 10, 4.0)  # last28
        self._qualified_activity("bike", 40, 8.0)  # prev28

        body = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/durability?period=all").json()
        self.assertEqual(body["summary"]["count"], 2)
        self.assertEqual(body["summary"]["last28_avg"], 4.0)
        self.assertEqual(body["summary"]["prev28_avg"], 8.0)

    def test_summary_cool_avg_excludes_hot_sessions(self):
        self._qualified_activity("bike", 5, 4.0, hot=False)
        self._qualified_activity("bike", 6, 10.0, hot=True)

        body = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/durability?period=all").json()
        self.assertEqual(body["summary"]["last28_avg"], 7.0)
        self.assertEqual(body["summary"]["last28_cool_avg"], 4.0)

    def test_pct_of_fresh(self):
        activity = self._qualified_activity("bike", 5, 4.0)
        ActivityDurability.objects.create(
            activity=activity,
            athlete=self.athlete,
            sport="bike",
            basis="kj",
            threshold=0,
            window_s=1200,
            power=250,
            start_offset_s=0,
            activity_date=activity.start_date.date(),
        )
        ActivityDurability.objects.create(
            activity=activity,
            athlete=self.athlete,
            sport="bike",
            basis="kj",
            threshold=2000,
            window_s=1200,
            power=220,
            start_offset_s=1500,
            activity_date=activity.start_date.date(),
        )

        body = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/durability?period=all").json()
        cells = body["durability"]["ride"]["cells"]
        fresh_cell = next(c for c in cells if c["threshold"] == 0 and c["window_s"] == 1200)
        tired_cell = next(c for c in cells if c["threshold"] == 2000 and c["window_s"] == 1200)
        self.assertEqual(fresh_cell["power"], 250)
        self.assertEqual(fresh_cell["pct_of_fresh"], 100)
        self.assertEqual(tired_cell["power"], 220)
        self.assertEqual(tired_cell["pct_of_fresh"], round(220 / 250 * 100))

    def test_durability_cell_picks_the_best_across_multiple_activities(self):
        a1 = self._qualified_activity("bike", 10, 4.0, name="Lower")
        a2 = self._qualified_activity("bike", 5, 4.0, name="Higher")
        ActivityDurability.objects.create(
            activity=a1,
            athlete=self.athlete,
            sport="bike",
            basis="kj",
            threshold=1000,
            window_s=300,
            power=200,
            start_offset_s=0,
            activity_date=a1.start_date.date(),
        )
        ActivityDurability.objects.create(
            activity=a2,
            athlete=self.athlete,
            sport="bike",
            basis="kj",
            threshold=1000,
            window_s=300,
            power=240,
            start_offset_s=0,
            activity_date=a2.start_date.date(),
        )

        body = _bearer_client(self.athlete).get(f"/v1/athletes/{self.athlete.id}/durability?period=all").json()
        cell = next(c for c in body["durability"]["ride"]["cells"] if c["threshold"] == 1000 and c["window_s"] == 300)
        self.assertEqual(cell["power"], 240)
        self.assertEqual(cell["activity_name"], "Higher")


class SanityCorroborationReplayTests(TestCase):
    """Issue #631: corroborated upward outliers escape a junk-low sanity reference. Mirrors the
    Java ThresholdHistoryCalculatorTest's #631 section."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="threshold-631@example.cc", password="x", name="Athlete")

    def _set(self, **fields):
        for name, value in fields.items():
            setattr(self.athlete, name, value)
        self.athlete.save(update_fields=list(fields))

    def _ride(self, sport, day, power, duration_seconds=1200):
        start = datetime(day.year, day.month, day.day, 7, 0, tzinfo=UTC)
        activity = Activity.objects.create(
            athlete=self.athlete, sport=sport, name="Ride", start_date=start, moving_time=duration_seconds
        )
        Record.objects.bulk_create(
            Record(activity=activity, t=t, ts=start + timedelta(seconds=t), power=power)
            for t in range(duration_seconds)
        )
        return activity

    def _expired_manual_ftp(self, today):
        self._set(ftp=296)
        day = today - timedelta(days=168)
        ThresholdHistory.objects.create(
            athlete=self.athlete, field="ftp", kind="manual", effective_from=day, current_from=day, value_numeric=296
        )

    def test_equal_ftp_after_expiry_in_either_order(self):
        today = date.today()
        self._expired_manual_ftp(today)
        self._ride("bike", today - timedelta(days=121), 219)
        winner = self._ride("bike", today, 312)

        def check_replay():
            full = replay_full_history(self.athlete, "ftp")
            self.assertEqual([(e.activity_id, e.value) for e in full], [(winner.id, 296)])
            self.assertEqual(replay_from(self.athlete, "ftp", today), full)

        check_replay()
        short = self._ride("bike", today, 100, 60)
        for offset in (-1, 1):
            with self.subTest(offset=offset):
                short.start_date = winner.start_date + timedelta(seconds=offset)
                short.save(update_fields=["start_date"])
                check_replay()

    def test_equal_ftp_promotes_tied_ride_only_after_expiry(self):
        today = date.today()
        first = self._ride("bike", today - timedelta(days=120), 295)
        second = self._ride("bike", today - timedelta(days=70), 295)
        self._ride("bike", today, 100, 60)
        full = replay_full_history(self.athlete, "ftp")
        self.assertEqual(
            [(e.activity_id, e.current_from) for e in full], [(first.id, first.start_date.date()), (second.id, today)]
        )
        self.assertEqual(full[1].effective_from, second.start_date.date())
        self.assertEqual(replay_from(self.athlete, "ftp", today), full[1:])

    def _check_equal_ftp_renewal(self, refresh):
        today = date.today()
        self._expired_manual_ftp(today)
        self._ride("bike", today - timedelta(days=130), 100, 60)
        ride = self._ride("bike", today, 312)
        self.assertTrue(is_stale(self.athlete, "ftp"))
        if refresh:
            self.assertTrue(refresh_field(self.athlete, "ftp"))
        else:
            threshold_history.recompute_for_activity(ride)
        self.assertFalse(is_stale(self.athlete, "ftp"))
        threshold_history.recompute_for_activity(ride)
        self.assertFalse(refresh_field(self.athlete, "ftp"))
        rows = ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp", kind="measured")
        expected = [(ride.id, 296, today, today)]
        fields = ("source_activity_id", "value_numeric", "effective_from", "current_from")
        self.assertEqual(list(rows.values_list(*fields)), expected)
        list(rebuild_history_stream(self.athlete, "ftp"))
        self.assertEqual(list(rows.values_list(*fields)), expected)

    def test_equal_ftp_upload_replaces_expired_source(self):
        self._check_equal_ftp_renewal(False)

    def test_equal_ftp_refresh_replaces_expired_source(self):
        self._check_equal_ftp_renewal(True)

    def _upload(self, day, power):
        ride = self._ride("bike", date(2026, 1, day), power)
        threshold_history.recompute_for_activity(ride)
        return ride

    def _check_upload_tail(self, power, expected):
        probe = self._upload(25, power)
        start = probe.start_date.date()
        tail = [e for e in replay_full_history(self.athlete, "ftp") if e.current_from >= start]
        self.assertEqual([(e.activity_id, e.value) for e in tail], [(probe.id, expected)])
        self.assertEqual(replay_from(self.athlete, "ftp", start), tail)

    def test_window_scans_do_not_fetch_the_athlete_per_activity(self):
        from athletes.threshold_decay_recompute import _gather_candidates

        self._set(ftp=250, threshold_window_days=20)
        today = date(2026, 1, 21)
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            kind="manual",
            value_numeric=250,
            effective_from=date(2026, 1, 1),
            current_from=date(2026, 1, 1),
        )
        for day in (19, 20, 21):
            self._ride("bike", date(2026, 1, day), 200, 1)

        for scan, dates in (
            (current_window_value, (today,)),
            (_gather_candidates, (today, today)),
            (threshold_history.rejected_candidates, (today,)),
            (threshold_history.candidate_statuses, (today - timedelta(days=2), today)),
            (threshold_history.upcoming_drop, (today,)),
        ):
            with self.subTest(scan=scan.__name__), CaptureQueriesContext(connection) as queries:
                scan(self.athlete, "ftp", *dates)
                sql = [q["sql"] for q in queries]
                self.assertTrue(any(f'FROM "{Record._meta.db_table}"' in q for q in sql))
                self.assertFalse(any(f'FROM "{User._meta.db_table}"' in q for q in sql))

    def test_window_counts_final_sample_after_clock_jump(self):
        from athletes.threshold_decay_recompute import _gather_candidates

        day = date(2026, 1, 1)
        ride = self._ride("bike", day, 200, 1199)
        Record.objects.create(activity=ride, t=1199, ts=ride.start_date + timedelta(hours=49), power=200)
        candidate = current_window_value(self.athlete, "ftp", day)
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.implied_value, 190)
        statuses = threshold_history.candidate_statuses(self.athlete, "ftp", day, day)
        self.assertEqual([s.implied_value for s in statuses], [190])
        decay = _gather_candidates(self.athlete, "ftp", day, day)
        self.assertEqual([c.implied_value for c in decay], [190])
        self._set(ftp=74)
        rejected = threshold_history.rejected_candidates(self.athlete, "ftp", day)
        self.assertEqual([c.activity_id for c in rejected], [ride.id])

    def test_delete_multisport_parent_invalidates_later_winner(self):
        self._set(threshold_window_days=14)
        self._upload(1, 189)
        leg = self._upload(3, 242)
        parent = Activity.objects.create(
            athlete=self.athlete, sport="multisport", name="Triathlon", start_date=leg.start_date, moving_time=3600
        )
        leg.parent_activity = parent
        leg.save(update_fields=["parent_activity"])
        self._upload(5, 305)
        list(rebuild_history_stream(self.athlete, "ftp"))
        response = _bearer_client(self.athlete).delete(f"/v1/activities/{parent.id}")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Activity.objects.filter(pk=leg.id).exists())
        self._check_upload_tail(211, 200)

    def test_delete_invalidates_later_winner(self):
        self._set(threshold_window_days=14)
        self._upload(1, 189)
        middle = self._upload(3, 242)
        self._upload(5, 305)
        list(rebuild_history_stream(self.athlete, "ftp"))
        response = _bearer_client(self.athlete).delete(f"/v1/activities/{middle.id}")
        self.assertEqual(response.status_code, 204)
        self._check_upload_tail(211, 200)

    def test_accept_and_undo_invalidate_later_winners(self):
        self._set(threshold_window_days=14)
        today = date.today()
        first = self._ride("bike", today - timedelta(days=4), 189)
        rejected = self._ride("bike", today - timedelta(days=2), 316)
        self._ride("bike", today, 211)
        list(rebuild_history_stream(self.athlete, "ftp"))
        anchors = ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp", is_replay_anchor=True)
        self.assertEqual(anchors.count(), 2)
        self.assertIsNotNone(threshold_suggestions.accept(self.athlete, f"ftp:rejected:{rejected.id}"))
        self.assertEqual(anchors.get().source_activity_id, first.id)

        later = self._ride("bike", today + timedelta(days=1), 326)
        list(rebuild_history_stream(self.athlete, "ftp"))
        self.assertTrue(anchors.filter(source_activity=later).exists())
        threshold_suggestions.undo_accept(self.athlete, "ftp", rejected.id)
        self.assertEqual(anchors.get().source_activity_id, first.id)

    def test_upload_order_does_not_determine_replay_reference(self):
        self._set(threshold_window_days=14)
        self._upload(5, 316)  # 300 W wins on upload but fails against the earlier 180 W ride.
        self._upload(1, 189)
        self._check_upload_tail(205, 195)

    def test_upload_before_a_rebuilt_winner_invalidates_it(self):
        self._set(threshold_window_days=14)
        self._upload(5, 316)
        list(rebuild_history_stream(self.athlete, "ftp"))
        self._upload(1, 189)
        self._check_upload_tail(205, 195)

    def test_upload_winner_invalidated_by_a_backdated_correction(self):
        self._set(threshold_window_days=14)
        first = self._upload(1, 189)
        self._upload(5, 237)
        list(rebuild_history_stream(self.athlete, "ftp"))
        anchors = ThresholdHistory.objects.filter(athlete=self.athlete, field="ftp", is_replay_anchor=True)
        self.assertEqual(anchors.count(), 2)

        # The correction rules out the 225 W ride. Only the earlier 180 W winner is still safe.
        record_manual_value(self.athlete, "ftp", 130, effective_from=date(2026, 1, 3), as_of=date(2026, 1, 6))
        self.assertEqual(anchors.get().source_activity_id, first.id)
        self._check_upload_tail(158, 150)

    def test_upload_after_a_lower_manual_edit_does_not_determine_replay_reference(self):
        self._set(threshold_window_days=14)
        self._upload(1, 264)  # 251 W stays best in replay.
        edit = date(2026, 1, 2)
        record_manual_value(self.athlete, "ftp", 180, effective_from=edit, as_of=edit)
        self._upload(5, 237)  # 225 W wins against the upload profile.
        self._check_upload_tail(326, 310)

    def test_replay_escapes_a_junk_low_seed_once_efforts_corroborate(self):
        junk = self._ride("bike", date(2026, 1, 1), 62)  # 59
        self._ride("bike", date(2026, 3, 1), 200)  # 190, nothing agrees yet
        self._ride("bike", date(2026, 3, 10), 210)  # 200, one agrees
        third = self._ride("bike", date(2026, 3, 20), 220)  # 209, two agree
        test = self._ride("bike", date(2026, 4, 1), 260)  # 247, in band of 209

        entries = replay_full_history(self.athlete, "ftp")

        self.assertEqual([e.activity_id for e in entries], [junk.id, third.id, test.id])
        self.assertEqual(entries[1].value, 209)
        self.assertEqual(entries[2].value, 247)

    def test_replay_still_rejects_a_spike_only_one_other_effort_agrees_with(self):
        # Default 112-day window, so nothing here depends on an earlier spike ageing out.
        real = self._ride("bike", date(2026, 1, 1), 210)  # 200
        self._ride("bike", date(2026, 1, 5), 420)
        self._ride("bike", date(2026, 1, 7), 420)  # one agrees

        entries = replay_full_history(self.athlete, "ftp")

        self.assertEqual([e.activity_id for e in entries], [real.id])

    def test_a_self_corroborated_spike_is_reported_as_corroborated(self):
        # The known limit of corroboration: three readings from one faulty meter agree with each
        # other just as well as three real efforts. It can't be told apart here, so it must stay
        # visible: "corroborated", not "qualified", and so reviewable and excludable.
        self._set(ftp=200)
        first = self._ride("bike", date(2026, 1, 5), 420)  # 399
        second = self._ride("bike", date(2026, 1, 7), 420)
        third = self._ride("bike", date(2026, 1, 9), 420)

        statuses = candidate_statuses(self.athlete, "ftp", date(2026, 1, 1), date(2026, 1, 31))

        self.assertEqual(
            [(s.activity_id, s.status) for s in statuses],
            [(first.id, "rejected_sanity"), (second.id, "rejected_sanity"), (third.id, "corroborated")],
        )
        # It already counts, so it isn't also offered as a "rejected" suggestion to accept.
        rejected = rejected_candidates(self.athlete, "ftp", as_of=date(2026, 1, 31))
        self.assertEqual({c.activity_id for c in rejected}, {first.id, second.id})

    def test_replay_never_corroborates_agreeing_lows_below_a_stale_reference(self):
        self._set(threshold_window_days=10)
        real = self._ride("run", date(2026, 1, 1), 250, duration_seconds=3600)
        for day in (20, 21, 22):
            self._ride("run", date(2026, 1, day), 100, duration_seconds=3600)

        entries = replay_full_history(self.athlete, "critical_run_power")

        self.assertEqual([e.activity_id for e in entries], [real.id])

    def test_main_replays_batch_complete_streams_and_report_each_activity(self):
        start = date(2026, 1, 1)
        for i in range(19):
            self._ride("bike", start + timedelta(days=i), 0, duration_seconds=0)
        # The last sample of the first batch is needed for a 20-minute effort.
        ride = self._ride("bike", start + timedelta(days=19), 200, duration_seconds=1199)
        Record.objects.create(activity=ride, t=1199, ts=ride.start_date + timedelta(hours=49), power=200)
        self._ride("bike", start + timedelta(days=23), 180)

        full, partial = [], []
        for scan in (
            threshold_history._replay_full_history_into(self.athlete, "ftp", full),
            threshold_history._replay_from_into(self.athlete, "ftp", start + timedelta(days=10), partial),
        ):
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(list(scan), [(i, 21) for i in range(1, 22)])
            sql = [q["sql"] for q in queries]
            self.assertEqual(sum(f'FROM "{Record._meta.db_table}"' in q for q in sql), 2)
            self.assertFalse(any(f'FROM "{User._meta.db_table}"' in q for q in sql))

        self.assertEqual([entry.activity_id for entry in full], [ride.id])
        self.assertEqual(partial, full)

    def test_replay_from_counts_corroborators_from_before_the_scan_start(self):
        self._set(threshold_window_days=10)
        junk = self._ride("bike", date(2025, 12, 20), 62)  # 59
        empty = self._ride("bike", date(2026, 1, 4), 0, duration_seconds=0)
        r1 = self._ride("bike", date(2026, 1, 5), 200, duration_seconds=1199)
        # The final sample completes the 20-minute effort after a device clock jump.
        Record.objects.create(activity=r1, t=1199, ts=r1.start_date + timedelta(hours=49), power=200)
        self._ride("bike", date(2026, 1, 9), 210)  # r2 200
        r3 = self._ride("bike", date(2026, 1, 14), 220)  # 209
        t = self._ride("bike", date(2026, 1, 20), 253)  # 240

        from_date = date(2026, 1, 18)
        full = replay_full_history(self.athlete, "ftp")
        self.assertEqual([e.activity_id for e in full], [junk.id, r3.id, t.id])

        for source, value, on in ((junk, 59, date(2025, 12, 20)), (r3, 209, date(2026, 1, 14))):
            ThresholdHistory.objects.create(
                athlete=self.athlete,
                field="ftp",
                value_numeric=value,
                source_activity=source,
                effective_from=on,
                current_from=on,
                kind="measured",
                is_replay_anchor=True,
            )

        with patch.object(
            threshold_history, "_batched_records_for", wraps=threshold_history._batched_records_for
        ) as batch:
            from_entries = replay_from(self.athlete, "ftp", from_date)

        batch.assert_any_call([empty, r1])

        self.assertEqual(from_entries, [e for e in full if e.current_from >= from_date])
        self.assertEqual([e.activity_id for e in from_entries], [t.id])

    def test_current_window_value_accepts_a_corroborated_upward_outlier(self):
        self._set(ftp=74)
        self._ride("bike", date(2026, 5, 1), 200)
        self._ride("bike", date(2026, 5, 10), 210)
        third = self._ride("bike", date(2026, 5, 20), 220)

        candidate = current_window_value(self.athlete, "ftp", date(2026, 6, 1))

        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.activity_id, third.id)
        self.assertEqual(candidate.implied_value, 209)
