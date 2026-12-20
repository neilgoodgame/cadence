/** How the backend derives an implied FTP from a bike activity - "twenty_min_test" (best 20-min
 * power * 0.95, the conventional estimate) or "sixty_min_direct" (best 60-min power directly,
 * FTP's own textbook definition, no multiplier - needs a longer qualifying effort). */
export type FtpCalculationMethod = "twenty_min_test" | "sixty_min_direct";

/** Which running-power reading to trust when a FIT file carries both: a watch's own
 * accelerometer-based estimate ("native", e.g. Garmin Running Power) and a third-party
 * footpod's ("stryd"). The two commonly disagree substantially - native running-power
 * algorithms tend to read meaningfully higher than Stryd for the same effort - so this is a
 * deliberate choice, not a fallback preference: the non-selected source is completely ignored
 * at parse time, not used when the selected one is momentarily missing. */
export type RunningPowerSource = "stryd" | "native";

/** Which bike power reading should become primary when a Zwift/trainer and a Garmin/pedal
 * recording of the same ride both exist as sources on an activity - consulted at attach time
 * and as an FTP-candidate filter, not re-resolved retroactively for activities already
 * imported. "any" (default) means no preference - attach never auto-swaps. */
export type BikePowerSource = "pedals" | "trainer" | "any";

/** Which heartrate reading should become primary when a chest strap and a wrist-optical
 * recording of the same activity both exist as sources. Unlike BikePowerSource, there's no
 * automatic device classification for heartrate, so this only ever matters when the athlete
 * manually tags source_kind when attaching. "any" (default) means no preference. */
export type HrSource = "strap" | "wrist" | "any";

/** Cadence equivalent of HrSource - pedals, trainer, or watch. Same caveat: no automatic
 * classification, only ever meaningful via a manually supplied source_kind at attach time. */
export type CadenceSource = "pedals" | "trainer" | "watch" | "any";

/** Where a matched activity's laps come from: "matched_workout" (default) derives them by
 * slicing the activity's Record stream at the workout's own step boundaries, discarding the
 * device's raw FIT-file laps; "original" leaves the device's own laps untouched. Only governs
 * *new* imports - see Lap.workout_step_id and the "regenerate laps" action for existing
 * activities. */
export type LapSource = "matched_workout" | "original";

/** What on-ingest overlap detection does by default when a newly-imported activity turns out to
 * overlap one this athlete already has (e.g. the same ride uploaded once from Zwift and once
 * from Garmin) - see GET /v1/activities/overlaps. A per-request `on_overlap` on POST
 * /v1/activities, POST /v1/activities/batch, or POST /v1/garmin/sync overrides this for just
 * that import. "merge" is accepted but not yet implemented (issue #501) - it currently behaves
 * exactly like "flag". */
export type OverlapHandling = "off" | "flag" | "mark" | "merge";

export interface Athlete {
  id: string;
  name: string;
  email: string;
  /** True immediately for social signups; false for a password signup until they redeem the
   * link sent by POST /v1/auth/register (or resend one via /v1/auth/resend-verification). */
  email_verified: boolean;
  age: number | null;
  weight_kg: number | null;
  ftp: number | null;
  critical_run_power: number | null;
  threshold_pace: string | null;
  /** Trailing window (days) a threshold's best qualifying effort must fall within to count -
   * default 112 (16 weeks). */
  threshold_window_days: number;
  /** Per-candidate outlier filter: an effort implying more than this % deviation from the
   * then-current value is excluded (e.g. corrupt power-meter data) - default 30. */
  threshold_sanity_pct: number;
  /** Days before a threshold's current source activity ages out of the window that the
   * Threshold suggestions feature warns about it - 14/21/28, or 0 = off. See
   * ThresholdSuggestion's "upcoming_drop" kind. */
  threshold_warning_days: number;
  /** Once a threshold's anchoring evidence ages out of threshold_window_days, ease its value
   * down a decay curve instead of dropping straight to the next-best candidate. Off for every
   * athlete by default - the staleness display, suggestion wording, and ledger kind="decayed"
   * handling only partially exist yet (issue #485). */
  threshold_decay_enabled: boolean;
  /** Decay time constant in days - roughly how long it takes to ease 63% of the way to the
   * target. 7-90, default 25. */
  threshold_decay_tau_days: number;
  /** Minimum % the value can ease down even with training fully maintained - 0-10, default 3. */
  threshold_decay_min_pct: number;
  /** Maximum % the value can ease down with no qualifying training at all - 0-30, default 12. */
  threshold_decay_max_pct: number;
  /** Aerobic decoupling qualification thresholds - read at compute time (ingest/recompute),
   * not retroactive: changing these doesn't repaint already-scored activities on its own. */
  decoupling_vi_limit_bike: number;
  decoupling_vi_limit_run: number;
  decoupling_if_limit: number;
  decoupling_min_steady_minutes: number;
  /** Minutes trimmed off the start of the recording before the steady window is measured -
   * overridden per-activity by decoupling_use_workout_warmup when it applies. */
  decoupling_warmup_minutes: number;
  /** When true, an activity matched to a designed workout whose first step is a warmup with a
   * known duration trims exactly that duration instead of decoupling_warmup_minutes. Falls back
   * to decoupling_warmup_minutes when unmatched, or the matched workout has no warmup step. */
  decoupling_use_workout_warmup: boolean;
  /** Heat-confound flags for the same decoupling card - two independent severity tiers, both
   * read from air/skin temp only (not core, which drifts up from sustained effort alone on any
   * long session regardless of weather). Both warm and hot are an OR (either signal elevated
   * is enough). */
  decoupling_warm_air_temp: number;
  decoupling_warm_skin_temp: number;
  decoupling_hot_air_temp: number;
  decoupling_hot_skin_temp: number;
  lthr: number | null;
  max_hr: number | null;
  /** Optional - only used for the Karvonen heart-rate-reserve % stat on Activity Analysis. */
  resting_hr: number | null;
  best_effort_top_n: number;
  /** Issue #597: running_pace-only override of best_effort_top_n, independent of it. Defaults
   * to 0 (unlimited), unlike best_effort_top_n's own default of 10 - a pace window can be an
   * embedded split within a much longer activity (e.g. a marathon's internal 1 km split), which
   * almost never ranks in an athlete's all-time top 10 and so was getting trimmed away before
   * this existed. */
  best_effort_top_n_running_pace: number;
  /** Issue #597: running_power/cycling_power-only override of best_effort_top_n. null means
   * "use best_effort_top_n" - unlike best_effort_top_n_running_pace above, this defaults to
   * null (off): there's no known trimming gap for power. */
  best_effort_top_n_power: number | null;
  ftp_calculation_method: FtpCalculationMethod;
  running_power_source: RunningPowerSource;
  bike_power_source: BikePowerSource;
  hr_source: HrSource;
  cadence_source: CadenceSource;
  is_coach: boolean;
  is_admin: boolean;
  /** When an upload auto-matches a scheduled workout, replace the activity's name with the
   * workout's name instead of leaving the device/default name. */
  rename_matched_activities: boolean;
  /** Also appends " - YYYY-MM-DD" to the matched name. Only has an effect when
   * rename_matched_activities is also true. */
  append_match_date_to_name: boolean;
  /** When an upload auto-matches a scheduled workout, also copies the workout's tags onto the
   * activity. Independent of the naming preferences above. */
  copy_matched_workout_tags: boolean;
  lap_source: LapSource;
  overlap_handling: OverlapHandling;
  /** Applied as a new shoe's limit_km whenever one isn't given explicitly - both the single
   * "Add shoe" form and the gear CSV import. */
  default_shoe_limit_km: number;
  /** The last-resort fallback for an A race's training-block length - 12/16/20/24, used only
   * when that race has no explicit block_weeks_requested of its own and no matching entry in
   * race_block_week_defaults. A standalone B/C race (no resolved parent) gets a fixed 5-week
   * window regardless of this setting; a B/C race inside an upcoming A race's block inherits
   * that A block's start, which this setting does govern. */
  race_block_weeks: number;
  /** Per-distance-bucket training-block-length defaults, keyed by RACE_DISTANCE_BUCKETS' own
   * keys ("5k"/"10k"/"10mi"/"half"/"marathon"/"ultra") - pre-fills a new A race's block length
   * based on its own distance, ahead of the race_block_weeks fallback above. */
  race_block_week_defaults: Record<string, number>;
  /** Maximum key sessions returned per race block. */
  race_key_session_cap: number;
  /** How courses are split into sections - see CourseSectionSettings. */
  course_section_settings: CourseSectionSettings;
}

export interface TokenResponse {
  access_token: string;
  refresh_token: string;
  token_type: string;
  expires_in: number;
  scope: string;
}

export interface AuthResponse {
  athlete: Athlete;
  tokens: TokenResponse;
}

export interface DelegatedTokenResponse {
  token: string;
  token_type: string;
  expires_in: number;
}

export interface CoachedAthlete {
  relationship_id: string;
  user_id: string;
  name: string;
  role: ShareRole;
  compliance: number;
  tsb: number;
  last_activity_at: string | null;
}

export interface Share {
  id: string;
  name: string;
  handle: string | null;
  role: ShareRole;
  status: "pending" | "active";
  since: string;
  is_virtual: boolean;
}

export interface Contexts {
  self: Athlete;
  coaching: CoachedAthlete[];
  coached_by: Share[];
}

export interface ApiErrorBody {
  error: {
    type: string;
    code: string;
    message: string;
    param: string | null;
  };
}

export class ApiError extends Error {
  readonly type: string;
  readonly code: string;
  readonly param: string | null;
  readonly status: number;

  constructor(status: number, body: ApiErrorBody) {
    super(body.error.message);
    this.status = status;
    this.type = body.error.type;
    this.code = body.error.code;
    this.param = body.error.param;
  }
}

