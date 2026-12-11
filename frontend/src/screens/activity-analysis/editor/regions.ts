import type { StreamFlagDetector, StreamFlagSegment, StreamPatchSummary, StreamComparisonField } from "../../../api/types";

/** Issue #671 PR 3. The regions the editor repairs: what a detection seeded, what was drawn by
 * hand, and their relation to what has already been patched.
 *
 * Kept free of React and of the DOM, like the zoom maths, for two reasons: the merge and clamp
 * rules are where the data-correctness lives (a repair that writes the wrong seconds is worse
 * than a chart that looks wrong), and a reducer over plain arrays can be tested against those
 * rules directly instead of through six pointer events.
 *
 * Invariants after every action:
 * - regions are sorted by startT and never overlap - a dragged or seeded region that lands on a
 *   neighbour merges into it rather than stacking;
 * - nothing lies outside the recording (edges are clamped, degenerate leftovers dropped: a
 *   region under a second is a stray tap, not a stretch);
 * - `origin` is where the region came from, and it is *sticky*: a merge involving a hand-drawn
 *   region yields a manual region, so re-detecting cannot wipe out an edit a person made around
 *   a detected stretch. */

export interface EditorRegion {
  id: string;
  /** Seconds from the first sample, inclusive. */
  startT: number;
  endT: number;
  /** Which checks flagged this stretch; empty for a hand-drawn one, union after a merge. */
  kinds: StreamFlagDetector[];
  origin: "detected" | "manual";
}

export interface RegionState {
  /** Sorted and non-overlapping (invariants above). */
  regions: EditorRegion[];
  /** Source of fresh ids, so the reducer stays pure (no module counter shared between tests). */
  nextId: number;
}

export type RegionAction =
  /** Draws a region from a drag or a paste; defaults to a hand-drawn one. */
  | { type: "add"; startT: number; endT: number; duration: number; kinds?: StreamFlagDetector[]; origin?: "detected" | "manual" }
  /** Drags one edge; the other edge stays put. An id that is gone is a no-op. */
  | { type: "resize"; id: string; edge: "start" | "end"; time: number; duration: number }
  | { type: "remove"; id: string }
  /** Seeds or re-seeds after Detect: every detected region is replaced by this set, manual
   * regions stay, and a seeded region that lands on a manual one merges into it. */
  | { type: "replaceDetected"; segments: StreamFlagSegment[]; duration: number }
  | { type: "clear" };

export const emptyRegionState = (): RegionState => ({ regions: [], nextId: 1 });

/** A stretch under a second cannot be judged or repaired; it is a stray tap or a handle dragged
 * over its partner. Dropping it keeps every other rule (merge, clamp) working on sane widths. */
const MIN_REGION_S = 1;

function normalize(regions: EditorRegion[], duration: number): EditorRegion[] {
  const out: EditorRegion[] = [];
  for (const region of [...regions].sort((a, b) => a.startT - b.startT || a.endT - b.endT)) {
    const startT = Math.min(Math.max(0, region.startT), duration);
    const endT = Math.min(Math.max(0, region.endT), duration);
    if (endT - startT < MIN_REGION_S) {
      continue;
    }
    const previous = out[out.length - 1];
    // Strict overlap only: two regions that merely touch end-to-start stay two regions, so
    // "add 931-949" next to a detected 25-913 stays the separately-deletable region the
    // manual end-to-end check wants, as in the wireframe.
    if (previous && startT < previous.endT) {
      previous.endT = Math.max(previous.endT, endT);
      previous.kinds = [...new Set([...previous.kinds, ...region.kinds])];
      if (region.origin === "manual") {
        previous.origin = "manual";
      }
    } else {
      out.push({ ...region, startT, endT, kinds: [...region.kinds] });
    }
  }
  return out;
}

function stateOf(regions: EditorRegion[], nextId: number): RegionState {
  return { regions, nextId };
}

