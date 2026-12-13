/** Chart x-mapping helpers for stretched time ranges. Since #671 PR 5 the only producer of such
 * ranges is the applied-patch shading on the main chart (and the comparison panel's highlight of
 * flagged stretches); the data-quality cards' live detection + proposal plumbing is gone, so the
 * per-field `FlaggedSegments` / `ProposedSegments` shapes went with it. */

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
