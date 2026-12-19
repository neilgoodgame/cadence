"""Issue #689: bike hours/rides now follow the activities linked to the bike, on exactly the
paths the distance delta already used - link/unlink/swap (PATCH), duplicate mark/unmark,
single delete, and clear-all. Hours count moving time (falling back to elapsed_seconds when
the file carried none) to centi-hour precision; every linked ride counts, including
zero-distance Zwift/trainer rides. Mirrors the Java ActivityServiceGearHoursTest set.

Driven through the API entry points, same style as test_activity_detail.py's mileage tests.
"""

from django.test import TestCase

from accounts.models import User
from gear.models import Bike

from .helpers import _bearer_client, _make_activity


class BikeGearHoursTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="gear-hours-athlete@example.cc", password="x", name="Athlete")
        self.client = _bearer_client(self.athlete)

    def _patch(self, activity, **fields):
        return self.client.patch(f"/v1/activities/{activity.id}", fields, format="json")

    def test_linking_zero_distance_zwift_ride_adds_hours_and_rides(self):
        # The issue's acceptance case: 1 h 30 min, 0 km.
        bike = Bike.objects.create(athlete=self.athlete, name="Hours Zwift trainer", kind="indoor")
        activity = _make_activity(
            self.athlete, sport="bike", name="Zwift 0km", distance_km=0.0, moving_time=5400, environment="indoor"
        )

        response = self._patch(activity, bike_id=bike.id)

        self.assertEqual(response.status_code, 200)
        bike.refresh_from_db()
        self.assertAlmostEqual(bike.hours, 1.5)
        self.assertEqual(bike.rides, 1)

    def test_unlinking_restores_hours_and_rides(self):
        bike = Bike.objects.create(athlete=self.athlete, name="Hours unlink bike")
        activity = _make_activity(self.athlete, sport="bike", distance_km=0.0, moving_time=5400)
        self._patch(activity, bike_id=bike.id)

        response = self._patch(activity, bike_id=None)

        self.assertEqual(response.status_code, 200)
        bike.refresh_from_db()
        self.assertAlmostEqual(bike.hours, 0.0)
        self.assertEqual(bike.rides, 0)

    def test_swapping_bikes_moves_hours_and_rides(self):
        # A pre-seeded odometer (manually maintained before #689) must survive the swap -
        # only the moving ride's own deltas travel.
        bike_a = Bike.objects.create(athlete=self.athlete, name="Hours swap A", hours=10.0, rides=10)
        bike_b = Bike.objects.create(athlete=self.athlete, name="Hours swap B")
        activity = _make_activity(self.athlete, sport="bike", distance_km=0.0, moving_time=5400)
        self._patch(activity, bike_id=bike_a.id)

        response = self._patch(activity, bike_id=bike_b.id)

        self.assertEqual(response.status_code, 200)
        bike_a.refresh_from_db()
        bike_b.refresh_from_db()
        self.assertAlmostEqual(bike_a.hours, 10.0)  # back to its seed: +1.5 on link, -1.5 on swap away
        self.assertEqual(bike_a.rides, 10)
        self.assertAlmostEqual(bike_b.hours, 1.5)
        self.assertEqual(bike_b.rides, 1)

    def test_marking_and_unmarking_a_duplicate_retracts_and_restores_hours_and_rides(self):
        bike = Bike.objects.create(athlete=self.athlete, name="Hours duplicate bike")
        activity = _make_activity(self.athlete, sport="bike", name="Hours dup", distance_km=0.0, moving_time=5400)
        primary = _make_activity(self.athlete, sport="bike", name="Hours primary", distance_km=0.0, moving_time=3600)
        self._patch(activity, bike_id=bike.id)
        self._patch(primary, bike_id=bike.id)

        response = self._patch(activity, primary_activity_id=primary.id)

        self.assertEqual(response.status_code, 200)
        bike.refresh_from_db()
        # Only the duplicate's own 1.5 h / 1 ride is retracted; the primary keeps counting.
        self.assertAlmostEqual(bike.hours, 1.0)
        self.assertEqual(bike.rides, 1)

        self._patch(activity, primary_activity_id=None)

        bike.refresh_from_db()
        self.assertAlmostEqual(bike.hours, 2.5)
        self.assertEqual(bike.rides, 2)

    def test_deleting_an_activity_removes_its_hours_and_rides(self):
        bike = Bike.objects.create(athlete=self.athlete, name="Hours delete bike")
        activity = _make_activity(self.athlete, sport="bike", distance_km=0.0, moving_time=5400)
        self._patch(activity, bike_id=bike.id)

        response = self.client.delete(f"/v1/activities/{activity.id}")

        self.assertEqual(response.status_code, 204)
        bike.refresh_from_db()
        self.assertAlmostEqual(bike.hours, 0.0)
        self.assertEqual(bike.rides, 0)

    def test_clear_all_cancels_every_linked_rides_deltas_exactly(self):
        # Rounding discipline: clear-all backs out an aggregate built from the same
        # per-activity rounded values the incremental link applied, so a bike ends at exactly
        # its pre-link seed - here zero, over awkward durations where per-ride rounding would
        # otherwise drift (37 s, 4321 s).
        bike = Bike.objects.create(athlete=self.athlete, name="Hours clear-all bike")
        first = _make_activity(self.athlete, sport="bike", name="H1", distance_km=10.0, moving_time=1800)
        second = _make_activity(self.athlete, sport="bike", name="H2", distance_km=0.2, moving_time=37)
        third = _make_activity(
            self.athlete, sport="bike", name="H3", distance_km=33.4, moving_time=4321, elapsed_seconds=4800
        )
        for activity in (first, second, third):
            self._patch(activity, bike_id=bike.id)
        bike.refresh_from_db()
        self.assertAlmostEqual(bike.hours, 1.71)  # 0.5 + 0.01 + 1.2
        self.assertEqual(bike.rides, 3)

        response = self.client.delete("/v1/activities")

        self.assertEqual(response.status_code, 204)
        bike.refresh_from_db()
        self.assertAlmostEqual(bike.hours, 0.0)
        self.assertEqual(bike.rides, 0)

    def test_moving_time_falls_back_to_elapsed_seconds(self):
        # Historical rows (and CSV/data imports) can carry elapsed_seconds without moving time.
        bike = Bike.objects.create(athlete=self.athlete, name="Hours elapsed bike")
        activity = _make_activity(
            self.athlete, sport="bike", name="H elapsed", distance_km=0.0, moving_time=0, elapsed_seconds=5400
        )

        response = self._patch(activity, bike_id=bike.id)

        self.assertEqual(response.status_code, 200)
        bike.refresh_from_db()
        self.assertAlmostEqual(bike.hours, 1.5)
        self.assertEqual(bike.rides, 1)

    def test_no_time_at_all_adds_only_a_ride(self):
        bike = Bike.objects.create(athlete=self.athlete, name="Hours no-time bike")
        activity = _make_activity(
            self.athlete, sport="bike", name="H no time", distance_km=0.0, moving_time=0, elapsed_seconds=None
        )

        response = self._patch(activity, bike_id=bike.id)

        self.assertEqual(response.status_code, 200)
        bike.refresh_from_db()
        self.assertAlmostEqual(bike.hours, 0.0)
        self.assertEqual(bike.rides, 1)

    def test_patching_activity_name_does_not_touch_gear_totals(self):
        # Guard: the mileage delta must stay tied to bike-link changes, not every PATCH.
        bike = Bike.objects.create(athlete=self.athlete, name="Hours noop bike", hours=10.0, rides=10)
        activity = _make_activity(self.athlete, sport="bike", name="H noop", distance_km=40.0, moving_time=5400)
        self._patch(activity, bike_id=bike.id)

        response = self._patch(activity, name="Renamed only")

        self.assertEqual(response.status_code, 200)
        bike.refresh_from_db()
        self.assertAlmostEqual(bike.hours, 11.5)
        self.assertEqual(bike.rides, 11)
