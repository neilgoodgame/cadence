"""Issue #501 (phase 1, part 4): the merge orchestrator - resolves (or accepts an override of)
the time offset, rewrites the target's fields from the source, runs the shared post-processing
chain, optionally hides the source as a #498 duplicate, and records a Merge audit row.

A preview runs the exact same code inside one transaction and rolls it back - the same technique
athletes/threshold_history.py's manual-correction preview already uses (see its
_apply_manual_value's own ``transaction.set_rollback(True)``) - so preview and a real merge can
never disagree about outcome, and preview has zero side effects even though it isn't a separate,
hand-simulated computation. Mirrors backend_java's ActivityMergeService - keep the two in sync
when changing either.
"""

from datetime import date
from typing import Literal, TypedDict

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from athletes import rebuild_lock
from athletes.threshold_rebuild import THRESHOLD_FIELDS, queue_threshold_rebuild
from gear.mileage import apply_duplicate_change
from uploads.processing import count_tss_candidates_from, recompute_after_duplicate_change

from .activity_post_processing import (
    recompute_activity_level_only,
    recompute_after_merge,
    recompute_after_merge_without_cascade,
    threshold_fields_for_sports,
)
from .activity_source_service import VALID_FIELDS as ATTACHABLE_FIELDS
from .activity_source_service import attach_stream
from .merge_alignment import align
from .merge_apply import (
    ACTIVITY_FIELDS,
    STREAM_FIELDS,
    CopyMode,
    FieldRewriteCounts,
    NullPolicy,
    ZeroPolicy,
    apply_merge_fields,
)
from .models import Activity, Merge, StreamPatch

_VALID_FIELDS = set(STREAM_FIELDS) | set(ACTIVITY_FIELDS)


class ActivitySummary(TypedDict):
    avg_power: int | None
    norm_power: int | None
    intensity: float | None
    tss: int


class MergeResult(TypedDict):
    merge_id: str | None  # None for a preview - nothing was recorded.
    offset_seconds: int
    alignment_score: float | None
    field_counts: dict[str, dict[str, int]]
    before: ActivitySummary
    after: ActivitySummary
    source_hidden: bool
    # Issue #503 (phase 1): set only when copy_mode="attach" actually attached a stream (never
    # on a preview, which attaches nothing). None for every "overwrite" merge.
    attached_source_id: str | None
    # What happened to the athlete-wide threshold-ledger/TSS rebuild: "queued" (poll
    # threshold_rebuild_job_id), "skipped", "done" (ran inline) or "not_needed" (nothing merged
    # can define a threshold). None for a preview.
    threshold_rebuild: str | None
    threshold_rebuild_job_id: str | None
    # How many activities the rebuild re-rates (every TSS candidate from the target's date) - set
    # on a preview too, so the merge dialog can show it before the merge runs. None when nothing
    # merged can define a threshold.
    threshold_rebuild_activity_count: int | None
    # The same count with the source hidden as well (issue #648), so the merge dialog can switch it
    # with the hide checkbox without re-running the preview. None when there is no count or the
    # source can't be hidden.
    threshold_rebuild_activity_count_hiding_source: int | None


# When a real merge runs the athlete-wide threshold-ledger/TSS rebuild that follows it (the
# target's own stats are always re-derived straight away): "queue" as a ThresholdRebuildJob after
# the merge commits - the API default, since inline it can outlast CloudFront's 120s origin
# timeout; "skip" not at all - the athlete rebuilds later from Preferences; "inline" inside the
# merge's own transaction - internal only, for ingest-time auto-merge, which must finish its
# rebuild before the upload's next step. Not accepted from the API. Mirrors backend_java's
# ThresholdRebuildMode.
ThresholdRebuildMode = Literal["queue", "skip", "inline"]
API_THRESHOLD_REBUILD_MODES = ("queue", "skip")


def _rebuild_outcome(
    target: Activity, fields: list[str] | tuple[str, ...], mode: ThresholdRebuildMode
) -> tuple[str, str | None]:
    """Call after the merge's transaction has committed - a queued job's task must see it."""
    if not fields:
        return "not_needed", None
    if mode == "inline":
        return "done", None
    if mode == "skip":
        return "skipped", None
    start_date: date = target.start_date.date()
    job = queue_threshold_rebuild(target.athlete, target, fields, start_date)
    return ("queued", job.id) if job else ("not_needed", None)