/** multisport/transition only occur on activities imported from a multisport FIT file. */
export type Sport = "bike" | "run" | "swim" | "walk" | "row" | "multisport" | "transition";
export type Environment = "outdoor" | "indoor";
export type DistanceSource = "gps" | "footpod" | "trainer" | "manual";
export type ZoneType = "heart_rate" | "bike_power" | "run_power" | "pace";
export type ShareRole = "viewer" | "coach";

/** The cursor-paginated envelope - only GET /v1/activities uses this. */
export interface List<T> {
  object: "list";
  has_more: boolean;
  next_cursor: string | null;
  data: T[];
}

/** The plain `{data: [...]}` wrapper every other list endpoint (laps, tags, zones, ...) uses. */
export interface DataList<T> {
  data: T[];
}

export type ThresholdFieldName = "ftp" | "critical_run_power" | "threshold_pace";

/** An activity excluded from one field's threshold detection (issue #616) - e.g. a ride on an
 * uncalibrated power meter. See createThresholdExclusion in openapi.yaml. */
export interface ThresholdExclusion {
  field: ThresholdFieldName;
  activity_id: string;
  activity_name: string;
  activity_date: string;
  set_by_user_id: string | null;
  created_at: string;
}

/** One ledger row in a ThresholdExclusionEffect's before/after diff. */
export interface ThresholdExclusionLedgerRow {
  kind: "measured" | "manual" | "decayed";
  source_activity_id: string | null;
  effective_from: string;
  current_from: string;
  /** Watts for ftp/critical_run_power, "M:SS" for threshold_pace. */
  value: number | string | null;
}

/** What excluding an activity (or removing its exclusion) changed - or, with preview, would
 * change - in the field's history from the activity's date on. */
export interface ThresholdExclusionEffect {
  field: ThresholdFieldName;
  activity_id: string;
  /** The activity's state after this call. */
  excluded: boolean;
  /** True if nothing was saved. */
  preview: boolean;
  value_before: number | string | null;
  value_after: number | string | null;
  rows_removed: ThresholdExclusionLedgerRow[];
  rows_added: ThresholdExclusionLedgerRow[];
}

/** One row associated with this activity, in one of two ways distinguished by
 * source_activity_id - see Activity.threshold_history. source_activity_id equal to this
 * activity's own id means this activity's own effort produced the row; a *different* id means
 * this activity's own ingest/recompute pass is what revealed an earlier, dormant effort as the
 * new current value once its window rival aged out. */
export interface ThresholdHistoryEntry {
  field: ThresholdFieldName;
  /** Watts for ftp/critical_run_power, "M:SS" for threshold_pace. */
  value: number | string;
  is_current: boolean;
  source_activity_id: string | null;
}

/** One field's current state - GET /v1/athletes/{id}/thresholds. */
export interface ThresholdSummaryEntry {
  value: number | string | null;
  previous_value: number | string | null;
  source_activity_id: string | null;
  /** Null for an auto-derived value (source_activity_id is populated instead). For a
   * manually-entered value, the id of whoever set it - equal to this athlete's own id for a
   * self-edit, a different user's id if a coach set it on their behalf. */
  set_by_user_id: string | null;
  effective_from: string | null;
  /** The source activity has aged out of the trailing window - surfaced, never silently
   * auto-corrected. Recomputes on the next activity, or via a manual refresh. */
  stale: boolean;
  /** How this value was determined: measured (the best qualifying effort within the window),
   * manual (set directly via PATCH /v1/athletes/{id}), or decayed (eased down from a measured/
   * manual value that aged out - issue #485; only possible when threshold_decay_enabled, which
   * defaults to off). Null with no entry at all. */
  kind: "measured" | "manual" | "decayed" | null;
  /** Present only when kind === "decayed" - the anchor it's easing from and the value it's
   * easing towards. Null otherwise, including for an athlete whose own
   * threshold_decay_enabled is currently false (a leftover decayed row from when it was on
   * still gets a correctly-computed object). */
  decay: {
    anchor_value: number | string;
    anchor_effective_from: string;
    decaying_since: string;
    target: number | string;
  } | null;
}

export interface ThresholdsSummary {
  ftp: ThresholdSummaryEntry;
  critical_run_power: ThresholdSummaryEntry;
  threshold_pace: ThresholdSummaryEntry;
}

/** One row of the full ledger for a field - GET /v1/athletes/{id}/threshold-history?field=...
 * effective_from is the qualifying activity's own date; current_from is the date this row
 * actually became the recorded current value - the two can differ (see current_from's own
 * usage in ThresholdHistoryIndicator/ThresholdHistoryScreen for why). */
export interface ThresholdHistoryPoint {
  value: number | string;
  source_activity_id: string | null;
  /** Null for an auto-derived row (source_activity_id is populated instead). For a
   * manually-entered row, the id of whoever set it - equal to this athlete's own id for a
   * self-edit, a different user's id if a coach set it on their behalf. */
  set_by_user_id: string | null;
  effective_from: string;
  current_from: string;
  /** True for a backdated manual row that never became the live value - a later row already
   * existed, or it was already outside threshold_window_days as of the date it was saved. Still
   * used by any activity-scoped lookup in its span - just excluded from "current" everywhere
   * else. See PATCH /v1/athletes/{id}'s effective_from. */
  is_correction_only: boolean;
  /** When this row was actually saved - distinct from effective_from for a backdated manual
   * row, where the ledger shows both ("effective 1 Nov · entered 3 Nov" - issue #505). */
  created_at: string;
  /** See ThresholdSummaryEntry.kind - never null here, since a row only exists once it has one. */
  kind: "measured" | "manual" | "decayed";
}

export interface ThresholdHistoryResponse {
  field: ThresholdFieldName;
  data: ThresholdHistoryPoint[];
}

export type ThresholdSuggestionKind = "rejected" | "upcoming_drop" | "race_will_refresh";

/** One actionable Threshold suggestion - GET /v1/athletes/{id}/threshold-suggestions. Shape
 * varies by `kind`: the backend returns a plain dict per suggestion, not a fixed serializer, so
 * fields that don't apply to a given kind are entirely absent rather than null - `id` ("field:
 * kind:key") and `field`/`kind` are the only ones always present. `current`/`proposed` are
 * watts for ftp/critical_run_power, "M:SS" for threshold_pace - same dual-typed convention as
 * ThresholdHistoryPoint.value. `implied_from` is rejected-only; `expiry_date`/`days_left`/
 * `race` are upcoming_drop/race_will_refresh-only. */
export interface ThresholdSuggestion {
  id: string;
  field: ThresholdFieldName;
  kind: ThresholdSuggestionKind;
  current?: number | string;
  proposed?: number | string | null;
  delta_pct?: number | null;
  decays?: boolean;
  activity_id?: string | null;
  activity_date?: string;
  implied_from?: { window: string; value: number };
  expiry_date?: string;
  days_left?: number;
  race?: { id: string; name: string; date: string };
}

export type DecouplingReason =
  | "sport"
  | "no_power"
  | "variable"
  | "intensity"
  | "short"
  | "hr_coverage"
  | "power_coverage"
  | "no_threshold";

export interface DecouplingHalf {
  start_s: number | null;
  end_s: number | null;
  power: number | null;
  hr: number | null;
  /** W/bpm. */
  ef: number | null;
}

/** One (threshold, window_s) cell of an activity's own durability - best mean-max power that
 * starts after `threshold` of accumulated fatigue (kJ for bike, minutes for run) is reached. */
export interface ActivityDurabilityRow {
  threshold: number;
  window_s: number;
  power: number;
  start_offset_s: number;
}

/** GET /v1/athletes/{id}/durability - see screens/bestEfforts/durability.ts for the frontend
 * assembly/formatting layer built on top of this. */
export interface DurabilitySession {
  activity_id: string;
  name: string;
  date: string;
  sport: "ride" | "run";
  decoupling_pct: number;
  /** Whole-window EF (avg power / avg HR). */
  ef: number | null;
  ef_first: number;
  ef_second: number;
  steady_seconds: number;
  hot: boolean;
  avg_temp: number | null;
  avg_core: number | null;
}

export interface DurabilityRollingPoint {
  date: string;
  decoupling_pct: number;
  ef: number | null;
}

export interface DurabilitySummary {
  count: number;
  last28_avg: number | null;
  prev28_avg: number | null;
  /** last28_avg excluding hot sessions. */
  last28_cool_avg: number | null;
  last28_ef: number | null;
  prev28_ef: number | null;
}

export interface DurabilityCell {
  window_s: number;
  threshold: number;
  power: number;
  /** null for the Fresh (threshold=0) column's own cell is never produced - that one is always
   * 100 - this is null only when there's no threshold=0 row to compare against at all. */
  pct_of_fresh: number | null;
  activity_id: string;
  activity_name: string;
  date: string;
}

export interface DurabilitySportSection {
  basis: "kj" | "minutes";
  thresholds: number[];
  windows: number[];
  cells: DurabilityCell[];
}

export interface DurabilityResponse {
  sessions: DurabilitySession[];
  rolling: { ride?: DurabilityRollingPoint[]; run?: DurabilityRollingPoint[] };
  summary: DurabilitySummary;
  durability: { ride?: DurabilitySportSection; run?: DurabilitySportSection };
}

