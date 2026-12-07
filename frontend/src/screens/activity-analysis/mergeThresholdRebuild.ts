import type { MergeResult, MergeThresholdRebuild, ThresholdRebuildJob } from "../../api/types";

/** How the merge dialog handles the athlete-wide threshold-history/TSS rebuild a merge needs.
 * "background" and "wait" both queue it on the server; "wait" keeps the dialog open on a progress
 * bar until it finishes. "skip" leaves it for Preferences > Best efforts. */
export type RebuildChoice = "background" | "wait" | "skip";

export const REBUILD_CHOICES: { value: RebuildChoice; label: string; hint: string }[] = [
  {
    value: "background",
    label: "In the background",
    hint: "Thresholds and TSS catch up shortly after the merge.",
  },
  {
    value: "wait",
    label: "Now, showing progress",
    hint: "Wait here until thresholds and TSS are rebuilt.",
  },
  {
    value: "skip",
    label: "Not now",
    hint: "Rebuild later from Preferences > Best efforts.",
  },
];

/** e.g. "312 activities affected", from a merge preview's threshold_rebuild_activity_count. Null
 * when the preview hasn't loaded or the merge needs no rebuild. */
export function rebuildScopeLabel(count: number | null | undefined): string | null {
  if (count == null) return null;
  return count === 1 ? "1 activity affected" : `${count.toLocaleString()} activities affected`;
}

/** The preview's activity count for the hide checkbox's current state. The preview reports it
 * both ways, so toggling the checkbox needs no new preview. With hiding, falls back to the plain
 * count when the source can't be hidden (the merge will refuse that anyway). */
export function previewRebuildCount(
  preview: Pick<MergeResult, "threshold_rebuild_activity_count" | "threshold_rebuild_activity_count_hiding_source"> | undefined,
  hideSource: boolean,
): number | null | undefined {
  if (!preview) return undefined;
  if (hideSource) return preview.threshold_rebuild_activity_count_hiding_source ?? preview.threshold_rebuild_activity_count;
  return preview.threshold_rebuild_activity_count;
}

export function thresholdRebuildParam(choice: RebuildChoice): MergeThresholdRebuild {
  return choice === "skip" ? "skip" : "queue";
}

const PHASE_LABELS: Record<NonNullable<ThresholdRebuildJob["phase"]>, string> = {
  ftp: "Rebuilding FTP history",
  critical_run_power: "Rebuilding critical run power history",
  threshold_pace: "Rebuilding threshold pace history",
  tss: "Re-rating TSS",
};

export function isRebuildFinished(job: ThresholdRebuildJob | undefined): boolean {
  return job?.status === "ready" || job?.status === "failed";
}

/** 0-1 within the running phase, or null while the size of the phase isn't known yet. */
export function rebuildPhaseFraction(job: ThresholdRebuildJob): number | null {
  if (job.status === "ready") return 1;
  if (!job.total_items) return null;
  return Math.min(1, job.processed_items / job.total_items);
}

/** e.g. "Re-rating TSS - 40 of 300 activities (step 2 of 2)". */
export function rebuildProgressLabel(job: ThresholdRebuildJob): string {
  if (job.status === "queued") return "Waiting to start…";
  if (job.status === "ready") return "Thresholds and TSS rebuilt.";
  if (job.status === "failed") return job.error_message || "The rebuild failed.";
  if (!job.phase) return "Starting…";
  const steps = [...job.fields, "tss"];
  const step = steps.indexOf(job.phase) + 1;
  const counts = job.total_items ? ` - ${job.processed_items} of ${job.total_items} activities` : "";
  const stepText = step > 0 ? ` (step ${step} of ${steps.length})` : "";
  return `${PHASE_LABELS[job.phase]}${counts}${stepText}`;
}
