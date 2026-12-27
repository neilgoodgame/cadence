"""Regression guard for the MCP tool layer (activities/athletes/gear/races/scheduling/workouts's
mcp.py modules) - mirrors backend_java's McpToolsIntegrationTest.java: covers what the live manual
verification during development already proved works end-to-end through the real /mcp transport
(see docs/mcp-oauth.md's "Testing" section), but as a durable regression guard. Calls tool methods
directly (bypassing the real JSON-RPC transport, already covered by McpAuthChallengeTests in
authn/tests.py) with a lightweight fake request carrying just .user/.auth - the two attributes
core.auth_context's helpers and ScopedMCPToolset actually read.
"""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from django.test import TestCase
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from accounts.models import PersonalAccessToken, User, UserRelationship
from accounts.tokens import generate_secret, hash_secret, visible_prefix
from activities.mcp import ActivityMCPTools
from activities.models import Activity, ActivityTag, BestEffort, Record, Tag
from athletes.mcp import AthleteMCPTools
from athletes.models import AcceptedThresholdCandidate, ThresholdHistory
from athletes.threshold_history import recompute_for_activity
from authn.oauth_utils import issue_token_pair
from core.exceptions import UnprocessableEntityError
from core.models import generate_id
from gear.mcp import GearMCPTools
from gear.models import Bike
from races.mcp import RaceMCPTools
from scheduling.mcp import SchedulingMCPTools
from scheduling.models import ScheduledWorkout
from workouts.mcp import WorkoutMCPTools
from workouts.models import Workout, WorkoutTag


def _mcp_request(user: User, scope: str) -> Any:
    access_token, _ = issue_token_pair(user, scope=scope)
    return SimpleNamespace(user=user, auth=access_token)


class WorkoutToolsTests(TestCase):
    def test_create_workout_persists_with_correct_duration_and_chart_preview(self) -> None:
        athlete = User.objects.create_user(email="mcp-create-workout@example.cc", password="x", name="Athlete")
        tools = WorkoutMCPTools(request=_mcp_request(athlete, "workouts:write"))

        result = tools.create_workout(
            name="MCP Test",
            sport="bike",
            steps=[
                {
                    "kind": "warmup",
                    "end_type": "time",
                    "duration": 600,
                    "target_type": "power",
                    "target_low": 50,
                    "target_high": 50,
                },
                {
                    "kind": "repeat",
                    "repeat": 3,
                    "children": [
                        {
                            "kind": "block",
                            "end_type": "time",
                            "duration": 180,
                            "target_type": "power",
                            "target_low": 105,
                            "target_high": 105,
                        },
                        {
                            "kind": "rec",
                            "end_type": "time",
                            "duration": 120,
                            "target_type": "power",
                            "target_low": 55,
                            "target_high": 55,
                        },
                    ],
                },
                {
                    "kind": "cool",
                    "end_type": "time",
                    "duration": 300,
                    "target_type": "power",
                    "target_low": 45,
                    "target_high": 45,
                },
            ],
        )

        self.assertEqual(result["duration"], 600 + 3 * (180 + 120) + 300)
        workout = Workout.objects.get(pk=result["id"])
        self.assertEqual(workout.created_by_id, athlete.id)
        # warmup + 3x(block+rec) + cool = 8 leaf points, matching the flattened/unrolled chart preview.
        self.assertEqual(len(workout.chart_preview), 8)

    def test_create_workout_parses_distance_units_into_meters(self) -> None:
        athlete = User.objects.create_user(email="mcp-create-workout-distance@example.cc", password="x", name="Athlete")
        tools = WorkoutMCPTools(request=_mcp_request(athlete, "workouts:write activities:read"))

        created = tools.create_workout(
            name="Distance units",
            sport="run",
            steps=[
                {
                    "kind": "block",
                    "end_type": "distance",
                    "distance": "400m",
                    "target_type": "pace",
                    "target_low": 100,
                    "target_high": 100,
                },
                {
                    "kind": "block",
                    "end_type": "distance",
                    "distance": "5km",
                    "target_type": "pace",
                    "target_low": 100,
                    "target_high": 100,
                },
                {
                    "kind": "block",
                    "end_type": "distance",
                    "distance": "3.1mi",
                    "target_type": "pace",
                    "target_low": 100,
                    "target_high": 100,
                },
            ],
        )

        steps = tools.get_workout(created["id"])["steps"]
        self.assertEqual(steps[0]["distance"], 400)
        self.assertEqual(steps[1]["distance"], 5000)
        self.assertEqual(steps[2]["distance"], 4989)  # 3.1 * 1609.344, rounded

    def test_create_workout_rejects_a_distance_with_no_unit(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-create-workout-distance-nounit@example.cc", password="x", name="Athlete"
        )
        tools = WorkoutMCPTools(request=_mcp_request(athlete, "workouts:write"))

        with self.assertRaises(ValidationError):
            tools.create_workout(
                name="Bad",
                sport="run",
                steps=[
                    {
                        "kind": "block",
                        "end_type": "distance",
                        "distance": "400",
                        "target_type": "pace",
                        "target_low": 100,
                        "target_high": 100,
                    }
                ],
            )

    def test_create_workout_parses_distance_units_nested_in_a_repeat_group(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-create-workout-distance-nested@example.cc", password="x", name="Athlete"
        )
        tools = WorkoutMCPTools(request=_mcp_request(athlete, "workouts:write activities:read"))

        created = tools.create_workout(
            name="Nested distance",
            sport="run",
            steps=[
                {
                    "kind": "repeat",
                    "repeat": 2,
                    "children": [
                        {
                            "kind": "block",
                            "end_type": "distance",
                            "distance": "1km",
                            "target_type": "pace",
                            "target_low": 100,
                            "target_high": 100,
                        }
                    ],
                }
            ],
        )

        steps = tools.get_workout(created["id"])["steps"]
        self.assertEqual(steps[0]["children"][0]["distance"], 1000)

    def test_create_workout_rejects_an_invalid_target_type(self) -> None:
        athlete = User.objects.create_user(email="mcp-create-workout-invalid@example.cc", password="x", name="Athlete")
        tools = WorkoutMCPTools(request=_mcp_request(athlete, "workouts:write"))

        with self.assertRaises(ValidationError):
            tools.create_workout(
                name="Bad",
                sport="bike",
                steps=[{"kind": "block", "end_type": "time", "duration": 100, "target_type": "not-a-real-type"}],
            )

    def test_create_workout_rejects_a_fraction_passed_instead_of_a_percentage(self) -> None:
        athlete = User.objects.create_user(email="mcp-create-workout-fraction@example.cc", password="x", name="Athlete")
        tools = WorkoutMCPTools(request=_mcp_request(athlete, "workouts:write"))

        # The exact mistake seen live: 0.65 instead of 65 for 65% of threshold.
        with self.assertRaises(ValidationError):
            tools.create_workout(
                name="Bad",
                sport="bike",
                steps=[
                    {
                        "kind": "block",
                        "end_type": "time",
                        "duration": 100,
                        "target_type": "power",
                        "target_low": 0.65,
                        "target_high": 0.75,
                    }
                ],
            )

    def test_create_workout_rejects_a_fraction_nested_in_a_repeat_group(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-create-workout-fraction-nested@example.cc", password="x", name="Athlete"
        )
        tools = WorkoutMCPTools(request=_mcp_request(athlete, "workouts:write"))

        with self.assertRaises(ValidationError):
            tools.create_workout(
                name="Bad",
                sport="bike",
                steps=[
                    {
                        "kind": "repeat",
                        "repeat": 3,
                        "children": [
                            {
                                "kind": "block",
                                "end_type": "time",
                                "duration": 100,
                                "target_type": "power",
                                "target_low": 0.95,
                                "target_high": 0.95,
                            }
                        ],
                    }
                ],
            )

    def test_create_workout_requires_workouts_write_scope(self) -> None:
        athlete = User.objects.create_user(email="mcp-create-workout-scope@example.cc", password="x", name="Athlete")
        tools = WorkoutMCPTools(request=_mcp_request(athlete, "activities:read"))

        with self.assertRaises(PermissionDenied):
            tools.create_workout(name="x", sport="bike", steps=[])

    def test_get_workout_rejects_another_athletes_workout(self) -> None:
        owner = User.objects.create_user(email="mcp-workout-owner@example.cc", password="x", name="Owner")
        outsider = User.objects.create_user(email="mcp-workout-outsider@example.cc", password="x", name="Outsider")
        workout = Workout.objects.create(created_by=owner, name="Owner's workout", sport="bike")

        tools = WorkoutMCPTools(request=_mcp_request(outsider, "activities:read"))
        with self.assertRaises(PermissionDenied):
            tools.get_workout(workout_id=workout.id)

    def test_list_workouts_wraps_result_in_data_key(self) -> None:
        athlete = User.objects.create_user(email="mcp-list-workouts@example.cc", password="x", name="Athlete")
        tools = WorkoutMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.list_workouts()
        self.assertEqual(result, {"data": []})

    def test_get_workout_matches_returns_comparison_data(self) -> None:
        athlete = User.objects.create_user(email="mcp-workout-matches@example.cc", password="x", name="Athlete")
        workout = Workout.objects.create(
            created_by=athlete, name="Matched workout", sport="bike", duration=1200, tss=33
        )
        activity = Activity.objects.create(
            workout=workout,
            athlete=athlete,
            sport="bike",
            name="Ride",
            start_date=timezone.now(),
            moving_time=1200,
            avg_power=210,
            avg_hr=140,
            tss=33,
        )

        tools = WorkoutMCPTools(request=_mcp_request(athlete, "activities:read"))
        result = tools.get_workout_matches(workout_id=workout.id)

        self.assertEqual(len(result["data"]), 1)
        row = result["data"][0]
        self.assertEqual(row["activity_id"], activity.id)
        self.assertAlmostEqual(row["ef"], 210 / 140, places=3)
        self.assertIsInstance(row["date"], str)

    def test_get_workout_matches_rejects_another_athletes_workout(self) -> None:
        owner = User.objects.create_user(email="mcp-workout-matches-owner@example.cc", password="x", name="Owner")
        outsider = User.objects.create_user(
            email="mcp-workout-matches-outsider@example.cc", password="x", name="Outsider"
        )
        workout = Workout.objects.create(created_by=owner, name="Owner's workout", sport="bike")

        tools = WorkoutMCPTools(request=_mcp_request(outsider, "activities:read"))
        with self.assertRaises(PermissionDenied):
            tools.get_workout_matches(workout_id=workout.id)

    def test_tag_workout_attaches_a_new_tag(self) -> None:
        athlete = User.objects.create_user(email="mcp-tag-workout@example.cc", password="x", name="Athlete")
        workout = Workout.objects.create(created_by=athlete, name="Long Run", sport="run")
        tools = WorkoutMCPTools(request=_mcp_request(athlete, "workouts:write"))

        result = tools.tag_workout(workout_id=workout.id, name="Key session")

        self.assertIn("Key session", result["tags"])

    def test_tag_workout_is_a_no_op_for_an_already_applied_tag(self) -> None:
        athlete = User.objects.create_user(email="mcp-tag-workout-noop@example.cc", password="x", name="Athlete")
        workout = Workout.objects.create(created_by=athlete, name="Long Run", sport="run")
        tools = WorkoutMCPTools(request=_mcp_request(athlete, "workouts:write"))
        tools.tag_workout(workout_id=workout.id, name="Key session")

        result = tools.tag_workout(workout_id=workout.id, name="Key session")

        self.assertEqual(result["tags"].count("Key session"), 1)

    def test_tag_workout_shares_the_activity_tag_catalog(self) -> None:
        athlete = User.objects.create_user(email="mcp-tag-workout-shared@example.cc", password="x", name="Athlete")
        activity = self._new_activity(athlete)
        activity_tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))
        activity_tools.tag_activity(activity_id=activity.id, name="Key session")
        tag_id = Tag.objects.get(athlete=athlete, name="Key session").id
        workout = Workout.objects.create(created_by=athlete, name="Long Run", sport="run")
        workout_tools = WorkoutMCPTools(request=_mcp_request(athlete, "workouts:write"))

        workout_tools.tag_workout(workout_id=workout.id, name="Key session")

        self.assertEqual(Tag.objects.get(athlete=athlete, name="Key session").id, tag_id)

    def test_tag_workout_rejects_an_outsider(self) -> None:
        owner = User.objects.create_user(email="mcp-tag-workout-owner@example.cc", password="x", name="Owner")
        outsider = User.objects.create_user(email="mcp-tag-workout-outsider@example.cc", password="x", name="Outsider")
        workout = Workout.objects.create(created_by=owner, name="Owner's workout", sport="bike")
        tools = WorkoutMCPTools(request=_mcp_request(outsider, "workouts:write"))

        with self.assertRaises(PermissionDenied):
            tools.tag_workout(workout_id=workout.id, name="Key session")

    def test_untag_workout_removes_it(self) -> None:
        athlete = User.objects.create_user(email="mcp-untag-workout@example.cc", password="x", name="Athlete")
        workout = Workout.objects.create(created_by=athlete, name="Long Run", sport="run")
        tag = Tag.objects.create(athlete=athlete, name="Key session")
        WorkoutTag.objects.create(workout=workout, tag=tag)
        tools = WorkoutMCPTools(request=_mcp_request(athlete, "workouts:write"))

        result = tools.untag_workout(workout_id=workout.id, tag_id=tag.id)

        self.assertEqual(result["tags"], [])

    def test_untag_workout_rejects_an_auto_applied_tag(self) -> None:
        athlete = User.objects.create_user(email="mcp-untag-workout-auto@example.cc", password="x", name="Athlete")
        workout = Workout.objects.create(created_by=athlete, name="Long Run", sport="run")
        tag = Tag.objects.create(athlete=athlete, name="Auto-matched", origin="auto")
        WorkoutTag.objects.create(workout=workout, tag=tag)
        tools = WorkoutMCPTools(request=_mcp_request(athlete, "workouts:write"))

        with self.assertRaises(PermissionDenied):
            tools.untag_workout(workout_id=workout.id, tag_id=tag.id)

    def _new_activity(self, athlete: User) -> Activity:
        return Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="run",
            name="Morning Run",
            start_date=timezone.now(),
            moving_time=100,
            distance_km=1,
        )


