/** The editor's zoom window, in seconds from the start of the recording. Everything that moves
 * it - wheel, pinch, drag-select, the + and - buttons, the overview strip and the `?from=&to=`
 * query - funnels through these functions, so a window can never end up off the end of the
 * activity, inverted, or narrower than MIN_WINDOW_S. Kept free of React and of the DOM so the
 * arithmetic is unit-testable without one. */

export interface TimeWindow {
  from: number;
  to: number;
}

/** Under about ten seconds the panels hold a handful of samples, so zooming stops here. */
export const MIN_WINDOW_S = 10;

export function fullWindow(duration: number): TimeWindow {
  return { from: 0, to: duration };
}

export function windowWidth(window: TimeWindow): number {
  return window.to - window.from;
}

/** True when the window is the whole recording, which is when the URL should carry no window at
 * all and "Reset zoom" has nothing to reset. */
export function isFullWindow(window: TimeWindow, duration: number): boolean {
  return Math.abs(window.from) < 0.5 && Math.abs(window.to - duration) < 0.5;
}

/** Slide and squeeze a window back inside the recording. One pushed past an edge slides along it
 * and keeps its width, so panning past the end does not also zoom you out. */
export function clampWindow(window: TimeWindow, duration: number): TimeWindow {
  if (duration <= 0) {
    return { from: 0, to: 0 };
  }
  const narrowest = Math.min(MIN_WINDOW_S, duration);
  const width = Math.min(Math.max(windowWidth(window), narrowest), duration);
  const last = duration - width;
  let from = window.from;
  if (from > last) {
    from = last;
  }
  if (from < 0) {
    from = 0;
  }
  return { from, to: from + width };
}

/**
 * Zoom by `factor` (0.5 is twice as close in, 2 is out) holding `focusS` at the same fraction of
 * the window, which is what makes wheel and pinch feel pinned to the point under the finger.
 * `focusS` outside the window (a wheel over the overview strip) still zooms, just uncentred.
 */
export function zoomWindow(window: TimeWindow, focusS: number, factor: number, duration: number): TimeWindow {
  const width = windowWidth(window);
  const narrowest = Math.min(MIN_WINDOW_S, duration);
  const nextWidth = Math.min(Math.max(width * factor, narrowest), duration);
  const focusRatio = width > 0 ? Math.min(Math.max((focusS - window.from) / width, 0), 1) : 0;
  const from = focusS - nextWidth * focusRatio;
  return clampWindow({ from, to: from + nextWidth }, duration);
}

/** Move the window along the axis by `deltaS`, keeping its width. */
export function panWindow(window: TimeWindow, deltaS: number, duration: number): TimeWindow {
  const width = windowWidth(window);
  return clampWindow({ from: window.from + deltaS, to: window.from + deltaS + width }, duration);
}

/** Put the window's middle on `centreS` - what dragging the overview strip's window does. */
export function centerWindow(window: TimeWindow, centreS: number, duration: number): TimeWindow {
  const width = windowWidth(window);
  return clampWindow({ from: centreS - width / 2, to: centreS + width / 2 }, duration);
}

/** The scale a drag is measured against: how many seconds of the activity one pixel is worth. */
export function secondsPerUnit(window: TimeWindow, widthInUnits: number): number {
  return widthInUnits > 0 ? windowWidth(window) / widthInUnits : 0;
}

/** "14:20" - minutes and seconds, with the minutes running past 60 rather than rolling into
 * hours. Deliberately not `formatDuration`, which switches to H:MM:SS at an hour and so cannot
 * be read straight off a 69-minute axis ("69:24", as in the editor's wireframes). */
export function formatClock(seconds: number): string {
  const whole = Math.max(0, Math.round(seconds));
  const minutes = Math.floor(whole / 60);
  const rest = whole % 60;
  return `${minutes}:${String(rest).padStart(2, "0")}`;
}

/** "14:20-16:30", for the toolbar's window readout. */
export function formatWindow(window: TimeWindow): string {
  return `${formatClock(window.from)}-${formatClock(window.to)}`;
}

/**
 * Read `?from=&to=` into a window. Anything nowhere near a usable window - missing, not a number,
 * backwards, or a span that lies outside the recording altogether - yields null and the page shows
 * the whole recording, so a stale or hand-typed link cannot park the editor in a view it cannot
 * draw. A span that is merely *nearly* usable is clamped instead: the URL keeps a window to tenths
 * of a second, so a 10 s zoom can come back as 9.9 s or with its end a tenth past the last sample,
 * and rejecting that would snap the view back to the whole recording for no reason.
 */
export function parseWindowParams(params: URLSearchParams, duration: number): TimeWindow | null {
  const rawFrom = params.get("from");
  const rawTo = params.get("to");
  if (rawFrom === null || rawTo === null) {
    return null;
  }
  const from = Number(rawFrom);
  const to = Number(rawTo);
  if (!Number.isFinite(from) || !Number.isFinite(to) || to <= from) {
    return null;
  }
  if (to <= 0 || from >= duration) {
    return null;
  }
  return clampWindow({ from, to }, duration);
}

/** How far one wheel event zooms, as a factor: below 1 is closer in. Null means the event is not a
 * zoom at all - a sideways swipe has no `deltaY`, and one pixel of scroll is slop.
 *
 * Scaled by the size of the event because the two devices that get here are not alike: a wheel
 * sends one chunky ~100 px notch (three lines in Firefox) every few hundred milliseconds, while a
 * trackpad sends a stream of two-finger scrolls at a few pixels each, many times a second. One
 * fixed factor per event therefore jumps to the minimum zoom on a trackpad and crawls on a wheel.
 * A notch is worth about a half to a half-and-a-half of zoom in either direction; a nudge is worth
 * a nudge. Capped at one notch so a flung scroll does not skip the whole range in one event.
 */
export function wheelZoomFactor(deltaY: number, deltaMode: number): number | null {
  // deltaMode: 0 pixels, 1 lines (~16 px each), 2 pages.
  const pixels = deltaMode === 1 ? deltaY * 16 : deltaMode === 2 ? deltaY * 100 : deltaY;
  if (!Number.isFinite(pixels) || Math.abs(pixels) < 1) {
    return null;
  }
  const notches = Math.min(Math.abs(pixels) / 100, 1);
  return Math.exp(Math.sign(pixels) * 0.45 * notches);
}

/** The query for a window, or null when that window is the whole recording. A tenth of a second
 * is finer than the editor can show, so the address stays short. */
export function windowParams(window: TimeWindow, duration: number): Record<string, string> | null {
  if (isFullWindow(window, duration)) {
    return null;
  }
  const tenth = (value: number) => String(Math.round(value * 10) / 10);
  return { from: tenth(window.from), to: tenth(window.to) };
}
