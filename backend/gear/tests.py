from datetime import UTC, datetime

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User, UserRelationship
from activities.models import Activity
from authn.jwt_utils import mint_jwt
from authn.oauth_utils import issue_token_pair

from .models import Bike, Component, ComponentInstallation, Shoe, ShoeModel, ShoeModelVersion, ShoePhoto

# config.urls is wired up by a concurrent process; until that lands, point the
# test client straight at this app's own urlconf so these tests are self-contained.
gear_urlconf = override_settings(ROOT_URLCONF="gear.urls")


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


@gear_urlconf
class BikeViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        self.other_athlete = User.objects.create_user(email="other@example.cc", password="x", name="Other")
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")

    def test_create_bike(self):
        response = _bearer_client(self.athlete).post(
            "/v1/gear/bikes",
            {"name": "Tarmac SL7", "kind": "road", "groupset": "Dura-Ace", "distance_km": 1200},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["name"], "Tarmac SL7")
        self.assertEqual(data["athlete_id"], self.athlete.id)
        self.assertEqual(data["distance_km"], 1200)
        self.assertEqual(data["hours"], 0)
        self.assertEqual(data["rides"], 0)

    def test_create_bike_defaults_distance_to_zero(self):
        response = _bearer_client(self.athlete).post("/v1/gear/bikes", {"name": "Stumpjumper"}, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["distance_km"], 0)

    def test_create_response_includes_components_count(self):
        response = _bearer_client(self.athlete).post("/v1/gear/bikes", {"name": "Stumpjumper"}, format="json")
        self.assertEqual(response.json()["components"], 0)

    def test_list_includes_components_count(self):
        # #690: the count is OPEN installations on the bike (fitted parts), not rows on
        # the removed Component.bike link.
        bike = Bike.objects.create(athlete=self.athlete, name="Tarmac")
        chain = Component.objects.create(athlete=self.athlete, name="Chain", type="chain", limit_km=4000)
        cassette = Component.objects.create(athlete=self.athlete, name="Cassette", type="cassette", limit_km=6000)
        retired = Component.objects.create(athlete=self.athlete, name="Old chain", type="chain")
        ComponentInstallation.objects.create(component=chain, bike=bike, installed_on="2026-01-01")
        ComponentInstallation.objects.create(component=cassette, bike=bike, installed_on="2026-01-01")
        # A closed window (moved to another bike / retired) does not count.
        other_bike = Bike.objects.create(athlete=self.athlete, name="Gravel")
        ComponentInstallation.objects.create(
            component=retired, bike=bike, installed_on="2026-01-01", removed_on="2026-02-01"
        )
        ComponentInstallation.objects.create(component=retired, bike=other_bike, installed_on="2026-02-01")

        response = _bearer_client(self.athlete).get("/v1/gear/bikes")
        by_name = {b["name"]: b for b in response.json()["data"]}
        self.assertEqual(by_name["Tarmac"]["components"], 2)

    def test_list_scoped_to_effective_athlete(self):
        Bike.objects.create(athlete=self.athlete, name="Tarmac")
        Bike.objects.create(athlete=self.other_athlete, name="Roubaix")

        response = _bearer_client(self.athlete).get("/v1/gear/bikes")
        self.assertEqual(response.status_code, 200)
        names = [b["name"] for b in response.json()["data"]]
        self.assertEqual(names, ["Tarmac"])

    def test_get_detail_includes_nested_components(self):
        # #690 wire shape: the parts currently fitted here (open installation), each with
        # its full installation history; the old flat bike_id field is gone.
        bike = Bike.objects.create(athlete=self.athlete, name="Tarmac")
        other_bike = Bike.objects.create(athlete=self.athlete, name="Gravel")
        chain = Component.objects.create(athlete=self.athlete, name="Chain", type="chain", limit_km=4000, km=100)
        Component.objects.create(athlete=self.athlete, name="Spare tube", type="inner_tube")
        moved = Component.objects.create(athlete=self.athlete, name="Wheelset", type="wheelset")
        ComponentInstallation.objects.create(component=chain, bike=bike, installed_on="2026-01-01")
        ComponentInstallation.objects.create(
            component=moved, bike=bike, installed_on="2026-01-01", removed_on="2026-02-01"
        )
        ComponentInstallation.objects.create(component=moved, bike=other_bike, installed_on="2026-02-01")

        response = _bearer_client(self.athlete).get(f"/v1/gear/bikes/{bike.id}")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        names = sorted(c["name"] for c in data["components"])
        # Only parts with an OPEN window here: the wheelset moved to the gravel bike (its
        # open window is elsewhere), and the spare tube was never fitted anywhere.
        self.assertEqual(names, ["Chain"])
        chain_data = data["components"][0]
        self.assertEqual(chain_data["current_bike_id"], bike.id)
        self.assertEqual(
            chain_data["installations"],
            [{"bike_id": bike.id, "installed_on": "2026-01-01", "removed_on": None}],
        )

    def test_get_detail_not_found(self):
        response = _bearer_client(self.athlete).get("/v1/gear/bikes/bike_doesnotexist")
        self.assertEqual(response.status_code, 404)

    def test_patch_bike(self):
        bike = Bike.objects.create(athlete=self.athlete, name="Tarmac", distance_km=100)
        response = _bearer_client(self.athlete).patch(f"/v1/gear/bikes/{bike.id}", {"distance_km": 500}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["distance_km"], 500)
        bike.refresh_from_db()
        self.assertEqual(bike.distance_km, 500)

    def test_delete_bike_removes_installations_but_keeps_components(self):
        # #690: components are athlete-owned, not bike-owned - deleting the bike unfits
        # the parts (their installation windows cascade) instead of deleting them, same as
        # backend_java's deleteBike.
        bike = Bike.objects.create(athlete=self.athlete, name="Tarmac")
        component = Component.objects.create(athlete=self.athlete, name="Chain", type="chain", limit_km=4000)
        ComponentInstallation.objects.create(component=component, bike=bike, installed_on="2026-01-01")

        response = _bearer_client(self.athlete).delete(f"/v1/gear/bikes/{bike.id}")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Bike.objects.filter(pk=bike.id).exists())
        self.assertTrue(Component.objects.filter(pk=component.id).exists())
        self.assertEqual(ComponentInstallation.objects.filter(component=component).count(), 0)

    def test_outsider_without_relationship_forbidden_on_list_and_create(self):
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        self.assertEqual(client.get("/v1/gear/bikes").status_code, 403)
        response = client.post("/v1/gear/bikes", {"name": "New bike"}, format="json")
        self.assertEqual(response.status_code, 403)

    def test_viewer_cannot_write_bike(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.outsider,
            role=UserRelationship.ROLE_VIEWER,
            status=UserRelationship.STATUS_ACTIVE,
        )
        bike = Bike.objects.create(athlete=self.athlete, name="Tarmac")
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])

        response = client.patch(f"/v1/gear/bikes/{bike.id}", {"name": "Renamed"}, format="json")
        self.assertEqual(response.status_code, 403)

        create_response = client.post("/v1/gear/bikes", {"name": "New bike"}, format="json")
        self.assertEqual(create_response.status_code, 403)

    def test_viewer_can_read_bike(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.outsider,
            role=UserRelationship.ROLE_VIEWER,
            status=UserRelationship.STATUS_ACTIVE,
        )
        bike = Bike.objects.create(athlete=self.athlete, name="Tarmac")
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.get(f"/v1/gear/bikes/{bike.id}")
        self.assertEqual(response.status_code, 200)

    def test_coach_can_write_bike(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.outsider,
            role=UserRelationship.ROLE_COACH,
            status=UserRelationship.STATUS_ACTIVE,
        )
        bike = Bike.objects.create(athlete=self.athlete, name="Tarmac")
        client = _delegated_client(self.outsider, self.athlete, scopes=["gear:write"])

        response = client.patch(f"/v1/gear/bikes/{bike.id}", {"name": "Renamed"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["name"], "Renamed")

    def test_coach_can_create_bike_for_athlete(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.outsider,
            role=UserRelationship.ROLE_COACH,
            status=UserRelationship.STATUS_ACTIVE,
        )
        client = _delegated_client(self.outsider, self.athlete, scopes=["gear:write"])
        response = client.post("/v1/gear/bikes", {"name": "Coach added bike"}, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["athlete_id"], self.athlete.id)

    def test_outsider_without_relationship_forbidden_on_athletes_bike(self):
        bike = Bike.objects.create(athlete=self.athlete, name="Tarmac")
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.get(f"/v1/gear/bikes/{bike.id}")
        self.assertEqual(response.status_code, 403)


@gear_urlconf
class ComponentViewTests(TestCase):
    """Issue #690: components are athlete-owned parts with installation windows. These
    mirror the backend_java ComponentController/GearService behavior point for point."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")
        self.bike = Bike.objects.create(athlete=self.athlete, name="Tarmac")
        self.gravel = Bike.objects.create(athlete=self.athlete, name="Crocodile")

    def _component(self, **kwargs):
        defaults = {"athlete": self.athlete, "name": "Chain", "type": "chain"}
        defaults.update(kwargs)
        return Component.objects.create(**defaults)

    def _fit(self, component, bike, installed_on="2026-01-01", removed_on=None):
        return ComponentInstallation.objects.create(
            component=component, bike=bike, installed_on=installed_on, removed_on=removed_on
        )

    def _ride(self, bike, start_day, **kwargs):
        # Direct ORM insert, bike link included: these tests exercise the create-backfill
        # read path, which reads the bike's rides straight from the database. The live
        # link/mark/delete paths that drive the per-activity deltas are covered by
        # ComponentMileageTests below, which therefore needs the full config.urls.
        year, month, day = (int(p) for p in start_day.split("-"))
        defaults = {"sport": "bike", "name": "Ride", "distance_km": 10.0, "moving_time": 3600}
        defaults.update(kwargs)
        return Activity.objects.create(
            athlete=self.athlete,
            bike=bike,
            start_date=datetime(year, month, day, 8, 0, tzinfo=UTC),
            **defaults,
        )

    def test_create_component(self):
        response = _bearer_client(self.athlete).post(
            f"/v1/gear/bikes/{self.bike.id}/components",
            {"name": "Chain", "type": "chain", "limit_km": 4000, "km": 100, "model": "KMC X11SL"},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["name"], "Chain")
        self.assertEqual(data["type"], "chain")
        self.assertEqual(data["km"], 100)
        self.assertEqual(data["current_bike_id"], self.bike.id)
        self.assertEqual(
            data["installations"],
            [
                {
                    "bike_id": self.bike.id,
                    "installed_on": str(timezone.localdate()),
                    "removed_on": None,
                }
            ],
        )

    def test_create_component_defaults(self):
        response = _bearer_client(self.athlete).post(f"/v1/gear/bikes/{self.bike.id}/components", {}, format="json")
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["type"], "other")
        self.assertEqual(data["km"], 0)
        self.assertEqual(data["hours"], 0)
        self.assertEqual(data["rides"], 0)
        self.assertIsNone(data["limit_km"])
        self.assertIsNone(data["limit_hours"])
        self.assertIsNone(data["limit_days"])

    def test_create_unfitted_component(self):
        response = _bearer_client(self.athlete).post("/v1/gear/components", {"name": "Spare tube"}, format="json")
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertIsNone(data["current_bike_id"])
        self.assertEqual(data["installations"], [])

    def test_create_with_past_fitted_date_backfills_from_window(self):
        # Issue #690's create-with-past-fitted-date rule: the part's totals start out as the
        # rides on that bike since fitted_on - and ONLY those (a ride before the fitting
        # date and a ride on another bike are ignored).
        bike_b = self.bike
        other = self.gravel
        self._ride(bike_b, "2026-01-10", distance_km=40.4, moving_time=5400)  # round -> 40 km
        self._ride(bike_b, "2025-12-20", distance_km=10.0, moving_time=3600)
        self._ride(other, "2026-01-15", distance_km=25.0, moving_time=3600)

        response = _bearer_client(self.athlete).post(
            "/v1/gear/components",
            {"name": "Chain", "type": "chain", "bike_id": bike_b.id, "installed_on": "2026-01-01"},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["km"], 40)
        self.assertAlmostEqual(data["hours"], 1.5)
        self.assertEqual(data["rides"], 1)
        self.assertEqual(data["current_bike_id"], bike_b.id)

    def test_backfill_adds_on_top_of_manual_starting_km(self):
        self._ride(self.bike, "2026-01-10", distance_km=40.4, moving_time=5400)
        response = _bearer_client(self.athlete).post(
            "/v1/gear/components",
            {
                "name": "Used chain",
                "type": "chain",
                "bike_id": self.bike.id,
                "km": 100,
                "installed_on": "2026-01-01",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["km"], 140)

    def test_create_unknown_type_is_400(self):
        response = _bearer_client(self.athlete).post(
            "/v1/gear/components", {"name": "X", "type": "groupset"}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_one_per_type_conflict(self):
        chain = self._component(name="Chain 1")
        self._fit(chain, self.bike)
        client = _bearer_client(self.athlete)

        conflict = client.post(
            "/v1/gear/components", {"name": "Chain 2", "type": "chain", "bike_id": self.bike.id}, format="json"
        )
        self.assertEqual(conflict.status_code, 409)
        # A rolled-back conflict must not leave the second chain behind unfitted.
        self.assertFalse(Component.objects.filter(name="Chain 2").exists())

        # MULTI_ALLOWED types may be fitted twice...
        tube1 = client.post(
            "/v1/gear/components",
            {"name": "Tube 1", "type": "inner_tube", "bike_id": self.bike.id},
            format="json",
        )
        self.assertEqual(tube1.status_code, 201)
        tube2 = client.post(
            "/v1/gear/components",
            {"name": "Tube 2", "type": "inner_tube", "bike_id": self.bike.id},
            format="json",
        )
        self.assertEqual(tube2.status_code, 201)

        # ...but only over the same dates on the same bike: a chain fitted to another bike
        # never conflicts with one open on Tarmac...
        gravel_chain = client.post(
            "/v1/gear/components",
            {"name": "Gravel chain", "type": "chain", "bike_id": self.gravel.id, "installed_on": "2026-03-01"},
            format="json",
        )
        self.assertEqual(gravel_chain.status_code, 201)

        # ...and on the same bike, a replacement fitted AFTER the current window closed is
        # fine - the check is a window overlap, not a per-bike type quota.
        ComponentInstallation.objects.filter(component=chain, bike=self.bike).update(removed_on="2026-06-01")
        replacement = client.post(
            "/v1/gear/components",
            {"name": "Chain 3", "type": "chain", "bike_id": self.bike.id, "installed_on": "2026-08-01"},
            format="json",
        )
        self.assertEqual(replacement.status_code, 201)

    def test_body_bike_conflicts_with_path_bike(self):
        response = _bearer_client(self.athlete).post(
            f"/v1/gear/bikes/{self.bike.id}/components",
            {"name": "Chain", "type": "chain", "bike_id": self.gravel.id},
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_body_bike_of_another_athlete_is_400(self):
        stranger = User.objects.create_user(email="stranger@example.cc", password="x", name="Stranger")
        stranger_bike = Bike.objects.create(athlete=stranger, name="Stranger bike")
        response = _bearer_client(self.athlete).post(
            "/v1/gear/components", {"name": "Chain", "bike_id": stranger_bike.id}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_list_components_includes_fitted_unfitted_and_retired(self):
        fitted = self._component(name="Fitted chain")
        self._fit(fitted, self.bike)
        self._component(name="Spare tube", type="inner_tube")
        retired = self._component(name="Retired chain", retired_on="2026-01-15")
        self._fit(retired, self.gravel, removed_on="2026-01-15")

        response = _bearer_client(self.athlete).get("/v1/gear/components")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        # All three parts list, fitted or not. Order: Java's findByAthleteIdOrderByIdDesc
        # leans on auto-increment ids; Django ids here are random prefixed strings, so the
        # order_by("-id") (same pattern as the bikes list) is only a stable tie-break, not
        # "newest first" - assert membership instead.
        self.assertEqual(sorted(c["name"] for c in data), ["Fitted chain", "Retired chain", "Spare tube"])
        by_name = {c["name"]: c for c in data}
        self.assertEqual(by_name["Fitted chain"]["current_bike_id"], self.bike.id)
        self.assertIsNone(by_name["Spare tube"]["current_bike_id"])
        self.assertIsNone(by_name["Retired chain"]["current_bike_id"])

    def test_component_types_endpoint(self):
        response = _bearer_client(self.athlete).get("/v1/gear/component-types")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(len(data), 21)
        self.assertEqual(data[0], {"type": "chain", "limit_km": 4000, "limit_days": None})
        by_type = {entry["type"]: entry for entry in data}
        self.assertEqual(by_type["tubeless_sealant"], {"type": "tubeless_sealant", "limit_km": None, "limit_days": 120})
        self.assertEqual(by_type["bar_tape"], {"type": "bar_tape", "limit_km": 10000, "limit_days": 365})
        self.assertEqual(by_type["saddle"], {"type": "saddle", "limit_km": None, "limit_days": None})

    def test_patch_component(self):
        component = self._component(name="Chain", limit_km=4000, km=100)
        self._fit(component, self.bike)
        response = _bearer_client(self.athlete).patch(f"/v1/gear/components/{component.id}", {"km": 200}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["km"], 200)

    def test_patch_window_shift_still_checks_one_per_type(self):
        other_chain = self._component(name="Other chain")
        self._fit(other_chain, self.bike, installed_on="2026-01-01", removed_on="2026-06-01")
        my_chain = self._component(name="My chain")
        self._fit(my_chain, self.bike, installed_on="2026-07-01")

        response = _bearer_client(self.athlete).patch(
            f"/v1/gear/components/{my_chain.id}", {"installed_on": "2026-03-01"}, format="json"
        )
        self.assertEqual(response.status_code, 409)
        my_chain.refresh_from_db()
        open_window = my_chain.installations.filter(removed_on__isnull=True).first()
        self.assertEqual(str(open_window.installed_on), "2026-07-01")  # rolled back untouched

    def test_patch_installed_on_when_not_fitted_is_400(self):
        component = self._component(name="Drawer part")
        response = _bearer_client(self.athlete).patch(
            f"/v1/gear/components/{component.id}", {"installed_on": "2026-03-01"}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_patch_installed_on_after_retired_on_is_400(self):
        component = self._component(name="Backwards chain")
        self._fit(component, self.bike, installed_on="2026-01-01")
        response = _bearer_client(self.athlete).patch(
            f"/v1/gear/components/{component.id}",
            {"installed_on": "2026-05-01", "retired_on": "2026-04-01"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        component.refresh_from_db()
        self.assertIsNone(component.retired_on)

    def test_patch_type_is_ignored(self):
        # Java parity: ComponentUpdateRequest declares `type` but updateComponent never
        # reads it - parts get replaced by creating a new component, not retyped.
        component = self._component(name="Chain")
        response = _bearer_client(self.athlete).patch(
            f"/v1/gear/components/{component.id}", {"type": "wheelset"}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        component.refresh_from_db()
        self.assertEqual(component.type, "chain")

    def test_delete_component(self):
        component = self._component(name="Chain")
        self._fit(component, self.bike)
        response = _bearer_client(self.athlete).delete(f"/v1/gear/components/{component.id}")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Component.objects.filter(pk=component.id).exists())
        self.assertEqual(ComponentInstallation.objects.count(), 0)

    def test_service_with_reset_zeroes_km_and_creates_record(self):
        component = self._component(name="Chain", limit_km=4000, km=3800)
        response = _bearer_client(self.athlete).post(
            f"/v1/gear/components/{component.id}/service",
            {"action": "replaced", "reset": True, "note": "New chain"},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["action"], "replaced")
        self.assertTrue(data["reset"])
        self.assertEqual(data["component_id"], component.id)
        component.refresh_from_db()
        self.assertEqual(component.km, 0)
        self.assertEqual(component.service_records.count(), 1)

    def test_service_with_reset_omitted_defaults_to_true(self):
        component = self._component(name="Chain", km=3800)
        response = _bearer_client(self.athlete).post(
            f"/v1/gear/components/{component.id}/service", {"action": "replaced"}, format="json"
        )
        self.assertEqual(response.status_code, 201)
        component.refresh_from_db()
        self.assertEqual(component.km, 0)

    def test_service_without_reset_leaves_km_unchanged(self):
        component = self._component(name="Chain", km=3800)
        response = _bearer_client(self.athlete).post(
            f"/v1/gear/components/{component.id}/service",
            {"action": "inspected", "reset": False},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        component.refresh_from_db()
        self.assertEqual(component.km, 3800)
        self.assertEqual(component.service_records.count(), 1)

    def test_service_date_defaults_to_today(self):
        component = self._component(name="Chain")
        response = _bearer_client(self.athlete).post(
            f"/v1/gear/components/{component.id}/service", {"action": "cleaned", "reset": False}, format="json"
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["date"], str(timezone.localdate()))

    def test_outsider_cannot_create_component(self):
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.post(
            f"/v1/gear/bikes/{self.bike.id}/components", {"name": "Chain", "type": "chain"}, format="json"
        )
        self.assertEqual(response.status_code, 403)

    def test_outsider_cannot_patch_or_service_unfitted_component(self):
        # #690 permissions: component.athlete_id is checked directly - an unfitted part
        # (no bike to hop through) is still protected.
        component = self._component(name="Drawer part")
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        self.assertEqual(client.patch(f"/v1/gear/components/{component.id}", {"km": 1}, format="json").status_code, 403)
        self.assertEqual(
            client.post(
                f"/v1/gear/components/{component.id}/service", {"action": "cleaned"}, format="json"
            ).status_code,
            403,
        )


class ComponentMileageTests(TestCase):
    """#690: component km/hours/rides follow the same activity-change paths as the bike
    counters (#689): link/unlink/swap (PATCH), duplicate mark/unmark, delete and delete-all,
    plus the component PATCH window-shift re-sync. Driven through the API entry points like
    activities/tests/test_gear_hours.py - this needs the full config.urls (activity
    endpoints), so no gear_urlconf override here."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="component-mileage@example.cc", password="x", name="Athlete")
        self.client = _bearer_client(self.athlete)
        self.bike = Bike.objects.create(athlete=self.athlete, name="Tarmac")
        self.gravel = Bike.objects.create(athlete=self.athlete, name="Crocodile")

    def _component(self, bike=None, installed_on="2026-01-01", removed_on=None, **kwargs):
        defaults = {"name": "Chain", "type": "chain"}
        defaults.update(kwargs)
        component = Component.objects.create(athlete=self.athlete, **defaults)
        if bike is not None:
            ComponentInstallation.objects.create(
                component=component, bike=bike, installed_on=installed_on, removed_on=removed_on
            )
        return component

    def _ride(self, bike, start_day, **kwargs):
        # Activities start UNLINKED (bike=None) so the test drives when the mileage deltas
        # apply through the PATCH; the create-backfill tests in ComponentViewTests seed
        # pre-linked rows straight through the ORM instead.
        year, month, day = (int(p) for p in start_day.split("-"))
        defaults = {"sport": "bike", "name": "Ride", "distance_km": 10.0, "moving_time": 3600}
        defaults.update(kwargs)
        return Activity.objects.create(
            athlete=self.athlete,
            bike=bike,
            start_date=datetime(year, month, day, 8, 0, tzinfo=UTC),
            **defaults,
        )

    def _link(self, activity, bike_id):
        response = self.client.patch(f"/v1/activities/{activity.id}", {"bike_id": bike_id}, format="json")
        self.assertEqual(response.status_code, 200, response.content)

    def _totals(self, component):
        component.refresh_from_db()
        return (component.km, round(component.hours, 2), component.rides)

    def test_link_unlink_and_swap_move_component_totals_both_directions(self):
        chain = self._component(self.bike)
        gravel_chain = self._component(self.gravel, name="Gravel chain")
        activity = self._ride(None, "2026-02-10", distance_km=40.4, moving_time=5400)

        self._link(activity, self.bike.id)
        self.assertEqual(self._totals(chain), (40, 1.5, 1))
        # The component fitted to the OTHER bike is untouched by a Tarmac ride.
        self.assertEqual(self._totals(gravel_chain), (0, 0.0, 0))

        self._link(activity, self.gravel.id)  # swap: off the Tarmac chain, onto the gravel one
        self.assertEqual(self._totals(chain), (0, 0.0, 0))
        self.assertEqual(self._totals(gravel_chain), (40, 1.5, 1))

        self._link(activity, None)  # unlink: back to zero, not negative
        self.assertEqual(self._totals(gravel_chain), (0, 0.0, 0))

    def test_ride_before_installed_on_not_counted(self):
        chain = self._component(self.bike, installed_on="2026-03-01")
        activity = self._ride(None, "2026-02-10")

        self._link(activity, self.bike.id)

        self.assertEqual(self._totals(chain), (0, 0.0, 0))
        self.bike.refresh_from_db()
        self.assertEqual((self.bike.distance_km, self.bike.rides), (10, 1))  # the bike still counts it

    def test_ride_on_the_removed_day_is_not_counted(self):
        # Windows are half-open: installed_on <= date < removed_on.
        chain = self._component(self.bike, installed_on="2026-01-01", removed_on="2026-03-01")
        inside = self._ride(None, "2026-02-28", distance_km=10.0)
        on_removal_day = self._ride(None, "2026-03-01", distance_km=10.0)

        self._link(inside, self.bike.id)
        self.assertEqual(self._totals(chain), (10, 1.0, 1))
        self._link(on_removal_day, self.bike.id)
        self.assertEqual(self._totals(chain), (10, 1.0, 1))

    def test_component_follows_windows_across_bikes(self):
        chain = Component.objects.create(athlete=self.athlete, name="Chain", type="chain")
        ComponentInstallation.objects.create(
            component=chain, bike=self.bike, installed_on="2026-01-01", removed_on="2026-06-01"
        )
        ComponentInstallation.objects.create(component=chain, bike=self.gravel, installed_on="2026-07-01")
        on_tarmac_in_window = self._ride(None, "2026-02-10", name="F1", distance_km=20.0)
        on_gravel_in_window = self._ride(None, "2026-08-01", name="F2", distance_km=30.0)
        on_tarmac_after_window = self._ride(None, "2026-08-15", name="F3", distance_km=40.0)

        self._link(on_tarmac_in_window, self.bike.id)
        self._link(on_gravel_in_window, self.gravel.id)
        self._link(on_tarmac_after_window, self.bike.id)  # that bike's window closed: counts nowhere

        # Only the two in-window rides count: 20 + 30 km, 2 x 1.0 h, 2 rides. The third ride
        # is on a bike whose window for this chain closed before its date.
        self.assertEqual(self._totals(chain), (50, 2.0, 2))

    def test_duplicate_mark_retracts_and_unmark_restores(self):
        chain = self._component(self.bike)
        primary = self._ride(None, "2026-02-10", name="Primary", distance_km=20.0, moving_time=3600)
        duplicate = self._ride(None, "2026-02-10", name="Duplicate", distance_km=10.0, moving_time=1800)
        self._link(primary, self.bike.id)
        self._link(duplicate, self.bike.id)
        self.assertEqual(self._totals(chain), (30, 1.5, 2))

        marked = self.client.patch(f"/v1/activities/{duplicate.id}", {"primary_activity_id": primary.id}, format="json")
        self.assertEqual(marked.status_code, 200, marked.content)
        self.assertEqual(self._totals(chain), (20, 1.0, 1))

        unmarked = self.client.patch(f"/v1/activities/{duplicate.id}", {"primary_activity_id": None}, format="json")
        self.assertEqual(unmarked.status_code, 200, unmarked.content)
        self.assertEqual(self._totals(chain), (30, 1.5, 2))

    def test_zero_distance_trainer_adds_hours_and_rides(self):
        chain = self._component(self.bike)
        activity = self._ride(None, "2026-02-10", distance_km=0.0, moving_time=5400)

        self._link(activity, self.bike.id)

        self.assertEqual(self._totals(chain), (0, 1.5, 1))

    def test_zero_distance_and_zero_time_contributes_nothing(self):
        # The single-activity guard: a ride with neither distance nor time contributes not
        # even a ride, to any component.
        chain = self._component(self.bike)
        activity = self._ride(None, "2026-02-10", distance_km=0.0, moving_time=0, elapsed_seconds=0)

        self._link(activity, self.bike.id)

        self.assertEqual(self._totals(chain), (0, 0, 0))

    def test_deleting_a_linked_activity_cancels_component_totals(self):
        chain = self._component(self.bike)
        activity = self._ride(None, "2026-02-10", distance_km=40.4, moving_time=5400)
        self._link(activity, self.bike.id)

        response = self.client.delete(f"/v1/activities/{activity.id}")

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self._totals(chain), (0, 0.0, 0))

    def test_delete_all_cancels_component_totals_exactly(self):
        # Same rounding discipline as clear-all's bike backout: the aggregate is built from
        # the same per-activity rounded values (hours re-rounded while summing), so awkward
        # durations (37 s, 4321 s) cancel to exactly zero on every component.
        chain_a = self._component(self.bike, name="Road chain")
        chain_b = self._component(self.gravel, name="Gravel chain")
        first = self._ride(None, "2026-02-10", name="C1", distance_km=10.0, moving_time=1800)
        second = self._ride(None, "2026-02-11", name="C2", distance_km=0.2, moving_time=37)
        third = self._ride(None, "2026-02-12", name="C3", distance_km=33.4, moving_time=4321, elapsed_seconds=4800)
        self._link(first, self.bike.id)
        self._link(second, self.bike.id)
        self._link(third, self.gravel.id)
        self.assertEqual(self._totals(chain_a), (10, 0.51, 2))
        self.assertEqual(self._totals(chain_b), (33, 1.2, 1))

        response = self.client.delete("/v1/activities")

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self._totals(chain_a), (0, 0.0, 0))
        self.assertEqual(self._totals(chain_b), (0, 0.0, 0))

    def test_patch_window_backwards_adds_and_forwards_retracts(self):
        chain = self._component(self.bike, installed_on="2026-02-01")  # the ride predates the window
        activity = self._ride(None, "2026-01-15", distance_km=30.0, moving_time=3600)
        self._link(activity, self.bike.id)
        self.assertEqual(self._totals(chain), (0, 0.0, 0))

        back = self.client.patch(f"/v1/gear/components/{chain.id}", {"installed_on": "2026-01-01"}, format="json")
        self.assertEqual(back.status_code, 200, back.content)
        self.assertEqual(self._totals(chain), (30, 1.0, 1))

        forward = self.client.patch(f"/v1/gear/components/{chain.id}", {"installed_on": "2026-02-01"}, format="json")
        self.assertEqual(forward.status_code, 200)
        self.assertEqual(self._totals(chain), (0, 0.0, 0))

    def test_patch_retire_closes_the_open_window(self):
        activity = self._ride(None, "2026-03-15", distance_km=50.0, moving_time=7200)
        self._link(activity, self.bike.id)
        # Fitted after the ride was linked, with a manual baseline: retiring only closes the
        # window - it never rewrites the part's accumulated totals.
        chain = self._component(self.bike, installed_on="2026-01-01", name="Dead chain", km=200, hours=2.0, rides=2)

        response = self.client.patch(f"/v1/gear/components/{chain.id}", {"retired_on": "2026-04-01"}, format="json")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["retired_on"], "2026-04-01")
        self.assertIsNone(data["current_bike_id"])
        self.assertEqual(data["km"], 200)
        window = chain.installations.first()
        self.assertEqual(str(window.removed_on), "2026-04-01")

        bike_list = self.client.get("/v1/gear/bikes")
        by_id = {b["id"]: b for b in bike_list.json()["data"]}
        self.assertEqual(by_id[self.bike.id]["components"], 0)


