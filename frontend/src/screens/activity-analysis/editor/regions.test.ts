import { describe, expect, it } from "vitest";
import {
  activePatchSegments,
  emptyRegionState,
  patchConflicts,
  regionsReducer,
  totalSeconds,
} from "./regions";
import type { EditorRegion, RegionState } from "./regions";
import type { StreamPatchSummary } from "../../../api/types";

const DAY = 86_400; // no clamp is ever meant to hit it; tests pass real durations

function state(...regions: [string, number, number, "detected" | "manual"][]): RegionState {
  return {
    regions: regions.map(([id, startT, endT, origin]) => ({ id, startT, endT, kinds: [], origin })),
    nextId: 99,
  };
}

function region(r: EditorRegion): [number, number, string] {
  return [r.startT, r.endT, r.origin];
}

describe("regionsReducer", () => {
  it("adds a hand-drawn region with an id and sorts it in", () => {
    const next = regionsReducer(emptyRegionState(), { type: "add", startT: 600, endT: 660, duration: DAY });
    expect(next.regions).toHaveLength(1);
    expect(next.regions[0]).toMatchObject({ startT: 600, endT: 660, origin: "manual" });
    expect(next.nextId).toBe(2);
  });

  it("clamps a dragged region to the recording and swaps a backwards drag", () => {
    const clamped = regionsReducer(emptyRegionState(), { type: "add", startT: 650, endT: 700, duration: 680 });
    expect(clamped.regions.map(region)).toEqual([[650, 680, "manual"]]);
    const swapped = regionsReducer(emptyRegionState(), { type: "add", startT: 30, endT: 10, duration: DAY });
    expect(swapped.regions.map(region)).toEqual([[10, 30, "manual"]]);
  });

  it("drops a stray sub-second tap instead of making a region of it", () => {
    // Rounding would make 100 -> 100.5 a perfectly legal two-second region (100 to 101); a
    // sub-second drag is a stray tap either way, so it is refused before anything rounds.
    const next = regionsReducer(emptyRegionState(), { type: "add", startT: 100, endT: 100.5, duration: DAY });
    expect(next.regions).toEqual([]);
  });

  it("snaps edges to whole seconds, because a second is the unit a repair rewrites", () => {
    const dragged = regionsReducer(emptyRegionState(), { type: "add", startT: 200.4, endT: 300.6, duration: DAY });
    // A region starting at 200.4 displayed as "3:20", did not clash with an applied patch ending
    // at 200, and reached the 409 this panel exists to foresee; and the wire format carries
    // whole numbers only anyway (ActivityStreamPatchService.parseSegments).
    expect(dragged.regions.map(region)).toEqual([[200, 301, "manual"]]);
    expect(Object.keys(patchConflicts(dragged.regions, [[100, 200]]))).toEqual(["r1"]);
  });

  it("merges a new region that overlaps existing ones, including one before and one after", () => {
    const start = state(["a", 100, 200, "manual"], ["b", 300, 400, "detected"]);
    const next = regionsReducer(start, { type: "add", startT: 180, endT: 320, duration: DAY });
    expect(next.regions.map(region)).toEqual([[100, 400, "manual"]]);
  });

  it("merges regions that touch, because the server refuses an apply set that touches", () => {
    // The proposal endpoint's "Segments must not overlap" check is inclusive (prevEnd >=
    // nextStart), so a set where one segment ends on the second the next begins is refused
    // whole. Merging skips no uncovered second, and a sliver of a gap would round away anyway.
    const start = state(["a", 100, 200, "detected"]);
    const shared = regionsReducer(start, { type: "add", startT: 200, endT: 260, duration: DAY });
    expect(shared.regions.map(region)).toEqual([[100, 260, "manual"]]);
    const adjacent = regionsReducer(start, { type: "add", startT: 201, endT: 260, duration: DAY });
    expect(adjacent.regions.map(region)).toEqual([[100, 260, "manual"]]);
  });

  it("keeps a real gap a real gap, so the wireframe's 25-913 and 931-949 stay two regions", () => {
    const start = state(["a", 25, 913, "detected"]);
    const next = regionsReducer(start, { type: "add", startT: 931, endT: 949, duration: DAY });
    expect(next.regions.map(region)).toEqual([
      [25, 913, "detected"],
      [931, 949, "manual"],
    ]);
  });

  it("turns a resized detection into a hand edit, so re-detect cannot silently revert it", () => {
    const start = state(["d", 25, 913, "detected"]);
    const stretched = regionsReducer(start, { type: "resize", id: "d", edge: "end", time: 960, duration: DAY });
    expect(stretched.regions.map(region)).toEqual([[25, 960, "manual"]]);
    // The same detection run again must not silently pull the end back to 913: the person
    // stretched it, and that part is a hand decision now.
    const after = regionsReducer(stretched, {
      type: "replaceDetected",
      segments: [{ start_t: 25, end_t: 913, reference_confirmed: true, kinds: ["cadence_lock"], multiplier: 2 }],
      duration: DAY,
    });
    expect(after.regions.map(region)).toEqual([[25, 960, "manual"]]);
  });

  it("drops a new detection that lands on a hand-drawn region instead of merging into it", () => {
    // Manual wins over overlap: a detection re-run must be able to neither erase an edit (the
    // detected 100-200 is gone) nor expand around one (90-190 would have swallowed the hand
    // stretch's uncovered 90-149 back into a repair the person took out).
    const start = state(["a", 100, 200, "detected"], ["b", 150, 260, "manual"]);
    const next = regionsReducer(start, {
      type: "replaceDetected",
      segments: [{ start_t: 90, end_t: 190, reference_confirmed: false, kinds: ["spike"], multiplier: null }],
      duration: DAY,
    });
    expect(next.regions.map(region)).toEqual([[150, 260, "manual"]]);
  });

  it("keeps a trimmed detected region trimmed through re-detect", () => {
    // The decision case from the review: 25-913 shrunk to 25-900 because 900-913 is real data.
    // The trim made the region manual, and a re-run of the check that still finds 25-913 must
    // not silently restore it.
    const seeded = regionsReducer(emptyRegionState(), {
      type: "replaceDetected",
      segments: [{ start_t: 25, end_t: 913, reference_confirmed: true, kinds: ["cadence_lock"], multiplier: 2 }],
      duration: DAY,
    });
    const trimmed = regionsReducer(seeded, { type: "resize", id: seeded.regions[0].id, edge: "end", time: 900, duration: DAY });
    expect(trimmed.regions.map(region)).toEqual([[25, 900, "manual"]]);
    const again = regionsReducer(trimmed, {
      type: "replaceDetected",
      segments: [{ start_t: 25, end_t: 913, reference_confirmed: true, kinds: ["cadence_lock"], multiplier: 2 }],
      duration: DAY,
    });
    expect(again.regions.map(region)).toEqual([[25, 900, "manual"]]);
  });

  it("still unions the kinds when fresh detections merge with each other", () => {
    // The drop rule is only about manual regions; two detections that abut each other stay one
    // repair run (a touching pair is not an applyable set).
    const next = regionsReducer(emptyRegionState(), {
      type: "replaceDetected",
      segments: [
        { start_t: 100, end_t: 200, reference_confirmed: true, kinds: ["cadence_lock"], multiplier: 2 },
        { start_t: 201, end_t: 260, reference_confirmed: true, kinds: ["spike"], multiplier: null },
      ],
      duration: DAY,
    });
    expect(next.regions).toHaveLength(1);
    expect(next.regions[0].kinds).toEqual(["cadence_lock", "spike"]);
  });

  it("unions the kinds of merged detections", () => {
    const next = regionsReducer(emptyRegionState(), {
      type: "replaceDetected",
      segments: [
        { start_t: 100, end_t: 200, reference_confirmed: true, kinds: ["cadence_lock"], multiplier: 2 },
        { start_t: 190, end_t: 260, reference_confirmed: true, kinds: ["spike"], multiplier: null },
      ],
      duration: DAY,
    });
    expect(next.regions).toHaveLength(1);
    expect(next.regions[0].kinds).toEqual(["cadence_lock", "spike"]);
  });

  it("replaces old detections but keeps hand-drawn regions untouched where nothing overlaps", () => {
    const start = state(["m", 5000, 5060, "manual"], ["d", 100, 200, "detected"]);
    const next = regionsReducer(start, {
      type: "replaceDetected",
      segments: [{ start_t: 800, end_t: 900, reference_confirmed: false, kinds: ["spike"], multiplier: null }],
      duration: DAY,
    });
    // The old 100-200 detection is gone (a fresh Detect owns detections), the manual stretch and
    // the new detection stand side by side.
    expect(next.regions.map(region)).toEqual([
      [800, 900, "detected"],
      [5000, 5060, "manual"],
    ]);
  });

  it("returns the same state when a re-detect finds exactly what was already there", () => {
    const start = regionsReducer(emptyRegionState(), {
      type: "replaceDetected",
      segments: [{ start_t: 100, end_t: 200, reference_confirmed: true, kinds: ["spike"], multiplier: null }],
      duration: DAY,
    });
    const again = regionsReducer(start, {
      type: "replaceDetected",
      segments: [{ start_t: 100, end_t: 200, reference_confirmed: true, kinds: ["spike"], multiplier: null }],
      duration: DAY,
    });
    expect(again).toBe(start);
  });

  it("resizes one edge and merges when an edge is dragged into a neighbour", () => {
    const start = state(["a", 100, 200, "manual"], ["b", 260, 320, "manual"]);
    const shrunk = regionsReducer(start, { type: "resize", id: "b", edge: "start", time: 240, duration: DAY });
    expect(shrunk.regions.map(region)).toEqual([
      [100, 200, "manual"],
      [240, 320, "manual"],
    ]);
    const merged = regionsReducer(start, { type: "resize", id: "b", edge: "start", time: 150, duration: DAY });
    expect(merged.regions.map(region)).toEqual([[100, 320, "manual"]]);
  });

  it("drops a region resized past its own other edge rather than inverting it", () => {
    const start = state(["a", 100, 200, "manual"]);
    const next = regionsReducer(start, { type: "resize", id: "a", edge: "start", time: 250, duration: DAY });
    expect(next.regions).toEqual([]);
  });

  it("ignores a resize of an id that is gone and a remove that matches nothing", () => {
    const start = state(["a", 100, 200, "manual"]);
    expect(regionsReducer(start, { type: "resize", id: "zz", edge: "start", time: 150, duration: DAY })).toBe(start);
    expect(regionsReducer(start, { type: "remove", id: "zz" })).toBe(start);
  });

  it("removes by id and clears", () => {
    const start = state(["a", 100, 200, "manual"], ["b", 300, 400, "detected"]);
    expect(regionsReducer(start, { type: "remove", id: "a" }).regions.map((r) => r.id)).toEqual(["b"]);
    expect(regionsReducer(start, { type: "clear" }).regions).toEqual([]);
  });
});