export interface Activity {
  id: string;
  athlete_id: string;
  sport: Sport;
  environment: Environment;
  has_gps: boolean;
  name: string;
  start_date: string;
  source: string;
  /** Recording device from the file's metadata (FIT file_id), e.g. "Zwift" or
   * "Garmin Edge 830"; empty when the format doesn't carry it (GPX/TCX). */
  device: string;
  moving_time: number;
  distance_km: number;
  distance_source: DistanceSource;
  /** Which of the two candidate running-power readings this run's power was actually resolved
   * from (native vs Stryd) - null for every non-FIT/non-run activity, where there's no such
   * ambiguity to record. See Athlete.running_power_source. */
  power_source: RunningPowerSource | null;
  avg_power: number | null;
  norm_power: number | null;
  intensity: number | null;
  tss: number;
  avg_hr: number | null;
  max_hr: number | null;
  ascent: number | null;
  max_power: number | null;
  avg_cadence: number | null;
  max_cadence: number | null;
  /** km/h. */
  max_speed: number | null;
  /** Metres. */
  total_descent: number | null;
  /** Metres. */
  elevation_min: number | null;
  /** Metres. */
  elevation_max: number | null;
  /** Power-based estimate only; null for activities with no power data. */
  calories: number | null;
  /** Edwards' TRIMP - sum over HR zones of (minutes in zone * zone number 1-5). */
  trimp: number | null;
  /** Mean % of power from the left leg (dual-sided power meters only). Right % is 100 minus this. */
  avg_left_balance_pct: number | null;
  /** Every ThresholdHistory ledger entry associated with this activity, either as its own
   * source or as something this activity's ingest revealed - empty for the vast majority of
   * activities. `is_current` is false once a later activity's effort has superseded this one
   * for the same field. See ThresholdHistoryIndicator and ThresholdHistoryEntry. */
  threshold_history: ThresholdHistoryEntry[];
  start_weight_kg: number | null;
  end_weight_kg: number | null;
  fluids_ml: number | null;
  avg_air_temp: number | null;
  avg_humidity: number | null;
  /** Garmin device-computed 0.0-5.0 loads; null unless the upload was a .fit with them. */
  aerobic_training_effect: number | null;
  anaerobic_training_effect: number | null;
  /** Benefit label derived from aerobic_training_effect; empty string when that is null. */
  training_effect_label: string;
  /** Aerobic decoupling (Pw:HR) - bike/run with a power stream only. decoupling_pct/ef_first/
   * ef_second/decoupling_halves are null/empty whenever decoupling_qualified is false (not
   * computed, not just hidden) - decoupling_vi/decoupling_if/steady_seconds/decoupling_hot/
   * decoupling_avg_temp/decoupling_avg_core are still populated where computable, since the
   * Aerobic decoupling card's checks row shows them even on a not-scored session. */
  decoupling_pct: number | null;
  /** W/bpm. Null when not qualified. */
  ef_first: number | null;
  ef_second: number | null;
  /** Moving time in the scored window (after the 10-min warm-up). */
  steady_seconds: number | null;
  decoupling_qualified: boolean;
  decoupling_reasons: DecouplingReason[];
  /** Variability index: NP / avg power, steady window. */
  decoupling_vi: number | null;
  /** Intensity factor: NP / FTP or CP at the activity's date. */
  decoupling_if: number | null;
  /** Mean air °C over the steady window. */
  decoupling_avg_temp: number | null;
  /** Mean core °C over the steady window (CORE sensor, where present) - informational only,
   * doesn't gate decoupling_warm/decoupling_hot (see those fields). */
  decoupling_avg_core: number | null;
  /** Mean skin °C over the steady window (CORE sensor, where present). */
  decoupling_avg_skin: number | null;
  /** avg air >= athlete's decoupling_warm_air_temp OR avg skin >= decoupling_warm_skin_temp. */
  decoupling_warm: boolean;
  /** avg air >= athlete's decoupling_hot_air_temp OR avg skin >= decoupling_hot_skin_temp. */
  decoupling_hot: boolean;
  /** % of steady-window samples with a non-null HR/power reading, 0-100. */
  decoupling_hr_coverage_pct: number | null;
  decoupling_power_coverage_pct: number | null;
  decoupling_halves: DecouplingHalf[];
  /** This activity's own ActivityDurability rows, for the Stats card's durability strip. */
  durability: ActivityDurabilityRow[];
  tags: string[];
  workout_id: string | null;
  bike_id: string | null;
  shoe_id: string | null;
  /** Set on each leg of a multisport activity, pointing at its parent; null everywhere else. */
  parent_activity_id: string | null;
  /** For a multisport activity, its per-leg children (transitions included) in start order. */
  child_activity_ids: string[];
  /** Set on a duplicate recording, pointing at the primary that counts for training load. */
  primary_activity_id: string | null;
  /** Duplicate recordings linked to this activity; empty unless it is a primary. */
  duplicate_activity_ids: string[];
}

/** One side of a GET /v1/activities/overlaps pair - see OverlapPair. */
export interface OverlapActivitySummary {
  id: string;
  name: string;
  sport: Sport;
  device: string;
  start_date: string;
  /** Wall-clock duration (includes pauses), falling back to moving_time where not captured. */
  elapsed_seconds: number | null;
  avg_power: number | null;
}

/** One row of GET /v1/activities/overlaps. `anchor`/`other` are an arbitrary pair labelling,
 * not "the real one" and "the duplicate" - when `activityId` is passed, anchor is pinned to it. */
export interface OverlapPair {
  anchor: OverlapActivitySummary;
  other: OverlapActivitySummary;
  overlap_seconds: number;
  overlap_pct: number;
  start_delta_seconds: number;
  duration_delta_pct: number | null;
  /** other / anchor. Null whenever either side has no avg_power. */
  avg_power_ratio: number | null;
  /** True when `avg_power_ratio` may be skewed by 0 W power-meter dropouts (#541). Null whenever
   * `avg_power_ratio` is null. */
  avg_power_ratio_dropout_affected: boolean | null;
  /** `duplicate` when one side's primary_activity_id already points at the other. `merged` is
   * reserved for #501 (not yet produced by this endpoint). */
  status: "unresolved" | "duplicate" | "merged";
}

/** Stream fields selectable for POST /v1/activities/{id}/merge. */
export const MERGE_STREAM_FIELDS = [
  "power",
  "heartrate",
  "cadence",
  "altitude",
  "lat",
  "lng",
  "speed",
  "distance_km",
  "air_temp",
  "humidity",
  "skin_temp",
  "core_temp",
  "heat_strain",
] as const;
export type MergeStreamField = (typeof MERGE_STREAM_FIELDS)[number];

/** Activity-level fields selectable for POST /v1/activities/{id}/merge. */
export const MERGE_ACTIVITY_FIELDS = [
  "name",
  "avg_left_balance_pct",
  "start_weight_kg",
  "end_weight_kg",
  "fluids_ml",
  "bike_id",
  "shoe_id",
] as const;
export type MergeActivityField = (typeof MERGE_ACTIVITY_FIELDS)[number];

export type MergeNullPolicy = "overwrite" | "keep_original";

export interface MergeActivityParams {
  source_id: string;
  fields: string[];
  null_policy: MergeNullPolicy;
  offset_seconds?: number | null;
  hide_source?: boolean;
  preview?: boolean;
  /** When the athlete-wide threshold-history/TSS rebuild runs: "queue" (the default) as a
   * background job after the merge is saved, or "skip" - rebuild later from Preferences. */
  threshold_rebuild?: MergeThresholdRebuild;
}

export type MergeThresholdRebuild = "queue" | "skip";

export interface MergeFieldCount {
  copied: number;
  kept_original: number;
  nulled: number;
}

/** The target's own derived summary, before/after a (real or previewed) merge. */
export interface MergeActivitySummary {
  avg_power: number | null;
  norm_power: number | null;
  intensity: number | null;
  tss: number;
}

/** POST /v1/activities/{id}/merge's response - same shape for a real merge and a preview. */
export interface MergeResult {
  /** Null for a preview - nothing was recorded. */
  merge_id: string | null;
  offset_seconds: number;
  /** Null when offset_seconds was given explicitly in the request. */
  alignment_score: number | null;
  field_counts: Record<string, MergeFieldCount>;
  before: MergeActivitySummary;
  after: MergeActivitySummary;
  source_hidden: boolean;
  /** What happened to the threshold-history/TSS rebuild - null for a preview. "queued" means
   * threshold_rebuild_job_id is set; poll it with getThresholdRebuildJob. */
  threshold_rebuild?: "queued" | "skipped" | "done" | "not_needed" | null;
  threshold_rebuild_job_id?: string | null;
  /** How many activities the rebuild re-rates: this one and every later one. Set on a preview
   * too. Null when nothing merged can define a threshold. */
  threshold_rebuild_activity_count?: number | null;
  /** The same count with the source hidden as well, so a client can switch it with a hide
   * checkbox without re-running the preview. Null when there is no count or the source can't be
   * hidden. */
  threshold_rebuild_activity_count_hiding_source?: number | null;
}

