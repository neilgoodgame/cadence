"""Issue #636 (part 3): stream_clean_service.clean_stream, GET .../streams/patches and unpatch for
the new patch modes. Mirrors backend_java's StreamCleanIntegrationTest."""

from datetime import UTC, datetime, timedelta

from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.exceptions import ValidationError

from accounts.models import User
from core.exceptions import ConflictError

from .. import activity_source_service, stream_clean_service, stream_patch_service
from ..models import Activity, Record, StreamPatch
from .helpers import _bearer_client, _make_activity


class StreamCleanTests(TestCase):
    def setUp(self):
        self.start = datetime(2026, 6, 1, 18, 0, 0, tzinfo=UTC)

    def _athlete(self, email, **kwargs):
        return User.objects.create_user(email=email, password="x", name="Athlete", **kwargs)

    def _activity(self, athlete, count, **field_fns):
        activity = _make_activity(athlete, sport="run", start_date=self.start, moving_time=count)
        Record.objects.bulk_create(
            Record(
                activity=activity,
                t=t,
                ts=self.start + timedelta(seconds=t),
                **{field: fn(t) for field, fn in field_fns.items()},
            )
            for t in range(count)
        )
        return activity

    def _hr(self, activity):
        return list(activity.records.order_by("t").values_list("heartrate", flat=True))

    def _spiked(self, email):
        athlete = self._athlete(email)
        return self._activity(athlete, 300, heartrate=lambda t: 200 if 100 <= t < 110 else 130)

    def test_clean_writes_the_fill_recomputes_stats_and_undo_restores_everything(self):
        activity = self._spiked("clean-roundtrip@example.cc")
        before = self._hr(activity)

        result = stream_clean_service.clean_stream(activity.id, "heartrate", [(100, 109)])

        assert result.patch_id is not None and result.mode == "interpolate"
        assert self._hr(activity)[100:110] == [130] * 10
        activity.refresh_from_db()
        # The stored stats follow the records - this is the recompute assumption from the issue.
        assert activity.max_hr == 130
        patch = StreamPatch.objects.get(pk=result.patch_id)
        assert patch.from_source_id is None and patch.mode == "interpolate"
        assert patch.params["segments"] == [
            {"start_t": 100, "end_t": 109, "method_used": "interpolate", "fallback": None}
        ]

        stream_patch_service.unpatch_stream(activity.id, result.patch_id)

        assert self._hr(activity) == before
        activity.refresh_from_db()
        assert activity.max_hr == 200

    def test_preview_returns_the_segments_and_leaves_the_database_untouched(self):
        activity = self._spiked("clean-preview@example.cc")
        before = self._hr(activity)
        original_max = Activity.objects.get(pk=activity.id).max_hr

        result = stream_clean_service.clean_stream(activity.id, "heartrate", [(100, 109)], preview=True)

        assert result.patch_id is None and result.segments[0].proposed == [130] * 10
        assert self._hr(activity) == before
        assert Activity.objects.get(pk=activity.id).max_hr == original_max
        assert StreamPatch.objects.filter(activity_id=activity.id).count() == 0

    def test_flagged_segments_are_detected_and_recorded_with_their_kind(self):
        athlete = self._athlete("clean-flagged@example.cc")
        spike = lambda t: 178 if t == 150 else 155 + (t % 3) - 1  # noqa: E731
        activity = self._activity(athlete, 300, heartrate=spike)

        result = stream_clean_service.clean_stream(activity.id, "heartrate", "flagged", kind="spike")

        assert result.detected_kind == "spike" and result.patch_id is not None
        assert StreamPatch.objects.get(pk=result.patch_id).detected_kind == "spike"
        assert self._hr(activity)[150] != 178

    def test_nothing_to_repair_creates_no_patch(self):
        athlete = self._athlete("clean-empty@example.cc")
        activity = self._activity(athlete, 120, heartrate=lambda t: 130)

        result = stream_clean_service.clean_stream(activity.id, "heartrate", [])

        assert result.patch_id is None and result.segments == []
        assert StreamPatch.objects.filter(activity_id=activity.id).count() == 0

    def test_overlap_with_a_from_source_patch_is_a_conflict_and_nothing_is_written(self):
        athlete = self._athlete("clean-overlap@example.cc")
        activity = self._activity(athlete, 120, heartrate=lambda t: 130)
        source = self._activity(athlete, 120, heartrate=lambda t: 140)
        attach = activity_source_service.attach_stream(
            activity.id, source.id, "heartrate", offset_seconds=0, preview=False, source_kind="strap"
        )
        stream_patch_service.patch_stream(activity.id, "heartrate", attach.source_id, [(50, 60)])
        before = self._hr(activity)

        with self.assertRaises(ConflictError):
            stream_clean_service.clean_stream(activity.id, "heartrate", [(55, 70)])

        assert self._hr(activity) == before

    def test_a_second_clean_over_an_active_clean_is_a_conflict(self):
        activity = self._spiked("clean-twice@example.cc")
        stream_clean_service.clean_stream(activity.id, "heartrate", [(100, 109)])

        with self.assertRaises(ConflictError):
            stream_clean_service.clean_stream(activity.id, "heartrate", [(105, 115)])

    def test_mismatched_proposal_stats_are_a_conflict_and_matching_ones_apply(self):
        activity = self._spiked("clean-stats@example.cc")
        shown = stream_clean_service.clean_stream(activity.id, "heartrate", [(100, 109)], preview=True)
        stats = [{"mean_delta": s.mean_delta, "max_abs_delta": s.max_abs_delta} for s in shown.segments]
        before = self._hr(activity)

        with self.assertRaises(ConflictError):
            stream_clean_service.clean_stream(
                activity.id, "heartrate", [(100, 109)], proposal_stats=[{"mean_delta": 1.0, "max_abs_delta": 2}]
            )
        assert self._hr(activity) == before

        result = stream_clean_service.clean_stream(activity.id, "heartrate", [(100, 109)], proposal_stats=stats)
        assert result.patch_id is not None

    def test_the_total_is_capped_like_patch(self):
        athlete = self._athlete("clean-cap@example.cc")
        activity = self._activity(athlete, 60, heartrate=lambda t: 130)

        with self.assertRaises(ValidationError):
            stream_clean_service.clean_stream(activity.id, "heartrate", [(0, 3600)])

    def test_the_database_pairs_a_source_with_from_source_mode_only(self):
        activity = self._spiked("clean-check@example.cc")
        source = self._activity(activity.athlete, 120, heartrate=lambda t: 140)
        attach = activity_source_service.attach_stream(
            activity.id, source.id, "heartrate", offset_seconds=0, preview=False, source_kind="strap"
        )
        base = {"activity_id": activity.id, "field": "heartrate", "segments": [], "previous_values": {}}

        for kwargs in (
            {"mode": "from_source", "from_source_id": None},
            {"mode": "interpolate", "from_source_id": attach.source_id},
        ):
            with self.assertRaises(IntegrityError), transaction.atomic():
                StreamPatch.objects.create(**base, **kwargs)

    def test_list_shows_applied_and_undone_patches_across_modes(self):
        activity = self._spiked("clean-list@example.cc")
        result = stream_clean_service.clean_stream(activity.id, "heartrate", [(100, 109)])

        [applied] = stream_clean_service.list_patches(activity.id)
        assert (applied["id"], applied["mode"], applied["segments"], applied["undone_at"]) == (
            result.patch_id,
            "interpolate",
            [[100, 109]],
            None,
        )

        stream_patch_service.unpatch_stream(activity.id, result.patch_id)
        [undone] = stream_clean_service.list_patches(activity.id, "heartrate")
        assert undone["undone_at"] is not None
        assert stream_clean_service.list_patches(activity.id, "power") == []

    def test_rest_clean_list_and_unpatch_round_trip_with_permissions(self):
        activity = self._spiked("clean-rest@example.cc")
        stranger = self._athlete("clean-rest-stranger@example.cc")
        client = _bearer_client(activity.athlete)
        clean = f"/v1/activities/{activity.id}/streams/clean"
        body = {"field": "heartrate", "segments": [[100, 109]]}

        denied = _bearer_client(stranger).post(clean, body, format="json")
        previewed = client.post(clean, {**body, "preview": True}, format="json")
        applied = client.post(clean, body, format="json")
        listed = client.get(f"/v1/activities/{activity.id}/streams/patches")
        undone = client.post(f"/v1/activities/{activity.id}/streams/unpatch", {}, format="json")

        assert denied.status_code == 403
        assert previewed.status_code == 200 and previewed.json()["patch_id"] is None
        assert applied.status_code == 200 and applied.json()["mode"] == "interpolate"
        assert applied.json()["segments"][0]["stats"] == {"mean_delta": -70.0, "max_abs_delta": 70}
        assert [p["id"] for p in listed.json()["data"]] == [applied.json()["patch_id"]]
        assert undone.status_code == 200
        assert self._hr(activity)[100:110] == [200] * 10
        assert client.post(clean, {**body, "method": "bogus"}, format="json").status_code == 400