describe("limits", () => {
  function summary(overrides: Partial<StreamPatchSummary> = {}): StreamPatchSummary {
    return {
      id: "pat_1",
      field: "heartrate",
      mode: "interpolate",
      detected_kind: null,
      exclude_from_hr_metrics: false,
      segments: [[100, 200]],
      created_at: "2026-12-01T10:00:00Z",
      undone_at: null,
      ...overrides,
    };
  }

  it("totals disjoint regions the way the server counts them, both end seconds included", () => {
    // 1801 + 101: the server sums `endT - startT + 1` per segment against the same 3,600 cap
    // (validateSegments), so counting spans instead would wave through sets that run over by a
    // second per region. Regions keep at least a full second between them, so the sum cannot
    // double-count one.
    const under = state(["a", 0, 1800, "manual"], ["b", 2000, 2100, "manual"]);
    expect(totalSeconds(under.regions)).toBe(1902);
    const over = state(["a", 0, 3000, "manual"], ["b", 4000, 4601, "manual"]);
    expect(totalSeconds(over.regions)).toBe(3603);
  });

  it("lists only active patch segments for the field being edited", () => {
    const patches: StreamPatchSummary[] = [
      summary(),
      summary({ id: "pat_2", undone_at: "2026-12-02T10:00:00Z", segments: [[500, 600]] }),
      summary({ id: "pat_3", field: "power", segments: [[800, 900]] }),
    ];
    expect(activePatchSegments(patches, "heartrate")).toEqual([[100, 200]]);
    expect(activePatchSegments(undefined, "heartrate")).toEqual([]);
  });

  it("flags regions overlapping an applied segment and leaves the rest alone", () => {
    // Patch segments are inclusive second ranges: a region starting at 201 begins a second after
    // the patch's last second, so it and everything further out are clear.
    const regions = state(["a", 150, 180, "manual"], ["b", 201, 300, "manual"], ["c", 400, 500, "manual"]);
    const conflicts = patchConflicts(regions.regions, [[100, 200]]);
    expect(Object.keys(conflicts)).toEqual(["a"]);
    expect(conflicts.a).toEqual([[100, 200]]);
  });

  it("reports endpoint-touching as a conflict because both sides would write second 200", () => {
    const touching = state(["t", 200, 260, "manual"]);
    expect(patchConflicts(touching.regions, [[100, 200]])).toEqual({ t: [[100, 200]] });
  });
});
