from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User, UserRelationship
from activities.models import Activity, ActivityTag, Lap, Record, Tag
from authn.jwt_utils import mint_jwt
from authn.oauth_utils import issue_token_pair

from .calculations import (
    compute_chart_preview,
    compute_duration_and_tss,
    flatten_persisted_steps,
    normalize_power_units,
    resolve_target_style,
)
from .inference import Group, LeafCandidate, _compress_pass, infer_workout
from .match_scan import (
    SMOOTHING_WINDOW_SECONDS,
    _smooth_power_series,
    build_expected_curve,
    correlate_activity,
    correlate_laps,
    correlate_records_by_step_boundary,
    pearson,
    rank_workouts_for_activity,
    scannability_error,
    total_planned_distance_meters,
)
from .models import Workout, WorkoutMatchScan, WorkoutStep

workouts_urlconf = override_settings(ROOT_URLCONF="workouts.urls")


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


class ComputeDurationAndTssTests(TestCase):
    def test_worked_example_repeat_group(self):
        steps = [
            {
                "kind": "repeat",
                "repeat": 4,
                "children": [
                    {
                        "kind": "block",
                        "end_type": "time",
                        "duration": 300,
                        "target_type": "power",
                        "target_low": 100,
                        "target_high": 100,
                    }
                ],
            }
        ]
        duration, tss = compute_duration_and_tss(steps)
        self.assertEqual(duration, 1200)
        self.assertEqual(tss, 33)

    def test_distance_and_manual_steps_contribute_zero_duration(self):
        steps = [
            {
                "kind": "block",
                "end_type": "distance",
                "distance": 5000,
                "target_type": "power",
                "target_low": 100,
                "target_high": 100,
            },
            {"kind": "block", "end_type": "manual", "target_type": "open"},
        ]
        duration, tss = compute_duration_and_tss(steps)
        self.assertEqual(duration, 0)
        self.assertEqual(tss, 0)

    def test_flat_leaf_step(self):
        steps = [
            {
                "kind": "block",
                "end_type": "time",
                "duration": 60,
                "target_type": "power",
                "target_low": 50,
                "target_high": 50,
            }
        ]
        duration, _tss = compute_duration_and_tss(steps)
        self.assertEqual(duration, 60)

    def test_ramp_uses_low_high_midpoint(self):
        steps = [
            {
                "kind": "block",
                "end_type": "time",
                "duration": 3600,
                "target_type": "power",
                "target_low": 50,
                "target_high": 70,
            }
        ]
        duration, tss = compute_duration_and_tss(steps)
        self.assertEqual(duration, 3600)
        self.assertEqual(tss, 36)  # midpoint 60% FTP -> (60/100)^2 * 100

    def test_nested_repeat_groups_multiply_and_sum(self):
        steps = [
            {
                "kind": "repeat",
                "repeat": 2,
                "children": [
                    {
                        "kind": "repeat",
                        "repeat": 4,
                        "children": [
                            {
                                "kind": "block",
                                "end_type": "time",
                                "duration": 240,
                                "target_type": "power",
                                "target_low": 100,
                                "target_high": 100,
                            }
                        ],
                    },
                    {
                        "kind": "rec",
                        "end_type": "time",
                        "duration": 200,
                        "target_type": "power",
                        "target_low": 50,
                        "target_high": 50,
                    },
                ],
            }
        ]
        duration, tss = compute_duration_and_tss(steps)
        self.assertEqual(duration, 2 * (4 * 240 + 200))
        self.assertEqual(tss, 56)


class EstimateDistanceDurationTests(TestCase):
    """Regression coverage for a real bug found live: a running workout's distance-ended
    interval blocks (e.g. "4km at 80-85% CP") contributed zero duration/TSS, since the calc
    had no pace assumption to convert distance to time - even though running power % and
    threshold-pace % share the same %-of-60min-effort scale (see athletes/zones.py's
    DEFAULT_PACE_ZONES), so a real estimate is available whenever the athlete has a threshold
    pace set. Scoped to sport == "run" only - a cyclist's speed for a given %FTP is too
    dependent on terrain/aero for the same assumption to hold.
    """

    def test_distance_power_step_infers_duration_and_tss_from_threshold_pace(self):
        steps = [
            {
                "kind": "block",
                "end_type": "distance",
                "distance": 4000,
                "target_type": "power",
                "target_low": 80,
                "target_high": 85,
            }
        ]
        duration, tss = compute_duration_and_tss(steps, "run", 275)
        self.assertEqual(duration, 1333)  # 4km @ (275 * 100/82.5) = 333.33s/km
        self.assertEqual(tss, 25)

    def test_distance_pace_step_infers_duration(self):
        steps = [
            {
                "kind": "block",
                "end_type": "distance",
                "distance": 1000,
                "target_type": "pace",
                "target_low": 105,
                "target_high": 106,
            }
        ]
        duration, _tss = compute_duration_and_tss(steps, "run", 275)
        self.assertEqual(duration, 261)  # 1km @ (275 * 100/105.5) = 260.66s/km

    def test_bike_distance_power_step_still_contributes_zero(self):
        steps = [
            {
                "kind": "block",
                "end_type": "distance",
                "distance": 40000,
                "target_type": "power",
                "target_low": 90,
                "target_high": 90,
            }
        ]
        duration, tss = compute_duration_and_tss(steps, "bike", 275)
        self.assertEqual(duration, 0)
        self.assertEqual(tss, 0)

    def test_no_pace_reference_still_contributes_zero(self):
        steps = [
            {
                "kind": "block",
                "end_type": "distance",
                "distance": 4000,
                "target_type": "power",
                "target_low": 80,
                "target_high": 85,
            }
        ]
        duration, tss = compute_duration_and_tss(steps, "run", None)
        self.assertEqual(duration, 0)
        self.assertEqual(tss, 0)

    def test_chart_preview_uses_inferred_duration_for_distance_steps(self):
        steps = [
            {
                "kind": "block",
                "end_type": "distance",
                "distance": 4000,
                "target_type": "power",
                "target_low": 80,
                "target_high": 85,
            }
        ]
        preview = compute_chart_preview(steps, "run", 275)
        self.assertEqual(preview[0]["duration_seconds"], 1333)


class PaceTssMatchesPowerTests(TestCase):
    """Regression coverage for a real underestimate found live: TSS is defined so 1 hour at
    threshold (IF=1.0) is 100 - `pace` targets used a flatter linear formula that gave 80
    instead, and understated harder efforts progressively more (not squared like `power`).
    `pace` now uses the same IF^2 * 100 formula as `power`.
    """

    def test_one_hour_at_threshold_pace_scores_100_tss(self):
        steps = [
            {
                "kind": "block",
                "end_type": "time",
                "duration": 3600,
                "target_type": "pace",
                "target_low": 100,
                "target_high": 100,
            }
        ]
        _duration, tss = compute_duration_and_tss(steps)
        self.assertEqual(tss, 100)

    def test_pace_and_power_targets_score_the_same_tss_at_equal_intensity(self):
        pace_steps = [
            {
                "kind": "block",
                "end_type": "time",
                "duration": 1800,
                "target_type": "pace",
                "target_low": 105,
                "target_high": 105,
            }
        ]
        power_steps = [
            {
                "kind": "block",
                "end_type": "time",
                "duration": 1800,
                "target_type": "power",
                "target_low": 105,
                "target_high": 105,
            }
        ]
        self.assertEqual(compute_duration_and_tss(pace_steps), compute_duration_and_tss(power_steps))

    def test_hr_target_still_uses_the_flatter_approximation(self):
        steps = [
            {
                "kind": "block",
                "end_type": "time",
                "duration": 3600,
                "target_type": "hr",
                "target_low": 100,
                "target_high": 100,
            }
        ]
        _duration, tss = compute_duration_and_tss(steps)
        self.assertEqual(tss, 80)  # unchanged: hours * (avg/100) * 80


class FlattenPersistedStepsTests(TestCase):
    """`flatten_persisted_steps` walks real persisted WorkoutStep rows (unlike `_flatten_leaves`
    above, which operates on the ephemeral dict tree and carries no row id) - used by
    activities.lap_derivation to link a derived Lap back to the WorkoutStep it came from.
    """

    def setUp(self):
        self.athlete = User.objects.create_user(email="flatten-steps@example.cc", password="x", name="Athlete")

    def test_flattens_a_flat_step_list_with_no_repeat_index(self):
        workout = Workout.objects.create(created_by=self.athlete, name="Flat", sport="bike")
        warmup = WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="warmup",
            end_type="time",
            duration=600,
            target_type="power",
            target_low=50,
            target_high=50,
        )
        cool = WorkoutStep.objects.create(
            workout=workout,
            order=1,
            kind="cool",
            end_type="time",
            duration=300,
            target_type="power",
            target_low=40,
            target_high=40,
        )

        flattened = flatten_persisted_steps(workout)

        self.assertEqual([(s.id, rep) for s, rep in flattened], [(warmup.id, None), (cool.id, None)])

    def test_unrolls_a_repeat_group_reusing_the_same_row_id_per_repetition(self):
        # Mirrors "The Gorby": warmup, then 5x[work, rest].
        workout = Workout.objects.create(created_by=self.athlete, name="The Gorby", sport="bike")
        warmup = WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="warmup",
            end_type="time",
            duration=600,
            target_type="power",
            target_low=50,
            target_high=70,
        )
        group = WorkoutStep.objects.create(workout=workout, order=1, kind="repeat", repeat=5)
        work = WorkoutStep.objects.create(
            workout=workout,
            parent=group,
            order=0,
            kind="block",
            end_type="time",
            duration=300,
            target_type="power",
            target_low=110,
            target_high=110,
        )
        rest = WorkoutStep.objects.create(
            workout=workout,
            parent=group,
            order=1,
            kind="rec",
            end_type="time",
            duration=300,
            target_type="power",
            target_low=50,
            target_high=55,
        )

        flattened = flatten_persisted_steps(workout)

        self.assertEqual(
            [(s.id, rep) for s, rep in flattened],
            [
                (warmup.id, None),
                (work.id, 1),
                (rest.id, 1),
                (work.id, 2),
                (rest.id, 2),
                (work.id, 3),
                (rest.id, 3),
                (work.id, 4),
                (rest.id, 4),
                (work.id, 5),
                (rest.id, 5),
            ],
        )
        # The DB only ever stores one row per template step - every repetition of "work"
        # points at the exact same WorkoutStep row, not a duplicate.
        work_ids = {s.id for s, rep in flattened if rep is not None and s.kind == "block"}
        self.assertEqual(work_ids, {work.id})