def _rebuild_activity_count(target: Activity, fields: list[str] | tuple[str, ...]) -> int | None:
    if not fields:
        return None
    return count_tss_candidates_from(target.athlete, target.start_date.date(), fields=fields)


def _rebuild_activity_count_hiding_source(
    target: Activity, source: Activity, fields: list[str] | tuple[str, ...]
) -> int | None:
    """The count as it would be with the source hidden too: the same query with the source left
    out, so it can't drift from the count itself. Mirrors backend_java's
    ActivityMergeService.rebuildActivityCountHidingSource."""
    if not fields or _hide_refusal(target, source):
        return None
    return count_tss_candidates_from(target.athlete, target.start_date.date(), excluding_id=source.pk, fields=fields)


def _lock_before_writing_if_inline(
    target: Activity,
    source: Activity,
    fields: list[str],
    hide_source: bool,
    preview: bool,
    mode: ThresholdRebuildMode,
) -> bool:
    """An "inline" merge (ingest-time auto-merge) runs the athlete-wide rebuild in its own
    transaction, which takes the athlete's rebuild lock. Taken there - after this merge has written
    the target's rows - it would be waited for while holding row locks a background rebuild may
    need, and neither would give way until the lock wait ran out. So it is taken here, before
    anything is written (issue #648). Mirrors backend_java's lockBeforeWritingIfInline.

    The wait can be long (up to the background wait) and the merge validated its pair before it,
    so once the lock is held the pair is read again and checked again: the source may meanwhile
    have been hidden under another activity, say. Returns whether it did, for the caller to
    re-derive anything it read from the pair earlier."""
    if preview or mode != "inline":
        return False
    rebuild_lock.acquire(target.athlete_id)
    target.refresh_from_db()
    source.refresh_from_db()
    _validate(target, source, fields, hide_source)
    return True


def _is_multisport_linked(activity: Activity) -> bool:
    return activity.sport in ("multisport", "transition") or activity.parent_activity_id is not None


def _already_hidden_under(source: Activity, target: Activity) -> bool:
    """True when ``source`` is already hidden as a duplicate of exactly ``target``, e.g. marked that
    way by ingest-time overlap handling before the athlete came to merge the pair. Hiding it again
    would be a no-op, so the merge proceeds without hiding and without recording source_hidden: an
    undo then leaves the pre-existing mark alone instead of un-hiding something this merge never
    hid."""
    return source.primary_activity_id is not None and source.primary_activity_id == target.pk


def _validate(target: Activity, source: Activity, fields: list[str], hide_source: bool) -> None:
    if target.pk == source.pk:
        raise ValidationError({"source_id": "An activity cannot be merged with itself."})
    if target.athlete_id != source.athlete_id:
        raise ValidationError({"source_id": "Both activities must belong to the same athlete."})
    if not fields:
        raise ValidationError({"fields": "At least one field must be selected."})
    unknown = [f for f in fields if f not in _VALID_FIELDS]
    if unknown:
        raise ValidationError({"fields": f"Unknown field(s): {', '.join(unknown)}."})
    if hide_source:
        refusal = _hide_refusal(target, source)
        if refusal:
            raise ValidationError({"source_id": refusal})


def _hide_refusal(target: Activity, source: Activity) -> str | None:
    """Why hide_source can't apply to this pair, or None if it can."""
    # Already a duplicate of *this* target (e.g. auto-marked at import) is fine - see
    # _already_hidden_under; only a duplicate of some other activity is refused.
    if source.primary_activity_id is not None and not _already_hidden_under(source, target):
        return "This activity is already a duplicate of another activity."
    if _is_multisport_linked(source) or _is_multisport_linked(target):
        return "Multisport sessions and their legs cannot be hidden as duplicates."
    return None