export interface AthleteUpdate {
  name?: string;
  age?: number;
  weight_kg?: number;
  ftp?: number;
  critical_run_power?: number;
  threshold_pace?: string;
  threshold_window_days?: number;
  threshold_sanity_pct?: number;
  threshold_warning_days?: number;
  threshold_decay_enabled?: boolean;
  threshold_decay_tau_days?: number;
  threshold_decay_min_pct?: number;
  threshold_decay_max_pct?: number;
  decoupling_vi_limit_bike?: number;
  decoupling_vi_limit_run?: number;
  decoupling_if_limit?: number;
  decoupling_min_steady_minutes?: number;
  decoupling_warmup_minutes?: number;
  decoupling_use_workout_warmup?: boolean;
  decoupling_warm_air_temp?: number;
  decoupling_warm_skin_temp?: number;
  decoupling_hot_air_temp?: number;
  decoupling_hot_skin_temp?: number;
  lthr?: number;
  max_hr?: number;
  resting_hr?: number;
  best_effort_top_n?: number;
  best_effort_top_n_running_pace?: number;
  /** -1 explicitly clears the override back to null (defer to best_effort_top_n) - this field
   * can't otherwise distinguish "not sent" from "sent as null" in a PATCH body. */
  best_effort_top_n_power?: number;
  ftp_calculation_method?: FtpCalculationMethod;
  running_power_source?: RunningPowerSource;
  bike_power_source?: BikePowerSource;
  hr_source?: HrSource;
  cadence_source?: CadenceSource;
  rename_matched_activities?: boolean;
  append_match_date_to_name?: boolean;
  copy_matched_workout_tags?: boolean;
  lap_source?: LapSource;
  overlap_handling?: OverlapHandling;
  default_shoe_limit_km?: number;
  race_block_weeks?: number;
  /** Any subset of the per-distance-bucket keys, merged into the athlete's current
   * race_block_week_defaults (never a full replace). */
  race_block_week_defaults?: Record<string, number>;
  race_key_session_cap?: number;
  /** Any subset - merged into the athlete's current settings, and the merged result must be
   * within every range (400 otherwise, nothing saved). */
  course_section_settings?: Partial<CourseSectionSettings>;
  /** Backdates whichever of ftp/critical_run_power/threshold_pace is present in this same
   * request - default today. See ThresholdEditResult for the became-current/correction-only
   * outcome this produces. */
  effective_from?: string;
  /** Recomputes intensity/tss for every activity of the affected sport on or after
   * effective_from. Defaults to true, matching the pre-existing same-day-edit behavior. */
  rerate_activities?: boolean;
  /** Computes the same outcome - including would_rerate/would_requalify - without saving
   * anything. */
  preview?: boolean;
}

/** One activity's before/after intensity+tss from a (real or previewed) re-rate - part of
 * ThresholdEditResult.would_rerate. */
export interface RerateDiff {
  activity_id: string;
  date: string;
  old_intensity: number | null;
  new_intensity: number | null;
  old_tss: number | null;
  new_tss: number | null;
}

/** One ledger slot where a rebuild would produce a different winner than what's currently
 * stored - part of ThresholdEditResult.would_requalify. old_activity_id/new_activity_id are
 * null when that slot doesn't exist on that side (a ride that would newly, or no longer,
 * qualify). old_value/new_value follow the field's own display convention (a "M:SS" string for
 * threshold_pace, a plain number otherwise). */
export interface QualificationDiff {
  current_from: string;
  old_activity_id: string | null;
  new_activity_id: string | null;
  old_value: number | string | null;
  new_value: number | string | null;
}

/** One threshold field's outcome from a manual edit (PATCH /v1/athletes/{id}) - part of
 * AthleteUpdateResponse.threshold_edit_results. */
export interface ThresholdEditResult {
  /** False if the submitted value already matched what's in effect at effective_from -
   * nothing was written. */
  changed: boolean;
  /** True if this edit is now the live value. False exactly when is_correction_only is true. */
  became_current: boolean;
  is_correction_only: boolean;
  /** Activities actually re-rated. Populated on a real (non-preview) run; 0 during a preview. */
  rerated_count?: number;
  /** Populated only when preview=true - what rerate_activities=true would do, without saving it. */
  would_rerate?: RerateDiff[];
  /** Populated only when preview=true - which later ride(s) would newly (or no longer) qualify
   * if a full rebuild were run from this edit's own date - see ThresholdEditResult's
   * openapi.yaml description. */
  would_requalify?: QualificationDiff[];
}

export interface ActivityComment {
  id: string;
  activity_id: string;
  author_id: string;
  author_name: string;
  author_role: "athlete" | "coach" | "viewer";
  // Null for a top-level comment; the id of the top-level comment it replies to otherwise.
  // Single-level threading only - a reply's own parent_id is always null.
  parent_id: string | null;
  text: string;
  created: string;
}

export interface AthleteUpdateResponse extends Athlete {
  zones_recomputed: ZoneType[];
  /** One entry per ftp/critical_run_power/threshold_pace actually present in the request,
   * keyed by field name. Empty (or omitted) when none was. */
  threshold_edit_results?: Partial<Record<ThresholdFieldName, ThresholdEditResult>>;
}

export interface ActivityUpdate {
  name?: string;
  sport?: Sport;
  workout_id?: string | null;
  bike_id?: string | null;
  shoe_id?: string | null;
  /** Mark this activity as a duplicate of the given primary, or null to unlink. */
  primary_activity_id?: string | null;
  start_weight_kg?: number | null;
  end_weight_kg?: number | null;
  fluids_ml?: number | null;
  avg_air_temp?: number | null;
  avg_humidity?: number | null;
  aerobic_training_effect?: number | null;
  anaerobic_training_effect?: number | null;
}

export interface Lap {
  index: number;
  duration: number;
  distance_km: number;
  // openapi.yaml declares both as plain integers, but a real lap with no HR strap or no
  // power meter returns null for the corresponding field - confirmed against live data.
  avg_hr: number | null;
  avg_power: number | null;
  /** The WorkoutStep this lap was derived from (lap_source=matched_workout laps only) - null
   * for an unmatched/original-source lap, or a trailing remainder beyond the workout's plan. */
  workout_step_id: number | null;
  /** 1-based position within a repeat group (e.g. "rep 3 of 5") - null outside a repeat group
   * and whenever workout_step_id is null. */
  repeat_index: number | null;
  /** Flattened directly onto the response to avoid an N+1 workout-step lookup per lap - null
   * exactly when workout_step_id is null. */
  step_kind: StepKind | null;
  step_target_type: TargetType | null;
  step_target_low: number | null;
  step_target_high: number | null;
  step_target_style?: TargetStyle | null;
  step_power_unit: PowerUnit | null;
  /** The step's own planned duration/distance (not this lap's recorded duration/distance_km) -
   * lets two laps with an identical target be told apart when they're genuinely different steps
   * (e.g. a 20s 100%-FTP block vs a 600s 100%-FTP block). Null exactly when workout_step_id is
   * null. */
  step_duration: number | null;
  step_distance: number | null;
}

export interface StreamsResponse {
  object: "streams";
  resolution: "high" | "medium" | "low";
  fields: Record<string, (number | null)[]>;
}

export interface DurationCurve {
  metric: "power" | "heartrate";
  extends_to: number;
  /** Keys are duration-in-seconds, encoded as strings (JSON object keys). */
  points: Record<string, number>;
}

/** GET /v1/activities/{id}/sources - a non-primary stream kept alongside the activity (issue
 * #503). The activity's own current primary stream is never represented here. */
export interface ActivitySourceSummary {
  id: string;
  label: string;
  device: string | null;
  sensor_kind: "power" | "heartrate" | "cadence";
  origin: "file" | "attached";
  source_kind: string | null;
  created_at: string;
  is_primary: boolean;
}

export type StreamComparisonField = "power" | "heartrate" | "cadence";

export interface StreamComparisonStats {
  overlap_seconds: number;
  bias: number;
  mae: number;
  rmse: number;
  pearson_r: number;
  loa_lower: number;
  loa_upper: number;
  within_tolerance_pct: number;
}

export interface StreamComparisonLag {
  lag_seconds: number;
  correlation: number;
}

export interface StreamComparisonPowerFit {
  scale: number;
  offset: number;
  ratio_of_means: number;
}

export interface ZoneBucketResult {
  zone_name: string;
  sample_count: number;
  bias: number | null;
  mae: number | null;
  rmse: number | null;
}

export interface StreamComparisonPoint {
  t: number;
  a: number;
  b: number;
}

/** Issue #541 follow-up. One confirmed power-meter dropout run - a short 0W glitch, not real data. */
export interface DropoutRun {
  start_t: number;
  length: number;
}

/** GET /v1/activities/{id}/streams/compare (issue #503, phase 4). */
export interface StreamComparison {
  field: StreamComparisonField;
  source_a: string;
  source_b: string;
  comparison: StreamComparisonStats;
  lag: StreamComparisonLag | null;
  /** Non-null only for field="power". */
  power_fit: StreamComparisonPowerFit | null;
  /** Null unless requested via zone_breakdown=true; empty if requested but the athlete has no
   * effective threshold to bucket by yet. */
  zone_breakdown: ZoneBucketResult[] | null;
  /** Every raw paired, overlapping second - unlike comparison/lag/power_fit/zone_breakdown above,
   * this always includes dropout seconds even when exclude_dropouts=true (the default). */
  points: StreamComparisonPoint[];
  /** Issue #541 follow-up. Always 0 outside field="power". How many of source_a's seconds were a
   * confirmed power-meter dropout - excluded from comparison/lag/power_fit/zone_breakdown above
   * unless exclude_dropouts=false was passed. */
  dropout_seconds_a: number;
  dropout_seconds_b: number;
  dropout_runs_a: DropoutRun[];
  dropout_runs_b: DropoutRun[];
}

/** Issues #540/#636. "contact_loss" (power/heartrate/cadence): frozen/garbage value or
 * physiologically-impossible jump, needs a reference. "cadence_lock" (heartrate): HR sitting at
 * step rate. "hr_model" (heartrate, needs power): HR far from a power-driven prediction.
 * "spike" (heartrate/power): short glitches. "all": every kind that applies, merged. */
export type StreamFlagKind = "contact_loss" | "cadence_lock" | "hr_model" | "spike" | "all";

/** The detectors a merged segment can list - every kind except "all". */
export type StreamFlagDetector = Exclude<StreamFlagKind, "all">;

/** One flagged [start_t, end_t] inclusive span. reference_confirmed is always true for
 * contact_loss; for the other kinds, false means no reference stream confirmed it - weaker
 * evidence, don't present it the same as a confirmed segment. */
export interface StreamFlagSegment {
  start_t: number;
  end_t: number;
  reference_confirmed: boolean;
  kinds: StreamFlagDetector[];
  /** Cadence lock only: the step-rate multiplier HR was locked to (cadence x 2 or x 1). */
  multiplier: 1 | 2 | null;
}