class ResolveTargetStyleTests(TestCase):
    def test_resolution_rules(self):
        cases = [
            (("block", 100, 100, "ramp"), None),
            (("block", None, None, "range"), None),
            (("block", 93, 95, None), "range"),
            (("rec", 50, 55, None), "range"),
            (("block", 110, 130, "ramp"), "ramp"),
            (("warmup", 40, 65, None), "ramp"),
            (("warmup", 40, 65, "range"), "range"),
            (("cool", 50, 60, None), "ramp"),
            (("block", 60, 50, "range"), "ramp"),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(resolve_target_style(*args), expected)


class NormalizePowerUnitsTests(TestCase):
    def test_converts_watts_unit_leaf_to_pct_ftp_equivalent(self):
        steps = [
            {"kind": "block", "target_type": "power", "power_unit": "watts", "target_low": 200, "target_high": 250}
        ]
        normalized = normalize_power_units(steps, 250)
        self.assertEqual(normalized[0]["target_low"], 80)
        self.assertEqual(normalized[0]["target_high"], 100)

    def test_falls_back_to_placeholder_reference_when_none_given(self):
        steps = [
            {"kind": "block", "target_type": "power", "power_unit": "watts", "target_low": 265, "target_high": 265}
        ]
        normalized = normalize_power_units(steps, None)
        self.assertEqual(normalized[0]["target_low"], 100)

    def test_leaves_pct_ftp_and_non_power_steps_untouched(self):
        steps = [
            {"kind": "block", "target_type": "power", "power_unit": "pct_ftp", "target_low": 80, "target_high": 90},
            {"kind": "block", "target_type": "hr", "power_unit": "pct_ftp", "target_low": 70, "target_high": 70},
        ]
        self.assertEqual(normalize_power_units(steps, 250), steps)

    def test_normalizes_watts_unit_leaves_nested_in_a_repeat_group_and_matches_pct_ftp_tss(self):
        watts_steps = [
            {
                "kind": "repeat",
                "repeat": 4,
                "children": [
                    {
                        "kind": "block",
                        "end_type": "time",
                        "duration": 300,
                        "target_type": "power",
                        "power_unit": "watts",
                        "target_low": 250,
                        "target_high": 250,
                    }
                ],
            }
        ]
        pct_steps = [
            {
                "kind": "repeat",
                "repeat": 4,
                "children": [
                    {
                        "kind": "block",
                        "end_type": "time",
                        "duration": 300,
                        "target_type": "power",
                        "power_unit": "pct_ftp",
                        "target_low": 100,
                        "target_high": 100,
                    }
                ],
            }
        ]
        normalized_watts = normalize_power_units(watts_steps, 250)
        self.assertEqual(compute_duration_and_tss(normalized_watts), compute_duration_and_tss(pct_steps))


class CompressPassTests(TestCase):
    """Unit tests for the pure repeat-pattern-detection helpers, no DB involved."""

    def test_detects_a_flat_repeated_work_rest_pattern(self):
        leaves = [LeafCandidate(300, "power", 118), LeafCandidate(180, "power", 55)] * 3
        [group] = _compress_pass(leaves)
        self.assertIsInstance(group, Group)
        self.assertEqual(group.repeat, 3)
        self.assertEqual([(c.duration, c.pct) for c in group.children], [(300, 118), (180, 55)])

    def test_tolerates_minor_jitter_between_reps(self):
        # Real recordings never repeat exactly - duration/power drift a little rep to rep.
        leaves = [
            LeafCandidate(300, "power", 118),
            LeafCandidate(180, "power", 55),
            LeafCandidate(305, "power", 120),
            LeafCandidate(178, "power", 53),
            LeafCandidate(298, "power", 116),
            LeafCandidate(182, "power", 56),
        ]
        [group] = _compress_pass(leaves)
        self.assertIsInstance(group, Group)
        self.assertEqual(group.repeat, 3)

    def test_no_repetition_stays_flat(self):
        leaves = [
            LeafCandidate(600, "power", 55),
            LeafCandidate(1200, "power", 88),
            LeafCandidate(300, "power", 40),
        ]
        result = _compress_pass(leaves)
        self.assertEqual(result, leaves)

    def test_recompresses_two_equivalent_groups_into_an_outer_group(self):
        # Simulates what a second compression pass sees after an earlier pass has
        # already collapsed two separate inner sets into Groups.
        inner_a = Group(repeat=4, children=[LeafCandidate(240, "power", 100), LeafCandidate(60, "power", 50)])
        inner_b = Group(repeat=4, children=[LeafCandidate(241, "power", 101), LeafCandidate(59, "power", 51)])
        [outer] = _compress_pass([inner_a, inner_b])
        self.assertIsInstance(outer, Group)
        self.assertEqual(outer.repeat, 2)
        self.assertEqual(outer.children, [inner_a])

    def test_requires_at_least_two_repetitions(self):
        leaves = [LeafCandidate(300, "power", 118), LeafCandidate(180, "power", 55), LeafCandidate(400, "power", 90)]
        result = _compress_pass(leaves)
        self.assertEqual(result, leaves)


class InferWorkoutTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="infer@example.cc", password="x", name="Athlete", ftp=265)

    def _activity_with_laps(self, laps: list[dict], sport: str = "bike") -> Activity:
        activity = Activity.objects.create(
            athlete=self.athlete,
            sport=sport,
            name="Zwift VO2 Max 5x5",
            start_date=timezone.now(),
            moving_time=sum(lap["duration"] for lap in laps),
        )
        for i, lap in enumerate(laps):
            Lap.objects.create(
                activity=activity,
                index=i,
                duration=lap["duration"],
                distance_km=0,
                **{k: v for k, v in lap.items() if k != "duration"},
            )
        return activity

    def test_infers_warmup_repeat_group_and_cooldown(self):
        laps = [
            {"duration": 600, "avg_power": 145},  # ~55% FTP -> warmup
            {"duration": 300, "avg_power": 313},  # ~118% FTP -> work
            {"duration": 180, "avg_power": 146},  # ~55% -> rest
            {"duration": 300, "avg_power": 315},
            {"duration": 180, "avg_power": 143},
            {"duration": 300, "avg_power": 312},
            {"duration": 180, "avg_power": 145},
            {"duration": 300, "avg_power": 106},  # ~40% -> cool
        ]
        activity = self._activity_with_laps(laps)

        result = infer_workout(activity, auto_detect_repeats=True)

        self.assertEqual(result["sport"], "bike")
        kinds = [s["kind"] for s in result["steps"]]
        self.assertEqual(kinds, ["warmup", "repeat", "cool"])
        group = result["steps"][1]
        self.assertEqual(group["repeat"], 3)
        self.assertEqual([c["kind"] for c in group["children"]], ["block", "rec"])
        self.assertEqual(group["children"][0]["target_low"], 118)

    def test_auto_detect_repeats_false_stays_flat(self):
        laps = [{"duration": 300, "avg_power": 313}] * 4
        activity = self._activity_with_laps(laps)

        result = infer_workout(activity, auto_detect_repeats=False)

        self.assertEqual(len(result["steps"]), 4)
        self.assertTrue(all(s["kind"] != "repeat" for s in result["steps"]))

    def test_output_is_a_valid_step_tree_for_compute_duration_and_tss(self):
        laps = [
            {"duration": 600, "avg_power": 145},
            {"duration": 300, "avg_power": 313},
            {"duration": 180, "avg_power": 146},
            {"duration": 300, "avg_power": 315},
            {"duration": 180, "avg_power": 143},
        ]
        activity = self._activity_with_laps(laps)

        result = infer_workout(activity, auto_detect_repeats=True)
        duration, _tss = compute_duration_and_tss(result["steps"])

        self.assertEqual(duration, sum(lap["duration"] for lap in laps))

    def test_falls_back_to_heart_rate_when_no_power(self):
        self.athlete.ftp = None
        self.athlete.lthr = 165
        self.athlete.save(update_fields=["ftp", "lthr"])
        activity = self._activity_with_laps([{"duration": 600, "avg_hr": 132}], sport="run")

        result = infer_workout(activity, auto_detect_repeats=True)

        self.assertEqual(result["steps"][0]["target_type"], "hr")
        self.assertEqual(result["steps"][0]["target_low"], 80)

    def test_open_target_when_no_power_or_hr_data(self):
        activity = self._activity_with_laps([{"duration": 600}])

        result = infer_workout(activity, auto_detect_repeats=True)

        self.assertEqual(result["steps"][0]["target_type"], "open")


def _workout_payload(**overrides):
    payload = {
        "name": "VO2 Max 5x5",
        "sport": "bike",
        "steps": [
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
                "repeat": 4,
                "children": [
                    {
                        "kind": "block",
                        "end_type": "time",
                        "duration": 300,
                        "target_type": "power",
                        "target_low": 100,
                        "target_high": 100,
                    }
                ],
            },
            {
                "kind": "cool",
                "end_type": "time",
                "duration": 300,
                "target_type": "power",
                "target_low": 40,
                "target_high": 40,
            },
        ],
    }
    payload.update(overrides)
    return payload


@workouts_urlconf
class WorkoutViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")

    def _create_payload(self, **overrides):
        return _workout_payload(**overrides)

    def test_create_workout_with_steps(self):
        response = _bearer_client(self.athlete).post("/v1/workouts", self._create_payload(), format="json")
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["name"], "VO2 Max 5x5")
        self.assertEqual(data["sport"], "bike")
        self.assertNotIn("steps", data)
        self.assertEqual(data["type"], "")
        workout = Workout.objects.get(pk=data["id"])
        self.assertEqual(workout.created_by_id, self.athlete.id)
        # warmup + repeat group + its 1 child + cool = 4 rows
        self.assertEqual(workout.steps.count(), 4)

    def test_create_uses_worked_example_for_duration_and_tss(self):
        payload = {
            "name": "Single block",
            "sport": "bike",
            "steps": [
                {
                    "kind": "repeat",
                    "repeat": 4,
                    "children": [
                        {
                            "kind": "block",
                            "end_type": "time",
                            "duration": 300,
                            "target_type": "power",
                            "target_low": 100,
                            "target_high": 100,
                        }
                    ],
                }
            ],
        }
        response = _bearer_client(self.athlete).post("/v1/workouts", payload, format="json")
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["duration"], 1200)
        self.assertEqual(data["tss"], 33)

    def test_watts_unit_power_step_is_persisted_and_normalized_to_match_equivalent_pct_ftp_workout(self):
        self.athlete.ftp = 250
        self.athlete.save(update_fields=["ftp"])
        payload = {
            "name": "Watts-defined block",
            "sport": "bike",
            "steps": [
                {
                    "kind": "repeat",
                    "repeat": 4,
                    "children": [
                        {
                            "kind": "block",
                            "end_type": "time",
                            "duration": 300,
                            "target_type": "power",
                            "power_unit": "watts",
                            "target_low": 250,
                            "target_high": 250,
                        }
                    ],
                }
            ],
        }
        response = _bearer_client(self.athlete).post("/v1/workouts", payload, format="json")
        self.assertEqual(response.status_code, 201)
        data = response.json()
        # Same worked example as test_create_uses_worked_example_for_duration_and_tss, but
        # authored in watts (250W = 100% of a 250W FTP) instead of a raw percentage - the
        # normalized duration/TSS must land on exactly the same numbers.
        self.assertEqual(data["duration"], 1200)
        self.assertEqual(data["tss"], 33)
        workout = Workout.objects.get(pk=data["id"])
        leaf = workout.steps.get(kind="block")
        self.assertEqual(leaf.power_unit, "watts")
        self.assertEqual(leaf.target_low, 250)  # the real, persisted value stays in watts

    def test_create_allows_empty_steps(self):
        response = _bearer_client(self.athlete).post("/v1/workouts", self._create_payload(steps=[]), format="json")
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["duration"], 0)
        self.assertEqual(data["tss"], 0)

    def test_time_step_missing_duration_is_rejected(self):
        payload = self._create_payload(
            steps=[{"kind": "block", "end_type": "time", "target_type": "power", "target_low": 100, "target_high": 100}]
        )
        response = _bearer_client(self.athlete).post("/v1/workouts", payload, format="json")
        self.assertEqual(response.status_code, 400)

    def test_distance_step_missing_distance_is_rejected(self):
        payload = self._create_payload(
            steps=[
                {"kind": "block", "end_type": "distance", "target_type": "power", "target_low": 100, "target_high": 100}
            ]
        )
        response = _bearer_client(self.athlete).post("/v1/workouts", payload, format="json")
        self.assertEqual(response.status_code, 400)

    def test_repeat_group_without_children_is_rejected(self):
        payload = self._create_payload(steps=[{"kind": "repeat", "repeat": 3, "children": []}])
        response = _bearer_client(self.athlete).post("/v1/workouts", payload, format="json")
        self.assertEqual(response.status_code, 400)

    def test_list_is_scoped_to_effective_athlete(self):
        _bearer_client(self.athlete).post("/v1/workouts", self._create_payload(), format="json")
        _bearer_client(self.outsider).post(
            "/v1/workouts", self._create_payload(name="Outsider's workout"), format="json"
        )

        response = _bearer_client(self.athlete).get("/v1/workouts")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["name"], "VO2 Max 5x5")
        self.assertNotIn("steps", data[0])

    def test_get_detail_returns_ordered_nested_steps(self):
        create_response = _bearer_client(self.athlete).post("/v1/workouts", self._create_payload(), format="json")
        workout_id = create_response.json()["id"]

        response = _bearer_client(self.athlete).get(f"/v1/workouts/{workout_id}")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual([s["kind"] for s in data["steps"]], ["warmup", "repeat", "cool"])
        repeat_group = data["steps"][1]
        self.assertEqual(repeat_group["repeat"], 4)
        self.assertEqual([c["kind"] for c in repeat_group["children"]], ["block"])

    def test_get_missing_workout_is_404(self):
        response = _bearer_client(self.athlete).get("/v1/workouts/wkt_doesnotexist")
        self.assertEqual(response.status_code, 404)

    def test_patch_name_only_leaves_steps_untouched(self):
        create_response = _bearer_client(self.athlete).post("/v1/workouts", self._create_payload(), format="json")
        workout_id = create_response.json()["id"]

        response = _bearer_client(self.athlete).patch(f"/v1/workouts/{workout_id}", {"name": "Renamed"}, format="json")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["name"], "Renamed")
        self.assertNotIn("steps", data)

        detail = _bearer_client(self.athlete).get(f"/v1/workouts/{workout_id}").json()
        self.assertEqual(len(detail["steps"]), 3)

    def test_patch_steps_replaces_list_and_recomputes(self):
        create_response = _bearer_client(self.athlete).post("/v1/workouts", self._create_payload(), format="json")
        workout_id = create_response.json()["id"]

        new_steps = [
            {
                "kind": "repeat",
                "repeat": 4,
                "children": [
                    {
                        "kind": "block",
                        "end_type": "time",
                        "duration": 300,
                        "target_type": "power",
                        "target_low": 100,
                        "target_high": 100,
                    }
                ],
            }
        ]
        response = _bearer_client(self.athlete).patch(f"/v1/workouts/{workout_id}", {"steps": new_steps}, format="json")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertNotIn("steps", data)
        self.assertEqual(data["duration"], 1200)
        self.assertEqual(data["tss"], 33)

        detail = _bearer_client(self.athlete).get(f"/v1/workouts/{workout_id}").json()
        self.assertEqual(len(detail["steps"]), 1)

    def test_delete_cascades_steps(self):
        create_response = _bearer_client(self.athlete).post("/v1/workouts", self._create_payload(), format="json")
        workout_id = create_response.json()["id"]

        response = _bearer_client(self.athlete).delete(f"/v1/workouts/{workout_id}")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Workout.objects.filter(pk=workout_id).exists())
        self.assertFalse(WorkoutStep.objects.filter(workout_id=workout_id).exists())

    def test_outsider_without_relationship_cannot_list(self):
        response = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"]).get("/v1/workouts")
        self.assertEqual(response.status_code, 403)

    def test_outsider_without_relationship_cannot_create(self):
        response = _delegated_client(self.outsider, self.athlete, scopes=["workouts:write"]).post(
            "/v1/workouts", self._create_payload(), format="json"
        )
        self.assertEqual(response.status_code, 403)

    def test_outsider_cannot_get_another_athletes_workout_by_id(self):
        create_response = _bearer_client(self.athlete).post("/v1/workouts", self._create_payload(), format="json")
        workout_id = create_response.json()["id"]

        response = _bearer_client(self.outsider).get(f"/v1/workouts/{workout_id}")
        self.assertEqual(response.status_code, 403)

    def test_viewer_can_list_and_get_via_delegated_jwt(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.outsider,
            role=UserRelationship.ROLE_VIEWER,
            status=UserRelationship.STATUS_ACTIVE,
        )
        create_response = _bearer_client(self.athlete).post("/v1/workouts", self._create_payload(), format="json")
        workout_id = create_response.json()["id"]

        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        list_response = client.get("/v1/workouts")
        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(len(list_response.json()["data"]), 1)

        detail_response = client.get(f"/v1/workouts/{workout_id}")
        self.assertEqual(detail_response.status_code, 200)

    def test_viewer_cannot_create_patch_or_delete(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.outsider,
            role=UserRelationship.ROLE_VIEWER,
            status=UserRelationship.STATUS_ACTIVE,
        )
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])

        create_response = client.post("/v1/workouts", self._create_payload(), format="json")
        self.assertEqual(create_response.status_code, 403)

        existing = _bearer_client(self.athlete).post("/v1/workouts", self._create_payload(), format="json")
        workout_id = existing.json()["id"]

        patch_response = client.patch(f"/v1/workouts/{workout_id}", {"name": "Hacked"}, format="json")
        self.assertEqual(patch_response.status_code, 403)

        delete_response = client.delete(f"/v1/workouts/{workout_id}")
        self.assertEqual(delete_response.status_code, 403)

    def test_coach_can_create_patch_and_delete(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.outsider,
            role=UserRelationship.ROLE_COACH,
            status=UserRelationship.STATUS_ACTIVE,
        )
        client = _delegated_client(self.outsider, self.athlete, scopes=["workouts:write"])

        create_response = client.post("/v1/workouts", self._create_payload(), format="json")
        self.assertEqual(create_response.status_code, 201)
        workout_id = create_response.json()["id"]
        self.assertEqual(Workout.objects.get(pk=workout_id).created_by_id, self.athlete.id)

        patch_response = client.patch(f"/v1/workouts/{workout_id}", {"name": "Coached"}, format="json")
        self.assertEqual(patch_response.status_code, 200)
        self.assertEqual(patch_response.json()["name"], "Coached")

        delete_response = client.delete(f"/v1/workouts/{workout_id}")
        self.assertEqual(delete_response.status_code, 204)


