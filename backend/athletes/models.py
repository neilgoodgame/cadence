from django.db import models

from accounts.models import User
from activities.models import Activity, BestEffort
from core.models import PrefixedIDModel

# Same shape as dataexport.models.STATUS_CHOICES - duplicated rather than imported since
# this is a different domain (best-effort recompute, not the export/import file transfer
# job family) and it's only 4 tuples.
STATUS_CHOICES = [
    ("queued", "Queued"),
    ("processing", "Processing"),
    ("ready", "Ready"),
    ("failed", "Failed"),
]

ZONE_TYPE_CHOICES = [
    ("heart_rate", "Heart rate"),
    ("bike_power", "Bike power"),
    ("run_power", "Run power"),
    ("pace", "Pace"),
]

THRESHOLD_FIELD_CHOICES = [
    ("ftp", "FTP"),
    ("critical_run_power", "Critical running power"),
    ("threshold_pace", "Threshold pace"),
]

# "decayed" isn't written anywhere yet (issue #480's decay core, #485) - this column exists ahead
# of that so a decayed row can already be told apart from a manual one once decay lands. Until
# then every row is measured or manual.
THRESHOLD_HISTORY_KIND_CHOICES = [
    ("measured", "Measured"),
    ("manual", "Manual"),
    ("decayed", "Decayed"),
]


class ZoneSet(models.Model):
    """A set of training zone boundaries for one metric, expressed as percentages
    of a threshold value. Addressed via (athlete, type), never fetched by its own
    id, so it uses a plain BigAutoField per the core.models.PrefixedIDModel convention.
    """

    athlete = models.ForeignKey(User, on_delete=models.CASCADE, related_name="zone_sets")
    type = models.CharField(max_length=20, choices=ZONE_TYPE_CHOICES)
    zones = models.JSONField(default=list)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["athlete", "type"], name="unique_athlete_zone_type"),
        ]

    def __str__(self) -> str:
        return f"{self.athlete_id} {self.type}"


class ThresholdHistory(models.Model):
    """One row per (athlete, field) every time the rolling-window-derived threshold value
    actually changes - see athletes/threshold_history.py. The sole source of truth for "what was
    this athlete's threshold at any given point in time": an activity's own effective threshold
    is a lookup here (the most recent entry with current_from <= that activity's start_date),
    not a value duplicated onto every Activity row. Not fetched by its own id, so it uses a plain
    BigAutoField per the core.models.PrefixedIDModel convention (same as ZoneSet/BestEffort).
    """

    athlete = models.ForeignKey(User, on_delete=models.CASCADE, related_name="threshold_history")
    field = models.CharField(max_length=20, choices=THRESHOLD_FIELD_CHOICES)
    # Dual-typed like User.ftp vs threshold_pace: value_numeric for ftp/critical_run_power,
    # value_pace ("M:SS") for threshold_pace - only one is ever populated, matching `field`.
    value_numeric = models.PositiveIntegerField(null=True, blank=True)
    value_pace = models.CharField(max_length=10, blank=True, default="")
    # Null for a manually-entered value (see threshold_history.py::record_manual_value) - the
    # athlete declared it directly via their profile, not from a specific activity's effort.
    source_activity = models.ForeignKey(
        Activity, on_delete=models.CASCADE, related_name="threshold_history", null=True, blank=True
    )
    # Null for an auto-derived row (source_activity populated instead). Populated for a manual
    # entry - the user who made it. Equal to athlete_id means the athlete edited their own value;
    # different means someone else with write access (a coach) edited it on the athlete's behalf.
    set_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, related_name="threshold_edits_made", null=True, blank=True
    )
    # The qualifying activity's own date - what "this activity set/previously defined your X"
    # display is keyed on. NOT necessarily the date this row started being the recorded current
    # value - see current_from below for that. Equal to current_from for the common case (this
    # candidate wins immediately, on its own date), but can be much earlier than current_from
    # when this row only became current later, via an *earlier* better entry aging out of the
    # window (the "not a one-way ratchet" case - see current_window_value's docstring). A row
    # dated e.g. 2023-09-03 that only overtook a better 2023-08-26 entry once that one aged out
    # 112 days later is a real, confirmed example - not a hypothetical.
    effective_from = models.DateField()
    # The date this row actually became the recorded current value - the date of whichever
    # activity's ingest/recompute pass first found this to be the new window winner (for a
    # cascading-expiry win, that's a *different*, later activity than effective_from's own one;
    # for the common immediate-win case, the two are equal). This is what an activity-scoped
    # lookup (athletes/zones.py::reference_for) must filter on, not effective_from - filtering on
    # effective_from lets a not-yet-current row (like the 2023-09-03 example above) match its own
    # activity's date, since effective_from <= that same date trivially holds, even though the
    # row wasn't actually in effect until 3+ months later.
    current_from = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)
    # Issue #483: previously indistinguishable from "manual" (both have source_activity=None) -
    # a prerequisite for decay (#485), where a decayed row also has no source_activity.
    kind = models.CharField(max_length=10, choices=THRESHOLD_HISTORY_KIND_CHOICES, default="measured")
    # Issue #493: a manual entry whose effective_from was backdated, but which never became the
    # live/current value - either a later row already existed, or it was already outside
    # threshold_window_days the moment it was saved. Still a legitimate historical correction
    # (per-activity rating lookups in zones.py::reference_for, filtered on current_from, use it
    # exactly like any other row) - just excluded from every "what's current" lookup (see
    # threshold_history.py::_latest_entry). Orthogonal to `kind`: a correction-only row is still
    # kind="manual", this just says it never won the "latest effective_from" race.
    is_correction_only = models.BooleanField(default=False)
    # Only a chronological replay can establish a restart point. Uploads use a profile snapshot.
    is_replay_anchor = models.BooleanField(default=False, db_default=False)

    class Meta:
        indexes = [
            models.Index(fields=["athlete", "field", "effective_from"]),
            models.Index(fields=["athlete", "field", "current_from"]),
            models.Index(fields=["athlete", "field", "kind", "effective_from"]),
        ]
        verbose_name_plural = "threshold history"

    def __str__(self) -> str:
        value = self.value_numeric if self.value_numeric is not None else self.value_pace
        return f"{self.athlete_id} {self.field}={value} as of {self.effective_from}"


