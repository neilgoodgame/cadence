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

Issue #690: components join the same paths. A ride contributes to every component with an
installation on the activity's bike whose window covers the activity date
(installed_on <= date < removed_on), so a part's totals follow it across bikes and a ride
only counts for the bike (and the parts fitted there) it was actually on that day.
Component totals take the same per-activity rounded km/hours and the same 1-ride-per-
activity rule as bikes. Mirrors backend_java's GearMileageService.
"""

import datetime

from django.db.models import Q

from activities.models import Activity

from .models import Bike, Component, ComponentInstallation, Shoe

RideRow = tuple[str, datetime.date, float, int]
"""One activity as far as gear aggregation is concerned: which bike it was linked to, the
date its ride contributions key on, and its distance/gear time (already resolved through
gear_time_seconds). Built by the callers (activities/views.py's delete-all, the import
reader, gear/views.py's create/PATCH) from per-activity query rows, so this module stays
independent of the activities package's services — see the class docs in backend_java's
GearMileageService."""


def _row(bike_id: str, day: datetime.date, distance_km: float, time_seconds: int) -> RideRow:
    return (bike_id, day, distance_km, time_seconds)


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


def _apply_component_delta(component: Component, delta_km: int, delta_hours: float, delta_rides: int) -> None:
    """Applies one component's accumulated delta, centi-hour re-rounded like the bike delta."""
    if not delta_km and not delta_hours and not delta_rides:
        return
    component.km += delta_km
    component.hours = round(component.hours + delta_hours, 2)
    component.rides += delta_rides
    component.save(update_fields=["km", "hours", "rides"])


def _covering_installations(bike_id: str, day: datetime.date) -> list[ComponentInstallation]:
    """The installations covering `day` on `bike_id`, components eager-fetched with them —
    the ride-change lookup, one query per changed activity (mirrors findCovering)."""
    return list(
        ComponentInstallation.objects.select_related("component")
        .filter(
            bike_id=bike_id,
            installed_on__lte=day,
        )
        .filter(Q(removed_on__isnull=True) | Q(removed_on__gt=day))
    )


def apply_components_for_ride(
    bike_id: str | None, day: datetime.date | None, sign: int, distance_km: float, time_seconds: int
) -> None:
    """#690: the single-activity component hook, used on the live change paths (link
    set/clear/swap, duplicate mark/unmark). sign is +1 (contribute) or -1 (retract). Windows
    never overlap per component, so a covered component is looked up at most once per side.
    A zero-distance AND zero-time activity contributes nothing (not even a ride) — the
    guard mirrors backend_java's applyComponentsForRide; a zero-km ride WITH time still
    counts (trainer rule), and the ride delta lives with the bike counters otherwise."""
    if bike_id is None or day is None or (distance_km == 0.0 and time_seconds == 0):
        return
    delta_km = sign * round(distance_km)
    delta_hours = sign * round_hours(time_seconds)
    delta_rides = sign
    for installation in _covering_installations(bike_id, day):
        _apply_component_delta(installation.component, delta_km, delta_hours, delta_rides)


def apply_bike_change(
    old_bike_id: str | None,
    new_bike_id: str | None,
    distance_km: float,
    time_seconds: int,
    activity_date: datetime.date | None = None,
) -> None:
    """Call whenever an activity's bike link changes (set, cleared, or swapped) — moves the
    activity's distance, hours and one ride off the old bike and onto the new one, and off/
    onto the components fitted there at that date (#690; a component on neither side, or a
    date outside its window, is untouched). A no-op if the id didn't change. time_seconds is
    the activity's gear time (moving time, or elapsed seconds when it has none), not yet
    rounded. activity_date is the activity's date (UTC), the key for the installation
    windows — pass None to skip the component sync (mirrors backend_java's null-date guard)."""
    if old_bike_id == new_bike_id:
        return
    delta = round(distance_km)
    hours = round_hours(time_seconds)
    _apply_bike_delta(old_bike_id, -delta, -hours, -1)
    _apply_bike_delta(new_bike_id, delta, hours, 1)
    apply_components_for_ride(old_bike_id, activity_date, -1, distance_km, time_seconds)
    apply_components_for_ride(new_bike_id, activity_date, 1, distance_km, time_seconds)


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


def _window_covers(installation: ComponentInstallation, bike_id: str | None, day: datetime.date | None) -> bool:
    if bike_id is None or day is None or installation.bike_id != bike_id:
        return False
    return installation.installed_on <= day and (installation.removed_on is None or day < installation.removed_on)


def component_window_rows(
    bike_id: str, start_day: datetime.date, end_day: datetime.date | None = None
) -> list[RideRow]:
    """One bike's visible, non-duplicate activity rows within a date window (both bounds
    inclusive; end_day None = open to the future) as (bike_id, day, distance_km, time_seconds)
    tuples — #690's create-backfill and fitted-date re-sync read the window through this
    (backend_java's findVisibleBikeGearRowsByBikeSince). `time_seconds` is already resolved
    through gear_time_seconds."""
    qs = Activity.objects.filter(bike_id=bike_id, primary_activity__isnull=True).order_by("start_date", "id")
    if start_day is not None:
        qs = qs.filter(start_date__date__gte=start_day)
    if end_day is not None:
        qs = qs.filter(start_date__date__lte=end_day)
    rows = []
    for bike, start_date, distance_km, moving_time, elapsed_seconds in qs.values_list(
        "bike_id", "start_date", "distance_km", "moving_time", "elapsed_seconds"
    ):
        rows.append(_row(bike, start_date.date(), distance_km, gear_time_seconds(moving_time, elapsed_seconds)))
    return rows


def remove_component_totals(rows: list[RideRow]) -> None:
    """delete-all's component backout: takes the same per-activity rows (bike, date,
    distance, gear time) the caller built the bike backout from; retracting every row from
    the components covering its (bike, date) keeps component counters cancel-exact with the
    incremental adds and the create/import backfills. Rows are grouped per component first
    (a component's windows don't overlap, so each row matches at most one of them) and each
    component gets exactly one delta built from per-activity rounded values — the same
    discipline the bike aggregation next to it in delete-all uses."""
    apply_component_rows(rows, -1)


def apply_component_rows(rows: list[RideRow], sign: int) -> None:
    totals_by_component: dict[str, list] = {}  # component_id -> [km, hours, rides]
    windows_by_bike: dict[str, list[ComponentInstallation]] = {}
    for bike_id, day, distance_km, time_seconds in rows:
        if not bike_id or day is None:
            continue
        windows = windows_by_bike.get(bike_id)
        if windows is None:
            # Loaded once per bike and matched in memory (backend_java's
            # findAllCoveredByBike).
            windows = list(ComponentInstallation.objects.select_related("component").filter(bike_id=bike_id))
            windows_by_bike[bike_id] = windows
        for installation in windows:
            if installation.installed_on > day:
                continue
            if installation.removed_on is not None and day >= installation.removed_on:
                continue
            totals = totals_by_component.get(installation.component_id)
            if totals is None:
                totals = [0, 0.0, 0]
                totals_by_component[installation.component_id] = totals
            totals[0] += round(distance_km)
            # Rolling re-round, mirroring delete-all's bike accumulator exactly so the
            # aggregate and the incremental per-activity deltas cancel to zero.
            totals[1] = round(totals[1] + round_hours(time_seconds), 2)
            totals[2] += 1
    if not totals_by_component:
        return
    components = Component.objects.in_bulk(totals_by_component.keys())
    for component_id, totals in totals_by_component.items():
        component = components.get(component_id)
        if component is None:  # deleted mid-run; nothing to retract from
            continue
        _apply_component_delta(component, sign * totals[0], sign * round(totals[1], 2), sign * totals[2])


def add_component_totals(components: list[Component], rows: list[RideRow]) -> None:
    """The import/create backfill's component counterpart — a set of components (freshly
    created, with their windows already saved, or pre-existing) gets each row it was fitted
    for added once, in one delta per component. Used by the import (fitted components +
    their imported and pre-existing rides) and by create-with-past-installed-on, where the
    caller restricts the rows to the component's own window."""
    if not rows:
        return
    for component in components:
        windows = list(component.installations.order_by("installed_on"))
        matching = [row for row in rows if any(_window_covers(window, row[0], row[1]) for window in windows)]
        if matching:
            apply_component_rides(component, matching, 1)


def apply_component_rides(component: Component, rows: list[RideRow], sign: int = 1) -> None:
    """One component's aggregated add over already window-matched rows — a single
    re-rounded delta, built from per-activity rounded values (see the invariant in the
    module docs). `sign` is +1 to contribute or -1 to retract (window-shift re-syncs use
    both)."""
    km = 0
    hours = 0.0
    rides = 0
    for _bike_id, _day, distance_km, time_seconds in rows:
        km += round(distance_km)
        hours = round(hours + round_hours(time_seconds), 2)
        rides += 1
    _apply_component_delta(component, sign * km, sign * round(hours, 2), sign * rides)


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
    taken-away/restored amounts now include hours and the ride count, same paths as distance.
    Issue #690: same for the components fitted on the bike at the activity's date - a
    duplicate contributes to no component either, and un-marking restores onto whatever
    window still covers the date."""
    if was_duplicate == is_duplicate:
        return
    time_seconds = gear_time_seconds(activity.moving_time, activity.elapsed_seconds)
    day = activity.start_date.date()
    if is_duplicate:
        apply_bike_change(activity.bike_id, None, activity.distance_km, time_seconds, day)
        apply_shoe_change(activity.shoe_id, None, activity.distance_km)
    else:
        apply_bike_change(None, activity.bike_id, activity.distance_km, time_seconds, day)
        apply_shoe_change(None, activity.shoe_id, activity.distance_km)
