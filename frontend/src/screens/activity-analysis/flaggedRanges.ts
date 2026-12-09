import type { RepairProposalSegment } from "../../api/types";

/** Flagged stretches ([startT, endT] seconds, inclusive) per stream the data-quality cards check. */
export type FlaggedSegments = Partial<Record<"heartrate" | "power", [number, number][]>>;

/** The chart x (seconds or distance) at second t, interpolating between downsampled samples.
 * times must be ascending and the same length as xs. */
export function timeToX(t: number, times: number[], xs: number[]): number {
  const i = times.findIndex((v) => v >= t);
  if (i === -1) return xs[xs.length - 1];
  if (i === 0) return xs[0];
  return xs[i - 1] + ((t - times[i - 1]) / (times[i] - times[i - 1])) * (xs[i] - xs[i - 1]);
}

/** Maps a [startT, endT] segment onto the chart's x values. */
export function segmentToX(segment: [number, number], times: number[], xs: number[]): [number, number] {
  // endT is inclusive, so the stretch runs to the end of that second.
  return [timeToX(segment[0], times, xs), timeToX(segment[1] + 1, times, xs)];
}

/** The proposed replacement for each flagged stretch of a stream, drawn dashed over the original. */
export type ProposedSegments = Partial<Record<"heartrate" | "power", RepairProposalSegment[]>>;
