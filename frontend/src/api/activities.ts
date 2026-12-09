import { apiFetch } from "./client";
import type {
  Activity,
  ActivityComment,
  ActivitySections,
  ActivitySourceSummary,
  ActivitySplits,
  ActivityUpdate,
  CourseSectionSettings,
  DataList,
  DurationCurve,
  Lap,
  List,
  MergeActivityParams,
  MergeResult,
  OverlapPair,
  SplitsMode,
  StreamComparison,
  StreamComparisonField,
  StreamFlagKind,
  RepairMethod,
  RepairProposal,
  StreamFlagParams,
  StreamFlags,
  StreamCleanResult,
  StreamPatchResult,
  StreamPatchSummary,
  StreamsResponse,
  StreamUnpatchResult,
  QueuedThresholdRebuild,
  Tag,
  WorkoutSport,
  WorkoutStep,
} from "./types";

export interface ListActivitiesParams {
  q?: string;
  sort?: string;
  sport?: string;
  environment?: string;
  tag?: string;
  after?: string;
  before?: string;
  limit?: number;
  cursor?: string;
  [key: string]: string | number | undefined;
}

export function toQueryString(params: Record<string, string | number | boolean | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined) {
      search.set(key, String(value));
    }
  }
  const query = search.toString();
  return query ? `?${query}` : "";
}

export function listActivities(params: ListActivitiesParams = {}): Promise<List<Activity>> {
  return apiFetch<List<Activity>>(`/v1/activities${toQueryString(params)}`);
}

/** Pages through every activity matching `params`, ignoring any `limit`/`cursor` passed in -
 * ActivityController hard-caps a single page at 200 (`Math.min(limit, 200)`) regardless of what's
 * requested, so a date-bounded query for an aggregate view (e.g. the dashboard's 16-week training
 * history) silently drops the oldest activities once an athlete has more than 200 within the
 * window - found live: a real account with 259 activities in its 16-week window had the oldest
 * ~4 weeks render as empty bars, since the single-page fetch kept only the 200 most recent. */
export async function listAllActivities(params: Omit<ListActivitiesParams, "limit" | "cursor">): Promise<Activity[]> {
  const all: Activity[] = [];
  let cursor: string | undefined;
  do {
    const page: List<Activity> = await listActivities({ ...params, cursor, limit: 200 });
    all.push(...page.data);
    cursor = page.has_more ? (page.next_cursor ?? undefined) : undefined;
  } while (cursor);
  return all;
}

export function getActivity(id: string): Promise<Activity> {
  return apiFetch<Activity>(`/v1/activities/${id}`);
}

export interface ListActivityOverlapsParams {
  activityId?: string;
  sport?: string;
  crossSport?: boolean;
  device?: string;
  otherDevice?: string;
  environment?: string;
  from?: string;
  to?: string;
  minOverlapPct?: number;
  maxStartDeltaSeconds?: number;
  minDurationSeconds?: number;
  includeResolved?: boolean;
  limit?: number;
  cursor?: string;
  [key: string]: string | number | boolean | undefined;
}

/** Issue #498's detection backbone - pairs of the athlete's activities whose recorded
 * intervals overlap (the same ride recorded twice, e.g. Zwift + a head unit, but also any
 * genuinely overlapping pair). Used by DuplicatesCard's "maybe a duplicate" candidate search. */
export function listActivityOverlaps(params: ListActivityOverlapsParams): Promise<List<OverlapPair>> {
  return apiFetch<List<OverlapPair>>(`/v1/activities/overlaps${toQueryString(params)}`);
}

/** Runs, walks and rides only (422 otherwise). `preview` overrides the owner's section settings
 * for this response only, as on getCourse. */
export function getActivitySections(id: string, preview?: Partial<CourseSectionSettings>): Promise<ActivitySections> {
  return apiFetch<ActivitySections>(`/v1/activities/${id}/sections${toQueryString(preview ?? {})}`);
}

