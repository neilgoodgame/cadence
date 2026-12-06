"""Issue #636 (part 2): stream_repair_proposal.propose_repair and POST .../streams/repair-proposal.
The pure maths is covered in test_stream_repair_proposal_unit.py; these cover loading, flagged
detection, the guardrails shared with patch, and that nothing is written. Mirrors backend_java's
StreamRepairProposalServiceIntegrationTest."""

import math
from datetime import UTC, datetime, timedelta

from django.test import TestCase
from rest_framework.exceptions import ValidationError

from accounts.models import User
from core.exceptions import ConflictError

from .. import activity_source_service, stream_patch_service, stream_repair_proposal
from ..models import Record, StreamPatch
from .helpers import _bearer_client, _make_activity


class StreamRepairProposalTests(TestCase):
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

    def test_explicit_segments_are_proposed_and_nothing_is_written(self):
        athlete = self._athlete("repair-explicit@example.cc")
        activity = self._activity(athlete, 300, heartrate=lambda t: 170 if 100 <= t < 110 else 130)
        before = list(activity.records.order_by("t").values_list("t", "heartrate"))

        result = stream_repair_proposal.propose_repair(activity.id, "heartrate", [(100, 109)])

        [segment] = result.segments
        assert (segment.method_used, segment.proposed) == ("interpolate", [130] * 10)
        assert segment.original == [170] * 10
        assert (segment.mean_delta, segment.max_abs_delta) == (-40.0, 40)
        assert list(activity.records.order_by("t").values_list("t", "heartrate")) == before
        assert StreamPatch.objects.count() == 0

    def test_flagged_segments_are_detected_now_with_the_given_kind(self):
        athlete = self._athlete("repair-flagged@example.cc")
        spike = lambda t: 178 if t == 150 else 155 + (t % 3) - 1  # noqa: E731
        activity = self._activity(athlete, 300, heartrate=spike)

        result = stream_repair_proposal.propose_repair(activity.id, "heartrate", "flagged", kind="spike")

        assert [(s.start_t, s.end_t) for s in result.segments] == [(150, 150)]
        assert 150 <= result.segments[0].proposed[0] <= 160

    def test_flagged_needs_a_kind(self):
        athlete = self._athlete("repair-needs-kind@example.cc")
        activity = self._activity(athlete, 60, heartrate=lambda t: 130)

        with self.assertRaises(ValidationError):
            stream_repair_proposal.propose_repair(activity.id, "heartrate", "flagged")

    def test_a_stretch_overlapping_an_active_patch_is_a_conflict(self):
        athlete = self._athlete("repair-overlap@example.cc")
        activity = self._activity(athlete, 120, heartrate=lambda t: 130)
        source = self._activity(athlete, 120, heartrate=lambda t: 140)
        attach = activity_source_service.attach_stream(
            activity.id, source.id, "heartrate", offset_seconds=0, preview=False, source_kind="strap"
        )
        stream_patch_service.patch_stream(activity.id, "heartrate", attach.source_id, [(50, 60)])

        with self.assertRaises(ConflictError):
            stream_repair_proposal.propose_repair(activity.id, "heartrate", [(55, 70)])

    def test_the_total_is_capped_like_patch(self):
        athlete = self._athlete("repair-cap@example.cc")
        activity = self._activity(athlete, 60, heartrate=lambda t: 130)

        with self.assertRaises(ValidationError):
            stream_repair_proposal.propose_repair(activity.id, "heartrate", [(0, 3600)])

    def test_overlapping_requested_segments_are_rejected(self):
        athlete = self._athlete("repair-self-overlap@example.cc")
        activity = self._activity(athlete, 120, heartrate=lambda t: 130)

        with self.assertRaises(ValidationError):
            stream_repair_proposal.propose_repair(activity.id, "heartrate", [(10, 30), (20, 40)])

    def test_a_fill_never_leaves_the_athletes_heart_rate_band(self):
        athlete = self._athlete("repair-clamp@example.cc", max_hr=150, resting_hr=50)
        activity = self._activity(athlete, 200, heartrate=lambda t: 200 if 50 <= t < 150 else 120)

        result = stream_repair_proposal.propose_repair(activity.id, "heartrate", [(50, 149)])

        assert all(50 <= v <= 150 for v in result.segments[0].proposed)

    def test_a_long_flagged_block_is_filled_from_the_power_model(self):
        athlete = self._athlete("repair-model@example.cc")
        alpha = 1 - math.exp(-1 / 45)
        power = [160 if (t // 300) % 2 == 0 else 260 for t in range(2400)]
        smoothed, hr = 0.0, []
        for t, p in enumerate(power):
            smoothed += alpha * (p - smoothed)
            hr.append(round(60 + 0.4 * smoothed) + (40 if 1200 <= t < 1320 else 0))
        activity = self._activity(athlete, 2400, heartrate=lambda t: hr[t], power=lambda t: power[t])

        result = stream_repair_proposal.propose_repair(activity.id, "heartrate", "flagged", kind="hr_model")

        assert result.model is not None and result.model.fit_source == "activity"
        [segment] = result.segments
        assert (segment.start_t, segment.end_t, segment.method_used) == (1200, 1319, "model")
        errors = [abs(p - (h - 40)) for p, h in zip(segment.proposed, segment.original, strict=True)]
        assert max(errors) <= 4  # the model-filled values land back on the HR that was injected over

    def test_power_is_interpolated_only(self):
        athlete = self._athlete("repair-power@example.cc")
        activity = self._activity(athlete, 120, power=lambda t: 1200 if 60 <= t < 64 else 220)

        result = stream_repair_proposal.propose_repair(activity.id, "power", [(60, 63)])
        assert result.segments[0].proposed == [220] * 4
        with self.assertRaises(ValidationError):
            stream_repair_proposal.propose_repair(activity.id, "power", [(60, 63)], method="model")

    def test_an_unsupported_field_is_rejected(self):
        athlete = self._athlete("repair-field@example.cc")
        activity = self._activity(athlete, 60, cadence=lambda t: 80)

        with self.assertRaises(ValidationError):
            stream_repair_proposal.propose_repair(activity.id, "cadence", [(10, 20)])

    def test_rest_endpoint_returns_the_proposal_and_writes_nothing(self):
        athlete = self._athlete("repair-rest@example.cc")
        activity = self._activity(athlete, 200, heartrate=lambda t: 180 if 80 <= t < 90 else 130)

        response = _bearer_client(athlete).post(
            f"/v1/activities/{activity.id}/streams/repair-proposal",
            {"field": "heartrate", "segments": [[80, 89]], "method": "interpolate"},
            format="json",
        )

        assert response.status_code == 200
        body = response.json()
        assert body["method"] == "interpolate" and body["model"] is None
        [segment] = body["segments"]
        assert segment["anchors"] == {"left": 130, "right": 130}
        assert segment["t"] == list(range(80, 90)) and segment["proposed"] == [130] * 10
        assert segment["stats"] == {"mean_delta": -50.0, "max_abs_delta": 50}
        assert StreamPatch.objects.count() == 0
        assert activity.records.get(t=85).heartrate == 180

    def test_rest_endpoint_rejects_bad_input_and_other_athletes(self):
        athlete = self._athlete("repair-rest-bad@example.cc")
        stranger = self._athlete("repair-rest-stranger@example.cc")
        activity = self._activity(athlete, 60, heartrate=lambda t: 130)
        url = f"/v1/activities/{activity.id}/streams/repair-proposal"

        bad = _bearer_client(athlete).post(url, {"field": "heartrate", "segments": "nope"}, format="json")
        denied = _bearer_client(stranger).post(url, {"field": "heartrate", "segments": [[1, 2]]}, format="json")

        assert bad.status_code == 400
        assert denied.status_code == 403
