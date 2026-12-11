import { describe, expect, it } from "vitest";
import { streamKeys } from "./streamWrites";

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
