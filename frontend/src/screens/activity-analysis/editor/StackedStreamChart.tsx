import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Card } from "../../../components/Card";
import { CADENCE_COLOR, HEART_RATE_COLOR, MONO, POWER_COLOR } from "./chartTheme";
import { centerWindow, formatClock, panWindow, zoomWindow, type TimeWindow } from "./timeWindow";
import { nearestIndex, sampleColumns, sampleOverview } from "./sampleColumns";
import { cadenceGuideFactor, cadenceUnit, valueRange, type EditorSeries } from "./seriesMath";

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

const PANELS: PanelSpec[] = [
  { key: "heartrate", label: "HEART RATE", top: 6, height: 150, color: HEART_RATE_COLOR },
  { key: "power", label: "POWER", top: 174, height: 112, color: POWER_COLOR },
  { key: "cadence", label: "CADENCE", top: 300, height: 86, color: CADENCE_COLOR },
];

const STACK_TOP = PANELS[0].top;
const STACK_BOTTOM = 386;
const OVERVIEW_TOP = 424;
const OVERVIEW_HEIGHT = 40;
const HEIGHT = 486;

/** Where the strip's clock labels go: fifths of the whole recording. */
const STRIP_FRACTIONS = [0, 0.25, 0.5, 0.75, 1];

/** How far a pointer has to travel before a drag is a gesture rather than a stray touch. */
const DRAG_THRESHOLD = 6;

/** The shortest span a drag-select may zoom to, so a short flick does not land you on four
 * samples of noise. */
const SELECT_MIN_S = 10;

type Gesture =
  /** Mouse drag across the panels: a span to zoom to. */
  | { kind: "select"; anchorT: number; anchorX: number }
  /** A drag that translates the window - a finger on the panels, either pointer on the strip. */
  | { kind: "pan"; anchorX: number; startWindow: TimeWindow }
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
  guideFactor: number,
): PanelModel {
  const values = series[spec.key];
  const drawn = sampleColumns(series.times, values, window, columns);
  const range = valueRange(values);
  let low = range?.[0] ?? 0;
  let high = range?.[1] ?? 1;

  if (spec.key === "heartrate") {
    // The guide line has to be inside the panel or it is drawn off the top of it - and off the
    // top is exactly where a cadence lock is.
    const guides = series.cadence.filter((value): value is number => typeof value === "number");
    if (guides.length > 0) {
      high = Math.max(high, ...guides) * guideFactor;
      low = Math.min(low, ...guides) * guideFactor;
    }
  }
  if (spec.key === "power") {
    low = Math.min(0, low);
  }
  if (high <= low) {
    high = low + 1;
  }
  const span = high - low;
  const top = high + span * 0.08;
  const bottom = low - span * 0.08;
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
}

