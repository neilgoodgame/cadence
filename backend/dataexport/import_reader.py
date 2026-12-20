"""Reads one athlete's exported data file back in, creating brand-new rows with fresh ids -
except activities, which are deduplicated against the target athlete's existing ones by
(date, sport, distance_km, moving_time) before creating a row, so re-importing an athlete's
own already-existing data (e.g. testing the export/import round trip against a live account)
doesn't silently duplicate every activity. Deliberately not `name`: a matched activity gets
renamed from its device-default name to the workout's name (see uploads/processing.py), so
the export and the athlete's current copy can legitimately have different names for the same
real activity. Everything else (races, workouts, gear, ...) keeps the original create-fresh
policy, same as the Java backend.

Mirrors backend_java's ImportReader (backend_java/src/main/java/com/cadence/api/imports/
ImportReader.java) section for section, for every section Java has implemented so far -
equipment and workouts first (activities reference them), activities next (courses/races/
scheduled_workouts reference them), then courses, races and scheduled_workouts, with the
same deferred-link trick for multisport parent/primary activity references that may point
at an activity appearing later in the same array. "courses" and "race_comments" (read right
after races, from its own "race_comments" array) are new in this Python backend and don't
exist yet in Java's ImportReader - see export_writer.py's write_export docstring.

Streaming approach: ijson.items() can't be chained against one shared stream - each call
needs to see its target array from a stream position it recognizes, and one exhausted
generator does not reliably leave the underlying stream positioned exactly where the next
one expects (verified directly - chaining raised IncompleteJSONError partway through the
second section). Instead each section below re-opens a fresh gzip stream over the same
staged file and does its own independent full pass with ijson.items(fresh_stream, prefix),
skipping everything outside its own prefix cheaply. The file is only ever staged on local
disk once; a handful of re-reads of it is a trivial cost next to the DB writes either way.

Every ijson.items() call passes use_float=True - found the hard way against a real
2,615-activity/22-workout export: ijson's default is to parse JSON floats as Decimal, not
float, for precision. Field assignment into a Django FloatField tolerates that fine (the DB
adapter calls float() on it), but workouts/calculations.py's compute_duration_and_tss does
raw Python arithmetic on step target values, and float * Decimal raises TypeError - every
single workout silently landed in items_skipped until this was traced down.
"""

import base64
import datetime
import gzip
import logging
from collections import defaultdict
from collections.abc import Callable
from typing import Any

import ijson
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime, parse_duration

from accounts.models import User
from activities.models import Activity, ActivityDurability, ActivityTag, BestEffort, Lap, Record, Tag
from athletes import threshold_suggestions
from athletes.models import (
    THRESHOLD_FIELD_CHOICES,
    ZONE_TYPE_CHOICES,
    ExcludedThresholdCandidate,
    ThresholdHistory,
    ZoneSet,
)
from athletes.zones import reference_for
from courses.models import Course

# The one-per-type fit check lives in gear/views.py (Django's service code for the gear
# app sits in its views, unlike Java's GearService); the import path shares it, same as
# backend_java's importComponents sharing GearService.fitComponent.
from gear.component_types import COMPONENT_TYPE_VALUES
from gear.mileage import add_bike_totals, add_component_totals, gear_time_seconds, round_hours
from gear.models import Bike, Component, ComponentInstallation, Shoe, ShoeModel, ShoeModelVersion
from gear.views import _fit_component
from races.models import Race, RaceComment
from scheduling.models import ScheduledWorkout
from workouts.calculations import (
    compute_chart_preview,
    compute_duration_and_tss,
    normalize_power_units,
    resolve_target_style,
)
from workouts.models import Workout, WorkoutStep, WorkoutTag

logger = logging.getLogger(__name__)

OnStep = Callable[[str], None]
OnTotal = Callable[[int], None]
OnProgress = Callable[[int], None]

# Persisting after every single item would mean one DB write per row in a multi-thousand-
# activity import - throttle to every 20 items (still gives a smooth-looking bar).
_PROGRESS_INTERVAL = 20


class _Progress:
    """Wraps an `on_progress` callback with throttling. `flush()` bypasses the throttle -
    called at section boundaries so the persisted count never drifts far behind reality
    (otherwise a section with, say, 7 items never fires at all, since 7 % 20 != 0)."""

    def __init__(self, on_progress: OnProgress | None):
        self._on_progress = on_progress
        self.count = 0

    def tick(self) -> None:
        self.count += 1
        if self._on_progress and self.count % _PROGRESS_INTERVAL == 0:
            self._on_progress(self.count)

    def flush(self) -> None:
        if self._on_progress:
            self._on_progress(self.count)


COUNT_KEYS = [
    "activities_imported",
    "courses_imported",
    "races_imported",
    "race_comments_imported",
    "workouts_imported",
    "scheduled_workouts_imported",
    "bikes_imported",
    "shoes_imported",
    "components_imported",
    "threshold_history_imported",
    "best_efforts_imported",
    "items_skipped",
]


def _stream(stored_path: str) -> gzip.GzipFile:
    return gzip.GzipFile(fileobj=default_storage.open(stored_path, "rb"), mode="rb")


def _read_counts(stored_path: str) -> dict | None:
    """Peeks at the "counts" metadata block near the top of the file (see export_writer.py's
    _counts) for the upfront per-category totals - a file exported before that field existed
    has no "counts" key, in which case there's nothing to report and the caller skips on_total."""
    with _stream(stored_path) as gz:
        return next(ijson.items(gz, "counts", use_float=True), None)


def _find_or_create_shoe_model_version(manufacturer: str, model: str, version: str) -> ShoeModelVersion:
    # .filter(...).first(), not .get() - this catalog is shared across every athlete with no
    # uniqueness constraint on (manufacturer, model), so more than one match is a real
    # possibility. The Java backend's first version used a query that assumed uniqueness and
    # threw the first time two rows legitimately matched (found via a large-account test, not
    # a unit test) - don't rediscover that bug here.
    shoe_model = ShoeModel.objects.filter(manufacturer=manufacturer, model=model).first()
    if shoe_model is None:
        shoe_model = ShoeModel.objects.create(manufacturer=manufacturer, model=model)
    smv = ShoeModelVersion.objects.filter(shoe_model=shoe_model, version=version).first()
    if smv is None:
        smv = ShoeModelVersion.objects.create(shoe_model=shoe_model, version=version)
    return smv


