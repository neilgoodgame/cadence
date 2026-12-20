"""Streams one athlete's full data export to a gzip file on local disk.

The JSON shape here is a deliberate mirror of the Java backend's ExportWriter
(backend_java/src/main/java/com/cadence/api/export/ExportWriter.java) - same top-level
keys, same nesting, same field names - so a file exported from either backend can be
imported into the other. See import_reader.py for the read side of that contract.

Unlike Java (which had to guard against Hibernate's persistence context pinning every
loaded entity in memory - see ExportWriter's Javadoc), Django's ORM has no equivalent
identity map, so there's no analogous per-activity "clear the session" step needed here.
The one thing this still has to get right is not materializing a huge activity's whole
Record queryset at once - see _build_streams' use of .iterator().
"""

import base64
import gzip
import json
import os
from collections.abc import Callable
from typing import Any

from django.core.files.storage import default_storage
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Q
from django.utils import timezone

from accounts.models import User
from activities.models import Activity, BestEffort, Lap, Record
from activities.serializers import ActivitySerializer, LapSerializer
from athletes.models import ZoneSet
from courses.elevation import climbs_for
from courses.models import Course
from gear.models import Bike, Component, Shoe
from gear.serializers import BikeSerializer, ComponentSerializer, ShoeSerializer
from races.models import Race, RaceComment
from races.serializers import RaceSerializer
from scheduling.models import ScheduledWorkout
from scheduling.serializers import ScheduledWorkoutSerializer
from workouts.models import Workout
from workouts.serializers import WorkoutDetailSerializer

OnStep = Callable[[str], None]
OnTotal = Callable[[int], None]
OnProgress = Callable[[int], None]

# Persisting after every single item would mean one DB write per row in a multi-thousand-
# activity export - throttle to every 20 items (still gives a smooth-looking bar).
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


# Same 12 scalar fields (in the same order) as the Java backend's StreamService.SCALAR_FIELDS -
# always present, filled with None wherever the source data lacks that channel.
STREAM_FIELDS = [
    "time",
    "power",
    "heartrate",
    "cadence",
    "altitude",
    "distance",
    "speed",
    "air_temp",
    "humidity",
    "core_temp",
    "skin_temp",
    "heat_strain",
]
_RECORD_ATTR = {
    "time": "t",
    "power": "power",
    "heartrate": "heartrate",
    "cadence": "cadence",
    "altitude": "altitude",
    "distance": "distance_km",
    "speed": "speed",
    "air_temp": "air_temp",
    "humidity": "humidity",
    "core_temp": "core_temp",
    "skin_temp": "skin_temp",
    "heat_strain": "heat_strain",
}


def _dump(value: Any) -> bytes:
    return json.dumps(value, cls=DjangoJSONEncoder).encode("utf-8")


def _write_array(gz: gzip.GzipFile, items: Any, progress: "_Progress | None" = None) -> None:
    gz.write(b"[")
    first = True
    for item in items:
        if not first:
            gz.write(b",")
        first = False
        gz.write(_dump(item))
        if progress:
            progress.tick()
    gz.write(b"]")


def _build_streams(activity: Activity) -> dict:
    fields: dict[str, list] = {name: [] for name in STREAM_FIELDS}
    latlng: list[list[float]] = []
    for record in Record.objects.filter(activity=activity).iterator(chunk_size=2000):
        for field_name, attr in _RECORD_ATTR.items():
            fields[field_name].append(getattr(record, attr))
        if activity.has_gps and record.lat is not None and record.lng is not None:
            latlng.append([record.lat, record.lng])
    if activity.has_gps:
        fields["latlng"] = latlng
    return {"object": "streams", "resolution": "high", "fields": fields}


def _bikes_qs(athlete_id: str):
    return Bike.objects.filter(athlete_id=athlete_id)


def _shoes_qs(athlete_id: str):
    # Active gear only, matching the Java backend's export scope.
    return Shoe.objects.filter(athlete_id=athlete_id, retired=False)


def _components_qs(athlete_id: str):
    # #690: components are athlete-owned now - every component of the athlete exports,
    # fitted or not (the old chain walked bikes and skipped unfitted parts).
    return Component.objects.filter(athlete_id=athlete_id)


def _workouts_qs(athlete_id: str, sport: str | None):
    qs = Workout.objects.filter(created_by_id=athlete_id)
    if sport:
        qs = qs.filter(sport=sport)
    return qs


