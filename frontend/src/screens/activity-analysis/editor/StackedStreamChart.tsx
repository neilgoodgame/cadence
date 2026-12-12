import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Card } from "../../../components/Card";
import { CADENCE_COLOR, HEART_RATE_COLOR, MONO, POWER_COLOR, REGION_DETECTED_COLOR, REGION_MANUAL_COLOR } from "./chartTheme";
import { centerWindow, formatClock, panWindow, secondsPerUnit, wheelZoomFactor, zoomWindow, type TimeWindow } from "./timeWindow";
import { nearestIndex, sampleColumns, sampleOverview } from "./sampleColumns";
import type { Sport } from "../../../api/types";
import { cadenceStyle, valueRange, windowDomain } from "./seriesMath";
import type { EditorSeries } from "./seriesMath";
import type { EditorRegion } from "./regions";
import type { PreviewLine } from "./repairPreview";

/**
 * The editor's chart: heart rate, power and cadence stacked on one time axis, showing whatever
 * window is zoomed in, with the whole recording in a strip underneath.
 *
 * Deliberately not `StreamChart`, which shows one series at a time. That is right for a glance at
 * the activity page and wrong for hunting where a trace went bad - a cadence lock only reads as
 * one when you can see the heart rate it moved with - and at that fixed scale an 18-second
 * artefact on a 69-minute activity is a few pixels wide.
 *
 * Gestures, all pointer events so mouse and touch share one code path:
 * - drag across the panels: with a mouse, draw a span to zoom to it; with a finger, pan. A phone
 *   has no modifier keys to hold, which is what the toolbar's Zoom | Add region switch is for.
 * - wheel or pinch: zoom around the cursor, or around the middle of the pinch.
 * - drag on the overview strip: move the window, wherever you touch.
 */

const WIDTH = 960;
const GUTTER = 46;
const RIGHT = 14;
const PLOT_WIDTH = WIDTH - GUTTER - RIGHT;

interface PanelSpec {
  key: "heartrate" | "power" | "cadence";
  label: string;
  top: number;
  height: number;
  color: string;
}

/** Heights as of the browser check on #675: at 1440x900 the whole stack plus the strip ran past
 * the viewport, so the strip - the one control that reaches anywhere in a 69-minute activity -
 * needed a scroll to see, and the wheel over the chart zoomed instead of scrolling. Shorter
 * panels plus the maxWidth cap below keep the strip on screen. */
const PANELS: PanelSpec[] = [
  { key: "heartrate", label: "HEART RATE", top: 6, height: 112, color: HEART_RATE_COLOR },
  { key: "power", label: "POWER", top: 130, height: 84, color: POWER_COLOR },
  { key: "cadence", label: "CADENCE", top: 226, height: 66, color: CADENCE_COLOR },
];

const STACK_TOP = PANELS[0].top;
const STACK_BOTTOM = 292;
const OVERVIEW_TOP = 344;
const OVERVIEW_HEIGHT = 34;
const HEIGHT = 400;

/** Caps the drawing's width so a short viewport still shows the overview strip: the viewBox's own
 * width:height ratio turns a height budget into a width budget (derived here rather than the
 * hardcoded 2.45 of the first cut, which quietly contradicted the geometry above). `100dvh -
 * 250px` is what is left for the readout row, the page header and breathing room; the 320 px
 * floor matters because a bare calc went *negative* under a 250 px window, and a negative max
 * width does not shrink the chart, it hides it. */
const CHART_MAX_WIDTH = `calc(max(320px, 100dvh - 250px) * ${(WIDTH / HEIGHT).toFixed(2)})`;

/** Where the strip's clock labels go: fifths of the whole recording. */
const STRIP_FRACTIONS = [0, 0.25, 0.5, 0.75, 1];

/** How far a pointer has to travel before a drag is a gesture rather than a stray touch. */
const DRAG_THRESHOLD = 6;

/** How close to a region's edge (viewBox units, either side) a press counts as grabbing that
 * edge. The pill drawn there is 5 wide; the band around it is deliberately wider than the art,
 * because the art is what people aim at by proxy and 16 units is still under half a second when
 * fully zoomed out on a 6 h recording. */
const HANDLE_HIT = 8;

/** The shortest span a drag-select may zoom to, so a short flick does not land you on four
 * samples of noise. */
const SELECT_MIN_S = 10;

