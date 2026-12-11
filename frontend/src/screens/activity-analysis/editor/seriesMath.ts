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

/** Under this a cadence number is a per-leg count - strides or crank revolutions - and heart
 * rate tracks the doubled figure: nobody turns 130 rpm, and a Garmin watch records a run at
 * about 80-85 strides per leg per minute, which the backend's CadenceLockDetector also doubles.
 * Above it the device already reports steps a minute. */
const SPM_FLOOR = 120;

/** Whether this device's readings are per leg (< the floor, so double them to compare against
 * heart rate) or already steps a minute. The median, not the maximum: one wild reading should
 * not decide which unit the whole activity is in. */
function stepFactor(cadence: (number | null)[]): 1 | 2 {
  const values = cadence.filter((value): value is number => typeof value === "number").sort((a, b) => a - b);
  if (values.length === 0) {
    return 2;
  }
  return (values[Math.floor(values.length / 2)] ?? 0) > SPM_FLOOR ? 1 : 2;
}

/** How the cadence series should be read, printed and drawn against heart rate. Two separate
 * questions with two separate evidence sources:
 *
 * The *unit* comes from the sport: a bike's crank, a run's strides. There is no number that
 * distinguishes a bike cadence from a run cadence by size alone - 84 could be either.
 *
 * The *factor* - whether the printed number and the HR-panel guide line double the readings -
 * comes from the readings, because that is a fact about the device: a watch recording a run at
 * 80-85 records strides per leg (168 actual steps), and one recording 160+ already prints
 * steps. Sport alone gets either watch wrong for every run of that kind, which is what the
 * first cut of this function did. Where the sport says nothing about the unit, the median
 * decides both, as before. */
export function cadenceStyle(sport: Sport | undefined, cadence: (number | null)[]): { unit: "rpm" | "spm"; factor: 1 | 2 } {
  if (sport === "bike") {
    return { unit: "rpm", factor: 2 };
  }
  if (sport === "run" || sport === "walk") {
    return { unit: "spm", factor: stepFactor(cadence) };
  }
  const factor = stepFactor(cadence);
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
 * The heart-rate panel's range also covers the cadence guide, scaled, so the guide stays inside
 * the panel it is drawn on. Power is read from zero, and the zero floor is what the caller's
 * padding stays above.
 *
 * Two multipliers, because the two uses ask different questions: `ownScale` is the cadence
 * panel's unit conversion (double per-leg strides into steps; rpm panels draw raw crank rates,
 * or the axis lies about its own label), while `guideScale` is the guide line's multiplier, a
 * 2 x device on the HR panel even for bikes. The readout and the cadence panel use the first,
 * the guide line the second; they only coincide for a run whose watch counts per leg. */
export function windowDomain(
  key: "heartrate" | "power" | "cadence",
  series: EditorSeries,
  window: TimeWindow,
  ownScale: number,
  guideScale: number,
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
  const own = key === "cadence" ? ownScale : 1;
  for (const point of sampleColumns(series.times, series[key], window, columns)) {
    watch(point[1] === null ? null : (point[1] as number) * own);
  }
  if (key === "heartrate") {
    for (const point of sampleColumns(series.times, series.cadence, window, columns)) {
      if (point[1] !== null) watch((point[1] as number) * guideScale);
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