def _preview_hide_source(target: Activity, source: Activity, hide_source: bool, preview: bool) -> bool:
    """A preview sends hide_source only so its activity count leaves the hidden source out (issue
    #648). One that can't apply is ignored there rather than failing the whole preview - the merge
    itself still refuses it, with the reason."""
    if preview and hide_source and _hide_refusal(target, source):
        return False
    return hide_source


def _resolve_offset(target: Activity, source: Activity, offset_seconds: int | None) -> tuple[int, float | None]:
    """An explicit offset_seconds skips alignment entirely - its score is reported as None,
    since nothing was actually correlated."""
    if offset_seconds is not None:
        return offset_seconds, None
    initial_offset = round((source.start_date - target.start_date).total_seconds())
    target_records = list(target.records.values_list("t", "cadence", "power"))
    source_records = list(source.records.values_list("t", "cadence", "power"))
    result = align(target_records, source_records, initial_offset)
    return result.offset_seconds, result.score


def _summarize(activity: Activity) -> ActivitySummary:
    return {
        "avg_power": activity.avg_power,
        "norm_power": activity.norm_power,
        "intensity": activity.intensity,
        "tss": activity.tss,
    }


def _counts_as_dict(counts: dict[str, FieldRewriteCounts]) -> dict[str, dict[str, int]]:
    return {
        k: {
            "copied": v.copied,
            "kept_original": v.kept_original,
            "nulled": v.nulled,
            "dropouts_nulled": v.dropouts_nulled,
        }
        for k, v in counts.items()
    }


def _run_attach(
    target_id: str,
    source_id: str,
    fields: list[str],
    offset_seconds: int | None,
    *,
    hide_source: bool,
    preview: bool,
    source_kind: str | None,
    zero_policy: ZeroPolicy,
    threshold_rebuild: ThresholdRebuildMode,
) -> MergeResult:
    """Issue #503 (phases 1-3): copy_mode="attach" - never touches the target's existing primary
    stream for fields; delegates the actual computation/writing to activity_source_service
    .attach_stream. preview's own rollback is still wrapped in a transaction for symmetry with
    the overwrite path (and so hide_source's side effects roll back together with it), but -
    unlike overwrite - attach_stream itself writes nothing at all when preview=True, so there's
    nothing that specifically needs rolling back from attach's own writes. source_kind is only
    meaningful for fields=["heartrate"]/["cadence"] - ignored for fields=["power"]. zero_policy
    (issue #541) is likewise only meaningful for fields=["power"]."""
    target = get_object_or_404(Activity, pk=target_id)
    source = get_object_or_404(Activity, pk=source_id)
    hide_source = _preview_hide_source(target, source, hide_source, preview)
    _validate(target, source, fields, hide_source)
    if len(fields) != 1 or fields[0] not in ATTACHABLE_FIELDS:
        raise ValidationError(
            {"fields": "copy_mode=attach only supports a single field of power, heartrate, or cadence."}
        )
    field = fields[0]
    before = _summarize(target)
    merge_row: Merge | None = None

    with transaction.atomic():
        if _lock_before_writing_if_inline(target, source, fields, hide_source, preview, threshold_rebuild):
            before = _summarize(target)
        # Before the attach and the hide change it.
        already_hidden = _already_hidden_under(source, target)
        result = attach_stream(
            target_id,
            source_id,
            field,
            offset_seconds,
            preview,
            source_kind,
            zero_policy,
            run_cascade=threshold_rebuild == "inline",
        )
        counts = {
            field: FieldRewriteCounts(
                copied=result.copied, kept_original=0, nulled=result.nulled, dropouts_nulled=result.dropouts_nulled
            )
        }
        # What the rebuild covers: every field after an auto-swap - attach_stream's own trigger, as
        # its inline recompute_after_merge(target_id) does - plus, when the source is hidden, its
        # own sport's fields, since hiding it takes its best efforts out of the ledger (as run_merge
        # does). A preview attaches and hides nothing, so it asks what the real one would.
        swaps = result.would_become_primary if preview else result.became_primary
        swap_fields = list(THRESHOLD_FIELDS) if swaps else []
        hide_fields = [] if already_hidden else threshold_fields_for_sports(source.sport)
        fields_if_hidden = [f for f in THRESHOLD_FIELDS if f in swap_fields or f in hide_fields]
        rebuild_fields = fields_if_hidden if hide_source else swap_fields

        apply_hide = not preview and hide_source and not already_hidden
        if apply_hide:
            source.primary_activity = target
            source.save(update_fields=["primary_activity"])
            apply_duplicate_change(source, was_duplicate=False, is_duplicate=True)
            if threshold_rebuild == "inline" and hide_fields:
                # attach_stream's inline cascade ran before the hide; the hide's own fields again.
                recompute_after_duplicate_change(target.athlete, hide_fields, from_date=target.start_date.date())
        target.refresh_from_db()
        after = _summarize(target)
        # With the source hidden: the same count query with it left out - computed rather than read
        # back, since a preview never applies the hide.
        count_if_hidden = (
            None
            if not fields_if_hidden or (not apply_hide and _hide_refusal(target, source))
            else count_tss_candidates_from(
                target.athlete, target.start_date.date(), excluding_id=source.pk, fields=fields_if_hidden
            )
        )
        rebuild_activity_count = count_if_hidden if hide_source else _rebuild_activity_count(target, swap_fields)
        rebuild_activity_count_hiding_source = count_if_hidden
        if preview:
            transaction.set_rollback(True)
        else:
            # Issue #542: record this attach the same way the overwrite path records its own
            # merge, so get_merge/unmerge_activity/list_merges have something to find - attach
            # previously wrote nothing here, which is exactly why it couldn't be undone.
            merge_row = Merge.objects.create(
                target_activity=target,
                source_activity=source,
                fields=fields,
                null_policy=None,
                copy_mode="attach",
                attached_source_id=result.source_id,
                demoted_source_id=result.demoted_source_id,
                offset_seconds=result.offset_seconds,
                alignment_score=result.alignment_score,
                field_counts=_counts_as_dict(counts),
                source_hidden=apply_hide,
            )

    rebuild: tuple[str | None, str | None] = (None, None)
    if not preview:
        rebuild = _rebuild_outcome(target, rebuild_fields, threshold_rebuild)

    return {
        "merge_id": merge_row.id if merge_row else None,
        "offset_seconds": result.offset_seconds,
        "alignment_score": result.alignment_score,
        "field_counts": _counts_as_dict(counts),
        "before": before,
        "after": after,
        "source_hidden": hide_source and not preview,
        "attached_source_id": result.source_id,
        "threshold_rebuild": rebuild[0],
        "threshold_rebuild_job_id": rebuild[1],
        "threshold_rebuild_activity_count": rebuild_activity_count,
        "threshold_rebuild_activity_count_hiding_source": rebuild_activity_count_hiding_source,
    }