def _import_equipment(
    athlete_id: str,
    stored_path: str,
    bikes_by_old_id: dict[str, str],
    shoes_by_old_id: dict[str, str],
    counts: dict,
    progress: _Progress,
    new_components: list,
) -> None:
    with _stream(stored_path) as gz:
        for bike in ijson.items(gz, "equipment.bikes.item", use_float=True):
            try:
                created_bike = Bike.objects.create(
                    athlete_id=athlete_id,
                    name=bike["name"],
                    kind=bike.get("kind") or "",
                    groupset=bike.get("groupset") or "",
                    distance_km=bike.get("distance_km") or 0,
                )
                bikes_by_old_id[bike["id"]] = created_bike.id
                counts["bikes_imported"] += 1
            except Exception:
                logger.warning("Skipped bike import (old id %s)", bike.get("id"), exc_info=True)
                counts["items_skipped"] += 1
            progress.tick()

    with _stream(stored_path) as gz:
        for shoe in ijson.items(gz, "equipment.shoes.item", use_float=True):
            try:
                smv = _find_or_create_shoe_model_version(shoe["manufacturer"], shoe["model"], shoe.get("version") or "")
                created_shoe = Shoe.objects.create(
                    athlete_id=athlete_id,
                    shoe_model_version=smv,
                    colourway=shoe.get("colourway") or "",
                    name=shoe["name"],
                    image=shoe.get("image"),
                    role=shoe.get("role") or "",
                    limit_km=shoe.get("limit_km") or 0,
                )
                # `since` is auto_now_add=True - a plain create()/save() silently ignores any
                # value passed for it, always stamping "now" instead. .update() bypasses the
                # model's pre_save machinery (it's a straight SQL UPDATE), so it's the only way
                # to actually preserve the original date.
                if shoe.get("since"):
                    Shoe.objects.filter(pk=created_shoe.pk).update(since=shoe["since"])
                shoes_by_old_id[shoe["id"]] = created_shoe.id
                counts["shoes_imported"] += 1
            except Exception:
                logger.warning("Skipped shoe import (old id %s)", shoe.get("id"), exc_info=True)
                counts["items_skipped"] += 1
            progress.tick()

    with _stream(stored_path) as gz:
        for component in ijson.items(gz, "equipment.components.item", use_float=True):
            try:
                # One transaction per entry, so a later window's failure (a one-per-type
                # conflict, two open windows in one entry, ...) rolls the whole component
                # back instead of leaving a half-fitted part - matches the Java side's
                # per-entry transactionTemplate around GearService.importComponents.
                with transaction.atomic():
                    created = _import_component(athlete_id, component, bikes_by_old_id)
                if created is None:
                    # Old-shape entry whose bike is not in this file (and wasn't
                    # importable before either) - same skip as before #690.
                    logger.warning("Skipped component import (old id %s)", component.get("id"))
                    counts["items_skipped"] += 1
                    progress.tick()
                    continue
                new_components.append(created)
                counts["components_imported"] += 1
            except Exception:
                logger.warning("Skipped component import (old id %s)", component.get("id"), exc_info=True)
                counts["items_skipped"] += 1
            progress.tick()


def _import_component(athlete_id: str, entry: dict, bikes_by_old_id: dict[str, str]) -> Component | None:
    """Import-side counterpart of backend_java's GearService.importComponents (issue #690),
    per file entry. Old-shape entries (pre-#690 files: flat bike_id/km/limit_km/name/model
    and NO installations key) keep the old behavior - skipped unless their bike arrived in
    the same file - plus a today-fitted installation so the part tracks from import on.
    New-shape entries restore every window whose bike was restorable; a part whose windows
    all pointed at unknown bikes is still created (parts exist in the drawer now, the
    issue's own model). Carried km/hours/rides are ignored for new-shape entries - those
    totals get recomputed from the installation windows by _add_imported_gear_totals below,
    the same window sums done once per component after the activities section."""
    if entry.get("installations") is None:
        bike_id = bikes_by_old_id.get(entry.get("bike_id"))
        if bike_id is None:
            return None
        component = Component.objects.create(
            athlete_id=athlete_id,
            type="other",
            name=entry.get("name") or "",
            model=entry.get("model") or "",
            km=entry.get("km") or 0,
            limit_km=entry.get("limit_km"),
        )
        ComponentInstallation.objects.create(component=component, bike_id=bike_id, installed_on=timezone.localdate())
        return component
    component_type = entry.get("type") if entry.get("type") in COMPONENT_TYPE_VALUES else "other"
    component = Component.objects.create(
        athlete_id=athlete_id,
        type=component_type,
        brand=entry.get("brand") or "",
        name=entry.get("name") or "",
        model=entry.get("model") or "",
        limit_km=entry.get("limit_km"),
        limit_hours=entry.get("limit_hours"),
        limit_days=entry.get("limit_days"),
        retired_on=parse_date(entry["retired_on"]) if entry.get("retired_on") else None,
    )
    for window in entry.get("installations") or []:
        bike_id = bikes_by_old_id.get(window.get("bike_id"))
        installed_on = parse_date(window["installed_on"]) if window.get("installed_on") else None
        if bike_id is None or installed_on is None:
            # Same guard as backend_java: no window without both a restorable bike and a
            # fitting date.
            continue
        removed_on = parse_date(window["removed_on"]) if window.get("removed_on") else None
        # The one-per-type check belongs to the fit (Java's fitComponent runs it on the
        # import path too) - a conflict raises, and the caller's per-entry transaction
        # skips the whole component.
        _fit_component(component, bike_id, installed_on, removed_on)
    return component


