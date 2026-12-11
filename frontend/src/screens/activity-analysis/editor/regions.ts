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
 * - edges are whole seconds. A repair rewrites 1 Hz samples and the wire format carries whole
 *   numbers only (ActivityStreamPatchService.parseSegments), so a fractional edge would show one
 *   time in the panel and write another; rounding happens here, once, and every later check
 *   (budget, conflict, merge) works on what an apply would actually send;
 * - spans are inclusive at both ends, like the server's segments: 100 to 200 is 101 seconds.
 *   That is the server's own budget arithmetic (`endT - startT + 1` per segment, validateSegments);
 *   counting spans instead would wave through sets that run a second over per region;
 * - regions are sorted and keep at least a full uncovered second between them. Two stretches with
 *   nothing between them are one repair run, and the proposal endpoint refuses an apply set whose
 *   segments share a second ("Segments must not overlap", inclusive);
 * - a resize yields a manual region: an edge a person moved is a hand decision, so re-detecting
 *   cannot silently pull a stretched region back to the detector's shape;
 * - `origin` is otherwise where the region came from, and it is *sticky*: a merge involving a
 *   hand-drawn region yields a manual region, and a fresh detection landing on a manual region
 *   is dropped rather than merged - re-detecting can neither erase an edit a person made around
 *   a detected stretch nor re-expand one they trimmed. */

export interface EditorRegion {
  id: string;
  /** Whole seconds from the first sample, both included: 100-200 is 101 seconds of repair. */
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
   * regions stay, and a seeded stretch that overlaps a manual one is dropped. */
  | { type: "replaceDetected"; segments: StreamFlagSegment[]; duration: number }
  | { type: "clear" };

export const emptyRegionState = (): RegionState => ({ regions: [], nextId: 1 });

/** The shortest drag that counts as marking a stretch rather than as a stray tap. Anything under
 * a second rounds to a region too thin to judge or repair anyway. */
const MIN_DRAG_S = 1;

/** Snap one edge to a whole second, after keeping it inside the recording. */
function edge(value: number, duration: number): number {
  return Math.round(Math.min(Math.max(0, value), duration));
}

function normalize(regions: EditorRegion[], duration: number): EditorRegion[] {
  const out: EditorRegion[] = [];
  for (const region of [...regions].sort((a, b) => a.startT - b.startT || a.endT - b.endT)) {
    const startT = edge(region.startT, duration);
    const endT = edge(region.endT, duration);
    if (endT <= startT) {
      // Nothing left once the edges are whole seconds: either the drag never cleared the add
      // guard or an edge was squashed onto its partner (a shrink-to-delete), and a region under
      // two whole seconds is a sub-pixel smudge no one can aim at or judge. Dropping it keeps
      // merge and clamp working on sane widths.
      continue;
    }
    const previous = out[out.length - 1];
    // Touching merges: `+ 1` because seconds are inclusive, so a region starting the second after
    // the previous one ends leaves no second uncovered, and the server would refuse the pair (an
    // edge dragged through a neighbour is a merge the person meant).
    if (previous && startT <= previous.endT + 1) {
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
      if (endT - startT < MIN_DRAG_S) {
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
      // An edge moved by hand is a hand decision even when it started detected: kept "detected",
      // the next Detect would replace the whole stretch and the person's edit would vanish under
      // a button press that only said "check again".
      const resized = {
        ...target,
        origin: "manual" as const,
        ...(action.edge === "start" ? { startT: action.time } : { endT: action.time }),
      };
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
      // Manual wins over overlap: a fresh run that lands on a stretch the person shaped by hand
      // is dropped rather than merged back into it. Resizing a detected region makes it manual
      // precisely so a re-detect cannot undo the edit, and a merge would undo it anyway - the
      // trim of 25-913 down to 25-900, because 900-913 is real data, sticks here. A stretch
      // that merely abuts a manual region still reaches normalize, where it merges into one
      // repair run: that is the touching-segment rule, not an erasure.
      const fresh = action.segments.filter(
        (segment) => !manual.some((m) => segment.start_t <= m.endT && segment.end_t >= m.startT),
      );
      const detected = fresh.map((segment, index) => ({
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
 * Counted the way the server counts it - both ends of a region included, which is what a repair
 * actually rewrites - and regions keep a full uncovered second between them, so a plain sum
 * neither double-counts a second nor under-counts a span. */
export const REPAIR_TOTAL_LIMIT_S = 3600;

export function totalSeconds(regions: EditorRegion[]): number {
  return regions.reduce((sum, region) => sum + (region.endT - region.startT + 1), 0);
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
