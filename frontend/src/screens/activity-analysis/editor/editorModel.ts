import type { Activity, StreamsResponse } from "../../../api/types";

/** The streams the editor can repair. `repair-proposal` and `clean` only take heartrate and
 * power (see `ProposeStreamRepairParams` in api/activities.ts), so an editor route for any other
 * field has nothing it could ever write - it refuses to open instead of showing a dead editor.
 * Cadence is a panel and a reference, never a repair target of its own. */
export const EDITOR_FIELDS = ["heartrate", "power"] as const;

export type EditorField = (typeof EDITOR_FIELDS)[number];

export function parseEditorField(raw: string | undefined): EditorField | null {
  return EDITOR_FIELDS.find((field) => field === raw) ?? null;
}

/** Every series the editor loads, in the order its panels stack: the two repairable streams plus
 * cadence, whose 2 x line on the HR panel is what makes a cadence lock visible (issue #671).
 * Fetched at `resolution=high`, which is one sample per second. */
export const EDITOR_STREAM_FIELDS = ["time", "heartrate", "power", "cadence"] as const;

/** The panels, in stack order. `time` is the shared x axis, not a panel. */
export const EDITOR_PANEL_FIELDS = ["heartrate", "power", "cadence"] as const;

export type EditorPanelField = (typeof EDITOR_PANEL_FIELDS)[number];

/** Why the editor won't open an activity at all, or null when it will. */
export type EditorBlocker = "multisport" | null;

/** Detection and the HR-from-power model both skip a multisport session - one fit can't span
 * several sports (ActivityStreamFlagService.fitHrModelFor / hrModelSegments on the Java side),
 * and each leg is its own activity with its own streams - so the session page has nothing to
 * detect, nothing to preview and nothing to write. Its legs stay editable. */
export function editorBlocker(activity: Activity): EditorBlocker {
  return activity.sport === "multisport" ? "multisport" : null;
}

/** One stream's shape, as far as the editor cares before it draws anything: how much of the
 * recording the stream actually covers and what it spans, so an athlete can tell an empty stream
 * from a corrupt one. The chart reads the arrays themselves, not this. */
export interface StreamSummary {
  /** Readings that aren't null. Gaps in a recording are nulls, not missing entries. */
  points: number;
  /** Lowest and highest reading, or null when `points` is 0. */
  range: [number, number] | null;
}

export function summarizeStream(data: StreamsResponse | undefined, field: string): StreamSummary {
  const values = data?.fields[field] ?? [];
  let points = 0;
  let low: number | null = null;
  let high: number | null = null;
  for (const value of values) {
    if (value == null) continue;
    points += 1;
    if (low === null || value < low) low = value;
    if (high === null || value > high) high = value;
  }
  // Both stay null exactly when there was no reading to look at, so `points` is 0 either way -
  // the double check is for the type checker, which can't see that from one of them.
  return low === null || high === null ? { points: 0, range: null } : { points, range: [low, high] };
}
