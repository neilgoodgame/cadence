import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { QueryClient, QueryKey } from "@tanstack/react-query";
import { cleanStream, unpatchStream } from "../../api/activities";
import type { CleanStreamParams } from "../../api/activities";
import type { QueuedThresholdRebuild } from "../../api/types";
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
}

/** `apply` writes exactly a reviewed proposal (its stats in the body make a stale one a 409,
 * which is the point); `undo` restores one patch by id, always passing the id so the call never
 * depends on how many patches are active. Both settle with the shared refresh + rebuild watch. */
export function useStreamWrites(options: StreamWriteOptions) {
  const queryClient = useQueryClient();
  const finished = (result: QueuedThresholdRebuild) => {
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
