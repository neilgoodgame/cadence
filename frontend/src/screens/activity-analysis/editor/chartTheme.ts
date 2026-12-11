/** Colours the editor draws with. Fixed hex rather than the theme's accent variable, because they
 * identify a series, not the app: the accent changes with the theme (it is purple in one of the
 * three) and a line that changes colour mid-glance stops meaning anything. These are the same
 * three `StreamChart` already uses, so a trace looks the same in both places. */
export const HEART_RATE_COLOR = "#e0442e";
export const POWER_COLOR = "#2dd4bf";
export const CADENCE_COLOR = "#3d7fd6";

/** Region shading (issue #671 PR 3): amber is "the detector flagged this", violet is "I marked
 * this by hand", and a region must say which even two seconds after being drawn, when nobody
 * remembers how it appeared. A conflict with an applied patch is drawn in the theme's danger
 * red directly (no constant needed twice). */
export const REGION_DETECTED_COLOR = "#d99a2b";
export const REGION_MANUAL_COLOR = "#8b7fd6";

/** Readings, clocks and window ranges: the numbers in this feature are meant to be compared with
 * each other, which needs digits that line up. */
export const MONO = "var(--font-mono, ui-monospace, SFMono-Regular, Menlo, monospace)";
