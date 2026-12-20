"""`field__any=[...]` (core/lookups.py): one array parameter however long the list, unlike
`__in`'s one placeholder per element. Mirrors backend_java's
ActivityBikeGearTotalsByIdsIntegrationTest (PR #707)."""

from django.test import TestCase

from accounts.models import User
from activities.models import Activity
from activities.tests.helpers import _make_activity


class AnyLookupTests(TestCase):
    def setUp(self):
        self.athlete = User.objects.create_user(email="any-lookup-athlete@example.cc", password="x", name="Athlete")
        self.first = _make_activity(self.athlete, name="Any lookup first", moving_time=1800)
        self.second = _make_activity(self.athlete, name="Any lookup second", moving_time=2400)
        self.unrequested = _make_activity(self.athlete, name="Any lookup unrequested", moving_time=3000)

    def test_the_whole_list_is_one_parameter(self):
        ids = [self.first.id, self.second.id]

        sql, params = Activity.objects.filter(pk__any=ids).query.sql_with_params()

        self.assertIn("= ANY(%s)", sql)
        self.assertEqual(params, (ids,))

    def test_matches_only_the_listed_ids_from_a_very_long_list(self):
        # 70,000 ids: past both the 32,767 and 65,535 bind-count ceilings that a server-side
        # bound `__in` would hit.
        ids = [f"act_missing{i}" for i in range(70_000)] + [self.first.id, self.second.id]

        found = set(Activity.objects.filter(pk__any=ids).values_list("id", flat=True))

        self.assertEqual(found, {self.first.id, self.second.id})

    def test_works_on_a_non_text_field(self):
        found = set(
            Activity.objects.filter(athlete=self.athlete, moving_time__any=[1800, 3000]).values_list("id", flat=True)
        )

        self.assertEqual(found, {self.first.id, self.unrequested.id})

    def test_an_empty_list_matches_nothing(self):
        self.assertFalse(Activity.objects.filter(pk__any=[]).exists())