def _create_steps(workout: Workout, steps: list[dict[str, Any]], parent: WorkoutStep | None = None) -> None:
    # Mirrors workouts/views.py's _create_steps - not imported directly since that's a
    # module-private helper of the views module, not shared app infrastructure. Input here is
    # already-exported data (from this backend or Java's), not unclean user input, so it's
    # created directly rather than round-tripped through clean_step_tree's validation.
    for index, step in enumerate(steps):
        # resolve_target_style drops or overrides the value for some pairs, so check it first.
        if step.get("target_style") not in (None, "", *dict(WorkoutStep.TARGET_STYLE_CHOICES)):
            raise ValueError(f"Unknown target_style: {step['target_style']!r}")
        row = WorkoutStep.objects.create(
            workout=workout,
            parent=parent,
            order=index,
            kind=step["kind"],
            end_type=step.get("end_type") or "",
            duration=step.get("duration"),
            distance=step.get("distance"),
            target_type=step.get("target_type") or "",
            target_low=step.get("target_low"),
            target_high=step.get("target_high"),
            # Exports made before target_style existed have none, so it's derived.
            target_style=resolve_target_style(
                step["kind"], step.get("target_low"), step.get("target_high"), step.get("target_style")
            ),
            power_unit=step.get("power_unit") or "pct_ftp",
            target2_type=step.get("target2_type") or "none",
            target2_low=step.get("target2_low"),
            target2_high=step.get("target2_high"),
            repeat=step.get("repeat") or 1,
            note=step.get("note") or "",
        )
        if step["kind"] == "repeat":
            _create_steps(workout, step.get("children") or [], parent=row)


def _attach_tag(activity: Activity, athlete_id: str, name: str) -> None:
    # Mirrors ActivityTagView.post's find-or-create-by-name path (activities/views.py) - that
    # logic isn't factored into shared app infrastructure, so it's replicated here rather than
    # importing a view.
    tag, _created = Tag.objects.get_or_create(athlete_id=athlete_id, name=name, defaults={"origin": "manual"})
    ActivityTag.objects.get_or_create(activity=activity, tag=tag)


def _import_workouts(
    athlete_id: str, stored_path: str, workouts_by_old_id: dict[str, str], counts: dict, progress: _Progress
) -> None:
    athlete = User.objects.get(pk=athlete_id)
    with _stream(stored_path) as gz:
        for workout in ijson.items(gz, "workouts.item", use_float=True):
            try:
                # All or nothing per workout, so a bad step can't leave a half-built one
                # behind - matches Java, which rolls the whole workout back.
                with transaction.atomic():
                    steps = workout.get("steps") or []
                    created = Workout.objects.create(
                        created_by_id=athlete_id,
                        name=workout["name"],
                        sport=workout["sport"],
                        # folder_id is deliberately dropped - folders aren't part of the export
                        # scope, and any incoming id wouldn't resolve to a folder this athlete
                        # owns anyway. Matches the Java backend's ImportReader exactly.
                        folder=None,
                    )
                    for tag_name in workout.get("tags") or []:
                        tag, _created_tag = Tag.objects.get_or_create(
                            athlete_id=athlete_id, name=tag_name, defaults={"origin": "manual"}
                        )
                        WorkoutTag.objects.get_or_create(workout=created, tag=tag)
                    _create_steps(created, steps)
                    zone_type = "bike_power" if workout["sport"] == "bike" else "run_power"
                    normalized = normalize_power_units(steps, reference_for(athlete, zone_type))
                    pace_reference = reference_for(athlete, "pace")
                    duration, tss = compute_duration_and_tss(normalized, workout["sport"], pace_reference)
                    created.duration = duration
                    created.tss = tss
                    created.chart_preview = compute_chart_preview(normalized, workout["sport"], pace_reference)
                    created.save(update_fields=["duration", "tss", "chart_preview"])
                workouts_by_old_id[workout["id"]] = created.id
                counts["workouts_imported"] += 1
            except Exception:
                logger.warning("Skipped workout import (old id %s)", workout.get("id"), exc_info=True)
                counts["items_skipped"] += 1
            progress.tick()


def _build_records(activity: Activity, start_date: datetime.datetime, streams: dict) -> list[Record]:
    """Reconstructs per-second Record rows from the export's parallel-array stream shape.
    Everything except `latlng` aligns 1:1 by index with `time` - `latlng` drops points with
    no GPS fix and carries no index/time marker of its own, so pairing it against the first N
    time entries is the closest reconstruction possible without changing that shape; this can
    drift for activities with GPS dropouts (accepted, documented limitation - matches the Java
    backend's ImportReader exactly)."""
    fields = streams.get("fields") or {}
    time = fields.get("time") or []
    if not time:
        return []
    latlng = fields.get("latlng") or []
    rows = []
    for i, t in enumerate(time):
        lat = lng = None
        if i < len(latlng):
            lat, lng = latlng[i][0], latlng[i][1]
        rows.append(
            Record(
                activity=activity,
                t=t,
                ts=start_date + datetime.timedelta(seconds=t),
                power=_at(fields, "power", i),
                heartrate=_at(fields, "heartrate", i),
                cadence=_at(fields, "cadence", i),
                altitude=_at(fields, "altitude", i),
                lat=lat,
                lng=lng,
                speed=_at(fields, "speed", i),
                distance_km=_at(fields, "distance", i),
                air_temp=_at(fields, "air_temp", i),
                humidity=_at(fields, "humidity", i),
                skin_temp=_at(fields, "skin_temp", i),
                core_temp=_at(fields, "core_temp", i),
                heat_strain=_at(fields, "heat_strain", i),
            )
        )
    return rows


def _at(fields: dict, key: str, i: int) -> Any:
    values = fields.get(key)
    if not values or i >= len(values):
        return None
    return values[i]


