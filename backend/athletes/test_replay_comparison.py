"""Compare complete and partial FTP replay with the same implied values (#744)."""

import random
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

from django.test import TestCase

from accounts.models import User
from activities.models import Activity

from . import threshold_history as th
from .models import ThresholdHistory

DAY0 = date(2026, 1, 1)


class ReplayComparisonTests(TestCase):
    def compare(self, rides, offsets, manual=(), corrections=(), *, label="example"):
        athlete = User.objects.create(email=f"replay744-{label}@example.cc", name="Replay", threshold_window_days=14)
        activities = [
            Activity.objects.create(
                athlete=athlete,
                sport="bike",
                name="Ride",
                moving_time=1200,
                start_date=datetime(2026, 1, 1, 7, tzinfo=UTC) + timedelta(days=d),
            )
            for d in sorted(rides)
        ]
        values = {a.id: rides[(a.start_date.date() - DAY0).days] for a in activities}
        for rows, correction in ((manual, False), (corrections, True)):
            for day, value in rows:
                on = DAY0 + timedelta(days=day)
                ThresholdHistory.objects.create(
                    athlete=athlete,
                    field="ftp",
                    value_numeric=value,
                    kind="manual",
                    is_correction_only=correction,
                    effective_from=on,
                    current_from=on,
                )

        def replay_values(activities, field):
            for activity in activities:
                yield activity, values[activity.id]

        with patch.object(th, "_replay_values", replay_values):
            full = th.replay_full_history(athlete, "ftp")
            ThresholdHistory.objects.bulk_create(
                [
                    ThresholdHistory(
                        athlete=athlete,
                        field="ftp",
                        value_numeric=e.value,
                        kind="measured",
                        source_activity_id=e.activity_id,
                        effective_from=e.effective_from,
                        current_from=e.current_from,
                    )
                    for e in full
                ]
            )
            for offset in offsets:
                start = DAY0 + timedelta(days=offset)
                with self.subTest(offset=offset):
                    self.assertEqual(
                        th.replay_from(athlete, "ftp", start), [e for e in full if e.current_from >= start]
                    )

    def test_losing_manual_value(self):
        self.compare({21: 249, 37: 268, 40: 290}, [40], manual=[(22, 184)])

    def test_unrecorded_tie(self):
        self.compare({4: 270, 14: 270, 24: 260, 34: 100}, [32])

    def test_expiry_on_first_scanned_day(self):
        self.compare({11: 247, 16: 231, 26: 100, 27: 169, 40: 100}, [40])

    def test_fixed_histories(self):
        for ties in (False, True):
            for seed in range(1, 17):
                with self.subTest(seed=seed, ties=ties):
                    self.compare_random_history(seed, ties)

    def compare_random_history(self, seed, ties):
        r = random.Random(seed)
        pool = r.sample(range(150, 300), 40)

        def value():
            return r.randrange(150, 300, 10) if ties else pool.pop()

        rides = {d: value() for d in sorted(r.sample(range(60), 22))}
        manual = [(r.randrange(45), value()) for _ in range(3)] if seed % 2 else []
        corrections = [(r.randrange(45), value()) for _ in range(2)] if seed % 4 >= 2 else []
        self.compare(rides, [25, 32, 40, 48], manual, corrections, label=f"{seed}-{ties}")
