import type { Sport, StreamsResponse } from "../../../api/types";
import { sampleColumns } from "./sampleColumns";
import type { TimeWindow } from "./timeWindow";

/** The three streams the editor stacks, aligned by index: entry i of each belongs to the same
 * recorded instant, which is what lets one crosshair name all of them at once. `time` is the
 * shared x axis, so it stays beside the series rather than being zipped into them. */
export interface EditorSeries {
  times: number[];
  heartrate: (number | null)[];
  power: (number | null)[];
  cadence: (number | null)[];
  /** Seconds from the first sample to the last. 0 until the stream has arrived. */
  duration: number;
}

function column(data: StreamsResponse | undefined, field: string): (number | null)[] {
  return (data?.fields[field] ?? []).map((value) => (typeof value === "number" && Number.isFinite(value) ? value : null));
}

/** Turn the streamed columns into panels' worth of data.
 *
 * `?fields=time,heartrate,power,cadence` comes back as one array per field, all the same length
 * (one entry per record, nulls where a device recorded nothing), and the arrays are only
 * meaningful against each other index by index. If `time` is ever missing a number, the index
 * stands in as a one-per-second second count - a fallback, since the request always asks for time.
 */
export function buildSeries(data: StreamsResponse | undefined): EditorSeries {
  const rawTimes = data?.fields.time ?? [];
  const power = column(data, "power");
  const heartrate = column(data, "heartrate");
  const cadence = column(data, "cadence");
  const length = Math.max(rawTimes.length, power.length, heartrate.length, cadence.length);
  const times = Array.from({ length }, (_, i) => {
    const value = rawTimes[i];
    return typeof value === "number" && Number.isFinite(value) ? value : i;
  });
  return { times, heartrate, power, cadence, duration: length > 0 ? (times[length - 1] ?? 0) : 0 };
}

/** Above this a cadence number is steps or strides a minute rather than crank revolutions, for a
 * device whose unit we don't know: nobody turns 130 rpm, while a watch reports a run at about 160
 * steps a minute. Only a fallback - see cadenceStyle. */
const SPM_FLOOR = 120;

/** How the cadence series should be read, printed and drawn against heart rate.
 *
 * The unit and the ×2 guide factor come from the activity's sport first. Deciding them from the
 * numbers alone got this wrong on watches that record a run at 80-85 strides/min: below the
 * threshold, "not a crank rate" and treated as a bike, so every run on such a watch was labelled
 * rpm. A run's strides sit at 80 or at 160 depending only on who made the watch - the sport says
 * which, the numbers cannot.
 *
 * Where the sport says nothing (a hand-typed activity, row, or anything else without a stated
 * cadence convention), the median of the readings decides, as it used to. The guide factor is the
 * multiple that turns a cadence reading into the figure heart rate tracks: a bike's 80 rpm becomes
 * 160 strides a minute; a watch already reporting strides needs nothing done to it. */
export function cadenceStyle(sport: Sport | undefined, cadence: (number | null)[]): { unit: "rpm" | "spm"; factor: 1 | 2 } {
  if (sport === "bike") {
    return { unit: "rpm", factor: 2 };
  }
  if (sport === "run" || sport === "walk") {
    return { unit: "spm", factor: 1 };
  }
  const values = cadence.filter((value): value is number => typeof value === "number").sort((a, b) => a - b);
  // The median, not the maximum: one wild reading should not decide which unit the whole activity
  // is in.
  const factor: 1 | 2 = values.length > 0 && (values[Math.floor(values.length / 2)] ?? 0) > SPM_FLOOR ? 1 : 2;
  return { unit: factor === 2 ? "rpm" : "spm", factor };
}

/** Lowest and highest reading in a stream, gaps ignored; null when there are none, which is how a
 * panel knows to say "no readings" instead of drawing an empty axis from 0 to 0. */
export function valueRange(values: (number | null)[]): [number, number] | null {
  let low: number | null = null;
  let high: number | null = null;
  for (const value of values) {
    if (typeof value !== "number") continue;
    if (low === null || value < low) low = value;
    if (high === null || value > high) high = value;
  }
  // Both stay null exactly when nothing was readable, so the pair is checked together for the
  // type checker's benefit as much as for correctness.
  return low === null || high === null ? null : [low, high];
}

/** The value range a panel shows for one zoom window.
 *
 * The domain is the *window's*, taken from the same sampled points the polyline will draw, so a
 * short spike fills the panel at any zoom instead of flattening into the whole recording's scale.
 * Judging short spikes is what the editor is for; the whole-recording scale that used to fix the
 * axis was right for a glance at the activity page and made a 10 s zoom unreadable. Where the
 * window holds no readings, null, and the panel says so instead of drawing a 0-0 axis.
 *
 * The heart-rate panel's range also covers the cadence guide, scaled - the guide's own readings
 * are already in the panel's unit and must not be doubled. Power is read from zero, and the zero
 * floor is what the caller's padding stays above. */
export function windowDomain(
  key: "heartrate" | "power" | "cadence",
  series: EditorSeries,
  window: TimeWindow,
  guideFactor: number,
  columns: number,
): [number, number] | null {
  let low = Number.POSITIVE_INFINITY;
  let high = Number.NEGATIVE_INFINITY;
  const watch = (value: number | null) => {
    if (typeof value !== "number") {
      return;
    }
    if (value < low) low = value;
    if (value > high) high = value;
  };
  for (const point of sampleColumns(series.times, series[key], window, columns)) {
    watch(point[1]);
  }
  if (key === "heartrate") {
    for (const point of sampleColumns(series.times, series.cadence, window, columns)) {
      if (point[1] !== null) watch((point[1] as number) * guideFactor);
    }
  }
  if (!Number.isFinite(low) || !Number.isFinite(high)) {
    return null;
  }
  if (key === "power") {
    low = Math.min(0, low);
  }
  if (high <= low) {
    high = low + 1;
  }
  return [low, high];
}
