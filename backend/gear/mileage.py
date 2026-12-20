"""Keeps Bike.distance_km/hours/rides and Shoe.km in sync with the activities currently
linked to them.

Both fields are also directly, manually editable (the /gear screen, CSV import, data
export/import) — this only ever applies a *delta* on top of whatever's there, it never
treats the field as purely computed.

Issue #689: bikes now also track hours and rides, on exactly the same change paths as
distance (bike link set/cleared/swapped, duplicate mark/unmark, delete). Hours use the
activity's moving_time, falling back to elapsed_seconds when the file carried none, rounded
to centi-hours per activity — the same "sum of individually-rounded deltas" discipline that
keeps delete-all's backout exact. Every bike-linked activity counts as one ride regardless
of distance: a zero-km trainer or Zwift ride is still a ride.
"""

from .models import Bike, Shoe


def gear_time_seconds(moving_time: int, elapsed_seconds: int | None) -> int:
    """The activity's time as far as gear totals are concerned (#689): moving_time, falling
    back to elapsed_seconds when it is 0/None. Never negative."""
    seconds = moving_time if moving_time > 0 else (elapsed_seconds or 0)
    return max(seconds, 0)


def round_hours(seconds: int) -> float:
    """The hours delta of a single activity's time (#689). Public because delete-all's
    backout in activities/views.py builds its aggregated totals from the same per-activity
    rounded values rather than rounding one aggregate - the invariant that keeps the backout
    cancel the incremental deltas exactly."""
    return round(seconds / 3600.0, 2)


def _apply_bike_delta(bike_id: str | None, delta_km: int, delta_hours: float = 0.0, delta_rides: int = 0) -> None:
    if not bike_id or (not delta_km and not delta_hours and not delta_rides):
        return
    bike = Bike.objects.get(pk=bike_id)
    bike.distance_km += delta_km
    # Re-round after accumulating so the stored value stays at centi-hour granularity and
    # unlinking an activity cancels its original delta down to the last decimal.
    bike.hours = round(bike.hours + delta_hours, 2)
    bike.rides += delta_rides
    bike.save(update_fields=["distance_km", "hours", "rides"])


def _apply_shoe_delta(shoe_id: str | None, delta: int) -> None:
    if not shoe_id or not delta:
        return
    shoe = Shoe.objects.get(pk=shoe_id)
    shoe.km += delta
    shoe.save(update_fields=["km"])


def apply_bike_change(old_bike_id: str | None, new_bike_id: str | None, distance_km: float, time_seconds: int) -> None:
    """Call whenever an activity's bike link changes (set, cleared, or swapped) — moves the
    activity's distance, hours and one ride off the old bike and onto the new one. A no-op if
    the id didn't change. time_seconds is the activity's gear time (moving time, or elapsed
    seconds when it has none), not yet rounded."""
    if old_bike_id == new_bike_id:
        return
    delta = round(distance_km)
    hours = round_hours(time_seconds)
    _apply_bike_delta(old_bike_id, -delta, -hours, -1)
    _apply_bike_delta(new_bike_id, delta, hours, 1)


def remove_bike_totals(bike_id: str | None, total_km: int, total_hours: float, total_rides: int) -> None:
    """delete-all's backout (#689): unlike apply_bike_change, the totals are aggregated over
    many activities, so the caller has already summed per-activity rounded values — hours
    especially, where re-rounding the aggregate would not match the sum of the deltas applied
    one activity at a time. total_rides counts every activity on the bike."""
    _apply_bike_delta(bike_id, -total_km, -round(total_hours, 2), -total_rides)


def add_bike_totals(bike_id: str | None, total_hours: float, total_rides: int) -> None:
    """Data import's counterpart (PR #707 review, finding 3): imported activities get their
    bike link at row creation, bypassing the per-link deltas, so the import adds the same
    aggregated hours/rides afterwards — otherwise a freshly imported bike sits at 0 h / 0
    rides while its activities count, and the first later delete or delete-all drives the
    counters negative. Distance is deliberately not part of this: a bike's distance_km
    arrives from the export already lifetime-summed, unlike hours/rides. Mirrors
    backend_java's GearMileageService.addBikeTotals."""
    _apply_bike_delta(bike_id, 0, round(total_hours, 2), total_rides)


def apply_shoe_change(old_shoe_id: str | None, new_shoe_id: str | None, distance_km: float) -> None:
    """Same as apply_bike_change, for a shoe link. Shoes have no hours/rides fields, so #689
    leaves this distance-only."""
    if old_shoe_id == new_shoe_id:
        return
    delta = round(distance_km)
    _apply_shoe_delta(old_shoe_id, -delta)
    _apply_shoe_delta(new_shoe_id, delta)


def apply_duplicate_change(activity, was_duplicate: bool, is_duplicate: bool) -> None:
    """Issue #498: a duplicate-marked activity's distance must not double-count on its bike/
    shoe's mileage total alongside its primary's. Mirrors clearing bike_id/shoe_id for mileage
    purposes when an activity becomes a duplicate, and restoring them when it stops being one -
    but the link itself is left untouched, so un-marking restores the exact same bike/shoe
    without the caller re-specifying it. A no-op if duplicate status didn't actually change
    (e.g. unmark_duplicate called on an activity that wasn't a duplicate). Issue #689: the
    taken-away/restored amounts now include hours and the ride count, same paths as distance."""
    if was_duplicate == is_duplicate:
        return
    time_seconds = gear_time_seconds(activity.moving_time, activity.elapsed_seconds)
    if is_duplicate:
        apply_bike_change(activity.bike_id, None, activity.distance_km, time_seconds)
        apply_shoe_change(activity.shoe_id, None, activity.distance_km)
    else:
        apply_bike_change(None, activity.bike_id, activity.distance_km, time_seconds)
        apply_shoe_change(None, activity.shoe_id, activity.distance_km)