/** Rebuilds the stored elevation series from the activity's records. */
export function recomputeActivityElevation(id: string): Promise<ActivitySections> {
  return apiFetch<ActivitySections>(`/v1/activities/${id}/recompute-elevation`, { method: "POST" });
}

/** Laps, fixed 1km/5km splits, or (elevation) one split per section of the activity's own
 * recorded elevation - like getRaceSplits, but with no goal/target reference or delta. */
export function getActivitySplits(id: string, mode: SplitsMode): Promise<ActivitySplits> {
  return apiFetch<ActivitySplits>(`/v1/activities/${id}/splits${toQueryString({ mode })}`);
}

export function updateActivity(id: string, patch: ActivityUpdate): Promise<Activity> {
  return apiFetch<Activity>(`/v1/activities/${id}`, { method: "PATCH", body: patch });
}

/** Issue #501. `params.preview` computes and returns the result without writing anything. */
export function mergeActivity(targetId: string, params: MergeActivityParams): Promise<MergeResult> {
  return apiFetch<MergeResult>(`/v1/activities/${targetId}/merge`, { method: "POST", body: params });
}

/** Reverses targetId's own latest active merge. 422 if there's none, or it's a merge chain. */
export function unmergeActivity(targetId: string): Promise<Activity & QueuedThresholdRebuild> {
  return apiFetch<Activity & QueuedThresholdRebuild>(`/v1/activities/${targetId}/unmerge`, { method: "POST" });
}

export function deleteActivity(id: string): Promise<void> {
  return apiFetch<void>(`/v1/activities/${id}`, { method: "DELETE" });
}

export function recomputeActivityTss(id: string): Promise<Activity> {
  return apiFetch<Activity>(`/v1/activities/${id}/recompute-tss`, { method: "POST" });
}

/** Backfills max_power/cadence/elevation/calories/trimp etc. from stored records - for
 * activities ingested before that computation existed. Can't recover avg_left_balance_pct
 * (never persisted per-sample - see the backend's recompute-stats view docstring). */
export function recomputeActivityStats(id: string): Promise<Activity> {
  return apiFetch<Activity>(`/v1/activities/${id}/recompute-stats`, { method: "POST" });
}

export function deleteAllActivities(): Promise<void> {
  return apiFetch<void>("/v1/activities", { method: "DELETE" });
}

export function getLaps(id: string): Promise<DataList<Lap>> {
  return apiFetch<DataList<Lap>>(`/v1/activities/${id}/laps`);
}

/** Re-derives laps from the activity's matched workout, replacing whatever laps it currently
 * has - the manual, on-demand equivalent of the lap_source=matched_workout auto-import
 * behavior, for activities matched before this feature existed or manually linked. */
export function regenerateActivityLaps(id: string): Promise<DataList<Lap>> {
  return apiFetch<DataList<Lap>>(`/v1/activities/${id}/regenerate-laps`, { method: "POST" });
}

export interface InferredWorkout {
  name: string;
  sport: WorkoutSport;
  steps: WorkoutStep[];
}

export function inferWorkout(id: string, autoDetectRepeats: boolean): Promise<InferredWorkout> {
  return apiFetch<InferredWorkout>(`/v1/activities/${id}/infer-workout${toQueryString({ auto_detect_repeats: autoDetectRepeats })}`);
}

export function getStreams(
  id: string,
  fields?: string[],
  resolution: "high" | "medium" | "low" = "high",
): Promise<StreamsResponse> {
  const params = toQueryString({ fields: fields?.join(","), resolution });
  return apiFetch<StreamsResponse>(`/v1/activities/${id}/streams${params}`);
}

export function getCurves(id: string, metric: "power" | "heartrate" = "power"): Promise<DurationCurve> {
  return apiFetch<DurationCurve>(`/v1/activities/${id}/curves${toQueryString({ metric })}`);
}

/** Issue #503 (phase 1). Every non-primary stream kept alongside this activity - the activity's
 * own current primary stream is never listed here (see ActivitySourceSummary). */
