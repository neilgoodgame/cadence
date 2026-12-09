import { describe, expect, it } from "vitest";
import type { LeafStep, RepeatGroup, WorkoutStep } from "../../api/types";
import { buildPlanLayout, describeSegment, findPlanSegment, segmentTarget } from "./planOverlay";

function leaf(overrides: Partial<LeafStep> = {}): LeafStep {
  return {
    kind: "block",
    end_type: "time",
    duration: 300,
    distance: null,
    target_type: "power",
    target_low: 100,
    target_high: 100,
    power_unit: "pct_ftp",
    target2_type: "none",
    target2_low: null,
    target2_high: null,
    note: "",
    ...overrides,
  };
}

function group(repeat: number, children: WorkoutStep[]): RepeatGroup {
  return { kind: "repeat", repeat, note: "", children };
}

const segs = (steps: WorkoutStep[], sport: "bike" | "run" = "bike", pace: number | null = null) => buildPlanLayout(steps, sport, pace).segments;

const refs = { powerWatts: 250, maxHr: 185 };

describe("buildPlanLayout", () => {
  it("lays steps end-to-end from t=0 in planned time", () => {
    const built = segs([leaf({ kind: "warmup", duration: 600 }), leaf({ duration: 300 })]);
    expect(built.map((s) => [s.t0, s.t1, s.label])).toEqual([
      [0, 600, "WU"],
      [600, 900, "Work"],
    ]);
  });

  it("expands repeat groups once per rep, innermost-first rep numbering", () => {
    const built = segs([group(3, [leaf({ kind: "block", duration: 300 }), leaf({ kind: "rec", duration: 120 })])]);
    expect(built).toHaveLength(6);
    expect(built.map((s) => s.label)).toEqual(["Work 1/3", "Rec 1/3", "Work 2/3", "Rec 2/3", "Work 3/3", "Rec 3/3"]);
    expect(built[5].t1).toBe(3 * (300 + 120));
  });

  it("nested repeats keep the inner rep index (Lap.repeat_index convention)", () => {
    const inner = group(2, [leaf({ duration: 60 })]);
    const built = segs([group(2, [inner])]);
    expect(built).toHaveLength(4);
    expect(built.map((s) => s.label)).toEqual(["Work 1/2", "Work 2/2", "Work 1/2", "Work 2/2"]);
  });

  it("one untimed step fails the whole chain instead of shifting later bands left", () => {
    // Drawing the rec/cool after the manual step would pin their bands over whatever the
    // athlete actually did in that window - the misleading render the act_hkdwyeywbpbwzm
    // debugging session was about.
    const layout = buildPlanLayout([leaf({ duration: 600 }), leaf({ end_type: "manual", duration: null }), leaf({ duration: 300 })], "bike", null);
    expect(layout.segments).toHaveLength(0);
    expect(layout.incompleteReason).toContain("manual-lap");
  });

  it("infers a run distance step's time from threshold pace, keeping the chain complete", () => {
    // 3 km at 90% of a 4:30/km threshold pace -> pace 300 s/km -> 900 s.
    const layout = buildPlanLayout([leaf({ end_type: "distance", duration: null, distance: 3000, target_type: "pace", target_low: 90, target_high: 90 })], "run", 270);
    expect(layout.incompleteReason).toBeNull();
    expect(layout.segments).toHaveLength(1);
    expect(layout.segments[0].t1).toBe(900);
  });

  it("run distance steps without a threshold pace hide the overlay and suggest setting one", () => {
    const layout = buildPlanLayout([leaf({ end_type: "distance", duration: null, distance: 3000 })], "run", null);
    expect(layout.segments).toHaveLength(0);
    expect(layout.incompleteReason).toContain("distance-timed");
    expect(layout.incompleteReason).toContain("threshold pace");
  });

  it("a bike distance step hides the overlay without the pace suggestion (no inference for bikes)", () => {
    const layout = buildPlanLayout([leaf({ end_type: "distance", duration: null, distance: 20000 })], "bike", null);
    expect(layout.segments).toHaveLength(0);
    expect(layout.incompleteReason).toContain("distance-timed");
    expect(layout.incompleteReason).not.toContain("threshold pace");
  });
});

describe("findPlanSegment", () => {
  const built = segs([leaf({ kind: "warmup", duration: 600 }), leaf({ duration: 300 })]);

  it("finds the segment containing a time, half-open at the top", () => {
    expect(findPlanSegment(built, 0)?.label).toBe("WU");
    expect(findPlanSegment(built, 600)?.label).toBe("Work");
    expect(findPlanSegment(built, 900)).toBeNull();
    expect(findPlanSegment(built, 1200)).toBeNull();
  });
});

describe("segmentTarget", () => {
  it("scales %-FTP targets by the power reference and keeps ramp direction", () => {
    const seg = { key: "s0", kind: "cool" as const, leaf: leaf({ kind: "cool", target_low: 55, target_high: 40 }), label: "CD", t0: 0, t1: 300 };
    const t = segmentTarget(seg, "power", refs);
    expect(t?.start).toBeCloseTo(137.5);
    expect(t?.end).toBeCloseTo(100);
  });

  it("passes watts-unit targets through unscaled", () => {
    const seg = segs([leaf({ target_low: 200, target_high: 220, power_unit: "watts" })])[0];
    expect(segmentTarget(seg, "power", refs)).toEqual({ start: 200, end: 220 });
  });

  it("returns null for a power chart without a power reference", () => {
    const seg = segs([leaf()])[0];
    expect(segmentTarget(seg, "power", { powerWatts: null, maxHr: 185 })).toBeNull();
  });

  it("resolves HR targets against max HR, not LTHR", () => {
    const seg = segs([leaf({ target_type: "hr", target_low: 75, target_high: 85 })])[0];
    expect(segmentTarget(seg, "heartrate", refs)).toEqual({ start: (75 / 100) * 185, end: (85 / 100) * 185 });
    // …and never against the power reference.
    expect(segmentTarget(seg, "power", refs)).toBeNull();
  });

  it("cadence targets are already in rpm", () => {
    const seg = segs([leaf({ target_type: "cadence", target_low: 90, target_high: 95 })])[0];
    expect(segmentTarget(seg, "cadence", refs)).toEqual({ start: 90, end: 95 });
    expect(segmentTarget(seg, "power", refs)).toBeNull();
  });

  it("a pace-targeted run block has no power or HR band", () => {
    const seg = segs([leaf({ target_type: "pace", target_low: 92, target_high: 92 })], "run", 270)[0];
    expect(segmentTarget(seg, "power", refs)).toBeNull();
    expect(segmentTarget(seg, "heartrate", refs)).toBeNull();
  });

  it("open/manual steps carry no target", () => {
    const seg = segs([leaf({ duration: 300 }), leaf({ target_type: "open", target_low: null, target_high: null })])[1];
    expect(segmentTarget(seg, "power", refs)).toBeNull();
  });
});

describe("describeSegment", () => {
  it("renders watts with units and the reference when scaling percents", () => {
    const seg = segs([leaf({ duration: 600, target_low: 88, target_high: 88 })])[0];
    expect(describeSegment(seg, refs)).toBe("Work · 00:10:00 · 88% FTP · 220 W");
  });

  it("falls back to percent wording when no power reference exists", () => {
    const seg = segs([leaf({ target_low: 100, target_high: 100 })])[0];
    expect(describeSegment(seg, { powerWatts: null, maxHr: 185 })).toBe("Work · 00:05:00 · 100% FTP");
  });
});