def _import_activities(
    athlete_id: str,
    stored_path: str,
    workouts_by_old_id: dict[str, str],
    bikes_by_old_id: dict[str, str],
    shoes_by_old_id: dict[str, str],
    activity_id_map: dict[str, str],
    deferred_links: list[tuple[str, str, bool]],
    new_activity_ids: list[str],
    counts: dict,
    progress: _Progress,
) -> None:
    # Preloaded once, not queried per-activity: (date, sport, distance_km, moving_time) ->
    # existing activity id, so a re-import against an athlete who already has this data maps
    # straight to the existing row instead of creating a duplicate. Updated as new activities
    # are created below too, in case the export itself contains a same-key pair.
    existing_by_key: dict[tuple, str] = {
        (a.start_date.date(), a.sport, a.distance_km, a.moving_time): a.id
        for a in Activity.objects.filter(athlete_id=athlete_id).only(
            "id", "start_date", "sport", "distance_km", "moving_time"
        )
    }

    with _stream(stored_path) as gz:
        for entry in ijson.items(gz, "activities.item", use_float=True):
            ar = entry["activity"]
            try:
                # Parsed explicitly rather than left as the raw JSON string: Activity.create()
                # doesn't coerce it to a real datetime until save-time SQL adapting, so
                # `activity.start_date` right after create() could still be the string -
                # _build_records needs a real datetime.timedelta-addable value.
                start_date = parse_datetime(ar["start_date"])
                if start_date is None:
                    raise ValueError(f"Unparseable start_date: {ar['start_date']!r}")

                key = (start_date.date(), ar["sport"], ar.get("distance_km") or 0, ar.get("moving_time") or 0)
                existing_id = existing_by_key.get(key)
                if existing_id:
                    # Map the export's old id straight to the existing activity so later
                    # entries that reference it (multisport legs, deferred parent/child links)
                    # still resolve correctly, instead of silently dropping those links.
                    activity_id_map[ar["id"]] = existing_id
                    counts["items_skipped"] += 1
                    progress.tick()
                    continue

                activity = Activity.objects.create(
                    athlete_id=athlete_id,
                    sport=ar["sport"],
                    environment=ar.get("environment") or "outdoor",
                    has_gps=ar.get("has_gps") or False,
                    name=ar["name"],
                    start_date=start_date,
                    source=ar.get("source") or "",
                    device=ar.get("device") or "",
                    moving_time=ar.get("moving_time") or 0,
                    # The export format predates elapsed_seconds, so there's nothing better to
                    # restore from than moving_time - same fallback as any other ingest path
                    # lacking it.
                    elapsed_seconds=ar.get("elapsed_seconds") or ar.get("moving_time") or 0,
                    distance_km=ar.get("distance_km") or 0,
                    distance_source=ar.get("distance_source") or "gps",
                    power_source=ar.get("power_source") or "",
                    avg_power=ar.get("avg_power"),
                    norm_power=ar.get("norm_power"),
                    intensity=ar.get("intensity"),
                    tss=ar.get("tss") or 0,
                    avg_hr=ar.get("avg_hr"),
                    max_hr=ar.get("max_hr"),
                    ascent=ar.get("ascent"),
                    max_power=ar.get("max_power"),
                    avg_cadence=ar.get("avg_cadence"),
                    max_cadence=ar.get("max_cadence"),
                    max_speed=ar.get("max_speed"),
                    total_descent=ar.get("total_descent"),
                    elevation_min=ar.get("elevation_min"),
                    elevation_max=ar.get("elevation_max"),
                    calories=ar.get("calories"),
                    trimp=ar.get("trimp"),
                    avg_left_balance_pct=ar.get("avg_left_balance_pct"),
                    start_weight_kg=ar.get("start_weight_kg"),
                    end_weight_kg=ar.get("end_weight_kg"),
                    fluids_ml=ar.get("fluids_ml"),
                    avg_air_temp=ar.get("avg_air_temp"),
                    avg_humidity=ar.get("avg_humidity"),
                    avg_heat_strain=ar.get("avg_heat_strain"),
                    max_heat_strain=ar.get("max_heat_strain"),
                    avg_core_temp=ar.get("avg_core_temp"),
                    max_core_temp=ar.get("max_core_temp"),
                    avg_skin_temp=ar.get("avg_skin_temp"),
                    max_skin_temp=ar.get("max_skin_temp"),
                    aerobic_training_effect=ar.get("aerobic_training_effect"),
                    anaerobic_training_effect=ar.get("anaerobic_training_effect"),
                    training_effect_label=ar.get("training_effect_label") or "",
                    decoupling_pct=ar.get("decoupling_pct"),
                    ef_first=ar.get("ef_first"),
                    ef_second=ar.get("ef_second"),
                    steady_seconds=ar.get("steady_seconds"),
                    decoupling_qualified=ar.get("decoupling_qualified") or False,
                    decoupling_reasons=ar.get("decoupling_reasons") or [],
                    decoupling_vi=ar.get("decoupling_vi"),
                    decoupling_if=ar.get("decoupling_if"),
                    decoupling_avg_temp=ar.get("decoupling_avg_temp"),
                    decoupling_avg_core=ar.get("decoupling_avg_core"),
                    decoupling_avg_skin=ar.get("decoupling_avg_skin"),
                    decoupling_warm=ar.get("decoupling_warm") or False,
                    decoupling_hot=ar.get("decoupling_hot") or False,
                    decoupling_hr_coverage_pct=ar.get("decoupling_hr_coverage_pct"),
                    decoupling_power_coverage_pct=ar.get("decoupling_power_coverage_pct"),
                    decoupling_halves=ar.get("decoupling_halves") or [],
                    workout_id=workouts_by_old_id.get(ar.get("workout_id")),
                    bike_id=bikes_by_old_id.get(ar.get("bike_id")),
                    shoe_id=shoes_by_old_id.get(ar.get("shoe_id")),
                )

                Lap.objects.bulk_create(
                    [
                        Lap(
                            activity=activity,
                            index=lap["index"],
                            duration=lap["duration"],
                            distance_km=lap["distance_km"],
                            avg_hr=lap.get("avg_hr"),
                            avg_power=lap.get("avg_power"),
                        )
                        for lap in entry.get("laps") or []
                    ]
                )

                # "durability" is embedded in the activity dict itself (ActivitySerializer's
                # own SerializerMethodField), not a sibling entry key like "laps"/"streams" -
                # see ActivitySerializer.get_durability.
                ActivityDurability.objects.bulk_create(
                    [
                        ActivityDurability(
                            activity=activity,
                            athlete_id=athlete_id,
                            sport=activity.sport,
                            basis="kj" if activity.sport == "bike" else "minutes",
                            threshold=row["threshold"],
                            window_s=row["window_s"],
                            power=row["power"],
                            start_offset_s=row["start_offset_s"],
                            activity_date=start_date.date(),
                        )
                        for row in ar.get("durability") or []
                    ]
                )

                records = _build_records(activity, start_date, entry.get("streams") or {})
                if records:
                    Record.objects.bulk_create(records, batch_size=5000)

                for tag_name in ar.get("tags") or []:
                    _attach_tag(activity, athlete_id, tag_name)

                activity_id_map[ar["id"]] = activity.id
                existing_by_key[key] = activity.id
                new_activity_ids.append(activity.id)
                if ar.get("parent_activity_id"):
                    deferred_links.append((activity.id, ar["parent_activity_id"], True))
                if ar.get("primary_activity_id"):
                    deferred_links.append((activity.id, ar["primary_activity_id"], False))
                counts["activities_imported"] += 1
            except Exception:
                logger.warning("Skipped activity import (old id %s)", ar.get("id"), exc_info=True)
                counts["items_skipped"] += 1
            progress.tick()


