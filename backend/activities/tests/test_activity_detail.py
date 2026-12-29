from datetime import UTC, date, datetime, timedelta

from django.test import TestCase

from accounts.models import User, UserRelationship
from athletes.models import ThresholdHistory
from gear.models import Bike, Shoe, ShoeModel, ShoeModelVersion
from workouts.models import Workout, WorkoutStep, WorkoutTag

from ..models import Activity, ActivityTag, Lap, Record, Tag
from .helpers import _bearer_client, _delegated_client, _make_activity


class ActivityDetailViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")

    def test_get_detail(self):
        activity = _make_activity(self.athlete)
        response = _bearer_client(self.athlete).get(f"/v1/activities/{activity.id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], activity.id)

    def test_get_detail_not_found(self):
        response = _bearer_client(self.athlete).get("/v1/activities/act_doesnotexist")
        self.assertEqual(response.status_code, 404)

    def test_outsider_forbidden_on_detail(self):
        activity = _make_activity(self.athlete)
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.get(f"/v1/activities/{activity.id}")
        self.assertEqual(response.status_code, 403)

    def test_patch_rename_and_sport(self):
        activity = _make_activity(self.athlete)
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"name": "Renamed", "sport": "bike"}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["name"], "Renamed")
        self.assertEqual(response.json()["sport"], "bike")

    def test_patch_link_workout(self):
        activity = _make_activity(self.athlete)
        workout = Workout.objects.create(created_by=self.athlete, name="Z2 long ride", sport="bike")
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"workout_id": workout.id}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["workout_id"], workout.id)

    def test_patch_link_workout_belonging_to_someone_else_404(self):
        activity = _make_activity(self.athlete)
        other_athlete = User.objects.create_user(email="other2@example.cc", password="x", name="Other2")
        workout = Workout.objects.create(created_by=other_athlete, name="Not mine", sport="bike")
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"workout_id": workout.id}, format="json"
        )
        self.assertEqual(response.status_code, 404)

    def test_patch_unlink_workout(self):
        workout = Workout.objects.create(created_by=self.athlete, name="Z2 long ride", sport="bike")
        activity = _make_activity(self.athlete, workout=workout)
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"workout_id": None}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["workout_id"])

    def test_patch_link_bike(self):
        activity = _make_activity(self.athlete)
        bike = Bike.objects.create(athlete=self.athlete, name="Tarmac SL7")
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"bike_id": bike.id}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["bike_id"], bike.id)

    def test_patch_unlink_bike(self):
        bike = Bike.objects.create(athlete=self.athlete, name="Tarmac SL7")
        activity = _make_activity(self.athlete)
        activity.bike = bike
        activity.save(update_fields=["bike"])
        response = _bearer_client(self.athlete).patch(f"/v1/activities/{activity.id}", {"bike_id": None}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["bike_id"])

    def test_patch_link_bike_belonging_to_someone_else_404(self):
        activity = _make_activity(self.athlete)
        other_athlete = User.objects.create_user(email="other-bike@example.cc", password="x", name="Other")
        bike = Bike.objects.create(athlete=other_athlete, name="Not mine")
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"bike_id": bike.id}, format="json"
        )
        self.assertEqual(response.status_code, 404)

    def test_patch_link_shoe(self):
        activity = _make_activity(self.athlete)
        shoe_model = ShoeModel.objects.create(manufacturer="Nike", model="Vaporfly")
        version = ShoeModelVersion.objects.create(shoe_model=shoe_model, version="3")
        shoe = Shoe.objects.create(athlete=self.athlete, shoe_model_version=version, name="Race Day Flyers")
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"shoe_id": shoe.id}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["shoe_id"], shoe.id)

    def test_patch_unlink_shoe(self):
        shoe_model = ShoeModel.objects.create(manufacturer="Nike", model="Vaporfly")
        version = ShoeModelVersion.objects.create(shoe_model=shoe_model, version="3")
        shoe = Shoe.objects.create(athlete=self.athlete, shoe_model_version=version, name="Race Day Flyers")
        activity = _make_activity(self.athlete)
        activity.shoe = shoe
        activity.save(update_fields=["shoe"])
        response = _bearer_client(self.athlete).patch(f"/v1/activities/{activity.id}", {"shoe_id": None}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["shoe_id"])

    def test_patch_link_shoe_belonging_to_someone_else_404(self):
        activity = _make_activity(self.athlete)
        other_athlete = User.objects.create_user(email="other-shoe@example.cc", password="x", name="Other")
        shoe_model = ShoeModel.objects.create(manufacturer="Nike", model="Vaporfly")
        version = ShoeModelVersion.objects.create(shoe_model=shoe_model, version="3")
        shoe = Shoe.objects.create(athlete=other_athlete, shoe_model_version=version, name="Not mine")
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"shoe_id": shoe.id}, format="json"
        )
        self.assertEqual(response.status_code, 404)

    def test_patch_link_bike_adds_activity_distance_to_bike_mileage(self):
        activity = _make_activity(self.athlete, sport="bike", distance_km=42.0)
        bike = Bike.objects.create(athlete=self.athlete, name="Tarmac SL7", distance_km=100)
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"bike_id": bike.id}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        bike.refresh_from_db()
        self.assertEqual(bike.distance_km, 142)

    def test_patch_unlink_bike_subtracts_activity_distance(self):
        bike = Bike.objects.create(athlete=self.athlete, name="Tarmac SL7", distance_km=142)
        activity = _make_activity(self.athlete, sport="bike", distance_km=42.0, bike=bike)
        response = _bearer_client(self.athlete).patch(f"/v1/activities/{activity.id}", {"bike_id": None}, format="json")
        self.assertEqual(response.status_code, 200)
        bike.refresh_from_db()
        self.assertEqual(bike.distance_km, 100)

    def test_patch_change_bike_moves_the_distance(self):
        old_bike = Bike.objects.create(athlete=self.athlete, name="Old bike", distance_km=142)
        new_bike = Bike.objects.create(athlete=self.athlete, name="New bike", distance_km=0)
        activity = _make_activity(self.athlete, sport="bike", distance_km=42.0, bike=old_bike)
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"bike_id": new_bike.id}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        old_bike.refresh_from_db()
        new_bike.refresh_from_db()
        self.assertEqual(old_bike.distance_km, 100)
        self.assertEqual(new_bike.distance_km, 42)

    def test_patch_bike_id_unchanged_does_not_double_count(self):
        bike = Bike.objects.create(athlete=self.athlete, name="Tarmac SL7", distance_km=142)
        activity = _make_activity(self.athlete, sport="bike", distance_km=42.0, bike=bike)
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"bike_id": bike.id}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        bike.refresh_from_db()
        self.assertEqual(bike.distance_km, 142)

    def test_patch_link_shoe_adds_activity_distance_to_shoe_mileage(self):
        activity = _make_activity(self.athlete, sport="run", distance_km=10.4)
        shoe_model = ShoeModel.objects.create(manufacturer="Nike", model="Vaporfly")
        version = ShoeModelVersion.objects.create(shoe_model=shoe_model, version="3")
        shoe = Shoe.objects.create(athlete=self.athlete, shoe_model_version=version, name="Flyers", km=50)
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"shoe_id": shoe.id}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        shoe.refresh_from_db()
        self.assertEqual(shoe.km, 60)

    def test_patch_unlink_shoe_subtracts_activity_distance(self):
        shoe_model = ShoeModel.objects.create(manufacturer="Nike", model="Vaporfly")
        version = ShoeModelVersion.objects.create(shoe_model=shoe_model, version="3")
        shoe = Shoe.objects.create(athlete=self.athlete, shoe_model_version=version, name="Flyers", km=60)
        activity = _make_activity(self.athlete, sport="run", distance_km=10.4, shoe=shoe)
        response = _bearer_client(self.athlete).patch(f"/v1/activities/{activity.id}", {"shoe_id": None}, format="json")
        self.assertEqual(response.status_code, 200)
        shoe.refresh_from_db()
        self.assertEqual(shoe.km, 50)

    def test_delete_activity_subtracts_linked_gear_mileage(self):
        bike = Bike.objects.create(athlete=self.athlete, name="Tarmac SL7", distance_km=142)
        shoe_model = ShoeModel.objects.create(manufacturer="Nike", model="Vaporfly")
        version = ShoeModelVersion.objects.create(shoe_model=shoe_model, version="3")
        shoe = Shoe.objects.create(athlete=self.athlete, shoe_model_version=version, name="Flyers", km=60)
        activity = _make_activity(self.athlete, sport="bike", distance_km=42.0, bike=bike, shoe=shoe)
        response = _bearer_client(self.athlete).delete(f"/v1/activities/{activity.id}")
        self.assertEqual(response.status_code, 204)
        bike.refresh_from_db()
        shoe.refresh_from_db()
        self.assertEqual(bike.distance_km, 100)
        self.assertEqual(shoe.km, 18)

    # The following cover accepting a Scan-for-matches candidate applying the same match
    # preferences ingest-time auto-match already does (see activities/match_preferences.py) -
    # this PATCH endpoint is exactly what the "accept" click in the UI calls.

    def test_patch_link_workout_does_not_rename_by_default(self):
        activity = _make_activity(self.athlete, name="Morning Run")
        workout = Workout.objects.create(created_by=self.athlete, name="Z2 long ride", sport="run")

        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"workout_id": workout.id}, format="json"
        )

        self.assertEqual(response.json()["name"], "Morning Run")

    def test_patch_link_workout_renames_when_preference_enabled(self):
        self.athlete.rename_matched_activities = True
        self.athlete.save(update_fields=["rename_matched_activities"])
        activity = _make_activity(self.athlete, name="Morning Run")
        workout = Workout.objects.create(created_by=self.athlete, name="Z2 long ride", sport="run")

        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"workout_id": workout.id}, format="json"
        )

        self.assertEqual(response.json()["name"], "Z2 long ride")

    def test_patch_link_workout_prefers_an_explicit_name_over_the_rename_preference(self):
        self.athlete.rename_matched_activities = True
        self.athlete.save(update_fields=["rename_matched_activities"])
        activity = _make_activity(self.athlete, name="Morning Run")
        workout = Workout.objects.create(created_by=self.athlete, name="Z2 long ride", sport="run")

        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}",
            {"workout_id": workout.id, "name": "My own title"},
            format="json",
        )

        self.assertEqual(response.json()["name"], "My own title")

    def test_patch_link_workout_does_not_copy_tags_by_default(self):
        activity = _make_activity(self.athlete)
        workout = Workout.objects.create(created_by=self.athlete, name="Z2 long ride", sport="run")
        WorkoutTag.objects.create(workout=workout, tag=Tag.objects.create(athlete=self.athlete, name="endurance"))

        _bearer_client(self.athlete).patch(f"/v1/activities/{activity.id}", {"workout_id": workout.id}, format="json")

        self.assertFalse(ActivityTag.objects.filter(activity=activity, tag__name="endurance").exists())

    def test_patch_link_workout_copies_tags_when_preference_enabled(self):
        self.athlete.copy_matched_workout_tags = True
        self.athlete.save(update_fields=["copy_matched_workout_tags"])
        activity = _make_activity(self.athlete)
        workout = Workout.objects.create(created_by=self.athlete, name="Z2 long ride", sport="run")
        WorkoutTag.objects.create(workout=workout, tag=Tag.objects.create(athlete=self.athlete, name="endurance"))

        _bearer_client(self.athlete).patch(f"/v1/activities/{activity.id}", {"workout_id": workout.id}, format="json")

        activity_tag = ActivityTag.objects.get(activity=activity, tag__name="endurance")
        self.assertEqual(activity_tag.tag.origin, "manual")

    def test_patch_link_workout_regenerates_laps_when_preference_enabled(self):
        self.athlete.lap_source = "matched_workout"
        self.athlete.save(update_fields=["lap_source"])
        start = datetime(2026, 1, 1, 7, 0, tzinfo=UTC)
        activity = _make_activity(self.athlete, start_date=start)
        workout = Workout.objects.create(created_by=self.athlete, name="Z2 long ride", sport="run")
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
        for t in range(301):
            Record.objects.create(activity=activity, t=t, ts=start + timedelta(seconds=t), power=200)

        _bearer_client(self.athlete).patch(f"/v1/activities/{activity.id}", {"workout_id": workout.id}, format="json")

        self.assertEqual(activity.laps.count(), 1)
        self.assertEqual(activity.laps.first().workout_step_id, WorkoutStep.objects.get().id)

    def test_patch_leaves_laps_untouched_by_default(self):
        activity = _make_activity(self.athlete)
        workout = Workout.objects.create(created_by=self.athlete, name="Z2 long ride", sport="run")
        Lap.objects.create(activity=activity, index=1, duration=1800, distance_km=5.0)

        _bearer_client(self.athlete).patch(f"/v1/activities/{activity.id}", {"workout_id": workout.id}, format="json")

        laps = list(activity.laps.all())
        self.assertEqual(len(laps), 1)
        self.assertIsNone(laps[0].workout_step_id)

    def test_patch_resubmitting_the_same_workout_id_does_not_reapply_preferences(self):
        self.athlete.rename_matched_activities = True
        self.athlete.save(update_fields=["rename_matched_activities"])
        activity = _make_activity(self.athlete, name="Morning Run")
        workout = Workout.objects.create(created_by=self.athlete, name="Z2 long ride", sport="run")
        client = _bearer_client(self.athlete)
        client.patch(f"/v1/activities/{activity.id}", {"workout_id": workout.id}, format="json")
        client.patch(f"/v1/activities/{activity.id}", {"name": "Renamed by me"}, format="json")

        # Re-submitting the same workout_id (e.g. an unrelated form resave) must not clobber the
        # name the athlete set afterwards - it isn't a new match.
        response = client.patch(f"/v1/activities/{activity.id}", {"workout_id": workout.id}, format="json")

        self.assertEqual(response.json()["name"], "Renamed by me")

    def test_patch_unlinking_a_workout_does_not_apply_match_preferences(self):
        self.athlete.copy_matched_workout_tags = True
        self.athlete.save(update_fields=["copy_matched_workout_tags"])
        workout = Workout.objects.create(created_by=self.athlete, name="Z2 long ride", sport="run")
        WorkoutTag.objects.create(workout=workout, tag=Tag.objects.create(athlete=self.athlete, name="endurance"))
        activity = _make_activity(self.athlete, workout=workout)

        _bearer_client(self.athlete).patch(f"/v1/activities/{activity.id}", {"workout_id": None}, format="json")

        self.assertFalse(ActivityTag.objects.filter(activity=activity, tag__name="endurance").exists())

    def test_patch_weights_and_fluids(self):
        activity = _make_activity(self.athlete)
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}",
            {"start_weight_kg": 72.5, "end_weight_kg": 71.0, "fluids_ml": 750},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["start_weight_kg"], 72.5)
        self.assertEqual(data["end_weight_kg"], 71.0)
        self.assertEqual(data["fluids_ml"], 750)

    def test_patch_avg_air_temp_and_humidity_manual_on_bike(self):
        activity = _make_activity(self.athlete, sport="bike")
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}",
            {"avg_air_temp": 18.5, "avg_humidity": 45},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["avg_air_temp"], 18.5)
        self.assertEqual(data["avg_humidity"], 45)

    def test_patch_avg_air_temp_manual_on_run_without_stryd_data(self):
        activity = _make_activity(self.athlete, sport="run")
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"avg_air_temp": 15.0}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["avg_air_temp"], 15.0)

    def test_patch_avg_air_temp_ignored_for_run_with_computed_stryd_data(self):
        activity = _make_activity(self.athlete, sport="run", avg_air_temp=21.5, avg_humidity=57)
        Record.objects.create(activity=activity, t=0, ts=activity.start_date, air_temp=21.5, humidity=57)

        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}",
            {"avg_air_temp": 99.0, "avg_humidity": 1},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["avg_air_temp"], 21.5)
        self.assertEqual(data["avg_humidity"], 57)
        activity.refresh_from_db()
        self.assertEqual(activity.avg_air_temp, 21.5)
        self.assertEqual(activity.avg_humidity, 57)

    def test_patch_aerobic_and_anaerobic_training_effect_manual(self):
        activity = _make_activity(self.athlete)
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}",
            {"aerobic_training_effect": 3.3, "anaerobic_training_effect": 0.0},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["aerobic_training_effect"], 3.3)
        self.assertEqual(data["anaerobic_training_effect"], 0.0)
        self.assertEqual(data["training_effect_label"], "Improving")

    def test_patch_aerobic_training_effect_overwrites_an_existing_value(self):
        # Unlike avg_air_temp/avg_humidity, there's no "real device data" guard - a FIT-embedded
        # 0.0 from a Zwift-originated file is itself untrustworthy (the exact scenario this
        # feature exists for), so a manual edit must always be able to replace it.
        activity = _make_activity(self.athlete, aerobic_training_effect=0.0, anaerobic_training_effect=0.0)
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"aerobic_training_effect": 3.3}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["aerobic_training_effect"], 3.3)
        activity.refresh_from_db()
        self.assertEqual(activity.aerobic_training_effect, 3.3)

    def test_patch_training_effect_out_of_range_rejected(self):
        activity = _make_activity(self.athlete)
        response = _bearer_client(self.athlete).patch(
            f"/v1/activities/{activity.id}", {"aerobic_training_effect": 5.5}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_viewer_cannot_patch(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.outsider,
            role=UserRelationship.ROLE_VIEWER,
            status=UserRelationship.STATUS_ACTIVE,
        )
        activity = _make_activity(self.athlete)
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.patch(f"/v1/activities/{activity.id}", {"name": "Nope"}, format="json")
        self.assertEqual(response.status_code, 403)

    def test_coach_can_patch(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.outsider,
            role=UserRelationship.ROLE_COACH,
            status=UserRelationship.STATUS_ACTIVE,
        )
        activity = _make_activity(self.athlete)
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:write"])
        response = client.patch(f"/v1/activities/{activity.id}", {"name": "Coached edit"}, format="json")
        self.assertEqual(response.status_code, 200)

    def test_delete_activity_cascades_laps_and_tags(self):
        activity = _make_activity(self.athlete)
        Lap.objects.create(activity=activity, index=1, duration=300, distance_km=1.0)
        tag = Tag.objects.create(athlete=self.athlete, name="Race")
        ActivityTag.objects.create(activity=activity, tag=tag)

        response = _bearer_client(self.athlete).delete(f"/v1/activities/{activity.id}")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Activity.objects.filter(pk=activity.id).exists())
        self.assertFalse(Lap.objects.filter(activity_id=activity.id).exists())
        self.assertFalse(ActivityTag.objects.filter(activity_id=activity.id).exists())
        # The tag itself (athlete-owned, possibly used elsewhere) survives.
        self.assertTrue(Tag.objects.filter(pk=tag.id).exists())

    def test_outsider_cannot_delete(self):
        activity = _make_activity(self.athlete)
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.delete(f"/v1/activities/{activity.id}")
        self.assertEqual(response.status_code, 403)


