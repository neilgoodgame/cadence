import { useEffect, useMemo, useReducer, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { listStreamPatches } from "../../../api/activities";
import type { Sport, StreamFlags } from "../../../api/types";
import { Card } from "../../../components/Card";
import { useFlagControls } from "../flagControlsModel";
import { ApplyCard } from "./ApplyCard";
import { RegionPanel } from "./RegionPanel";
import { StackedStreamChart } from "./StackedStreamChart";
import { MONO, REGION_DETECTED_COLOR, REGION_MANUAL_COLOR } from "./chartTheme";
import { activePatchSegments, emptyRegionState, patchConflicts, regionsReducer } from "./regions";
import { previewLines, useRepairPreview } from "./repairPreview";
import { formatWindow, isFullWindow } from "./timeWindow";
import type { TimeWindowControls } from "./useTimeWindow";
import type { EditorSeries } from "./seriesMath";
import type { EditorField } from "./editorModel";

/** Issue #671 PR 3 (repaired half added in PR 4). One editing session on one field: the
 * gesture mode, the region list, the shared detection controls, and the Apply/Undo pair - all
 * reset when you switch fields (the screen keys this component) because a cadence-lock filter
 * carried over from heart rate is nonsense for power.
 *
 * The patch list is fetched from the start, not when Apply exists: a region a person drags onto
 * seconds that are already repaired must say so the moment it lands, which is the whole point of
 * checking limits up front (issue #671's "instead of the server answering 409"). It also drives
 * the chart's grey shading and ApplyCard's Undo list, so what is written and what is being
 * marked are read from one fetch. */

interface Props {
  activityId: string;
  /** For following the threshold/TSS rebuild a repair queues (issue #652), same reasoning as
   * the flags card's own prop. */
  athleteId?: string;
  field: EditorField;
  sport?: Sport;
  series: EditorSeries;
  /** The screen keeps the zoom window (and its URL sync); the workspace only moves it. */
  windows: TimeWindowControls;
}

const TOOLBAR_BUTTON_STYLE: React.CSSProperties = {
  border: "1px solid var(--line)",
  borderRadius: 8,
  padding: "7px 12px",
  fontSize: 13,
  fontWeight: 600,
  background: "transparent",
  color: "var(--ink)",
  cursor: "pointer",
};

const MODE_BUTTON_STYLE: React.CSSProperties = {
  ...TOOLBAR_BUTTON_STYLE,
  padding: "7px 14px",
  fontWeight: 700,
};

function EditorToolbar({
  mode,
  onModeChange,
  label,
  canReset,
  onZoomOut,
  onZoomIn,
  onReset,
  hasRegions,
}: {
  mode: "zoom" | "region";
  onModeChange: (mode: "zoom" | "region") => void;
  label: string;
  canReset: boolean;
  onZoomOut: () => void;
  onZoomIn: () => void;
  onReset: () => void;
  hasRegions: boolean;
}) {
  const modeButton = (value: "zoom" | "region", text: string) => (
    <button
      type="button"
      style={{
        ...MODE_BUTTON_STYLE,
        background: mode === value ? "var(--ember-soft)" : "transparent",
        borderColor: mode === value ? "var(--ember)" : "var(--line)",
        color: mode === value ? "var(--ember)" : "var(--ink)",
      }}
      onClick={() => onModeChange(value)}
    >
      {text}
    </button>
  );
  return (
    <Card style={{ padding: "10px 14px" }}>
      <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
        {modeButton("zoom", "Zoom")}
        {modeButton("region", "Add region")}
        <span style={{ width: 6 }} />
        <button type="button" style={TOOLBAR_BUTTON_STYLE} onClick={onZoomOut} aria-label="Zoom out">
          &minus;
        </button>
        <button type="button" style={TOOLBAR_BUTTON_STYLE} onClick={onZoomIn} aria-label="Zoom in">
          +
        </button>
        <button
          type="button"
          style={{ ...TOOLBAR_BUTTON_STYLE, opacity: canReset ? 1 : 0.4, cursor: canReset ? "pointer" : "default" }}
          onClick={onReset}
          disabled={!canReset}
        >
          Reset zoom
        </button>
        <span data-testid="window-readout" style={{ fontFamily: MONO, fontSize: 12, color: "var(--ink2)" }}>
          {label}
        </span>
        {hasRegions && (
          <span style={{ display: "flex", gap: 10, marginLeft: "auto", fontSize: 11, color: "var(--ink3)" }}>
            <span>
              <span aria-hidden style={{ color: REGION_DETECTED_COLOR }}>
                ■
              </span>{" "}
              Detected
            </span>
            <span>
              <span aria-hidden style={{ color: REGION_MANUAL_COLOR }}>
                ■
              </span>{" "}
              Added by hand
            </span>
          </span>
        )}
      </div>
      <div style={{ fontSize: 12, color: "var(--ink3)", marginTop: 8 }}>
        {mode === "zoom"
          ? "Scroll or pinch to zoom · drag across the chart to zoom to a span · drag the strip below it to pan"
          : "Drag across the chart to add a region · drag a region's edge to move it · zoom with the wheel or the buttons, pan with the strip"}
      </div>
    </Card>
  );
}

export function EditorWorkspace({ activityId, athleteId, field, sport, series, windows }: Props) {
  const [mode, setMode] = useState<"zoom" | "region">("zoom");
  const [regionState, dispatchRegion] = useReducer(regionsReducer, undefined, emptyRegionState);
  const regions = regionState.regions;

  const detection = useFlagControls(activityId, field);
  const patchesQuery = useQuery({
    // Same key and shape as StreamFlagsCard's, so the two views of one activity agree on what
    // has been patched.
    queryKey: ["stream-patches", activityId, field],
    queryFn: () => listStreamPatches(activityId, field),
  });

  // Issue #683, second cut after the PR review. The check's result seeds the region list only
  // while it describes the stream as it now stands, and "as it now stands" needs the request,
  // not the object: React Query reuses the data object when a re-check comes back deep-equal,
  // and after an Undo the old answer is the current truth - a guard on identity swallows a
  // Re-detect the person actually asked for, and cannot tell a switch-back to another
  // detector's cached pre-write answer apart from a fresh one either.
  //
  // The gate: state, adjusted during render (the RegionRow pattern) rather than a ref, which
  // the react-hooks/refs rule - and honest rerenders - prefer. Its `stale` field mirrors
  // checksStale, so any render where the two disagree IS a transition: a write locks the seed,
  // a check-on-request re-arms it around a snapshot of the cache held at that moment. The
  // writes and requests are exactly those transitions (ApplyCard marks stale; Detect,
  // Re-detect and a detector change clear it, and all three start a fetch). Seeding skips data
  // matching the snapshot, so what is refused is the press-time cache - which predates the
  // write - never a fresh answer that merely looks like it: dataUpdatedAt advances on every
  // successful fetch, shared object or not. And a mount never seeds at all: detection starts
  // switched off (detectEnabled), which is also the condition under which an unrequested
  // result - the 5-minute query cache carrying a pre-write check from an earlier visit, or
  // a mid-write remount - must not pour into the regions before anyone asked.
  const [gate, setGate] = useState<{ stale: boolean; stamp: number; data: StreamFlags | undefined }>({
    stale: false,
    stamp: -1,
    data: undefined,
  });
  if (detection.checksStale !== gate.stale) {
    setGate({ stale: detection.checksStale, stamp: detection.dataUpdatedAt, data: detection.data });
  }
  useEffect(() => {
    if (!detection.data || !detection.detectEnabled || gate.stale) {
      return;
    }
    if (gate.stamp === detection.dataUpdatedAt && gate.data === detection.data) {
      return; // the cache the request was made against, not an answer to it
    }
    dispatchRegion({ type: "replaceDetected", segments: detection.data.segments, duration: series.duration });
  }, [detection.data, detection.dataUpdatedAt, detection.detectEnabled, detection.checksStale, gate, series.duration]);

  // What has already been written on this field: it shades the chart, blocks regions drawn
  // over it, and lists the Undos. One read, two uses (PR 4).
  const patchSegments = useMemo(
    () => activePatchSegments(patchesQuery.data?.data, field),
    [patchesQuery.data, field],
  );
  const conflicts = useMemo(() => patchConflicts(regions, patchSegments), [regions, patchSegments]);

  // The repair preview, fetched once for the set: the card reviews its stats and the chart
  // draws its line, from the same query keyed by the same set (PR 4).
  const preview = useRepairPreview(activityId, field, regions, conflicts);
  const previewFill = useMemo(() => previewLines(preview.data), [preview.data]);

  return (
    <div style={{ display: "flex", gap: 16, flexWrap: "wrap", alignItems: "flex-start" }}>
      <div style={{ flex: "2 1 520px", minWidth: 300, display: "flex", flexDirection: "column", gap: 16 }}>
        <EditorToolbar
          mode={mode}
          onModeChange={setMode}
          label={`Window ${formatWindow(windows.window)}`}
          canReset={!isFullWindow(windows.window, series.duration)}
          onZoomOut={() => windows.zoom(2)}
          onZoomIn={() => windows.zoom(0.5)}
          onReset={windows.reset}
          hasRegions={regions.length > 0}
        />
        <StackedStreamChart
          series={series}
          window={windows.window}
          onWindowChange={windows.set}
          sport={sport}
          mode={mode}
          regions={regions}
          appliedRanges={patchSegments}
          conflictedRegionIds={new Set(Object.keys(conflicts))}
          previewFill={previewFill}
          onAddRegion={(fromT, toT) => dispatchRegion({ type: "add", startT: fromT, endT: toT, duration: series.duration })}
          onResizeRegion={(id, edge, time) => dispatchRegion({ type: "resize", id, edge, time, duration: series.duration })}
        />
      </div>
      <div style={{ flex: "1 1 260px", minWidth: 240, display: "flex", flexDirection: "column", gap: 16 }}>
        <RegionPanel
          detection={detection}
          regions={regions}
          conflicts={conflicts}
          onRegionChange={dispatchRegion}
          duration={series.duration}
        />
        <ApplyCard
          activityId={activityId}
          athleteId={athleteId}
          field={field}
          regions={regions}
          preview={preview}
          patches={patchesQuery.data?.data ?? []}
          onWritten={(write) => {
            // Both writes move the data the top check was run against, so it stops describing
            // the stream. Only Apply also consumes the marked stretches; an Undo restores values
            // under them and the marks the person made stay exactly where they made them.
            detection.markChecksStale();
            if (write === "apply") {
              dispatchRegion({ type: "clear" });
            }
          }}
        />
      </div>
    </div>
  );
}
