import { describe, expect, it } from "vitest";
import { editorWriteKeys, streamKeys } from "./streamWrites";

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

describe("editorWriteKeys", () => {
  it("is the shared list minus exactly the detection prefix (issue #683)", () => {
    const all = streamKeys("act_1", "heartrate");
    const editor = editorWriteKeys("act_1", "heartrate");

    // One entry may be carved out, no more: the shared list exists so a write refreshes every
    // consumer, and the editor's write skips only the detection query - there its result is the
    // region list's seed, not content (re-running it on a write refit the model on values the
    // repair invented, then re-seeded regions nobody asked for).
    expect(editor).toHaveLength(all.length - 1);
    expect(editor).not.toContainEqual(["stream-flags", "act_1", "heartrate"]);
    for (const key of editor) {
      expect(all).toContainEqual(key);
      expect(key[0]).not.toBe("stream-flags");
    }
    // The flags card's own write keeps the full list: its flag list still refreshes after its
    // patch-from-reference write.
    expect(all).toContainEqual(["stream-flags", "act_1", "heartrate"]);
  });
});
