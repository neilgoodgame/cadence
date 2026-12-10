import type { Activity } from "../../../api/types";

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
 * cadence, whose guide line on the heart-rate panel is what makes a cadence lock visible
 * (issue #671). Fetched at `resolution=high`, which is every stored sample rather than the main
 * chart's one-every-5-seconds view. */
export const EDITOR_STREAM_FIELDS = ["time", "heartrate", "power", "cadence"] as const;

/** The panels, in stack order. `time` is the shared x axis, not a panel. */
export const EDITOR_PANEL_FIELDS = ["heartrate", "power", "cadence"] as const;

export type EditorPanelField = (typeof EDITOR_PANEL_FIELDS)[number];

/** Why the editor won't open an activity at all, or null when it will. */
export type EditorBlocker = "multisport" | null;

/** Detection and the HR-from-power model both skip a multisport session - one fit can't span
 * several sports (ActivityStreamFlagService.fitHrModelFor and hrModelSegments on the Java side),
 * and each leg is its own activity with its own streams - so the session page has nothing to
 * detect, nothing to preview and nothing to write. Its legs stay editable. */
export function editorBlocker(activity: Activity): EditorBlocker {
  return activity.sport === "multisport" ? "multisport" : null;
}