def _activities_qs(athlete_id: str, sport: str | None):
    # A multisport parent's own sport is "multisport", not e.g. "bike", so filtering here
    # naturally excludes multisport parents while still including matching individual legs -
    # no special-case code needed (same reasoning as the Java backend's ExportWriter).
    qs = Activity.objects.filter(athlete_id=athlete_id).order_by("start_date")
    if sport:
        qs = qs.filter(sport=sport)
    return qs


def _races_qs(athlete_id: str, sport: str | None):
    qs = Race.objects.filter(athlete_id=athlete_id).select_related("activity").order_by("date")
    if sport:
        # A race's own sport can be blank even when it's linked to an activity - linking to
        # an *existing* race (as opposed to "mark this activity as a race", which sets sport
        # at creation) never backfills it. Fall back to the linked activity's sport so a
        # sport-scoped export doesn't silently drop these. A race with no sport recorded and
        # no linked activity to infer one from is still excluded under a filter - ambiguous
        # otherwise (matches the Java backend).
        qs = qs.filter(Q(sport=sport) | Q(sport="", activity__sport=sport))
    return qs


def _courses_qs(athlete_id: str):
    # No sport field of its own to filter by - exported in full regardless of the export's
    # sport filter, same reasoning as equipment.
    return Course.objects.filter(athlete_id=athlete_id)


def _race_comments_qs(athlete_id: str):
    return RaceComment.objects.filter(race__athlete_id=athlete_id).order_by("created_at")


def _scheduled_workouts_qs(athlete_id: str, sport: str | None):
    qs = ScheduledWorkout.objects.filter(athlete_id=athlete_id).order_by("date")
    if sport:
        qs = qs.filter(workout__sport=sport)
    return qs


def _counts(athlete_id: str, sport: str | None) -> dict:
    """Cheap upfront .count() queries (no row materialization) for the "counts" metadata block
    at the top of the file - the same filtered scope each _write_X function below uses, built
    from the same querysets so the two can never drift apart."""
    return {
        "activities": _activities_qs(athlete_id, sport).count(),
        "courses": _courses_qs(athlete_id).count(),
        "races": _races_qs(athlete_id, sport).count(),
        "workouts": _workouts_qs(athlete_id, sport).count(),
        "scheduled_workouts": _scheduled_workouts_qs(athlete_id, sport).count(),
        "threshold_history": _threshold_history_qs(athlete_id, sport).count(),
        "best_efforts": _best_efforts_qs(athlete_id, sport).count(),
        # Equipment is always exported in full, regardless of the sport filter - it's small,
        # and shoes have no sport of their own to filter by.
        "bikes": _bikes_qs(athlete_id).count(),
        "shoes": _shoes_qs(athlete_id).count(),
        "components": _components_qs(athlete_id).count(),
    }


def _write_equipment(gz: gzip.GzipFile, athlete_id: str, progress: "_Progress | None" = None) -> None:
    gz.write(b'{"bikes":')
    _write_array(gz, (BikeSerializer(b).data for b in _bikes_qs(athlete_id)), progress)

    gz.write(b',"shoes":')
    shoes = _shoes_qs(athlete_id).select_related("shoe_model_version__shoe_model")
    _write_array(gz, (ShoeSerializer(s).data for s in shoes), progress)

    gz.write(b',"components":')
    _write_array(gz, (ComponentSerializer(c).data for c in _components_qs(athlete_id)), progress)
    gz.write(b"}")


def _write_workouts(gz: gzip.GzipFile, athlete_id: str, sport: str | None, progress: "_Progress | None" = None) -> None:
    qs = _workouts_qs(athlete_id, sport).prefetch_related("steps")
    _write_array(gz, (WorkoutDetailSerializer(w).data for w in qs), progress)


# threshold_history (ActivitySerializer's computed field - which ThresholdHistory entries this
# activity is the source of) is deliberately stripped from the per-activity payload: it's
# re-derivable from the top-level "threshold_history" section's own source_activity_id links, so
# embedding it here too would just be duplicated data.
_TRANSIENT_ACTIVITY_FIELDS = ("threshold_history",)


