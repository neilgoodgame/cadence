from typing import Any

from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.db import models

from core.models import PrefixedIDModel
from core.race_distances import default_race_block_week_defaults
from courses.sections import SectionSettings


class UserManager(BaseUserManager["User"]):
    def create_user(self, email: str, password: str | None = None, **extra_fields: Any) -> "User":
        if not email:
            raise ValueError("Users must have an email address")
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email: str, password: str | None = None, **extra_fields: Any) -> "User":
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("is_active", True)
        extra_fields.setdefault("is_coach", True)
        return self.create_user(email, password, **extra_fields)


class User(PrefixedIDModel, AbstractBaseUser, PermissionsMixin):
    id_prefix = "usr"

    # How threshold_history.py's _implied_value derives an implied FTP from a bike activity.
    # twenty_min_test is the conventional estimate (best 20-min power * 0.95) - practical since it
    # only needs a 20-minute qualifying effort, but assumes a fixed ~5% fade out to 60 minutes
    # that doesn't hold for every athlete's actual power-duration curve. sixty_min_direct uses the
    # best 60-minute power directly (FTP's own textbook definition, no multiplier), at the cost of
    # only producing a candidate from activities long enough to have a real 60-minute window.
    FTP_CALCULATION_METHOD_CHOICES = [
        ("twenty_min_test", "20-minute test (best 20-min power x 0.95)"),
        ("sixty_min_direct", "60-minute direct (best 60-min power)"),
    ]

    email = models.EmailField(unique=True)
    name = models.CharField(max_length=150)
    handle = models.CharField(max_length=50, unique=True, null=True, blank=True)

    age = models.PositiveSmallIntegerField(null=True, blank=True)
    weight_kg = models.FloatField(null=True, blank=True)
    ftp = models.PositiveIntegerField(null=True, blank=True)
    critical_run_power = models.PositiveIntegerField(null=True, blank=True)
    threshold_pace = models.CharField(max_length=10, blank=True, default="")
    lthr = models.PositiveIntegerField(null=True, blank=True)
    max_hr = models.PositiveIntegerField(null=True, blank=True)
    # Optional - only used for the Karvonen heart-rate-reserve % shown on Activity
    # Analysis's Stats tab. Every other threshold on this model is required for its own
    # feature to work at all (zones, TSS); this one isn't, so it stays null until set.
    resting_hr = models.PositiveIntegerField(null=True, blank=True)
    is_coach = models.BooleanField(default=False)
    # App-level admin flag (the in-app Admin screen) - distinct from is_staff/is_superuser,
    # which gate Django's own built-in /admin/ site and are unrelated to this feature.
    is_admin = models.BooleanField(default=False)
    best_effort_top_n = models.PositiveSmallIntegerField(default=10)
    # Issue #597: running_pace-only override of best_effort_top_n above - independent of it, not
    # a fallback onto it. Defaults to 0 (unlimited) rather than mirroring best_effort_top_n's own
    # default of 10: a pace window can be an embedded split within a much longer activity (a
    # marathon's internal 1 km or 10 mile segment), which almost never ranks in an athlete's
    # genuine all-time top 10 for that window and so was getting computed and immediately
    # trimmed away by uploads/processing.py's _trim_kind_window in the same request - unlike
    # power/HR, which have no known equivalent gap, so their shared default is left alone.
    best_effort_top_n_running_pace = models.PositiveSmallIntegerField(default=0)
    # Issue #597: running_power/cycling_power-only override of best_effort_top_n - None (the
    # default) means "use best_effort_top_n", exactly the shared behavior before this field
    # existed. Unlike best_effort_top_n_running_pace above, this defaults to off (no override):
    # there's no known trimming gap for power, so adding this control shouldn't change any
    # existing athlete's behavior until they opt in via Preferences.
    best_effort_top_n_power = models.PositiveSmallIntegerField(null=True, blank=True)
    # Rolling-window threshold determination (see athletes/threshold_history.py): ftp/
    # critical_run_power/threshold_pace above are each the best qualifying effort within the
    # trailing threshold_window_days - not a one-way ratchet, a value drops automatically once
    # its source activity ages out of the window. 112 days = 16 weeks, matching this codebase's
    # existing "16w" best-efforts period bucket (athletes/views.py's BEST_EFFORT_PERIOD_DAYS).
    threshold_window_days = models.PositiveSmallIntegerField(default=112)
    # A candidate activity whose implied value deviates from the athlete's then-current value by
    # more than this percentage is treated as an outlier (e.g. corrupt power-meter data) and
    # excluded from consideration - see threshold_history.py's _within_sanity_band.
    threshold_sanity_pct = models.PositiveSmallIntegerField(default=30)
    # How many days before a threshold's current source activity ages out of the window the
    # Threshold suggestions feature warns the athlete (see athletes/threshold_history.py's
    # upcoming_drop) - 0 = off. See upcoming_drop's own docstring for the <84-day window scaling
    # this doesn't itself encode (that's a function of threshold_window_days, computed at read
    # time, not stored).
    THRESHOLD_WARNING_DAYS_CHOICES = [(14, "14 days"), (21, "21 days"), (28, "28 days"), (0, "Off")]
    threshold_warning_days = models.PositiveSmallIntegerField(choices=THRESHOLD_WARNING_DAYS_CHOICES, default=21)
    # Threshold decay (issue #485, docs/plans/threshold-decay.md): once a threshold's anchoring
    # evidence ages out of threshold_window_days, its value eases down a decay curve instead of
    # jumping straight to the next-best candidate - see athletes/threshold_decay.py's simulate().
    # Off for everyone for now, including new athletes - this slice only wires the mechanism, with
    # no staleness-display/settings-API/daily-job/frontend support yet, so flipping new-athlete
    # default to on (the design doc's own eventual recommendation) is deferred to a later slice
    # once the rest of the feature is actually visible/controllable. Also avoids every existing
    # test's default-constructed athlete silently exercising the new decay path instead of the
    # one it was written against - confirmed the hard way (hundreds of unrelated test failures)
    # when this was briefly `default=True` during development.
    threshold_decay_enabled = models.BooleanField(default=False)
    threshold_decay_tau_days = models.PositiveSmallIntegerField(default=25)
    threshold_decay_min_pct = models.PositiveSmallIntegerField(default=3)
    threshold_decay_max_pct = models.PositiveSmallIntegerField(default=12)
    # Aerobic decoupling qualification thresholds (see uploads/processing.py's
    # check_decoupling_qualification) - the defaults match the design spec's own fixed limits.
    # Read at compute time (ingest/recompute), same "not retroactive until recomputed"
    # convention as threshold_window_days/threshold_sanity_pct above - changing these doesn't
    # repaint already-scored activities on its own.
    decoupling_vi_limit_bike = models.FloatField(default=1.06)
    decoupling_vi_limit_run = models.FloatField(default=1.04)
    decoupling_if_limit = models.FloatField(default=0.85)
    decoupling_min_steady_minutes = models.PositiveSmallIntegerField(default=60)
    # Minutes trimmed off the start of the recording before the steady window is measured (see
    # uploads/processing.py's _steady_window_start_index) - a flat per-athlete default, overridden
    # per-activity by decoupling_use_workout_warmup below when it applies.
    decoupling_warmup_minutes = models.PositiveSmallIntegerField(default=5)
    # When true, an activity matched to a designed workout whose first step is a warmup with a
    # known duration trims exactly that duration instead of decoupling_warmup_minutes - see
    # uploads/processing.py's _matched_workout_warmup_seconds. Falls back to
    # decoupling_warmup_minutes when unmatched, or the matched workout has no warmup step.
    decoupling_use_workout_warmup = models.BooleanField(default=False)
    # Heat-confound flags for the same decoupling card (see uploads/processing.py's
    # compute_decoupling) - two independent severity tiers, both read from air/skin temp only
    # (not core, which drifts up from sustained effort alone on any long session regardless of
    # weather). Warm is an OR (either signal elevated is enough to caveat the reading); hot is
    # an AND (both have to be elevated - a stricter bar).
    decoupling_warm_air_temp = models.FloatField(default=25.0)
    decoupling_warm_skin_temp = models.FloatField(default=33.0)
    decoupling_hot_air_temp = models.FloatField(default=30.0)
    decoupling_hot_skin_temp = models.FloatField(default=34.0)
    ftp_calculation_method = models.CharField(
        max_length=20, choices=FTP_CALCULATION_METHOD_CHOICES, default="twenty_min_test"
    )
    # Races feature preferences (see races/blocks.py). Training-block length for an A race;
    # the B/C "around the race" window is a fixed 5 weeks regardless of this setting.
    RACE_BLOCK_WEEKS_CHOICES = [(12, "12 weeks"), (16, "16 weeks"), (20, "20 weeks"), (24, "24 weeks")]
    race_block_weeks = models.PositiveSmallIntegerField(choices=RACE_BLOCK_WEEKS_CHOICES, default=16)
    # Per-distance-bucket training-block-length defaults (races.blocks.resolve_block_weeks) -
    # pre-fills a new A race's block length based on its distance, ahead of the flat
    # race_block_weeks fallback above. Keys are core.race_distances.RACE_DISTANCE_BUCKETS' own
    # keys; a missing/null key for a given bucket falls back to race_block_weeks.
    race_block_week_defaults = models.JSONField(default=default_race_block_week_defaults)
    RACE_KEY_SESSION_CAP_CHOICES = [(n, str(n)) for n in (6, 8, 10, 12, 15, 20)]
    race_key_session_cap = models.PositiveSmallIntegerField(choices=RACE_KEY_SESSION_CAP_CHOICES, default=10)
    # Course-section preferences - every setting courses.sections.SectionSettings takes, with
    # the same defaults. Sections are calculated on every course read, so a change here applies
    # the next time a course is viewed; nothing is recomputed.
    section_algorithm = models.CharField(max_length=20, default="douglas_peucker")
    section_flat_max_pct = models.FloatField(default=1.0)
    section_steep_min_pct = models.FloatField(default=4.0)
    section_fit_tolerance_m = models.FloatField(default=2.0)
    section_min_length_m = models.FloatField(default=250.0)
    section_keep_min_rise_m = models.FloatField(default=5.0)
    section_spike_window_m = models.FloatField(default=30.0)
    section_smoothing_window_m = models.FloatField(default=100.0)
    section_resample_step_m = models.FloatField(default=10.0)
    # Which running-power reading to trust when a FIT file carries both: a watch's own
    # accelerometer-based estimate (e.g. Garmin Running Power) and a third-party footpod's
    # (e.g. Stryd). The two commonly disagree substantially - native running-power algorithms
    # tend to read meaningfully higher than Stryd for the same effort - so this is a deliberate
    # choice, not a fallback preference: the non-selected source is completely ignored at parse
    # time (uploads/processing.py::_select_running_power_source), not used when the selected one
    # is momentarily missing. Every consumer of running power downstream (best efforts, TSS/
    # derived stats, critical_run_power's rolling-window threshold) re-checks a run activity's
    # own Activity.power_source against this *current* preference before trusting its power data
    # - not just at ingest time - so switching this later correctly stops an already-imported
    # activity's stale-preference power from counting, without needing to re-upload it.
    RUNNING_POWER_SOURCE_CHOICES = [
        ("stryd", "Stryd"),
        ("native", "Native (e.g. Garmin Running Power)"),
    ]
    max_running_power_watts = models.IntegerField(default=1000, db_default=1000)
    running_power_source = models.CharField(max_length=10, choices=RUNNING_POWER_SOURCE_CHOICES, default="stryd")
    # Issue #499/#503 (phase 1): bike-power equivalent of running_power_source above - which
    # source (pedals/trainer) to prefer when attaching a second power stream decides a default
    # primary (activities/activity_source_service.py::attach_stream). "any" (the default)
    # keeps today's behaviour - no preference applied, attach never auto-swaps.
    BIKE_POWER_SOURCE_CHOICES = [
        ("pedals", "Pedals"),
        ("trainer", "Trainer"),
        ("any", "Any"),
    ]
    bike_power_source = models.CharField(max_length=10, choices=BIKE_POWER_SOURCE_CHOICES, default="any")
    # Issue #503 (phase 3): HR equivalent of bike_power_source above - which tagged source
    # (strap/wrist) to prefer when attaching a second heartrate stream decides a default primary
    # (activities/activity_source_service.py::attach_stream). "any" (the default) keeps today's
    # behaviour - no preference applied, attach never auto-swaps. Unlike bike_power_source,
    # there's no classify()-by-device equivalent for heartrate - this only ever matters when a
    # stream was manually tagged with source_kind at attach time.
    HR_SOURCE_CHOICES = [
        ("strap", "Strap"),
        ("wrist", "Wrist"),
        ("any", "Any"),
    ]
    hr_source = models.CharField(max_length=10, choices=HR_SOURCE_CHOICES, default="any")
    # Issue #503 (phase 3): cadence equivalent.
    CADENCE_SOURCE_CHOICES = [
        ("pedals", "Pedals"),
        ("trainer", "Trainer"),
        ("watch", "Watch"),
        ("any", "Any"),
    ]
    cadence_source = models.CharField(max_length=10, choices=CADENCE_SOURCE_CHOICES, default="any")
    # Issue #498: what on-ingest overlap detection should do with this athlete's uploads by
    # default, whenever a request doesn't specify on_overlap itself - including scheduled Garmin
    # syncs, which have no request to carry the option at all. Defaults to "off" so existing
    # import behaviour is unchanged until the athlete opts in.
    OVERLAP_HANDLING_CHOICES = [
        ("off", "Off"),
        ("flag", "Flag"),
        ("mark", "Mark"),
        ("merge", "Merge"),
    ]
    overlap_handling = models.CharField(max_length=10, choices=OVERLAP_HANDLING_CHOICES, default="off")
    # Auto-match naming preferences (uploads/processing.py's attempt_workout_match) - both
    # default off so existing device-derived activity names are untouched unless opted in.
    # append_match_date_to_name only has an effect when rename_matched_activities is also on.
    rename_matched_activities = models.BooleanField(default=False)
    append_match_date_to_name = models.BooleanField(default=False)
    # Independent of the naming preferences above - copies the matched Workout's tags
    # (workouts/models.py's Workout.tags, a plain list of names) onto the activity.
    copy_matched_workout_tags = models.BooleanField(default=False)
    # Governs a *new import's* laps only (attempt_workout_match, right after a match is found) -
    # not retroactive. "matched_workout" derives laps from the matched Workout's own step
    # boundaries (activities/lap_derivation.py) instead of the device's own FIT-file lap
    # markers, since a device lap and a workout step don't reliably line up 1:1 (a trailing
    # "stop recording" lap, a skipped rep, an extra lap press). "original" keeps today's
    # behavior - laps straight from the file, unlinked to any workout step. Either way, an
    # already-matched activity's laps can be re-derived on demand via
    # POST /v1/activities/{id}/regenerate-laps regardless of this preference's current value.
    LAP_SOURCE_CHOICES = [
        ("matched_workout", "Matched workout"),
        ("original", "Original (FIT file)"),
    ]
    lap_source = models.CharField(max_length=20, choices=LAP_SOURCE_CHOICES, default="matched_workout")

    # Applied as a new Shoe's limit_km whenever one isn't given explicitly - both the single
    # "Add shoe" form (when its own field is left blank) and the gear CSV import (which has no
    # field for it at all, see gear/views.py's ShoeImportView). Purely a default, not a
    # constraint - an individual shoe's limit_km can still be edited to anything afterwards.
    default_shoe_limit_km = models.PositiveIntegerField(default=800)

    # Gates high-trust actions (full-account export/import - see dataexport/views.py's
    # _require_email_verified) behind a confirmed email address. Every account here goes
    # through the password-signup flow (RegisterView rejects social signup for now), so this
    # always starts false and is only ever flipped by EmailVerificationToken.verify - unlike
    # backend_java's User.emailVerified, which social signups get pre-set to true.
    email_verified = models.BooleanField(default=False)

    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    date_joined = models.DateTimeField(auto_now_add=True)

    # Synthetic account with no real inbox and no usable password, created via the "virtual
    # coach" flow (accounts.delegation.create_virtual_coach) for an MCP client to authenticate
    # as. Never logs into the web app - can only authenticate via the delegated personal access
    # token minted alongside it. Restricted to exactly one coach relationship (see
    # ShareListCreateView.post's guard); a real coach is not restricted this way.
    is_virtual = models.BooleanField(default=False)

    objects = UserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["name"]

    def __str__(self) -> str:
        return self.email

    def best_effort_top_n_for_kind(self, kind: str) -> int:
        """The effective top-N to apply for a given best-effort kind, resolving the per-kind
        overrides above (issue #597) - every write-time trim and read-time cap should go
        through this rather than reading best_effort_top_n/best_effort_top_n_running_pace/
        best_effort_top_n_power directly, so the fallback rule (null power override defers to
        the flat setting; HR has no override at all) only lives in one place."""
        if kind == "running_pace":
            return self.best_effort_top_n_running_pace
        if kind in ("running_power", "cycling_power"):
            return self.best_effort_top_n_power if self.best_effort_top_n_power is not None else self.best_effort_top_n
        return self.best_effort_top_n

    def section_settings(self) -> SectionSettings:
        return SectionSettings(
            algorithm=self.section_algorithm,
            flat_max_pct=self.section_flat_max_pct,
            steep_min_pct=self.section_steep_min_pct,
            fit_tolerance_m=self.section_fit_tolerance_m,
            min_section_m=self.section_min_length_m,
            keep_min_rise_m=self.section_keep_min_rise_m,
            spike_window_m=self.section_spike_window_m,
            smoothing_window_m=self.section_smoothing_window_m,
            resample_step_m=self.section_resample_step_m,
        )

    def set_section_settings(self, settings: SectionSettings) -> None:
        self.section_algorithm = settings.algorithm
        self.section_flat_max_pct = settings.flat_max_pct
        self.section_steep_min_pct = settings.steep_min_pct
        self.section_fit_tolerance_m = settings.fit_tolerance_m
        self.section_min_length_m = settings.min_section_m
        self.section_keep_min_rise_m = settings.keep_min_rise_m
        self.section_spike_window_m = settings.spike_window_m
        self.section_smoothing_window_m = settings.smoothing_window_m
        self.section_resample_step_m = settings.resample_step_m


