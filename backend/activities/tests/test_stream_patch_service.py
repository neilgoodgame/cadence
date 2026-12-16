"""Issue #540 (phase 6): stream_patch_service.patch_stream/unpatch_stream - the write side of
GET .../streams/flags. Integration-style (real Activity/Record/ActivitySource rows), same as
test_activity_source_service.py. Mirrors backend_java's StreamPatchServiceIntegrationTest."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.exceptions import ValidationError

from accounts.models import User
from core.exceptions import ConflictError, UnprocessableEntityError

from .. import activity_source_service, stream_patch_service
from ..models import Record, StreamPatch
from .helpers import _make_activity


class StreamPatchServiceTests(TestCase):
    def setUp(self):
        self.start = datetime(2026, 6, 1, 18, 0, 0, tzinfo=UTC)

    def _athlete(self, email):
        return User.objects.create_user(email=email, password="x", name="Athlete")

    def _activity(self, athlete, device, **kwargs):
        return _make_activity(athlete, sport="run", start_date=self.start, moving_time=600, device=device, **kwargs)

    def _add_records_with(self, activity, count, **field_fns):
        for t in range(count):
            Record.objects.create(
                activity=activity,
                t=t,
                ts=activity.start_date + timedelta(seconds=t),
                **{field: fn(t) for field, fn in field_fns.items()},
            )

    def _add_constant(self, activity, count, field, value):
        self._add_records_with(activity, count, **{field: lambda t, v=value: v})

    def _target_and_attached_power_source(self, athlete_suffix):
        athlete = self._athlete(f"patch-{athlete_suffix}@example.cc")
        target = self._activity(athlete, "Edge 530", name="Target")
        source = self._activity(athlete, "Favero Assioma", name="Source")
        self._add_records_with(target, 10, power=lambda t: 0 if t in (4, 5) else 200)
        self._add_constant(source, 10, "power", 220)
        attach = activity_source_service.attach_stream(target.id, source.id, "power", offset_seconds=0, preview=False)
        return target, attach

    def test_patch_applies_explicit_segments_and_creates_an_audit_row(self):
        target, attach = self._target_and_attached_power_source("explicit-commit")

        result = stream_patch_service.patch_stream(
            target.id, "power", attach.source_id, segments=[(4, 5)], preview=False
        )

        self.assertIsNotNone(result.patch_id)
        self.assertEqual(result.segments, [(4, 5)])
        self.assertIsNone(result.detected_kind)

        values_by_t = {r.t: r.power for r in target.records.order_by("t")}
        self.assertEqual(values_by_t[4], 220)
        self.assertEqual(values_by_t[5], 220)
        self.assertEqual(values_by_t[3], 200)  # untouched - outside the patched segment

        patch = StreamPatch.objects.get(pk=result.patch_id)
        self.assertEqual(patch.field, "power")
        self.assertEqual(patch.from_source_id, attach.source_id)
        self.assertEqual(patch.segments, [[4, 5]])
        self.assertEqual(patch.previous_values, {"4": 0, "5": 0})
        self.assertIsNone(patch.undone_at)

    def test_patch_preview_writes_nothing(self):
        target, attach = self._target_and_attached_power_source("preview")

        result = stream_patch_service.patch_stream(
            target.id, "power", attach.source_id, segments=[(4, 5)], preview=True
        )

        self.assertIsNone(result.patch_id)
        self.assertEqual(StreamPatch.objects.count(), 0)
        values_by_t = {r.t: r.power for r in target.records.order_by("t")}
        self.assertEqual(values_by_t[4], 0)
        self.assertEqual(values_by_t[5], 0)

    def test_patch_with_flagged_segments_uses_live_detection_and_records_detected_kind(self):
        target, attach = self._target_and_attached_power_source("flagged")

        result = stream_patch_service.patch_stream(
            target.id,
            "power",
            attach.source_id,
            segments="flagged",
            kind="contact_loss",
            reference=attach.source_id,
            preview=False,
        )

        self.assertEqual(result.segments, [(4, 5)])
        self.assertEqual(result.detected_kind, "contact_loss")
        patch = StreamPatch.objects.get(pk=result.patch_id)
        self.assertEqual(patch.detected_kind, "contact_loss")

    def test_an_overlapping_patch_is_rejected_then_accepted_after_unpatch(self):
        target, attach = self._target_and_attached_power_source("overlap")
        first = stream_patch_service.patch_stream(
            target.id, "power", attach.source_id, segments=[(4, 5)], preview=False
        )

        with self.assertRaises(ConflictError):
            stream_patch_service.patch_stream(target.id, "power", attach.source_id, segments=[(5, 6)], preview=False)

        stream_patch_service.unpatch_stream(target.id, first.patch_id)

        second = stream_patch_service.patch_stream(
            target.id, "power", attach.source_id, segments=[(5, 6)], preview=False
        )
        self.assertIsNotNone(second.patch_id)

    def test_explicit_segments_over_the_sanity_cap_are_rejected(self):
        target, attach = self._target_and_attached_power_source("too-big")

        with self.assertRaises(ValidationError):
            stream_patch_service.patch_stream(target.id, "power", attach.source_id, segments=[(0, 4000)], preview=False)

    def test_unpatch_restores_previous_values_and_marks_undone(self):
        target, attach = self._target_and_attached_power_source("unpatch")
        applied = stream_patch_service.patch_stream(
            target.id, "power", attach.source_id, segments=[(4, 5)], preview=False
        )

        patch = stream_patch_service.unpatch_stream(target.id, applied.patch_id)

        self.assertIsNotNone(patch.undone_at)
        values_by_t = {r.t: r.power for r in target.records.order_by("t")}
        self.assertEqual(values_by_t[4], 0)
        self.assertEqual(values_by_t[5], 0)

    def test_unpatch_is_ambiguous_without_patch_id_when_more_than_one_active(self):
        target, attach = self._target_and_attached_power_source("ambiguous")
        stream_patch_service.patch_stream(target.id, "power", attach.source_id, segments=[(4, 4)], preview=False)
        stream_patch_service.patch_stream(target.id, "power", attach.source_id, segments=[(5, 5)], preview=False)

        with self.assertRaises(UnprocessableEntityError):
            stream_patch_service.unpatch_stream(target.id)

    def test_unpatch_with_an_unknown_patch_id_errors(self):
        target, _attach = self._target_and_attached_power_source("unknown-id")

        with self.assertRaises(UnprocessableEntityError):
            stream_patch_service.unpatch_stream(target.id, "pat_doesnotexist")

    def test_patch_never_writes_a_null_over_a_value(self):
        athlete = self._athlete("patch-keep-original@example.cc")
        target = self._activity(athlete, "Edge 530", name="Target")
        source = self._activity(athlete, "Favero Assioma", name="Source")
        self._add_records_with(target, 10, power=lambda t: 200)
        self._add_records_with(source, 10, power=lambda t: None if t == 5 else 220)
        attach = activity_source_service.attach_stream(target.id, source.id, "power", offset_seconds=0, preview=False)

        stream_patch_service.patch_stream(target.id, "power", attach.source_id, segments=[(4, 5)], preview=False)

        values_by_t = {r.t: r.power for r in target.records.order_by("t")}
        self.assertEqual((values_by_t[4], values_by_t[5]), (220, 200))

    def test_flagged_patch_with_a_reference_skips_unconfirmed_segments(self):
        athlete = self._athlete("patch-unconfirmed@example.cc")
        target = self._activity(athlete, "Epix", name="Target")
        source = self._activity(athlete, "Tickr", name="Source")
        self._add_records_with(target, 60, heartrate=lambda t: 160, cadence=lambda t: 80)
        # Reference covers under half of the locked stretch, so the segment stays unconfirmed.
        self._add_records_with(source, 60, heartrate=lambda t: 120 if t < 10 else None)
        attach = activity_source_service.attach_stream(
            target.id, source.id, "heartrate", offset_seconds=0, preview=False, source_kind="strap"
        )

        result = stream_patch_service.patch_stream(
            target.id,
            "heartrate",
            attach.source_id,
            segments="flagged",
            kind="cadence_lock",
            reference=attach.source_id,
            preview=False,
        )

        self.assertEqual((result.segments, result.patch_id), ([], None))
        self.assertEqual(StreamPatch.objects.count(), 0)

    def test_flagged_cadence_lock_segments_are_still_capped(self):
        """Code review finding: segments="flagged" skipped the sanity cap entirely on the theory
        that a detector's own run-length cap already bounds it - true for contact_loss's two
        detectors, but cadence_lock_detection's merged runs have no length cap of their own, so a
        long-running lock episode could otherwise patch an unbounded span. The cap is now applied
        to the resolved segments regardless of path; lower it here so a realistic (60s) cadence
        lock run is enough to exceed it without building a multi-hour fixture."""
        athlete = self._athlete("patch-cadence-lock-cap@example.cc")
        target = self._activity(athlete, "Epix", name="Target")
        source = self._activity(athlete, "Tickr", name="Source")
        # A level lock (HR = 2 x cadence) that the strap reference disagrees with.
        self._add_records_with(target, 60, heartrate=lambda t: 160, cadence=lambda t: 80)
        self._add_constant(source, 60, "heartrate", 120)
        attach = activity_source_service.attach_stream(
            target.id, source.id, "heartrate", offset_seconds=0, preview=False, source_kind="strap"
        )

        with patch("activities.stream_patch_service._MAX_SEGMENTS_SECONDS", 30):
            with self.assertRaises(ValidationError):
                stream_patch_service.patch_stream(
                    target.id,
                    "heartrate",
                    attach.source_id,
                    segments="flagged",
                    kind="cadence_lock",
                    reference=attach.source_id,
                    preview=False,
                )


class StreamPatchTsWindowTests(TestCase):
    """Issue #698: the undo seconds-lookup is bounded to a ts window derived from the activity so
    Postgres can prune record's monthly partitions. Two properties: a window that comes back
    short is re-run UNBOUNDED (spreads and skew must never silently drop seconds), and the
    bounded shape must keep reaching SQL as a ts range - the unpruned fan-out is invisible to
    value-only tests, so these also assert query shape. Mirrors backend_java's
    RecordTsWindowIntegrationTest."""

    def setUp(self):
        self.start = datetime(2026, 6, 1, 18, 0, 0, tzinfo=UTC)

    def _spread_undo_fixture(self, email, seconds_per_t):
        athlete = User.objects.create_user(email=email, password="x", name="Athlete")
        activity = _make_activity(athlete, sport="run", start_date=self.start, moving_time=200, name="Spread undo")
        # 300 seconds spread over 5 wall-clock hours (seconds_per_t=60) on a 200-moving-second
        # activity: nearly every ts falls outside any window its timing can derive.
        Record.objects.bulk_create(
            Record(
                activity=activity,
                t=t,
                ts=self.start + timedelta(seconds=seconds_per_t * t),
                power=250,
            )
            for t in range(300)
        )
        patch = StreamPatch.objects.create(
            activity=activity,
            field="power",
            mode="interpolate",
            segments=[[0, 299]],
            previous_values={str(t): 200 for t in range(300)},
        )
        return activity, patch

    def _lookups(self, ctx):
        return [
            q["sql"]
            for q in ctx.captured_queries
            if '"activities_record"' in q["sql"]
            and '"t" IN' in q["sql"]
            and q["sql"].lstrip().upper().startswith("SELECT")
        ]

    def test_unpatch_restores_seconds_whose_timestamps_lie_outside_the_window(self):
        activity, patch = self._spread_undo_fixture("spread-undo-698@example.cc", 60)

        with CaptureQueriesContext(connection) as ctx:
            stream_patch_service.unpatch_stream(activity.id, patch.id)

        lookups = self._lookups(ctx)
        self.assertEqual(len(lookups), 2, "bounded probe came back short, so the unbounded retry ran")
        self.assertIn('"ts" >=', lookups[0])
        self.assertNotIn('"ts" >=', lookups[1])
        values = list(activity.records.order_by("t").values_list("power", flat=True))
        self.assertEqual(values.count(200), 300, "every second restored, none dropped by the window")

    def test_unpatch_of_an_ordinary_activity_reads_its_seconds_through_one_pruned_query(self):
        activity, patch = self._spread_undo_fixture("window-undo-698@example.cc", 1)

        with CaptureQueriesContext(connection) as ctx:
            stream_patch_service.unpatch_stream(activity.id, patch.id)

        lookups = self._lookups(ctx)
        self.assertEqual(len(lookups), 1, "one lookup only - the window covered all 300 seconds")
        self.assertIn('"ts" >=', lookups[0])
        self.assertIn('"ts" <', lookups[0])
        values = list(activity.records.order_by("t").values_list("power", flat=True))
        self.assertEqual(values.count(200), 300)
