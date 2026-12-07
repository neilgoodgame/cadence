import type { QueryClient } from "@tanstack/react-query";
import { getThresholdRebuildJob } from "../../api/athletes";
import type { ThresholdRebuildJob } from "../../api/types";
import { isRebuildFinished } from "./mergeThresholdRebuild";

export const REBUILD_POLL_MS = 2000;

/** Consecutive failed polls before giving up - a job that can't be read (lost, or the network is
 * down) mustn't be polled forever. */
export const MAX_FAILED_POLLS = 5;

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

/** Polls a merge's ThresholdRebuildJob until it finishes, keeping its query cache entry current,
 * then refreshes every view the rebuild changed. Runs outside any component, so the refresh still
 * happens when the merge dialog was closed straight away ("In the background"). Resolves with the
 * finished job, or null if it couldn't be read MAX_FAILED_POLLS times running. */
export async function watchThresholdRebuild(
  queryClient: QueryClient,
  athleteId: string,
  jobId: string,
  sleep: (ms: number) => Promise<void> = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
): Promise<ThresholdRebuildJob | null> {
  let failures = 0;
  for (;;) {
    try {
      const job = await getThresholdRebuildJob(athleteId, jobId);
      failures = 0;
      queryClient.setQueryData(rebuildJobQueryKey(jobId), job);
      if (isRebuildFinished(job)) {
        if (job.status === "ready") {
          for (const key of REBUILD_INVALIDATES) {
            queryClient.invalidateQueries({ queryKey: [key] });
          }
        }
        return job;
      }
    } catch {
      failures += 1;
      if (failures >= MAX_FAILED_POLLS) return null;
    }
    await sleep(REBUILD_POLL_MS);
  }
}
