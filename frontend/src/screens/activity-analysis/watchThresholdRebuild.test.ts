import { QueryClient } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ThresholdRebuildJob } from "../../api/types";
import { MAX_FAILED_POLLS, REBUILD_INVALIDATES, rebuildJobQueryKey, watchThresholdRebuild } from "./watchThresholdRebuild";

const getThresholdRebuildJob = vi.fn();
vi.mock("../../api/athletes", () => ({
  getThresholdRebuildJob: (...args: unknown[]) => getThresholdRebuildJob(...args),
}));

function job(status: ThresholdRebuildJob["status"]): ThresholdRebuildJob {
  return {
    id: "trb_1",
    object: "threshold_rebuild_job",
    status,
    phase: status === "processing" ? "tss" : null,
    processed_items: 0,
    total_items: null,
    error_message: "",
    activity_id: "act_1",
    fields: ["ftp"],
    from_date: "2026-03-01",
    created_at: "2026-12-05T15:10:39Z",
    started_at: null,
    completed_at: null,
  };
}

const noSleep = () => Promise.resolve();

describe("watchThresholdRebuild", () => {
  beforeEach(() => {
    getThresholdRebuildJob.mockReset();
  });

  it("polls until ready, keeps the cache current, then refreshes every view the rebuild changes", async () => {
    getThresholdRebuildJob.mockResolvedValueOnce(job("processing")).mockResolvedValueOnce(job("ready"));
    const queryClient = new QueryClient();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");

    const finished = await watchThresholdRebuild(queryClient, "usr_1", "trb_1", noSleep);

    expect(finished?.status).toBe("ready");
    expect(getThresholdRebuildJob).toHaveBeenCalledTimes(2);
    expect(queryClient.getQueryData(rebuildJobQueryKey("trb_1"))).toEqual(job("ready"));
    const invalidated = invalidate.mock.calls.map(([filters]) => filters?.queryKey?.[0]);
    expect(invalidated).toEqual(REBUILD_INVALIDATES);
    expect(invalidated).toContain("calendar");
  });

  it("refreshes nothing when the rebuild failed", async () => {
    getThresholdRebuildJob.mockResolvedValueOnce(job("failed"));
    const queryClient = new QueryClient();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");

    const finished = await watchThresholdRebuild(queryClient, "usr_1", "trb_1", noSleep);

    expect(finished?.status).toBe("failed");
    expect(invalidate).not.toHaveBeenCalled();
  });

  it("gives up with null after repeated failed polls instead of polling forever", async () => {
    getThresholdRebuildJob.mockImplementation(() => Promise.reject(new Error("404")));

    const finished = await watchThresholdRebuild(new QueryClient(), "usr_1", "trb_1", noSleep);

    expect(finished).toBeNull();
    expect(getThresholdRebuildJob).toHaveBeenCalledTimes(MAX_FAILED_POLLS);
  });

  it("only counts failures in a row", async () => {
    getThresholdRebuildJob
      .mockRejectedValueOnce(new Error("blip"))
      .mockRejectedValueOnce(new Error("blip"))
      .mockResolvedValueOnce(job("processing"))
      .mockRejectedValueOnce(new Error("blip"))
      .mockResolvedValueOnce(job("ready"));

    const finished = await watchThresholdRebuild(new QueryClient(), "usr_1", "trb_1", noSleep);

    expect(finished?.status).toBe("ready");
  });
});
