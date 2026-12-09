import { describe, expect, it } from "vitest";
import type { ThresholdRebuildJob } from "../../api/types";
import {
  isRebuildFinished,
  previewRebuildCount,
  rebuildPhaseFraction,
  rebuildProgressLabel,
  rebuildScopeLabel,
  thresholdRebuildParam,
} from "./mergeThresholdRebuild";

function job(overrides: Partial<ThresholdRebuildJob>): ThresholdRebuildJob {
  return {
    id: "trb_1",
    object: "threshold_rebuild_job",
    status: "processing",
    phase: null,
    processed_items: 0,
    total_items: null,
    error_message: "",
    activity_id: "act_1",
    fields: ["ftp"],
    from_date: "2026-02-21",
    created_at: "2026-12-05T15:10:39Z",
    started_at: "2026-12-05T15:10:40Z",
    completed_at: null,
    ...overrides,
  };
}

describe("thresholdRebuildParam", () => {
  it("queues for both background and wait, and skips only for skip", () => {
    expect(thresholdRebuildParam("background")).toBe("queue");
    expect(thresholdRebuildParam("wait")).toBe("queue");
    expect(thresholdRebuildParam("skip")).toBe("skip");
  });
});

describe("rebuildScopeLabel", () => {
  it("counts the activities, or is null when there is nothing to rebuild", () => {
    expect(rebuildScopeLabel(undefined)).toBeNull();
    expect(rebuildScopeLabel(null)).toBeNull();
    expect(rebuildScopeLabel(1)).toBe("1 activity affected");
    expect(rebuildScopeLabel(312)).toBe("312 activities affected");
  });
});

describe("rebuildProgressLabel", () => {
  it("names the phase, its counts and the step out of the fields plus TSS", () => {
    expect(rebuildProgressLabel(job({ phase: "ftp", processed_items: 120, total_items: 300 }))).toBe(
      "Rebuilding FTP history - 120 of 300 activities (step 1 of 2)",
    );
    expect(rebuildProgressLabel(job({ phase: "tss", processed_items: 40, total_items: 300 }))).toBe(
      "Re-rating TSS - 40 of 300 activities (step 2 of 2)",
    );
  });

  it("covers the states either side of a running phase", () => {
    expect(rebuildProgressLabel(job({ status: "queued" }))).toBe("Waiting to start…");
    expect(rebuildProgressLabel(job({}))).toBe("Starting…");
    expect(rebuildProgressLabel(job({ status: "ready" }))).toBe("Thresholds and TSS rebuilt.");
    expect(rebuildProgressLabel(job({ status: "failed", error_message: "It broke." }))).toBe("It broke.");
  });
});

describe("rebuildPhaseFraction", () => {
  it("is null until the phase size is known, then the share processed", () => {
    expect(rebuildPhaseFraction(job({}))).toBeNull();
    expect(rebuildPhaseFraction(job({ phase: "ftp", processed_items: 75, total_items: 300 }))).toBe(0.25);
    expect(rebuildPhaseFraction(job({ status: "ready" }))).toBe(1);
  });
});

describe("isRebuildFinished", () => {
  it("is true only for ready and failed", () => {
    expect(isRebuildFinished(undefined)).toBe(false);
    expect(isRebuildFinished(job({ status: "queued" }))).toBe(false);
    expect(isRebuildFinished(job({ status: "ready" }))).toBe(true);
    expect(isRebuildFinished(job({ status: "failed" }))).toBe(true);
  });
});

describe("previewRebuildCount", () => {
  const preview = { threshold_rebuild_activity_count: 12, threshold_rebuild_activity_count_hiding_source: 11 };

  it("switches with the hide checkbox, from the one preview", () => {
    expect(previewRebuildCount(preview, false)).toBe(12);
    expect(previewRebuildCount(preview, true)).toBe(11);
  });

  it("falls back to the plain count when the source can't be hidden", () => {
    expect(previewRebuildCount({ ...preview, threshold_rebuild_activity_count_hiding_source: null }, true)).toBe(12);
  });

  it("is undefined before the preview loads", () => {
    expect(previewRebuildCount(undefined, true)).toBeUndefined();
  });
});