class ActivityThresholdHistoryFieldTests(TestCase):
    """threshold_history's two distinct signals - own effort vs. revealed by this activity's
    own ingest pass - see ActivitySerializer.get_threshold_history."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="threshold-field@example.cc", password="x", name="Athlete")

    def test_own_effort_entry_is_flagged_with_its_own_activity_id(self):
        activity = _make_activity(self.athlete, start_date=datetime(2026, 1, 1, 7, 0, tzinfo=UTC))
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=250,
            source_activity=activity,
            effective_from=date(2026, 1, 1),
            current_from=date(2026, 1, 1),
        )

        response = _bearer_client(self.athlete).get(f"/v1/activities/{activity.id}")

        entries = response.json()["threshold_history"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["field"], "ftp")
        self.assertEqual(entries[0]["value"], 250)
        self.assertTrue(entries[0]["is_current"])
        self.assertEqual(entries[0]["source_activity_id"], activity.id)

    def test_an_activity_that_reveals_a_different_dormant_effort_is_flagged_with_that_efforts_activity_id(self):
        # The exact real-world scenario current_from exists for: `better` stays current until it
        # ages out, and `trigger`'s own ingest is what notices `worse` has become current - even
        # though `worse` isn't `trigger`'s own effort at all.
        better = _make_activity(self.athlete, name="Lee Valley", start_date=datetime(2023, 8, 26, 8, 45, tzinfo=UTC))
        worse = _make_activity(self.athlete, name="Big Half", start_date=datetime(2023, 9, 3, 7, 45, tzinfo=UTC))
        trigger = _make_activity(
            self.athlete, name="Run on 2023-12-22", start_date=datetime(2023, 12, 22, 7, 0, tzinfo=UTC)
        )
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="threshold_pace",
            value_pace="4:20",
            source_activity=better,
            effective_from=date(2023, 8, 26),
            current_from=date(2023, 8, 26),
        )
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="threshold_pace",
            value_pace="4:26",
            source_activity=worse,
            effective_from=date(2023, 9, 3),
            current_from=date(2023, 12, 22),
        )

        response = _bearer_client(self.athlete).get(f"/v1/activities/{trigger.id}")

        entries = response.json()["threshold_history"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["field"], "threshold_pace")
        self.assertEqual(entries[0]["value"], "4:26")
        self.assertEqual(entries[0]["source_activity_id"], worse.id)  # not trigger.id

        # The revealed activity's own page shows the same row as its own effort, not a reveal.
        worse_response = _bearer_client(self.athlete).get(f"/v1/activities/{worse.id}")
        worse_entries = worse_response.json()["threshold_history"]
        self.assertEqual(len(worse_entries), 1)
        self.assertEqual(worse_entries[0]["source_activity_id"], worse.id)

        # `better`'s own page is unaffected - it was superseded, not a reveal trigger.
        better_response = _bearer_client(self.athlete).get(f"/v1/activities/{better.id}")
        better_entries = better_response.json()["threshold_history"]
        self.assertEqual(len(better_entries), 1)
        self.assertEqual(better_entries[0]["source_activity_id"], better.id)
        self.assertFalse(better_entries[0]["is_current"])

    def test_a_decayed_row_becoming_current_is_not_flagged_as_revealed(self):
        # Issue #483: a decayed row (#480's decay core, not implemented yet) has no source
        # activity, same shape as a manual edit - but unlike a manual edit, it shouldn't be
        # attributed to whichever activity happens to be ingested on the day it took effect.
        trigger = _make_activity(self.athlete, start_date=datetime(2026, 6, 1, 7, 0, tzinfo=UTC))
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=240,
            source_activity=None,
            effective_from=date(2026, 5, 1),
            current_from=date(2026, 6, 1),
            kind="decayed",
        )

        response = _bearer_client(self.athlete).get(f"/v1/activities/{trigger.id}")

        self.assertEqual(response.json()["threshold_history"], [])

    def test_a_correction_only_row_is_not_flagged_as_revealed(self):
        # Issue #493: a correction-only row's current_from matching this activity's date is a
        # backdating coincidence (both dates are the backdated effective_from) - it wasn't
        # actually revealed by this activity's own ingest/recompute pass, same reasoning as the
        # decayed-row exclusion above.
        trigger = _make_activity(self.athlete, start_date=datetime(2026, 6, 1, 7, 0, tzinfo=UTC))
        ThresholdHistory.objects.create(
            athlete=self.athlete,
            field="ftp",
            value_numeric=240,
            source_activity=None,
            effective_from=date(2026, 6, 1),
            current_from=date(2026, 6, 1),
            kind="manual",
            is_correction_only=True,
        )

        response = _bearer_client(self.athlete).get(f"/v1/activities/{trigger.id}")

        self.assertEqual(response.json()["threshold_history"], [])


class ProfileOnlyRebuildTests(TestCase):
    def test_rebuild_preserves_profile_only_thresholds(self):
        from activities.views import mark_duplicate, unmark_duplicate
        from uploads.processing import recompute_after_duplicate_change

        for decay in (False, True):
            for full in (False, True):
                with self.subTest(decay=decay, full=full):
                    athlete = User.objects.create_user(
                        email=f"profile-772-{decay}-{full}@example.cc",
                        name="Athlete",
                        password="x",
                        threshold_decay_enabled=decay,
                        ftp=250,
                        critical_run_power=300,
                        threshold_pace="4:30",
                    )
                    start = datetime.now(UTC) - timedelta(days=1)
                    primary = _make_activity(athlete, sport="bike", start_date=start)
                    duplicate = _make_activity(athlete, sport="bike", start_date=start)
                    if full:
                        recompute_after_duplicate_change(athlete)
                    else:
                        mark_duplicate(duplicate.id, primary.id)
                        self.assert_profile(athlete)
                        unmark_duplicate(duplicate.id)
                    self.assert_profile(athlete)

    def test_rebuild_removing_last_measurement_clears_only_that_field(self):
        from activities.views import mark_duplicate
        from uploads.processing import recompute_after_duplicate_change

        for decay in (False, True):
            for full in (False, True):
                with self.subTest(decay=decay, full=full):
                    athlete = User.objects.create_user(
                        email=f"removed-772-{decay}-{full}@example.cc",
                        name="Athlete",
                        password="x",
                        threshold_decay_enabled=decay,
                        ftp=250,
                        critical_run_power=300,
                    )
                    start = datetime.now(UTC) - timedelta(days=1)
                    primary = _make_activity(athlete, sport="bike", start_date=start)
                    duplicate = _make_activity(athlete, sport="bike", start_date=start)
                    ThresholdHistory.objects.create(
                        athlete=athlete,
                        field="ftp",
                        kind="measured",
                        value_numeric=250,
                        source_activity=duplicate,
                        current_from=start.date(),
                        effective_from=start.date(),
                    )
                    if full:
                        duplicate.primary_activity = primary
                        duplicate.save(update_fields=["primary_activity"])
                        recompute_after_duplicate_change(athlete)
                    else:
                        mark_duplicate(duplicate.id, primary.id)
                    athlete.refresh_from_db()
                    self.assertIsNone(athlete.ftp)
                    self.assertEqual(athlete.critical_run_power, 300)

    def assert_profile(self, athlete):
        athlete.refresh_from_db()
        self.assertEqual((athlete.ftp, athlete.critical_run_power, athlete.threshold_pace), (250, 300, "4:30"))
        self.assertFalse(ThresholdHistory.objects.filter(athlete=athlete).exists())


class DeletePowerSourceTests(TestCase):
    def test_deleting_only_measurement_restores_manual_profile_with_decay(self):
        from athletes.models import ThresholdRebuildJob
        from athletes.threshold_rebuild import run_job

        athlete = User.objects.create_user(
            email="profile-769@example.cc", name="Athlete", password="x", threshold_decay_enabled=True, ftp=285
        )
        start = datetime.now(UTC) - timedelta(days=1)
        source = _make_activity(athlete, sport="bike", start_date=start)
        for days, watts in [(1, 230), (0, 285)]:
            day = start.date() - timedelta(days=days)
            ThresholdHistory.objects.create(
                athlete=athlete,
                field="ftp",
                kind="manual" if days else "measured",
                value_numeric=watts,
                effective_from=day,
                current_from=day,
                source_activity=None if days else source,
            )
        source.delete()
        job = ThresholdRebuildJob.objects.get(athlete=athlete)
        run_job(job.id)
        job.refresh_from_db()
        self.assertEqual(job.status, "ready")
        self.assertEqual(ThresholdHistory.objects.get(athlete=athlete, field="ftp").value_numeric, 230)
        athlete.refresh_from_db()
        self.assertEqual(athlete.ftp, 230)

    def test_pace_deletion_preserves_profile_only_power(self):
        for decay in (False, True):
            with self.subTest(decay=decay):
                self.check_pace_deletion(decay)

    def check_pace_deletion(self, decay):
        from athletes.models import ThresholdRebuildJob
        from athletes.threshold_rebuild import run_job

        athlete = User.objects.create_user(
            email=f"pace-769-{decay}@example.cc",
            name="Athlete",
            password="x",
            critical_run_power=250,
            threshold_decay_enabled=decay,
        )
        source = _make_activity(athlete, sport="run")
        day = source.start_date.date()
        ThresholdHistory.objects.create(
            athlete=athlete,
            field="threshold_pace",
            kind="measured",
            value_pace="4:30",
            effective_from=day,
            current_from=day,
            source_activity=source,
        )
        source.delete()
        job = ThresholdRebuildJob.objects.get(athlete=athlete)
        self.assertEqual(job.fields, ["threshold_pace"])
        run_job(job.id)
        job.refresh_from_db()
        self.assertEqual(job.status, "ready")
        athlete.refresh_from_db()
        self.assertEqual(athlete.critical_run_power, 250)

    def test_delete_rebuilds_later_ratings_even_when_first_measurement_is_unchanged(self):
        from athletes.models import ThresholdRebuildJob
        from athletes.threshold_rebuild import run_job
        from uploads.processing import recompute_tss_for_athlete

        athlete = User.objects.create_user(email="later-769@example.cc", name="Athlete", password="x", ftp=285)
        start = datetime(2026, 1, 2, 7, tzinfo=UTC)
        first = _make_activity(athlete, sport="bike", start_date=start - timedelta(days=1))
        source = _make_activity(athlete, sport="bike", start_date=start)
        for activity, watts in [(first, 200), (source, 285)]:
            day = activity.start_date.date()
            ThresholdHistory.objects.create(
                athlete=athlete,
                field="ftp",
                kind="measured",
                value_numeric=watts,
                effective_from=day,
                current_from=day,
                source_activity=activity,
            )
        later = _make_activity(athlete, sport="bike", start_date=start + timedelta(days=1), moving_time=3600)
        Record.objects.bulk_create(
            [Record(activity=later, t=t, ts=later.start_date + timedelta(seconds=t), power=200) for t in range(60)]
        )
        recompute_tss_for_athlete(athlete)
        later.refresh_from_db()
        self.assertEqual((later.tss, later.intensity), (49, 0.702))
        client = _bearer_client(athlete)
        self.assertEqual(client.delete(f"/v1/activities/{source.id}").status_code, 204)
        job = ThresholdRebuildJob.objects.get(athlete=athlete)
        self.assertEqual((job.activity_id, job.fields, job.from_date), (None, ["ftp"], start.date()))
        run_job(job.id)
        job.refresh_from_db()
        self.assertEqual(job.status, "ready")
        later.refresh_from_db()
        self.assertEqual((later.tss, later.intensity), (100, 1.0))
        self.assertEqual(client.delete(f"/v1/activities/{later.id}").status_code, 204)
        self.assertEqual(ThresholdRebuildJob.objects.filter(athlete=athlete).count(), 1)

    def test_deleting_first_measurement_uses_next_then_clears_rating(self):
        for sport, field in (("bike", "ftp"), ("run", "critical_run_power")):
            for decay in (False, True):
                with self.subTest(sport=sport, decay=decay):
                    self.check_deletion(sport, field, decay)

    def check_deletion(self, sport, field, decay):
        from athletes.models import ThresholdRebuildJob
        from athletes.threshold_rebuild import run_job
        from uploads.processing import recompute_tss_for_athlete

        athlete = User.objects.create_user(
            email=f"delete-{sport}-{decay}@example.cc",
            name="Athlete",
            password="x",
            threshold_decay_enabled=decay,
            **{field: 250},
        )
        start = datetime.now(UTC) - timedelta(days=5)
        early = _make_activity(athlete, sport=sport, start_date=start, moving_time=3600)
        Record.objects.bulk_create(
            [Record(activity=early, t=t, ts=start + timedelta(seconds=t), power=200) for t in range(60)]
        )
        later = _make_activity(athlete, sport=sport, start_date=start + timedelta(days=3), moving_time=3600)
        Record.objects.bulk_create(
            [Record(activity=later, t=t, ts=later.start_date + timedelta(seconds=t), power=200) for t in range(60)]
        )
        if sport == "run":
            ThresholdHistory.objects.create(
                athlete=athlete,
                field="threshold_pace",
                kind="manual",
                value_pace="4:30",
                effective_from=start.date(),
                current_from=start.date(),
            )
        parent = _make_activity(athlete, sport="multisport", start_date=start + timedelta(days=1))
        for days, watts in [(1, 300), (2, 250)]:
            when = start + timedelta(days=days)
            source = _make_activity(
                athlete, sport=sport, start_date=when, parent_activity=parent if days == 1 else None
            )
            ThresholdHistory.objects.create(
                athlete=athlete,
                field=field,
                value_numeric=watts,
                kind="measured",
                effective_from=when.date(),
                current_from=when.date(),
                source_activity=source,
            )
        # A rebuild must be able to rediscover the surviving 250 W measurement.
        Record.objects.bulk_create(
            [
                Record(
                    activity=source,
                    t=t,
                    ts=source.start_date + timedelta(seconds=t),
                    power=263 if sport == "bike" else 250,
                )
                for t in range(1200 if sport == "bike" else 3600)
            ]
        )
        recompute_tss_for_athlete(athlete)
        early.refresh_from_db()
        self.assertEqual((early.tss, early.intensity), (44, 0.667))
        client = _bearer_client(athlete)
        self.assertEqual(client.delete(f"/v1/activities/{parent.id}").status_code, 204)
        early.refresh_from_db()
        self.assertEqual((early.tss, early.intensity), (64, 0.8))
        jobs = ThresholdRebuildJob.objects.filter(athlete=athlete)
        job = jobs.get()
        self.assertEqual(job.fields, [field] if sport == "bike" else ["critical_run_power", "threshold_pace"])
        run_job(job.id)
        later.refresh_from_db()
        self.assertEqual((later.tss, later.intensity), (64, 0.8))
        if decay:
            source.delete()
        else:
            self.assertEqual(client.delete(f"/v1/activities/{source.id}").status_code, 204)
        early.refresh_from_db()
        self.assertEqual((early.tss, early.intensity), (0, None))
        run_job(jobs.get(status="queued").id)
        later.refresh_from_db()
        self.assertEqual((later.tss, later.intensity), (0, None))
        self.assertEqual(jobs.filter(status="ready").count(), 2)
        athlete.refresh_from_db()
        self.assertIsNone(getattr(athlete, field))