def _resolve_deferred_links(deferred_links: list[tuple[str, str, bool]], activity_id_map: dict[str, str]) -> None:
    for new_child_id, old_target_id, is_parent in deferred_links:
        new_target_id = activity_id_map.get(old_target_id)
        if not new_target_id:
            continue  # the referenced activity wasn't part of this import
        if is_parent:
            Activity.objects.filter(pk=new_child_id).update(parent_activity_id=new_target_id)
        else:
            Activity.objects.filter(pk=new_child_id).update(primary_activity_id=new_target_id)


def _read_gear_rows(rows: list[tuple]) -> list[tuple]:
    """Turns (bike_id, start_date, distance_km, moving_time, elapsed_seconds) query rows
    into the (bike_id, day, distance_km, time_seconds) tuples the gear aggregation works
    with - the import twin of backend_java's GearMileageService.rowStream."""
    return [
        (bike_id, start_date.date(), distance_km, gear_time_seconds(moving_time, elapsed_seconds))
        for bike_id, start_date, distance_km, moving_time, elapsed_seconds in rows
    ]


def _add_imported_gear_totals(athlete_id: str, new_activity_ids: list[str], new_components: list) -> None:
    # PR #707 review (finding 3): imported activities get their bike link at row creation,
    # bypassing the per-link deltas the PATCH/delete paths apply, so the same hours/ride
    # totals are added here in one aggregated pass - after _resolve_deferred_links, so an
    # activity the import marks as a duplicate (via a deferred primary link) is already
    # excluded by the query, exactly like delete-all's backout excludes it: import and
    # delete cancel to zero. Distance is deliberately not re-added - a bike's distance_km
    # arrives from the export already lifetime-summed, unlike hours/rides.
    # #690: components take the same ride contributions in the same aggregated, trailing
    # pass, so the import's up-front add mirrors what the incremental link paths would have
    # done (component totals must be applied after imported activities exist - this runs
    # last). Pre-existing components see only the imported rides (their pre-import rides
    # were already counted when they arrived); the run's new components backfill over ALL
    # visible rides in their windows instead - the import-path twin of the
    # create-with-past-fitted-date rule. The two sets are disjoint per component, so no
    # ride reaches the same component twice.
    # Mirrors backend_java's ImportReader.addImportedGearTotals. `pk__any` binds the ids as
    # one array (core/lookups.py), so an import of any size stays one parameter.
    if not new_activity_ids and not new_components:
        return
    imported_rows: list[tuple] = []
    if new_activity_ids:
        imported_rows = _read_gear_rows(
            list(
                Activity.objects.filter(
                    pk__any=new_activity_ids, bike_id__isnull=False, primary_activity__isnull=True
                ).values_list("bike_id", "start_date", "distance_km", "moving_time", "elapsed_seconds")
            )
        )
    bike_totals: dict[str, list] = defaultdict(lambda: [0.0, 0])  # [hours, rides]
    for bike_id, _day, _distance_km, time_seconds in imported_rows:
        totals = bike_totals[bike_id]
        totals[0] = round(totals[0] + round_hours(time_seconds), 2)
        totals[1] += 1
    for bike_id, (total_hours, total_rides) in bike_totals.items():
        add_bike_totals(bike_id, total_hours, total_rides)
    new_component_ids = {component.pk for component in new_components}
    pre_existing = [c for c in Component.objects.filter(athlete_id=athlete_id) if c.pk not in new_component_ids]
    add_component_totals(pre_existing, imported_rows)
    if new_components:
        all_rows = _read_gear_rows(
            list(
                Activity.objects.filter(
                    athlete_id=athlete_id, bike_id__isnull=False, primary_activity__isnull=True
                ).values_list("bike_id", "start_date", "distance_km", "moving_time", "elapsed_seconds")
            )
        )
        add_component_totals(new_components, all_rows)