type Gesture =
  /** Mouse drag across the panels: a span to zoom to. */
  | { kind: "select"; anchorT: number; anchorX: number }
  /** Drag in Add-region mode: the span a region will take, for mouse and finger alike. */
  | { kind: "region"; anchorT: number; anchorX: number }
  /** A drag that slides the window, measured against the window it started on: a finger on the
   * panels. */
  | { kind: "pan"; anchorX: number; startWindow: TimeWindow }
  /** A drag that began on a region's edge. The new edge position rides in the gesture as a
   * preview and is committed once, on release - and only if the pointer actually travelled. */
  | { kind: "resize"; id: string; edge: "start" | "end"; anchorX: number }
  /** A drag that began on the overview strip, where the window's middle follows the pointer. The
   * strip is drawn to the whole recording, so it keeps that scale wherever the pointer goes next. */
  | { kind: "scrub"; startWindow: TimeWindow }
  /** Two fingers: zoom around the middle of the pinch. */
  | { kind: "pinch"; startDistance: number; startWindow: TimeWindow };

/** Where a pointer is, in viewBox units. The SVG is scaled to its container, so a client position
 * means nothing to the chart until it is converted. */
function positionOf(box: DOMRect, clientX: number, clientY: number): { x: number; y: number } {
  return {
    x: ((clientX - box.left) / (box.width || 1)) * WIDTH,
    y: ((clientY - box.top) / (box.height || 1)) * HEIGHT,
  };
}

/** A polyline over points that may contain nulls, which break the line. Gaps stay gaps: a bridged
 * dropout reads as a climb, and a climb is something a person might then try to repair. */
function linePath(points: [number, number | null][], xOf: (t: number) => number, yOf: (v: number) => number): string {
  let path = "";
  let penDown = false;
  for (const [time, value] of points) {
    if (value === null) {
      penDown = false;
      continue;
    }
    path += `${penDown ? "L" : "M"}${xOf(time).toFixed(1)},${yOf(value).toFixed(1)}`;
    penDown = true;
  }
  return path;
}

/** One panel's geometry: the value range it shows and both directions between a value and a y.
 * Rebuilt only when the window or the data changes, so moving the crosshair does not resample
 * three series. */
interface PanelModel {
  spec: PanelSpec;
  path: string;
  /** The value a gridline at a given y sits at, for the axis label beside it. */
  valueAt: (y: number) => number;
  yOf: (value: number) => number;
}

function buildPanel(
  spec: PanelSpec,
  series: EditorSeries,
  window: TimeWindow,
  columns: number,
  cadenceScale: number,
  guideScale: number,
  preview?: PreviewLine[],
): PanelModel {
  const drawnRaw = sampleColumns(series.times, series[spec.key], window, columns);
  // The cadence panel draws in the unit its axis label names: rpm stays raw crank revolutions -
  // a bike at 90 rpm drawn at 180 under an "rpm" axis is the bug that scaling by the guide
  // factor caused - and a per-leg run trace doubles to steps, which is what that panel now
  // labels "spm". Only that panel scales; the others' readings are already in their own unit.
  const drawn =
    spec.key === "cadence" && cadenceScale !== 1
      ? drawnRaw.map(([time, value]) => [time, value === null ? null : value * cadenceScale] as [number, number | null])
      : drawnRaw;
  // The domain is the window's own, from the same points the polyline draws, so a short spike
  // fills the panel at any zoom. The HR panel's domain also has to reach the guide line, which
  // rides at guideScale x cadence. The 8% padding goes above only where the data can sit
  // anywhere: power is read from zero, and padding below a 0 floor ran the axis to -25 W. An
  // empty window gives 0-1, which keeps the axis honest while the "no readings" label says the
  // rest.
  const [dataLow, dataHigh] = windowDomain(spec.key, series, window, cadenceScale, guideScale, columns) ?? [0, 1];
  // A proposed fill gets to widen that domain: the dashed preview exists precisely so an Auto
  // fill that is too high reads as too high, and a line clipped at the panel's top would hide
  // the one thing it is there to show. What is only reviewed (never written) still gets room
  // to be read against the real trace.
  let low = dataLow;
  let high = dataHigh;
  for (const line of preview ?? []) {
    for (const [, value] of line.points) {
      if (value < low) low = value;
      if (value > high) high = value;
    }
  }
  if (high <= low) {
    high = low + 1;
  }
  const span = high - low;
  const top = high + span * 0.08;
  const bottom = spec.key === "power" ? low : low - span * 0.08;
  const width = window.to - window.from || 1;

  return {
    spec,
    path: linePath(drawn, (time) => GUTTER + ((time - window.from) / width) * PLOT_WIDTH, (value) =>
      spec.top + ((top - value) / (top - bottom)) * spec.height,
    ),
    valueAt: (y: number) => top - ((y - spec.top) / spec.height) * (top - bottom),
    yOf: (value: number) => spec.top + ((top - value) / (top - bottom)) * spec.height,
  };
}

