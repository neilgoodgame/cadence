from datetime import UTC, datetime
from unittest.mock import patch

from django.test import TestCase
from rest_framework.exceptions import ValidationError

from accounts.models import User
from athletes import rebuild_lock

from ..merge_service import run_merge
from ..models import Activity
from .helpers import _make_activity


class InlineMergeLockTests(TestCase):
    """Issue #648 review: an inline merge (ingest-time auto-merge) validates its pair, then can wait
    a long time for the athlete's rebuild lock - so it checks the pair again once it holds it."""

    def setUp(self):
        self.athlete = User.objects.create_user(email="inline-merge-lock@example.cc", password="x", name="Athlete")
        self.target = _make_activity(self.athlete, name="Target")
        self.source = _make_activity(self.athlete, name="Source", start_date=datetime(2026, 1, 1, 7, 5, tzinfo=UTC))
        self.other = _make_activity(self.athlete, name="Other", start_date=datetime(2026, 1, 1, 7, 10, tzinfo=UTC))

    def test_a_source_hidden_elsewhere_while_waiting_for_the_lock_is_refused(self):
        def another_change_lands_during_the_wait(athlete_id):
            Activity.objects.filter(pk=self.source.pk).update(primary_activity=self.other)

        with patch.object(rebuild_lock, "acquire", side_effect=another_change_lands_during_the_wait):
            with self.assertRaises(ValidationError):
                run_merge(self.target.id, self.source.id, ["name"], null_policy="keep_original", hide_source=True)

        self.target.refresh_from_db()
        self.assertEqual(self.target.name, "Target")

    def test_an_unchanged_pair_merges_as_before(self):
        with patch.object(rebuild_lock, "acquire"):
            result = run_merge(self.target.id, self.source.id, ["name"], null_policy="keep_original", hide_source=True)

        self.assertTrue(result["source_hidden"])
