import { describe, expect, it } from "vitest";
import {
  REPAIR_TOTAL_LIMIT_S,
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
    const next = regionsReducer(emptyRegionState(), { type: "add", startT: 100, endT: 100.5, duration: DAY });
    expect(next.regions).toEqual([]);
  });

  it("merges a new region that overlaps existing ones, including one before and one after", () => {
    const start = state(["a", 100, 200, "manual"], ["b", 300, 400, "detected"]);
    const next = regionsReducer(start, { type: "add", startT: 180, endT: 320, duration: DAY });
    expect(next.regions.map(region)).toEqual([[100, 400, "manual"]]);
  });

  it("keeps touching regions separate, so a hand-drawn one beside a detected one stays deletable", () => {
    const start = state(["a", 100, 200, "detected"]);
    const next = regionsReducer(start, { type: "add", startT: 200, endT: 260, duration: DAY });
    expect(next.regions.map(region)).toEqual([
      [100, 200, "detected"],
      [200, 260, "manual"],
    ]);
  });

  it("lets a hand-drawn region win a merge, so re-detect cannot erase an edit", () => {
    const start = state(["a", 100, 200, "detected"], ["b", 150, 260, "manual"]);
    const next = regionsReducer(start, {
      type: "replaceDetected",
      segments: [{ start_t: 90, end_t: 190, reference_confirmed: false, kinds: ["spike"], multiplier: null }],
      duration: DAY,
    });
    expect(next.regions.map(region)).toEqual([[90, 260, "manual"]]);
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

  it("totals disjoint regions and flags only over-budget totals", () => {
    const under = state(["a", 0, 1800, "manual"], ["b", 2000, 2100, "manual"]);
    expect(totalSeconds(under.regions)).toBe(1900);
    const over = state(["a", 0, 3000, "manual"], ["b", 4000, 4601, "manual"]);
    expect(totalSeconds(over.regions)).toBeGreaterThan(REPAIR_TOTAL_LIMIT_S);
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