def _import_courses(
    athlete_id: str,
    stored_path: str,
    activity_id_map: dict[str, str],
    course_id_map: dict[str, str],
    counts: dict,
    progress: _Progress,
) -> None:
    with _stream(stored_path) as gz:
        for course in ijson.items(gz, "courses.item", use_float=True):
            try:
                created = Course.objects.create(
                    athlete_id=athlete_id,
                    name=course["name"],
                    location_name=course.get("location_name") or "",
                    start_lat=course.get("start_lat"),
                    start_lng=course.get("start_lng"),
                    distance_km=course.get("distance_km"),
                    elevation_gain_m=course.get("elevation_gain_m"),
                    elevation_loss_m=course.get("elevation_loss_m"),
                    elevation_max_m=course.get("elevation_max_m"),
                    elevation_min_m=course.get("elevation_min_m"),
                    is_loop=course.get("is_loop") or False,
                    source=course.get("source") or "gpx",
                    source_activity_id=activity_id_map.get(course.get("source_activity_id")),
                    gpx_filename=course.get("gpx_filename") or "",
                    route_polyline=course.get("route_polyline") or [],
                    elevation_profile=course.get("elevation_profile") or [],
                    # An export from before sections existed has neither - the course then
                    # builds its series from the imported GPX or activity on first read.
                    elevation_quality=course.get("elevation_quality") or "",
                    elevation_series=course.get("elevation_series") or [],
                )
                if course.get("gpx_base64"):
                    raw = base64.b64decode(course["gpx_base64"])
                    created.gpx_file = default_storage.save(f"courses/{athlete_id}/{created.id}.gpx", ContentFile(raw))
                    created.save(update_fields=["gpx_file"])
                course_id_map[course["id"]] = created.id
                counts["courses_imported"] += 1
            except Exception:
                logger.warning("Skipped course import (old id %s)", course.get("id"), exc_info=True)
                counts["items_skipped"] += 1
            progress.tick()


def _import_races(
    athlete_id: str,
    stored_path: str,
    activity_id_map: dict[str, str],
    course_id_map: dict[str, str],
    race_id_map: dict[str, str],
    counts: dict,
    progress: _Progress,
) -> None:
    with _stream(stored_path) as gz:
        for race in ijson.items(gz, "races.item", use_float=True):
            try:
                created = Race.objects.create(
                    athlete_id=athlete_id,
                    name=race["name"],
                    date=race["date"],
                    sport=race.get("sport") or "",
                    priority=race.get("priority") or "A",
                    course_id=course_id_map.get(race.get("course_id")),
                    distance_km=race.get("distance_km"),
                    # parse_duration, not the raw "H:MM:SS"/"HH:MM:SS" string - both this and
                    # the Java backend's writer are lenient about the hour digit count on
                    # output, but DurationField's DB adapter expects an actual timedelta.
                    goal_time=parse_duration(race["goal_time"]) if race.get("goal_time") else None,
                    result_time=parse_duration(race["result_time"]) if race.get("result_time") else None,
                    target_power=race.get("target_power"),
                    activity_id=activity_id_map.get(race.get("activity_id")),
                    url=race.get("url"),
                    results_url=race.get("results_url"),
                    notes=race.get("notes") or "",
                )
                race_id_map[race["id"]] = created.id
                counts["races_imported"] += 1
            except Exception:
                logger.warning("Skipped race import (old id %s)", race.get("id"), exc_info=True)
                counts["items_skipped"] += 1
            progress.tick()


def _import_race_comments(athlete_id: str, stored_path: str, race_id_map: dict[str, str], counts: dict) -> None:
    # Single-level threading and the export writing oldest-first together guarantee a
    # top-level comment is always created before any reply to it, so one forward pass (no
    # deferred-link pass, unlike activities' parent/primary links) is enough to resolve
    # parent_id. author_id isn't carried over - an imported comment's original author may not
    # exist on the importing account at all (a coach account on a different system, say), so
    # every imported comment is attributed to the importing athlete, same as the rest of this
    # reader's "create brand-new rows" policy.
    comments_by_old_id: dict[str, str] = {}
    with _stream(stored_path) as gz:
        for comment in ijson.items(gz, "race_comments.item", use_float=True):
            race_id = race_id_map.get(comment.get("race_id"))
            if not race_id:
                counts["items_skipped"] += 1
                continue
            try:
                created = RaceComment.objects.create(
                    race_id=race_id,
                    author_id=athlete_id,
                    role=comment.get("role") or "athlete",
                    text=comment["text"],
                    week=comment.get("week"),
                    parent_id=comments_by_old_id.get(comment.get("parent_id")),
                )
                comments_by_old_id[comment["id"]] = created.id
                counts["race_comments_imported"] += 1
            except Exception:
                logger.warning("Skipped race comment import (old id %s)", comment.get("id"), exc_info=True)
                counts["items_skipped"] += 1


def _import_scheduled_workouts(
    athlete_id: str,
    stored_path: str,
    workouts_by_old_id: dict[str, str],
    activity_id_map: dict[str, str],
    counts: dict,
    progress: _Progress,
) -> None:
    with _stream(stored_path) as gz:
        for scheduled in ijson.items(gz, "scheduled_workouts.item", use_float=True):
            workout_id = workouts_by_old_id.get(scheduled.get("workout_id"))
            if not workout_id:
                counts["items_skipped"] += 1
                progress.tick()
                continue
            try:
                activity_id = activity_id_map.get(scheduled.get("activity_id"))
                # A MISSED original status has no direct equivalent worth reconstructing here -
                # it comes back "planned" (or "completed" if it had a matched activity), a
                # minor accepted gap matching the Java backend's ImportReader.
                ScheduledWorkout.objects.create(
                    workout_id=workout_id,
                    athlete_id=athlete_id,
                    date=scheduled["date"],
                    time_of_day=scheduled.get("time_of_day") or "",
                    status="completed" if activity_id else "planned",
                    activity_id=activity_id,
                    notes=scheduled.get("notes") or "",
                )
                counts["scheduled_workouts_imported"] += 1
            except Exception:
                logger.warning("Skipped scheduled workout import (old id %s)", scheduled.get("id"), exc_info=True)
                counts["items_skipped"] += 1
            progress.tick()