interface Props {
  series: EditorSeries;
  window: TimeWindow;
  onWindowChange: (next: TimeWindow) => void;
  /** Decides how cadence is unit'd and drawn (see cadenceStyle); undefined falls back to the
   * reading-size heuristic. */
  sport?: Sport;
  /** What a drag across the panels means: zoom to the span, or mark it as a region. Wheel,
   * pinch and the strip zoom in either mode. Defaults to "zoom", the PR 2 behaviour. */
  mode?: "zoom" | "region";
  /** The repair regions, shaded across the stack and editable by their edges. */
  regions?: EditorRegion[];
  /** Seconds already repaired by an active patch, shaded under everything (PR 4): the editor
   * shows what has been written, so a new mark on repaired ground is visible before it is a
   * conflict warning. */
  appliedRanges?: [number, number][];
  /** Region ids whose stretch overlaps an applied patch, drawn in the danger red: the editor
   * says "can't repair here" on the chart, not after the write. */
  conflictedRegionIds?: ReadonlySet<string>;
  /** The proposed fill for the set under review (PR 4): one dashed line per stretch, on the
   * panel of the field being repaired, drawn on top of that panel's real trace. A repair is
   * only reviewable if you can see the line, not just its stats. While a re-marked set is
   * being re-previewed the caller holds the previous fill over, so the line tracks the editing
   * instead of blinking with each drag. */
  previewFill?: PreviewLine[];
  onAddRegion?: (fromT: number, toT: number) => void;
  onResizeRegion?: (id: string, edge: "start" | "end", time: number) => void;
}