export function StackedStreamChart({ series, window, onWindowChange }: Props) {
  const svgRef = useRef<SVGSVGElement>(null);
  const gesture = useRef<Gesture | null>(null);
  const pointers = useRef(new Map<number, number>());
  const [hoverT, setHoverT] = useState<number | null>(null);
  const [selection, setSelection] = useState<{ from: number; to: number } | null>(null);

  const guideFactor = useMemo(() => cadenceGuideFactor(series.cadence), [series.cadence]);
  const columns = Math.max(40, Math.round(PLOT_WIDTH));
  const duration = Math.max(series.duration, 1);

  const panels = useMemo(
    () => PANELS.map((spec) => buildPanel(spec, series, window, columns, guideFactor)),
    [series, window, columns, guideFactor],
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

  function locate(event: { clientX: number; clientY: number }): { time: number; x: number; inStrip: boolean } | null {
    const box = svgRef.current?.getBoundingClientRect();
    if (!box || box.width === 0 || box.height === 0) {
      return null;
    }
    const { x, y } = positionOf(box, event.clientX, event.clientY);
    const inStrip = y >= OVERVIEW_TOP && y <= OVERVIEW_TOP + OVERVIEW_HEIGHT;
    return { time: inStrip ? stripTimeOf(x) : windowTimeOf(x), x, inStrip };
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
      return;
    }

    try {
      svgRef.current?.setPointerCapture(event.pointerId);
    } catch {
      // No pointer capture (jsdom, older engines); the drag still works without it.
    }

    if (spot.inStrip) {
      gesture.current = { kind: "pan", anchorX: spot.x, startWindow: window };
      onWindowChange(centerWindow(window, spot.time, duration));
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
      onWindowChange(zoomWindow(start, focus, active.startDistance / distance, duration));
      return;
    }

    if (active.kind === "pan") {
      // The recording follows the pointer: dragging left shows what came later. Measured against
      // the window the drag started on, so a pan keeps its meaning as the window moves under it.
      const start = active.startWindow;
      const secondsPerUnit = (start.to - start.from) / PLOT_WIDTH;
      if (spot.inStrip) {
        onWindowChange(centerWindow(start, spot.time, duration));
        return;
      }
      onWindowChange(panWindow(start, -(spot.x - active.anchorX) * secondsPerUnit, duration));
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
    if (!active || active.kind !== "select") {
      return;
    }
    const spot = locate(event);
    if (!spot || spot.inStrip) {
      return;
    }
    if (Math.abs(spot.x - active.anchorX) < DRAG_THRESHOLD) {
      return; // a stray touch, not a span
    }
    const from = Math.min(active.anchorT, spot.time);
    const to = Math.max(active.anchorT, spot.time);
    onWindowChange(centerWindow({ from: 0, to: Math.max(SELECT_MIN_S, to - from) }, (from + to) / 2, duration));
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
      const { x, y } = positionOf(box, event.clientX, event.clientY);
      const inStrip = y >= OVERVIEW_TOP && y <= OVERVIEW_TOP + OVERVIEW_HEIGHT;
      const time = inStrip
        ? ((x - GUTTER) / PLOT_WIDTH) * duration
        : window.from + ((x - GUTTER) / PLOT_WIDTH) * (window.to - window.from);
      if (!Number.isFinite(time)) {
        return;
      }
      event.preventDefault();
      onWindowChange(zoomWindow(window, time, event.deltaY < 0 ? 0.8 : 1.25, duration));
    }
    svg.addEventListener("wheel", onWheel, { passive: false });
    return () => svg.removeEventListener("wheel", onWheel);
  }, [window, duration, onWindowChange]);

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
                Cadence {Math.round(readout.cadence)} {cadenceUnit(series.cadence)}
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
        style={{ touchAction: "none", display: "block", cursor: "crosshair" }}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerCancel={handlePointerUp}
        onPointerLeave={() => {
          setHoverT(null);
          setSelection(null);
          gesture.current = null;
          pointers.current.clear();
        }}
      >
        {panels.map((panel) => (
          <g key={panel.spec.key}>
            <text x={GUTTER} y={panel.spec.top + 4} fontSize={10} fontWeight={700} letterSpacing={0.8} fill={panel.spec.color}>
              {panel.spec.label}
            </text>
            <text x={GUTTER + panel.spec.label.length * 7 + 10} y={panel.spec.top + 4} fontSize={10} fill="var(--ink3)">
              {panel.spec.key === "cadence"
                ? cadenceUnit(series.cadence)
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
                {guideFactor === 2 ? "···· 2 × cadence" : "···· cadence"}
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

            {panel.spec.key === "heartrate" && series.cadence.length > 0 && (
              <path
                d={linePath(
                  sampleColumns(series.times, series.cadence, window, columns).map(
                    (point) =>
                      [point[0], point[1] === null ? null : (point[1] as number) * guideFactor] as [number, number | null],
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
        <rect
          data-testid="window-handle"
          x={windowXOf(window.from)}
          y={OVERVIEW_TOP}
          width={Math.max(3, Math.min(PLOT_WIDTH, windowXOf(window.to) - windowXOf(window.from)))}
          height={OVERVIEW_HEIGHT}
          fill="none"
          stroke="var(--ember)"
          strokeWidth={1.6}
        />
        {/* The strip's own clock, spread over the whole recording: labelled from the zoomed window
            instead, these six would pile up on top of each other as soon as you zoom in. */}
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
      </svg>
    </Card>
  );
}