@workouts_urlconf
class WorkoutLibraryTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")
        self.client = _bearer_client(self.athlete)

    def test_create_and_list_folders_with_counts(self):
        create_response = self.client.post("/v1/workout-folders", {"name": "VO2 Max"}, format="json")
        self.assertEqual(create_response.status_code, 201)
        folder = create_response.json()
        self.assertEqual(folder["name"], "VO2 Max")
        self.assertEqual(folder["count"], 0)

        self.client.post("/v1/workouts", _workout_payload(folder_id=folder["id"]), format="json")

        list_response = self.client.get("/v1/workout-folders")
        self.assertEqual(list_response.status_code, 200)
        data = list_response.json()["data"]
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["count"], 1)

    def test_duplicate_folder_name_is_rejected(self):
        self.client.post("/v1/workout-folders", {"name": "Race Prep"}, format="json")
        response = self.client.post("/v1/workout-folders", {"name": "Race Prep"}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_rename_and_delete_folder_unassigns_workouts(self):
        folder = self.client.post("/v1/workout-folders", {"name": "Base"}, format="json").json()
        workout = self.client.post("/v1/workouts", _workout_payload(folder_id=folder["id"]), format="json").json()
        self.assertEqual(workout["folder_id"], folder["id"])

        rename_response = self.client.patch(
            f"/v1/workout-folders/{folder['id']}", {"name": "Base / Endurance"}, format="json"
        )
        self.assertEqual(rename_response.status_code, 200)
        self.assertEqual(rename_response.json()["name"], "Base / Endurance")

        delete_response = self.client.delete(f"/v1/workout-folders/{folder['id']}")
        self.assertEqual(delete_response.status_code, 204)

        detail = self.client.get(f"/v1/workouts/{workout['id']}").json()
        self.assertIsNone(detail["folder_id"])

    def test_outsider_cannot_create_or_modify_athletes_folders(self):
        folder = self.client.post("/v1/workout-folders", {"name": "Threshold"}, format="json").json()
        outsider_client = _bearer_client(self.outsider)

        list_response = outsider_client.get("/v1/workout-folders")
        self.assertEqual(list_response.json()["data"], [])

        rename_response = outsider_client.patch(
            f"/v1/workout-folders/{folder['id']}", {"name": "Hijacked"}, format="json"
        )
        self.assertEqual(rename_response.status_code, 403)

    def test_create_with_tags_resolves_against_the_shared_catalog(self):
        response = self.client.post("/v1/workouts", _workout_payload(tags=["intervals", "race prep"]), format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["tags"], ["intervals", "race prep"])

    def test_patch_does_not_accept_tags(self):
        # Mirrors ActivityUpdateSerializer - tags are never settable via the main PATCH, only
        # via the dedicated attach/detach endpoints below. No "tags" field on
        # WorkoutUpdateSerializer means DRF just ignores it rather than erroring.
        response = self.client.post("/v1/workouts", _workout_payload(tags=["intervals"]), format="json")
        workout_id = response.json()["id"]

        patch_response = self.client.patch(f"/v1/workouts/{workout_id}", {"tags": ["base"]}, format="json")
        self.assertEqual(patch_response.status_code, 200)
        self.assertEqual(patch_response.json()["tags"], ["intervals"])

    def test_tag_and_untag_workout(self):
        response = self.client.post("/v1/workouts", _workout_payload(tags=["intervals"]), format="json")
        workout_id = response.json()["id"]

        tag_response = self.client.post(f"/v1/workouts/{workout_id}/tags", {"name": "base"}, format="json")
        self.assertEqual(tag_response.status_code, 201)
        tag_id = tag_response.json()["tag"]["id"]
        self.assertEqual(tag_response.json()["workout_id"], workout_id)

        get_response = self.client.get(f"/v1/workouts/{workout_id}")
        self.assertEqual(sorted(get_response.json()["tags"]), ["base", "intervals"])

        untag_response = self.client.delete(f"/v1/workouts/{workout_id}/tags/{tag_id}")
        self.assertEqual(untag_response.status_code, 204)
        get_response = self.client.get(f"/v1/workouts/{workout_id}")
        self.assertEqual(get_response.json()["tags"], ["intervals"])

    def test_tag_shared_with_activity_catalog(self):
        from activities.models import Tag

        tag = Tag.objects.create(athlete=self.athlete, name="Key session")
        response = self.client.post("/v1/workouts", _workout_payload(), format="json")
        workout_id = response.json()["id"]

        tag_response = self.client.post(f"/v1/workouts/{workout_id}/tags", {"tag_id": tag.id}, format="json")
        self.assertEqual(tag_response.status_code, 201)
        self.assertEqual(tag_response.json()["tag"]["id"], tag.id)

    def test_chart_preview_is_computed_on_save(self):
        response = self.client.post("/v1/workouts", _workout_payload(), format="json")
        preview = response.json()["chart_preview"]
        # warmup (50, 600s), 4x block (100, 300s each), cool (40, 300s) — flattened/unrolled per leaf
        self.assertEqual(
            preview,
            [
                {"intensity": 50, "duration_seconds": 600},
                {"intensity": 100, "duration_seconds": 300},
                {"intensity": 100, "duration_seconds": 300},
                {"intensity": 100, "duration_seconds": 300},
                {"intensity": 100, "duration_seconds": 300},
                {"intensity": 40, "duration_seconds": 300},
            ],
        )

    def test_list_filters_by_folder_tag_sport_and_search(self):
        folder = self.client.post("/v1/workout-folders", {"name": "Intervals"}, format="json").json()
        self.client.post(
            "/v1/workouts", _workout_payload(name="VO2 Max 5x5", folder_id=folder["id"], tags=["hard"]), format="json"
        )
        self.client.post("/v1/workouts", _workout_payload(name="Easy Spin", sport="bike", tags=["easy"]), format="json")
        self.client.post("/v1/workouts", _workout_payload(name="Long Run", sport="run", tags=["easy"]), format="json")

        by_folder = self.client.get(f"/v1/workouts?folder_id={folder['id']}").json()["data"]
        self.assertEqual([w["name"] for w in by_folder], ["VO2 Max 5x5"])

        by_tag = self.client.get("/v1/workouts?tag=easy").json()["data"]
        self.assertEqual({w["name"] for w in by_tag}, {"Easy Spin", "Long Run"})

        by_sport = self.client.get("/v1/workouts?sport=run").json()["data"]
        self.assertEqual([w["name"] for w in by_sport], ["Long Run"])

        by_search = self.client.get("/v1/workouts?search=vo2").json()["data"]
        self.assertEqual([w["name"] for w in by_search], ["VO2 Max 5x5"])

    def test_list_sorts_by_name_duration_tss_and_used(self):
        from scheduling.models import ScheduledWorkout

        self.client.post("/v1/workouts", _workout_payload(name="Zulu", steps=[]), format="json")
        alpha = self.client.post("/v1/workouts", _workout_payload(name="Alpha", steps=[]), format="json").json()

        by_name = self.client.get("/v1/workouts?sort=name").json()["data"]
        self.assertEqual([w["name"] for w in by_name], ["Alpha", "Zulu"])

        # Created directly via the ORM (not the /v1/scheduled-workouts API) since this
        # test's urlconf is overridden to only mount workouts.urls.
        ScheduledWorkout.objects.create(workout_id=alpha["id"], athlete=self.athlete, date="2026-08-01")

        by_used = self.client.get("/v1/workouts?sort=used").json()["data"]
        self.assertEqual(by_used[0]["name"], "Alpha")

    def test_invalid_sort_is_rejected(self):
        response = self.client.get("/v1/workouts?sort=bogus")
        self.assertEqual(response.status_code, 400)


@workouts_urlconf
class WorkoutMatchListViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")
        self.workout = Workout.objects.create(
            created_by=self.athlete, name="VO2 Max 5x5", sport="bike", duration=1200, tss=33
        )

        self.auto_activity = Activity.objects.create(
            athlete=self.athlete,
            sport="bike",
            name="Auto Match",
            start_date=timezone.now(),
            moving_time=1200,
            distance_km=35.0,
            avg_power=231,
            tss=33,
            workout=self.workout,
        )
        tag = Tag.objects.create(athlete=self.athlete, name="Auto-matched", origin="auto")
        ActivityTag.objects.create(activity=self.auto_activity, tag=tag)

        self.manual_activity = Activity.objects.create(
            athlete=self.athlete,
            sport="bike",
            name="Manual Match",
            start_date=timezone.now(),
            moving_time=1000,
            tss=20,
            workout=self.workout,
        )

        Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Unrelated", start_date=timezone.now(), moving_time=600
        )

    def test_lists_all_matches_by_default(self):
        response = _bearer_client(self.athlete).get(f"/v1/workouts/{self.workout.id}/matches")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual({m["activity_id"] for m in data}, {self.auto_activity.id, self.manual_activity.id})

    def test_auto_match_has_confidence_and_compliance(self):
        response = _bearer_client(self.athlete).get(f"/v1/workouts/{self.workout.id}/matches?method=auto")
        data = response.json()["data"]
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["activity_id"], self.auto_activity.id)
        self.assertEqual(data[0]["method"], "auto")
        self.assertEqual(data[0]["confidence"], 1.0)
        self.assertEqual(data[0]["compliance"], 1.0)
        self.assertEqual(data[0]["tss"], 33)
        self.assertEqual(data[0]["moving_time"], 1200)
        self.assertEqual(data[0]["distance_km"], 35.0)
        self.assertEqual(data[0]["avg_power"], 231)

    def test_manual_match_has_no_confidence(self):
        response = _bearer_client(self.athlete).get(f"/v1/workouts/{self.workout.id}/matches?method=manual")
        data = response.json()["data"]
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["activity_id"], self.manual_activity.id)
        self.assertEqual(data[0]["method"], "manual")
        self.assertIsNone(data[0]["confidence"])
        self.assertEqual(data[0]["compliance"], 0.61)
        self.assertIsNone(data[0]["avg_power"])

    def test_invalid_method_returns_400(self):
        response = _bearer_client(self.athlete).get(f"/v1/workouts/{self.workout.id}/matches?method=bogus")
        self.assertEqual(response.status_code, 400)

    def test_outsider_forbidden(self):
        response = _bearer_client(self.outsider).get(f"/v1/workouts/{self.workout.id}/matches")
        self.assertEqual(response.status_code, 403)


class WorkoutMatchComparisonViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="compare-athlete@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="compare-outsider@example.cc", password="x", name="Outsider")
        self.workout = Workout.objects.create(
            created_by=self.athlete, name="VO2 Max 5x5", sport="bike", duration=1200, tss=33
        )
        self.block_step = WorkoutStep.objects.create(
            workout=self.workout,
            order=0,
            kind="block",
            end_type="time",
            duration=300,
            target_type="power",
            target_low=110,
            target_high=110,
        )

    def _activity(self, **overrides):
        defaults = {
            "athlete": self.athlete,
            "sport": "bike",
            "name": "Ride",
            "start_date": timezone.now(),
            "moving_time": 1200,
            "avg_power": 200,
            "avg_hr": 125,
            "tss": 33,
        }
        defaults.update(overrides)
        return Activity.objects.create(workout=self.workout, **defaults)

    def test_includes_ef_and_environment_fields_from_the_activity(self):
        activity = self._activity(avg_power=210, avg_hr=125, avg_air_temp=22.5, avg_humidity=45)

        response = _bearer_client(self.athlete).get(f"/v1/workouts/{self.workout.id}/matches/compare")

        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(len(data), 1)
        row = data[0]
        self.assertEqual(row["activity_id"], activity.id)
        self.assertAlmostEqual(row["ef"], 210 / 125, places=3)
        self.assertEqual(row["avg_air_temp"], 22.5)
        self.assertEqual(row["avg_humidity"], 45)

    def test_ef_is_null_when_hr_is_missing(self):
        self._activity(avg_power=210, avg_hr=None)

        response = _bearer_client(self.athlete).get(f"/v1/workouts/{self.workout.id}/matches/compare")

        self.assertIsNone(response.json()["data"][0]["ef"])

    def test_work_block_power_is_duration_weighted_across_block_laps(self):
        activity = self._activity()
        # A short, high-power/HR block and a long, lower-power/HR block - a bare mean-of-laps
        # would give (300+100)/2=200; duration-weighted gives (300*60 + 100*240)/300 = 140.
        # HR: (160*60 + 120*240)/300 = 128.
        Lap.objects.create(
            activity=activity,
            index=0,
            duration=60,
            distance_km=0.3,
            avg_power=300,
            avg_hr=160,
            workout_step=self.block_step,
        )
        Lap.objects.create(
            activity=activity,
            index=1,
            duration=240,
            distance_km=1.2,
            avg_power=100,
            avg_hr=120,
            workout_step=self.block_step,
        )
        # A non-block lap must not be counted.
        rec_step = WorkoutStep.objects.create(
            workout=self.workout,
            order=1,
            kind="rec",
            end_type="time",
            duration=60,
            target_type="power",
            target_low=50,
            target_high=50,
        )
        Lap.objects.create(
            activity=activity,
            index=2,
            duration=60,
            distance_km=0.2,
            avg_power=9999,
            avg_hr=9999,
            workout_step=rec_step,
        )

        response = _bearer_client(self.athlete).get(f"/v1/workouts/{self.workout.id}/matches/compare")

        row = response.json()["data"][0]
        self.assertEqual(row["work_block_avg_power"], 140)
        self.assertEqual(row["work_block_avg_hr"], 128)

    def test_work_block_hr_is_tracked_independently_of_power(self):
        # A block lap missing avg_power (but not avg_hr) must not be dropped from the HR
        # duration total, and vice versa - each metric is weighted only over the laps that
        # actually report it.
        activity = self._activity()
        Lap.objects.create(
            activity=activity,
            index=0,
            duration=100,
            distance_km=0.5,
            avg_power=None,
            avg_hr=140,
            workout_step=self.block_step,
        )
        Lap.objects.create(
            activity=activity,
            index=1,
            duration=100,
            distance_km=0.5,
            avg_power=200,
            avg_hr=None,
            workout_step=self.block_step,
        )

        response = _bearer_client(self.athlete).get(f"/v1/workouts/{self.workout.id}/matches/compare")

        row = response.json()["data"][0]
        self.assertEqual(row["work_block_avg_power"], 200)
        self.assertEqual(row["work_block_avg_hr"], 140)

    def test_work_block_power_is_null_with_no_derived_laps(self):
        self._activity()

        response = _bearer_client(self.athlete).get(f"/v1/workouts/{self.workout.id}/matches/compare")

        row = response.json()["data"][0]
        self.assertIsNone(row["work_block_avg_power"])
        self.assertIsNone(row["work_block_avg_hr"])

    def test_avg_core_temp_aggregates_records_and_is_null_without_sensor_data(self):
        with_sensor = self._activity(name="With sensor")
        start = with_sensor.start_date
        Record.objects.create(activity=with_sensor, t=0, ts=start, core_temp=37.0)
        Record.objects.create(activity=with_sensor, t=1, ts=start + timedelta(seconds=1), core_temp=37.4)
        without_sensor = self._activity(name="Without sensor")
        Record.objects.create(activity=without_sensor, t=0, ts=without_sensor.start_date, core_temp=None)

        response = _bearer_client(self.athlete).get(f"/v1/workouts/{self.workout.id}/matches/compare")

        by_id = {row["activity_id"]: row for row in response.json()["data"]}
        self.assertAlmostEqual(by_id[with_sensor.id]["avg_core_temp"], 37.2, places=1)
        self.assertIsNone(by_id[without_sensor.id]["avg_core_temp"])

    def test_outsider_forbidden(self):
        self._activity()

        response = _bearer_client(self.outsider).get(f"/v1/workouts/{self.workout.id}/matches/compare")

        self.assertEqual(response.status_code, 403)


# Same "warmup 600s@60%, then 5x[work 300s@110%, rest 300s@52.5%]" structure as the real "The
# Gorby" workout this whole feature was validated against this session.
def _make_gorby_workout(athlete: User) -> Workout:
    # duration=3600 matches the fixed structure below (600 warmup + 5x(300 work + 300 rec)) -
    # normally kept in sync by the workout create/update view's compute_duration_and_tss, which
    # this direct-ORM fixture bypasses; run_match_scan's duration pre-filter now reads this
    # persisted column directly (see match_scan.py), so it has to be right here too.
    workout = Workout.objects.create(created_by=athlete, name="The Gorby", sport="bike", duration=3600)
    WorkoutStep.objects.create(
        workout=workout,
        order=0,
        kind="warmup",
        end_type="time",
        duration=600,
        target_type="power",
        target_low=60,
        target_high=60,
    )
    group = WorkoutStep.objects.create(workout=workout, order=1, kind="repeat", repeat=5)
    WorkoutStep.objects.create(
        workout=workout,
        parent=group,
        order=0,
        kind="block",
        end_type="time",
        duration=300,
        target_type="power",
        target_low=110,
        target_high=110,
    )
    WorkoutStep.objects.create(
        workout=workout,
        parent=group,
        order=1,
        kind="rec",
        end_type="time",
        duration=300,
        target_type="power",
        target_low=52.5,
        target_high=52.5,
    )
    return workout


def _phase_power(t: int, ftp: float) -> int:
    if t < 600:
        return round(0.60 * ftp)
    rep_t = (t - 600) % 600
    return round((1.10 if rep_t < 300 else 0.525) * ftp)


def _seed_matching_records(activity: Activity, total_seconds: int, ftp: float) -> None:
    for t in range(total_seconds):
        Record.objects.create(
            activity=activity, t=t, ts=activity.start_date + timedelta(seconds=t), power=_phase_power(t, ftp)
        )


def _make_distance_gorby_workout(athlete: User) -> Workout:
    """warmup 300s@60%, then 3x[block 1000m@110%, rec 500m@52.5%] - the distance-ended
    counterpart to `_make_gorby_workout`, for exercising `correlate_records_by_step_boundary`.
    At the constant 4m/s `_seed_matching_records_with_distance` assumes, the block/rec steps
    take exactly 250s/125s each, so `duration=1425` (300 + 3*(250+125)) is exact, matching the
    same convention `_make_gorby_workout` documents."""
    workout = Workout.objects.create(created_by=athlete, name="Distance Gorby", sport="run", duration=1425)
    WorkoutStep.objects.create(
        workout=workout,
        order=0,
        kind="warmup",
        end_type="time",
        duration=300,
        target_type="power",
        target_low=60,
        target_high=60,
    )
    group = WorkoutStep.objects.create(workout=workout, order=1, kind="repeat", repeat=3)
    WorkoutStep.objects.create(
        workout=workout,
        parent=group,
        order=0,
        kind="block",
        end_type="distance",
        distance=1000,
        target_type="power",
        target_low=110,
        target_high=110,
    )
    WorkoutStep.objects.create(
        workout=workout,
        parent=group,
        order=1,
        kind="rec",
        end_type="distance",
        distance=500,
        target_type="power",
        target_low=52.5,
        target_high=52.5,
    )
    return workout


def _phase_power_distance(t: int, ftp: float) -> int:
    if t < 300:
        return round(0.60 * ftp)
    rep_t = (t - 300) % 375
    return round((1.10 if rep_t < 250 else 0.525) * ftp)


def _seed_matching_records_with_distance(
    activity: Activity, total_seconds: int, ftp: float, speed_mps: float = 4.0
) -> None:
    for t in range(total_seconds):
        Record.objects.create(
            activity=activity,
            t=t,
            ts=activity.start_date + timedelta(seconds=t),
            power=_phase_power_distance(t, ftp),
            distance_km=t * speed_mps / 1000,
        )


def _make_distance_only_workout(athlete: User) -> Workout:
    """Two pure-distance-ended blocks (2000m @ 80%, then 1000m @ 100%) - two different
    intensities so the expected curve actually varies (a single flat-intensity step has zero
    variance, which pearson() correctly treats as undefined, not a real correlation). Total
    3000m. `duration=3000` is a deliberately bad pace-based estimate of what a real candidate
    actually takes - matching the real Trail Long Run bug (a distance-ended plan's `duration`
    column is only a pace guess; its *distance* is the one thing it actually fixes) - for
    exercising the "distance" duration_basis option, which should admit a candidate far outside
    DURATION_TOLERANCE_SECONDS as long as its distance is close."""
    workout = Workout.objects.create(created_by=athlete, name="Distance-only", sport="run", duration=3000)
    WorkoutStep.objects.create(
        workout=workout,
        order=0,
        kind="block",
        end_type="distance",
        distance=2000,
        target_type="power",
        target_low=80,
        target_high=80,
    )
    WorkoutStep.objects.create(
        workout=workout,
        order=1,
        kind="block",
        end_type="distance",
        distance=1000,
        target_type="power",
        target_low=100,
        target_high=100,
    )
    return workout