/** Detector thresholds - every one optional on a request, all echoed back on the response. */
export interface StreamFlagParams {
  tolerance_bpm: number;
  lock_min_duration_s: number;
  tau_s: number;
  residual_bpm: number;
  model_min_duration_s: number;
  window_s: number;
  n_sigma: number;
  max_rate_bpm_per_s: number;
  lock_max_gap_s: number;
  model_max_gap_s: number;
  spike_adjacent_s: number;
}

/** The HR = a + b x smoothed power + c x minutes fit hr_model used. */
export interface HrPowerModelFit {
  a: number;
  b: number;
  c: number;
  tau_s: number;
  r2: number;
  rmse_bpm: number;
  n_samples: number;
  fit_source: "activity" | "recent";
}

/** GET /v1/activities/{id}/streams/flags - read-only, never persisted; recomputed fresh on
 * every call. */
export interface StreamFlags {
  field: StreamComparisonField;
  kind: StreamFlagKind;
  segments: StreamFlagSegment[];
  params: StreamFlagParams;
  model: HrPowerModelFit | null;
  /** Kinds that couldn't run, e.g. hr_model with no power or no good-enough fit. */
  skipped: string[];
}

/** Issue #636 (part 2): how a flagged stretch is filled. auto interpolates short stretches and uses
 * the power model for longer ones. */
export type RepairMethod = "auto" | "interpolate" | "model";

export interface RepairProposalSegment {
  start_t: number;
  end_t: number;
  method_used: "interpolate" | "model";
  /** Why method_used isn't what auto asked for: no power stream, or no trustworthy fit. */
  fallback: "no_power" | "no_model" | null;
  /** The trusted values the fill was matched to; null on a side with none. */
  anchors: { left: number | null; right: number | null };
  t: number[];
  /** Null where the stream had no reading. */
  original: (number | null)[];
  proposed: number[];
  stats: { mean_delta: number | null; max_abs_delta: number | null };
}

/** Nothing is written - this is only what would replace the stretch. */
export interface RepairProposal {
  field: StreamComparisonField;
  method: RepairMethod;
  model: HrPowerModelFit | null;
  segments: RepairProposalSegment[];
}

/** Same shape as MergeFieldCount, for the one field a patch touches. kept_original is the seconds
 * in the requested segments where the source had no reading, so the activity kept its own value.
 * nulled and dropouts_nulled are always 0 here (a patch never writes a null, and dropout masking
 * is a merge/attach concept), kept only for shape parity with the merge counts. */
export interface StreamPatchFieldCount {
  copied: number;
  kept_original: number;
  nulled: number;
  dropouts_nulled: number;
}

/** Issue #652: what unmerge, primary-source, detach-source and stream patch/unpatch/clean did
 * with the athlete-wide threshold/TSS rebuild they trigger - queued as a background job (poll it
 * with watchThresholdRebuild), as a merge's is. Both null for a preview. */
export interface QueuedThresholdRebuild {
  threshold_rebuild: "queued" | "not_needed" | null;
  threshold_rebuild_job_id: string | null;
}

/** POST /v1/activities/{id}/streams/patch. */
export interface StreamPatchResult {
  /** Null for a preview - nothing was created. */
  patch_id: string | null;
  field: StreamComparisonField;
  from_source: string;
  /** Echoes the request's kind when segments="flagged" was used; null for explicit segments. */
  detected_kind: StreamFlagKind | null;
  /** The segments actually applied - always echoed back (not just a count), so a preview and
   * its later commit can never silently diverge if the underlying data changes between the
   * two. */
  segments: [number, number][];
  counts: StreamPatchFieldCount;
}

/** Issue #636 (part 3). How a patch's values were produced. */
export type StreamPatchMode = "from_source" | "interpolate" | "model";

/** POST /v1/activities/{id}/streams/clean. */
export interface StreamCleanResult {
  /** Null for a preview, or when there was nothing to repair. */
  patch_id: string | null;
  field: "heartrate" | "power";
  mode: "interpolate" | "model" | null;
  detected_kind: StreamFlagKind | null;
  exclude_from_hr_metrics: boolean;
  segments: {
    start_t: number;
    end_t: number;
    method_used: "interpolate" | "model";
    fallback: "no_power" | "no_model" | null;
    stats: { mean_delta: number | null; max_abs_delta: number | null };
  }[];
}

/** One row of GET /v1/activities/{id}/streams/patches. undone_at is null while applied. */
export interface StreamPatchSummary {
  id: string;
  field: StreamComparisonField;
  mode: StreamPatchMode;
  detected_kind: StreamFlagKind | null;
  /** True if the repaired seconds are kept out of heart-rate-based stats. */
  exclude_from_hr_metrics: boolean;
  segments: [number, number][];
  created_at: string;
  undone_at: string | null;
}

/** POST /v1/activities/{id}/streams/unpatch. */
export interface StreamUnpatchResult {
  patch_id: string;
  undone_at: string;
}

/** Issue #540 phase 5. One activity's agreement between two device-class tags - bias is the
 * mean of (device_b - device_a) per overlapping second, same convention as StreamComparison. */
export interface DeviceAgreementTrendPoint {
  activity_id: string;
  name: string;
  date: string;
  overlap_seconds: number;
  bias: number;
  mae: number;
  rmse: number;
  pearson_r: number;
  within_tolerance_pct: number;
  lag_seconds: number | null;
  dropout_seconds_a: number;
  dropout_seconds_b: number;
}

/** GET /v1/athletes/{id}/streams/agreement (issue #540, phase 5). `sport` is null when the
 * caller didn't send one (heartrate/cadence). `skipped` tallies why activities in range
 * produced no point, so an empty chart has an explanation instead of silence. */
export interface DeviceAgreementTrend {
  field: StreamComparisonField;
  device_a: string;
  device_b: string;
  sport: string | null;
  from_date: string;
  to_date: string;
  points: DeviceAgreementTrendPoint[];
  skipped: { no_device_a: number; no_device_b: number; insufficient_overlap: number };
}

export interface BestEffort {
  window: string;
  value: number;
  unit: string;
  date: string;
  activity_id: string;
  activity_name: string;
}

export type BestEffortKind = "cycling_hr" | "cycling_power" | "running_hr" | "running_pace" | "running_power";
export type BestEffortPeriod = "4w" | "3m" | "16w" | "1y" | "all";

/** One (activity, kind, window) entry from GET /v1/athletes/{id}/best-efforts/ranks - backs
 * the Dashboard's "Top efforts this week" card. `ranks` holds this entry's 1-based rank in
 * each tracked period, or `null` for a period it didn't reach the top-N of at all. */
export interface RecentTopEffort {
  activity_id: string;
  date: string;
  sport: WorkoutSport;
  kind: BestEffortKind;
  window: string;
  value: number;
  unit: string;
  ranks: { "16w": number | null; "1y": number | null; all: number | null };
}

export interface Tag {
  id: string;
  name: string;
  origin: "manual" | "auto";
  color: string;
  count: number;
}

export interface FitnessPoint {
  date: string;
  ctl: number;
  atl: number;
  tsb: number;
}

export interface Zone {
  name: string;
  low_pct: number;
  high_pct: number;
}

export interface ZoneSet {
  type: ZoneType;
  /** Null until the athlete sets the underlying threshold (LTHR, FTP, threshold pace). */
  reference: number | null;
  zones: Zone[];
}

export interface ZoneSetUpdateResponse {
  type: ZoneType;
  reference: number | null;
  updated: boolean;
}

export interface AccessToken {
  id: string;
  name: string;
  prefix: string;
  scopes: string[];
  created: string;
  expires_at: string | null;
  last_used: string | null;
  delegated_athlete_id: string | null;
}

export interface AccessTokenWithSecret extends AccessToken {
  secret: string;
}

export interface VirtualCoachCreated {
  share: Share;
  email: string;
  password: string;
  token: AccessTokenWithSecret;
  oauth_client: { client_id: string; client_secret: string };
}

export type BikeKind = "road" | "indoor" | "gravel" | "tt";

export interface Bike {
  id: string;
  athlete_id: string;
  name: string;
  kind: BikeKind;
  groupset: string;
  distance_km: number;
  hours: number;
  rides: number;
  components: number;
}

/** The component types the backends know (issue #690) - mirrors ComponentTypes.ALL in
 * backend_java/ComponentTypes.java and the Django equivalent. Sending an unknown type to
 * POST/PATCH /v1/gear/components is a 400. Keep in sync with both backends. */
export const COMPONENT_TYPES = [
  "chain",
  "cassette",
  "chainrings",
  "tyre_front",
  "tyre_rear",
  "inner_tube",
  "tubeless_sealant",
  "brake_pads",
  "brake_rotors",
  "brake_fluid",
  "bar_tape",
  "cables_housing",
  "bottom_bracket",
  "jockey_wheels",
  "headset",
  "hubs_bearings",
  "saddle",
  "pedals",
  "wheelset",
  "power_meter",
  "other",
] as const;
export type ComponentType = (typeof COMPONENT_TYPES)[number];

/** One entry of a component's fitting history, oldest first. removed_on null = the part is on
 * that bike; the last entry with removed_on null is the current fitting (there is none once the
 * part is retired or unfitted). */
export interface Installation {
  bike_id: string;
  installed_on: string;
  removed_on: string | null;
}

/** Issue #690 component wire shape. The old `bike_id` field is gone - where the part lives now
 * comes from current_bike_id / installations. km/hours/rides are the part's lifetime totals;
 * the per-component limits are null when unset, and a non-null retired_on ends its life
 * (retiring also closes the current fitting, so a retired part has current_bike_id null). */