class SchedulingToolsTests(TestCase):
    def test_schedule_workout_normalizes_time_of_day_and_creates_entry(self) -> None:
        athlete = User.objects.create_user(email="mcp-schedule@example.cc", password="x", name="Athlete")
        workout = Workout.objects.create(created_by=athlete, name="W", sport="bike")
        tools = SchedulingMCPTools(request=_mcp_request(athlete, "calendar:write"))

        result = tools.schedule_workout(workout_id=workout.id, date="2026-09-01", time_of_day="am")

        self.assertEqual(result["time_of_day"], "AM")
        scheduled = ScheduledWorkout.objects.get(pk=result["id"])
        self.assertEqual(scheduled.athlete_id, athlete.id)
        self.assertEqual(scheduled.workout_id, workout.id)

    def test_schedule_workout_rejects_invalid_time_of_day(self) -> None:
        athlete = User.objects.create_user(email="mcp-schedule-bad-tod@example.cc", password="x", name="Athlete")
        workout = Workout.objects.create(created_by=athlete, name="W", sport="bike")
        tools = SchedulingMCPTools(request=_mcp_request(athlete, "calendar:write"))

        with self.assertRaises(ValidationError):
            tools.schedule_workout(workout_id=workout.id, date="2026-09-01", time_of_day="afternoon")

    def test_schedule_workout_requires_calendar_write_scope(self) -> None:
        athlete = User.objects.create_user(email="mcp-schedule-scope@example.cc", password="x", name="Athlete")
        workout = Workout.objects.create(created_by=athlete, name="W", sport="bike")
        tools = SchedulingMCPTools(request=_mcp_request(athlete, "activities:read"))

        with self.assertRaises(PermissionDenied):
            tools.schedule_workout(workout_id=workout.id, date="2026-09-01")

    def test_schedule_workout_accepts_notes(self) -> None:
        athlete = User.objects.create_user(email="mcp-schedule-notes@example.cc", password="x", name="Athlete")
        workout = Workout.objects.create(created_by=athlete, name="W", sport="bike")
        tools = SchedulingMCPTools(request=_mcp_request(athlete, "calendar:write"))

        result = tools.schedule_workout(workout_id=workout.id, date="2026-09-01", notes="Race sim")

        self.assertEqual(result["notes"], "Race sim")

    # Regression test mirroring backend_java's McpToolsIntegrationTest -
    # moveWorkoutChangesTheDateOfAnExistingEntryInPlace: Claude.ai's MCP connector had no way to
    # move a scheduled workout, so a requested "swap two dates" left duplicate entries instead of
    # a clean move.
    def test_move_workout_changes_date_and_time_of_day_in_place(self) -> None:
        athlete = User.objects.create_user(email="mcp-move@example.cc", password="x", name="Athlete")
        workout = Workout.objects.create(created_by=athlete, name="W", sport="bike")
        tools = SchedulingMCPTools(request=_mcp_request(athlete, "calendar:write"))
        scheduled = tools.schedule_workout(workout_id=workout.id, date="2026-09-06", time_of_day="am")

        moved = tools.move_workout(scheduled_workout_id=scheduled["id"], date="2026-09-13", time_of_day="pm")

        self.assertEqual(moved["id"], scheduled["id"])
        self.assertEqual(moved["date"], "2026-09-13")
        self.assertEqual(moved["time_of_day"], "PM")

    def test_move_workout_can_update_just_the_notes(self) -> None:
        athlete = User.objects.create_user(email="mcp-move-notes@example.cc", password="x", name="Athlete")
        workout = Workout.objects.create(created_by=athlete, name="W", sport="bike")
        tools = SchedulingMCPTools(request=_mcp_request(athlete, "calendar:write"))
        scheduled = tools.schedule_workout(workout_id=workout.id, date="2026-09-06")

        annotated = tools.move_workout(scheduled_workout_id=scheduled["id"], notes="Swap if it rains")

        self.assertEqual(annotated["date"], "2026-09-06")
        self.assertEqual(annotated["notes"], "Swap if it rains")

    def test_unschedule_workout_removes_the_entry(self) -> None:
        athlete = User.objects.create_user(email="mcp-unschedule@example.cc", password="x", name="Athlete")
        workout = Workout.objects.create(created_by=athlete, name="W", sport="bike")
        tools = SchedulingMCPTools(request=_mcp_request(athlete, "calendar:write"))
        scheduled = tools.schedule_workout(workout_id=workout.id, date="2026-09-06")

        result = tools.unschedule_workout(scheduled_workout_id=scheduled["id"])

        self.assertEqual(result, {"deleted": True, "id": scheduled["id"]})
        self.assertFalse(ScheduledWorkout.objects.filter(pk=scheduled["id"]).exists())

    def test_unschedule_workout_refuses_a_completed_entry(self) -> None:
        athlete = User.objects.create_user(email="mcp-unschedule-completed@example.cc", password="x", name="Athlete")
        workout = Workout.objects.create(created_by=athlete, name="W", sport="bike")
        activity = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Completed ride",
            start_date=timezone.datetime(2026, 9, 6, tzinfo=timezone.get_default_timezone()),
            moving_time=1800,
            distance_km=10,
        )
        scheduled = ScheduledWorkout.objects.create(
            workout=workout, athlete=athlete, date="2026-09-06", activity=activity, status="completed"
        )
        tools = SchedulingMCPTools(request=_mcp_request(athlete, "calendar:write"))

        with self.assertRaises(ValidationError):
            tools.unschedule_workout(scheduled_workout_id=scheduled.id)

    def test_get_calendar_reports_scheduled_and_unplanned(self) -> None:
        athlete = User.objects.create_user(email="mcp-calendar@example.cc", password="x", name="Athlete")
        workout = Workout.objects.create(created_by=athlete, name="W", sport="bike")
        ScheduledWorkout.objects.create(workout=workout, athlete=athlete, date="2026-09-01", time_of_day="AM")
        Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Unplanned ride",
            start_date=timezone.datetime(2026, 9, 2, tzinfo=timezone.get_default_timezone()),
            moving_time=1800,
            distance_km=10,
        )

        tools = SchedulingMCPTools(request=_mcp_request(athlete, "activities:read"))
        result = tools.get_calendar(date_from="2026-09-01", date_to="2026-09-02")

        self.assertEqual(len(result["scheduled"]), 1)
        self.assertEqual(len(result["unplanned_activities"]), 1)