def _seed_distance_only_records(activity: Activity, total_seconds: int, ftp: float, total_distance_km: float) -> None:
    """Matches `_make_distance_only_workout`'s 2000m@80%/1000m@100% split - at constant speed,
    the 2:1 distance split is also a 2:1 time split."""
    speed_mps = (total_distance_km * 1000) / total_seconds
    split_t = round(total_seconds * 2 / 3)
    for t in range(total_seconds):
        base_pct = 0.80 if t < split_t else 1.00
        # A little deterministic wobble around the target - a dead-flat power reading has zero
        # variance, which pearson() correctly treats as undefined (see its own docstring), not
        # a real correlation of 1.0.
        power = round(base_pct * ftp) + (t % 7) - 3
        Record.objects.create(
            activity=activity,
            t=t,
            ts=activity.start_date + timedelta(seconds=t),
            power=power,
            distance_km=t * speed_mps / 1000,
        )


class TotalPlannedDistanceMetersTests(TestCase):
    """Mirrors EstimateDistanceDurationTests, but for the opposite inference direction
    (duration -> distance) that total_planned_distance_meters needs for the match-scan's
    "distance" duration_basis option."""

    def _athlete(self, **overrides):
        return User.objects.create_user(
            email=f"distance-meters-{id(self)}@example.cc", password="x", name="A", **overrides
        )

    def test_distance_ended_step_contributes_its_own_exact_distance(self):
        athlete = self._athlete()
        workout = Workout.objects.create(created_by=athlete, name="W", sport="run", duration=1000)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="distance",
            distance=4000,
            target_type="power",
            target_low=85,
            target_high=85,
        )
        self.assertEqual(total_planned_distance_meters(workout), 4000)

    def test_time_ended_run_power_step_infers_distance_from_threshold_pace(self):
        athlete = self._athlete(threshold_pace="4:35")  # 275 s/km
        workout = Workout.objects.create(created_by=athlete, name="W", sport="run", duration=1333)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="time",
            duration=1333,
            target_type="power",
            target_low=80,
            target_high=85,
        )
        # pace = 275 * 100/82.5 = 333.33 s/km -> 1333s / 333.33 s/km ~= 3.999 km (1333 itself
        # was already rounded down from the exact 1333.33 in the duration direction, so the
        # round trip lands 1m short rather than at an exact 4000).
        self.assertEqual(total_planned_distance_meters(workout), 3999)

    def test_bike_time_ended_step_still_contributes_zero(self):
        athlete = self._athlete(threshold_pace="4:35")
        workout = Workout.objects.create(created_by=athlete, name="W", sport="bike", duration=1333)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="time",
            duration=1333,
            target_type="power",
            target_low=85,
            target_high=85,
        )
        self.assertEqual(total_planned_distance_meters(workout), 0)

    def test_no_pace_set_still_contributes_zero(self):
        athlete = self._athlete()
        workout = Workout.objects.create(created_by=athlete, name="W", sport="run", duration=1333)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="time",
            duration=1333,
            target_type="power",
            target_low=80,
            target_high=85,
        )
        self.assertEqual(total_planned_distance_meters(workout), 0)

    def test_sums_across_a_mixed_distance_and_time_workout(self):
        athlete = self._athlete(threshold_pace="4:35")
        workout = Workout.objects.create(created_by=athlete, name="W", sport="run", duration=2333)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="distance",
            distance=4000,
            target_type="power",
            target_low=85,
            target_high=85,
        )
        WorkoutStep.objects.create(
            workout=workout,
            order=1,
            kind="block",
            end_type="time",
            duration=1333,
            target_type="power",
            target_low=80,
            target_high=85,
        )
        self.assertEqual(total_planned_distance_meters(workout), 7999)  # 4000 exact + 3999 inferred (see above)


class SmoothPowerSeriesTests(TestCase):
    def test_smooths_a_symmetric_oscillation_toward_its_mean(self):
        # A period-2 +-25 zigzag fully cancels once the trailing window holds an even count of
        # valid samples - by well past SMOOTHING_WINDOW_SECONDS in, every value should sit
        # exactly on the 200 mean.
        power = [200 + (25 if t % 2 == 0 else -25) for t in range(100)]
        smoothed = _smooth_power_series(power, SMOOTHING_WINDOW_SECONDS)
        self.assertAlmostEqual(smoothed[-1], 200.0)
        self.assertAlmostEqual(smoothed[50], 200.0)

    def test_a_missing_sample_stays_missing_not_backfilled(self):
        power = [200, 200, None, 200, 0, 200]
        smoothed = _smooth_power_series(power, SMOOTHING_WINDOW_SECONDS)
        self.assertIsNone(smoothed[2])
        self.assertIsNone(smoothed[4])
        self.assertIsNotNone(smoothed[0])
        self.assertIsNotNone(smoothed[5])

    def test_window_only_covers_the_most_recent_valid_samples(self):
        # 10 samples at 100, then 10 at 200, with a window of 5 - well past the step, the
        # average should settle on the new value, not stay dragged down by the old one.
        power = [100] * 10 + [200] * 10
        smoothed = _smooth_power_series(power, window_seconds=5)
        self.assertAlmostEqual(smoothed[-1], 200.0)

    def test_empty_series_returns_empty(self):
        self.assertEqual(_smooth_power_series([], SMOOTHING_WINDOW_SECONDS), [])


class CorrelateLapsTests(TestCase):
    """Mirrors a real workout-matching case found live: a trail long run's athlete laps lined
    up with its 3 distance-ended steps (16km/18km/1km) to within a few meters, even though the
    activity's own power compliance (scored by correlate_records_by_step_boundary) only reached
    ~0.70 - "did you run the prescribed structure" and "did you hit the prescribed numbers" are
    different questions, and this is the pure-structure one."""

    def _athlete(self):
        return User.objects.create_user(email=f"correlate-laps-{id(self)}@example.cc", password="x", name="A")

    def _lap(self, activity, index, duration, distance_km):
        return Lap.objects.create(activity=activity, index=index, duration=duration, distance_km=distance_km)

    def test_near_exact_lap_structure_scores_close_to_one(self):
        athlete = self._athlete()
        workout = Workout.objects.create(created_by=athlete, name="Trail", sport="run", duration=11020)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="warmup",
            end_type="distance",
            distance=16000,
            target_type="power",
            target_low=79,
            target_high=86,
        )
        WorkoutStep.objects.create(
            workout=workout,
            order=1,
            kind="block",
            end_type="distance",
            distance=18000,
            target_type="power",
            target_low=89,
            target_high=98,
        )
        WorkoutStep.objects.create(
            workout=workout,
            order=2,
            kind="cool",
            end_type="distance",
            distance=1000,
            target_type="power",
            target_low=65,
            target_high=75,
        )
        activity = Activity.objects.create(athlete=athlete, sport="run", start_date=timezone.now(), moving_time=10746)
        self._lap(activity, 0, 5206, 16.0041396484375)
        self._lap(activity, 1, 5218, 18.009779296875)
        self._lap(activity, 2, 321, 1.0000900268554687)

        result = correlate_laps(workout, activity)

        self.assertIsNotNone(result)
        score, coverage, implied_ftp = result
        self.assertGreater(score, 0.999)
        self.assertEqual(coverage, 1.0)
        self.assertIsNone(implied_ftp)

    def test_mismatched_lap_count_returns_none(self):
        athlete = self._athlete()
        workout = Workout.objects.create(created_by=athlete, name="Trail", sport="run", duration=1800)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="distance",
            distance=16000,
            target_type="power",
            target_low=80,
            target_high=80,
        )
        WorkoutStep.objects.create(
            workout=workout,
            order=1,
            kind="block",
            end_type="distance",
            distance=18000,
            target_type="power",
            target_low=90,
            target_high=90,
        )
        activity = Activity.objects.create(athlete=athlete, sport="run", start_date=timezone.now(), moving_time=1800)
        self._lap(activity, 0, 900, 16.0)  # only 1 lap for 2 steps

        self.assertIsNone(correlate_laps(workout, activity))

    def test_a_large_deviation_lowers_the_score(self):
        athlete = self._athlete()
        workout = Workout.objects.create(created_by=athlete, name="Trail", sport="run", duration=1800)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="distance",
            distance=16000,
            target_type="power",
            target_low=80,
            target_high=80,
        )
        WorkoutStep.objects.create(
            workout=workout,
            order=1,
            kind="block",
            end_type="distance",
            distance=18000,
            target_type="power",
            target_low=90,
            target_high=90,
        )
        activity = Activity.objects.create(athlete=athlete, sport="run", start_date=timezone.now(), moving_time=1800)
        self._lap(activity, 0, 900, 16.0)
        self._lap(activity, 1, 900, 9.0)  # 50% short of the planned 18km

        score, _coverage, _implied_ftp = correlate_laps(workout, activity)

        self.assertLess(score, 0.8)

    def test_manual_step_is_excluded_from_the_score_but_still_requires_a_lap(self):
        athlete = self._athlete()
        workout = Workout.objects.create(created_by=athlete, name="Open", sport="bike", duration=900)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="warmup",
            end_type="time",
            duration=300,
            target_type="power",
            target_low=60,
            target_high=60,
        )
        WorkoutStep.objects.create(
            workout=workout,
            order=1,
            kind="block",
            end_type="manual",
            target_type="open",
        )
        activity = Activity.objects.create(athlete=athlete, sport="bike", start_date=timezone.now(), moving_time=900)
        self._lap(activity, 0, 300, 2.0)
        self._lap(activity, 1, 600, 4.0)  # the manual step's own real lap - nothing to score it against

        result = correlate_laps(workout, activity)

        self.assertIsNotNone(result)
        score, coverage, _implied_ftp = result
        self.assertAlmostEqual(score, 1.0)
        self.assertEqual(coverage, 0.5)  # 1 of 2 steps actually fed the score

    def test_excluded_kind_is_excluded_from_the_score_but_still_requires_a_lap(self):
        athlete = self._athlete()
        workout = Workout.objects.create(created_by=athlete, name="With cooldown", sport="bike", duration=1200)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="time",
            duration=900,
            target_type="power",
            target_low=90,
            target_high=90,
        )
        WorkoutStep.objects.create(
            workout=workout,
            order=1,
            kind="cool",
            end_type="time",
            duration=300,
            target_type="power",
            target_low=60,
            target_high=60,
        )
        activity = Activity.objects.create(athlete=athlete, sport="bike", start_date=timezone.now(), moving_time=1200)
        self._lap(activity, 0, 900, 8.0)
        self._lap(activity, 1, 1, 0.01)  # way off the cooldown's real 300s, but excluded from scoring

        result = correlate_laps(workout, activity, excluded_kinds=frozenset({"cool"}))

        self.assertIsNotNone(result)
        score, coverage, _implied_ftp = result
        self.assertAlmostEqual(score, 1.0)
        self.assertEqual(coverage, 0.5)

    def test_all_steps_excluded_or_manual_returns_none(self):
        athlete = self._athlete()
        workout = Workout.objects.create(created_by=athlete, name="All open", sport="bike", duration=300)
        WorkoutStep.objects.create(workout=workout, order=0, kind="block", end_type="manual", target_type="open")
        activity = Activity.objects.create(athlete=athlete, sport="bike", start_date=timezone.now(), moving_time=300)
        self._lap(activity, 0, 300, 2.0)

        self.assertIsNone(correlate_laps(workout, activity))

    def test_time_ended_step_compares_against_the_laps_own_duration(self):
        athlete = self._athlete()
        workout = Workout.objects.create(created_by=athlete, name="Intervals", sport="bike", duration=600)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="time",
            duration=300,
            target_type="power",
            target_low=100,
            target_high=100,
        )
        WorkoutStep.objects.create(
            workout=workout,
            order=1,
            kind="rec",
            end_type="time",
            duration=300,
            target_type="power",
            target_low=50,
            target_high=50,
        )
        activity = Activity.objects.create(athlete=athlete, sport="bike", start_date=timezone.now(), moving_time=600)
        self._lap(activity, 0, 301, 2.0)  # 1s over its planned 300s
        self._lap(activity, 1, 299, 2.0)  # 1s under its planned 300s

        score, coverage, _implied_ftp = correlate_laps(workout, activity)

        self.assertGreater(score, 0.99)
        self.assertEqual(coverage, 1.0)


