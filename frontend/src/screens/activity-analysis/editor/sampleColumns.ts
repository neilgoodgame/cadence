import type { TimeWindow } from "./timeWindow";

/** One point of a panel's polyline, in seconds and stream units. A null value is a gap: the
 * caller starts a new line after it instead of bridging a dropout, which is the difference
 * between a truthful flat line and a line that invents a climb through missing data. */
export type LinePoint = [number, number | null];

/** First index with `times[i] >= value`, over an ascending array. */
function lowerBound(times: number[], value: number, from: number, to: number): number {
  let low = from;
  let high = to;
  while (low < high) {
    const middle = (low + high) >>> 1;
    if ((times[middle] ?? 0) < value) {
      low = middle + 1;
    } else {
      high = middle;
    }
  }
  return low;
}

/**
 * Draw one stream as at most a few points per pixel column, keeping each column's lowest and
 * highest reading instead of every reading.
 *
 * A 6 h ride is about 21,600 samples per series, and the panels are ~900 columns wide: without
 * this, ~24 samples compete for each pixel column and every drag repaints 65,000 points. Keeping
 * the extremes per column still shows every spike and every flat stretch, which is all the editor
 * is for - a lost midpoint changes nothing you can see, a lost peak hides the artefact.
 *
 * A window narrow enough that the samples are already sparser than the columns is passed through
 * untouched, so zoomed in you read the real series, point for point, and the crosshair can name
 * the exact second under the cursor.
 */
export function sampleColumns(
  times: number[],
  values: (number | null)[],
  window: TimeWindow,
  columns: number,
): LinePoint[] {
  const count = times.length;
  if (count === 0 || columns <= 0 || window.to <= window.from) {
    return [];
  }

  const firstInside = lowerBound(times, window.from, 0, count);
  let lastInside = lowerBound(times, window.to, firstInside, count);
  if (lastInside < count) {
    lastInside += 1;
  }
  // One sample either side of the window, so the line reaches the panel's edges rather than
  // starting a visible span in from them.
  const start = Math.max(0, firstInside - 1);
  const end = Math.min(count, lastInside + 1);
  const visible = end - start;

  const points: LinePoint[] = [];
  const push = (index: number) => {
    const time = times[index];
    const value = values[index] ?? null;
    const previous = points[points.length - 1];
    if (time === undefined) {
      return;
    }
    // One marker is enough to break a line, so a gap of any length costs one point and the next
    // reading still starts a new line. Only a repeat of an existing gap is dropped.
    if (previous !== undefined && value === null && previous[1] === null) {
      return;
    }
    if (previous !== undefined && previous[0] === time && previous[1] === value) {
      return;
    }
    points.push([time, value]);
  };

  if (visible <= columns * 2) {
    for (let i = start; i < end; i += 1) {
      push(i);
    }
    return points;
  }

  // Up to four points per column: its first reading, then its lowest and highest in the order
  // they happened, then its last. The two continuity samples either side of the window are
  // clamped into the first and last column so they cannot fall outside the axis.
  const columnWidth = (window.to - window.from) / columns;
  const columnOf = (time: number) =>
    Math.max(0, Math.min(columns - 1, Math.floor((time - window.from) / columnWidth)));

  let index = start;
  while (index < end) {
    const time = times[index] ?? 0;
    const column = columnOf(time);
    let columnEnd = index;
    while (columnEnd < end && columnOf(times[columnEnd] ?? 0) === column) {
      columnEnd += 1;
    }

    let runStart = index;
    while (runStart < columnEnd) {
      if (values[runStart] == null) {
        push(runStart);
        runStart += 1;
        continue;
      }
      let runEnd = runStart;
      let minIndex = runStart;
      let maxIndex = runStart;
      while (runEnd < columnEnd && values[runEnd] != null) {
        const value = values[runEnd] as number;
        if (value < (values[minIndex] as number)) minIndex = runEnd;
        if (value > (values[maxIndex] as number)) maxIndex = runEnd;
        runEnd += 1;
      }
      const keep = [runStart, minIndex, maxIndex, runEnd - 1].filter(
        (candidate, position, list) => list.indexOf(candidate) === position,
      );
      for (const kept of keep) {
        push(kept);
      }
      runStart = runEnd;
    }
    index = columnEnd;
  }

  return points;
}

/** The same reduction for the overview strip, which shows the whole recording at once and only
 * needs the shape, not the exact values. */
export function sampleOverview(times: number[], values: (number | null)[], columns: number): LinePoint[] {
  if (times.length === 0) {
    return [];
  }
  return sampleColumns(times, values, { from: times[0] ?? 0, to: times[times.length - 1] ?? 0 }, columns);
}

/** The sample nearest `time` inside the window, or -1 when the window holds none. The crosshair
 * readout names the exact second under the cursor, so it looks in the real series rather than in
 * the drawn (possibly sampled) points. */
export function nearestIndex(times: number[], window: TimeWindow, time: number): number {
  const count = times.length;
  if (count === 0 || time < window.from || time > window.to) {
    return -1;
  }
  const at = lowerBound(times, time, 0, count);
  const before = at > 0 ? at - 1 : -1;
  if (before === -1) {
    return at < count ? at : -1;
  }
  if (at >= count) {
    return before;
  }
  return Math.abs((times[before] ?? 0) - time) <= Math.abs((times[at] ?? 0) - time) ? before : at;
}