class StreamCleanTsWindowTests(TestCase):
    """Issue #698, clean side: the clean seconds-lookup gets the same ts window + short-result
    fallback as unpatch, with the same two locks (never drop a proposed second; keep the pruned
    shape in SQL). Mirrors backend_java's RecordTsWindowIntegrationTest."""

    def setUp(self):
        self.start = datetime(2026, 6, 1, 18, 0, 0, tzinfo=UTC)

    def _activity(self, athlete, count, seconds_per_t, **field_fns):
        activity = _make_activity(athlete, sport="run", start_date=self.start, moving_time=count)
        Record.objects.bulk_create(
            Record(
                activity=activity,
                t=t,
                ts=self.start + timedelta(seconds=seconds_per_t * t),
                **{field: fn(t) for field, fn in field_fns.items()},
            )
            for t in range(count)
        )
        return activity

    def _spiky(self, activity):
        return [200 if 100 <= t < 110 else 130 for t in range(300)]

    def _lookups(self, ctx):
        return [
            q["sql"]
            for q in ctx.captured_queries
            if '"activities_record"' in q["sql"]
            and '"t" IN' in q["sql"]
            and q["sql"].lstrip().upper().startswith("SELECT")
        ]

    def test_clean_keeps_every_proposed_second_when_their_timestamps_lie_outside_the_window(self):
        athlete = User.objects.create_user(email="spread-clean-698@example.cc", password="x", name="Athlete")
        activity = self._activity(athlete, 300, 60, heartrate=lambda t: 200 if 100 <= t < 110 else 130)

        with CaptureQueriesContext(connection) as ctx:
            result = stream_clean_service.clean_stream(activity.id, "heartrate", [(100, 109)])

        self.assertIsNotNone(result.patch_id)
        lookups = self._lookups(ctx)
        self.assertEqual(len(lookups), 2, "bounded probe came back short, so the unbounded retry ran")
        self.assertIn('"ts" >=', lookups[0])
        self.assertNotIn('"ts" >=', lookups[1])
        patch = StreamPatch.objects.get(pk=result.patch_id)
        # Ten proposed seconds, every one of them outside the window at the spread ts: all ten
        # must appear in previous_values, or undo could never restore a silently-skipped second.
        self.assertEqual(len(patch.previous_values), 10)
        self.assertEqual(set(patch.previous_values.values()), {200})

        stream_patch_service.unpatch_stream(activity.id, result.patch_id)
        values = list(activity.records.order_by("t").values_list("heartrate", flat=True))
        self.assertEqual(values[100:110], [200] * 10, "undo restored the spread seconds too")

    def test_clean_of_an_ordinary_activity_reads_its_seconds_through_one_pruned_query(self):
        athlete = User.objects.create_user(email="window-clean-698@example.cc", password="x", name="Athlete")
        activity = self._activity(athlete, 300, 1, heartrate=lambda t: 200 if 100 <= t < 110 else 130)

        with CaptureQueriesContext(connection) as ctx:
            result = stream_clean_service.clean_stream(activity.id, "heartrate", [(100, 109)])

        self.assertIsNotNone(result.patch_id)
        lookups = self._lookups(ctx)
        self.assertEqual(len(lookups), 1, "no unbounded seconds read - the window covered the proposal")
        self.assertIn('"ts" >=', lookups[0])

        stream_patch_service.unpatch_stream(activity.id, result.patch_id)
        values = list(activity.records.order_by("t").values_list("heartrate", flat=True))
        self.assertEqual(values[100:110], [200] * 10)

    def test_unpatch_clears_hr_exclusion_even_when_the_read_fell_back(self):
        """Review #699: when the read already had to go unbounded, the hr_excluded clear skips
        its own bounded probe (it would come up short) and runs as ONE unbounded statement."""
        athlete = User.objects.create_user(email="spread-hrclear-698@example.cc", password="x", name="Athlete")
        activity = self._activity(athlete, 300, 60, heartrate=lambda t: 130)
        result = stream_clean_service.clean_stream(activity.id, "heartrate", [(100, 109)], exclude_from_hr_metrics=True)
        self.assertIsNotNone(result.patch_id)
        flagged = sorted(activity.records.filter(hr_excluded=True).values_list("t", flat=True))
        self.assertEqual(flagged, list(range(100, 110)))

        with CaptureQueriesContext(connection) as ctx:
            stream_patch_service.unpatch_stream(activity.id, result.patch_id)

        self.assertEqual(
            set(activity.records.filter(t__gte=100, t__lte=109).values_list("hr_excluded", flat=True)), {False}
        )
        clears = [q["sql"] for q in ctx.captured_queries if "UPDATE" in q["sql"].upper() and "hr_excluded" in q["sql"]]
        self.assertEqual(len(clears), 1, "no wasted pruned update after the fallback")
        self.assertNotIn('"ts" >=', clears[0])