class ActivityToolsTests(TestCase):
    def test_get_activity_rejects_another_athletes_activity(self) -> None:
        owner = User.objects.create_user(email="mcp-activity-owner@example.cc", password="x", name="Owner")
        outsider = User.objects.create_user(email="mcp-activity-outsider@example.cc", password="x", name="Outsider")
        activity = Activity.objects.create(
            id=generate_id("act"),
            athlete=owner,
            sport="bike",
            name="Owner's ride",
            start_date=timezone.now(),
            moving_time=100,
            distance_km=1,
        )

        tools = ActivityMCPTools(request=_mcp_request(outsider, "activities:read"))
        with self.assertRaises(PermissionDenied):
            tools.get_activity(activity_id=activity.id)

    def test_list_overlapping_activities_detects_a_same_ride_twice_pair(self) -> None:
        athlete = User.objects.create_user(email="mcp-overlap@example.cc", password="x", name="Athlete")
        start = timezone.now()
        zwift = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            device="Zwift",
            name="Zwift",
            start_date=start,
            moving_time=3600,
            elapsed_seconds=3600,
            distance_km=30,
        )
        garmin = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            device="Garmin",
            name="Garmin",
            start_date=start + timedelta(seconds=5),
            moving_time=3600,
            elapsed_seconds=3600,
            distance_km=30,
        )

        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))
        result = tools.list_overlapping_activities()

        self.assertEqual(len(result["data"]), 1)
        pair = result["data"][0]
        self.assertEqual({pair["anchor"]["id"], pair["other"]["id"]}, {zwift.id, garmin.id})
        self.assertEqual(pair["status"], "unresolved")

    def test_list_overlapping_activities_activity_id_pins_the_anchor(self) -> None:
        athlete = User.objects.create_user(email="mcp-overlap-pin@example.cc", password="x", name="Athlete")
        start = timezone.now()
        zwift = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            device="Zwift",
            name="Zwift",
            start_date=start,
            moving_time=3600,
            elapsed_seconds=3600,
            distance_km=30,
        )
        garmin = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            device="Garmin",
            name="Garmin",
            start_date=start + timedelta(seconds=5),
            moving_time=3600,
            elapsed_seconds=3600,
            distance_km=30,
        )

        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))
        result = tools.list_overlapping_activities(activity_id=garmin.id)

        self.assertEqual(len(result["data"]), 1)
        self.assertEqual(result["data"][0]["anchor"]["id"], garmin.id)
        self.assertEqual(result["data"][0]["other"]["id"], zwift.id)

    def _activity_with_records(self, athlete: User, start: datetime, count: int, power: int) -> Activity:
        activity = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Bike ride",
            start_date=start,
            moving_time=count,
            distance_km=0,
        )
        for t in range(count):
            Record.objects.create(activity=activity, t=t, ts=start + timedelta(seconds=t), power=power)
        return activity

    def test_merge_activities_preview_defaults_true_and_writes_nothing(self) -> None:
        athlete = User.objects.create_user(email="mcp-merge-preview-default@example.cc", password="x", name="A")
        start = timezone.now()
        target = self._activity_with_records(athlete, start, 10, 100)
        source = self._activity_with_records(athlete, start, 10, 250)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        # preview omitted entirely - the tool's own default (True) must apply, the opposite of
        # the REST endpoint's own default (False).
        result = tools.merge_activities(target_id=target.id, source_id=source.id, fields=["power"], offset_seconds=0)

        self.assertIsNone(result["merge_id"])
        self.assertEqual(result["after"]["avg_power"], 250)
        target.refresh_from_db()
        self.assertIsNone(target.avg_power)  # nothing actually written - preview rolled back

    def test_merge_activities_applies_and_records_an_audit_row_when_preview_is_false(self) -> None:
        athlete = User.objects.create_user(email="mcp-merge-apply@example.cc", password="x", name="A")
        start = timezone.now()
        target = self._activity_with_records(athlete, start, 10, 100)
        source = self._activity_with_records(athlete, start, 10, 250)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        result = tools.merge_activities(
            target_id=target.id,
            source_id=source.id,
            fields=["power"],
            nulls="overwrite",
            hide_source=True,
            offset_seconds=0,
            preview=False,
        )

        self.assertIsNotNone(result["merge_id"])
        self.assertTrue(result["source_hidden"])
        target.refresh_from_db()
        self.assertEqual(target.avg_power, 250)
        source.refresh_from_db()
        self.assertEqual(source.primary_activity_id, target.id)

    def test_merge_activities_defaults_nulls_to_keep_original(self) -> None:
        athlete = User.objects.create_user(email="mcp-merge-nulls-default@example.cc", password="x", name="A")
        start = timezone.now()
        target = self._activity_with_records(athlete, start, 10, 100)
        source = self._activity_with_records(athlete, start, 5, 250)  # Only 5 of 10 seconds have source data.
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        # nulls omitted - the tool's own default (keep_original) must apply.
        result = tools.merge_activities(
            target_id=target.id,
            source_id=source.id,
            fields=["power"],
            offset_seconds=0,
            preview=True,
        )

        self.assertEqual(result["field_counts"]["power"]["kept_original"], 5)
        self.assertEqual(result["field_counts"]["power"]["nulled"], 0)

    def test_merge_activities_rejects_an_invalid_nulls_value(self) -> None:
        athlete = User.objects.create_user(email="mcp-merge-bad-nulls@example.cc", password="x", name="A")
        start = timezone.now()
        target = self._activity_with_records(athlete, start, 10, 100)
        source = self._activity_with_records(athlete, start, 10, 250)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        with self.assertRaises(ValidationError):
            tools.merge_activities(
                target_id=target.id,
                source_id=source.id,
                fields=["power"],
                nulls="bogus",
                offset_seconds=0,
            )

    def test_merge_activities_rejects_an_outsider_with_no_share(self) -> None:
        athlete = User.objects.create_user(email="mcp-merge-outsider-owner@example.cc", password="x", name="A")
        outsider = User.objects.create_user(email="mcp-merge-outsider@example.cc", password="x", name="O")
        start = timezone.now()
        target = self._activity_with_records(athlete, start, 10, 100)
        source = self._activity_with_records(athlete, start, 10, 250)
        tools = ActivityMCPTools(request=_mcp_request(outsider, "activities:read activities:write"))

        with self.assertRaises(PermissionDenied):
            tools.merge_activities(target_id=target.id, source_id=source.id, fields=["power"], offset_seconds=0)

    def test_unmerge_activity_delegates_to_the_service_and_surfaces_its_error(self) -> None:
        # No stored Upload file on this hand-built fixture, so undo can never actually complete -
        # confirms the tool wires the real failure through rather than swallowing it. Full
        # undo-mechanics coverage lives in activities/tests/test_unmerge_service.py.
        athlete = User.objects.create_user(email="mcp-unmerge-no-file@example.cc", password="x", name="A")
        start = timezone.now()
        target = self._activity_with_records(athlete, start, 10, 100)
        source = self._activity_with_records(athlete, start, 10, 250)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))
        tools.merge_activities(
            target_id=target.id,
            source_id=source.id,
            fields=["power"],
            nulls="overwrite",
            offset_seconds=0,
            preview=False,
        )

        with self.assertRaises(UnprocessableEntityError):
            tools.unmerge_activity(activity_id=target.id)

    def test_unmerge_activity_rejects_an_outsider_with_no_share(self) -> None:
        athlete = User.objects.create_user(email="mcp-unmerge-outsider-owner@example.cc", password="x", name="A")
        outsider = User.objects.create_user(email="mcp-unmerge-outsider@example.cc", password="x", name="O")
        target = self._activity_with_records(athlete, timezone.now(), 10, 100)
        tools = ActivityMCPTools(request=_mcp_request(outsider, "activities:read activities:write"))

        with self.assertRaises(PermissionDenied):
            tools.unmerge_activity(activity_id=target.id)

    def test_get_merge_returns_the_active_merge_record(self) -> None:
        athlete = User.objects.create_user(email="mcp-get-merge@example.cc", password="x", name="A")
        start = timezone.now()
        target = self._activity_with_records(athlete, start, 10, 100)
        source = self._activity_with_records(athlete, start, 10, 250)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))
        tools.merge_activities(
            target_id=target.id,
            source_id=source.id,
            fields=["power"],
            nulls="overwrite",
            hide_source=True,
            offset_seconds=0,
            preview=False,
        )

        merge = tools.get_merge(activity_id=target.id)

        self.assertIsNotNone(merge)
        self.assertEqual(merge["source_id"], source.id)
        self.assertEqual(merge["fields"], ["power"])
        self.assertEqual(merge["null_policy"], "overwrite")
        self.assertTrue(merge["source_hidden"])

    def test_get_merge_returns_none_when_there_is_no_active_merge(self) -> None:
        athlete = User.objects.create_user(email="mcp-get-merge-none@example.cc", password="x", name="A")
        activity = self._activity_with_records(athlete, timezone.now(), 10, 100)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))

        self.assertIsNone(tools.get_merge(activity_id=activity.id))

    def test_get_merge_rejects_an_outsider_with_no_share(self) -> None:
        athlete = User.objects.create_user(email="mcp-get-merge-outsider-owner@example.cc", password="x", name="A")
        outsider = User.objects.create_user(email="mcp-get-merge-outsider@example.cc", password="x", name="O")
        activity = self._activity_with_records(athlete, timezone.now(), 10, 100)
        tools = ActivityMCPTools(request=_mcp_request(outsider, "activities:read"))

        with self.assertRaises(PermissionDenied):
            tools.get_merge(activity_id=activity.id)

    def test_set_merge_rule_saves_and_returns_it(self) -> None:
        athlete = User.objects.create_user(email="mcp-set-merge-rule@example.cc", password="x", name="A")
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        response = tools.set_merge_rule(
            sport="run",
            target_pattern="device:coros",
            source_pattern="device:garmin",
            fields=["heartrate"],
            nulls="overwrite",
        )

        self.assertEqual(response["sport"], "run")
        self.assertEqual(response["target_pattern"], "device:coros")
        self.assertEqual(response["source_pattern"], "device:garmin")
        self.assertEqual(response["fields"], ["heartrate"])
        self.assertEqual(response["null_policy"], "overwrite")

    def test_set_merge_rule_defaults_nulls_to_keep_original(self) -> None:
        athlete = User.objects.create_user(email="mcp-set-merge-rule-nulls-default@example.cc", password="x", name="A")
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        response = tools.set_merge_rule(
            sport="run", target_pattern="device:coros", source_pattern="device:garmin", fields=["heartrate"]
        )

        self.assertEqual(response["null_policy"], "keep_original")

    def test_set_merge_rule_overwrites_an_existing_rule_for_the_same_sport(self) -> None:
        athlete = User.objects.create_user(email="mcp-set-merge-rule-overwrite@example.cc", password="x", name="A")
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))
        tools.set_merge_rule(
            sport="run",
            target_pattern="device:coros",
            source_pattern="device:garmin",
            fields=["heartrate"],
            nulls="overwrite",
        )

        response = tools.set_merge_rule(
            sport="run",
            target_pattern="device:apple_watch",
            source_pattern="device:garmin",
            fields=["heartrate", "cadence"],
            nulls="keep_original",
        )

        self.assertEqual(response["target_pattern"], "device:apple_watch")
        self.assertEqual(response["fields"], ["heartrate", "cadence"])

    def test_set_merge_rule_rejects_a_malformed_pattern(self) -> None:
        athlete = User.objects.create_user(email="mcp-set-merge-rule-bad-pattern@example.cc", password="x", name="A")
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        with self.assertRaises(ValidationError):
            tools.set_merge_rule(
                sport="run", target_pattern="coros", source_pattern="device:garmin", fields=["heartrate"]
            )

    def test_set_merge_rule_rejects_an_unknown_field(self) -> None:
        athlete = User.objects.create_user(email="mcp-set-merge-rule-bad-field@example.cc", password="x", name="A")
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        with self.assertRaises(ValidationError):
            tools.set_merge_rule(
                sport="run", target_pattern="device:coros", source_pattern="device:garmin", fields=["not_a_real_field"]
            )

    def test_set_merge_rule_rejects_multisport_and_transition(self) -> None:
        athlete = User.objects.create_user(email="mcp-set-merge-rule-multisport@example.cc", password="x", name="A")
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        with self.assertRaises(ValidationError):
            tools.set_merge_rule(
                sport="multisport",
                target_pattern="device:coros",
                source_pattern="device:garmin",
                fields=["heartrate"],
            )

    def test_get_merge_rules_includes_the_bike_built_in_default_with_no_saved_rule(self) -> None:
        athlete = User.objects.create_user(email="mcp-get-merge-rules-default@example.cc", password="x", name="A")
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))

        data = tools.get_merge_rules()["data"]

        bike = next(r for r in data if r["sport"] == "bike")
        self.assertEqual(bike["target_pattern"], "device:zwift")
        self.assertEqual(bike["source_pattern"], "device:garmin")
        self.assertEqual(bike["fields"], ["power"])
        self.assertEqual(bike["null_policy"], "keep_original")
        # run/swim/walk/row have no built-in default - omitted entirely, not null entries.
        self.assertNotIn("run", [r["sport"] for r in data])

    def test_get_merge_rules_prefers_a_saved_rule_over_the_built_in_default(self) -> None:
        athlete = User.objects.create_user(email="mcp-get-merge-rules-saved@example.cc", password="x", name="A")
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))
        tools.set_merge_rule(
            sport="bike",
            target_pattern="device:wahoo",
            source_pattern="device:garmin",
            fields=["power", "cadence"],
            nulls="overwrite",
        )

        data = tools.get_merge_rules()["data"]

        bike = next(r for r in data if r["sport"] == "bike")
        self.assertEqual(bike["target_pattern"], "device:wahoo")
        self.assertEqual(bike["fields"], ["power", "cadence"])
        self.assertEqual(bike["null_policy"], "overwrite")

    def test_resolve_duplicates_batch_dry_run_previews_without_mutating_anything(self) -> None:
        athlete = User.objects.create_user(email="mcp-batch-dry-run@example.cc", password="x", name="Athlete")
        start = timezone.now()
        zwift = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            device="Zwift",
            name="Zwift",
            start_date=start,
            moving_time=3600,
            elapsed_seconds=3600,
            distance_km=30,
        )
        garmin = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            device="Garmin",
            name="Garmin",
            start_date=start + timedelta(seconds=5),
            moving_time=3600,
            elapsed_seconds=3600,
            distance_km=30,
        )
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        result = tools.resolve_duplicates_batch(action="mark", pairs=[[garmin.id, zwift.id]])

        self.assertTrue(result["dry_run"])
        self.assertIsNone(result["batch_id"])
        self.assertEqual(result["results"][0]["action"], "marked")
        self.assertEqual(result["results"][0]["primary_activity_id"], zwift.id)
        garmin.refresh_from_db()
        self.assertIsNone(garmin.primary_activity_id)

    def test_resolve_duplicates_batch_apply_marks_and_undo_batch_reverses_it(self) -> None:
        athlete = User.objects.create_user(email="mcp-batch-apply@example.cc", password="x", name="Athlete")
        start = timezone.now()
        zwift = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            device="Zwift",
            name="Zwift",
            start_date=start,
            moving_time=3600,
            elapsed_seconds=3600,
            distance_km=30,
        )
        garmin = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            device="Garmin",
            name="Garmin",
            start_date=start + timedelta(seconds=5),
            moving_time=3600,
            elapsed_seconds=3600,
            distance_km=30,
        )
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        result = tools.resolve_duplicates_batch(action="mark", pairs=[[garmin.id, zwift.id]], dry_run=False)

        self.assertFalse(result["dry_run"])
        self.assertIsNotNone(result["batch_id"])
        garmin.refresh_from_db()
        self.assertEqual(garmin.primary_activity_id, zwift.id)

        undo_result = tools.undo_batch(batch_id=result["batch_id"])

        self.assertEqual(undo_result["reverted_count"], 1)
        garmin.refresh_from_db()
        self.assertIsNone(garmin.primary_activity_id)

    def test_get_activity_includes_average_air_temperature_and_humidity(self) -> None:
        athlete = User.objects.create_user(email="mcp-activity-env@example.cc", password="x", name="Athlete")
        activity = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Indoor trainer ride",
            start_date=timezone.now(),
            moving_time=100,
            distance_km=1,
            avg_air_temp=24.5,
            avg_humidity=58,
        )

        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))
        result = tools.get_activity(activity_id=activity.id)

        self.assertEqual(result["avg_air_temp"], 24.5)
        self.assertEqual(result["avg_humidity"], 58)

    def test_get_activity_stream_summary_caps_only_running_power(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-stream-cap@example.cc", password="x", name="Athlete", max_running_power_watts=600
        )
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))
        for sport in ("run", "bike"):
            activity = Activity.objects.create(
                athlete=athlete, sport=sport, name=sport, start_date=timezone.now(), moving_time=46
            )
            for t, power in enumerate((300, 601, 600, 2000)):
                Record.objects.create(
                    activity=activity, t=t * 15, ts=activity.start_date + timedelta(seconds=t * 15), power=power
                )

            result = tools.get_activity_stream_summary(activity_id=activity.id, fields="time,power")
            self.assertEqual(result["series"]["time"], [0, 15, 30, 45])
            if sport == "run":
                self.assertEqual(result["series"]["power"], [300, None, 600, None])
                self.assertEqual(result["stats"]["power"], {"min": 300, "max": 600, "avg": 450})
            else:
                self.assertEqual(result["series"]["power"], [300, 601, 600, 2000])
                self.assertEqual(result["stats"]["power"]["max"], 2000)

    def test_get_activity_stream_summary_decimates_relative_to_the_first_sample(self) -> None:
        # Regression test: decimation moved from Python-slicing a fully-materialized record list
        # to a DB-side MOD filter, to stop a long activity's full 1Hz record set from being
        # loaded into memory just to throw most of it away (this was taking the backend OOM in
        # production). t starts at 100, not 0, to prove the kept samples are anchored to the
        # activity's own first sample rather than to t=0.
        athlete = User.objects.create_user(email="mcp-stream-summary@example.cc", password="x", name="Athlete")
        activity = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Long ride",
            start_date=timezone.now(),
            moving_time=100,
            distance_km=1,
        )
        for i in range(20):
            Record.objects.create(
                activity=activity, t=100 + i, ts=activity.start_date + timedelta(seconds=100 + i), power=i
            )

        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))
        result = tools.get_activity_stream_summary(activity_id=activity.id, fields="time")

        self.assertEqual(result["series"]["time"], [100, 115])

    def test_list_activities_requires_activities_read_scope(self) -> None:
        athlete = User.objects.create_user(email="mcp-list-activities-scope@example.cc", password="x", name="Athlete")
        tools = ActivityMCPTools(request=_mcp_request(athlete, "workouts:write"))

        with self.assertRaises(PermissionDenied):
            tools.list_activities()

    def test_get_activity_custom_splits_parses_a_mile_step(self) -> None:
        athlete = User.objects.create_user(email="mcp-custom-splits@example.cc", password="x", name="Athlete")
        activity = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="run",
            name="Easy run",
            start_date=timezone.now(),
            moving_time=1500,
            distance_km=5.0,
        )
        for t in range(0, 1501, 10):
            Record.objects.create(
                activity=activity,
                t=t,
                ts=activity.start_date + timedelta(seconds=t),
                distance_km=round(t / 300, 4),
            )

        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))
        result = tools.get_activity_custom_splits(
            activity_id=activity.id, steps=[{"end_type": "distance", "distance": "1mi", "label": "Mile 1"}]
        )

        self.assertEqual(result["splits"][0]["label"], "Mile 1")
        self.assertAlmostEqual(result["splits"][0]["end_km"], 1.609, places=2)
        self.assertNotIn("delta_vs_ref_s_per_km", result["splits"][0])

    def test_get_activity_custom_splits_rejects_a_distance_with_no_unit(self) -> None:
        athlete = User.objects.create_user(email="mcp-custom-splits-badunit@example.cc", password="x", name="Athlete")
        activity = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="run",
            name="Run",
            start_date=timezone.now(),
            moving_time=100,
            distance_km=1,
        )

        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))
        with self.assertRaises(ValidationError):
            tools.get_activity_custom_splits(activity_id=activity.id, steps=[{"end_type": "distance", "distance": "1"}])

    def test_get_activity_custom_splits_requires_read_access(self) -> None:
        owner = User.objects.create_user(email="mcp-custom-splits-owner@example.cc", password="x", name="Owner")
        outsider = User.objects.create_user(email="mcp-custom-splits-out@example.cc", password="x", name="Outsider")
        activity = Activity.objects.create(
            id=generate_id("act"),
            athlete=owner,
            sport="run",
            name="Run",
            start_date=timezone.now(),
            moving_time=100,
            distance_km=1,
        )

        tools = ActivityMCPTools(request=_mcp_request(outsider, "activities:read"))
        with self.assertRaises(PermissionDenied):
            tools.get_activity_custom_splits(activity_id=activity.id, steps=[{"end_type": "time", "duration_s": 60}])

    def test_list_activities_returns_only_the_callers_own_activities(self) -> None:
        athlete = User.objects.create_user(email="mcp-list-activities@example.cc", password="x", name="Athlete")
        other = User.objects.create_user(email="mcp-list-activities-other@example.cc", password="x", name="Other")
        Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Mine",
            start_date=timezone.now(),
            moving_time=100,
            distance_km=1,
        )
        Activity.objects.create(
            id=generate_id("act"),
            athlete=other,
            sport="bike",
            name="Not mine",
            start_date=timezone.now(),
            moving_time=100,
            distance_km=1,
        )

        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))
        result = tools.list_activities()

        self.assertEqual(len(result["data"]), 1)
        self.assertEqual(result["data"][0]["name"], "Mine")

    def test_list_activities_include_duplicates_overrides_the_default_exclusion(self) -> None:
        # Issue #498: a same-ride-twice duplicate is hidden by default, but include_duplicates
        # surfaces it - e.g. to find a specific pair to resolve.
        athlete = User.objects.create_user(email="mcp-list-activities-dup@example.cc", password="x", name="Athlete")
        primary = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Primary",
            start_date=timezone.now(),
            moving_time=100,
        )
        duplicate = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Duplicate",
            start_date=timezone.now(),
            moving_time=100,
            primary_activity=primary,
        )
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.list_activities()
        self.assertEqual({a["id"] for a in result["data"]}, {primary.id})

        result_with_dup = tools.list_activities(include_duplicates=True)
        self.assertEqual({a["id"] for a in result_with_dup["data"]}, {primary.id, duplicate.id})

    def test_list_activities_query_filters_and_returns_heat_strain_stats(self) -> None:
        # This is the motivating case: an MCP client asking "which sessions had the highest
        # heat strain" needs both the CQL filter AND the actual value back in one call, not a
        # separate get_activity_stream_summary per activity.
        athlete = User.objects.create_user(email="mcp-list-heat-strain@example.cc", password="x", name="Athlete")
        Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Severe",
            start_date=timezone.now(),
            moving_time=100,
            distance_km=1,
            avg_heat_strain=1.5,
            max_heat_strain=4.2,
        )
        Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Mild",
            start_date=timezone.now(),
            moving_time=100,
            distance_km=1,
            avg_heat_strain=0.5,
            max_heat_strain=1.1,
        )

        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))
        result = tools.list_activities(query="max_heat_strain>3")

        self.assertEqual(len(result["data"]), 1)
        self.assertEqual(result["data"][0]["name"], "Severe")
        self.assertEqual(result["data"][0]["max_heat_strain"], 4.2)
        self.assertEqual(result["data"][0]["avg_heat_strain"], 1.5)

    def test_get_activity_includes_weight_and_fluids_for_sweat_rate(self) -> None:
        athlete = User.objects.create_user(email="mcp-weigh-in@example.cc", password="x", name="Athlete")
        activity = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="run",
            name="Hot long run",
            start_date=timezone.now(),
            moving_time=3600,
            distance_km=15,
            start_weight_kg=72.4,
            end_weight_kg=71.1,
            fluids_ml=600,
        )

        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))
        result = tools.get_activity(activity_id=activity.id)

        self.assertEqual(result["start_weight_kg"], 72.4)
        self.assertEqual(result["end_weight_kg"], 71.1)
        self.assertEqual(result["fluids_ml"], 600)

    def test_list_activities_query_filters_by_fluids_ml(self) -> None:
        athlete = User.objects.create_user(email="mcp-list-fluids@example.cc", password="x", name="Athlete")
        Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="run",
            name="Chugged",
            start_date=timezone.now(),
            moving_time=100,
            distance_km=1,
            fluids_ml=900,
        )
        Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="run",
            name="Sipped",
            start_date=timezone.now(),
            moving_time=100,
            distance_km=1,
            fluids_ml=200,
        )

        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))
        result = tools.list_activities(query="fluids_ml>500")

        self.assertEqual(len(result["data"]), 1)
        self.assertEqual(result["data"][0]["name"], "Chugged")

    def _new_activity(self, athlete: User) -> Activity:
        return Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="run",
            name="Morning Run",
            start_date=timezone.now(),
            moving_time=100,
            distance_km=1,
        )

    def test_post_activity_comment_attributes_it_to_the_real_caller(self) -> None:
        athlete = User.objects.create_user(email="mcp-comment-athlete@example.cc", password="x", name="Athlete")
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        result = tools.post_activity_comment(activity_id=activity.id, text="Nice pace today!")

        self.assertEqual(result["text"], "Nice pace today!")
        self.assertEqual(result["author_id"], athlete.id)
        self.assertEqual(result["author_role"], "athlete")

    def test_a_reply_is_attached_to_its_parent(self) -> None:
        athlete = User.objects.create_user(email="mcp-comment-reply-athlete@example.cc", password="x", name="Athlete")
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))
        root = tools.post_activity_comment(activity_id=activity.id, text="Root")

        reply = tools.post_activity_comment(activity_id=activity.id, text="Reply", parent_comment_id=root["id"])

        self.assertEqual(reply["parent_id"], root["id"])

    def test_cannot_reply_to_a_reply(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-comment-no-nested-reply-athlete@example.cc", password="x", name="Athlete"
        )
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))
        root = tools.post_activity_comment(activity_id=activity.id, text="Root")
        reply = tools.post_activity_comment(activity_id=activity.id, text="Reply", parent_comment_id=root["id"])

        with self.assertRaises(ValidationError):
            tools.post_activity_comment(activity_id=activity.id, text="Reply to a reply", parent_comment_id=reply["id"])

    def test_post_activity_comment_requires_the_activities_write_scope(self) -> None:
        athlete = User.objects.create_user(email="mcp-comment-scope-athlete@example.cc", password="x", name="Athlete")
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))

        with self.assertRaises(PermissionDenied):
            tools.post_activity_comment(activity_id=activity.id, text="Should fail")

    def test_post_activity_comment_rejects_blank_or_overlong_text(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-comment-validation-athlete@example.cc", password="x", name="Athlete"
        )
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        with self.assertRaises(ValidationError):
            tools.post_activity_comment(activity_id=activity.id, text="  ")
        with self.assertRaises(ValidationError):
            tools.post_activity_comment(activity_id=activity.id, text="x" * 4001)

    def test_post_activity_comment_rejects_an_outsider_with_no_share(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-comment-outsider-athlete@example.cc", password="x", name="Athlete"
        )
        outsider = User.objects.create_user(email="mcp-comment-outsider@example.cc", password="x", name="Outsider")
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(outsider, "activities:read activities:write"))

        with self.assertRaises(PermissionDenied):
            tools.post_activity_comment(activity_id=activity.id, text="Should fail")

    def test_list_activity_comments_returns_them_oldest_first(self) -> None:
        athlete = User.objects.create_user(email="mcp-list-comments-athlete@example.cc", password="x", name="Athlete")
        activity = self._new_activity(athlete)
        write_tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))
        write_tools.post_activity_comment(activity_id=activity.id, text="First")
        write_tools.post_activity_comment(activity_id=activity.id, text="Second")

        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))
        result = tools.list_activity_comments(activity_id=activity.id)

        self.assertEqual(len(result["data"]), 2)
        self.assertEqual(result["data"][0]["text"], "First")
        self.assertEqual(result["data"][1]["text"], "Second")

    def test_list_activity_comments_requires_the_activities_read_scope(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-list-comments-scope-athlete@example.cc", password="x", name="Athlete"
        )
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "workouts:write"))

        with self.assertRaises(PermissionDenied):
            tools.list_activity_comments(activity_id=activity.id)

    def test_list_activity_comments_rejects_an_outsider_with_no_share(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-list-comments-outsider-athlete@example.cc", password="x", name="Athlete"
        )
        outsider = User.objects.create_user(
            email="mcp-list-comments-outsider@example.cc", password="x", name="Outsider"
        )
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(outsider, "activities:read"))

        with self.assertRaises(PermissionDenied):
            tools.list_activity_comments(activity_id=activity.id)

    def test_update_activity_renames_it(self) -> None:
        athlete = User.objects.create_user(email="mcp-update-activity@example.cc", password="x", name="Athlete")
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        result = tools.update_activity(activity_id=activity.id, name="The Gorby")

        self.assertEqual(result["name"], "The Gorby")
        activity.refresh_from_db()
        self.assertEqual(activity.name, "The Gorby")

    def test_update_activity_rejects_a_blank_name(self) -> None:
        athlete = User.objects.create_user(email="mcp-update-activity-blank@example.cc", password="x", name="Athlete")
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        with self.assertRaises(ValidationError):
            tools.update_activity(activity_id=activity.id, name="  ")

    def test_update_activity_rejects_an_outsider_with_no_share(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-update-activity-outsider-athlete@example.cc", password="x", name="Athlete"
        )
        outsider = User.objects.create_user(
            email="mcp-update-activity-outsider@example.cc", password="x", name="Outsider"
        )
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(outsider, "activities:read activities:write"))

        with self.assertRaises(PermissionDenied):
            tools.update_activity(activity_id=activity.id, name="Should fail")

    def test_tag_activity_attaches_a_new_tag(self) -> None:
        athlete = User.objects.create_user(email="mcp-tag-activity@example.cc", password="x", name="Athlete")
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        result = tools.tag_activity(activity_id=activity.id, name="VO2 max")

        self.assertIn("VO2 max", result["tags"])

    def test_tag_activity_is_a_no_op_for_an_already_applied_tag(self) -> None:
        athlete = User.objects.create_user(email="mcp-tag-activity-noop@example.cc", password="x", name="Athlete")
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))
        tools.tag_activity(activity_id=activity.id, name="VO2 max")

        result = tools.tag_activity(activity_id=activity.id, name="VO2 max")

        self.assertEqual(result["tags"].count("VO2 max"), 1)

    def test_tag_activity_rejects_an_outsider_with_no_share(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-tag-activity-outsider-athlete@example.cc", password="x", name="Athlete"
        )
        outsider = User.objects.create_user(email="mcp-tag-activity-outsider@example.cc", password="x", name="Outsider")
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(outsider, "activities:read activities:write"))

        with self.assertRaises(PermissionDenied):
            tools.tag_activity(activity_id=activity.id, name="VO2 max")

    def test_mark_duplicate_links_it_and_the_primarys_duplicate_list_picks_it_up(self) -> None:
        athlete = User.objects.create_user(email="mcp-mark-duplicate@example.cc", password="x", name="Athlete")
        primary = self._new_activity(athlete)
        duplicate = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        result = tools.mark_duplicate(activity_id=duplicate.id, primary_id=primary.id)

        self.assertEqual(result["primary_activity_id"], primary.id)
        duplicate.refresh_from_db()
        self.assertEqual(duplicate.primary_activity_id, primary.id)
        self.assertIn(duplicate.id, list(primary.duplicate_activities.values_list("id", flat=True)))

    def test_mark_duplicate_retracts_its_gear_mileage(self) -> None:
        # Issue #498: a duplicate's distance must not double-count on its bike's mileage total
        # alongside its primary's.
        athlete = User.objects.create_user(email="mcp-mark-duplicate-mileage@example.cc", password="x", name="Athlete")
        bike = Bike.objects.create(athlete=athlete, name="Tarmac SL7", distance_km=142)
        primary = self._new_activity(athlete)
        duplicate = self._new_activity(athlete)
        duplicate.bike = bike
        duplicate.distance_km = 42.0
        duplicate.save(update_fields=["bike", "distance_km"])
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        tools.mark_duplicate(activity_id=duplicate.id, primary_id=primary.id)

        bike.refresh_from_db()
        self.assertEqual(bike.distance_km, 100)

    def test_mark_duplicate_rejects_self_link(self) -> None:
        athlete = User.objects.create_user(email="mcp-mark-duplicate-self@example.cc", password="x", name="Athlete")
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        with self.assertRaises(ValidationError):
            tools.mark_duplicate(activity_id=activity.id, primary_id=activity.id)

    def test_mark_duplicate_rejects_an_outsider_with_no_share(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-mark-duplicate-outsider-athlete@example.cc", password="x", name="Athlete"
        )
        outsider = User.objects.create_user(
            email="mcp-mark-duplicate-outsider@example.cc", password="x", name="Outsider"
        )
        primary = self._new_activity(athlete)
        duplicate = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(outsider, "activities:read activities:write"))

        with self.assertRaises(PermissionDenied):
            tools.mark_duplicate(activity_id=duplicate.id, primary_id=primary.id)

    def test_unmark_duplicate_clears_the_link(self) -> None:
        athlete = User.objects.create_user(email="mcp-unmark-duplicate@example.cc", password="x", name="Athlete")
        primary = self._new_activity(athlete)
        duplicate = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))
        tools.mark_duplicate(activity_id=duplicate.id, primary_id=primary.id)

        result = tools.unmark_duplicate(activity_id=duplicate.id)

        self.assertIsNone(result["primary_activity_id"])
        duplicate.refresh_from_db()
        self.assertIsNone(duplicate.primary_activity_id)

    def test_unmark_duplicate_restores_its_gear_mileage(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-unmark-duplicate-mileage@example.cc", password="x", name="Athlete"
        )
        bike = Bike.objects.create(athlete=athlete, name="Tarmac SL7", distance_km=100)
        primary = self._new_activity(athlete)
        duplicate = self._new_activity(athlete)
        duplicate.bike = bike
        duplicate.distance_km = 42.0
        duplicate.save(update_fields=["bike", "distance_km"])
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))
        tools.mark_duplicate(activity_id=duplicate.id, primary_id=primary.id)
        bike.refresh_from_db()
        self.assertEqual(bike.distance_km, 58)

        tools.unmark_duplicate(activity_id=duplicate.id)

        bike.refresh_from_db()
        self.assertEqual(bike.distance_km, 100)

    def test_unmark_duplicate_is_a_no_op_when_not_a_duplicate(self) -> None:
        athlete = User.objects.create_user(email="mcp-unmark-duplicate-noop@example.cc", password="x", name="Athlete")
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        result = tools.unmark_duplicate(activity_id=activity.id)

        self.assertIsNone(result["primary_activity_id"])

    def test_set_primary_swaps_roles_and_repoints_other_siblings(self) -> None:
        athlete = User.objects.create_user(email="mcp-set-primary@example.cc", password="x", name="Athlete")
        primary = self._new_activity(athlete)
        duplicate_a = self._new_activity(athlete)
        duplicate_b = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))
        tools.mark_duplicate(activity_id=duplicate_a.id, primary_id=primary.id)
        duplicate_b.primary_activity = primary
        duplicate_b.save(update_fields=["primary_activity"])

        result = tools.set_primary(activity_id=duplicate_a.id)

        self.assertIsNone(result["primary_activity_id"])
        self.assertCountEqual(result["duplicate_activity_ids"], [primary.id, duplicate_b.id])
        primary.refresh_from_db()
        duplicate_b.refresh_from_db()
        self.assertEqual(primary.primary_activity_id, duplicate_a.id)
        self.assertEqual(duplicate_b.primary_activity_id, duplicate_a.id)

    def test_set_primary_swaps_gear_mileage_between_old_and_new_primary(self) -> None:
        # Issue #498: promoting a duplicate to primary must restore its own gear mileage and
        # retract the (now-demoted) old primary's.
        athlete = User.objects.create_user(email="mcp-set-primary-mileage@example.cc", password="x", name="Athlete")
        bike = Bike.objects.create(athlete=athlete, name="Tarmac SL7", distance_km=142)
        primary = self._new_activity(athlete)
        primary.bike = bike
        primary.distance_km = 40.0
        primary.save(update_fields=["bike", "distance_km"])
        duplicate = self._new_activity(athlete)
        duplicate.bike = bike
        duplicate.distance_km = 42.0
        duplicate.save(update_fields=["bike", "distance_km"])
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))
        tools.mark_duplicate(activity_id=duplicate.id, primary_id=primary.id)
        bike.refresh_from_db()
        self.assertEqual(bike.distance_km, 100)

        tools.set_primary(activity_id=duplicate.id)

        bike.refresh_from_db()
        self.assertEqual(bike.distance_km, 102)

    def test_set_primary_rejects_an_activity_that_is_already_primary(self) -> None:
        athlete = User.objects.create_user(email="mcp-set-primary-already@example.cc", password="x", name="Athlete")
        activity = self._new_activity(athlete)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        with self.assertRaises(ValidationError):
            tools.set_primary(activity_id=activity.id)

    def test_set_primary_rejects_an_outsider_with_no_share(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-set-primary-outsider-athlete@example.cc", password="x", name="Athlete"
        )
        outsider = User.objects.create_user(email="mcp-set-primary-outsider@example.cc", password="x", name="Outsider")
        primary = self._new_activity(athlete)
        duplicate = self._new_activity(athlete)
        duplicate.primary_activity = primary
        duplicate.save(update_fields=["primary_activity"])
        tools = ActivityMCPTools(request=_mcp_request(outsider, "activities:read activities:write"))

        with self.assertRaises(PermissionDenied):
            tools.set_primary(activity_id=duplicate.id)

    def test_list_tags_includes_usage_counts(self) -> None:
        athlete = User.objects.create_user(email="mcp-list-tags@example.cc", password="x", name="Athlete")
        tag = Tag.objects.create(athlete=athlete, name="Race")
        ActivityTag.objects.create(activity=self._new_activity(athlete), tag=tag)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.list_tags()

        self.assertEqual(result["data"], [{"id": tag.id, "name": "Race", "origin": "manual", "color": "", "count": 1}])

    def test_list_tags_counts_combine_activities_and_workouts(self) -> None:
        athlete = User.objects.create_user(email="mcp-list-tags-shared@example.cc", password="x", name="Athlete")
        tag = Tag.objects.create(athlete=athlete, name="Key session")
        ActivityTag.objects.create(activity=self._new_activity(athlete), tag=tag)
        workout = Workout.objects.create(created_by=athlete, name="Long Run", sport="run")
        WorkoutTag.objects.create(workout=workout, tag=tag)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.list_tags()

        self.assertEqual(
            result["data"], [{"id": tag.id, "name": "Key session", "origin": "manual", "color": "", "count": 2}]
        )

    def test_rename_tag_merges_case_insensitively(self) -> None:
        athlete = User.objects.create_user(email="mcp-rename-tag@example.cc", password="x", name="Athlete")
        a1 = self._new_activity(athlete)
        a2 = self._new_activity(athlete)
        old = Tag.objects.create(athlete=athlete, name="race")
        target = Tag.objects.create(athlete=athlete, name="Race")
        ActivityTag.objects.create(activity=a1, tag=old)
        ActivityTag.objects.create(activity=a2, tag=target)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        result = tools.rename_tag(name="race", new_name="Race")

        self.assertEqual(result["id"], target.id)
        self.assertEqual(result["count"], 2)
        self.assertFalse(Tag.objects.filter(id=old.id).exists())

    def test_rename_tag_merge_also_repoints_workout_links(self) -> None:
        athlete = User.objects.create_user(email="mcp-rename-tag-workout@example.cc", password="x", name="Athlete")
        workout = Workout.objects.create(created_by=athlete, name="Long Run", sport="run")
        old = Tag.objects.create(athlete=athlete, name="race")
        target = Tag.objects.create(athlete=athlete, name="Race")
        WorkoutTag.objects.create(workout=workout, tag=old)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        result = tools.rename_tag(name="race", new_name="Race")

        self.assertEqual(result["id"], target.id)
        self.assertTrue(WorkoutTag.objects.filter(workout=workout, tag=target).exists())
        self.assertFalse(Tag.objects.filter(id=old.id).exists())

    def test_rename_tag_rejects_empty_new_name(self) -> None:
        athlete = User.objects.create_user(email="mcp-rename-tag-empty@example.cc", password="x", name="Athlete")
        Tag.objects.create(athlete=athlete, name="Race")
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        with self.assertRaises(ValidationError):
            tools.rename_tag(name="Race", new_name="  ")

    def test_delete_tag_removes_it_and_its_links(self) -> None:
        athlete = User.objects.create_user(email="mcp-delete-tag@example.cc", password="x", name="Athlete")
        activity = self._new_activity(athlete)
        tag = Tag.objects.create(athlete=athlete, name="Race")
        ActivityTag.objects.create(activity=activity, tag=tag)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        result = tools.delete_tag(name="Race")

        self.assertEqual(result, {"deleted": True, "name": "Race"})
        self.assertFalse(Tag.objects.filter(id=tag.id).exists())

    def test_delete_tag_also_removes_workout_links(self) -> None:
        athlete = User.objects.create_user(email="mcp-delete-tag-workout@example.cc", password="x", name="Athlete")
        workout = Workout.objects.create(created_by=athlete, name="Long Run", sport="run")
        tag = Tag.objects.create(athlete=athlete, name="Race")
        WorkoutTag.objects.create(workout=workout, tag=tag)
        tools = ActivityMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        result = tools.delete_tag(name="Race")

        self.assertEqual(result, {"deleted": True, "name": "Race"})
        self.assertFalse(WorkoutTag.objects.filter(tag_id=tag.id).exists())