SUGGESTION_KIND_CHOICES = [
    ("rejected", "Rejected"),
    ("upcoming_drop", "Upcoming drop"),
]


class ThresholdSuggestionDismissal(models.Model):
    """An athlete dismissed one specific Threshold suggestion occurrence - see the Threshold
    suggestions feature (athletes/threshold_suggestions.py). `key` identifies the *specific*
    occurrence (a candidate activity id for "rejected"; a f"{source_activity_id}:{expiry_date}"
    pair for "upcoming_drop"), not just the field+kind, so dismissing one doesn't silence a
    genuinely different future occurrence of the same kind for the same field."""

    athlete = models.ForeignKey(User, on_delete=models.CASCADE, related_name="threshold_suggestion_dismissals")
    field = models.CharField(max_length=20, choices=THRESHOLD_FIELD_CHOICES)
    kind = models.CharField(max_length=20, choices=SUGGESTION_KIND_CHOICES)
    key = models.CharField(max_length=80)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["athlete", "field", "kind", "key"], name="unique_threshold_suggestion_dismissal"
            ),
        ]
        verbose_name_plural = "threshold suggestion dismissals"

    def __str__(self) -> str:
        return f"{self.athlete_id} {self.field} {self.kind} {self.key}"


class AcceptedThresholdCandidate(models.Model):
    """An athlete accepted a "rejected" Threshold suggestion - the candidate activity's implied
    value beat the sanity band, and the athlete confirmed it's real, not a sensor glitch. Must
    survive rebuild_history_stream/replay_full_history (both re-apply the sanity band against a
    *moving* reference and would reject the same candidate again without this override) - see
    threshold_history.py's _within_sanity_band callers, which bypass the band for an accepted
    (field, activity_id)."""

    athlete = models.ForeignKey(User, on_delete=models.CASCADE, related_name="accepted_threshold_candidates")
    field = models.CharField(max_length=20, choices=THRESHOLD_FIELD_CHOICES)
    activity = models.ForeignKey(Activity, on_delete=models.CASCADE, related_name="accepted_threshold_candidates")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["athlete", "field", "activity"], name="unique_accepted_threshold_candidate"
            ),
        ]
        verbose_name_plural = "accepted threshold candidates"

    def __str__(self) -> str:
        return f"{self.athlete_id} {self.field} {self.activity_id}"