class PearsonTests(TestCase):
    def test_perfect_positive_correlation(self):
        self.assertAlmostEqual(pearson([1, 2, 3, 4], [10, 20, 30, 40]), 1.0)

    def test_perfect_negative_correlation(self):
        self.assertAlmostEqual(pearson([1, 2, 3, 4], [40, 30, 20, 10]), -1.0)

    def test_a_constant_series_is_undefined(self):
        self.assertIsNone(pearson([1, 1, 1, 1], [10, 20, 30, 40]))
        self.assertIsNone(pearson([1, 2, 3, 4], [10, 10, 10, 10]))

    def test_too_few_samples_is_undefined(self):
        self.assertIsNone(pearson([1, 2], [10, 20]))


class ScannabilityErrorTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="scannability@example.cc", password="x", name="Athlete")

    def test_a_power_and_duration_based_workout_is_scannable(self):
        workout = _make_gorby_workout(self.athlete)
        self.assertIsNone(scannability_error(workout))

    def test_a_workout_with_no_steps_is_not_scannable(self):
        workout = Workout.objects.create(created_by=self.athlete, name="Empty", sport="bike")
        self.assertIsNotNone(scannability_error(workout))

    def test_a_pace_target_step_is_not_scannable(self):
        workout = Workout.objects.create(created_by=self.athlete, name="Pace run", sport="run")
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="time",
            duration=1200,
            target_type="pace",
            target_low=90,
            target_high=90,
        )
        self.assertIsNotNone(scannability_error(workout))

    def test_a_pace_target_step_is_scannable_by_laps(self):
        """correlate_laps never looks at target_type - it only compares real lap duration/
        distance against the step's own planned duration/distance - so a pace-targeted (or any
        non-power-targeted) workout, normally rejected outright, should still be scannable by
        laps."""
        workout = Workout.objects.create(created_by=self.athlete, name="Pace run", sport="run")
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="time",
            duration=1200,
            target_type="pace",
            target_low=90,
            target_high=90,
        )
        self.assertIsNotNone(scannability_error(workout, correlation_basis="power"))
        self.assertIsNone(scannability_error(workout, correlation_basis="laps"))

    def test_a_manual_end_type_step_with_a_real_target_is_not_scannable(self):
        workout = Workout.objects.create(created_by=self.athlete, name="Manual", sport="bike")
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="manual",
            target_type="power",
            target_low=100,
            target_high=100,
        )
        self.assertIsNotNone(scannability_error(workout))

    def test_a_manual_end_type_step_with_an_open_target_is_scannable(self):
        workout = Workout.objects.create(created_by=self.athlete, name="Manual, open", sport="bike")
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="manual",
            target_type="open",
        )
        self.assertIsNone(scannability_error(workout))

    def test_a_distance_end_type_step_is_scannable_if_power_targeted(self):
        workout = Workout.objects.create(created_by=self.athlete, name="Distance", sport="bike")
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="distance",
            distance=5000,
            target_type="power",
            target_low=100,
            target_high=100,
        )
        self.assertIsNone(scannability_error(workout))

    def test_a_distance_end_type_step_with_no_distance_value_is_not_scannable(self):
        workout = Workout.objects.create(created_by=self.athlete, name="Distance, no value", sport="bike")
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="distance",
            distance=None,
            target_type="power",
            target_low=100,
            target_high=100,
        )
        self.assertIsNotNone(scannability_error(workout))

    def test_excluding_a_kind_still_scannable_if_other_steps_remain(self):
        workout = _make_gorby_workout(self.athlete)

        self.assertIsNone(scannability_error(workout, excluded_kinds=frozenset({"warmup"})))

    def test_excluding_every_kind_present_is_not_scannable(self):
        workout = Workout.objects.create(created_by=self.athlete, name="Warmup only", sport="bike", duration=300)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="warmup",
            end_type="time",
            duration=300,
            target_type="power",
            target_low=60,
            target_high=60,
        )

        self.assertIsNotNone(scannability_error(workout, excluded_kinds=frozenset({"warmup"})))

    def test_an_excluded_steps_own_validity_is_irrelevant(self):
        """A manual-ended cooldown would normally fail scannability - but not if the caller has
        already chosen to exclude cooldowns entirely, since that step never reaches curve
        construction either way."""
        workout = Workout.objects.create(created_by=self.athlete, name="Manual cooldown", sport="bike", duration=600)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="time",
            duration=300,
            target_type="power",
            target_low=100,
            target_high=100,
        )
        WorkoutStep.objects.create(
            workout=workout,
            order=1,
            kind="cool",
            end_type="manual",
            target_type="power",
            target_low=50,
            target_high=50,
        )

        self.assertIsNotNone(scannability_error(workout))
        self.assertIsNone(scannability_error(workout, excluded_kinds=frozenset({"cool"})))


class BuildExpectedCurveTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="curve@example.cc", password="x", name="Athlete")

    def test_pct_ftp_steps_pass_through_unchanged(self):
        workout = _make_gorby_workout(self.athlete)

        curve = build_expected_curve(workout)

        self.assertEqual(
            curve,
            [
                (0, 600, 60.0),
                (600, 900, 110.0),
                (900, 1200, 52.5),
                (1200, 1500, 110.0),
                (1500, 1800, 52.5),
                (1800, 2100, 110.0),
                (2100, 2400, 52.5),
                (2400, 2700, 110.0),
                (2700, 3000, 52.5),
                (3000, 3300, 110.0),
                (3300, 3600, 52.5),
            ],
        )

    def test_excluding_a_kind_drops_its_segment_but_keeps_later_offsets_absolute(self):
        workout = _make_gorby_workout(self.athlete)

        curve = build_expected_curve(workout, excluded_kinds=frozenset({"warmup"}))

        # The leading warmup segment is gone entirely, but every remaining segment keeps its
        # original 600-3600 timeline position - not renumbered to start at 0 - since the real
        # activity recording still covers that first 600s in real time.
        self.assertEqual(
            curve,
            [
                (600, 900, 110.0),
                (900, 1200, 52.5),
                (1200, 1500, 110.0),
                (1500, 1800, 52.5),
                (1800, 2100, 110.0),
                (2100, 2400, 52.5),
                (2400, 2700, 110.0),
                (2700, 3000, 52.5),
                (3000, 3300, 110.0),
                (3300, 3600, 52.5),
            ],
        )

    def test_a_watts_unit_step_is_converted_using_the_athletes_ftp(self):
        self.athlete.ftp = 250
        self.athlete.save(update_fields=["ftp"])
        workout = Workout.objects.create(created_by=self.athlete, name="Watts", sport="bike")
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="time",
            duration=300,
            target_type="power",
            power_unit="watts",
            target_low=275,
            target_high=275,
        )

        [(start, end, pct)] = build_expected_curve(workout)
        self.assertEqual((start, end), (0, 300))
        self.assertAlmostEqual(pct, 110.0)

    def test_a_watts_unit_step_falls_back_to_the_default_reference_with_no_athlete_ftp_set(self):
        workout = Workout.objects.create(created_by=self.athlete, name="Watts, no FTP", sport="bike")
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="time",
            duration=300,
            target_type="power",
            power_unit="watts",
            target_low=265,
            target_high=265,
        )

        # 265W / the same 265W default calculations.normalize_power_units falls back to = 100%.
        self.assertEqual(build_expected_curve(workout), [(0, 300, 100.0)])


class CorrelateActivityTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="correlate@example.cc", password="x", name="Athlete")

    def test_a_perfectly_matching_activity_scores_close_to_1(self):
        workout = _make_gorby_workout(self.athlete)
        curve = build_expected_curve(workout)
        activity = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Match", start_date=timezone.now(), moving_time=3600
        )
        _seed_matching_records(activity, 3601, ftp=250)

        result = correlate_activity(curve, activity)

        self.assertIsNotNone(result)
        r, coverage, implied_ftp = result
        self.assertGreater(r, 0.99)
        self.assertEqual(coverage, 1.0)
        self.assertAlmostEqual(implied_ftp, 250, delta=2)

    def test_a_constant_power_activity_cannot_be_correlated_against_a_varying_target(self):
        workout = _make_gorby_workout(self.athlete)
        curve = build_expected_curve(workout)
        activity = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Steady", start_date=timezone.now(), moving_time=3600
        )
        for t in range(3601):
            Record.objects.create(activity=activity, t=t, ts=activity.start_date + timedelta(seconds=t), power=180)

        self.assertIsNone(correlate_activity(curve, activity))

    def test_no_records_returns_none(self):
        workout = _make_gorby_workout(self.athlete)
        curve = build_expected_curve(workout)
        activity = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Empty", start_date=timezone.now(), moving_time=3600
        )

        self.assertIsNone(correlate_activity(curve, activity))

    def test_sporadic_zero_power_dropouts_are_excluded_not_penalized(self):
        """Regression coverage for a real activity found live: a sensor/connection dropout reads
        as power=0 for a few seconds at a time (confirmed against the raw FIT records - cadence
        and heart rate carry on unaffected through the gap, so it isn't a genuine stop), which
        was dragging a structurally-strong match down to a mediocre correlation score. Zeros
        should be excluded like missing data, not paired as real "no effort" samples."""
        workout = _make_gorby_workout(self.athlete)
        curve = build_expected_curve(workout)
        activity = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Dropouts", start_date=timezone.now(), moving_time=3600
        )
        _seed_matching_records(activity, 3601, ftp=250)
        # Sprinkle in dropouts throughout the ride, mirroring the real activity's pattern (many
        # short zero-power runs scattered across the whole duration, not clustered in one spot).
        dropout_ts = list(range(50, 3550, 137))
        Record.objects.filter(activity=activity, t__in=dropout_ts).update(power=0)

        result = correlate_activity(curve, activity)

        self.assertIsNotNone(result)
        r, coverage, _implied_ftp = result
        self.assertGreater(r, 0.99)
        self.assertLess(coverage, 1.0)


