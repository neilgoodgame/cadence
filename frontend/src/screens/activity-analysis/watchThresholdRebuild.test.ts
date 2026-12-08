import { QueryClient } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type ThresholdRebuildJob } from "../../api/types";
import {
  MAX_OUTAGE_MS,
  MAX_POLL_MS,
  MAX_RETRY_DELAY_MS,
  MAX_STALL_MS,
  MIN_POLL_MS,
  REBUILD_INVALIDATES,
  REBUILD_POLL_MS,
  followQueuedRebuild,
  rebuildJobQueryKey,
  watchThresholdRebuild,
} from "./watchThresholdRebuild";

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

function reply(status: ThresholdRebuildJob["status"], retryAfterSeconds: number | null = null) {
  return { job: job(status), retryAfterSeconds };
}

const noSleep = () => Promise.resolve();

describe("watchThresholdRebuild", () => {
  beforeEach(() => {
    getThresholdRebuildJob.mockReset();
  });

  it("polls until ready, keeps the cache current, then refreshes every view the rebuild changes", async () => {
    getThresholdRebuildJob.mockResolvedValueOnce(reply("processing")).mockResolvedValueOnce(reply("ready"));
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

  it("still refreshes when the rebuild failed, since part of it may have committed", async () => {
    getThresholdRebuildJob.mockResolvedValueOnce(reply("failed"));
    const queryClient = new QueryClient();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");

    const finished = await watchThresholdRebuild(queryClient, "usr_1", "trb_1", noSleep);

    expect(finished?.status).toBe("failed");
    expect(invalidate.mock.calls.map(([filters]) => filters?.queryKey?.[0])).toEqual(REBUILD_INVALIDATES);
  });

  it("keeps polling through a network outage, backing off, and finishes once it clears", async () => {
    getThresholdRebuildJob.mockImplementation(() => Promise.reject(new TypeError("network down")));
    getThresholdRebuildJob.mockResolvedValueOnce(reply("processing"));
    for (let i = 0; i < 20; i++) getThresholdRebuildJob.mockRejectedValueOnce(new TypeError("network down"));
    getThresholdRebuildJob.mockResolvedValueOnce(reply("ready"));
    let clock = 0;
    const sleeps: number[] = [];

    const finished = await watchThresholdRebuild(
      new QueryClient(),
      "usr_1",
      "trb_1",
      (ms) => {
        sleeps.push(ms);
        clock += ms;
        return Promise.resolve();
      },
      () => clock,
    );

    expect(finished?.status).toBe("ready");
    const outageSleeps = sleeps.slice(1, 21);
    expect(outageSleeps[0]).toBe(REBUILD_POLL_MS);
    expect(outageSleeps[1]).toBe(REBUILD_POLL_MS * 2);
    expect(Math.max(...outageSleeps)).toBe(MAX_RETRY_DELAY_MS);
  });

  it("gives up with null once polls have failed for MAX_OUTAGE_MS", async () => {
    getThresholdRebuildJob.mockImplementation(() => Promise.reject(new TypeError("network down")));
    let clock = 0;

    const finished = await watchThresholdRebuild(
      new QueryClient(),
      "usr_1",
      "trb_1",
      (ms) => {
        clock += ms;
        return Promise.resolve();
      },
      () => clock,
    );

    expect(finished).toBeNull();
    expect(clock).toBeGreaterThanOrEqual(MAX_OUTAGE_MS);
    expect(clock).toBeLessThan(MAX_OUTAGE_MS + MAX_RETRY_DELAY_MS + 1);
  });

  it.each([401, 403, 404])("gives up at once when the server answers %i", async (status) => {
    getThresholdRebuildJob.mockImplementation(() =>
      Promise.reject(new ApiError(status, { error: { type: "x", code: "x", message: "no", param: null } })),
    );

    const finished = await watchThresholdRebuild(new QueryClient(), "usr_1", "trb_1", noSleep);

    expect(finished).toBeNull();
    expect(getThresholdRebuildJob).toHaveBeenCalledTimes(1);
  });

  it("keeps polling through a 503", async () => {
    getThresholdRebuildJob
      .mockRejectedValueOnce(new ApiError(503, { error: { type: "x", code: "x", message: "busy", param: null } }))
      .mockResolvedValueOnce(reply("ready"));

    const finished = await watchThresholdRebuild(new QueryClient(), "usr_1", "trb_1", noSleep);

    expect(finished?.status).toBe("ready");
  });

  it("only counts failures in a row", async () => {
    getThresholdRebuildJob
      .mockRejectedValueOnce(new Error("blip"))
      .mockRejectedValueOnce(new Error("blip"))
      .mockResolvedValueOnce(reply("processing"))
      .mockRejectedValueOnce(new Error("blip"))
      .mockResolvedValueOnce(reply("ready"));

    const finished = await watchThresholdRebuild(new QueryClient(), "usr_1", "trb_1", noSleep);

    expect(finished?.status).toBe("ready");
  });

  it("waits as long as the server's Retry-After asks, within bounds", async () => {
    getThresholdRebuildJob
      .mockResolvedValueOnce(reply("processing", 5))
      .mockResolvedValueOnce(reply("processing", 0))
      .mockResolvedValueOnce(reply("processing", 3600))
      .mockResolvedValueOnce(reply("processing"))
      .mockResolvedValueOnce(reply("ready"));
    const sleeps: number[] = [];

    await watchThresholdRebuild(new QueryClient(), "usr_1", "trb_1", (ms) => {
      sleeps.push(ms);
      return Promise.resolve();
    });

    expect(sleeps).toEqual([5000, MIN_POLL_MS, MAX_POLL_MS, REBUILD_POLL_MS]);
  });

  it("gives up with null on a job that never finishes, so Undo isn't disabled for good", async () => {
    // Say, queued with no worker to run it.
    getThresholdRebuildJob.mockResolvedValue(reply("queued", 2));
    let clock = 0;

    const finished = await watchThresholdRebuild(
      new QueryClient(),
      "usr_1",
      "trb_1",
      (ms) => {
        clock += ms;
        return Promise.resolve();
      },
      () => clock,
    );

    expect(finished).toBeNull();
    expect(clock).toBeLessThanOrEqual(MAX_STALL_MS);
    expect(getThresholdRebuildJob).toHaveBeenCalledTimes(MAX_STALL_MS / 2000 + 1);
  });

  it("keeps watching a job that is still changing, however long it takes overall", async () => {
    // Queued behind other jobs, then a long rebuild: well past the stall limit in total, but it
    // never goes that long without a change.
    let clock = 0;
    let polls = 0;
    const stepMs = MAX_STALL_MS / 2;
    getThresholdRebuildJob.mockImplementation(() => {
      polls += 1;
      if (polls > 6) return Promise.resolve(reply("ready"));
      const progressing = { ...job("processing"), processed_items: polls };
      return Promise.resolve({ job: progressing, retryAfterSeconds: null });
    });

    const finished = await watchThresholdRebuild(
      new QueryClient(),
      "usr_1",
      "trb_1",
      (ms) => {
        clock += ms + stepMs;
        return Promise.resolve();
      },
      () => clock,
    );

    expect(finished?.status).toBe("ready");
    expect(clock).toBeGreaterThan(2 * MAX_STALL_MS);
  });
});

describe("followQueuedRebuild", () => {
  beforeEach(() => {
    getThresholdRebuildJob.mockReset();
  });

  it("follows the job an action queued, by athlete and job id", async () => {
    getThresholdRebuildJob.mockResolvedValue(reply("ready"));
    const queryClient = new QueryClient();

    followQueuedRebuild(queryClient, "usr_1", { threshold_rebuild: "queued", threshold_rebuild_job_id: "trb_1" });

    await vi.waitFor(() => expect(getThresholdRebuildJob).toHaveBeenCalledWith("usr_1", "trb_1"));
  });

  it("does nothing when no job was queued, or the athlete isn't known", () => {
    const queryClient = new QueryClient();

    followQueuedRebuild(queryClient, "usr_1", { threshold_rebuild: "not_needed", threshold_rebuild_job_id: null });
    followQueuedRebuild(queryClient, undefined, { threshold_rebuild: "queued", threshold_rebuild_job_id: "trb_1" });

    expect(getThresholdRebuildJob).not.toHaveBeenCalled();
  });
});