class AthleteToolsTests(TestCase):
    def test_get_me_returns_the_callers_own_profile(self) -> None:
        athlete = User.objects.create_user(email="mcp-me@example.cc", password="x", name="Athlete", ftp=250)
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.get_me()

        self.assertEqual(result["id"], athlete.id)
        self.assertEqual(result["ftp"], 250)

    def test_get_me_for_a_delegated_coach_returns_the_athletes_profile_not_the_coachs_own(self) -> None:
        athlete = User.objects.create_user(email="mcp-me-athlete@example.cc", password="x", name="Athlete", ftp=250)
        coach = User.objects.create_user(email="mcp-me-coach@example.cc", password="x", name="Coach")
        UserRelationship.objects.create(
            owner=athlete, grantee=coach, role=UserRelationship.ROLE_COACH, status=UserRelationship.STATUS_ACTIVE
        )
        secret = generate_secret()
        pat = PersonalAccessToken.objects.create(
            user=coach,
            name="Delegated",
            prefix=visible_prefix(secret),
            hashed_secret=hash_secret(secret),
            scopes=["activities:read"],
            delegated_athlete=athlete,
        )
        tools = AthleteMCPTools(request=SimpleNamespace(user=coach, auth=pat))

        result = tools.get_me()

        self.assertEqual(result["id"], athlete.id)
        self.assertEqual(result["ftp"], 250)

    def test_get_athlete_zones_wraps_result_in_data_key(self) -> None:
        athlete = User.objects.create_user(email="mcp-zones@example.cc", password="x", name="Athlete")
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.get_athlete_zones()

        self.assertEqual(len(result["data"]), 4)
        self.assertTrue(all("zones" in entry for entry in result["data"]))

    def test_list_best_efforts_rejects_an_unknown_kind(self) -> None:
        athlete = User.objects.create_user(email="mcp-best-efforts@example.cc", password="x", name="Athlete")
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        with self.assertRaises(ValidationError):
            tools.list_best_efforts(kind="not-a-real-kind")

    def test_list_best_efforts_excludes_a_duplicate_marked_activity(self) -> None:
        # Issue #498: a same-ride-twice duplicate's own best-effort row must never be listed.
        athlete = User.objects.create_user(email="mcp-best-efforts-dup@example.cc", password="x", name="Athlete")
        primary = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Primary",
            start_date=timezone.now(),
            moving_time=300,
        )
        duplicate = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Duplicate",
            start_date=timezone.now(),
            moving_time=300,
            primary_activity=primary,
        )
        BestEffort.objects.create(
            athlete=athlete,
            kind="cycling_power",
            window="1min",
            value=999,
            unit="watts",
            date=date.today(),
            activity=duplicate,
        )
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.list_best_efforts(kind="cycling_power")

        windows = {e["window"] for e in result["data"]}
        self.assertNotIn("1min", windows)

    def test_list_best_efforts_include_duplicates_overrides_the_default_exclusion(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-best-efforts-include-dup@example.cc", password="x", name="Athlete"
        )
        primary = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Primary",
            start_date=timezone.now(),
            moving_time=300,
        )
        duplicate = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Duplicate",
            start_date=timezone.now(),
            moving_time=300,
            primary_activity=primary,
        )
        BestEffort.objects.create(
            athlete=athlete,
            kind="cycling_power",
            window="1min",
            value=999,
            unit="watts",
            date=date.today(),
            activity=duplicate,
        )
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.list_best_efforts(kind="cycling_power", include_duplicates=True)

        windows = {e["window"] for e in result["data"]}
        self.assertIn("1min", windows)

    def test_list_threshold_history_returns_the_full_ledger_most_recent_first(self) -> None:
        athlete = User.objects.create_user(email="mcp-threshold-history@example.cc", password="x", name="Athlete")
        ThresholdHistory.objects.create(
            athlete=athlete,
            field="ftp",
            value_numeric=250,
            effective_from=date(2026, 1, 1),
            current_from=date(2026, 1, 1),
            kind="manual",
        )
        ThresholdHistory.objects.create(
            athlete=athlete,
            field="ftp",
            value_numeric=260,
            effective_from=date(2026, 2, 1),
            current_from=date(2026, 2, 1),
            kind="manual",
        )
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.list_threshold_history(field="ftp")

        self.assertEqual(result["field"], "ftp")
        self.assertEqual([e["value"] for e in result["data"]], [260, 250])
        self.assertEqual(result["data"][0]["kind"], "manual")
        self.assertEqual(result["data"][0]["effective_from"], "2026-02-01")

    def test_list_threshold_history_filters_by_date_range(self) -> None:
        athlete = User.objects.create_user(email="mcp-threshold-history-range@example.cc", password="x", name="Athlete")
        ThresholdHistory.objects.create(
            athlete=athlete,
            field="ftp",
            value_numeric=240,
            effective_from=date(2025, 1, 1),
            current_from=date(2025, 1, 1),
            kind="manual",
        )
        in_range = ThresholdHistory.objects.create(
            athlete=athlete,
            field="ftp",
            value_numeric=250,
            effective_from=date(2026, 1, 1),
            current_from=date(2026, 1, 1),
            kind="manual",
        )
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.list_threshold_history(field="ftp", from_date="2025-06-01", to_date="2026-06-01")

        self.assertEqual(len(result["data"]), 1)
        self.assertEqual(result["data"][0]["value"], in_range.value_numeric)

    def test_list_threshold_candidates_classifies_each_activity(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-threshold-candidates@example.cc", password="x", name="Athlete", ftp=200
        )

        def make_ride(name: str, start_date, power: int, duration_seconds: int = 1200) -> Activity:
            activity = Activity.objects.create(
                id=generate_id("act"),
                athlete=athlete,
                sport="bike",
                name=name,
                start_date=start_date,
                moving_time=duration_seconds,
            )
            for t in range(duration_seconds):
                Record.objects.create(activity=activity, t=t, ts=start_date + timedelta(seconds=t), power=power)
            return activity

        qualified = make_ride("Qualified", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), 230)
        rejected = make_ride("Rejected", datetime(2026, 1, 5, 7, 0, tzinfo=UTC), 422)
        accepted = make_ride("Accepted", datetime(2026, 1, 10, 7, 0, tzinfo=UTC), 422)
        AcceptedThresholdCandidate.objects.create(athlete=athlete, field="ftp", activity_id=accepted.id)
        too_short = make_ride("TooShort", datetime(2026, 1, 15, 7, 0, tzinfo=UTC), 230, duration_seconds=600)
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.list_threshold_candidates(field="ftp", from_date="2026-01-01", to_date="2026-01-31")

        by_id = {c["activity_id"]: c for c in result["data"]}
        self.assertEqual(by_id[qualified.id]["status"], "qualified")
        self.assertEqual(by_id[rejected.id]["status"], "rejected_sanity")
        self.assertEqual(by_id[accepted.id]["status"], "accepted")
        self.assertEqual(by_id[too_short.id]["status"], "too_short")
        self.assertIsNone(by_id[too_short.id]["implied_value"])

    def test_list_threshold_candidates_excludes_a_duplicate_marked_activity(self) -> None:
        # Issue #498: a same-ride-twice duplicate shouldn't appear at all - not even as a
        # classified ("qualified"/"rejected_sanity") row, since it's not a real second effort.
        athlete = User.objects.create_user(
            email="mcp-threshold-candidates-dup@example.cc", password="x", name="Athlete", ftp=200
        )

        def make_ride(name: str, start_date, power: int, duration_seconds: int = 1200) -> Activity:
            activity = Activity.objects.create(
                id=generate_id("act"),
                athlete=athlete,
                sport="bike",
                name=name,
                start_date=start_date,
                moving_time=duration_seconds,
            )
            for t in range(duration_seconds):
                Record.objects.create(activity=activity, t=t, ts=start_date + timedelta(seconds=t), power=power)
            return activity

        primary = make_ride("Primary", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), 230)
        duplicate = make_ride("Duplicate", datetime(2026, 1, 1, 7, 0, tzinfo=UTC), 230)
        duplicate.primary_activity = primary
        duplicate.save(update_fields=["primary_activity"])
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.list_threshold_candidates(field="ftp", from_date="2026-01-01", to_date="2026-01-31")

        activity_ids = {c["activity_id"] for c in result["data"]}
        self.assertIn(primary.id, activity_ids)
        self.assertNotIn(duplicate.id, activity_ids)

        result_with_dup = tools.list_threshold_candidates(
            field="ftp", from_date="2026-01-01", to_date="2026-01-31", include_duplicates=True
        )
        self.assertIn(duplicate.id, {c["activity_id"] for c in result_with_dup["data"]})

    def test_list_threshold_candidates_treats_an_activity_with_no_records_as_too_short(self) -> None:
        # issue #500: a missing/partial record stream (here, no records at all) must classify as
        # too_short rather than raising - candidate_statuses now batch-fetches records per chunk
        # of activities (threshold_history._batched_records_for) instead of one query per
        # activity, so an activity with literally no rows has to fall back to an empty list, not
        # a missing-key exception.
        athlete = User.objects.create_user(
            email="mcp-threshold-candidates-empty-stream@example.cc", password="x", name="Athlete", ftp=200
        )
        no_records = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="No stream",
            start_date=datetime(2026, 1, 1, 7, 0, tzinfo=UTC),
            moving_time=1200,
        )
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.list_threshold_candidates(field="ftp", from_date="2026-01-01", to_date="2026-01-31")

        self.assertEqual(len(result["data"]), 1)
        self.assertEqual(result["data"][0]["activity_id"], no_records.id)
        self.assertEqual(result["data"][0]["status"], "too_short")
        self.assertIsNone(result["data"][0]["implied_value"])

    def test_list_threshold_candidates_classifies_every_activity_across_multiple_record_batches(self) -> None:
        # issue #500's actual fix: candidate_statuses batches its record fetch in chunks (see
        # threshold_history._RECORD_BATCH_SIZE) instead of one query per activity, to avoid
        # record's ts-partition fanout a per-activity, no-ts-predicate query causes at scale.
        # More activities than one chunk holds, so this only passes if every activity still gets
        # its own records correctly - not just the ones in the first chunk.
        athlete = User.objects.create_user(
            email="mcp-threshold-candidates-many-batches@example.cc", password="x", name="Athlete", ftp=200
        )

        def make_ride(name: str, start_date, power: int, duration_seconds: int = 1200) -> Activity:
            activity = Activity.objects.create(
                id=generate_id("act"),
                athlete=athlete,
                sport="bike",
                name=name,
                start_date=start_date,
                moving_time=duration_seconds,
            )
            for t in range(duration_seconds):
                Record.objects.create(activity=activity, t=t, ts=start_date + timedelta(seconds=t), power=power)
            return activity

        activity_count = 45
        activities = [
            make_ride(f"Ride {i}", datetime(2026, 1, 1, 7, 0, tzinfo=UTC) + timedelta(days=i), 230)
            for i in range(activity_count)
        ]
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.list_threshold_candidates(
            field="ftp", from_date="2026-01-01", to_date=(date(2026, 1, 1) + timedelta(days=activity_count)).isoformat()
        )

        by_id = {c["activity_id"]: c for c in result["data"]}
        self.assertEqual(len(result["data"]), activity_count)
        for activity in activities:
            entry = by_id[activity.id]
            self.assertEqual(entry["status"], "qualified", f"activity {activity.id}")
            self.assertEqual(entry["implied_value"], round(0.95 * 230))

    def test_preview_threshold_decay_models_a_decayed_ledger_without_writing_anything(self) -> None:
        """Issue #487: never writes to the ledger, and uses tau_days/min_pct/max_pct in place of
        the athlete's own saved settings when given."""
        athlete = User.objects.create_user(
            email="mcp-preview-decay@example.cc",
            password="x",
            name="Athlete",
            threshold_window_days=10,
            threshold_sanity_pct=50,
            threshold_decay_enabled=True,
            threshold_decay_tau_days=5,
            threshold_decay_min_pct=3,
            threshold_decay_max_pct=12,
        )
        start = datetime(2026, 1, 1, 7, 0, tzinfo=UTC)
        activity = Activity.objects.create(
            id=generate_id("act"), athlete=athlete, sport="bike", name="Ride", start_date=start, moving_time=1200
        )
        for t in range(1200):
            Record.objects.create(activity=activity, t=t, ts=start + timedelta(seconds=t), power=260)
        recompute_for_activity(activity)
        athlete.refresh_from_db()
        rows_before = ThresholdHistory.objects.filter(athlete=athlete, field="ftp").count()
        ftp_before = athlete.ftp
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))
        expiry = date(2026, 1, 1) + timedelta(days=athlete.threshold_window_days + 1)
        to_date = expiry + timedelta(days=30)
        result = tools.preview_threshold_decay(field="ftp", from_date=str(expiry), to_date=str(to_date), tau_days=30)

        self.assertEqual(result["field"], "ftp")
        self.assertEqual(result["settings_used"]["tau_days"], 30)
        self.assertEqual(result["settings_used"]["min_pct"], 3)
        self.assertEqual(result["settings_used"]["max_pct"], 12)
        self.assertGreater(len(result["data"]), 0)
        self.assertIn("decayed", {step["kind"] for step in result["data"]})
        self.assertEqual(result["value_at_to"], result["data"][-1]["value"])
        self.assertEqual(ThresholdHistory.objects.filter(athlete=athlete, field="ftp").count(), rows_before)
        athlete.refresh_from_db()
        self.assertEqual(athlete.ftp, ftp_before)

    def test_preview_threshold_decay_rejects_an_unknown_field(self) -> None:
        athlete = User.objects.create_user(email="mcp-preview-decay-field@example.cc", password="x", name="Athlete")
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        with self.assertRaises(ValidationError):
            tools.preview_threshold_decay(field="not_a_field", from_date="2026-01-01", to_date="2026-02-01")

    def test_preview_threshold_decay_rejects_from_date_after_to_date(self) -> None:
        athlete = User.objects.create_user(email="mcp-preview-decay-range@example.cc", password="x", name="Athlete")
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        with self.assertRaises(ValidationError):
            tools.preview_threshold_decay(field="ftp", from_date="2026-02-01", to_date="2026-01-01")

    def test_preview_threshold_decay_rejects_a_tau_days_override_that_would_divide_by_zero(self) -> None:
        athlete = User.objects.create_user(email="mcp-preview-decay-tau-zero@example.cc", password="x", name="Athlete")
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        with self.assertRaises(ValidationError):
            tools.preview_threshold_decay(field="ftp", from_date="2026-01-01", to_date="2026-02-01", tau_days=0)

    def test_preview_threshold_decay_rejects_an_out_of_range_tau_days_override(self) -> None:
        athlete = User.objects.create_user(email="mcp-preview-decay-tau-range@example.cc", password="x", name="Athlete")
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        with self.assertRaises(ValidationError):
            tools.preview_threshold_decay(field="ftp", from_date="2026-01-01", to_date="2026-02-01", tau_days=200)

    def test_preview_threshold_decay_rejects_min_pct_exceeding_max_pct(self) -> None:
        athlete = User.objects.create_user(email="mcp-preview-decay-min-max@example.cc", password="x", name="Athlete")
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        with self.assertRaises(ValidationError):
            tools.preview_threshold_decay(
                field="ftp", from_date="2026-01-01", to_date="2026-02-01", min_pct=20, max_pct=5
            )

    def test_preview_threshold_decay_falls_back_to_the_athletes_saved_min_max_for_the_cross_check(self) -> None:
        """The athlete's own saved min_pct/max_pct (3/12) are already consistent - overriding
        only max_pct down to 1 (below the saved min_pct) must still be caught, proving the
        cross-check uses the *effective* value, not just the two params given in this call."""
        athlete = User.objects.create_user(
            email="mcp-preview-decay-min-max-effective@example.cc",
            password="x",
            name="Athlete",
            threshold_decay_min_pct=3,
            threshold_decay_max_pct=12,
        )
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        with self.assertRaises(ValidationError):
            tools.preview_threshold_decay(field="ftp", from_date="2026-01-01", to_date="2026-02-01", max_pct=1)

    def _bike_ride(self, athlete, start_date, power, seconds=3600):
        activity = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Ride",
            start_date=start_date,
            moving_time=seconds,
        )
        for t in range(0, seconds, 30):
            Record.objects.create(activity=activity, t=t, ts=start_date + timedelta(seconds=t), power=power)
        return activity

    def test_list_activity_above_z2_load_reports_a_value_per_activity_in_range(self) -> None:
        athlete = User.objects.create_user(email="mcp-above-z2-load@example.cc", password="x", name="Athlete")
        ThresholdHistory.objects.create(
            athlete=athlete,
            field="ftp",
            value_numeric=260,
            effective_from=date(2026, 1, 1),
            current_from=date(2026, 1, 1),
            kind="measured",
        )
        above = self._bike_ride(athlete, datetime(2026, 2, 1, 7, 0, tzinfo=UTC), power=round(0.80 * 260))
        below = self._bike_ride(athlete, datetime(2026, 2, 2, 7, 0, tzinfo=UTC), power=round(0.50 * 260))
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.list_activity_above_z2_load(field="ftp", from_date="2026-02-01", to_date="2026-02-28")

        self.assertEqual(result["field"], "ftp")
        by_id = {row["activity_id"]: row for row in result["data"]}
        self.assertGreater(by_id[above.id]["above_z2_load"], 0.0)
        self.assertEqual(by_id[below.id]["above_z2_load"], 0.0)

    def test_list_activity_above_z2_load_reports_null_with_no_in_effect_anchor(self) -> None:
        athlete = User.objects.create_user(email="mcp-above-z2-load-null@example.cc", password="x", name="Athlete")
        activity = self._bike_ride(athlete, datetime(2026, 2, 1, 7, 0, tzinfo=UTC), power=220)
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.list_activity_above_z2_load(field="ftp", from_date="2026-02-01", to_date="2026-02-28")

        self.assertIsNone(result["data"][0]["above_z2_load"])
        self.assertEqual(result["data"][0]["activity_id"], activity.id)

    def test_list_activity_above_z2_load_applies_an_explicit_reference_to_every_activity(self) -> None:
        athlete = User.objects.create_user(email="mcp-above-z2-load-reference@example.cc", password="x", name="Athlete")
        self._bike_ride(athlete, datetime(2026, 2, 1, 7, 0, tzinfo=UTC), power=round(0.80 * 300))
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.list_activity_above_z2_load(
            field="ftp", from_date="2026-02-01", to_date="2026-02-28", reference=300
        )

        # No ThresholdHistory row exists at all - without the override this would be null.
        self.assertGreater(result["data"][0]["above_z2_load"], 0.0)

    def test_list_activity_above_z2_load_excludes_duplicates_by_default(self) -> None:
        athlete = User.objects.create_user(email="mcp-above-z2-load-dup@example.cc", password="x", name="Athlete")
        primary = self._bike_ride(athlete, datetime(2026, 2, 1, 7, 0, tzinfo=UTC), power=220)
        duplicate = self._bike_ride(athlete, datetime(2026, 2, 1, 7, 0, tzinfo=UTC), power=220)
        duplicate.primary_activity = primary
        duplicate.save(update_fields=["primary_activity"])
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        default_result = tools.list_activity_above_z2_load(field="ftp", from_date="2026-02-01", to_date="2026-02-28")
        with_dup_result = tools.list_activity_above_z2_load(
            field="ftp", from_date="2026-02-01", to_date="2026-02-28", include_duplicates=True
        )

        self.assertEqual(len(default_result["data"]), 1)
        self.assertEqual(len(with_dup_result["data"]), 2)

    def test_list_activity_above_z2_load_rejects_an_unknown_field(self) -> None:
        athlete = User.objects.create_user(email="mcp-above-z2-load-field@example.cc", password="x", name="Athlete")
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        with self.assertRaises(ValidationError):
            tools.list_activity_above_z2_load(field="not_a_field", from_date="2026-01-01", to_date="2026-02-01")

    def test_list_activity_above_z2_load_rejects_from_date_after_to_date(self) -> None:
        athlete = User.objects.create_user(email="mcp-above-z2-load-range@example.cc", password="x", name="Athlete")
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        with self.assertRaises(ValidationError):
            tools.list_activity_above_z2_load(field="ftp", from_date="2026-02-01", to_date="2026-01-01")

    def test_get_fitness_trend_sport_filter_excludes_other_sports(self) -> None:
        athlete = User.objects.create_user(email="mcp-fitness-trend-sport@example.cc", password="x", name="Athlete")
        today = timezone.now().date()
        Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Ride",
            start_date=timezone.now(),
            tss=100,
        )
        Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="run",
            name="Run",
            start_date=timezone.now(),
            tss=50,
        )
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        bike_only = tools.get_fitness_trend(from_date=str(today), to_date=str(today), sport="bike")
        combined = tools.get_fitness_trend(from_date=str(today), to_date=str(today))

        self.assertLess(bike_only["data"][0]["ctl"], combined["data"][0]["ctl"])

    def test_get_fitness_trend_include_duplicates_counts_the_duplicates_tss_too(self) -> None:
        # Issue #498: a same-ride-twice duplicate's TSS never counts by default; include_duplicates
        # is an ad-hoc override, e.g. to see how inflated the trend used to look before a pair
        # was resolved.
        athlete = User.objects.create_user(email="mcp-fitness-trend-dup@example.cc", password="x", name="Athlete")
        today = timezone.now().date()
        primary = Activity.objects.create(
            id=generate_id("act"), athlete=athlete, sport="bike", name="Primary", start_date=timezone.now(), tss=100
        )
        Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="bike",
            name="Duplicate",
            start_date=timezone.now(),
            tss=85,
            primary_activity=primary,
        )
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        default_result = tools.get_fitness_trend(from_date=str(today), to_date=str(today))
        with_dup_result = tools.get_fitness_trend(from_date=str(today), to_date=str(today), include_duplicates=True)

        self.assertLess(default_result["data"][0]["ctl"], with_dup_result["data"][0]["ctl"])

    def test_get_fitness_trend_rejects_an_unknown_sport(self) -> None:
        athlete = User.objects.create_user(email="mcp-fitness-trend-bad-sport@example.cc", password="x", name="Athlete")
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        with self.assertRaises(ValidationError):
            tools.get_fitness_trend(sport="triathlon")

    def test_get_fitness_trend_intensity_above_z2_is_built_from_above_z2_load_not_tss(self) -> None:
        athlete = User.objects.create_user(email="mcp-fitness-trend-above-z2@example.cc", password="x", name="Athlete")
        ThresholdHistory.objects.create(
            athlete=athlete,
            field="ftp",
            value_numeric=260,
            effective_from=date(2026, 1, 1),
            current_from=date(2026, 1, 1),
            kind="measured",
        )
        today = date(2026, 2, 1)
        start = datetime(2026, 2, 1, 7, 0, tzinfo=UTC)
        # tss deliberately left at its default (0) - the above_z2 series must not be reading it.
        activity = Activity.objects.create(
            id=generate_id("act"), athlete=athlete, sport="bike", name="Ride", start_date=start, moving_time=1200
        )
        for t in range(1200):
            Record.objects.create(activity=activity, t=t, ts=start + timedelta(seconds=t), power=round(0.80 * 260))
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        above_z2 = tools.get_fitness_trend(from_date=str(today), to_date=str(today), intensity="above_z2")
        regular = tools.get_fitness_trend(from_date=str(today), to_date=str(today))

        self.assertGreater(above_z2["data"][0]["ctl"], 0.0)
        self.assertEqual(regular["data"][0]["ctl"], 0.0)  # tss is 0 - confirms these are two distinct series

    def test_get_fitness_trend_rejects_an_unknown_intensity(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-fitness-trend-bad-intensity@example.cc", password="x", name="Athlete"
        )
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        with self.assertRaises(ValidationError):
            tools.get_fitness_trend(intensity="above_z3")

    def test_get_fitness_trend_intensity_above_z2_rejects_a_non_bike_sport(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-fitness-trend-intensity-sport@example.cc", password="x", name="Athlete"
        )
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        with self.assertRaises(ValidationError):
            tools.get_fitness_trend(sport="run", intensity="above_z2")

    def test_get_fitness_trend_intensity_above_z2_allows_sport_bike_explicitly(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-fitness-trend-intensity-bike@example.cc", password="x", name="Athlete"
        )
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.get_fitness_trend(sport="bike", intensity="above_z2")  # must not raise

        self.assertEqual(result["data"][0]["ctl"], 0.0)

    def test_get_threshold_settings_returns_the_athletes_settings(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-threshold-settings@example.cc",
            password="x",
            name="Athlete",
            threshold_window_days=60,
            threshold_sanity_pct=20,
        )
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.get_threshold_settings()

        self.assertEqual(result["threshold_window_days"], 60)
        self.assertEqual(result["threshold_sanity_pct"], 20)
        self.assertEqual(result["ftp_calculation_method"], athlete.ftp_calculation_method)
        self.assertEqual(result["running_power_source"], athlete.running_power_source)
        self.assertFalse(result["threshold_decay_enabled"])
        self.assertEqual(result["threshold_decay_tau_days"], athlete.threshold_decay_tau_days)
        self.assertEqual(result["threshold_decay_min_pct"], athlete.threshold_decay_min_pct)
        self.assertEqual(result["threshold_decay_max_pct"], athlete.threshold_decay_max_pct)

    def test_update_threshold_settings_changes_only_the_settings_passed(self) -> None:
        """Issue #499: the MCP counterpart of editing these settings in Preferences."""
        athlete = User.objects.create_user(
            email="mcp-threshold-settings-update@example.cc", password="x", name="Athlete", threshold_sanity_pct=20
        )
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        result = tools.update_threshold_settings(
            threshold_window_days=90,
            bike_power_source="pedals",
            ftp_calculation_method="sixty_min_direct",
            threshold_decay_enabled=True,
            threshold_decay_tau_days=30,
        )

        self.assertEqual(result["threshold_window_days"], 90)
        self.assertEqual(result["bike_power_source"], "pedals")
        self.assertEqual(result["ftp_calculation_method"], "sixty_min_direct")
        self.assertTrue(result["threshold_decay_enabled"])
        self.assertEqual(result["threshold_decay_tau_days"], 30)
        self.assertEqual(result["threshold_sanity_pct"], 20)  # not passed, so unchanged
        athlete.refresh_from_db()
        self.assertEqual(athlete.threshold_window_days, 90)
        self.assertEqual(athlete.bike_power_source, "pedals")
        self.assertTrue(athlete.threshold_decay_enabled)
        self.assertEqual(athlete.threshold_sanity_pct, 20)

    def test_update_threshold_settings_rejects_invalid_values(self) -> None:
        athlete = User.objects.create_user(email="mcp-threshold-settings-bad@example.cc", password="x", name="Athlete")
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        for kwargs in (
            {},
            {"threshold_window_days": 0},
            {"threshold_sanity_pct": 101},
            {"bike_power_source": "not-a-source"},
            {"ftp_calculation_method": "not-a-method"},
            {"threshold_decay_tau_days": 5},
            {"threshold_decay_min_pct": 8, "threshold_decay_max_pct": 4},
            {"bike_power_source": "PEDALS"},  # exact lowercase values only, same as Java
            {"threshold_window_days": 90, "threshold_decay_tau_days": 5},  # nothing applied
            {"threshold_decay_max_pct": 2},  # below the stored min (3)
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValidationError):
                tools.update_threshold_settings(**kwargs)
        athlete.refresh_from_db()
        self.assertEqual(athlete.threshold_window_days, 112)

    def test_update_threshold_settings_requires_activities_write_scope(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-threshold-settings-scope@example.cc", password="x", name="Athlete"
        )
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        with self.assertRaises(PermissionDenied):
            tools.update_threshold_settings(threshold_window_days=90)

    def test_get_import_settings_returns_the_athletes_overlap_handling(self) -> None:
        athlete = User.objects.create_user(
            email="mcp-import-settings@example.cc", password="x", name="Athlete", overlap_handling="mark"
        )
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.get_import_settings()

        self.assertEqual(result, {"overlap_handling": "mark"})

    def test_update_import_settings_changes_the_athletes_overlap_handling(self) -> None:
        athlete = User.objects.create_user(email="mcp-import-settings-update@example.cc", password="x", name="Athlete")
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        result = tools.update_import_settings(overlap_handling="flag")

        self.assertEqual(result, {"overlap_handling": "flag"})
        athlete.refresh_from_db()
        self.assertEqual(athlete.overlap_handling, "flag")

    def test_update_import_settings_rejects_an_unknown_value(self) -> None:
        athlete = User.objects.create_user(email="mcp-import-settings-bad@example.cc", password="x", name="Athlete")
        tools = AthleteMCPTools(request=_mcp_request(athlete, "activities:read activities:write"))

        with self.assertRaises(ValidationError):
            tools.update_import_settings(overlap_handling="not-a-real-mode")