class CorrelateRecordsByStepBoundaryTests(TestCase):
    """The distance-ended-step counterpart to CorrelateActivityTests - see match_scan.py's
    module docstring for why a distance-ended step can't use the reusable time-based curve."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="correlate-distance@example.cc", password="x", name="Athlete")

    def test_a_perfectly_matching_activity_scores_close_to_1(self):
        workout = _make_distance_gorby_workout(self.athlete)
        activity = Activity.objects.create(
            athlete=self.athlete, sport="run", name="Match", start_date=timezone.now(), moving_time=1425
        )
        _seed_matching_records_with_distance(activity, 1426, ftp=250)
        records = list(activity.records.order_by("t").values_list("t", "distance_km", "power"))

        result = correlate_records_by_step_boundary(workout, activity, records, reference=250)

        self.assertIsNotNone(result)
        r, coverage, implied_ftp = result
        # Fewer, larger steps than the time-based Gorby fixture (3 reps of 2 steps vs 5), so
        # boundary-sample dilution costs slightly more of the correlation - still unambiguously
        # a near-perfect match.
        self.assertGreater(r, 0.98)
        self.assertEqual(coverage, 1.0)
        self.assertAlmostEqual(implied_ftp, 250, delta=2)

    def test_no_records_returns_none(self):
        workout = _make_distance_gorby_workout(self.athlete)
        activity = Activity.objects.create(
            athlete=self.athlete, sport="run", name="Empty", start_date=timezone.now(), moving_time=1425
        )

        self.assertIsNone(correlate_records_by_step_boundary(workout, activity, [], reference=250))

    def test_excluded_kinds_still_advance_the_offset(self):
        """Mirrors build_expected_curve's own exclusion semantics: an excluded step's span is
        dropped from the correlation, but the boundary walk still advances past it - a later
        step's own distance boundary is measured from where the excluded step actually ended in
        the real data, not as if it never existed."""
        workout = _make_distance_gorby_workout(self.athlete)
        activity = Activity.objects.create(
            athlete=self.athlete, sport="run", name="Match", start_date=timezone.now(), moving_time=1425
        )
        _seed_matching_records_with_distance(activity, 1426, ftp=250)
        records = list(activity.records.order_by("t").values_list("t", "distance_km", "power"))

        result = correlate_records_by_step_boundary(
            workout, activity, records, reference=250, excluded_kinds=frozenset({"warmup"})
        )

        self.assertIsNotNone(result)
        r, coverage, _implied_ftp = result
        self.assertGreater(r, 0.98)
        self.assertLess(coverage, 1.0)  # the warmup's 300 samples are dropped from the numerator


def _make_manual_step_workout(athlete: User) -> Workout:
    """warmup 300s@70%, then an open-target manual step (no plan boundary at all - real length
    comes from whichever of the candidate's own device laps the boundary walk lands on), then a
    400s@100% block. Deliberately only 2 leaf steps besides the manual one, since the point of
    these tests is the manual step's own boundary resolution, not a repeat structure.

    `duration=900` matches `_seed_manual_step_records`'s own real total exactly (warmup's 300s +
    the manual step's real 200s + the block's 400s) - a manual step has no plan-side duration to
    contribute of its own, so this can only ever be an approximation of a real matching
    candidate's actual moving time, same as any workout containing one; the duration pre-filter
    (`DURATION_TOLERANCE_SECONDS`) still needs it in the right ballpark to let a real match
    through at all.
    """
    workout = Workout.objects.create(created_by=athlete, name="Manual Middle", sport="bike", duration=900)
    WorkoutStep.objects.create(
        workout=workout,
        order=0,
        kind="warmup",
        end_type="time",
        duration=300,
        target_type="power",
        target_low=70,
        target_high=70,
    )
    WorkoutStep.objects.create(
        workout=workout,
        order=1,
        kind="block",
        end_type="manual",
        target_type="open",
    )
    WorkoutStep.objects.create(
        workout=workout,
        order=2,
        kind="block",
        end_type="time",
        duration=400,
        target_type="power",
        target_low=100,
        target_high=100,
    )
    return workout


def _seed_manual_step_records(
    activity: Activity, warmup_seconds: int = 301, manual_seconds: int = 200, block_seconds: int = 400, ftp: float = 250
) -> None:
    """901 records total (matching `_make_manual_step_workout`'s warmup(300)+manual+block(400)
    shape): t=0..300 at the warmup's 175W (70%*250), t=301..500 at a junk power the manual step
    must never surface in the correlation, t=501..900 at the block's 250W (100%*250). Two real
    device laps: one covering the warmup's own 300s span exactly (so the manual step's boundary
    search starts from a lap that's already "used up" by the time the walk reaches it) and a
    second covering exactly the manual step's real 200s span - the one the boundary walk is
    actually meant to find."""
    for t in range(warmup_seconds + manual_seconds + block_seconds):
        if t < warmup_seconds:
            power = round(0.70 * ftp)
        elif t < warmup_seconds + manual_seconds:
            power = 999  # a real, but structurally meaningless, reading - must be excluded
        else:
            power = round(1.00 * ftp)
        Record.objects.create(activity=activity, t=t, ts=activity.start_date + timedelta(seconds=t), power=power)
    Lap.objects.create(activity=activity, index=1, duration=warmup_seconds - 1, distance_km=0.0)
    Lap.objects.create(activity=activity, index=2, duration=manual_seconds, distance_km=0.0)
    Lap.objects.create(activity=activity, index=3, duration=block_seconds, distance_km=0.0)


class CorrelateRecordsByStepBoundaryManualStepTests(TestCase):
    """Exercises the "manual"-end_type branch of correlate_records_by_step_boundary - see that
    function's own docstring for the full reasoning on why it consults the candidate's own real
    device laps rather than any plan value."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="correlate-manual@example.cc", password="x", name="Athlete")

    def test_the_manual_step_contributes_nothing_but_correctly_advances_the_walk(self):
        workout = _make_manual_step_workout(self.athlete)
        activity = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Match", start_date=timezone.now(), moving_time=900
        )
        _seed_manual_step_records(activity)
        records = list(activity.records.order_by("t").values_list("t", "distance_km", "power"))

        result = correlate_records_by_step_boundary(workout, activity, records, reference=250)

        self.assertIsNotNone(result)
        r, coverage, _implied_ftp = result
        # Only warmup (301 samples) and block (400 samples) ever reach the correlation - a
        # clean two-level relationship (175W at 70%, 250W at 100%), so this should read as an
        # essentially perfect match despite the manual step's junk power sitting right between
        # them in the raw stream.
        self.assertGreater(r, 0.99)
        self.assertAlmostEqual(coverage, 701 / 901, places=3)  # 200 manual-step samples excluded

    def test_running_out_of_laps_folds_the_remainder_into_the_manual_step(self):
        """If the candidate has fewer real device laps than the walk needs (a merged or missing
        lap press), the remaining records are folded into the manual step and the walk ends
        there - the same "activity's own recording came up short" fallback every other end_type
        gets naturally when its own boundary is never reached."""
        workout = _make_manual_step_workout(self.athlete)
        activity = Activity.objects.create(
            athlete=self.athlete, sport="bike", name="Short on laps", start_date=timezone.now(), moving_time=900
        )
        _seed_manual_step_records(activity)
        # Only one real lap - covering just the warmup's own span - so the boundary walk has
        # nothing left to resolve the manual step's real length with.
        activity.laps.all().delete()
        Lap.objects.create(activity=activity, index=1, duration=300, distance_km=0.0)
        records = list(activity.records.order_by("t").values_list("t", "distance_km", "power"))

        result = correlate_records_by_step_boundary(workout, activity, records, reference=250)

        # The trailing block step never gets reached at all (record_idx runs out on the manual
        # step), so only the warmup's 301 samples exist to correlate against - a single-value x
        # series, which pearson() correctly reports as undefined.
        self.assertIsNone(result)