export function StackedStreamChart({
  series,
  window,
  onWindowChange,
  sport,
  mode = "zoom",
  regions = [],
  appliedRanges = [],
  conflictedRegionIds,
  previewFill = [],
  onAddRegion,
  onResizeRegion,
}: Props) {
  const svgRef = useRef<SVGSVGElement>(null);
  const gesture = useRef<Gesture | null>(null);
  const pointers = useRef(new Map<number, number>());
  const [hoverT, setHoverT] = useState<number | null>(null);
  const [selection, setSelection] = useState<{ from: number; to: number } | null>(null);
  /** The edge being dragged, shown as a preview line until the pointer is released. Deliberately
   * not the region itself: see the resize branch of pointerUp. */
  const [dragEdge, setDragEdge] = useState<{ time: number } | null>(null);

  const cadenceDisplay = useMemo(() => cadenceStyle(sport, series.cadence), [sport, series.cadence]);
  // What the readout and the cadence panel name: a unit conversion only. rpm readings are
  // already what the axis says they are, so nothing scales; a per-leg run trace doubles to
  // steps, the unit that panel labels. The HR guide line rides at the factor instead - 2 x
  // cadence even on a bike - because it is a comparison device, not a reading.
  const cadenceScale = cadenceDisplay.unit === "rpm" ? 1 : cadenceDisplay.factor;
  const columns = Math.max(40, Math.round(PLOT_WIDTH));
  const duration = Math.max(series.duration, 1);

  const panels = useMemo(
    () =>
      PANELS.map((spec) =>
        buildPanel(
          spec,
          series,
          window,
          columns,
          cadenceScale,
          cadenceDisplay.factor,
          previewFill.some((line) => line.field === spec.key)
            ? previewFill.filter((line) => line.field === spec.key)
            : undefined,
        ),
      ),
    [series, window, columns, cadenceScale, cadenceDisplay, previewFill],
  );

  const windowXOf = useCallback(
    (time: number) => GUTTER + ((time - window.from) / (window.to - window.from || 1)) * PLOT_WIDTH,
    [window],
  );
  const windowTimeOf = useCallback(
    (x: number) => window.from + ((x - GUTTER) / PLOT_WIDTH) * (window.to - window.from),
    [window],
  );
  /** The strip keeps its own mapping: it always shows the whole recording, whatever the panels
   * are zoomed into. */
  const stripXOf = useCallback((time: number) => GUTTER + (time / duration) * PLOT_WIDTH, [duration]);
  const stripTimeOf = useCallback((x: number) => ((x - GUTTER) / PLOT_WIDTH) * duration, [duration]);

  const stripPath = useMemo(() => {
    const points = sampleOverview(series.times, series.heartrate, columns);
    const range = valueRange(series.heartrate);
    if (!range) {
      return "";
    }
    const [low, high] = range;
    const span = high - low || 1;
    return linePath(points, stripXOf, (value) =>
      OVERVIEW_TOP + 3 + ((high + span * 0.08 - value) / (span * 1.16)) * (OVERVIEW_HEIGHT - 6),
    );
  }, [series, columns, stripXOf]);

  function locate(event: { clientX: number; clientY: number }): { time: number; x: number; y: number; inStrip: boolean } | null {
    const box = svgRef.current?.getBoundingClientRect();
    if (!box || box.width === 0 || box.height === 0) {
      return null;
    }
    const { x, y } = positionOf(box, event.clientX, event.clientY);
    const inStrip = y >= OVERVIEW_TOP && y <= OVERVIEW_TOP + OVERVIEW_HEIGHT;
    return { time: inStrip ? stripTimeOf(x) : windowTimeOf(x), x, y, inStrip };
  }

  /** Hand a new window to the page, unless it is the one already showing. A gesture that changes
   * nothing should not re-render three panels, and the wheel needs the same answer in order to let
   * the page scroll instead of swallowing the scroll. */
  function apply(next: TimeWindow) {
    if (next.from !== window.from || next.to !== window.to) {
      onWindowChange(next);
    }
  }

  /** Which region edge (if any) this press is grabbing. Measured against the drawn edge line,
   * inside the stack column only, and only against edges actually on screen: zoomed in, an edge
   * can sit a few seconds off either end of the window with nothing drawn at all, and a press
   * within the handle band must not move a handle the person cannot see or aim at. Closest wins
   * when two regions' edges crowd together, so the one a person is aiming at - which is by
   * definition the nearer one - moves. */
  function hitRegionEdge(x: number, y: number): { id: string; edge: "start" | "end" } | null {
    if (y < STACK_TOP || y > STACK_BOTTOM || regions.length === 0) {
      return null;
    }
    let best: { id: string; edge: "start" | "end"; distance: number } | null = null;
    for (const region of regions) {
      for (const edge of ["start", "end"] as const) {
        const ex = windowXOf(edge === "start" ? region.startT : region.endT);
        if (ex < GUTTER || ex > WIDTH - RIGHT) {
          continue; // not drawn, so not grabbable
        }
        const distance = Math.abs(ex - x);
        if (distance <= HANDLE_HIT && (!best || distance < best.distance)) {
          best = { id: region.id, edge, distance };
        }
      }
    }
    return best;
  }

  function handlePointerDown(event: React.PointerEvent<SVGSVGElement>) {
    const spot = locate(event);
    if (!spot) {
      return;
    }
    pointers.current.set(event.pointerId, spot.x);

    if (pointers.current.size === 2) {
      // A second finger turns whatever the first was doing into a pinch.
      const [a, b] = [...pointers.current.values()];
      gesture.current = {
        kind: "pinch",
        startDistance: Math.abs((a ?? 0) - (b ?? 0)),
        startWindow: window,
      };
      setSelection(null);
      // Including an edge drag in progress, whose preview line has no gesture to belong to now.
      setDragEdge(null);
      return;
    }

    if (pointers.current.size > 2) {
      // A third finger is not a new gesture. Left to fall through it replaced the pinch in progress
      // with a pan, so adding a finger to a pinch slid the chart sideways instead.
      return;
    }

    try {
      svgRef.current?.setPointerCapture(event.pointerId);
    } catch {
      // No pointer capture (jsdom, older engines); the drag still works without it.
    }

    if (spot.inStrip) {
      gesture.current = { kind: "scrub", startWindow: window };
      apply(centerWindow(window, spot.time, duration));
      return;
    }

    // Resize first, in either mode and for either pointer type: pressing near a region's edge
    // means "move this edge", and a 16-unit-wide band around the edge is generous enough to hit
    // on a phone while still leaving the middle of a narrow region grabbable for a new drag.
    // A press inside the band only starts the drag; releasing one that barely moved is a tap, not
    // an edit (pointerUp), so jitter in a plain click cannot snap the edge to the pointer.
    const edge = hitRegionEdge(spot.x, spot.y);
    if (edge) {
      gesture.current = { kind: "resize", id: edge.id, edge: edge.edge, anchorX: spot.x };
      return;
    }

    if (mode === "region") {
      // A finger has no modifier keys, which is what the toolbar's mode switch is for: in
      // Add-region mode a drag means a region for touch too, and panning lives on the strip.
      gesture.current = { kind: "region", anchorT: spot.time, anchorX: spot.x };
      setSelection({ from: spot.time, to: spot.time });
      return;
    }

    if (event.pointerType === "touch") {
      gesture.current = { kind: "pan", anchorX: spot.x, startWindow: window };
    } else {
      gesture.current = { kind: "select", anchorT: spot.time, anchorX: spot.x };
      setSelection({ from: spot.time, to: spot.time });
    }
  }

  function handlePointerMove(event: React.PointerEvent<SVGSVGElement>) {
    const spot = locate(event);
    if (!spot) {
      return;
    }
    const active = gesture.current;

    if (!active) {
      // No crosshair over the strip: its clock is the whole recording's, so a line drawn against
      // the panels' scale would name a different instant than the one the pointer is on.
      setHoverT(spot.inStrip ? null : spot.time);
      return;
    }

    if (active.kind === "pinch") {
      pointers.current.set(event.pointerId, spot.x);
      const [a, b] = [...pointers.current.values()];
      const distance = Math.abs((a ?? 0) - (b ?? 0));
      if (distance <= 0 || active.startDistance <= 0) {
        return;
      }
      const start = active.startWindow;
      const middle = ((a ?? 0) + (b ?? 0)) / 2;
      const focus = start.from + ((middle - GUTTER) / PLOT_WIDTH) * (start.to - start.from);
      apply(zoomWindow(start, focus, active.startDistance / distance, duration));
      return;
    }

    if (active.kind === "scrub") {
      // The strip is always the whole recording, wherever the pointer has wandered, so this never
      // changes scale mid-drag - which is what made a drag that strayed up into the panels snap the
      // view back to where it was before the strip was touched.
      apply(centerWindow(active.startWindow, stripTimeOf(spot.x), duration));
      return;
    }

    if (active.kind === "pan") {
      // The recording follows the pointer: dragging left shows what came later. Measured against
      // the window the drag started on, so a pan keeps its meaning as the window moves under it -
      // and measured the same way whether the pointer is over a panel or the strip.
      const start = active.startWindow;
      apply(panWindow(start, -(spot.x - active.anchorX) * secondsPerUnit(start, PLOT_WIDTH), duration));
      return;
    }

    if (active.kind === "resize") {
      if (!spot.inStrip) {
        // The moving edge lives in the gesture and the drawing, not in the region list. Committing
        // every move let one frame of overshoot - past the region's other edge, or into the next
        // one over - delete or merge it before the person saw what was happening, and wherever
        // they corrected back to, the damage was already saved.
        setDragEdge({ time: spot.time });
      }
      return;
    }

    if (spot.inStrip) {
      return;
    }
    setSelection({ from: Math.min(active.anchorT, spot.time), to: Math.max(active.anchorT, spot.time) });
    setHoverT(spot.time);
  }

  function handlePointerUp(event: React.PointerEvent<SVGSVGElement>) {
    pointers.current.delete(event.pointerId);
    const active = gesture.current;
    gesture.current = null;
    setSelection(null);
    const spot = locate(event);
    if (active === null) {
      return;
    }
    if (active.kind === "resize") {
      setDragEdge(null);
      // One commit per drag, where the pointer was let go, and only if it travelled at least the
      // drag threshold from where it started: a press that merely quivers near an edge is the
      // person clicking, not grabbing it.
      if (spot && !spot.inStrip && Math.abs(spot.x - active.anchorX) >= DRAG_THRESHOLD) {
        onResizeRegion?.(active.id, active.edge, spot.time);
      }
      return;
    }
    if (active.kind === "pinch" || active.kind === "scrub" || active.kind === "pan") {
      return; // these end their own way
    }
    if (!spot || spot.inStrip) {
      return;
    }
    if (Math.abs(spot.x - active.anchorX) < DRAG_THRESHOLD) {
      return; // a stray touch, not a span
    }
    const from = Math.min(active.anchorT, spot.time);
    const to = Math.max(active.anchorT, spot.time);
    if (active.kind === "region") {
      onAddRegion?.(from, to);
      return;
    }
    apply(centerWindow({ from: 0, to: Math.max(SELECT_MIN_S, to - from) }, (from + to) / 2, duration));
  }

  // A React onWheel prop cannot preventDefault - React attaches it passively - and a zoom that
  // scrolls the page as well is worse than no zoom, so this listener is attached by hand. It is
  // re-attached whenever the window changes, which is what lets a wheel zoom compound: each notch
  // has to start from the window the last one produced, not the one this listener was attached on.
  useEffect(() => {
    const svg = svgRef.current;
    if (!svg) {
      return;
    }
    function onWheel(event: WheelEvent) {
      const box = svgRef.current?.getBoundingClientRect();
      if (!box || box.width === 0 || box.height === 0) {
        return;
      }
      // Asked first, because a sideways swipe and a one-pixel twitch are not zooms and the page
      // needs them left alone.
      const factor = wheelZoomFactor(event.deltaY, event.deltaMode);
      if (factor === null) {
        return;
      }
      const { x, y } = positionOf(box, event.clientX, event.clientY);
      const inStrip = y >= OVERVIEW_TOP && y <= OVERVIEW_TOP + OVERVIEW_HEIGHT;
      const time = inStrip ? stripTimeOf(x) : windowTimeOf(x);
      if (!Number.isFinite(time)) {
        return;
      }
      const next = zoomWindow(window, time, factor, duration);
      // Nothing for it to do - already the whole recording, or already at the smallest window - so
      // let the wheel scroll the page instead of holding it under a chart that is not moving.
      if (next.from === window.from && next.to === window.to) {
        return;
      }
      event.preventDefault();
      onWindowChange(next);
    }
    svg.addEventListener("wheel", onWheel, { passive: false });
    return () => svg.removeEventListener("wheel", onWheel);
  }, [window, duration, onWindowChange, stripTimeOf, windowTimeOf]);

  const hoveredIndex = hoverT === null ? -1 : nearestIndex(series.times, window, hoverT);
  const readout =
    hoveredIndex < 0
      ? null
      : {
          time: series.times[hoveredIndex] ?? 0,
          heartRate: series.heartrate[hoveredIndex] ?? null,
          power: series.power[hoveredIndex] ?? null,
          cadence: series.cadence[hoveredIndex] ?? null,
        };

  const axisTicks = useMemo(() => {
    const width = window.to - window.from;
    return Array.from({ length: 6 }, (_, index) => window.from + (width * index) / 5);
  }, [window]);

  return (
    <Card style={{ padding: "16px 20px" }}>
      {/* Always here, empty or not: a row that appears on hover would push the chart down by its
          own height every time the pointer comes in. */}
      <div
        data-testid="crosshair-readout"
        style={{
          display: "flex",
          gap: 14,
          alignItems: "baseline",
          minHeight: 30,
          background: "var(--elev)",
          borderRadius: 8,
          padding: "7px 12px",
          marginBottom: 10,
          fontFamily: MONO,
          fontSize: 12,
          color: "var(--ink2)",
        }}
      >
        {!readout ? (
          <span style={{ color: "var(--ink3)" }}>
            Move the pointer over the panels to read all three at once.
          </span>
        ) : (
          <>
            <span style={{ color: "var(--ink)", fontWeight: 700 }}>{formatClock(readout.time)}</span>
            {readout.heartRate !== null && <span style={{ color: HEART_RATE_COLOR }}>HR {readout.heartRate}</span>}
            {readout.power !== null && <span style={{ color: POWER_COLOR }}>Power {readout.power} W</span>}
            {readout.cadence !== null && (
              <span style={{ color: CADENCE_COLOR }}>
                Cadence {Math.round(readout.cadence * cadenceScale)} {cadenceDisplay.unit}
              </span>
            )}
          </>
        )}
      </div>

      <svg
        ref={svgRef}
        viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
        width="100%"
        role="img"
        aria-label="Heart rate, power and cadence, stacked on one time axis"
        /* The cap keeps the whole drawing - strip included - inside a short viewport: at full
         * width on a 1440x900 screen the strip fell below the fold, and the wheel over the chart
         * zooms instead of scrolling the page. CHART_MAX_WIDTH explains the ratio and the floor. */
        style={{ touchAction: "none", display: "block", cursor: "crosshair", maxWidth: CHART_MAX_WIDTH }}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerCancel={handlePointerUp}
        onPointerLeave={() => {
          setHoverT(null);
          setSelection(null);
          setDragEdge(null);
          gesture.current = null;
          pointers.current.clear();
        }}
      >
        <defs>
          <clipPath id="stack-plot">
            <rect x={GUTTER} y={STACK_TOP} width={PLOT_WIDTH} height={STACK_BOTTOM - STACK_TOP} />
          </clipPath>
        </defs>

        {/* Repaired seconds first, at the very back: neutral grey, present-tense, the same
            "context for the lines" rule the region bands follow - and it makes a region drawn
            over repaired seconds read as overlapping before the editor says so in words. */}
        {appliedRanges.length > 0 && (
          <g clipPath="url(#stack-plot)">
            {appliedRanges.map(([from, to]) => {
              const x1 = windowXOf(from);
              const x2 = windowXOf(to);
              if (x2 < GUTTER || x1 > WIDTH - RIGHT) {
                return null;
              }
              return (
                <rect
                  key={`${from}-${to}`}
                  data-testid="applied-band"
                  x={x1}
                  y={STACK_TOP}
                  width={Math.max(1, x2 - x1)}
                  height={STACK_BOTTOM - STACK_TOP}
                  fill="var(--ink3)"
                  opacity={0.1}
                />
              );
            })}
          </g>
        )}

        {/* Regions next, under the traces: a repair area is context for reading the lines, not
            a thing to read instead of them. The clip keeps a region's overhang (half a window
            off each edge when zoomed in) out of the label gutter. */}
        {regions.length > 0 && (
          <g clipPath="url(#stack-plot)">
            {regions.map((region) => {
              const x1 = windowXOf(region.startT);
              const x2 = windowXOf(region.endT);
              if (x2 < GUTTER || x1 > WIDTH - RIGHT) {
                return null;
              }
              const conflicted = conflictedRegionIds?.has(region.id) ?? false;
              const color = conflicted
                ? "var(--danger, #c0392b)"
                : region.origin === "manual"
                  ? REGION_MANUAL_COLOR
                  : REGION_DETECTED_COLOR;
              const handleY = PANELS[0].top + PANELS[0].height / 2;
              return (
                <g key={region.id} data-testid="region-band">
                  <rect x={x1} y={STACK_TOP} width={Math.max(1, x2 - x1)} height={STACK_BOTTOM - STACK_TOP} fill={color} opacity={conflicted ? 0.25 : 0.16} />
                  <line x1={x1} x2={x1} y1={STACK_TOP} y2={STACK_BOTTOM} stroke={color} strokeWidth={1} opacity={0.9} />
                  <line x1={x2} x2={x2} y1={STACK_TOP} y2={STACK_BOTTOM} stroke={color} strokeWidth={1} opacity={0.9} />
                  <rect x={x1 - 2.5} y={handleY - 7} width={5} height={14} rx={2.5} fill={color} />
                  <rect x={x2 - 2.5} y={handleY - 7} width={5} height={14} rx={2.5} fill={color} />
                </g>
              );
            })}
          </g>
        )}

        {panels.map((panel) => (
          <g key={panel.spec.key}>
            <text x={GUTTER} y={panel.spec.top + 4} fontSize={10} fontWeight={700} letterSpacing={0.8} fill={panel.spec.color}>
              {panel.spec.label}
            </text>
            <text x={GUTTER + panel.spec.label.length * 7 + 10} y={panel.spec.top + 4} fontSize={10} fill="var(--ink3)">
              {panel.spec.key === "cadence"
                ? cadenceDisplay.unit
                : panel.spec.key === "power"
                  ? "W"
                  : "bpm"}
            </text>
            {panel.path === "" && (
              <text x={GUTTER} y={panel.spec.top + panel.spec.height / 2} fontSize={11} fill="var(--ink3)">
                no readings
              </text>
            )}
            {panel.spec.key === "heartrate" && (
              <text x={WIDTH - RIGHT} y={panel.spec.top + 4} fontSize={10} textAnchor="end" fill={CADENCE_COLOR}>
                {cadenceDisplay.factor === 2 ? "···· 2 × cadence" : "···· cadence"}
              </text>
            )}

            {[0, 0.5, 1].map((fraction) => {
              const y = panel.spec.top + panel.spec.height * fraction;
              return (
                <g key={fraction}>
                  <line x1={GUTTER} x2={WIDTH - RIGHT} y1={y} y2={y} stroke="var(--grid-line)" />
                  <text x={GUTTER - 6} y={y} fontSize={9} textAnchor="end" dominantBaseline="middle" fill="var(--ink3)">
                    {Math.round(panel.valueAt(y))}
                  </text>
                </g>
              );
            })}

            {/* Clipped to the plot column: a zoomed window is sampled one point either side so the
                trace runs in from the edge instead of starting mid-air, and without this those
                samples - and any trace that overruns the right edge - draw over the axis labels. */}
            <g clipPath="url(#stack-plot)">
              {panel.spec.key === "heartrate" && series.cadence.length > 0 && (
                <path
                  d={linePath(
                    sampleColumns(series.times, series.cadence, window, columns).map(
                      (point) =>
                        [
                          point[0],
                          point[1] === null ? null : (point[1] as number) * cadenceDisplay.factor,
                        ] as [number, number | null],
                    ),
                    windowXOf,
                    panel.yOf,
                  )}
                  fill="none"
                  stroke={CADENCE_COLOR}
                  strokeWidth={1.2}
                  strokeDasharray="3,3"
                  opacity={0.8}
                />
              )}
              <path d={panel.path} fill="none" stroke={panel.spec.color} strokeWidth={1.6} />

              {/* The proposed fill, dashed over the trace it would replace - same reason the
                  resize handle previews as a line instead of moving the region: what has not
                  been written is drawn as a suggestion, not as fact. */}
              {previewFill
                .filter((line) => line.field === panel.spec.key)
                .map((line, i) => (
                  <path
                    key={i}
                    data-testid="preview-line"
                    d={linePath(line.points, windowXOf, panel.yOf)}
                    fill="none"
                    stroke="var(--ember)"
                    strokeWidth={1.5}
                    strokeDasharray="4,3"
                    style={{ pointerEvents: "none" }}
                  />
                ))}
            </g>
          </g>
        ))}

        {axisTicks.map((tick) => (
          <text key={`stack-${tick}`} x={windowXOf(tick)} y={STACK_BOTTOM + 14} fontSize={10} textAnchor="middle" fill="var(--ink3)">
            {formatClock(tick)}
          </text>
        ))}

        {/* Where the zoomed window sits in the whole recording, and the quickest way back to
            anywhere else in it. */}
        <text x={GUTTER} y={OVERVIEW_TOP - 8} fontSize={10} fill="var(--ink3)">
          OVERVIEW · drag the window to pan
        </text>
        <rect x={GUTTER} y={OVERVIEW_TOP} width={PLOT_WIDTH} height={OVERVIEW_HEIGHT} fill="var(--elev)" opacity={0.5} />
        <path d={stripPath} fill="none" stroke={HEART_RATE_COLOR} strokeWidth={1.2} opacity={0.9} />
        {/* The window's place in the whole recording, so drawn against the strip's scale: the
            panels' scale would always put `from` at the left edge and `to` at the right, and the
            strip would say nothing about where you have zoomed to. */}
        <rect
          data-testid="window-handle"
          x={stripXOf(window.from)}
          y={OVERVIEW_TOP}
          width={Math.max(3, Math.min(PLOT_WIDTH, stripXOf(window.to) - stripXOf(window.from)))}
          height={OVERVIEW_HEIGHT}
          fill="none"
          stroke="var(--ember)"
          strokeWidth={1.6}
        />
        {/* The strip's own clock, spread over the whole recording: labelled from the zoomed window
            instead, these five would pile up on top of each other as soon as you zoom in. */}
        {STRIP_FRACTIONS.map((fraction) => {
          const time = duration * fraction;
          return (
            <text
              key={`strip-${fraction}`}
              x={stripXOf(time)}
              y={OVERVIEW_TOP + OVERVIEW_HEIGHT + 14}
              fontSize={10}
              textAnchor="middle"
              fill="var(--ink3)"
            >
              {formatClock(time)}
            </text>
          );
        })}

        {hoverT !== null && (
          <line
            data-testid="crosshair"
            x1={windowXOf(hoverT)}
            x2={windowXOf(hoverT)}
            y1={STACK_TOP}
            y2={STACK_BOTTOM}
            stroke="var(--ink3)"
            strokeDasharray="2,2"
          />
        )}

        {selection && (
          <rect
            data-testid="selection"
            x={windowXOf(selection.from)}
            y={STACK_TOP}
            width={Math.max(0, windowXOf(selection.to) - windowXOf(selection.from))}
            height={STACK_BOTTOM - STACK_TOP}
            fill="var(--ember-soft)"
            stroke="var(--ember)"
            strokeWidth={1}
          />
        )}

        {dragEdge !== null && (
          <g clipPath="url(#stack-plot)" data-testid="resize-preview">
            {/* Where the dragged edge is under the pointer right now, and - if the pointer is let
                go here - where it will be saved. */}
            <line
              x1={windowXOf(dragEdge.time)}
              x2={windowXOf(dragEdge.time)}
              y1={STACK_TOP}
              y2={STACK_BOTTOM}
              stroke="var(--ember)"
              strokeDasharray="2,2"
            />
          </g>
        )}
      </svg>
    </Card>
  );
}