class ExcludedThresholdCandidate(models.Model):
    """An athlete (or a coach with write access) excluded this activity from threshold detection
    for one field - its data is known to be wrong for that field (issue #616, e.g. a ride on an
    uncalibrated power meter). The mirror image of AcceptedThresholdCandidate: an excluded
    activity is never a candidate in any scan (live window, replay, rebuild, decay, suggestions,
    candidate statuses), even across a full rebuild, and wins over an acceptance of the same
    (field, activity). Its decay load comes from its heart rate instead of its power (see
    decay_load.py). Per field, so a run with a bad power sensor can still count for pace."""

    athlete = models.ForeignKey(User, on_delete=models.CASCADE, related_name="excluded_threshold_candidates")
    field = models.CharField(max_length=20, choices=THRESHOLD_FIELD_CHOICES)
    activity = models.ForeignKey(Activity, on_delete=models.CASCADE, related_name="excluded_threshold_candidates")
    set_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["athlete", "field", "activity"], name="unique_excluded_threshold_candidate"
            ),
        ]
        verbose_name_plural = "excluded threshold candidates"

    def __str__(self) -> str:
        return f"{self.athlete_id} {self.field} {self.activity_id}"


class BestEffortRecomputeJob(PrefixedIDModel):
    """Tracks an in-progress "recompute best efforts" run - see athletes/tasks.py's
    run_best_effort_recompute. Runs via Celery rather than synchronously (the original
    implementation was a StreamingHttpResponse generator) because a full account
    (thousands of activities) can take longer than gunicorn's sync-worker timeout; the
    frontend polls this row for progress instead, same pattern as dataexport's
    ExportJob/ImportJob.
    """

    id_prefix = "ber"

    # Kept as history, like ImportJob - not unique per athlete (recompute can be re-run,
    # e.g. after new activities land).
    athlete = models.ForeignKey(User, on_delete=models.CASCADE, related_name="best_effort_recompute_jobs")
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default="queued")
    # Blank means "all kinds" - mirrors the original endpoint's optional ?kind= query param.
    kind = models.CharField(max_length=20, choices=BestEffort.KIND_CHOICES, blank=True, default="")
    # Null until the candidate-activity count is known, then climbs to total_items - same
    # shape as ExportJob/ImportJob's total_items/processed_items.
    total_items = models.IntegerField(null=True, blank=True)
    processed_items = models.IntegerField(default=0)
    error_message = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.athlete_id} best-effort recompute ({self.status})"


class RunningPowerSourceRecomputeJob(PrefixedIDModel):
    """Issue #503 (phase 2): tracks an in-progress "re-designate every run's primary power
    source" run - see athletes/tasks.py's run_running_power_source_recompute. Runs via Celery
    rather than synchronously, same reasoning as BestEffortRecomputeJob above (a full account can
    take longer than gunicorn's sync-worker timeout) - the frontend polls this row for progress.
    """

    id_prefix = "rpr"

    athlete = models.ForeignKey(User, on_delete=models.CASCADE, related_name="running_power_source_recompute_jobs")
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default="queued")
    total_items = models.IntegerField(null=True, blank=True)
    processed_items = models.IntegerField(default=0)
    swapped_items = models.IntegerField(default=0)
    skipped_items = models.IntegerField(default=0)
    error_message = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.athlete_id} running-power-source recompute ({self.status})"


THRESHOLD_REBUILD_PHASE_CHOICES = [*THRESHOLD_FIELD_CHOICES, ("tss", "TSS")]


class ThresholdRebuildJob(PrefixedIDModel):
    """One queued run of the athlete-wide threshold-ledger/TSS rebuild that follows a merge - see
    athletes/threshold_rebuild.py. The merge itself only re-derives the target's own stats; this
    rebuild re-reads every later activity, which on an old activity takes minutes - past
    CloudFront's 120s origin timeout when it ran inside the merge request - so it runs as a
    Celery task after the merge and the frontend polls this row for progress. Mirrors
    backend_java's ThresholdRebuildJob - keep the two in sync.
    """

    id_prefix = "trb"

    athlete = models.ForeignKey(User, on_delete=models.CASCADE, related_name="threshold_rebuild_jobs")
    # The merge target the rebuild was queued for. SET_NULL: the job stays a valid record of the
    # rebuild if the activity is later deleted.
    activity = models.ForeignKey(
        Activity, on_delete=models.SET_NULL, null=True, blank=True, related_name="threshold_rebuild_jobs"
    )
    # Threshold field wire values, in rebuild order.
    fields = models.JSONField()
    from_date = models.DateField()
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default="queued")
    # Which step is running: a threshold field's ledger, then "tss". The counts restart each phase.
    phase = models.CharField(max_length=20, choices=THRESHOLD_REBUILD_PHASE_CHOICES, null=True, blank=True)  # noqa: DJ001 -- null until started, as in backend_java
    processed_items = models.IntegerField(default=0)
    total_items = models.IntegerField(null=True, blank=True)
    error_message = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.athlete_id} threshold rebuild ({self.status})"
