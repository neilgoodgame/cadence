import { describe, expect, it } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import { editorWriteClears, editorWriteKeys, streamKeys } from "./streamWrites";

describe("streamKeys", () => {
  it("covers both views' stream caches, so neither writer refreshes half the app", () => {
    const keys = streamKeys("act_1", "heartrate");
    // The editor's original three-key refresh list covered only its own column: after a repair
    // there, Best Efforts, the activity page's stats, the main chart and the cached detection
    // kept serving pre-repair numbers. The contract is that ONE list serves both writers, and
    // it includes the editor's own two reads (chart data and any open preview) so the flags
    // card refreshing also refreshes the editor.
    for (const key of [
      ["stream-comparison", "act_1", "heartrate"],
      ["stream-flags", "act_1", "heartrate"],
      ["stream-repair-proposal", "act_1"],
      ["stream-patches", "act_1"],
      ["activity", "act_1"],
      ["activity-streams-chart", "act_1"],
      ["activity-streams-editor", "act_1"],
      ["activity-curve"],
      ["activity-sections"],
      ["best-efforts"],
    ]) {
      expect(keys).toContainEqual(key);
    }
  });
});

describe("editorWriteKeys + editorWriteClears", () => {
  it("invalidates all but the detection prefix, and separately clears the chart keys", () => {
    const all = streamKeys("act_1", "heartrate");
    const clears = editorWriteClears("act_1");
    const invalidates = editorWriteKeys("act_1", "heartrate");

    // The editor write refreshes the whole shared list EXCEPT the one seed-carve-out (the
    // #683 detection story)...
    expect(invalidates).toEqual(all.filter((key) => key[0] !== "stream-flags"));
    expect(invalidates).not.toContainEqual(["stream-flags", "act_1", "heartrate"]);
    expect(all).toContainEqual(["stream-flags", "act_1", "heartrate"]);
    // ...and additionally drops the chart keys' UNWATCHED copies (the #683 part 2 story).
    // Prefix keys, so the page's patch read and the card's deeper one are covered; the
    // editor's own OPEN reads (patch list, high-res series) stay mounted and refetch in
    // place - clearing those too would tear the editor down mid-write (PR review).
    expect(clears).toEqual([
      ["stream-patches", "act_1"],
      ["activity-streams-chart", "act_1"],
      ["activity-streams-editor", "act_1"],
    ]);
  });

  it("the clear pass drops unwatched frames; invalidate alone would keep them readable", () => {
    // The mechanism part 2 turns on. A cache entry with no active observer is what the next
    // mount paints from; removeQueries(type: "inactive") takes exactly those, while an
    // invalidate leaves the frame in place behind a background refetch. Mounted readers are
    // covered by the editor tests, which delay the mocked stream so a teardown would show.
    const client = new QueryClient();
    const chartKey = ["activity-streams-chart", "act_1"];
    const stale = { fields: { time: [0], heartrate: [140] } };
    client.setQueryData(chartKey, stale);

    client.invalidateQueries({ queryKey: chartKey });
    expect(client.getQueryData(chartKey)).toBe(stale);

    for (const key of editorWriteClears("act_1")) {
      client.removeQueries({ queryKey: key, type: "inactive" });
    }
    expect(client.getQueryData(chartKey)).toBeUndefined();
  });
});
