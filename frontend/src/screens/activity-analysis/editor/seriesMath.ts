import type { StreamsResponse } from "../../../api/types";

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

/** Above this a cadence number is steps or strides a minute rather than crank revolutions: nobody
 * turns 130 rpm, while a watch reports a run at about 160 steps a minute. */
const SPM_FLOOR = 120;

/** The multiple that turns a cadence reading into the figure heart rate tracks, for the guide line
 * drawn on the HR panel. A bike's 80 rpm becomes 160 strides a minute; a watch already reporting
 * 160 steps a minute needs nothing done to it. Without this, the guide sits at half the height of
 * the trace it is meant to be compared with on half of all activities. */
export function cadenceGuideFactor(cadence: (number | null)[]): 1 | 2 {
  const values = cadence.filter((value): value is number => typeof value === "number").sort((a, b) => a - b);
  if (values.length === 0) {
    return 2;
  }
  // The median, not the maximum: one wild reading should not decide which unit the whole activity
  // is in.
  const middle = values[Math.floor(values.length / 2)] ?? 0;
  return middle > SPM_FLOOR ? 1 : 2;
}

/** What unit an athlete would recognise their own cadence in: crank revolutions a minute on a bike,
 * steps a minute from a watch. Used for every cadence number the editor prints - the panel's axis
 * label and the crosshair's readout both - so a number and its unit cannot come apart. The guide
 * line on the HR panel is the only place a cadence figure is ever doubled, and it says so. */
export function cadenceUnit(cadence: (number | null)[]): "rpm" | "spm" {
  return cadenceGuideFactor(cadence) === 2 ? "rpm" : "spm";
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

/** What a panel has to show, which is not only its own series: the heart-rate panel also carries
 * the cadence guide line, and power is read from zero so a flat line at 0 does not look like a
 * clipped axis.
 *
 * Only the cadence figures get multiplied. A panel's own readings are already in the panel's unit,
 * so taking the maximum of heart rate and cadence together and doubling that runs the axis to 340
 * over a 130-170 trace and pushes most of the trace below its own panel.
 *
 * `valueRange` twice rather than Math.max over a filtered copy, because Safari runs out of stack
 * past roughly 65,000 spread arguments and a long recording has more samples than that. */
export function panelRange(
  key: "heartrate" | "power" | "cadence",
  series: EditorSeries,
  guideFactor: number,
): [number, number] | null {
  const own = valueRange(series[key]);
  if (own === null) {
    return null;
  }
  let [low, high] = own;
  const guide = key === "heartrate" ? valueRange(series.cadence) : null;
  if (guide !== null) {
    high = Math.max(high, guide[1] * guideFactor);
    low = Math.min(low, guide[0] * guideFactor);
  }
  if (key === "power") {
    low = Math.min(0, low);
  }
  if (high <= low) {
    high = low + 1;
  }
  return [low, high];
}