@gear_urlconf
class ShoeViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="outsider@example.cc", password="x", name="Outsider")
        self.shoe_model = ShoeModel.objects.create(manufacturer="Nike", model="Vaporfly")
        self.version = ShoeModelVersion.objects.create(shoe_model=self.shoe_model, version="3")

    def test_create_shoe_with_explicit_name(self):
        response = _bearer_client(self.athlete).post(
            "/v1/gear/shoes",
            {
                "shoe_model_version_id": self.version.id,
                "colourway": "Volt / Black",
                "name": "Race Day Flyers",
                "limit_km": 600,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["name"], "Race Day Flyers")
        self.assertEqual(data["manufacturer"], "Nike")
        self.assertEqual(data["model"], "Vaporfly")
        self.assertEqual(data["version"], "3")
        self.assertEqual(data["colourway"], "Volt / Black")
        self.assertEqual(data["athlete_id"], self.athlete.id)
        self.assertIn("since", data)
        self.assertNotIn("retired", data)

    def test_create_shoe_with_explicit_zero_limit_km_is_not_overridden_by_the_default(self):
        response = _bearer_client(self.athlete).post(
            "/v1/gear/shoes",
            {"shoe_model_version_id": self.version.id, "colourway": "Black", "limit_km": 0},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["limit_km"], 0)

    def test_create_shoe_with_omitted_limit_km_defaults_to_the_athletes_preference(self):
        self.athlete.default_shoe_limit_km = 1000
        self.athlete.save(update_fields=["default_shoe_limit_km"])

        response = _bearer_client(self.athlete).post(
            "/v1/gear/shoes", {"shoe_model_version_id": self.version.id, "colourway": "Black"}, format="json"
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["limit_km"], 1000)

    def test_create_shoe_with_omitted_name_defaults_to_composed_string(self):
        response = _bearer_client(self.athlete).post(
            "/v1/gear/shoes",
            {"shoe_model_version_id": self.version.id, "colourway": "Volt / Black"},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["name"], "Nike Vaporfly 3 Volt / Black")

    def test_create_shoe_unknown_catalog_version_404(self):
        response = _bearer_client(self.athlete).post(
            "/v1/gear/shoes",
            {"shoe_model_version_id": "smv_doesnotexist", "colourway": "Black"},
            format="json",
        )
        self.assertEqual(response.status_code, 404)

    def test_duplicate_name_conflicts(self):
        Shoe.objects.create(
            athlete=self.athlete, shoe_model_version=self.version, colourway="Black", name="Race Day Flyers"
        )
        response = _bearer_client(self.athlete).post(
            "/v1/gear/shoes",
            {
                "shoe_model_version_id": self.version.id,
                "colourway": "White",
                "name": "Race Day Flyers",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 409)

    def test_duplicate_composed_name_conflicts(self):
        Shoe.objects.create(
            athlete=self.athlete,
            shoe_model_version=self.version,
            colourway="Volt / Black",
            name="Nike Vaporfly 3 Volt / Black",
        )
        response = _bearer_client(self.athlete).post(
            "/v1/gear/shoes",
            {"shoe_model_version_id": self.version.id, "colourway": "Volt / Black"},
            format="json",
        )
        self.assertEqual(response.status_code, 409)

    def test_patch_shoe_retire_hides_from_list_but_keeps_in_db(self):
        shoe = Shoe.objects.create(
            athlete=self.athlete, shoe_model_version=self.version, colourway="Black", name="Trainers"
        )
        response = _bearer_client(self.athlete).patch(f"/v1/gear/shoes/{shoe.id}", {"retired": True}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("retired", response.json())

        list_response = _bearer_client(self.athlete).get("/v1/gear/shoes")
        self.assertEqual(list_response.json()["data"], [])

        shoe.refresh_from_db()
        self.assertTrue(shoe.retired)
        self.assertTrue(Shoe.objects.filter(pk=shoe.id).exists())

    def test_patch_shoe_other_fields(self):
        shoe = Shoe.objects.create(
            athlete=self.athlete, shoe_model_version=self.version, colourway="Black", name="Trainers", km=10
        )
        response = _bearer_client(self.athlete).patch(
            f"/v1/gear/shoes/{shoe.id}", {"km": 50, "limit_km": 700}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["km"], 50)
        self.assertEqual(data["limit_km"], 700)

    def test_delete_shoe(self):
        shoe = Shoe.objects.create(
            athlete=self.athlete, shoe_model_version=self.version, colourway="Black", name="Trainers"
        )
        response = _bearer_client(self.athlete).delete(f"/v1/gear/shoes/{shoe.id}")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Shoe.objects.filter(pk=shoe.id).exists())

    def test_list_excludes_retired_and_scoped_to_athlete(self):
        other_athlete = User.objects.create_user(email="other@example.cc", password="x", name="Other")
        Shoe.objects.create(
            athlete=self.athlete, shoe_model_version=self.version, colourway="Black", name="Active Shoe"
        )
        Shoe.objects.create(
            athlete=self.athlete,
            shoe_model_version=self.version,
            colourway="White",
            name="Retired Shoe",
            retired=True,
        )
        Shoe.objects.create(
            athlete=other_athlete, shoe_model_version=self.version, colourway="Red", name="Other's Shoe"
        )

        response = _bearer_client(self.athlete).get("/v1/gear/shoes")
        names = [s["name"] for s in response.json()["data"]]
        self.assertEqual(names, ["Active Shoe"])

    def test_outsider_without_relationship_forbidden_on_list_and_create(self):
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        self.assertEqual(client.get("/v1/gear/shoes").status_code, 403)
        response = client.post(
            "/v1/gear/shoes",
            {"shoe_model_version_id": self.version.id, "colourway": "Black"},
            format="json",
        )
        self.assertEqual(response.status_code, 403)

    def test_viewer_cannot_write_shoe(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.outsider,
            role=UserRelationship.ROLE_VIEWER,
            status=UserRelationship.STATUS_ACTIVE,
        )
        shoe = Shoe.objects.create(
            athlete=self.athlete, shoe_model_version=self.version, colourway="Black", name="Trainers"
        )
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.patch(f"/v1/gear/shoes/{shoe.id}", {"km": 1}, format="json")
        self.assertEqual(response.status_code, 403)

    def test_coach_can_write_shoe(self):
        UserRelationship.objects.create(
            owner=self.athlete,
            grantee=self.outsider,
            role=UserRelationship.ROLE_COACH,
            status=UserRelationship.STATUS_ACTIVE,
        )
        shoe = Shoe.objects.create(
            athlete=self.athlete, shoe_model_version=self.version, colourway="Black", name="Trainers"
        )
        client = _delegated_client(self.outsider, self.athlete, scopes=["gear:write"])
        response = client.patch(f"/v1/gear/shoes/{shoe.id}", {"km": 5}, format="json")
        self.assertEqual(response.status_code, 200)


@gear_urlconf
class ShoeImportViewTests(TestCase):
    # The gear app ships with a seeded starter catalog (gear/migrations/0002_seed_shoe_catalog.py,
    # real brands like Nike/Adidas/Hoka) present in every test DB - use a manufacturer that can't
    # collide with it, same reasoning as AdminShoeCatalogTests._MANUFACTURER.
    _MANUFACTURER = "Zzzrunner"

    def setUp(self):
        self.athlete = User.objects.create_user(email="import-athlete@example.cc", password="x", name="Athlete")
        self.admin = User.objects.create_user(
            email="import-admin@example.cc", password="x", name="Admin", is_admin=True
        )
        self.outsider = User.objects.create_user(email="import-outsider@example.cc", password="x", name="Outsider")
        self.shoe_model = ShoeModel.objects.create(manufacturer=self._MANUFACTURER, model="Speedwing")
        self.version = ShoeModelVersion.objects.create(shoe_model=self.shoe_model, version="3")

    def test_matches_an_existing_catalog_entry_and_rounds_distance(self):
        response = _bearer_client(self.athlete).post(
            "/v1/gear/shoes/import",
            {
                "entries": [
                    {"manufacturer": self._MANUFACTURER, "model": "Speedwing", "version": "3", "distance_km": 257.9}
                ]
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            response.json(),
            {
                "shoes_created": 1,
                "catalog_models_created": 0,
                "catalog_versions_created": 0,
                "skipped_no_catalog_match": 0,
                "skipped_already_in_gear": 0,
            },
        )
        shoe = Shoe.objects.get(athlete=self.athlete)
        self.assertEqual(shoe.shoe_model_version_id, self.version.id)
        self.assertEqual(shoe.km, 258)

    def test_imported_shoe_gets_the_athletes_default_limit_km(self):
        self.athlete.default_shoe_limit_km = 1000
        self.athlete.save(update_fields=["default_shoe_limit_km"])

        response = _bearer_client(self.athlete).post(
            "/v1/gear/shoes/import",
            {"entries": [{"manufacturer": self._MANUFACTURER, "model": "Speedwing", "version": "3"}]},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        shoe = Shoe.objects.get(athlete=self.athlete)
        self.assertEqual(shoe.limit_km, 1000)

    def test_non_admin_skips_an_unmatched_entry_without_touching_the_catalog(self):
        models_before = ShoeModel.objects.count()
        response = _bearer_client(self.athlete).post(
            "/v1/gear/shoes/import",
            {"entries": [{"manufacturer": self._MANUFACTURER, "model": "Brand New Model"}]},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            response.json(),
            {
                "shoes_created": 0,
                "catalog_models_created": 0,
                "catalog_versions_created": 0,
                "skipped_no_catalog_match": 1,
                "skipped_already_in_gear": 0,
            },
        )
        self.assertEqual(ShoeModel.objects.count(), models_before)
        self.assertFalse(Shoe.objects.filter(athlete=self.athlete).exists())

    def test_admin_creates_the_missing_model_and_version_then_the_shoe(self):
        response = _bearer_client(self.admin).post(
            "/v1/gear/shoes/import",
            {"entries": [{"manufacturer": self._MANUFACTURER, "model": "Brand New Model", "distance_km": 192.2}]},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            response.json(),
            {
                "shoes_created": 1,
                "catalog_models_created": 1,
                "catalog_versions_created": 1,
                "skipped_no_catalog_match": 0,
                "skipped_already_in_gear": 0,
            },
        )
        shoe_model = ShoeModel.objects.get(manufacturer=self._MANUFACTURER, model="Brand New Model")
        shoe = Shoe.objects.get(athlete=self.admin)
        self.assertEqual(shoe.shoe_model_version.shoe_model_id, shoe_model.id)
        self.assertEqual(shoe.km, 192)

    def test_admin_only_creates_the_version_when_the_model_already_exists(self):
        response = _bearer_client(self.admin).post(
            "/v1/gear/shoes/import",
            {"entries": [{"manufacturer": self._MANUFACTURER, "model": "Speedwing", "version": "4"}]},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(body["catalog_models_created"], 0)
        self.assertEqual(body["catalog_versions_created"], 1)
        self.assertEqual(ShoeModel.objects.filter(manufacturer=self._MANUFACTURER, model="Speedwing").count(), 1)

    def test_reimporting_the_same_file_is_idempotent(self):
        client = _bearer_client(self.athlete)
        entries = {
            "entries": [{"manufacturer": self._MANUFACTURER, "model": "Speedwing", "version": "3", "colourway": "Red"}]
        }

        first = client.post("/v1/gear/shoes/import", entries, format="json")
        self.assertEqual(first.json()["shoes_created"], 1)

        second = client.post("/v1/gear/shoes/import", entries, format="json")
        self.assertEqual(
            second.json(),
            {
                "shoes_created": 0,
                "catalog_models_created": 0,
                "catalog_versions_created": 0,
                "skipped_no_catalog_match": 0,
                "skipped_already_in_gear": 1,
            },
        )
        self.assertEqual(Shoe.objects.filter(athlete=self.athlete).count(), 1)

    def test_different_colourways_of_the_same_version_both_import(self):
        response = _bearer_client(self.athlete).post(
            "/v1/gear/shoes/import",
            {
                "entries": [
                    {"manufacturer": self._MANUFACTURER, "model": "Speedwing", "version": "3", "colourway": "Red"},
                    {"manufacturer": self._MANUFACTURER, "model": "Speedwing", "version": "3"},
                ]
            },
            format="json",
        )
        self.assertEqual(response.json()["shoes_created"], 2)
        self.assertEqual(Shoe.objects.filter(athlete=self.athlete).count(), 2)

    def test_outsider_without_relationship_forbidden(self):
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.post(
            "/v1/gear/shoes/import",
            {"entries": [{"manufacturer": self._MANUFACTURER, "model": "Speedwing", "version": "3"}]},
            format="json",
        )
        self.assertEqual(response.status_code, 403)

    def test_rejects_an_empty_entries_list(self):
        response = _bearer_client(self.athlete).post("/v1/gear/shoes/import", {"entries": []}, format="json")
        self.assertEqual(response.status_code, 400)


@gear_urlconf
class ShoePhotoViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="photo-athlete@example.cc", password="x", name="Athlete")
        self.outsider = User.objects.create_user(email="photo-outsider@example.cc", password="x", name="Outsider")
        shoe_model = ShoeModel.objects.create(manufacturer="Nike", model="Vaporfly")
        version = ShoeModelVersion.objects.create(shoe_model=shoe_model, version="3")
        self.shoe = Shoe.objects.create(
            athlete=self.athlete, shoe_model_version=version, colourway="Black", name="Race day", km=150
        )

    def _image(self, name="sole.jpg", content=b"fake-jpeg-bytes", content_type="image/jpeg"):
        return SimpleUploadedFile(name, content, content_type=content_type)

    def test_upload_with_explicit_fields(self):
        response = _bearer_client(self.athlete).post(
            f"/v1/gear/shoes/{self.shoe.id}/photos",
            {"image": self._image(), "taken_on": "2026-03-01", "km": "180", "notes": "lateral heel wear starting"},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["shoe_id"], self.shoe.id)
        self.assertEqual(data["content_type"], "image/jpeg")
        self.assertEqual(data["taken_on"], "2026-03-01")
        self.assertEqual(data["km"], 180)
        self.assertEqual(data["notes"], "lateral heel wear starting")
        self.assertNotIn("image", data)

        photo = ShoePhoto.objects.get(pk=data["id"])
        self.assertEqual(bytes(photo.image), b"fake-jpeg-bytes")

    def test_upload_defaults_taken_on_to_today_and_km_to_the_shoes_current_km(self):
        response = _bearer_client(self.athlete).post(
            f"/v1/gear/shoes/{self.shoe.id}/photos", {"image": self._image()}, format="multipart"
        )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["taken_on"], timezone.localdate().isoformat())
        self.assertEqual(data["km"], 150)
        self.assertEqual(data["notes"], "")

    def test_rejects_a_disallowed_content_type(self):
        response = _bearer_client(self.athlete).post(
            f"/v1/gear/shoes/{self.shoe.id}/photos",
            {"image": self._image(name="sole.gif", content_type="image/gif")},
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)

    def test_accepts_heic(self):
        response = _bearer_client(self.athlete).post(
            f"/v1/gear/shoes/{self.shoe.id}/photos",
            {"image": self._image(name="sole.heic", content=b"fake-heic-bytes", content_type="image/heic")},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201)

    def test_rejects_an_oversized_image(self):
        response = _bearer_client(self.athlete).post(
            f"/v1/gear/shoes/{self.shoe.id}/photos",
            {"image": self._image(content=b"x" * (8 * 1024 * 1024 + 1))},
            format="multipart",
        )
        self.assertEqual(response.status_code, 413)

    def test_rejects_upload_without_write_access(self):
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.post(f"/v1/gear/shoes/{self.shoe.id}/photos", {"image": self._image()}, format="multipart")
        self.assertEqual(response.status_code, 403)

    def test_list_orders_by_taken_on(self):
        ShoePhoto.objects.create(shoe=self.shoe, image=b"a", content_type="image/jpeg", taken_on="2026-03-01", km=100)
        ShoePhoto.objects.create(shoe=self.shoe, image=b"b", content_type="image/jpeg", taken_on="2026-01-01", km=50)

        response = _bearer_client(self.athlete).get(f"/v1/gear/shoes/{self.shoe.id}/photos")
        self.assertEqual(response.status_code, 200)
        dates = [p["taken_on"] for p in response.json()["data"]]
        self.assertEqual(dates, ["2026-01-01", "2026-03-01"])

    def test_list_requires_read_access(self):
        client = _delegated_client(self.outsider, self.athlete, scopes=[])
        response = client.get(f"/v1/gear/shoes/{self.shoe.id}/photos")
        self.assertEqual(response.status_code, 403)

    def test_image_endpoint_serves_raw_bytes_with_content_type(self):
        photo = ShoePhoto.objects.create(
            shoe=self.shoe, image=b"raw-bytes-here", content_type="image/png", taken_on="2026-03-01", km=100
        )
        response = _bearer_client(self.athlete).get(f"/v1/gear/shoe-photos/{photo.id}/image")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertEqual(response.content, b"raw-bytes-here")

    def test_image_endpoint_requires_read_access(self):
        photo = ShoePhoto.objects.create(
            shoe=self.shoe, image=b"raw-bytes-here", content_type="image/png", taken_on="2026-03-01", km=100
        )
        client = _delegated_client(self.outsider, self.athlete, scopes=[])
        response = client.get(f"/v1/gear/shoe-photos/{photo.id}/image")
        self.assertEqual(response.status_code, 403)

    def test_delete_removes_the_photo(self):
        photo = ShoePhoto.objects.create(
            shoe=self.shoe, image=b"raw-bytes-here", content_type="image/png", taken_on="2026-03-01", km=100
        )
        response = _bearer_client(self.athlete).delete(f"/v1/gear/shoe-photos/{photo.id}")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(ShoePhoto.objects.filter(pk=photo.id).exists())

    def test_delete_requires_write_access(self):
        photo = ShoePhoto.objects.create(
            shoe=self.shoe, image=b"raw-bytes-here", content_type="image/png", taken_on="2026-03-01", km=100
        )
        client = _delegated_client(self.outsider, self.athlete, scopes=["activities:read"])
        response = client.delete(f"/v1/gear/shoe-photos/{photo.id}")
        self.assertEqual(response.status_code, 403)

    def test_deleting_a_shoe_cascades_to_its_photos(self):
        photo = ShoePhoto.objects.create(
            shoe=self.shoe, image=b"raw-bytes-here", content_type="image/png", taken_on="2026-03-01", km=100
        )
        self.shoe.delete()
        self.assertFalse(ShoePhoto.objects.filter(pk=photo.id).exists())


@gear_urlconf
class ShoeCatalogViewTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="athlete@example.cc", password="x", name="Athlete")
        # Use names not in the seed catalog so counts are deterministic regardless of migration data.
        acme = ShoeModel.objects.create(manufacturer="AcmeSport", model="CloudZephyr")
        beta = ShoeModel.objects.create(manufacturer="BetaRun", model="TurboStride")
        ShoeModelVersion.objects.create(shoe_model=acme, version="3")
        ShoeModelVersion.objects.create(shoe_model=beta, version="4")

    def test_empty_query_returns_everything(self):
        response = _bearer_client(self.athlete).get("/v1/gear/shoe-catalog")
        self.assertEqual(response.status_code, 200)
        # Seed migration may add entries; check our test entries are present rather than asserting exact count.
        manufacturers = {entry["manufacturer"] for entry in response.json()["data"]}
        self.assertIn("AcmeSport", manufacturers)
        self.assertIn("BetaRun", manufacturers)

    def test_matches_by_manufacturer_case_insensitive(self):
        response = _bearer_client(self.athlete).get("/v1/gear/shoe-catalog?q=acmesport")
        data = response.json()["data"]
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["manufacturer"], "AcmeSport")
        self.assertEqual(data[0]["display_name"], "AcmeSport CloudZephyr 3")

    def test_matches_by_model_case_insensitive(self):
        response = _bearer_client(self.athlete).get("/v1/gear/shoe-catalog?q=TURBOSTRIDE")
        data = response.json()["data"]
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["manufacturer"], "BetaRun")

    def test_no_match_returns_empty(self):
        response = _bearer_client(self.athlete).get("/v1/gear/shoe-catalog?q=zzznomatchzzz")
        self.assertEqual(response.json()["data"], [])

    def test_unauthenticated_request_rejected(self):
        client = APIClient()
        response = client.get("/v1/gear/shoe-catalog")
        self.assertEqual(response.status_code, 401)