def _import_threshold_history(
    athlete_id: str, stored_path: str, activity_id_map: dict[str, str], counts: dict, progress: _Progress
) -> None:
    """Carries over the source athlete's own threshold-history ledger, re-linked to the newly-
    created activity ids - the *only* way an imported activity's own zones stay historically
    accurate now that there's no per-activity snapshot column to fall back to (see
    export_writer.py's _write_threshold_history). Deliberately does NOT run the windowed
    recompute (athletes/threshold_history.py::recompute_for_activity) against these activities
    or touch the importing athlete's own live profile/ledger - an imported activity's own zones
    should reflect what was actually true for that effort when it happened, not get re-derived
    against a possibly-unrelated athlete's current fitness. A file exported before this feature
    existed has no "threshold_history" section at all - those activities simply end up with no
    history entries (zones with no activity-scoped reference), same graceful degradation as any
    other schema-evolution gap in this reader.

    A row with no source_activity_id at all is a manually-entered value (see
    threshold_history.py::record_manual_value), not a malformed or unmapped reference - it
    imports with source_activity=None, same as it was on the source athlete. Only a row that
    *had* a source activity but whose id isn't in activity_id_map (that activity failed to
    import, or wasn't included in a sport-filtered export) is a genuinely dangling reference and
    gets skipped.
    """
    entries: list[ThresholdHistory] = []
    with _stream(stored_path) as gz:
        for row in ijson.items(gz, "threshold_history.item", use_float=True):
            raw_source_activity_id = row.get("source_activity_id")
            new_activity_id = activity_id_map.get(raw_source_activity_id) if raw_source_activity_id else None
            effective_from = parse_date(row["effective_from"]) if row.get("effective_from") else None
            if effective_from is None or (raw_source_activity_id and not new_activity_id):
                counts["items_skipped"] += 1
                progress.tick()
                continue
            # A file exported before current_from existed has no such key - effective_from is
            # the same non-regressing fallback the migration backfilled existing rows with.
            current_from = parse_date(row["current_from"]) if row.get("current_from") else effective_from
            # A file exported before `kind` existed has no such key - infer it the same way the
            # 0009 migration backfilled existing rows: a row with no source activity is manual,
            # otherwise measured. (Can't have been "decayed" - that kind doesn't exist yet either.)
            kind = row.get("kind") or ("manual" if not raw_source_activity_id else "measured")
            entries.append(
                ThresholdHistory(
                    athlete_id=athlete_id,
                    field=row["field"],
                    value_numeric=row.get("value_numeric"),
                    value_pace=row.get("value_pace") or "",
                    source_activity_id=new_activity_id,
                    effective_from=effective_from,
                    current_from=current_from,
                    kind=kind,
                )
            )
            counts["threshold_history_imported"] += 1
            progress.tick()
    ThresholdHistory.objects.bulk_create(entries, batch_size=500)


def _import_threshold_exclusions(
    athlete_id: str, stored_path: str, activity_id_map: dict[str, str], counts: dict
) -> None:
    """Issue #616: carries over the activities excluded from threshold detection (see
    export_writer.py's _write_threshold_exclusions), re-linked to the new activity ids. Like
    _import_threshold_history this writes the rows verbatim and rebuilds nothing - the imported
    ledger already reflects the exclusions, and these only keep it that way through a later
    rebuild. A row whose activity wasn't imported, or whose field isn't a threshold field, is
    skipped. ignore_conflicts=True so re-importing the athlete's own export (activity_id_map
    pointing at an existing, deduped activity that's already excluded) doesn't violate the
    (athlete, field, activity) uniqueness constraint. A file exported before this section
    existed has none, and imports with no exclusions."""
    valid_fields = {f for f, _ in THRESHOLD_FIELD_CHOICES}
    entries: list[ExcludedThresholdCandidate] = []
    with _stream(stored_path) as gz:
        for row in ijson.items(gz, "threshold_exclusions.item", use_float=True):
            new_activity_id = activity_id_map.get(row.get("activity_id"))
            if new_activity_id is None or row.get("field") not in valid_fields:
                counts["items_skipped"] += 1
                continue
            entries.append(
                ExcludedThresholdCandidate(athlete_id=athlete_id, field=row["field"], activity_id=new_activity_id)
            )
    ExcludedThresholdCandidate.objects.bulk_create(entries, batch_size=500, ignore_conflicts=True)


def _import_best_efforts(
    athlete_id: str, stored_path: str, activity_id_map: dict[str, str], counts: dict, progress: _Progress
) -> None:
    """Carries over the source athlete's own already-computed, already-capped best-effort rows
    verbatim (re-linked to the newly-created activity ids) - the only way an import gives a
    populated Best Efforts / Top Efforts screen without a post-import recompute (see
    export_writer.py's _write_best_efforts). A row whose activity wasn't part of this import
    (not included in a sport-filtered export, or its own import failed) is skipped - unlike
    threshold_history, there's no "manually entered, no source activity" case here, every
    BestEffort row always has one. ignore_conflicts=True so re-importing the same athlete's own
    already-existing data (activity_id_map pointing at an existing, deduped activity) doesn't
    violate the (athlete, kind, window, activity) uniqueness constraint."""
    entries: list[BestEffort] = []
    with _stream(stored_path) as gz:
        for row in ijson.items(gz, "best_efforts.item", use_float=True):
            new_activity_id = activity_id_map.get(row.get("activity_id"))
            date = parse_date(row["date"]) if row.get("date") else None
            if new_activity_id is None or date is None:
                counts["items_skipped"] += 1
                progress.tick()
                continue
            entries.append(
                BestEffort(
                    athlete_id=athlete_id,
                    kind=row["kind"],
                    window=row["window"],
                    value=row["value"],
                    unit=row["unit"],
                    date=date,
                    activity_id=new_activity_id,
                )
            )
            counts["best_efforts_imported"] += 1
            progress.tick()
    BestEffort.objects.bulk_create(entries, batch_size=500, ignore_conflicts=True)