export function regionsReducer(state: RegionState, action: RegionAction): RegionState {
  switch (action.type) {
    case "add": {
      const startT = Math.min(action.startT, action.endT);
      const endT = Math.max(action.startT, action.endT);
      if (endT - startT < MIN_REGION_S) {
        return state;
      }
      const id = `r${state.nextId}`;
      const region: EditorRegion = {
        id,
        startT,
        endT,
        kinds: action.kinds ?? [],
        origin: action.origin ?? "manual",
      };
      return stateOf(normalize([...state.regions, region], action.duration), state.nextId + 1);
    }
    case "resize": {
      const target = state.regions.find((r) => r.id === action.id);
      if (!target) {
        return state;
      }
      const others = state.regions.filter((r) => r.id !== action.id);
      const resized =
        action.edge === "start"
          ? { ...target, startT: action.time }
          : { ...target, endT: action.time };
      return stateOf(normalize([...others, resized], action.duration), state.nextId);
    }
    case "remove": {
      const kept = state.regions.filter((r) => r.id !== action.id);
      return kept.length === state.regions.length ? state : stateOf(kept, state.nextId);
    }
    case "clear":
      return stateOf([], state.nextId);
    case "replaceDetected": {
      const manual = state.regions.filter((r) => r.origin === "manual");
      const detected = action.segments.map((segment, index) => ({
        id: `d${index}-${segment.start_t}-${segment.end_t}`,
        startT: segment.start_t,
        endT: segment.end_t,
        kinds: segment.kinds ?? [],
        origin: "detected" as const,
      }));
      const next = normalize([...manual, ...detected], action.duration);
      // Re-detecting what was already detected must not churn the state: same stretches, same
      // origins, same kinds means the same situation, and returning the old reference lets React
      // skip the repaint of three panels for a refetch that found nothing new.
      const same =
        next.length === state.regions.length &&
        state.regions.every((old, i) => {
          const candidate = next[i];
          return (
            old.startT === candidate.startT &&
            old.endT === candidate.endT &&
            old.origin === candidate.origin &&
            old.kinds.length === candidate.kinds.length &&
            old.kinds.every((kind, j) => kind === candidate.kinds[j])
          );
        });
      return same ? state : stateOf(next, state.nextId);
    }
  }
}

/** The whole point of the 3,600 s limit: the total repair surface of one apply, in seconds.
 * Regions are disjoint after normalize, so a plain sum is the right measure. */
export const REPAIR_TOTAL_LIMIT_S = 3600;

export function totalSeconds(regions: EditorRegion[]): number {
  return regions.reduce((sum, region) => sum + (region.endT - region.startT), 0);
}

/** Which seconds an earlier patch has already written for this field: they are the ones a new
 * repair may not overwrite, which is the server's rule too (it answers 409) - the editor's job is
 * to say it before the write, not after. Undone patches do not count; a patch's segments are
 * inclusive second ranges, same convention as the editor's regions. */
/** Takes the plain list, not the DataList wrapper - the caller unwraps the query, same as
 * StreamFlagsCard's own map does. */
export function activePatchSegments(patches: StreamPatchSummary[] | undefined, field: StreamComparisonField): [number, number][] {
  return (patches ?? [])
    .filter((patch) => patch.undone_at === null && patch.field === field)
    .flatMap((patch) => patch.segments);
}

/** Region id -> the applied segments it overlaps, for the panel's warning and the chart's red
 * fill. Endpoint-touching counts as an overlap: a repair that begins on the last second a patch
 * wrote writes the same second twice. */
export function patchConflicts(regions: EditorRegion[], patchSegments: [number, number][]): Record<string, [number, number][]> {
  const conflicts: Record<string, [number, number][]> = {};
  for (const region of regions) {
    const hits = patchSegments.filter(([from, to]) => region.startT <= to && region.endT >= from);
    if (hits.length > 0) {
      conflicts[region.id] = hits;
    }
  }
  return conflicts;
}
