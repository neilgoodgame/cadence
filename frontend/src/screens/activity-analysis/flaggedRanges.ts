/** Flagged stretches ([startT, endT] seconds, inclusive) per stream the data-quality cards check. */
export type FlaggedSegments = Partial<Record<"heartrate" | "power", [number, number][]>>;

/** Maps a [startT, endT] segment onto the chart's x values (seconds or distance), interpolating
 * between downsampled samples. times must be ascending and the same length as xs. */
export function segmentToX(segment: [number, number], times: number[], xs: number[]): [number, number] {
  const at = (t: number) => {
    const i = times.findIndex((v) => v >= t);
    if (i === -1) return xs[xs.length - 1];
    if (i === 0) return xs[0];
    return xs[i - 1] + ((t - times[i - 1]) / (times[i] - times[i - 1])) * (xs[i] - xs[i - 1]);
  };
  // endT is inclusive, so the stretch runs to the end of that second.
  return [at(segment[0]), at(segment[1] + 1)];
}
