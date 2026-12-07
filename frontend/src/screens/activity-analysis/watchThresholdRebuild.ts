import type { QueryClient } from "@tanstack/react-query";
import { getThresholdRebuildJob } from "../../api/athletes";
import type { ThresholdRebuildJob } from "../../api/types";
import { isRebuildFinished } from "./mergeThresholdRebuild";

/** The poll interval when the server sends no Retry-After. */
export const REBUILD_POLL_MS = 2000;

/** A Retry-After is honoured within these bounds, so a bad header can neither hammer the server
 * nor stall the progress bar. */
export const MIN_POLL_MS = 1000;
export const MAX_POLL_MS = 30_000;

/** Consecutive failed polls before giving up - a job that can't be read (lost, or the network is
 * down) mustn't be polled forever. */
export const MAX_FAILED_POLLS = 5;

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
 * read MAX_FAILED_POLLS times running or went MAX_STALL_MS without changing. */
export async function watchThresholdRebuild(
  queryClient: QueryClient,
  athleteId: string,
  jobId: string,
  sleep: (ms: number) => Promise<void> = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
  now: () => number = Date.now,
): Promise<ThresholdRebuildJob | null> {
  let deadline = now() + MAX_STALL_MS;
  let lastState: string | null = null;
  let failures = 0;
  for (;;) {
    let delay = REBUILD_POLL_MS;
    try {
      const { job, retryAfterSeconds } = await getThresholdRebuildJob(athleteId, jobId);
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
    } catch {
      failures += 1;
      if (failures >= MAX_FAILED_POLLS) return null;
    }
    if (now() + delay > deadline) return null;
    await sleep(delay);
  }
}
