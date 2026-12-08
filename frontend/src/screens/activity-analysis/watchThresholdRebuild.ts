import type { QueryClient } from "@tanstack/react-query";
import { getThresholdRebuildJob } from "../../api/athletes";
import { ApiError, type QueuedThresholdRebuild, type ThresholdRebuildJob } from "../../api/types";
import { isRebuildFinished } from "./mergeThresholdRebuild";

/** The poll interval when the server sends no Retry-After. */
export const REBUILD_POLL_MS = 2000;

/** A Retry-After is honoured within these bounds, so a bad header can neither hammer the server
 * nor stall the progress bar. */
export const MIN_POLL_MS = 1000;
export const MAX_POLL_MS = 30_000;

/** How long polls may fail in a row, retried with a growing delay, before giving up - a job that
 * can't be read mustn't be polled forever, but a blip in the network (a few seconds, or a
 * minute) mustn't end the watch while the rebuild runs on: giving up re-enables Undo, which would
 * then race the rebuild's lock. A response that says the job can't be read at all (not found, not
 * allowed) gives up at once. */
export const MAX_OUTAGE_MS = 10 * 60 * 1000;

/** The retry delay after a failed poll starts at REBUILD_POLL_MS and doubles, up to this. */
export const MAX_RETRY_DELAY_MS = 15_000;

/** A failed poll that retrying won't fix: the job isn't there, or isn't ours to read. */
function isPermanentFailure(error: unknown): boolean {
  if (!(error instanceof ApiError)) return false;
  return error.status >= 400 && error.status < 500 && error.status !== 408 && error.status !== 429;
}

/** How long a job may go without any change - status, phase or progress - before it's taken to
 * be stuck (say, queued with no worker to run it) and watching on would only keep Undo disabled.
 * Measured from the last change, not from the start: a job can legitimately sit queued behind the
 * athlete's earlier jobs, or behind another rebuild's lock (the server retries it every minute or
 * so, for up to 2 hours). Past this, the dialog stops waiting rather than keep Undo disabled. */
export const MAX_STALL_MS = 35 * 60 * 1000;

/** Everything that shows TSS, intensity or a threshold - all of which the rebuild can change. */
export const REBUILD_INVALIDATES = [
  "activity",
  "activities",
  "thresholds",
  "threshold-history",
  "threshold-suggestions",
  "zones",
  "fitness",
  "calendar",
  "race-block",
];

export function rebuildJobQueryKey(jobId: string) {
  return ["threshold-rebuild-job", jobId] as const;
}

function pollDelayMs(retryAfterSeconds: number | null): number {
  if (retryAfterSeconds == null || !Number.isFinite(retryAfterSeconds)) return REBUILD_POLL_MS;
  return Math.min(MAX_POLL_MS, Math.max(MIN_POLL_MS, retryAfterSeconds * 1000));
}

/** Polls a merge's ThresholdRebuildJob until it finishes, keeping its query cache entry current,
 * then refreshes every view the rebuild changed (even when it failed, since part of it may have committed). Polls as often as the server's Retry-After asks.
 * Runs outside any component, so the refresh still happens when the merge dialog was closed
 * straight away ("In the background"). Resolves with the finished job, or null if it couldn't be
 * read for MAX_OUTAGE_MS running (or at once, if the server says it never can be), or went
 * MAX_STALL_MS without changing. */
export async function watchThresholdRebuild(
  queryClient: QueryClient,
  athleteId: string,
  jobId: string,
  sleep: (ms: number) => Promise<void> = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
  now: () => number = Date.now,
): Promise<ThresholdRebuildJob | null> {
  let deadline = now() + MAX_STALL_MS;
  let lastState: string | null = null;
  let failingSince: number | null = null;
  let failures = 0;
  for (;;) {
    let delay: number;
    try {
      const { job, retryAfterSeconds } = await getThresholdRebuildJob(athleteId, jobId);
      failingSince = null;
      failures = 0;
      queryClient.setQueryData(rebuildJobQueryKey(jobId), job);
      const state = `${job.status}|${job.phase}|${job.processed_items}|${job.total_items}`;
      if (state !== lastState) {
        lastState = state;
        deadline = now() + MAX_STALL_MS;
      }
      if (isRebuildFinished(job)) {
        // A failed job too: it commits the ledgers, then TSS in batches, so a failure part-way
        // still leaves some of its changes in place for the views to pick up.
        for (const key of REBUILD_INVALIDATES) {
          queryClient.invalidateQueries({ queryKey: [key] });
        }
        return job;
      }
      delay = pollDelayMs(retryAfterSeconds);
    } catch (error) {
      if (isPermanentFailure(error)) return null;
      failingSince ??= now();
      if (now() - failingSince >= MAX_OUTAGE_MS) return null;
      delay = Math.min(MAX_RETRY_DELAY_MS, REBUILD_POLL_MS * 2 ** failures);
      failures += 1;
    }
    if (now() + delay > deadline) return null;
    await sleep(delay);
  }
}

/** Issue #652: follows the rebuild job an action (unmerge, a primary-source swap, a stream patch,
 * clean or undo) queued, if it queued one, so every view the rebuild changes is refreshed when it
 * lands. Fire and forget, as the merge dialog's own watch is. */
export function followQueuedRebuild(
  queryClient: QueryClient,
  athleteId: string | undefined,
  response: QueuedThresholdRebuild,
): void {
  if (athleteId && response.threshold_rebuild_job_id) {
    void watchThresholdRebuild(queryClient, athleteId, response.threshold_rebuild_job_id);
  }
}
