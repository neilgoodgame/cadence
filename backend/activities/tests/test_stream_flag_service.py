"""Issue #540 (phase 6): stream_flag_service.detect_stream_flags, dispatching to each detector
and normalizing its output into one FlagSegment shape. Needs real Activity/Record/ActivitySource
rows (attach_stream is the simplest way to get a real stored reference source), so this is
conftest.py's `integration` bucket despite each individual detector's own tests being pure-unit.
Mirrors backend_java's StreamFlagServiceTest."""

import math
from datetime import UTC, datetime, timedelta

from django.test import TestCase
from rest_framework.exceptions import ValidationError

from accounts.models import User

from .. import activity_source_service, stream_flag_service
from ..models import Record
from ..stream_flag_service import FlagSegment
from .helpers import _make_activity


class StreamFlagServiceTests(TestCase):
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

    def test_contact_loss_power_delegates_to_dropout_detection(self):
        athlete = self._athlete("flags-power-dropout@example.cc")
        target = self._activity(athlete, "Edge 530", name="Target")
        source = self._activity(athlete, "Favero Assioma", name="Source")
        self._add_records_with(target, 10, power=lambda t: 0 if t in (4, 5) else 200)
        self._add_constant(source, 10, "power", 220)
        attach = activity_source_service.attach_stream(target.id, source.id, "power", offset_seconds=0, preview=False)

        result = stream_flag_service.detect_stream_flags(target.id, "power", "contact_loss", attach.source_id)

        self.assertEqual(result.field, "power")
        self.assertEqual(result.kind, "contact_loss")
        self.assertEqual(
            result.segments, [FlagSegment(start_t=4, end_t=5, reference_confirmed=True, kinds=("contact_loss",))]
        )

    def test_contact_loss_heartrate_delegates_to_implausible_jump_detection(self):
        athlete = self._athlete("flags-hr-jump@example.cc")
        target = self._activity(athlete, "Epix", name="Target")
        source = self._activity(athlete, "Tickr", name="Source")
        self._add_records_with(target, 10, heartrate=lambda t: 180 if t in (4, 5) else 80)
        self._add_constant(source, 10, "heartrate", 150)
        attach = activity_source_service.attach_stream(
            target.id, source.id, "heartrate", offset_seconds=0, preview=False, source_kind="strap"
        )

        result = stream_flag_service.detect_stream_flags(target.id, "heartrate", "contact_loss", attach.source_id)

        self.assertEqual(
            result.segments, [FlagSegment(start_t=4, end_t=5, reference_confirmed=True, kinds=("contact_loss",))]
        )

    def test_contact_loss_rejects_an_unsupported_field(self):
        athlete = self._athlete("flags-bad-field@example.cc")
        target = self._activity(athlete, "Edge 530", name="Target")
        self._add_constant(target, 10, "power", 200)

        with self.assertRaises(ValidationError):
            stream_flag_service.detect_stream_flags(target.id, "distance_km", "contact_loss", None)

    def test_primary_as_reference_is_rejected_for_reference_free_kinds(self):
        athlete = self._athlete("flags-primary-ref@example.cc")
        target = self._activity(athlete, "Epix", name="Target")

        with self.assertRaises(ValidationError):
            stream_flag_service.detect_stream_flags(target.id, "heartrate", "cadence_lock", "primary")

    def test_recent_pool_is_ten_even_when_the_targets_primary_is_in_the_window(self):
        athlete = self._athlete("flags-pool@example.cc")
        earlier = []
        for days_before in range(1, 13):
            activity = _make_activity(athlete, sport="run", start_date=self.start - timedelta(days=days_before))
            self._add_records_with(activity, 1, heartrate=lambda t: 140, power=lambda t: 200)
            earlier.append(activity)
        target = self._activity(athlete, "Epix", name="Target")

        self.assertEqual(len(stream_flag_service._recent_series(target)), 10)
        target.primary_activity = earlier[0]
        target.save()
        self.assertEqual(len(stream_flag_service._recent_series(target)), 10)

    def test_cadence_lock_is_skipped_for_a_ride(self):
        athlete = self._athlete("flags-bike-lock@example.cc")
        target = _make_activity(athlete, sport="bike", start_date=self.start, moving_time=600)
        self._add_records_with(target, 90, heartrate=lambda t: 160, cadence=lambda t: 80)

        for kind in ("cadence_lock", "all"):
            result = stream_flag_service.detect_stream_flags(target.id, "heartrate", kind, None)

            self.assertEqual(result.segments, [])
            self.assertIn("cadence_lock", result.skipped)

    def test_hr_model_is_skipped_for_a_multisport_session(self):
        athlete = self._athlete("flags-multisport-model@example.cc")
        target = _make_activity(athlete, sport="multisport", start_date=self.start, moving_time=900)
        self._model_following_records(target, 900, block=range(400, 500))

        for kind in ("hr_model", "all"):
            result = stream_flag_service.detect_stream_flags(target.id, "heartrate", kind, None)

            self.assertEqual((result.segments, result.model), ([], None))
            self.assertIn("hr_model", result.skipped)

    def test_cadence_lock_delegates_to_cadence_lock_detection(self):
        athlete = self._athlete("flags-cadence-lock@example.cc")
        target = self._activity(athlete, "Epix", name="Target")
        source = self._activity(athlete, "Tickr", name="Source")
        self._add_records_with(target, 60, heartrate=lambda t: 160, cadence=lambda t: 80)
        self._add_constant(source, 60, "heartrate", 120)
        attach = activity_source_service.attach_stream(
            target.id, source.id, "heartrate", offset_seconds=0, preview=False, source_kind="strap"
        )

        result = stream_flag_service.detect_stream_flags(target.id, "heartrate", "cadence_lock", attach.source_id)

        self.assertEqual(
            result.segments,
            [FlagSegment(start_t=0, end_t=59, reference_confirmed=True, kinds=("cadence_lock",), multiplier=2)],
        )

    def test_cadence_lock_without_a_reference_is_flagged_unconfirmed(self):
        athlete = self._athlete("flags-cadence-lock-noref@example.cc")
        target = self._activity(athlete, "Epix", name="Target")
        self._add_records_with(target, 60, heartrate=lambda t: 160, cadence=lambda t: 80)

        result = stream_flag_service.detect_stream_flags(target.id, "heartrate", "cadence_lock", None)

        self.assertEqual(
            result.segments,
            [FlagSegment(start_t=0, end_t=59, reference_confirmed=False, kinds=("cadence_lock",), multiplier=2)],
        )

    def test_a_reference_that_agrees_with_the_primary_drops_the_segment(self):
        """HR genuinely at step rate (the strap reads the same): not a lock."""
        athlete = self._athlete("flags-cadence-lock-agree@example.cc")
        target = self._activity(athlete, "Epix", name="Target")
        source = self._activity(athlete, "Tickr", name="Source")
        self._add_records_with(target, 60, heartrate=lambda t: 160, cadence=lambda t: 80)
        self._add_constant(source, 60, "heartrate", 161)
        attach = activity_source_service.attach_stream(
            target.id, source.id, "heartrate", offset_seconds=0, preview=False, source_kind="strap"
        )

        result = stream_flag_service.detect_stream_flags(target.id, "heartrate", "cadence_lock", attach.source_id)

        self.assertEqual(result.segments, [])

    def test_hr_model_needs_power(self):
        athlete = self._athlete("flags-hr-model-no-power@example.cc")
        target = self._activity(athlete, "Epix", name="Target")
        self._add_constant(target, 60, "heartrate", 150)

        with self.assertRaises(ValidationError):
            stream_flag_service.detect_stream_flags(target.id, "heartrate", "hr_model", None)

    def _model_following_records(self, activity, count, block=()):
        """HR = 60 + 0.4 x power smoothed over 45 s, power alternating 160/260 W every 300 s."""
        alpha = 1 - math.exp(-1 / 45)
        smoothed = 0.0
        for t in range(count):
            power = 160 if (t // 300) % 2 == 0 else 260
            smoothed += alpha * (power - smoothed)
            hr = round(60 + 0.4 * smoothed) + (40 if t in block else 0)
            Record.objects.create(
                activity=activity, t=t, ts=activity.start_date + timedelta(seconds=t), heartrate=hr, power=power
            )

    def test_hr_model_flags_a_block_and_returns_its_fit(self):
        athlete = self._athlete("flags-hr-model-block@example.cc")
        target = self._activity(athlete, "Edge 530", name="Target")
        self._model_following_records(target, 1500, block=range(900, 1000))

        result = stream_flag_service.detect_stream_flags(target.id, "heartrate", "hr_model", None)

        self.assertEqual(result.segments, [FlagSegment(900, 999, False, ("hr_model",))])
        self.assertEqual(result.model.fit_source, "activity")
        self.assertAlmostEqual(result.model.b, 0.4, places=1)

    def test_hr_model_falls_back_to_recent_activities_for_a_short_one(self):
        athlete = self._athlete("flags-hr-model-recent@example.cc")
        for days_before in (3, 6):
            earlier = _make_activity(
                athlete, sport="run", start_date=self.start - timedelta(days=days_before), moving_time=1500
            )
            self._model_following_records(earlier, 1500)
        target = self._activity(athlete, "Edge 530", name="Target")
        self._model_following_records(target, 400, block=range(250, 320))

        result = stream_flag_service.detect_stream_flags(target.id, "heartrate", "hr_model", None)

        self.assertEqual(result.model.fit_source, "recent")
        self.assertEqual(result.segments, [FlagSegment(250, 319, False, ("hr_model",))])

    def test_hr_model_with_too_little_data_anywhere_is_skipped(self):
        athlete = self._athlete("flags-hr-model-skip@example.cc")
        target = self._activity(athlete, "Edge 530", name="Target")
        self._model_following_records(target, 300)

        result = stream_flag_service.detect_stream_flags(target.id, "heartrate", "hr_model", None)

        self.assertEqual((result.segments, result.model, result.skipped), ([], None, ("hr_model",)))

    def test_spike_flags_a_single_heartrate_glitch(self):
        athlete = self._athlete("flags-spike-hr@example.cc")
        target = self._activity(athlete, "Epix", name="Target")
        self._add_records_with(target, 120, heartrate=lambda t: 178 if t == 60 else 155)

        result = stream_flag_service.detect_stream_flags(target.id, "heartrate", "spike", None)

        self.assertEqual(result.segments, [FlagSegment(60, 60, False, ("spike",))])

    def test_spike_rejects_cadence(self):
        athlete = self._athlete("flags-spike-cadence@example.cc")
        target = self._activity(athlete, "Epix", name="Target")
        self._add_constant(target, 60, "cadence", 80)

        with self.assertRaises(ValidationError):
            stream_flag_service.detect_stream_flags(target.id, "cadence", "spike", None)

    def test_all_merges_overlapping_kinds_and_reports_skipped(self):
        """A lock with a glitch inside it, no power: one segment - the glitch is folded into the
        lock (spike_adjacent_s) rather than listed as a spike - and hr_model reported as skipped
        rather than failing the whole request."""
        athlete = self._athlete("flags-all@example.cc")
        target = self._activity(athlete, "Epix", name="Target")
        self._add_records_with(
            target,
            300,
            heartrate=lambda t: 178 if t == 100 else (160 if t < 200 else 120),
            cadence=lambda t: 80,
        )

        result = stream_flag_service.detect_stream_flags(target.id, "heartrate", "all", None)

        self.assertEqual(result.segments, [FlagSegment(0, 199, False, ("cadence_lock",), 2)])
        self.assertEqual(result.skipped, ("hr_model",))

    def test_params_are_validated(self):
        athlete = self._athlete("flags-params@example.cc")
        target = self._activity(athlete, "Epix", name="Target")
        self._add_constant(target, 60, "heartrate", 150)

        with self.assertRaises(ValidationError):
            stream_flag_service.detect_stream_flags(target.id, "heartrate", "spike", None, {"n_sigma": "lots"})
        with self.assertRaises(ValidationError):
            stream_flag_service.detect_stream_flags(target.id, "heartrate", "spike", None, {"window_s": 1000})

    def test_an_even_window_is_rounded_up_to_odd(self):
        self.assertEqual(stream_flag_service.build_params({"window_s": "20"}).window_s, 21)

    def test_cadence_lock_rejects_a_field_other_than_heartrate(self):
        athlete = self._athlete("flags-cadence-lock-bad-field@example.cc")
        target = self._activity(athlete, "Edge 530", name="Target")
        self._add_constant(target, 10, "power", 200)

        with self.assertRaises(ValidationError):
            stream_flag_service.detect_stream_flags(target.id, "power", "cadence_lock", None)

    def test_an_unsupported_kind_is_rejected(self):
        athlete = self._athlete("flags-bad-kind@example.cc")
        target = self._activity(athlete, "Edge 530", name="Target")
        self._add_constant(target, 10, "power", 200)

        with self.assertRaises(ValidationError):
            stream_flag_service.detect_stream_flags(target.id, "power", "not_a_real_kind", None)