export interface Component {
  id: string;
  type: ComponentType;
  brand: string;
  name: string;
  model: string;
  km: number;
  /** Hours, one decimal on the wire. */
  hours: number;
  rides: number;
  limit_km: number | null;
  limit_hours: number | null;
  limit_days: number | null;
  /** "YYYY-MM-DD"; non-null = end of life. */
  retired_on: string | null;
  /** Null when the part is not currently fitted to any bike. */
  current_bike_id: string | null;
  installations: Installation[];
}

/** One entry of GET /v1/gear/component-types - the create-form's suggested limits (prefills
 * only, null = no suggested limit on that axis). The frontend must not hard-code its own copy
 * of this table (issue #690); there is no suggested limit_hours today. */
export interface ComponentTypeLimits {
  type: ComponentType;
  limit_km: number | null;
  limit_days: number | null;
}

export interface BikeDetail extends Omit<Bike, "components"> {
  /** The parts currently fitted to this bike (open installation), full component objects. */
  components: Component[];
}

export type ServiceAction = "replaced" | "cleaned" | "inspected" | "adjusted";

export interface ServiceRecord {
  id: string;
  component_id: string;
  action: ServiceAction;
  reset: boolean;
  note: string;
  date: string;
}

export interface ShoeCatalogEntry {
  shoe_model_version_id: string;
  manufacturer: string;
  model: string;
  version: string;
  display_name: string;
}

export type UploadStatus = "queued" | "processing" | "ready" | "failed" | "duplicate" | "skipped";

export type ExportStatus = "queued" | "processing" | "ready" | "failed";

// The 6 sections both export_writer.py/ExportWriter.java and import_reader.py/ImportReader.java
// process in - null before processing starts (or once a job reaches a terminal status).
export type DataTransferStep =
  | "equipment"
  | "workouts"
  | "activities"
  | "races"
  | "scheduled_workouts"
  | "threshold_history"
  | "best_efforts";

export interface ExportJob {
  id: string;
  object: "export";
  status: ExportStatus;
  current_step: DataTransferStep | null;
  // Fine-grained item-level progress within current_step - total_items is null until the
  // upfront counts query runs (i.e. for the brief "queued" window), then processed_items
  // climbs from 0 to total_items as the file is written.
  total_items: number | null;
  processed_items: number;
  file_size_bytes: number | null;
  error_message: string | null;
  created_at: string;
  completed_at: string | null;
}

export type ImportStatus = "queued" | "processing" | "ready" | "failed";

export interface ImportCounts {
  activities_imported: number;
  races_imported: number;
  workouts_imported: number;
  scheduled_workouts_imported: number;
  threshold_history_imported: number;
  best_efforts_imported: number;
  bikes_imported: number;
  shoes_imported: number;
  components_imported: number;
  items_skipped: number;
}

export interface ImportJob {
  id: string;
  object: "import";
  status: ImportStatus;
  current_step: DataTransferStep | null;
  // Mirrors ExportJob's total_items/processed_items - total_items comes from the source
  // file's own "counts" metadata block, so it's null for a file exported before that field
  // existed.
  total_items: number | null;
  processed_items: number;
  counts: ImportCounts;
  error_message: string | null;
  created_at: string;
  completed_at: string | null;
}

export type BestEffortRecomputeJobStatus = "queued" | "processing" | "ready" | "failed";

// Django's /best-efforts/recompute responds with this (a pollable job) instead of Java's
// SSE stream - see recomputeBestEffortsStream in api/athletes.ts for why the frontend has to
// handle both shapes.
export interface BestEffortRecomputeJob {
  id: string;
  object: "best_effort_recompute_job";
  status: BestEffortRecomputeJobStatus;
  kind: string;
  total_items: number | null;
  processed_items: number;
  error_message: string;
  created_at: string;
  completed_at: string | null;
}

/** GET /v1/athletes/{id}/threshold-rebuild-jobs/{job_id} - the rebuild a merge queues. phase is
 * the step running (each threshold field's ledger, then "tss"); processed_items/total_items count
 * activities within that step and restart at each phase. */
export interface ThresholdRebuildJob {
  id: string;
  object: "threshold_rebuild_job";
  status: BestEffortRecomputeJobStatus;
  phase: ThresholdFieldName | "tss" | null;
  processed_items: number;
  total_items: number | null;
  error_message: string;
  activity_id: string | null;
  fields: ThresholdFieldName[];
  from_date: string;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
}

export interface Upload {
  id: string;
  object: "upload";
  status: UploadStatus;
  progress: number | null;
  filename: string;
  activity_id: string | null;
  activity_sport: Sport | null;
  error: { code: string; message: string } | null;
  received_at: string;
  completed_at: string | null;
}

export type UploadBatchStatus = "unpacking" | "processing" | "completed" | "failed";

export interface UploadBatch {
  id: string;
  object: "upload_batch";
  status: UploadBatchStatus;
  filename: string;
  progress: number;
  counts: { total: number; ready: number; processing: number; failed: number; duplicate: number; skipped: number };
  uploads: Upload[];
  received_at: string;
  completed_at: string | null;
}

export interface Shoe {
  id: string;
  athlete_id: string;
  shoe_model_version_id: string;
  manufacturer: string;
  model: string;
  version: string;
  colourway: string;
  name: string;
  image: string | null;
  role: string;
  km: number;
  limit_km: number;
  since: string;
}

export interface ShoeImportEntry {
  manufacturer: string;
  model: string;
  version?: string;
  colourway?: string;
  distance_km?: number;
}

export interface ShoeImportResult {
  shoes_created: number;
  catalog_models_created: number;
  catalog_versions_created: number;
  skipped_no_catalog_match: number;
  skipped_already_in_gear: number;
}

export interface ShoePhoto {
  id: string;
  shoe_id: string;
  content_type: string;
  taken_on: string;
  km: number;
  notes: string;
  created: string;
}

export type WorkoutSport = "bike" | "run";
export type StepKind = "warmup" | "block" | "rec" | "cool";
export type StepEndType = "time" | "distance" | "manual";
export type TargetType = "power" | "hr" | "pace" | "cadence" | "open";
export type Target2Type = "cadence" | "none";
/** Only meaningful when target_type is "power" - whether target_low/target_high are a
 * percentage of FTP/critical_run_power or absolute watts. */
export type PowerUnit = "pct_ftp" | "watts";

export type TargetStyle = "ramp" | "range";

export interface LeafStep {
  kind: StepKind;
  end_type: StepEndType;
  duration: number | null;
  distance: number | null;
  target_type: TargetType;
  target_low: number | null;
  target_high: number | null;
  /** How to read differing target_low/target_high. Null/omitted when they're equal; the backend
   * derives it when a write leaves it out. */
  target_style?: TargetStyle | null;
  power_unit: PowerUnit;
  target2_type: Target2Type;
  target2_low: number | null;
  target2_high: number | null;
  note: string;
}

export interface RepeatGroup {
  kind: "repeat";
  repeat: number;
  note: string;
  children: WorkoutStep[];
}

export type WorkoutStep = LeafStep | RepeatGroup;

export interface ChartPreviewPoint {
  intensity: number;
  duration_seconds: number;
}

export interface Workout {
  id: string;
  name: string;
  sport: WorkoutSport;
  type: string;
  duration: number;
  tss: number;
  folder_id: string | null;
  tags: string[];
  chart_preview: ChartPreviewPoint[];
  updated_at: string;
}

export interface WorkoutFolder {
  id: string;
  name: string;
  count: number;
}

export type WorkoutSort = "recent" | "name" | "duration" | "tss" | "used";

export interface WorkoutDetail extends Workout {
  steps: WorkoutStep[];
}

export type WorkoutMatchMethod = "auto" | "manual";

export interface WorkoutMatch {
  activity_id: string;
  name: string;
  date: string;
  method: WorkoutMatchMethod;
  confidence: number | null;
  compliance: number | null;
  tss: number;
  moving_time: number;
  distance_km: number;
  avg_power: number | null;
}

export interface WorkoutMatchComparisonEntry {
  activity_id: string;
  name: string;
  date: string;
  moving_time: number;
  avg_power: number | null;
  avg_hr: number | null;
  ef: number | null;
  work_block_avg_power: number | null;
  work_block_avg_hr: number | null;
  avg_core_temp: number | null;
  avg_air_temp: number | null;
  avg_humidity: number | null;
  tss: number;
}

// Not to be confused with WorkoutMatch/WorkoutMatchMethod above - those back the tag-based
// already-linked-activities list (getWorkoutMatches). This is the on-demand Pearson-correlation
// scan (POST/GET .../match-scans) that suggests likely-but-unlinked candidates.
export type WorkoutMatchScanStatus = "queued" | "processing" | "ready" | "failed";
/** Which of the workout's planned totals the candidate pre-filter compares each activity
 * against. "time" (the default) is exact for a time-ended plan; "distance" exists because a
 * distance-ended plan's duration is itself just a pace estimate, so for e.g. a trail long run
 * whose real pacing varies with terrain, comparing distance (the one quantity the plan actually
 * fixes) instead of duration avoids rejecting a genuine match purely on normal pacing variance. */
export type MatchScanDurationBasis = "time" | "distance";
/** Which scoring method the correlation pass uses. "power" (the default) correlates the
 * activity's real power stream against the plan's %FTP-vs-time/distance curve. "laps" ignores
 * power entirely and instead checks whether the activity's own real device laps structurally
 * match the plan's steps - "did the athlete run the prescribed structure", not "did they hit
 * the prescribed numbers" - requiring an exact lap-count match; duration_basis/smooth_power
 * don't apply in this mode. */
export type MatchScanCorrelationBasis = "power" | "laps";