def _write_activities(
    gz: gzip.GzipFile, athlete_id: str, sport: str | None, progress: "_Progress | None" = None
) -> None:
    gz.write(b"[")
    first = True
    for activity in _activities_qs(athlete_id, sport).iterator(chunk_size=200):
        if not first:
            gz.write(b",")
        first = False
        activity_data = ActivitySerializer(activity).data
        for field in _TRANSIENT_ACTIVITY_FIELDS:
            activity_data.pop(field, None)
        entry = {
            "activity": activity_data,
            "laps": LapSerializer(Lap.objects.filter(activity=activity), many=True).data,
            "streams": _build_streams(activity),
        }
        gz.write(_dump(entry))
        if progress:
            progress.tick()
    gz.write(b"]")


_SPORT_FOR_THRESHOLD_FIELD = {"ftp": "bike", "critical_run_power": "run", "threshold_pace": "run"}


def _threshold_history_qs(athlete_id: str, sport: str | None):
    from athletes.models import ThresholdHistory

    qs = ThresholdHistory.objects.filter(athlete_id=athlete_id).order_by("effective_from")
    if sport:
        fields = [f for f, s in _SPORT_FOR_THRESHOLD_FIELD.items() if s == sport]
        qs = qs.filter(field__in=fields)
    return qs


def _threshold_exclusions_qs(athlete_id: str, sport: str | None):
    from athletes.models import ExcludedThresholdCandidate

    # Filtered on the activity's own sport, like _best_efforts_qs, so a sport-scoped export never
    # names an activity it doesn't contain (an exclusion's field always matches its sport anyway).
    qs = ExcludedThresholdCandidate.objects.filter(athlete_id=athlete_id).order_by("field", "activity_id")
    if sport:
        qs = qs.filter(activity__sport=sport)
    return qs


def _best_efforts_qs(athlete_id: str, sport: str | None):
    # Filtered on the linked activity's own sport, not the kind's cycling_*/running_* prefix -
    # keeps this exactly in sync with which activities a sport-scoped export actually includes,
    # so a filtered export never references an activity_id that isn't also in this same file.
    qs = BestEffort.objects.filter(athlete_id=athlete_id).order_by("kind", "window", "-value")
    if sport:
        qs = qs.filter(activity__sport=sport)
    return qs


def _write_threshold_history(
    gz: gzip.GzipFile, athlete_id: str, sport: str | None, progress: "_Progress | None" = None
) -> None:
    entries = (
        {
            "field": entry.field,
            "value_numeric": entry.value_numeric,
            "value_pace": entry.value_pace,
            "source_activity_id": entry.source_activity_id,
            "effective_from": entry.effective_from,
            "current_from": entry.current_from,
            "kind": entry.kind,
        }
        for entry in _threshold_history_qs(athlete_id, sport)
    )
    _write_array(gz, entries, progress)


def _write_threshold_exclusions(gz: gzip.GzipFile, athlete_id: str, sport: str | None) -> None:
    # Issue #616: the activities the athlete excluded from threshold detection, per field. Without
    # these an import would bring a known-bad anchor back the next time the ledger is rebuilt.
    # set_by isn't exported - it names a user on the exporting system - and an import leaves it
    # null. Written inside the "threshold_history" step, like race_comments inside "races": an
    # athlete has a handful at most, not worth a progress-bar section of its own.
    entries = ({"field": e.field, "activity_id": e.activity_id} for e in _threshold_exclusions_qs(athlete_id, sport))
    _write_array(gz, entries)


def _write_best_efforts(
    gz: gzip.GzipFile, athlete_id: str, sport: str | None, progress: "_Progress | None" = None
) -> None:
    # Carries over the athlete's own already-computed, already-capped (per best_effort_top_n)
    # best-effort rows verbatim - an import_reader.py reader just bulk_creates these with the
    # activity_id remapped, same as _import_threshold_history, so a straight export/import round
    # trip needs no post-import recompute to show a populated Best Efforts / Top Efforts screen.
    entries = (
        {
            "kind": be.kind,
            "window": be.window,
            "value": be.value,
            "unit": be.unit,
            "date": be.date,
            "activity_id": be.activity_id,
        }
        for be in _best_efforts_qs(athlete_id, sport)
    )
    _write_array(gz, entries, progress)


def _write_profile(gz: gzip.GzipFile, athlete) -> None:
    # Plain profile settings, not training data - opt-in only (see write_export's
    # include_profile param), since importing this into an athlete who already has their own
    # real profile values set would silently clobber them. threshold_pace is "" (never null)
    # on the model - normalized to None here so an athlete with no value set round-trips the
    # same way every other unset field here does.
    gz.write(
        _dump(
            {
                "age": athlete.age,
                "weight_kg": athlete.weight_kg,
                "ftp": athlete.ftp,
                "critical_run_power": athlete.critical_run_power,
                "threshold_pace": athlete.threshold_pace or None,
                "lthr": athlete.lthr,
                "max_hr": athlete.max_hr,
                "resting_hr": athlete.resting_hr,
            }
        )
    )


