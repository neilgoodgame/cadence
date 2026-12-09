import type { LeafStep, StepKind, WorkoutSport, WorkoutStep } from "../../api/types";
import { fmtDuration, isGroup, leafDuration } from "../workouts/workoutTree";

/** The StreamChart metrics, i.e. the y-axes a planned target can be drawn against. Kept
 * structurally identical to StreamChart's own `Metric` union so the two can't drift apart. */
export type OverlayMetric = "power" | "heartrate" | "cadence";

/** One flattened leaf step placed on the activity's own timeline: steps run back-to-back from
 * recording t=0 using their planned (not recorded) durations, so a late start or an overrun
 * shows up as a horizontal offset between a band and the actual trace, instead of being
 * stretched away. This "drift is the information" alignment was a deliberate product choice -
 * don't "fix" it by re-anchoring bands to actual lap boundaries. */
export interface PlanSegment {
  key: string;
  kind: StepKind;
  leaf: LeafStep;
  /** Compact in-chart label, e.g. "Work 2/5". Full wording lives in describeSegment. */
  label: string;
  /** Seconds-since-start, [t0, t1). */
  t0: number;
  t1: number;
}

/** Real-unit references a %-of-X plan target needs to become chart units (W / bpm / rpm). */
export interface PlanReference {
  /** FTP or critical_run power at the activity's date, in watts; null until the athlete has one. */
  powerWatts: number | null;
  /** Max HR used to resolve %-of-max-HR step targets. Steps are authored against %max
   * (see workoutTree's MAXHR convention), NOT against LTHR - the heart_rate ZoneSet's
   * `reference` is LTHR and must never be used here, it's a different baseline. */
  maxHr: number;
}

interface FlatLeaf {
  leaf: LeafStep;
  /** 1-based position inside the innermost enclosing repeat group; 0 outside any group.
   * Innermost-wins mirrors the Lap.repeat_index convention (Lap, api/types.ts). */
  repIndex: number;
  repTotal: number;
}

function flatten(steps: WorkoutStep[], out: FlatLeaf[] = []): FlatLeaf[] {
  for (const step of steps) {
    if (isGroup(step)) {
      const reps = Math.max(1, step.repeat || 1);
      for (let r = 0; r < reps; r++) {
        const children: FlatLeaf[] = [];
        flatten(step.children, children);
        // Children of a nested repeat keep their inner rep numbering - the innermost group
        // is what "rep i/n" means on a chart.
        for (const child of children) {
          out.push(child.repTotal > 0 ? child : { ...child, repIndex: r + 1, repTotal: reps });
        }
      }
    } else {
      out.push({ leaf: step, repIndex: 0, repTotal: 0 });
    }
  }
  return out;
}

// Compact labels for the chart's top-edge text; the full-name kindLabel stays in workoutTree
// for list/editor contexts.
const SHORT_KIND: Record<StepKind, string> = { warmup: "WU", block: "Work", rec: "Rec", cool: "CD" };

export interface PlanLayout {
  segments: PlanSegment[];
  /** Non-null when the plan's timeline can't be trusted end-to-end, i.e. some step has no
   * derivable duration. We then draw NO structure rather than a compressed copy: dropping the
   * untimed step slides every later band left, which would label the athlete's actual work
   * phase as "Recovery" - the opposite of the honest t=0 placement this overlay is for. */
  incompleteReason: string | null;
}

/** Flattens the step tree (repeats expanded) and lays leaves end-to-end in planned time.
 * Duration comes from workoutTree's leafDuration, so run distance steps get their inferred
 * time. A chain containing any step whose duration is not derivable (manual-end, a distance
 * step without the inference it needs) yields an incomplete layout - no bands at all - see
 * PlanLayout.incompleteReason. Unlike the workout editor's preview chart (which pads unknown
 * steps to 60 s), this overlay sits on the activity's real time axis and must not invent
 * widths or shift what comes after them. */