export function listActivitySources(id: string): Promise<ActivitySourceSummary[]> {
  return apiFetch<ActivitySourceSummary[]>(`/v1/activities/${id}/sources`);
}

/** Issue #503 (phase 1). Swaps id's current primary stream for field with sourceId's stream
 * (from listActivitySources) - always reversible by calling this again with the other source. */
export function setActivityPrimarySource(
  id: string,
  field: StreamComparisonField,
  sourceId: string,
): Promise<Activity & QueuedThresholdRebuild> {
  return apiFetch<Activity & QueuedThresholdRebuild>(`/v1/activities/${id}/primary-source`, {
    method: "POST",
    body: { field, source_id: sourceId },
  });
}

/** Issue #503 (phase 4). Agreement statistics between two of this activity's stored streams for
 * field - a/b each accept "primary" (the activity's current live stream) or a real source id
 * from listActivitySources. */
export function getStreamComparison(
  id: string,
  field: StreamComparisonField,
  a: string,
  b: string,
  zoneBreakdown?: boolean,
  excludeDropouts?: boolean,
): Promise<StreamComparison> {
  const params = toQueryString({
    field,
    a,
    b,
    zone_breakdown: zoneBreakdown,
    exclude_dropouts: excludeDropouts,
  });
  return apiFetch<StreamComparison>(`/v1/activities/${id}/streams/compare${params}`);
}

/** Issues #540/#636. Detects bad stretches (contact loss, cadence lock, HR-model outliers,
 * spikes) on one of this activity's streams - read-only, always recomputed fresh, never
 * persisted. reference accepts "primary" or a real source id from listActivitySources; omitting
 * it yields weaker (or, for contact_loss on heartrate/cadence, no) confirmation. thresholds
 * overrides any detector defaults. */
export function detectStreamFlags(
  id: string,
  field: StreamComparisonField,
  kind: StreamFlagKind,
  reference?: string,
  thresholds?: Partial<StreamFlagParams>,
): Promise<StreamFlags> {
  const params = toQueryString({ field, kind, reference, ...thresholds });
  return apiFetch<StreamFlags>(`/v1/activities/${id}/streams/flags${params}`);
}

export interface ProposeStreamRepairParams {
  field: "heartrate" | "power";
  /** Explicit [start_t, end_t] pairs, or "flagged" to detect now (kind then required). */
  segments: [number, number][] | "flagged";
  kind?: StreamFlagKind;
  params?: Partial<StreamFlagParams>;
  method?: RepairMethod;
  interpolate_max_s?: number;
}

/** Issue #636 (part 2). Proposes replacement values for flagged stretches without changing
 * anything - review the result before any apply step. */
export function proposeStreamRepair(id: string, params: ProposeStreamRepairParams): Promise<RepairProposal> {
  return apiFetch<RepairProposal>(`/v1/activities/${id}/streams/repair-proposal`, { method: "POST", body: params });
}

export interface CleanStreamParams extends ProposeStreamRepairParams {
  preview?: boolean;
  /** heartrate only: keep the repaired seconds out of HR-based stats (avg/max HR, zones, TRIMP, TSS,
   * HR curves and best efforts, decoupling). The values stay on the stream. */
  exclude_from_hr_metrics?: boolean;
  /** The stats of the proposal the caller reviewed, per segment in order; the request is refused
   * (409) if the data has changed so that they no longer match. */
  proposal_stats?: { mean_delta: number | null; max_abs_delta: number | null }[];
}

/** Issue #636 (part 3). Writes the repair proposeStreamRepair would propose, in a
 * single-source stream, and recomputes the activity's stats. Undo with unpatchStream. */
export function cleanStream(id: string, params: CleanStreamParams): Promise<StreamCleanResult & QueuedThresholdRebuild> {
  return apiFetch<StreamCleanResult & QueuedThresholdRebuild>(`/v1/activities/${id}/streams/clean`, {
    method: "POST",
    body: params,
  });
}

