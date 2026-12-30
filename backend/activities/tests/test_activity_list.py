from datetime import UTC, date, datetime

from django.test import TestCase

from accounts.models import User, UserRelationship
from athletes.models import ThresholdHistory
from gear.models import Bike, Shoe, ShoeModel, ShoeModelVersion
from uploads.models import Upload

from ..models import Activity, ActivityTag, Record, Tag
from .helpers import _bearer_client, _delegated_client, _make_activity


class ActivityListViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        self.other_athlete = User.objects.create_user(email="other@example.cc", password="x", name="Other")
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")

    def test_list_scoped_to_effective_athlete(self):
        _make_activity(self.athlete, name="Mine")
        _make_activity(self.other_athlete, name="Not mine")

        response = _bearer_client(self.athlete).get("/v1/activities")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["object"], "list")
        self.assertIn("has_more", body)
        self.assertIn("next_cursor", body)
        names = [a["name"] for a in body["data"]]
        self.assertEqual(names, ["Mine"])

    def test_activity_shape_includes_tags_as_names(self):
        activity = _make_activity(self.athlete)
        tag = Tag.objects.create(athlete=self.athlete, name="Race")
        ActivityTag.objects.create(activity=activity, tag=tag)

        response = _bearer_client(self.athlete).get("/v1/activities")
        self.assertEqual(response.json()["data"][0]["tags"], ["Race"])

    def test_filter_by_sport_query_param(self):
        _make_activity(self.athlete, sport="run", name="Run")
        _make_activity(self.athlete, sport="bike", name="Ride")

        response = _bearer_client(self.athlete).get("/v1/activities?sport=bike")
        names = [a["name"] for a in response.json()["data"]]
        self.assertEqual(names, ["Ride"])

    def test_unknown_sport_query_param_400(self):
        response = _bearer_client(self.athlete).get("/v1/activities?sport=skiing")
        self.assertEqual(response.status_code, 400)

    def test_filter_by_environment_query_param(self):
        _make_activity(self.athlete, environment="indoor", name="Treadmill")
        _make_activity(self.athlete, environment="outdoor", name="Trail")

        response = _bearer_client(self.athlete).get("/v1/activities?environment=indoor")
        names = [a["name"] for a in response.json()["data"]]
        self.assertEqual(names, ["Treadmill"])

    def test_filter_by_bike_id_query_param(self):
        bike = Bike.objects.create(athlete=self.athlete, name="Tarmac SL7")
        other_bike = Bike.objects.create(athlete=self.athlete, name="Stumpjumper")
        _make_activity(self.athlete, sport="bike", name="On the Tarmac", bike=bike)
        _make_activity(self.athlete, sport="bike", name="On the Stumpjumper", bike=other_bike)

        response = _bearer_client(self.athlete).get(f"/v1/activities?bike_id={bike.id}")
        names = [a["name"] for a in response.json()["data"]]
        self.assertEqual(names, ["On the Tarmac"])

    def test_filter_by_shoe_id_query_param(self):
        shoe_model = ShoeModel.objects.create(manufacturer="Nike", model="Vaporfly")
        version = ShoeModelVersion.objects.create(shoe_model=shoe_model, version="3")
        shoe = Shoe.objects.create(athlete=self.athlete, shoe_model_version=version, name="Flyers")
        _make_activity(self.athlete, sport="run", name="In the Flyers", shoe=shoe)
        _make_activity(self.athlete, sport="run", name="Barefoot")

        response = _bearer_client(self.athlete).get(f"/v1/activities?shoe_id={shoe.id}")
        names = [a["name"] for a in response.json()["data"]]
        self.assertEqual(names, ["In the Flyers"])

    def test_filter_by_tag_query_param_matches_multi_word_tag_name(self):
        matching = _make_activity(self.athlete, name="Sauna Ride")
        other = _make_activity(self.athlete, name="Cold Run")
        tag = Tag.objects.create(athlete=self.athlete, name="Heat Training")
        ActivityTag.objects.create(activity=matching, tag=tag)

        response = _bearer_client(self.athlete).get("/v1/activities?tag=Heat+Training")

        names = [a["name"] for a in response.json()["data"]]
        self.assertEqual(names, ["Sauna Ride"])
        self.assertNotIn(other.name, names)

    def test_cql_numeric_filter(self):
        _make_activity(self.athlete, name="Easy", avg_hr=120)
        _make_activity(self.athlete, name="Hard", avg_hr=160)

        response = _bearer_client(self.athlete).get("/v1/activities?q=" + "hr>140bpm".replace(">", "%3E"))
        names = [a["name"] for a in response.json()["data"]]
        self.assertEqual(names, ["Hard"])

    def test_cql_filter_by_max_heat_strain(self):
        _make_activity(self.athlete, name="Mild", max_heat_strain=1.5)
        _make_activity(self.athlete, name="Severe", max_heat_strain=4.2)
        _make_activity(self.athlete, name="No CORE sensor", max_heat_strain=None)

        response = _bearer_client(self.athlete).get("/v1/activities?q=" + "max_heat_strain>3".replace(">", "%3E"))
        names = [a["name"] for a in response.json()["data"]]
        self.assertEqual(names, ["Severe"])

    def test_cql_filter_by_fluids_ml(self):
        _make_activity(self.athlete, name="Sipped", fluids_ml=200)
        _make_activity(self.athlete, name="Chugged", fluids_ml=900)
        _make_activity(self.athlete, name="No weigh-in", fluids_ml=None)

        response = _bearer_client(self.athlete).get("/v1/activities?q=" + "fluids_ml>500".replace(">", "%3E"))
        names = [a["name"] for a in response.json()["data"]]
        self.assertEqual(names, ["Chugged"])

    def test_cql_tag_filter(self):
        tagged = _make_activity(self.athlete, name="Tagged")
        _make_activity(self.athlete, name="Untagged")
        tag = Tag.objects.create(athlete=self.athlete, name="Race")
        ActivityTag.objects.create(activity=tagged, tag=tag)

        response = _bearer_client(self.athlete).get("/v1/activities?q=tag%20Race")
        names = [a["name"] for a in response.json()["data"]]
        self.assertEqual(names, ["Tagged"])

    def test_cql_and_or_combination(self):
        _make_activity(self.athlete, name="RunHigh", sport="run", avg_hr=160)
        _make_activity(self.athlete, name="RunLow", sport="run", avg_hr=120)
        _make_activity(self.athlete, name="BikeHigh", sport="bike", avg_hr=160)

        q = "run and hr>140bpm".replace(">", "%3E").replace(" ", "%20")
        response = _bearer_client(self.athlete).get(f"/v1/activities?q={q}")
        names = [a["name"] for a in response.json()["data"]]
        self.assertEqual(names, ["RunHigh"])

    def test_malformed_cql_returns_400(self):
        response = _bearer_client(self.athlete).get("/v1/activities?q=" + ">".replace(">", "%3E"))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["type"], "invalid_request_error")

    def test_cql_order_by_overrides_sort_param(self):
        _make_activity(self.athlete, name="Low", tss=10)
        _make_activity(self.athlete, name="High", tss=90)

        response = _bearer_client(self.athlete).get("/v1/activities?q=order%20by%20tss%20desc&sort=tss")
        names = [a["name"] for a in response.json()["data"]]
        self.assertEqual(names, ["High", "Low"])

    def test_sort_param_ascending_and_descending(self):
        _make_activity(self.athlete, name="Low", tss=10)
        _make_activity(self.athlete, name="High", tss=90)

        desc = _bearer_client(self.athlete).get("/v1/activities?sort=-tss")
        self.assertEqual([a["name"] for a in desc.json()["data"]], ["High", "Low"])

        asc = _bearer_client(self.athlete).get("/v1/activities?sort=tss")
        self.assertEqual([a["name"] for a in asc.json()["data"]], ["Low", "High"])

    def test_unknown_sort_field_400(self):
        response = _bearer_client(self.athlete).get("/v1/activities?sort=bogus")
        self.assertEqual(response.status_code, 400)

    def test_sort_by_hr_puts_activities_without_hr_data_last_in_both_directions(self):
        _make_activity(self.athlete, name="No HR", avg_hr=None)
        _make_activity(self.athlete, name="Low HR", avg_hr=110)
        _make_activity(self.athlete, name="High HR", avg_hr=170)

        desc = _bearer_client(self.athlete).get("/v1/activities?sort=-hr")
        self.assertEqual([a["name"] for a in desc.json()["data"]], ["High HR", "Low HR", "No HR"])

        asc = _bearer_client(self.athlete).get("/v1/activities?sort=hr")
        self.assertEqual([a["name"] for a in asc.json()["data"]], ["Low HR", "High HR", "No HR"])

    # avg_air_temp is the one nullable sort field stored as a real (float), not a whole
    # number - exercises the same Coalesce path avg_hr/max_hr/avg_power above use, but is
    # worth its own test since the Java backend needed dedicated type-aware handling for
    # exactly this field (JPA's typed Criteria coalesce doesn't infer across Integer/Double
    # the way Django's does).
    def test_sort_by_temperature_puts_activities_without_stryd_data_last_in_both_directions(self):
        _make_activity(self.athlete, name="No Temp", avg_air_temp=None)
        _make_activity(self.athlete, name="Cool", avg_air_temp=8.5)
        _make_activity(self.athlete, name="Hot", avg_air_temp=31.2)

        desc = _bearer_client(self.athlete).get("/v1/activities?sort=-temperature")
        self.assertEqual([a["name"] for a in desc.json()["data"]], ["Hot", "Cool", "No Temp"])

        asc = _bearer_client(self.athlete).get("/v1/activities?sort=temperature")
        self.assertEqual([a["name"] for a in asc.json()["data"]], ["Cool", "Hot", "No Temp"])

    def test_sort_by_humidity_puts_activities_without_stryd_data_last_in_both_directions(self):
        _make_activity(self.athlete, name="No Humidity", avg_humidity=None)
        _make_activity(self.athlete, name="Dry", avg_humidity=35)
        _make_activity(self.athlete, name="Humid", avg_humidity=88)

        desc = _bearer_client(self.athlete).get("/v1/activities?sort=-humidity")
        self.assertEqual([a["name"] for a in desc.json()["data"]], ["Humid", "Dry", "No Humidity"])

        asc = _bearer_client(self.athlete).get("/v1/activities?sort=humidity")
        self.assertEqual([a["name"] for a in asc.json()["data"]], ["Dry", "Humid", "No Humidity"])

    def test_sort_by_avg_heat_strain_puts_activities_without_core_sensor_data_last_in_both_directions(self):
        _make_activity(self.athlete, name="No CORE sensor", avg_heat_strain=None)
        _make_activity(self.athlete, name="Low strain", avg_heat_strain=1.2)
        _make_activity(self.athlete, name="High strain", avg_heat_strain=3.8)

        desc = _bearer_client(self.athlete).get("/v1/activities?sort=-avg_heat_strain")
        self.assertEqual([a["name"] for a in desc.json()["data"]], ["High strain", "Low strain", "No CORE sensor"])

        asc = _bearer_client(self.athlete).get("/v1/activities?sort=avg_heat_strain")
        self.assertEqual([a["name"] for a in asc.json()["data"]], ["Low strain", "High strain", "No CORE sensor"])

    def test_sort_by_start_weight_kg_puts_activities_without_a_weigh_in_last_in_both_directions(self):
        _make_activity(self.athlete, name="No weigh-in", start_weight_kg=None)
        _make_activity(self.athlete, name="Light", start_weight_kg=68.0)
        _make_activity(self.athlete, name="Heavy", start_weight_kg=75.5)

        desc = _bearer_client(self.athlete).get("/v1/activities?sort=-start_weight_kg")
        self.assertEqual([a["name"] for a in desc.json()["data"]], ["Heavy", "Light", "No weigh-in"])

        asc = _bearer_client(self.athlete).get("/v1/activities?sort=start_weight_kg")
        self.assertEqual([a["name"] for a in asc.json()["data"]], ["Light", "Heavy", "No weigh-in"])

    def test_sort_by_date_ascending_and_descending(self):
        _make_activity(self.athlete, name="Earlier", start_date=datetime(2026, 1, 1, 7, 0, tzinfo=UTC))
        _make_activity(self.athlete, name="Later", start_date=datetime(2026, 3, 1, 7, 0, tzinfo=UTC))

        desc = _bearer_client(self.athlete).get("/v1/activities?sort=-date")
        self.assertEqual([a["name"] for a in desc.json()["data"]], ["Later", "Earlier"])

        asc = _bearer_client(self.athlete).get("/v1/activities?sort=date")
        self.assertEqual([a["name"] for a in asc.json()["data"]], ["Earlier", "Later"])

    def test_outsider_without_relationship_forbidden(self):
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        self.assertEqual(client.get("/v1/activities").status_code, 403)

    def test_viewer_can_list(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.outsider,
            role=UserRelationship.ROLE_VIEWER,
            status=UserRelationship.STATUS_ACTIVE,
        )
        _make_activity(self.athlete)
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        self.assertEqual(client.get("/v1/activities").status_code, 200)


class DeleteAllActivitiesTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        self.other_athlete = User.objects.create_user(email="other@example.cc", password="x", name="Other")
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")

    def _check_thresholds_after_delete_all(self, decay):
        athlete = self.athlete
        athlete.threshold_decay_enabled = decay
        athlete.ftp = 275 if decay else 285
        athlete.critical_run_power = 310
        athlete.threshold_pace = "4:30"
        athlete.save()
        ride = _make_activity(athlete, sport="bike")
        run = _make_activity(athlete, sport="run")
        day = date(2026, 1, 1)

        def entry(field, kind, when, **values):
            ThresholdHistory.objects.create(
                athlete=athlete, field=field, kind=kind, effective_from=when, current_from=when, **values
            )

        entry("ftp", "measured", day, source_activity=ride, value_numeric=285)
        if decay:
            entry("ftp", "decayed", date(2026, 6, 1), value_numeric=275)
        entry("threshold_pace", "manual", date(2025, 12, 1), value_pace="4:50")
        entry("threshold_pace", "measured", day, source_activity=run, value_pace="4:30")

        response = _bearer_client(athlete).delete("/v1/activities")
        self.assertEqual(response.status_code, 204)
        athlete.refresh_from_db()
        self.assertIsNone(athlete.ftp)
        self.assertEqual(athlete.threshold_pace, "4:50")
        self.assertEqual(athlete.critical_run_power, 310)
        self.assertEqual(
            list(ThresholdHistory.objects.filter(athlete=athlete).values_list("kind", flat=True)), ["manual"]
        )

    def test_delete_all_syncs_only_activity_backed_thresholds(self):
        self._check_thresholds_after_delete_all(False)

    def test_delete_all_syncs_only_activity_backed_thresholds_with_decay(self):
        self._check_thresholds_after_delete_all(True)

    def test_delete_all_removes_only_own_activities(self):
        parent = _make_activity(self.athlete, sport="multisport", name="Brick")
        _make_activity(self.athlete, sport="run", name="Leg", parent_activity=parent)
        mine = _make_activity(self.athlete, name="Solo ride", sport="bike")
        Record.objects.create(activity=mine, t=0, ts=mine.start_date)
        theirs = _make_activity(self.other_athlete, name="Not mine")
        Record.objects.create(activity=theirs, t=0, ts=theirs.start_date)

        response = _bearer_client(self.athlete).delete("/v1/activities")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Activity.objects.filter(athlete=self.athlete).exists())
        self.assertFalse(Record.objects.filter(activity__athlete=self.athlete).exists())
        self.assertEqual(Activity.objects.filter(athlete=self.other_athlete).count(), 1)
        self.assertEqual(Record.objects.filter(activity__athlete=self.other_athlete).count(), 1)

    def test_delete_all_unlinks_uploads_so_reimport_is_not_a_duplicate(self):
        activity = _make_activity(self.athlete)
        upload = Upload.objects.create(
            athlete=self.athlete, filename="run.fit", file_hash="a" * 64, status="ready", activity=activity
        )

        response = _bearer_client(self.athlete).delete("/v1/activities")
        self.assertEqual(response.status_code, 204)
        upload.refresh_from_db()
        self.assertIsNone(upload.activity)

    def test_outsider_without_write_cannot_delete_all(self):
        _make_activity(self.athlete)
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.delete("/v1/activities")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Activity.objects.filter(athlete=self.athlete).count(), 1)

    def test_delete_all_subtracts_aggregated_gear_mileage_but_not_other_athletes(self):
        bike = Bike.objects.create(athlete=self.athlete, name="Tarmac SL7", distance_km=200)
        _make_activity(self.athlete, sport="bike", distance_km=40.3, bike=bike)
        _make_activity(self.athlete, sport="bike", distance_km=19.6, bike=bike)
        theirs_bike = Bike.objects.create(athlete=self.other_athlete, name="Not mine", distance_km=50)
        _make_activity(self.other_athlete, sport="bike", distance_km=50.0, bike=theirs_bike)

        response = _bearer_client(self.athlete).delete("/v1/activities")
        self.assertEqual(response.status_code, 204)
        bike.refresh_from_db()
        theirs_bike.refresh_from_db()
        # 200 - (round(40.3) + round(19.6)) = 200 - (40 + 20) = 140
        self.assertEqual(bike.distance_km, 140)
        self.assertEqual(theirs_bike.distance_km, 50)