class RankWorkoutsForActivityTests(TestCase):
    """The mirror image of the CorrelateActivityTests/WorkoutMatchScanEndpointTests above: one
    activity ranked against many candidate workouts, instead of one workout against many
    candidate activities. Backs the activity -> workout-library endpoint and the ingest-time
    auto-match tie-break."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="rank@example.cc", password="x", name="Athlete")

    def _activity(self, **overrides):
        defaults = {
            "athlete": self.athlete,
            "sport": "bike",
            "name": "Ride",
            "start_date": timezone.now(),
            "moving_time": 3600,
        }
        defaults.update(overrides)
        return Activity.objects.create(**defaults)

    def test_ranks_the_correlating_workout_first(self):
        matching = _make_gorby_workout(self.athlete)
        matching.duration = 3600
        matching.save(update_fields=["duration"])
        flat = Workout.objects.create(created_by=self.athlete, name="Flat", sport="bike", duration=3600)
        WorkoutStep.objects.create(
            workout=flat,
            order=0,
            kind="block",
            end_type="time",
            duration=3600,
            target_type="power",
            target_low=70,
            target_high=70,
        )
        activity = self._activity()
        _seed_matching_records(activity, 3601, ftp=250)

        ranked = rank_workouts_for_activity([flat, matching], activity)

        # flat is excluded entirely (zero-variance curve, undefined correlation - see
        # test_a_flat_candidate_is_excluded_as_undefined_correlation below), so the matching
        # workout isn't just ranked first, it's the only survivor.
        self.assertEqual([w.id for w, *_ in ranked], [matching.id])
        self.assertGreater(ranked[0][1], 0.99)

    def test_duration_mismatch_excludes_a_workout_before_fetching_its_steps(self):
        activity = self._activity()
        _seed_matching_records(activity, 3601, ftp=250)
        too_short = Workout.objects.create(created_by=self.athlete, name="Short", sport="bike", duration=600)

        self.assertEqual(rank_workouts_for_activity([too_short], activity), [])

    def test_a_flat_candidate_is_excluded_as_undefined_correlation(self):
        activity = self._activity()
        _seed_matching_records(activity, 3601, ftp=250)
        flat = Workout.objects.create(created_by=self.athlete, name="Flat", sport="bike", duration=3600)
        WorkoutStep.objects.create(
            workout=flat,
            order=0,
            kind="block",
            end_type="time",
            duration=3600,
            target_type="power",
            target_low=70,
            target_high=70,
        )

        self.assertEqual(rank_workouts_for_activity([flat], activity), [])

    def test_no_records_returns_empty(self):
        matching = _make_gorby_workout(self.athlete)
        matching.duration = 3600
        matching.save(update_fields=["duration"])
        activity = self._activity()

        self.assertEqual(rank_workouts_for_activity([matching], activity), [])


@workouts_urlconf
class WorkoutMatchScanEndpointTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="scan-athlete@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="scan-outsider@example.cc", password="x", name="Outsider")
        self.workout = _make_gorby_workout(self.athlete)
        self.start = timezone.now()

    def _make_activity(self, **overrides):
        defaults = {
            "athlete": self.athlete,
            "sport": "bike",
            "name": "Ride",
            "start_date": self.start,
            "moving_time": 3600,
        }
        defaults.update(overrides)
        return Activity.objects.create(**defaults)

    def test_rejects_a_non_power_workout(self):
        run = Workout.objects.create(created_by=self.athlete, name="Pace run", sport="run")
        WorkoutStep.objects.create(
            workout=run,
            order=0,
            kind="block",
            end_type="time",
            duration=1200,
            target_type="pace",
            target_low=90,
            target_high=90,
        )

        response = _bearer_client(self.athlete).post(f"/v1/workouts/{run.id}/match-scans")

        self.assertEqual(response.status_code, 400)

    def test_outsider_forbidden(self):
        response = _bearer_client(self.outsider).post(f"/v1/workouts/{self.workout.id}/match-scans")
        self.assertEqual(response.status_code, 403)

    def test_defaults_to_excluding_warmup_and_cool_when_the_body_is_omitted(self):
        response = _bearer_client(self.athlete).post(f"/v1/workouts/{self.workout.id}/match-scans")

        self.assertEqual(response.status_code, 202)
        self.assertEqual(sorted(response.json()["excluded_step_kinds"]), ["cool", "warmup"])

    def test_accepts_an_explicit_excluded_step_kinds_list(self):
        response = _bearer_client(self.athlete).post(
            f"/v1/workouts/{self.workout.id}/match-scans", {"excluded_step_kinds": ["warmup"]}, format="json"
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["excluded_step_kinds"], ["warmup"])

    def test_rejects_an_invalid_step_kind(self):
        response = _bearer_client(self.athlete).post(
            f"/v1/workouts/{self.workout.id}/match-scans", {"excluded_step_kinds": ["nonsense"]}, format="json"
        )

        self.assertEqual(response.status_code, 400)

    def test_defaults_to_time_duration_basis_when_the_body_is_omitted(self):
        response = _bearer_client(self.athlete).post(f"/v1/workouts/{self.workout.id}/match-scans")

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["duration_basis"], "time")

    def test_defaults_to_no_smoothing_when_the_body_is_omitted(self):
        response = _bearer_client(self.athlete).post(f"/v1/workouts/{self.workout.id}/match-scans")

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["smooth_power"], False)

    def test_defaults_to_power_correlation_basis_when_the_body_is_omitted(self):
        response = _bearer_client(self.athlete).post(f"/v1/workouts/{self.workout.id}/match-scans")

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["correlation_basis"], "power")

    def test_rejects_an_invalid_correlation_basis(self):
        response = _bearer_client(self.athlete).post(
            f"/v1/workouts/{self.workout.id}/match-scans", {"correlation_basis": "nonsense"}, format="json"
        )

        self.assertEqual(response.status_code, 400)

    def test_laps_correlation_basis_scores_a_structurally_matching_candidate_near_one(self):
        # workout.duration set to match moving_time exactly - the (unrelated) duration pre-filter
        # isn't what this test is about; correlate_laps itself never reads workout.duration at
        # all, only each step's own distance/duration.
        workout = Workout.objects.create(created_by=self.athlete, name="Trail", sport="run", duration=10746)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="warmup",
            end_type="distance",
            distance=16000,
            target_type="power",
            target_low=79,
            target_high=86,
        )
        WorkoutStep.objects.create(
            workout=workout,
            order=1,
            kind="block",
            end_type="distance",
            distance=18000,
            target_type="power",
            target_low=89,
            target_high=98,
        )
        WorkoutStep.objects.create(
            workout=workout,
            order=2,
            kind="cool",
            end_type="distance",
            distance=1000,
            target_type="power",
            target_low=65,
            target_high=75,
        )
        activity = self._make_activity(sport="run", name="Trail match", moving_time=10746, distance_km=35.014)
        Lap.objects.create(activity=activity, index=0, duration=5206, distance_km=16.0041396484375)
        Lap.objects.create(activity=activity, index=1, duration=5218, distance_km=18.009779296875)
        Lap.objects.create(activity=activity, index=2, duration=321, distance_km=1.0000900268554687)

        client = _bearer_client(self.athlete)
        create_response = client.post(
            f"/v1/workouts/{workout.id}/match-scans",
            {"excluded_step_kinds": [], "correlation_basis": "laps"},
            format="json",
        )
        self.assertEqual(create_response.status_code, 202)
        self.assertEqual(create_response.json()["correlation_basis"], "laps")
        scan_id = create_response.json()["id"]

        detail = client.get(f"/v1/workouts/{workout.id}/match-scans/{scan_id}").json()
        self.assertEqual(detail["status"], "ready")
        self.assertEqual([c["activity_id"] for c in detail["candidates"]], [activity.id])
        self.assertGreater(detail["candidates"][0]["correlation"], 0.999)

    def test_laps_correlation_basis_ignores_the_unreliable_duration_pre_filter(self):
        # Regression coverage for a real false negative found live: workout.duration (11020)
        # here is a pace *estimate* for a distance-ended plan (see
        # total_planned_distance_meters's own docstring) - the real matching activity's actual
        # moving_time (10746) differs from it by 274s, well outside DURATION_TOLERANCE_SECONDS's
        # 60s window. The whole point of "laps" basis is to not care about that estimate at all,
        # so this candidate must still be found even though the duration/distance pre-filter
        # (which any OTHER basis would apply) would have rejected it outright.
        workout = Workout.objects.create(created_by=self.athlete, name="Trail", sport="run", duration=11020)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="warmup",
            end_type="distance",
            distance=16000,
            target_type="power",
            target_low=79,
            target_high=86,
        )
        WorkoutStep.objects.create(
            workout=workout,
            order=1,
            kind="block",
            end_type="distance",
            distance=18000,
            target_type="power",
            target_low=89,
            target_high=98,
        )
        WorkoutStep.objects.create(
            workout=workout,
            order=2,
            kind="cool",
            end_type="distance",
            distance=1000,
            target_type="power",
            target_low=65,
            target_high=75,
        )
        activity = self._make_activity(sport="run", name="Trail match", moving_time=10746, distance_km=35.014)
        Lap.objects.create(activity=activity, index=0, duration=5206, distance_km=16.0041396484375)
        Lap.objects.create(activity=activity, index=1, duration=5218, distance_km=18.009779296875)
        Lap.objects.create(activity=activity, index=2, duration=321, distance_km=1.0000900268554687)

        client = _bearer_client(self.athlete)
        create_response = client.post(
            f"/v1/workouts/{workout.id}/match-scans",
            {"excluded_step_kinds": [], "correlation_basis": "laps"},
            format="json",
        )
        scan_id = create_response.json()["id"]

        detail = client.get(f"/v1/workouts/{workout.id}/match-scans/{scan_id}").json()
        self.assertEqual([c["activity_id"] for c in detail["candidates"]], [activity.id])
        self.assertGreater(detail["candidates"][0]["correlation"], 0.999)

    def test_laps_correlation_basis_drops_a_candidate_with_a_mismatched_lap_count(self):
        workout = Workout.objects.create(created_by=self.athlete, name="Two-step", sport="run", duration=1800)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="distance",
            distance=8000,
            target_type="power",
            target_low=80,
            target_high=80,
        )
        WorkoutStep.objects.create(
            workout=workout,
            order=1,
            kind="block",
            end_type="distance",
            distance=9000,
            target_type="power",
            target_low=90,
            target_high=90,
        )
        activity = self._make_activity(sport="run", name="Unlapped", moving_time=1800)
        Lap.objects.create(activity=activity, index=0, duration=1800, distance_km=17.0)  # 1 lap, not 2

        client = _bearer_client(self.athlete)
        create_response = client.post(
            f"/v1/workouts/{workout.id}/match-scans",
            {"excluded_step_kinds": [], "correlation_basis": "laps"},
            format="json",
        )
        scan_id = create_response.json()["id"]

        detail = client.get(f"/v1/workouts/{workout.id}/match-scans/{scan_id}").json()
        self.assertEqual(detail["candidates"], [])

    def test_smoothing_raises_correlation_for_a_noisy_but_structurally_matching_candidate(self):
        # Mirrors a real false-negative found live: a trail run's segment averages matched its
        # plan almost exactly, but a modest between-segment gap next to real terrain/stride
        # noise capped the raw correlation well below where a genuine match should score. A
        # deterministic +-25W zigzag stands in for that noise here - it cancels out almost
        # completely once smoothed, but dilutes the raw correlation substantially left alone.
        workout = Workout.objects.create(created_by=self.athlete, name="Smoothing", sport="bike", duration=1800)
        WorkoutStep.objects.create(
            workout=workout,
            order=0,
            kind="block",
            end_type="time",
            duration=900,
            target_type="power",
            target_low=70,
            target_high=70,
        )
        WorkoutStep.objects.create(
            workout=workout,
            order=1,
            kind="block",
            end_type="time",
            duration=900,
            target_type="power",
            target_low=85,
            target_high=85,
        )
        activity = self._make_activity(name="Noisy match", moving_time=1800)
        for t in range(1801):
            base_pct = 0.70 if t < 900 else 0.85
            noise = 25 if t % 2 == 0 else -25
            Record.objects.create(
                activity=activity, t=t, ts=self.start + timedelta(seconds=t), power=round(base_pct * 250) + noise
            )

        client = _bearer_client(self.athlete)

        raw_create = client.post(f"/v1/workouts/{workout.id}/match-scans", {"smooth_power": False}, format="json")
        raw_scan = client.get(f"/v1/workouts/{workout.id}/match-scans/{raw_create.json()['id']}").json()
        raw_correlation = raw_scan["candidates"][0]["correlation"]

        smoothed_create = client.post(f"/v1/workouts/{workout.id}/match-scans", {"smooth_power": True}, format="json")
        self.assertEqual(smoothed_create.json()["smooth_power"], True)
        smoothed_scan = client.get(f"/v1/workouts/{workout.id}/match-scans/{smoothed_create.json()['id']}").json()
        smoothed_correlation = smoothed_scan["candidates"][0]["correlation"]

        self.assertLess(raw_correlation, 0.7)
        self.assertGreater(smoothed_correlation, 0.95)
        self.assertGreater(smoothed_correlation, raw_correlation)

    def test_rejects_an_invalid_duration_basis(self):
        response = _bearer_client(self.athlete).post(
            f"/v1/workouts/{self.workout.id}/match-scans", {"duration_basis": "nonsense"}, format="json"
        )

        self.assertEqual(response.status_code, 400)

    def test_rejects_distance_basis_when_the_workout_has_no_determinable_distance(self):
        # self.workout (_make_gorby_workout) is entirely time-ended bike steps - total planned
        # distance resolves to 0 (no pace-based inference path for bike), so "distance" basis
        # has nothing to filter candidates by.
        response = _bearer_client(self.athlete).post(
            f"/v1/workouts/{self.workout.id}/match-scans", {"duration_basis": "distance"}, format="json"
        )

        self.assertEqual(response.status_code, 400)

    def test_distance_basis_admits_a_candidate_far_outside_the_duration_tolerance(self):
        # The real Trail Long Run bug: a distance-ended workout's `duration` is only a pace
        # estimate, so a genuine match's real moving_time can legitimately differ from it by far
        # more than DURATION_TOLERANCE_SECONDS, while its *distance* tracks the plan closely.
        workout = _make_distance_only_workout(self.athlete)  # duration=3000 (a pace guess), distance=3000m
        # moving_time 500s off workout.duration (a pace guess), but distance_km matches closely
        match = self._make_activity(sport="run", name="Real trail match", moving_time=2500, distance_km=3.0)
        _seed_distance_only_records(match, 2500, ftp=250, total_distance_km=3.0)

        client = _bearer_client(self.athlete)
        create_response = client.post(
            f"/v1/workouts/{workout.id}/match-scans", {"duration_basis": "distance"}, format="json"
        )
        self.assertEqual(create_response.status_code, 202)
        self.assertEqual(create_response.json()["duration_basis"], "distance")
        scan_id = create_response.json()["id"]

        detail_response = client.get(f"/v1/workouts/{workout.id}/match-scans/{scan_id}")
        data = detail_response.json()
        self.assertEqual(data["status"], "ready")
        self.assertEqual([c["activity_id"] for c in data["candidates"]], [match.id])
        self.assertLess(data["candidates"][0]["distance_diff_km"], 0.1)

    def test_time_basis_still_rejects_the_same_candidate_outside_the_duration_tolerance(self):
        # Same workout/candidate as the test above, but the default "time" basis - proving the
        # distance-diff candidate above was only found because of the explicit basis choice, not
        # because the duration pre-filter had somehow stopped mattering.
        workout = _make_distance_only_workout(self.athlete)
        match = self._make_activity(sport="run", name="Real trail match", moving_time=2500, distance_km=3.0)
        _seed_distance_only_records(match, 2500, ftp=250, total_distance_km=3.0)

        client = _bearer_client(self.athlete)
        create_response = client.post(f"/v1/workouts/{workout.id}/match-scans")
        scan_id = create_response.json()["id"]

        detail_response = client.get(f"/v1/workouts/{workout.id}/match-scans/{scan_id}")
        data = detail_response.json()
        self.assertEqual(data["processed_candidates"], 0)
        self.assertEqual(data["candidates"], [])

    def test_finds_the_matching_activity_and_excludes_unrelated_candidates(self):
        match = self._make_activity(name="Real match")
        _seed_matching_records(match, 3601, ftp=250)

        wrong_sport = self._make_activity(sport="run", name="Wrong sport")
        _seed_matching_records(wrong_sport, 3601, ftp=250)

        already_matched = self._make_activity(name="Already matched", workout=self.workout)
        _seed_matching_records(already_matched, 3601, ftp=250)

        too_short = self._make_activity(name="Too short", moving_time=1200)
        _seed_matching_records(too_short, 1201, ftp=250)

        client = _bearer_client(self.athlete)
        create_response = client.post(f"/v1/workouts/{self.workout.id}/match-scans")
        self.assertEqual(create_response.status_code, 202)
        scan_id = create_response.json()["id"]

        # CELERY_TASK_ALWAYS_EAGER (config/settings_test.py) runs the scan synchronously as
        # part of the POST above, so it's already "ready" by the time we poll.
        detail_response = client.get(f"/v1/workouts/{self.workout.id}/match-scans/{scan_id}")
        data = detail_response.json()
        self.assertEqual(data["status"], "ready")
        self.assertEqual(data["processed_candidates"], 1)  # only `match` passes the duration pre-filter
        self.assertEqual([c["activity_id"] for c in data["candidates"]], [match.id])
        self.assertGreater(data["candidates"][0]["correlation"], 0.99)

    def test_finds_the_matching_activity_for_a_distance_ended_workout(self):
        workout = _make_distance_gorby_workout(self.athlete)
        match = self._make_activity(sport="run", name="Real match", moving_time=1425)
        _seed_matching_records_with_distance(match, 1426, ftp=250)
        wrong_sport = self._make_activity(sport="bike", name="Wrong sport", moving_time=1425)
        _seed_matching_records_with_distance(wrong_sport, 1426, ftp=250)

        client = _bearer_client(self.athlete)
        create_response = client.post(f"/v1/workouts/{workout.id}/match-scans")
        self.assertEqual(create_response.status_code, 202)
        scan_id = create_response.json()["id"]

        detail_response = client.get(f"/v1/workouts/{workout.id}/match-scans/{scan_id}")
        data = detail_response.json()
        self.assertEqual(data["status"], "ready")
        self.assertEqual([c["activity_id"] for c in data["candidates"]], [match.id])
        self.assertGreater(data["candidates"][0]["correlation"], 0.98)

    def test_finds_the_matching_activity_for_a_workout_with_a_manual_open_step(self):
        workout = _make_manual_step_workout(self.athlete)
        match = self._make_activity(sport="bike", name="Real match", moving_time=900)
        _seed_manual_step_records(match)

        client = _bearer_client(self.athlete)
        # Explicit empty exclusion list - the endpoint's own default excludes "warmup", which
        # would leave only the block step's samples (a single, constant target%/power pair) to
        # correlate against, an unrelated degenerate case this test isn't about.
        create_response = client.post(
            f"/v1/workouts/{workout.id}/match-scans", {"excluded_step_kinds": []}, format="json"
        )
        self.assertEqual(create_response.status_code, 202)
        scan_id = create_response.json()["id"]

        detail_response = client.get(f"/v1/workouts/{workout.id}/match-scans/{scan_id}")
        data = detail_response.json()
        self.assertEqual(data["status"], "ready")
        self.assertEqual([c["activity_id"] for c in data["candidates"]], [match.id])
        self.assertGreater(data["candidates"][0]["correlation"], 0.99)

    def test_a_second_post_while_a_scan_is_active_returns_the_existing_one(self):
        existing = WorkoutMatchScan.objects.create(workout=self.workout, status="processing")

        response = _bearer_client(self.athlete).post(f"/v1/workouts/{self.workout.id}/match-scans")

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["id"], existing.id)
        self.assertEqual(WorkoutMatchScan.objects.filter(workout=self.workout).count(), 1)
