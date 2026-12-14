import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { QueryClient, QueryKey } from "@tanstack/react-query";
import { cleanStream, unpatchStream } from "../../api/activities";
import type { CleanStreamParams } from "../../api/activities";
import type { QueuedThresholdRebuild, StreamComparisonField } from "../../api/types";
import { followQueuedRebuild } from "./watchThresholdRebuild";

/** Issue #671 PR 4. The two stream writes the editor and the flags card share, kept in one
 * place the way FlagControls kept their detection controls: a write must refresh everything the
 * stream feeds (chart, stats, flags, patch list) and then follow the threshold rebuild it
 * queues, or athlete-wide views show numbers computed against the old values. Duplicated, the
 * two screens could drift into refreshing different halves - the bug class #652 was about.
 *
 * Per-call UI resets (closing a proposal panel) stay with the caller via React Query's
 * call-level callbacks, so the shared hook owns only the fetch, the refresh, and the rebuild
 * watch. */

/** Every cache the stream's data feeds, in either view: the activity's own stats and main
 * chart, its power curve and sections and best efforts (all computed from the stream), the flag
 * detection and the comparison that read it, the patch list, any open repair preview (its
 * stats go stale the moment the data moves), and both chart fetches - the page's and the
 * editor's high-resolution one.
 *
 * One function, used by both writers. The editor originally refreshed only its own three keys,
 * so repairing a spike there left Best Efforts and the activity page showing figures from the
 * spiky data, and a re-run of the detection re-seeded regions over the seconds just repaired -
 * the exact half-the-app-refreshes drift this module exists to prevent. Prefix keys, so each
 * entry matches however deep its own key goes.
 *
 * The one consumer that deliberately opts out is the editor's detection query - see
 * editorWriteKeys. Do not fold that carve-out back in here without re-reading issue #683. */
export function streamKeys(activityId: string, field: StreamComparisonField): QueryKey[] {
  return [
    ["stream-comparison", activityId, field],
    ["stream-flags", activityId, field],
    ["stream-repair-proposal", activityId],
    ["stream-patches", activityId],
    ["activity", activityId],
    ["activity-streams-chart", activityId],
    ["activity-streams-editor", activityId],
    ["activity-curve"],
    ["activity-sections"],
    ["best-efforts"],
  ];
}

/** The chart-fed caches an editor write CLEARS - but only their UNWATCHED copies, before the
 * invalidate pass (issue #683, part 2; the inactive-only shape fixed after the PR review).
 *
 * Why not plain invalidate (main's behavior): an invalidated key nobody is watching does
 * nothing until that view remounts, and a remount with the default staleTime draws its cached
 * frame first and refetches behind it. After a write the cached frame is a stream that no
 * longer exists: navigating back showed the pre-undo band for seconds (4.6 s measured, >10 s
 * when the API lagged) while the stat cards - which refetch fast - already told the truth.
 *
 * Why not clearing the mounted copies too (this file's first cut): two of these keys are open
 * while the editor is on screen, and emptying them takes the editor through the screen's
 * loading state - the workspace unmounts, regions and detection state die with it, and the
 * remount re-seeds the regions from the cached pre-write detection. The part 1 bug, with
 * 0.15-7 s of "Loading stream..." where the editor used to stay responsive on top.
 *
 * So: clear the INACTIVE copies (a remounted chart starts empty and says "Loading stream..."
 * - both chart components already render that without data), and let the invalidate pass
 * refetch the open ones in place, without unmounting (~100 ms in the staging capture). Prefix
 * keys, so the page's patch read and the flags card's deeper one are covered; the editor's
 * own open patch and series reads stay mounted and refresh through the invalidate pass. */
export function editorWriteClears(activityId: string): QueryKey[] {
  return [
    ["stream-patches", activityId],
    ["activity-streams-chart", activityId],
    ["activity-streams-editor", activityId],
  ];
}

/** What an editor write INVALIDATES: all of streamKeys except the flag-detection prefix (the
 * issue #683 seed carve-out) - including the chart keys just cleared, because clearing only
 * removed what was unwatched, and the mounted copies refresh through this pass.
 *
 * Everywhere else a check's result is content to refresh. In the editor it is also the *seed*
 * of the region list: invalidating that key on Apply made the mounted detection query refetch,
 * the workspace re-seeded regions from the answer, and a second Apply re-armed over seconds
 * whose proposal had just been written - while the refit itself partly relearned the model on
 * values the repair had just invented. One key, two meanings; the editor's write refreshes every
 * other consumer and skips this one. A Re-detect click still runs the check against the changed
 * stream (that is the "checks when asked" half), and the flags card - where the result really
 * is content, and where its own write refreshed an already-open flag list - keeps the full
 * streamKeys list. */
export function editorWriteKeys(activityId: string, field: StreamComparisonField): QueryKey[] {
  return streamKeys(activityId, field).filter((key) => key[0] !== "stream-flags");
}

/** Refresh every view derived from the stream, then start following the rebuild the write
 * queued, if it queued one. Exposed for the one write that has its own shape (patch-from-
 * source in the flags card), so its refresh cannot silently differ from the shared two. */
export function markStreamsChanged(
  queryClient: QueryClient,
  athleteId: string | undefined,
  result: QueuedThresholdRebuild,
  keys: readonly QueryKey[],
): void {
  for (const key of keys) {
    queryClient.invalidateQueries({ queryKey: key });
  }
  if (athleteId) {
    followQueuedRebuild(queryClient, athleteId, result);
  }
}

export interface StreamWriteOptions {
  activityId: string;
  /** The athlete whose threshold ledger a write queues a rebuild for; omit only where there is
   * nothing to follow (previews). */
  athleteId?: string;
  /** Recomputed per use, since the keys embed the activity and field. Must cover at least the
   * chart's own data source plus the patch list - the editor's conflicts read from it. */
  invalidateKeys: () => readonly QueryKey[];
  /** Keys whose UNWATCHED cache entries are dropped before the invalidate pass, so their next
   * mount starts from nothing instead of repainting a frame the write just changed. Only
   * inactive entries are removed; mounted readers keep their data and refetch in place (see
   * editorWriteClears for why both halves matter). */
  clearInactiveKeys?: () => readonly QueryKey[];
}

/** `apply` writes exactly a reviewed proposal (its stats in the body make a stale one a 409,
 * which is the point); `undo` restores one patch by id, always passing the id so the call never
 * depends on how many patches are active. Both settle with the shared refresh + rebuild watch. */
export function useStreamWrites(options: StreamWriteOptions) {
  const queryClient = useQueryClient();
  const finished = (result: QueuedThresholdRebuild) => {
    // Clear first: the invalidate pass then covers whatever is still mounted, and a key
    // dropped here cannot sit around marked-but-stale for the next mount to paint.
    if (options.clearInactiveKeys) {
      for (const key of options.clearInactiveKeys()) {
        queryClient.removeQueries({ queryKey: key, type: "inactive" });
      }
    }
    markStreamsChanged(queryClient, options.athleteId, result, options.invalidateKeys());
  };
  const apply = useMutation({
    mutationFn: (params: CleanStreamParams) => cleanStream(options.activityId, params),
    onSuccess: finished,
  });
  const undo = useMutation({
    mutationFn: (patchId: string) => unpatchStream(options.activityId, patchId),
    onSuccess: finished,
  });
  return { apply, undo };
}