def _write_zones(gz: gzip.GzipFile, athlete_id: str) -> None:
    # Only whatever ZoneSet rows actually exist - a type the athlete never opened the Zones
    # editor for simply isn't in the file, same graceful-gap handling as every other optional
    # section here. No progress section of its own - at most 4 rows, not worth a progress bar.
    _write_array(
        gz,
        ({"type": zs.type, "zones": zs.zones} for zs in ZoneSet.objects.filter(athlete_id=athlete_id).order_by("type")),
    )


def _course_export_dict(course: Course) -> dict[str, Any]:
    # gpx_file is a default_storage path (see courses.models.Course), not a DB blob - the
    # original upload is read and base64-embedded here so the export is self-contained.
    # Dropped (null) for a course with no original file, e.g. source=activity.
    gpx_base64 = None
    if course.gpx_file and default_storage.exists(course.gpx_file):
        with default_storage.open(course.gpx_file, "rb") as f:
            gpx_base64 = base64.b64encode(f.read()).decode("ascii")
    return {
        "id": course.id,
        "name": course.name,
        "location_name": course.location_name,
        "start_lat": course.start_lat,
        "start_lng": course.start_lng,
        "distance_km": course.distance_km,
        "elevation_gain_m": course.elevation_gain_m,
        "elevation_loss_m": course.elevation_loss_m,
        "elevation_max_m": course.elevation_max_m,
        "elevation_min_m": course.elevation_min_m,
        "is_loop": course.is_loop,
        "source": course.source,
        "source_activity_id": course.source_activity_id,
        "gpx_filename": course.gpx_filename,
        "gpx_base64": gpx_base64,
        "route_polyline": course.route_polyline,
        "elevation_profile": course.elevation_profile,
        # Calculated with the athlete's settings at export time - kept for readers of older
        # exports; an import rebuilds climbs from elevation_series instead.
        "climbs": climbs_for(course),
        "elevation_quality": course.elevation_quality,
        "elevation_series": course.elevation_series,
        "created_at": course.created_at,
    }


def _write_courses(gz: gzip.GzipFile, athlete_id: str, progress: "_Progress | None" = None) -> None:
    _write_array(gz, (_course_export_dict(c) for c in _courses_qs(athlete_id)), progress)


def _write_races(gz: gzip.GzipFile, athlete_id: str, sport: str | None, progress: "_Progress | None" = None) -> None:
    _write_array(gz, (RaceSerializer(r).data for r in _races_qs(athlete_id, sport)), progress)


def _write_race_comments(gz: gzip.GzipFile, athlete_id: str) -> None:
    # Written inside the "races" step (no separate on_step/progress total of its own) - a
    # race's handful of comments isn't worth a dedicated progress-bar section.
    _write_array(
        gz,
        (
            {
                "id": c.id,
                "race_id": c.race_id,
                "role": c.role,
                "text": c.text,
                "week": c.week,
                "parent_id": c.parent_id,
                "created_at": c.created_at,
            }
            for c in _race_comments_qs(athlete_id)
        ),
    )


def _write_scheduled_workouts(
    gz: gzip.GzipFile, athlete_id: str, sport: str | None, progress: "_Progress | None" = None
) -> None:
    _write_array(gz, (ScheduledWorkoutSerializer(s).data for s in _scheduled_workouts_qs(athlete_id, sport)), progress)


def _ensure_parent_dir(relative_path: str) -> str:
    full_path = default_storage.path(relative_path)
    os.makedirs(os.path.dirname(full_path), exist_ok=True)
    return full_path