export interface WorkoutMatchScanCandidate {
  activity_id: string;
  name: string;
  date: string;
  correlation: number;
  duration_diff_seconds: number;
  /** Null whenever the workout's total planned distance couldn't be determined (e.g. a
   * time-ended-only bike workout) - informational either way, regardless of which basis this
   * scan actually filtered by. */
  distance_diff_km: number | null;
  coverage: number;
  implied_ftp: number | null;
  moving_time: number;
  distance_km: number;
  avg_power: number | null;
}

export interface WorkoutMatchScan {
  id: string;
  workout_id: string;
  status: WorkoutMatchScanStatus;
  excluded_step_kinds: StepKind[];
  duration_basis: MatchScanDurationBasis;
  /** Smooths the power stream before correlating, filtering real second-to-second
   * terrain/stride noise that otherwise dilutes a correlation even on a textbook-correct
   * match - off by default since it changes the score, not just adds information. */
  smooth_power: boolean;
  correlation_basis: MatchScanCorrelationBasis;
  total_candidates: number | null;
  processed_candidates: number;
  error_message: string | null;
  created_at: string;
  completed_at: string | null;
  candidates: WorkoutMatchScanCandidate[];
}

export type TimeOfDay = "AM" | "MID" | "PM";
export type ScheduledWorkoutStatus = "planned" | "completed" | "missed";

export interface ScheduledWorkout {
  id: string;
  workout_id: string;
  athlete_id: string;
  assigned_by: string | null;
  // Best-effort on the Java backend - see SchedulingMapper's Javadoc. Only reliably populated
  // for the scheduled-workout detail fetch (GET /v1/scheduled-workouts/{id}); other endpoints
  // that return ScheduledWorkout rows may leave these null/false even when assigned_by is set.
  assigned_by_name: string | null;
  assigned_by_is_virtual: boolean;
  date: string;
  // Python returns "" when unset; Java returns null - confirmed against both live.
  time_of_day: TimeOfDay | "" | null;
  status: ScheduledWorkoutStatus;
  activity_id: string | null;
  notes: string;
}

/** data only ever contains ScheduledWorkout rows - unplanned_activities covers completed
 * activities in range that were never scheduled or matched to a designed workout. */
export interface CalendarResponse {
  data: ScheduledWorkout[];
  unplanned_activities: Activity[];
}

export type RacePriority = "A" | "B" | "C";

export interface Race {
  id: string;
  athlete_id: string;
  name: string;
  date: string;
  sport: string;
  priority: RacePriority;
  course_id: string | null;
  distance_km: number | null;
  goal_time: string | null;
  result_time: string | null;
  /** Watts. When set, used as the splits delta reference (in place of GAP) instead of the
   * linked activity's own average power. */
  target_power: number | null;
  activity_id: string | null;
  url: string | null;
  results_url: string | null;
  notes: string;
  /** Overrides the athlete-wide "Key session" tag lookup for this race's key_sessions "tagged"
   * category. Null uses that default. */
  key_session_tag_id: string | null;
  /** B/C races only - the first A race on/after this one whose block contains this race's
   * week. Null for an A race, or a standalone tune-up. */
  parent_race_id: string | null;
  /** Start of this race's own block (A), or its parent A's block (B/C with a parent). Null
   * for a standalone B/C race. */
  block_start: string | null;
  block_weeks: number | null;
  /** A races only - an explicit override for block_weeks's own resolution (distance-bucket
   * default, then race_block_weeks, if unset). Distinct from the read-only, always-present
   * block_weeks above, which is the *resolved* length after that whole fallback chain. */
  block_weeks_requested: number | null;
  /** A races only - must all be set together (or all null), summing to block_weeks_requested
   * exactly. Null falls back to the proportional Base/Build/Peak/Taper split. */
  base_weeks_requested: number | null;
  build_weeks_requested: number | null;
  peak_weeks_requested: number | null;
  taper_weeks_requested: number | null;
  /** Readable without logging in, at /public/races/{id}. Owner-toggled via PATCH. */
  is_public: boolean;
}

/** The course fields a public race exposes - its shape and elevation, nothing about who made it
 * or their other races on it. */
export type PublicRaceCourse = Pick<
  Course,
  | "name"
  | "location_name"
  | "distance_km"
  | "elevation_gain_m"
  | "elevation_loss_m"
  | "elevation_max_m"
  | "elevation_min_m"
  | "is_loop"
  | "route_polyline"
  | "elevation_profile"
  | "elevation_quality"
  | "sections"
>;

/** GET /v1/public/races/{id} - the unauthenticated, read-only view of a race whose owner has set
 * is_public, for sharing a result with friends and family. A narrow allowlist: no notes,
 * priority, training block, target power or anything else from the athlete's training. */
export interface PublicRace
  extends Pick<Race, "id" | "name" | "date" | "sport" | "distance_km" | "goal_time" | "result_time" | "url" | "results_url"> {
  athlete_name: string;
  /** Only the linked activity's headline numbers - the activity itself stays private. */
  activity: Pick<Activity, "avg_hr" | "avg_power" | "avg_air_temp" | "avg_humidity"> | null;
  course: PublicRaceCourse | null;
}

export interface RaceCreate {
  name: string;
  date: string;
  sport?: string;
  priority?: RacePriority;
  course_id?: string | null;
  distance_km?: number | null;
  goal_time?: string | null;
  result_time?: string | null;
  target_power?: number | null;
  activity_id?: string | null;
  url?: string | null;
  results_url?: string | null;
  notes?: string;
  key_session_tag_id?: string | null;
  block_weeks_requested?: number | null;
  base_weeks_requested?: number | null;
  build_weeks_requested?: number | null;
  peak_weeks_requested?: number | null;
  taper_weeks_requested?: number | null;
}

export interface RaceBlockPhase {
  name: string;
  /** 1-based index into RaceBlock.weeks, not a calendar week. */
  start_week: number;
  end_week: number;
}

export interface RaceBlockParent {
  race_id: string;
  week: number;
  of: number;
}

export interface RaceBlockWeekRace {
  id: string;
  name: string;
  priority: RacePriority;
  result_s: number | null;
}

export interface RaceBlockWeek {
  week_start: string;
  tss: number | null;
  tss_races: number | null;
  run_km: number | null;
  run_moving_s: number | null;
  run_count: number | null;
  run_avg_pace_s_per_km: number | null;
  run_long_km: number | null;
  /** That longest non-race run's own average pace. */
  run_long_pace_s_per_km: number | null;
  run_tss: number | null;
  ride_km: number | null;
  ride_moving_s: number | null;
  ride_count: number | null;
  ride_avg_power_w: number | null;
  ride_long_km: number | null;
  ride_tss: number | null;
  hours: number | null;
  sessions: number | null;
  ctl: number | null;
  atl: number | null;
  /** True for a future week - its values come from scheduled workouts, or are all null if
   * nothing's scheduled yet. */
  planned: boolean;
  races: RaceBlockWeekRace[];
}

export type RaceDayFormBand = "very_fresh" | "fresh" | "neutral" | "fatigued";

export interface RaceDayForm {
  ctl: number;
  atl: number | null;
  tsb: number | null;
  band: RaceDayFormBand | null;
  projected: boolean;
  insufficient_data: boolean;
}

export interface RaceComparison {
  race_id: string;
  weeks: RaceBlockWeek[];
}

export interface RacePrediction {
  time_s: number;
  from_race_id: string;
}

export type KeySessionReason = "race" | "tagged" | "long" | "quality" | "best_effort" | "planned";

export interface KeySessionItem {
  date: string;
  name: string;
  activity_id: string | null;
  scheduled_workout_id: string | null;
  reason: KeySessionReason;
  label: string;
  km: number | null;
  tss: number | null;
  sport: Sport | null;
}

export interface KeySessions {
  total_candidates: number;
  items: KeySessionItem[];
}

export interface RaceBlockDurability {
  sport: "ride" | "run";
  current: DurabilitySportSection;
  comparison: DurabilitySportSection | null;
}

/** GET /v1/races/{id}/block - A races get the full training block (weeks_requested weeks,
 * truncated if an earlier A race's block would overlap); B/C races get a window (phases is
 * empty, parent replaces comparison/prediction/durability) - one inside an upcoming A race's
 * block starts where that block starts and ends at the race itself (its own final week);
 * otherwise a fixed 5-week window centred on the race. */
export interface RaceBlock {
  start: string;
  end: string;
  weeks_requested: number;
  truncated_by_race_id: string | null;
  phases: RaceBlockPhase[];
  parent: RaceBlockParent | null;
  weeks: RaceBlockWeek[];
  race_day_form: RaceDayForm;
  comparison: RaceComparison | null;
  prediction: RacePrediction | null;
  key_sessions: KeySessions;
  durability: RaceBlockDurability | null;
  sweat_rate_l_per_h: number;
  sweat_rate_source: "measured" | "default";
}

export type SplitsMode = "laps" | "1" | "5" | "elevation";

export interface RaceSplit {
  /** e.g. "Lap 2" or "Finish" for the last partial split. */
  label: string | null;
  start_km: number;
  end_km: number;
  time_s: number;
  pace_s_per_km: number | null;
  /** Grade-adjusted pace (Minetti et al. 2002) - the flat-equivalent pace for the same effort.
   * Null when avg_grade_pct is null. */
  gap_pace_s_per_km: number | null;
  avg_hr: number | null;
  /** Null if the activity has no power meter. */
  avg_power: number | null;
  /** gap_pace_s_per_km vs the reference pace when GAP is available, else pace_s_per_km vs it. */
  delta_vs_ref_s_per_km: number | null;
  /** avg_power vs ref_power_w - preferred over delta_vs_ref_s_per_km/GAP whenever the activity
   * has power data. Null unless both avg_power and ref_power_w are set. */
  delta_power_w: number | null;
  /** Set only for mode=elevation - null for laps/1/5. */
  section_type: SectionType | null;
  gain_m: number | null;
  loss_m: number | null;
  /** The course section's own grade for mode=elevation, else computed from the activity's own
   * recorded altitude (null if that's missing). */
  avg_grade_pct: number | null;
}

