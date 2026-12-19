"""Issue #689: one-off backfill of Bike.hours/rides, mirroring backend_java
V116__backfill_bike_hours_rides.sql.

Recomputes both fields from the activities currently linked to each bike, excluding
duplicate-marked ones (their mileage was already backed out of the gear totals when they were
marked, #498). Both fields were never writable through any API (read_only in the serializer),
so any stored values are defaults or seed data - a recompute can only make them true.

Hours use moving_time, falling back to elapsed_seconds when it is 0/None, rounded to
centi-hours per activity - the gear_time_seconds()/round_hours() rules in gear.mileage, kept
in sync via activities/tests/test_gear_hours.py's delete-all cancellation case.
"""

from django.db import migrations


def backfill_bike_hours_rides(apps, schema_editor):
    Activity = apps.get_model("activities", "Activity")
    Bike = apps.get_model("gear", "Bike")

    totals = {}  # bike_id -> [hours, rides]
    rows = Activity.objects.filter(bike__isnull=False, primary_activity__isnull=True).values_list(
        "bike_id", "moving_time", "elapsed_seconds"
    )
    for bike_id, moving_time, elapsed_seconds in rows:
        seconds = moving_time if moving_time > 0 else (elapsed_seconds or 0)
        seconds = max(seconds, 0)
        hours, rides = totals.get(bike_id, [0.0, 0])
        totals[bike_id] = [round(hours + round(seconds / 3600.0, 2), 2), rides + 1]

    if not totals:
        return
    bikes = list(Bike.objects.filter(pk__in=totals.keys()))
    for bike in bikes:
        bike.hours, bike.rides = totals[bike.pk]
    Bike.objects.bulk_update(bikes, ["hours", "rides"])


class Migration(migrations.Migration):
    dependencies = [
        ("gear", "0005_shoephoto"),
        ("activities", "0039_hr_excluded"),
    ]

    operations = [migrations.RunPython(backfill_bike_hours_rides, migrations.RunPython.noop)]
