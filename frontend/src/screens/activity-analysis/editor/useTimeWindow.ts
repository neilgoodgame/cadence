import { useCallback, useMemo } from "react";
import { useSearchParams } from "react-router-dom";
import {
  centerWindow,
  clampWindow,
  fullWindow,
  panWindow,
  parseWindowParams,
  windowParams,
  zoomWindow,
  type TimeWindow,
} from "./timeWindow";

export interface TimeWindowControls {
  /** The window the panels are drawn in. */
  window: TimeWindow;
  /** Move to a window someone else worked out - a dragged span, say. Clamped like everything
   * else, so a caller cannot push the view off the recording. */
  set: (next: TimeWindow) => void;
  /** Zoom about a point in seconds, or about the middle of the window if you do not name one.
   * Below 1 is closer in. */
  zoom: (factor: number, focusS?: number) => void;
  /** Slide the window along the recording, keeping its width. */
  pan: (deltaS: number) => void;
  /** Slide until the middle of the window is on `centreS`. */
  centreOn: (centreS: number) => void;
  /** Show the whole recording again. */
  reset: () => void;
}

/**
 * The editor's zoom window, kept in step with `?from=&to=`.
 *
 * The query string is the source of truth rather than a mirror of a `useState`, so a zoomed-in
 * view can be pasted into a bug report and a reload finds you where you left off. Zoom changes
 * *replace* the history entry on purpose: Back then leaves the editor in one press rather than
 * walking back through twenty wheel notches to reach the same exit.
 */
export function useTimeWindow(duration: number): TimeWindowControls {
  const [searchParams, setSearchParams] = useSearchParams();

  const view = useMemo<TimeWindow>(
    () => parseWindowParams(searchParams, duration) ?? fullWindow(duration),
    [searchParams, duration],
  );

  const set = useCallback(
    (next: TimeWindow) => {
      const clamped = clampWindow(next, duration);
      setSearchParams(windowParams(clamped, duration) ?? {}, { replace: true });
    },
    [duration, setSearchParams],
  );

  const zoom = useCallback(
    (factor: number, focusS?: number) => {
      set(zoomWindow(view, focusS ?? (view.from + view.to) / 2, factor, duration));
    },
    [set, duration, view],
  );

  const pan = useCallback(
    (deltaS: number) => {
      set(panWindow(view, deltaS, duration));
    },
    [set, duration, view],
  );

  const centreOn = useCallback(
    (centreS: number) => {
      set(centerWindow(view, centreS, duration));
    },
    [set, duration, view],
  );

  const reset = useCallback(() => {
    set(fullWindow(duration));
  }, [set, duration]);

  return { window: view, set, zoom, pan, centreOn, reset };
}