class PersonalAccessToken(PrefixedIDModel):
    id_prefix = "tok"

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="access_tokens")
    name = models.CharField(max_length=150)
    # First chars of the secret (e.g. "cad_pat_7Qda"), shown in listings for recognition.
    prefix = models.CharField(max_length=20, db_index=True)
    hashed_secret = models.CharField(max_length=64)
    scopes = models.JSONField(default=list)
    created = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateField(null=True, blank=True)
    last_used = models.DateField(null=True, blank=True)
    # Whose data this token authorizes, when it differs from `user` - a coach's (real or
    # virtual) token scoped to a specific athlete via an active UserRelationship at creation
    # time (see accounts.delegation.require_active_coach_access). Null for an ordinary
    # self-scoped token. `delegated_athlete_id` (the plain column) is what auth-path code reads
    # to avoid an extra join on every request; `delegated_athlete` is the full relation.
    delegated_athlete = models.ForeignKey(
        User, on_delete=models.CASCADE, null=True, blank=True, related_name="delegated_tokens"
    )

    def __str__(self) -> str:
        return f"{self.name} ({self.prefix}…)"


class EmailVerificationToken(PrefixedIDModel):
    """A one-time-use token proving control of the email address on a password-based account -
    mirrors backend_java's EmailVerificationToken exactly (same table shape, same hashed-secret
    scheme as PersonalAccessToken above: only the raw value mailed to the athlete can complete
    verification, nothing recoverable from the row itself). See
    accounts/email_verification.py.
    """

    id_prefix = "evt"

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="email_verification_tokens")
    hashed_secret = models.CharField(max_length=64, unique=True)
    created = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)

    def is_usable(self, now) -> bool:
        return self.used_at is None and now < self.expires_at

    def __str__(self) -> str:
        return f"verification token for {self.user_id}"


class UserRelationship(models.Model):
    ROLE_VIEWER = "viewer"
    ROLE_COACH = "coach"
    ROLE_CHOICES = [(ROLE_VIEWER, "Viewer"), (ROLE_COACH, "Coach")]

    STATUS_PENDING = "pending"
    STATUS_ACTIVE = "active"
    STATUS_CHOICES = [(STATUS_PENDING, "Pending"), (STATUS_ACTIVE, "Active")]

    id = models.CharField(primary_key=True, max_length=40, editable=False)
    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name="shares_granted")
    grantee = models.ForeignKey(User, on_delete=models.CASCADE, related_name="shares_received")
    role = models.CharField(max_length=10, choices=ROLE_CHOICES)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["owner", "grantee"], name="unique_owner_grantee"),
        ]

    def __str__(self) -> str:
        return f"{self.owner_id} -> {self.grantee_id} ({self.role})"

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self.id:
            from core.models import generate_id

            self.id = generate_id("rel")
        super().save(*args, **kwargs)