export function buildPlanLayout(steps: WorkoutStep[], sport: WorkoutSport, thresholdPaceSecPerKm: number | null): PlanLayout {
  const flat = flatten(steps);
  const skipped = flat.filter((f) => leafDuration(f.leaf, sport, thresholdPaceSecPerKm) <= 0);
  if (skipped.length > 0) {
    const hasDistance = skipped.some((f) => f.leaf.end_type === "distance");
    const hasManual = skipped.some((f) => f.leaf.end_type === "manual");
    const kinds = [hasDistance ? "distance-timed" : "", hasManual ? "manual-lap" : ""].filter(Boolean).join(" and ");
    let reason = `can't be placed on the time axis - the plan has ${kinds} step${skipped.length > 1 ? "s" : ""} with no fixed duration`;
    if (hasDistance && sport === "run" && thresholdPaceSecPerKm == null) {
      reason += "; set a threshold pace in Preferences and Cadence will estimate them";
    }
    return { segments: [], incompleteReason: reason };
  }

  const segs: PlanSegment[] = [];
  let t = 0;
  for (const { leaf, repIndex, repTotal } of flat) {
    const duration = leafDuration(leaf, sport, thresholdPaceSecPerKm);
    segs.push({
      key: `s${segs.length}`,
      kind: leaf.kind,
      leaf,
      label: repTotal > 1 ? `${SHORT_KIND[leaf.kind]} ${repIndex}/${repTotal}` : SHORT_KIND[leaf.kind],
      t0: t,
      t1: t + duration,
    });
    t += duration;
  }
  return { segments: segs, incompleteReason: null };
}

export function findPlanSegment(segs: readonly PlanSegment[], t: number): PlanSegment | null {
  for (const s of segs) {
    if (t >= s.t0 && t < s.t1) return s;
  }
  return null;
}

/** The segment's planned target for one metric, converted to chart units. Returns null when
 * the step has no target for this metric (e.g. a pace-targeted run block viewed on the power
 * chart, or any step while the athlete has no power reference to scale % targets by).
 * start/end follow the workout authoring convention: target_low is the step's START intensity,
 * target_high its END - they're a ramp, not a min/max bound (see WorkoutChart's bars comment). */
export function segmentTarget(seg: PlanSegment, metric: OverlayMetric, refs: PlanReference): { start: number; end: number } | null {
  const { leaf } = seg;
  const lo = leaf.target_low;
  if (lo == null) return null;
  const hi = leaf.target_high ?? lo;
  if (metric === "power" && leaf.target_type === "power") {
    if (leaf.power_unit === "watts") return { start: lo, end: hi };
    if (refs.powerWatts == null) return null;
    return { start: (lo / 100) * refs.powerWatts, end: (hi / 100) * refs.powerWatts };
  }
  if (metric === "heartrate" && leaf.target_type === "hr") {
    return { start: (lo / 100) * refs.maxHr, end: (hi / 100) * refs.maxHr };
  }
  if (metric === "cadence" && leaf.target_type === "cadence") {
    return { start: lo, end: hi };
  }
  return null;
}

function fmtTarget(leaf: LeafStep, refs: PlanReference): string {
  const lo = leaf.target_low ?? 0;
  const hi = leaf.target_high ?? lo;
  const range = (a: string, b: string) => (lo === hi ? a : `${a}→${b}`);
  switch (leaf.target_type) {
    case "power": {
      if (leaf.power_unit === "watts") return range(`${lo} W`, `${lo}→${hi} W`);
      if (refs.powerWatts == null) return range(`${lo}% FTP`, `${lo}→${hi}% FTP`);
      const w = (p: number) => Math.round((p / 100) * (refs.powerWatts as number));
      return range(`${lo}% FTP · ${w(lo)} W`, `${lo}→${hi}% FTP`);
    }
    case "hr": {
      const b = (p: number) => Math.round((p / 100) * refs.maxHr);
      return range(`${lo}% max HR · ${b(lo)} bpm`, `${lo}→${hi}% max HR`);
    }
    case "cadence":
      return range(`${lo} rpm`, `${lo}–${hi} rpm`);
    case "pace":
      return range(`${lo}% threshold pace`, `${lo}→${hi}% threshold pace`);
    default:
      return "open effort";
    }
}

/** One-line hover/legend wording: label + planned duration + target in real units. */
export function describeSegment(seg: PlanSegment, refs: PlanReference): string {
  return `${seg.label} · ${fmtDuration(seg.t1 - seg.t0)} · ${fmtTarget(seg.leaf, refs)}`;
}