def write_export(
    athlete_id: str,
    sport: str | None,
    relative_path: str,
    include_profile: bool = False,
    on_step: OnStep | None = None,
    on_total: OnTotal | None = None,
    on_progress: OnProgress | None = None,
) -> int:
    """Writes the gzip file to local disk (via default_storage's path resolution - this
    project's MEDIA_ROOT is local disk, which is what makes true incremental streaming
    writes possible; see the module docstring). Returns the file size in bytes.

    `include_profile` adds two more top-level sections - "profile" (age/weight/ftp/
    critical_run_power/threshold_pace/lthr/max_hr/resting_hr, the athlete's own live profile
    settings) and "zones" (whatever ZoneSet rows exist) - both omitted entirely (not written
    as null) when False, the default. Opt-in because, unlike every other section here, these
    are the *importing* athlete's own account settings, not portable training-history data -
    silently overwriting an existing athlete's real profile on import would be a correctness
    bug, not a feature (see import_reader.py's _import_profile/_import_zones).

    Field order matches Java's ExportWriter.write for every section Java has implemented so
    far: generated_at/athlete_id/counts first (counts is a handful of cheap .count() queries,
    computed upfront so a reader can see what the file contains without having to fully parse
    it), then equipment and workouts (which activities reference) before activities, activities
    before courses and races (both of which can reference an activity) and scheduled_workouts -
    dependency order, in case any consumer relies on it. "courses" and "race_comments" are new
    in this Python backend (the Races feature's courses/comments additions) and don't exist yet
    in Java's ExportWriter - a session porting that parity work needs to add them in the same
    position (courses before races, race_comments right after races) to keep the two file
    formats compatible. `on_step` (if given) is called once per section, right as it starts.
    `on_total`/`on_progress` (if
    given) turn that into a fine-grained item-level progress bar *scoped to the current
    section* - e.g. while `on_step` is "activities", `on_total`/`on_progress` report "how many
    of this athlete's activities have been written", not a blended count across every kind of
    data. `on_total` fires once per section, right after `on_step`, with that section's own
    count from counts.py's .count() queries (the same ones the "counts" file field already
    computes - so this is free, no second query); `on_progress` fires with a running count
    *reset to 0 at the start of each section* as each item in it is written, throttled (see
    _Progress) so a multi-thousand-row export doesn't turn into a DB write per row. "equipment"
    covers bikes+shoes+components combined (they're one section/one on_step call), so its total
    is the sum of those three.
    """
    full_path = _ensure_parent_dir(relative_path)
    with gzip.GzipFile(full_path, mode="wb") as gz:
        gz.write(b'{"generated_at":')
        gz.write(_dump(timezone.now().isoformat().replace("+00:00", "Z")))
        gz.write(b',"athlete_id":')
        gz.write(_dump(athlete_id))
        counts = _counts(athlete_id, sport)
        gz.write(b',"counts":')
        gz.write(_dump(counts))

        def start_section(step: str, total: int) -> "_Progress":
            if on_step:
                on_step(step)
            if on_total:
                on_total(total)
            return _Progress(on_progress)

        progress = start_section("equipment", counts["bikes"] + counts["shoes"] + counts["components"])
        gz.write(b',"equipment":')
        _write_equipment(gz, athlete_id, progress)
        progress.flush()

        progress = start_section("workouts", counts["workouts"])
        gz.write(b',"workouts":')
        _write_workouts(gz, athlete_id, sport, progress)
        progress.flush()

        progress = start_section("activities", counts["activities"])
        gz.write(b',"activities":')
        _write_activities(gz, athlete_id, sport, progress)
        progress.flush()

        progress = start_section("courses", counts["courses"])
        gz.write(b',"courses":')
        _write_courses(gz, athlete_id, progress)
        progress.flush()

        progress = start_section("races", counts["races"])
        gz.write(b',"races":')
        _write_races(gz, athlete_id, sport, progress)
        progress.flush()
        gz.write(b',"race_comments":')
        _write_race_comments(gz, athlete_id)

        progress = start_section("scheduled_workouts", counts["scheduled_workouts"])
        gz.write(b',"scheduled_workouts":')
        _write_scheduled_workouts(gz, athlete_id, sport, progress)
        progress.flush()

        progress = start_section("threshold_history", counts["threshold_history"])
        gz.write(b',"threshold_history":')
        _write_threshold_history(gz, athlete_id, sport, progress)
        progress.flush()
        gz.write(b',"threshold_exclusions":')
        _write_threshold_exclusions(gz, athlete_id, sport)

        progress = start_section("best_efforts", counts["best_efforts"])
        gz.write(b',"best_efforts":')
        _write_best_efforts(gz, athlete_id, sport, progress)
        progress.flush()

        if include_profile:
            athlete = User.objects.get(pk=athlete_id)
            gz.write(b',"profile":')
            _write_profile(gz, athlete)
            gz.write(b',"zones":')
            _write_zones(gz, athlete_id)

        gz.write(b"}")
    return os.path.getsize(full_path)