export interface RaceSplitsHalves {
  first_s: number;
  second_s: number;
}

export interface RaceSplits {
  /** False when mode=laps and the activity has one lap or none. */
  has_laps: boolean;
  ref: "goal" | "average";
  ref_pace_s_per_km: number | null;
  ref_power: "target" | "average";
  ref_power_w: number | null;
  halves: RaceSplitsHalves | null;
  splits: RaceSplit[];
}

/** Like RaceSplit, but for GET /v1/activities/{id}/splits - no goal/target reference, so no
 * delta_vs_ref_s_per_km/delta_power_w. */
export interface ActivitySplit {
  label: string | null;
  start_km: number;
  end_km: number;
  time_s: number;
  pace_s_per_km: number | null;
  gap_pace_s_per_km: number | null;
  avg_hr: number | null;
  avg_power: number | null;
  section_type: SectionType | null;
  gain_m: number | null;
  loss_m: number | null;
  avg_grade_pct: number | null;
}

export interface ActivitySplits {
  has_laps: boolean;
  halves: RaceSplitsHalves | null;
  splits: ActivitySplit[];
}

/** GET /v1/races/{id}/weather. `available` is false (every other field null) when the race has
 * no course, the course has no resolved start point, the race is outside the ~10-day forecast
 * window, or the upstream call failed. */
export interface RaceWeather {
  available: boolean;
  date: string | null;
  temperature_max_c: number | null;
  temperature_min_c: number | null;
  precipitation_probability_pct: number | null;
  wind_speed_max_kmh: number | null;
}

export type RaceCommentRole = "athlete" | "coach";

export interface RaceComment {
  id: string;
  race_id: string;
  author_id: string;
  author_name: string;
  role: RaceCommentRole;
  text: string;
  /** Pins the comment to a training-block week. */
  week: number | null;
  parent_id: string | null;
  created_at: string;
}

export interface RaceCommentCreate {
  text: string;
  week?: number | null;
  /** Reply to a top-level comment - only one level of threading is allowed. */
  parent_id?: string | null;
}

export type SectionAlgorithm = "douglas_peucker" | "bottom_up";

/** How courses are split into sections (backend courses/sections.py, backend_java's
 * CourseSections). Ranges are in lib/courseSections.ts's SETTING_FIELDS. */
export interface CourseSectionSettings {
  algorithm: SectionAlgorithm;
  flat_max_pct: number;
  steep_min_pct: number;
  fit_tolerance_m: number;
  min_section_m: number;
  keep_min_rise_m: number;
  spike_window_m: number;
  smoothing_window_m: number;
  resample_step_m: number;
}

export type SectionType = "steep_descent" | "descent" | "flat" | "climb" | "steep_climb";

export interface CourseSection {
  type: SectionType;
  start_km: number;
  end_km: number;
  length_m: number;
  gain_m: number;
  loss_m: number;
  avg_grade_pct: number;
  /** Steepest 100m inside the section - uphill for a climb or flat, downhill for a descent. */
  steepest_100m_pct: number;
}

/** ok, or why a course has no sections: missing (no or flat elevation in the source) or
 * sparse (points too far apart to see hills between them). */
export type ElevationQuality = "ok" | "missing" | "sparse";

/** GET /v1/activities/{id}/sections - a run, walk or ride split into sections the same way as a
 * course, from its recorded altitude. */
export interface ActivitySections {
  object: "activity_sections";
  activity_id: string;
  elevation_quality: ElevationQuality;
  /** At most 200 [km, elevation_m] pairs, smoothed like the sections. */
  elevation_profile: [number, number][];
  sections: CourseSection[];
  climbs: Climb[];
}

export interface Climb {
  start_km: number;
  end_km: number;
  gain_m: number;
  avg_grade_pct: number;
}

export interface CourseRaceSummary {
  id: string;
  name: string;
  date: string;
  priority: RacePriority;
  result_s: number | null;
}

/** The shape returned by GET /v1/courses - full route/elevation detail is on
 * GET /v1/courses/{id} only (Course below). */
export interface CourseSummary {
  id: string;
  athlete_id: string;
  name: string;
  location_name: string;
  distance_km: number | null;
  source: "gpx" | "activity";
  created_at: string;
  race_count: number;
}

export interface Course extends CourseSummary {
  start_lat: number | null;
  start_lng: number | null;
  elevation_gain_m: number | null;
  elevation_loss_m: number | null;
  elevation_max_m: number | null;
  elevation_min_m: number | null;
  /** Start and finish within 200m. */
  is_loop: boolean;
  source_activity_id: string | null;
  /** Empty for a course created from an activity. */
  gpx_filename: string;
  /** Simplified [lat, lng] points (Douglas-Peucker), ~300-500 points. */
  route_polyline: [number, number][];
  /** [km, elevation_m] pairs, ~200 points evenly spaced by distance. */
  elevation_profile: [number, number][];
  /** The climb and steep_climb sections. */
  climbs: Climb[];
  races: CourseRaceSummary[];
  elevation_quality: ElevationQuality;
  /** The whole course split by grade, calculated on each request with the owner's settings
   * (or a preview's overrides). Empty unless elevation_quality is ok. */
  sections: CourseSection[];
}

export interface CourseUpdate {
  name?: string;
  location_name?: string;
}

export interface ShoeCatalogVersionUsage {
  version: string;
  usage_count: number;
}

export interface AdminShoeCatalogEntry {
  id: string;
  manufacturer: string;
  model: string;
  versions: ShoeCatalogVersionUsage[];
  added_by: string | null;
}

export interface AdminShoeCatalogImportEntry {
  manufacturer: string;
  model: string;
  version: string;
}

export interface AdminShoeCatalogImportResult {
  models_created: number;
  versions_added: number;
  skipped: number;
}

export interface AdminUser {
  id: string;
  name: string;
  email: string;
  date_joined: string;
  is_coach: boolean;
  is_admin: boolean;
}

export interface AdminUserUpdate {
  is_coach?: boolean;
  is_admin?: boolean;
}

export interface AdminRelationship {
  id: string;
  coach_name: string;
  athlete_name: string;
  role: ShareRole;
  granted: string;
}

export type CatalogAuditAction = "added" | "removed";

export interface CatalogAuditLogEntry {
  id: string;
  description: string;
  action: CatalogAuditAction;
  by: string | null;
  created: string;
}

export type RaceUpdate = Partial<RaceCreate> & { is_public?: boolean };

export interface GarminConnection {
  connected: boolean;
  email: string | null;
  key_expires_on: string | null;
  /** The sync window marker (where the next sync resumes) - not when a sync last ran. */
  last_synced_at: string | null;
  /** When a sync last ran, successful or not. */
  last_run_at: string | null;
  /** The newest Garmin activity ever pulled, by start time. */
  last_activity: { garmin_activity_id: number; start_time: string } | null;
  /** Most activities one sync pulls (1-100, default 50); null when not connected. */
  sync_limit: number | null;
}

export interface GarminSyncResult {
  object: "garmin_sync";
  id: string;
  found: number;
  already_synced: number;
  requested: number;
  failed: number;
  /** More remain in the window beyond this run - sync again. */
  truncated: boolean;
  /** Null when there was nothing new to import. */
  batch: UploadBatch | null;
}

export interface GarminSyncRun {
  id: string;
  started_at: string;
  finished_at: string | null;
  found: number;
  already_synced: number;
  requested: number;
  failed: number;
  truncated: boolean;
  error: string | null;
  batch: { id: string; status: UploadBatchStatus; counts: UploadBatch["counts"] } | null;
  activities: {
    garmin_activity_id: number;
    start_time: string;
    upload_status: string | null;
    activity_id: string | null;
    name: string | null;
    sport: Sport | null;
  }[];
}

/** `api_key` is write-only: required on first save, omit afterwards to keep the stored key. */
export interface GarminConnectionUpdate {
  api_key?: string;
  email?: string;
  key_expires_on?: string | null;
  /** 1-100; omit to leave it unchanged. */
  sync_limit?: number;
}

/** `latest` syncs only Garmin's newest activity; the session details are only valid with it. */
export interface GarminSyncParams {
  limit?: number;
  since?: string;
  latest?: boolean;
  weight_before_kg?: number;
  weight_after_kg?: number;
  fluids_ml?: number;
  shoe_id?: string;
  on_overlap?: OverlapHandling;
}

export type GarminWorkoutOpKind = "upsert_workout" | "schedule" | "reschedule" | "unschedule";

/** One operation for the Garmin bridge (`garmin-sync push-workouts`). `tcx` is only present while pending. */
export interface GarminWorkoutOp {
  object: "garmin_workout_op";
  id: string;
  kind: GarminWorkoutOpKind;
  status: "pending" | "done" | "failed";
  workout_id: string;
  scheduled_workout_id: string | null;
  date: string | null;
  name: string | null;
  tcx: string | null;
  garmin_workout_id: number | null;
  garmin_schedule_id: number | null;
  error: string | null;
  created: string;
  completed_at: string | null;
}

export interface GarminWorkoutOpInput {
  kind: GarminWorkoutOpKind;
  workout_id: string;
  scheduled_workout_id?: string;
  date?: string;
  name?: string;
  tcx?: string;
}

/** Which workouts and calendar entries are on Garmin Connect, and how much is still waiting. */
export interface GarminWorkoutLinks {
  workouts: { workout_id: string; garmin_workout_id: number; pushed_at: string }[];
  schedules: { scheduled_workout_id: string; garmin_schedule_id: number; scheduled_for: string }[];
  pending: number;
  failed: number;
}