def _import_profile(athlete_id: str, stored_path: str) -> None:
    """Applies the file's "profile" section (see export_writer.py's _write_profile) onto the
    *importing* athlete's own live profile fields - present only for a file exported with
    include_profile=True, absent (not null) otherwise, same optional-section handling as
    every other schema-evolution gap in this reader. Deliberately overwrites whatever the
    importing athlete already had set: the file only has this section at all because the
    exporting athlete explicitly opted in, so applying it is the whole point, not a surprise
    side effect of importing their training data (contrast _import_threshold_history, which
    never touches these same fields precisely because it *isn't* opt-in)."""
    with _stream(stored_path) as gz:
        profile = next(ijson.items(gz, "profile", use_float=True), None)
    if profile is None:
        return
    User.objects.filter(pk=athlete_id).update(
        age=profile.get("age"),
        weight_kg=profile.get("weight_kg"),
        ftp=profile.get("ftp"),
        critical_run_power=profile.get("critical_run_power"),
        threshold_pace=profile.get("threshold_pace") or "",
        lthr=profile.get("lthr"),
        max_hr=profile.get("max_hr"),
        resting_hr=profile.get("resting_hr"),
    )


def _import_zones(athlete_id: str, stored_path: str) -> None:
    """Applies the file's "zones" section (see export_writer.py's _write_zones) - replaces
    (not merges) the importing athlete's own ZoneSet row for each type present in the file,
    same overwrite-on-purpose reasoning as _import_profile. A type missing from the file (the
    exporting athlete never opened the Zones editor for it) leaves that type's existing row,
    if any, untouched."""
    with _stream(stored_path) as gz:
        for entry in ijson.items(gz, "zones.item", use_float=True):
            zone_type = entry.get("type")
            if zone_type not in dict(ZONE_TYPE_CHOICES):
                continue
            ZoneSet.objects.update_or_create(
                athlete_id=athlete_id, type=zone_type, defaults={"zones": entry.get("zones") or []}
            )


def read_import(
    athlete_id: str,
    stored_path: str,
    on_step: OnStep | None = None,
    on_total: OnTotal | None = None,
    on_progress: OnProgress | None = None,
) -> dict[str, int]:
    """`on_step` (if given) is called once per section, right as it starts - see
    ImportJob.current_step (models.py's DATA_TRANSFER_STEPS) for the fixed 7-step order this
    walks through, same as export_writer.write_export's on_step. `on_total`/`on_progress` (if
    given) turn that into a fine-grained item-level progress bar *scoped to the current
    section*, mirroring write_export's: `on_total` fires once per section, right after on_step,
    with that section's own count read from the file's own "counts" metadata block (_read_counts)
    - a file exported before that field existed has no "counts" key, in which case on_total is
    simply never called. `on_progress` fires with a running count *reset to 0 at the start of
    each section* as each item in it is processed (imported or skipped - either way the reader
    has moved past it), throttled (see _Progress). "equipment" covers bikes+shoes+components
    combined (one section/one on_step call), so its total is the sum of those three."""
    counts = dict.fromkeys(COUNT_KEYS, 0)
    bikes_by_old_id: dict[str, str] = {}
    shoes_by_old_id: dict[str, str] = {}
    workouts_by_old_id: dict[str, str] = {}
    activity_id_map: dict[str, str] = {}
    course_id_map: dict[str, str] = {}
    race_id_map: dict[str, str] = {}
    deferred_links: list[tuple[str, str, bool]] = []
    new_activity_ids: list[str] = []
    # Components this run creates - the final totals pass backfills their counters from the
    # rides inside their windows (see _add_imported_gear_totals).
    new_components: list[Component] = []
    file_counts = _read_counts(stored_path) if on_total else None

    def start_section(step: str, total_key: str | None) -> "_Progress":
        if on_step:
            on_step(step)
        if on_total and file_counts is not None:
            total = (
                file_counts["bikes"] + file_counts["shoes"] + file_counts["components"]
                if total_key is None
                # .get(..., 0), not [...]: a file exported before the "threshold_history"
                # section existed has a "counts" block without that key.
                else file_counts.get(total_key, 0)
            )
            on_total(total)
        return _Progress(on_progress)

    progress = start_section("equipment", None)
    _import_equipment(athlete_id, stored_path, bikes_by_old_id, shoes_by_old_id, counts, progress, new_components)
    progress.flush()

    progress = start_section("workouts", "workouts")
    _import_workouts(athlete_id, stored_path, workouts_by_old_id, counts, progress)
    progress.flush()

    progress = start_section("activities", "activities")
    _import_activities(
        athlete_id,
        stored_path,
        workouts_by_old_id,
        bikes_by_old_id,
        shoes_by_old_id,
        activity_id_map,
        deferred_links,
        new_activity_ids,
        counts,
        progress,
    )
    progress.flush()

    progress = start_section("courses", "courses")
    _import_courses(athlete_id, stored_path, activity_id_map, course_id_map, counts, progress)
    progress.flush()

    progress = start_section("races", "races")
    _import_races(athlete_id, stored_path, activity_id_map, course_id_map, race_id_map, counts, progress)
    progress.flush()
    _import_race_comments(athlete_id, stored_path, race_id_map, counts)

    progress = start_section("scheduled_workouts", "scheduled_workouts")
    _import_scheduled_workouts(athlete_id, stored_path, workouts_by_old_id, activity_id_map, counts, progress)
    progress.flush()
    _resolve_deferred_links(deferred_links, activity_id_map)
    _add_imported_gear_totals(athlete_id, new_activity_ids, new_components)

    progress = start_section("threshold_history", "threshold_history")
    _import_threshold_history(athlete_id, stored_path, activity_id_map, counts, progress)
    progress.flush()
    _import_threshold_exclusions(athlete_id, stored_path, activity_id_map, counts)
    threshold_suggestions.invalidate(athlete_id)

    progress = start_section("best_efforts", "best_efforts")
    _import_best_efforts(athlete_id, stored_path, activity_id_map, counts, progress)
    progress.flush()

    # No on_step/progress of its own - at most 9 scalar fields + 4 zone-set rows, not worth a
    # progress bar, and absent entirely (not just empty) from a file exported without
    # include_profile=True, so this is a no-op for every export taken before this feature.
    _import_profile(athlete_id, stored_path)
    _import_zones(athlete_id, stored_path)

    return counts
