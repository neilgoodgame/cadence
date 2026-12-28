"""Issue #636 (part 3): applies a repair to a single-source stream - writes what
stream_repair_proposal.propose_repair would propose into the activity's own Record rows, records
it as a StreamPatch (mode "interpolate" or "model", no from_source) and runs the same recompute
cascade patch_stream does, so every stat self-heals. Undo is stream_patch_service.unpatch_stream,
unchanged: it restores previous_values whatever the mode.

The values written are recomputed here, server-side, by calling propose_repair again with the
same inputs - never taken from the client - so what is applied is exactly what the caller would
have been shown by a proposal made now. A caller that reviewed a proposal can pass its
proposal_stats; if the data has changed since, the stats differ and the request is refused (409)
before anything is written. Mirrors backend_java's ActivityStreamCleanService - keep the two in sync.
"""

from dataclasses import asdict, dataclass
from typing import Any

from django.db import transaction
from rest_framework.exceptions import ValidationError

from core.exceptions import ConflictError

from .activity_post_processing import recompute_activity_level_only, recompute_after_stream_edit
from .models import Activity, Record, StreamPatch
from .stream_patch_service import _acquire_patch_lock, _record_lookup_window, _record_seconds_at
from .stream_repair_proposal import (
    DEFAULT_INTERPOLATE_MAX_S,
    RepairProposal,
    SegmentProposal,
    propose_repair,
)


@dataclass(frozen=True)
class StreamCleanResult:
    patch_id: str | None  # None for a preview, or when there was nothing to repair
    field: str
    mode: str | None  # None when no segments were repaired
    detected_kind: str | None
    exclude_from_hr_metrics: bool
    # Echoed back like patch_stream's own segments: a preview and its later commit must be
    # comparable, since segments="flagged" is re-detected on each call.
    segments: list[SegmentProposal]


def _dominant_method(segments: list[SegmentProposal]) -> str:
    """The method that filled the most seconds; a tie goes to interpolate."""
    seconds = {"interpolate": 0, "model": 0}
    for s in segments:
        seconds[s.method_used] += s.end_t - s.start_t + 1
    return "model" if seconds["model"] > seconds["interpolate"] else "interpolate"


def _stats_of(segment: SegmentProposal) -> dict[str, Any]:
    return {"mean_delta": segment.mean_delta, "max_abs_delta": segment.max_abs_delta}


def _check_proposal_stats(applied: list[SegmentProposal], reviewed: list[dict[str, Any]] | None) -> None:
    if reviewed is None:
        return
    current = [_stats_of(s) for s in applied]
    given = [{"mean_delta": r.get("mean_delta"), "max_abs_delta": r.get("max_abs_delta")} for r in reviewed]
    if current != given:
        raise ConflictError("The data changed since this proposal was made - propose again before applying.")


def _params(proposal: RepairProposal, interpolate_max_s: int, flag_params: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "method": proposal.method,
        "interpolate_max_s": interpolate_max_s,
        "flag_params": flag_params,
        "model": asdict(proposal.model) if proposal.model else None,
        "segments": [
            {"start_t": s.start_t, "end_t": s.end_t, "method_used": s.method_used, "fallback": s.fallback}
            for s in proposal.segments
        ],
    }


def clean_stream(
    activity_id: str,
    field: str,
    segments: Any,
    kind: str | None = None,
    params: dict[str, Any] | None = None,
    method: str = "auto",
    interpolate_max_s: int = DEFAULT_INTERPOLATE_MAX_S,
    proposal_stats: list[dict[str, Any]] | None = None,
    preview: bool = False,
    exclude_from_hr_metrics: bool = False,
) -> StreamCleanResult:
    if exclude_from_hr_metrics and field != "heartrate":
        raise ValidationError({"exclude_from_hr_metrics": "Only a heartrate repair can be kept out of HR metrics."})
    detected_kind = kind if segments == "flagged" else None
    result: StreamCleanResult | None = None
    with transaction.atomic():
        # Lock before propose_repair's own overlap check, and keep both in this transaction as
        # the write - same reasoning as stream_patch_service._acquire_patch_lock.
        _acquire_patch_lock(activity_id, field)
        proposal = propose_repair(activity_id, field, segments, kind, params, method, interpolate_max_s)
        applied = proposal.segments
        _check_proposal_stats(applied, proposal_stats)

        if not applied and not preview:
            # Nothing to repair: an empty row would be inert but "active", making a plain undo ambiguous.
            return StreamCleanResult(None, field, None, detected_kind, exclude_from_hr_metrics, [])

        wanted = {t: v for s in applied for t, v in zip(s.t, s.proposed, strict=True)}
        # Issue #698: partition-pruned probe + short-result fallback, the same shape as
        # stream_patch_service.unpatch_stream - previous_values must cover every second the
        # proposal names that exists in record, so a window that comes back short is retried
        # unbounded rather than trusted.
        activity = Activity.objects.filter(pk=activity_id).only("start_date", "moving_time", "elapsed_seconds").first()
        window = _record_lookup_window(activity)
        rows, _pruned = _record_seconds_at(activity_id, list(wanted), window, only=("t", field, "hr_excluded"))
        previous_values = {str(row.t): getattr(row, field) for row in rows}
        changed = []
        for row in rows:
            moved = getattr(row, field) != wanted[row.t]
            if moved:
                setattr(row, field, wanted[row.t])
            if exclude_from_hr_metrics:
                row.hr_excluded = True
            if moved or exclude_from_hr_metrics:
                changed.append(row)
        if changed:
            Record.objects.bulk_update(changed, [field, "hr_excluded"] if exclude_from_hr_metrics else [field])

        patch_id = None
        if preview:
            # Lighter activity-level recompute, as in patch_stream's own preview.
            recompute_activity_level_only(activity_id)
            transaction.set_rollback(True)
        else:
            recompute_after_stream_edit(activity_id, field)
            patch = StreamPatch.objects.create(
                activity_id=activity_id,
                field=field,
                from_source=None,
                mode=_dominant_method(applied),
                params=_params(proposal, interpolate_max_s, params),
                detected_kind=detected_kind,
                exclude_from_hr_metrics=exclude_from_hr_metrics,
                segments=[[s.start_t, s.end_t] for s in applied],
                previous_values=previous_values,
            )
            patch_id = patch.id
        result = StreamCleanResult(
            patch_id,
            field,
            _dominant_method(applied) if applied else None,
            detected_kind,
            exclude_from_hr_metrics,
            applied,
        )
    return result


def stream_clean_response(result: StreamCleanResult) -> dict:
    return {
        "patch_id": result.patch_id,
        "field": result.field,
        "mode": result.mode,
        "detected_kind": result.detected_kind,
        "exclude_from_hr_metrics": result.exclude_from_hr_metrics,
        "segments": [
            {
                "start_t": s.start_t,
                "end_t": s.end_t,
                "method_used": s.method_used,
                "fallback": s.fallback,
                "stats": _stats_of(s),
            }
            for s in result.segments
        ],
    }


def list_patches(activity_id: str, field: str | None = None) -> list[dict]:
    """Every patch on the activity (newest first), applied or undone, so undo survives a page reload."""
    qs = StreamPatch.objects.filter(activity_id=activity_id)
    if field:
        qs = qs.filter(field=field)
    return [
        {
            "id": p.id,
            "field": p.field,
            "mode": p.mode,
            "detected_kind": p.detected_kind,
            "exclude_from_hr_metrics": p.exclude_from_hr_metrics,
            "segments": p.segments,
            "created_at": p.created_at,
            "undone_at": p.undone_at,
        }
        for p in qs
    ]