/** Issue #636 (part 3). Every patch on id (newest first), applied (undone_at null) or undone. */
export function listStreamPatches(id: string, field?: StreamComparisonField): Promise<DataList<StreamPatchSummary>> {
  return apiFetch<DataList<StreamPatchSummary>>(
    `/v1/activities/${id}/streams/patches${field ? `?field=${field}` : ""}`,
  );
}

export interface PatchStreamParams {
  field: StreamComparisonField;
  from_source: string;
  /** Either an explicit [start_t, end_t] inclusive pair, or "flagged" to patch whatever
   * detectStreamFlags currently finds (kind/reference then required). */
  segments: [number, number][] | "flagged";
  kind?: StreamFlagKind;
  reference?: string;
  preview: boolean;
}

/** Issue #540 (phase 6). Rewrites id's *primary* stream for field, at segments, with
 * from_source's own stored reading there - never touches a stored source, only the primary. */
export function patchStream(id: string, params: PatchStreamParams): Promise<StreamPatchResult & QueuedThresholdRebuild> {
  return apiFetch<StreamPatchResult & QueuedThresholdRebuild>(`/v1/activities/${id}/streams/patch`, {
    method: "POST",
    body: params,
  });
}

/** Issue #540 (phase 6). Undoes one of id's active StreamPatches (from patchStream). patchId is
 * required only if more than one active patch exists on this activity (not just this field) -
 * omit it when there's at most one, same convention unmergeActivity's own merge_id uses. */
export function unpatchStream(id: string, patchId?: string): Promise<StreamUnpatchResult & QueuedThresholdRebuild> {
  return apiFetch<StreamUnpatchResult & QueuedThresholdRebuild>(`/v1/activities/${id}/streams/unpatch`, {
    method: "POST",
    body: patchId ? { patch_id: patchId } : {},
  });
}

export function listTags(): Promise<DataList<Tag>> {
  return apiFetch<DataList<Tag>>("/v1/tags");
}

/** Creates a standalone tag with no activities yet. Rejects (409) if the athlete already has a
 * tag with this name, case-insensitive. */
export function createTag(name: string): Promise<Tag> {
  return apiFetch<Tag>("/v1/tags", { method: "POST", body: { name } });
}

export function tagActivity(activityId: string, name: string): Promise<{ activity_id: string; tag: Tag }> {
  return apiFetch(`/v1/activities/${activityId}/tags`, { method: "POST", body: { name } });
}

export function untagActivity(activityId: string, tagId: string): Promise<void> {
  return apiFetch<void>(`/v1/activities/${activityId}/tags/${tagId}`, { method: "DELETE" });
}

/** Removes the tag entirely, including every activity link it has - not just an unused one. */
export function deleteTag(tagId: string): Promise<void> {
  return apiFetch<void>(`/v1/tags/${tagId}`, { method: "DELETE" });
}

/** If `name` collides with an existing tag (case-insensitive), merges into it instead - every
 * activity linked to this tag ends up linked to the existing one, and this tag is removed.
 * Returns whichever tag now holds `name`. */
export function renameTag(tagId: string, name: string): Promise<Tag> {
  return apiFetch<Tag>(`/v1/tags/${tagId}`, { method: "PATCH", body: { name } });
}

export function listComments(activityId: string): Promise<DataList<ActivityComment>> {
  return apiFetch<DataList<ActivityComment>>(`/v1/activities/${activityId}/comments`);
}

export function createComment(activityId: string, text: string, parentId?: string): Promise<ActivityComment> {
  return apiFetch<ActivityComment>(`/v1/activities/${activityId}/comments`, {
    method: "POST",
    body: { text, parent_id: parentId },
  });
}

export function deleteComment(activityId: string, commentId: string): Promise<void> {
  return apiFetch<void>(`/v1/activities/${activityId}/comments/${commentId}`, { method: "DELETE" });
}