def run_merge(
    target_id: str,
    source_id: str,
    fields: list[str],
    null_policy: NullPolicy,
    offset_seconds: int | None = None,
    hide_source: bool = False,
    preview: bool = False,
    copy_mode: CopyMode = "overwrite",
    source_kind: str | None = None,
    zero_policy: ZeroPolicy = "as_null",
    threshold_rebuild: ThresholdRebuildMode = "inline",
) -> MergeResult:
    """threshold_rebuild chooses when the athlete-wide threshold-ledger/TSS rebuild runs - see
    ThresholdRebuildMode. Defaults to "inline", the behaviour before this option existed (ingest-
    time auto-merge relies on it); the REST view and MCP tool pass "queue" or "skip"."""
    if copy_mode == "attach":
        return _run_attach(
            target_id,
            source_id,
            fields,
            offset_seconds,
            hide_source=hide_source,
            preview=preview,
            source_kind=source_kind,
            zero_policy=zero_policy,
            threshold_rebuild=threshold_rebuild,
        )

    target = get_object_or_404(Activity, pk=target_id)
    source = get_object_or_404(Activity, pk=source_id)
    hide_source = _preview_hide_source(target, source, hide_source, preview)
    _validate(target, source, fields, hide_source)

    resolved_offset, score = _resolve_offset(target, source, offset_seconds)
    before = _summarize(target)
    # Snapshot each requested activity-level field's value before apply_merge_fields
    # overwrites it - see Merge.previous_activity_values' own docstring for why.
    previous_activity_values = {f: getattr(target, f) for f in fields if f in ACTIVITY_FIELDS}
    merge_row: Merge | None = None

    with transaction.atomic():
        if _lock_before_writing_if_inline(target, source, fields, hide_source, preview, threshold_rebuild):
            # Everything read from the pair before the lock wait, read again from the refreshed
            # pair - the offset and the undo snapshot as well as the summary, as backend_java
            # derives all three after its lock.
            resolved_offset, score = _resolve_offset(target, source, offset_seconds)
            before = _summarize(target)
            previous_activity_values = {f: getattr(target, f) for f in fields if f in ACTIVITY_FIELDS}
        counts = apply_merge_fields(target_id, source_id, fields, null_policy, resolved_offset, zero_policy)
        # Code review finding on issue #540's own PR: an overwrite merge can rewrite a field
        # out from under an active StreamPatch with no conflict check - see
        # StreamPatch.invalidate_active_for_field's own docstring. No-op for a field with no
        # active patch, and for any field outside StreamPatch's own VALID_FIELDS.
        for field in fields:
            if field in STREAM_FIELDS:
                StreamPatch.invalidate_active_for_field(target_id, field)

        apply_hide = hide_source and not _already_hidden_under(source, target)
        if apply_hide:
            source.primary_activity = target
            source.save(update_fields=["primary_activity"])
            apply_duplicate_change(source, was_duplicate=False, is_duplicate=True)

        # Runs after hiding, not before, so the one post-processing pass (in particular its
        # full-athlete threshold ledger/TSS rebuild) already sees the source excluded as a
        # duplicate when hide_source is set - not a stale view from before the hide took effect.
        # Only the fields the merged activities' sports can define - a bike merge can't change
        # run thresholds. The source is included because hiding it removes its own best efforts
        # from its sport's ledger.
        threshold_fields = threshold_fields_for_sports(target.sport, source.sport)
        rebuild_activity_count = _rebuild_activity_count(target, threshold_fields)
        rebuild_activity_count_hiding_source = (
            rebuild_activity_count
            if hide_source
            else _rebuild_activity_count_hiding_source(target, source, threshold_fields)
        )
        if preview:
            # A preview only needs the target's own re-derived stats for its before/after summary.
            # Running the athlete-wide threshold ledger/TSS rebuild inside it (then rolling it
            # back) made every preview as heavy as a real merge, and the merge dialog fires one
            # per field/offset change.
            recompute_activity_level_only(target_id)
        else:
            # A queued rebuild starts only once this transaction has committed (see
            # _rebuild_outcome below), so it sees the hide too.
            if threshold_rebuild == "inline":
                recompute_after_merge(target_id, threshold_fields)
            else:
                recompute_after_merge_without_cascade(target_id)

        target.refresh_from_db()
        after = _summarize(target)

        if preview:
            # Rolls back to this call's own savepoint only, same as
            # athletes/threshold_history.py's manual-correction preview.
            transaction.set_rollback(True)
        else:
            merge_row = Merge.objects.create(
                target_activity=target,
                source_activity=source,
                fields=fields,
                null_policy=null_policy,
                offset_seconds=resolved_offset,
                alignment_score=score,
                field_counts=_counts_as_dict(counts),
                previous_activity_values=previous_activity_values,
                source_hidden=apply_hide,
            )

    rebuild: tuple[str | None, str | None] = (None, None)
    if not preview:
        rebuild = _rebuild_outcome(target, threshold_fields, threshold_rebuild)

    return {
        "merge_id": merge_row.id if merge_row else None,
        "offset_seconds": resolved_offset,
        "alignment_score": score,
        "field_counts": _counts_as_dict(counts),
        "before": before,
        "after": after,
        "source_hidden": hide_source,
        "attached_source_id": None,
        "threshold_rebuild": rebuild[0],
        "threshold_rebuild_job_id": rebuild[1],
        "threshold_rebuild_activity_count": rebuild_activity_count,
        "threshold_rebuild_activity_count_hiding_source": rebuild_activity_count_hiding_source,
    }