class GearAndRaceToolsTests(TestCase):
    def test_list_bikes_wraps_empty_result_in_data_key(self) -> None:
        athlete = User.objects.create_user(email="mcp-bikes@example.cc", password="x", name="Athlete")
        tools = GearMCPTools(request=_mcp_request(athlete, "activities:read"))

        self.assertEqual(tools.list_bikes(), {"data": []})

    def test_list_races_requires_activities_read_scope(self) -> None:
        athlete = User.objects.create_user(email="mcp-races-scope@example.cc", password="x", name="Athlete")
        tools = RaceMCPTools(request=_mcp_request(athlete, "workouts:write"))

        with self.assertRaises(PermissionDenied):
            tools.list_races()

    def test_get_race_custom_splits_uses_the_races_own_goal_pace(self) -> None:
        from races.models import Race

        athlete = User.objects.create_user(email="mcp-race-custom-splits@example.cc", password="x", name="Athlete")
        activity = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="run",
            name="5k time trial",
            start_date=timezone.now(),
            moving_time=1500,
            distance_km=5.0,
        )
        for t in range(0, 1501, 10):
            Record.objects.create(
                activity=activity,
                t=t,
                ts=activity.start_date + timedelta(seconds=t),
                distance_km=round(t / 300, 4),
            )
        race = Race.objects.create(
            athlete=athlete,
            name="5k",
            date=activity.start_date.date(),
            activity=activity,
            distance_km=5.0,
            goal_time=timedelta(minutes=25),  # exactly 300s/km goal pace
        )

        tools = RaceMCPTools(request=_mcp_request(athlete, "activities:read"))
        result = tools.get_race_custom_splits(race_id=race.id, steps=[{"end_type": "distance", "distance": "1km"}])

        self.assertEqual(result["ref"], "goal")
        self.assertAlmostEqual(result["splits"][0]["delta_vs_ref_s_per_km"], 0.0, delta=0.5)

    def test_get_race_custom_splits_rejects_malformed_steps(self) -> None:
        from races.models import Race

        athlete = User.objects.create_user(email="mcp-race-custom-splits-bad@example.cc", password="x", name="Athlete")
        activity = Activity.objects.create(
            id=generate_id("act"),
            athlete=athlete,
            sport="run",
            name="Run",
            start_date=timezone.now(),
            moving_time=100,
            distance_km=1,
        )
        race = Race.objects.create(athlete=athlete, name="Race", date=activity.start_date.date(), activity=activity)

        tools = RaceMCPTools(request=_mcp_request(athlete, "activities:read"))
        with self.assertRaises(ValidationError):
            tools.get_race_custom_splits(race_id=race.id, steps=[{"end_type": "time"}])

    def test_get_race_custom_splits_unknown_race_returns_not_found_error(self) -> None:
        athlete = User.objects.create_user(email="mcp-race-custom-splits-404@example.cc", password="x", name="Athlete")
        tools = RaceMCPTools(request=_mcp_request(athlete, "activities:read"))

        result = tools.get_race_custom_splits(
            race_id="race_doesnotexist", steps=[{"end_type": "time", "duration_s": 60}]
        )
        self.assertEqual(result, {"error": "not_found"})
