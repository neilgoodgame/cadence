import { describe, expect, it } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import type { QueryKey } from "@tanstack/react-query";
import { editorWriteKeys, editorWriteResets, streamKeys } from "./streamWrites";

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

describe("editorWriteKeys + editorWriteResets", () => {
  it("together cover the shared list except the detection carve-out (issue #683)", () => {
    const all = streamKeys("act_1", "heartrate");
    const resets = editorWriteResets("act_1");
    const invalidates = editorWriteKeys("act_1", "heartrate");
    const asText = (keys: QueryKey[]) => keys.map((key) => JSON.stringify(key));

    // Nothing that only feeds a chart is merely marked stale - it is cleared (reset): the
    // editorWriteResets story is the #683 capture. Everything else the stream feeds is still
    // invalidated normally...
    expect(resets).toEqual([
      ["stream-patches", "act_1"],
      ["activity-streams-chart", "act_1"],
      ["activity-streams-editor", "act_1"],
    ]);
    const covered = [...asText(resets), ...asText(invalidates)];
    for (const key of all) {
      if (JSON.stringify(key) === JSON.stringify(["stream-flags", "act_1", "heartrate"])) {
        continue; // the one true skip, asserted below
      }
      expect(covered).toContain(JSON.stringify(key));
    }
    // ...and no key is both reset and invalidated, and nothing outside the list was added.
    expect(invalidates.filter((key) => asText(resets).includes(JSON.stringify(key)))).toHaveLength(0);
    expect(invalidates.length + resets.length).toBe(all.length - 1);
    // The one true skip stays the detection prefix: the flags card keeps refreshing its own
    // flag list after its patch-from-reference write, the editor's write does not re-run
    // checks nobody asked for.
    expect(invalidates).not.toContainEqual(["stream-flags", "act_1", "heartrate"]);
    expect(all).toContainEqual(["stream-flags", "act_1", "heartrate"]);
  });

  it("a reset drops the stale frame; an invalidate keeps it readable", () => {
    // The mechanism the part 2 fix turns on: invalidate on an unwatched key only marks it
    // stale, and the next mount renders it behind a background refetch - the pre-write band
    // on the activity page. A reset removes it, so that mount starts at "Loading stream…".
    const client = new QueryClient();
    const chartKey = ["activity-streams-chart", "act_1"];
    const stale = { fields: { time: [0], heartrate: [140] } };
    client.setQueryData(chartKey, stale);

    client.invalidateQueries({ queryKey: chartKey });
    expect(client.getQueryData(chartKey)).toBe(stale);

    for (const key of editorWriteResets("act_1")) {
      client.resetQueries({ queryKey: key });
    }
    expect(client.getQueryData(chartKey)).toBeUndefined();
  });
});
