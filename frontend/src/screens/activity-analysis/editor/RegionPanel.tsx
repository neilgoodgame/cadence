import { useState } from "react";
import { Card } from "../../../components/Card";
import { FlagControls, ModelSummary } from "../FlagControls";
import { kindLabel } from "../flagControlsModel";
import type { FlagControlsModel } from "../flagControlsModel";
import { REPAIR_TOTAL_LIMIT_S, totalSeconds } from "./regions";
import type { EditorRegion, RegionAction } from "./regions";
import { formatClock } from "./timeWindow";
import { MONO, REGION_DETECTED_COLOR, REGION_MANUAL_COLOR } from "./chartTheme";

/** Issue #671 PR 3. The editor's side column: run a detection (its results seed the region
 * list), and see / edit the regions that a repair will cover. Apply itself is PR 4; what this
 * half owns is saying *before* a write would be attempted when the regions cannot all be applied
 * at once - over the 3,600 s budget, or overlapping an applied patch - which is why the totals
 * line and the per-region conflict warning already live here.
 *
 * The layout mirrors the wireframes: DETECT on top, REGIONS below, and on a phone the column
 * drops under the chart (flexWrap does that on its own). */

interface Props {
  detection: FlagControlsModel;
  regions: EditorRegion[];
  /** Region id -> applied patch segments it overlaps, from the page's limit check. */
  conflicts: Record<string, [number, number][]>;
  onRegionChange: (action: RegionAction) => void;
  duration: number;
}

const HEAD_STYLE: React.CSSProperties = {
  fontFamily: MONO,
  fontSize: 11,
  color: "var(--ink3)",
  letterSpacing: "0.08em",
  marginBottom: 10,
};

const ROW_STYLE: React.CSSProperties = {
  display: "flex",
  flexDirection: "column",
  gap: 6,
  padding: "8px 10px",
  background: "var(--elev)",
  borderRadius: 8,
};

const EDGE_LABEL_STYLE: React.CSSProperties = {
  display: "flex",
  flexDirection: "column",
  gap: 3,
  fontSize: 11,
  color: "var(--ink3)",
};

const EDGE_INPUT_STYLE: React.CSSProperties = {
  width: 72,
  fontSize: 12,
  padding: "3px 6px",
  borderRadius: 6,
  border: "1px solid var(--line)",
  background: "var(--card)",
  color: "var(--ink)",
};

const SMALL_BUTTON: React.CSSProperties = {
  border: "1px solid var(--line)",
  borderRadius: 6,
  padding: "3px 8px",
  fontSize: 11,
  fontWeight: 600,
  background: "transparent",
  color: "var(--ink)",
  cursor: "pointer",
};

function secondsValue(value: number): string {
  return String(Math.round(value));
}

/** One region of the list, including its Start / End boxes.
 *
 * The boxes deliberately do not act per keystroke. Someone typing 960 into 950 passes through
 * "9", and a box that committed that put the End before the Start and deleted the region
 * mid-typing; a cleared box read as 0 and merged everything to its left. They commit on blur
 * or Enter instead, and what happens then follows one rule: the box must end up showing what
 * the region actually holds. A commit that took effect changes the seconds written into its
 * box's key, which rebuilds that box on its own; a refused or rounded commit (an End typed at
 * or before the Start, junk, or "949.4" over a 949 second) bumps that box's rebuild counter so
 * its text snaps back to the region. Both counters are per-edge and both rebuilds touch only
 * the committed box - the first cut rebuilt every box on every blur, which threw away the End
 * box while a Tab was moving focus into it, so editing a region's two edges in one go cost two
 * clicks.
 *
 * A reversed pair is refused, not applied: typed reversal deletes nothing, because deleting a
 * stretch is what Remove is for, where it reads as a deletion. */
function RegionRow({
  region,
  conflict,
  onRegionChange,
  duration,
}: {
  region: EditorRegion;
  conflict: [number, number][] | undefined;
  onRegionChange: (action: RegionAction) => void;
  duration: number;
}) {
  const [revision, setRevision] = useState<Record<"start" | "end", number>>({ start: 0, end: 0 });
  const [notice, setNotice] = useState<Record<"start" | "end", string | null>>({ start: null, end: null });

  const rebuild = (edge: "start" | "end") => setRevision((r) => ({ ...r, [edge]: r[edge] + 1 }));

  const commit = (edge: "start" | "end", current: number, raw: string) => {
    const parsed = Number(raw);
    if (raw.trim() === "" || !Number.isFinite(parsed)) {
      // A cleared or junk box is "I typed nothing", not "the edge is zero" - but its text is
      // wrong now, and only a rebuild puts the region's own seconds back.
      setNotice({ start: null, end: null });
      rebuild(edge);
      return;
    }
    // Whole seconds, because that is what a region holds and what a repair writes: commit the
    // rounded value, so a box never goes on advertising a fraction the region does not have.
    // The reversed check reads the rounded number too - a 931.4 End really means 931, i.e.
    // no stretch left.
    const value = Math.round(parsed);
    const reversed = edge === "end" ? value <= region.startT : value >= region.endT;
    if (reversed) {
      setNotice((n) => ({
        ...n,
        [edge]:
          edge === "end"
            ? "End must be later than the start - use Remove to delete the stretch."
            : "Start must be earlier than the end - use Remove to delete the stretch.",
      }));
      rebuild(edge);
      return;
    }
    setNotice({ start: null, end: null });
    if (value !== current) {
      onRegionChange({ type: "resize", id: region.id, edge, time: value, duration });
    } else if (String(value) !== raw.trim()) {
      // Nothing to write (949.4 is 949, which the region already is), but the typed text is
      // not the region's second - rebuild so the box tells the truth again.
      rebuild(edge);
    }
  };

  const edgeBox = (edge: "start" | "end", value: number) => (
    <label style={EDGE_LABEL_STYLE}>
      {edge === "start" ? "Start" : "End"}
      <input
        key={`${edge}-${value}-${revision[edge]}`}
        type="number"
        step={1}
        aria-label={`${edge === "start" ? "Start" : "End"} for region ${formatClock(value)}`}
        defaultValue={secondsValue(value)}
        onBlur={(e) => commit(edge, Math.round(value), e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter") {
            e.currentTarget.blur(); // which commits, via onBlur
          }
        }}
        style={EDGE_INPUT_STYLE}
      />
      {notice[edge] && <span style={{ color: "var(--danger, #c0392b)" }}>{notice[edge]}</span>}
    </label>
  );

  const dot = region.origin === "manual" ? REGION_MANUAL_COLOR : REGION_DETECTED_COLOR;
  // Whole seconds, both counted: what a repair of this stretch would rewrite.
  const span = Math.round(region.endT - region.startT + 1);

  return (
    <div
      data-testid="region-row"
      style={{
        ...ROW_STYLE,
        ...(conflict ? { border: "1px solid var(--danger, #c0392b)" } : {}),
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
        <span
          aria-hidden
          style={{ width: 8, height: 8, borderRadius: 4, background: conflict ? "var(--danger, #c0392b)" : dot }}
        />
        <span className="mono" style={{ fontSize: 13, fontWeight: 700 }}>
          {formatClock(region.startT)}&ndash;{formatClock(region.endT)}
        </span>
        <span style={{ fontSize: 11, color: "var(--ink3)" }}>
          {region.origin === "detected" ? "detected" : "added by hand"}
        </span>
        <div style={{ flex: 1 }} />
        <button type="button" style={SMALL_BUTTON} onClick={() => onRegionChange({ type: "remove", id: region.id })}>
          Remove
        </button>
      </div>

      <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
        {edgeBox("start", region.startT)}
        {edgeBox("end", region.endT)}
        <span className="mono" style={{ fontSize: 11, color: "var(--ink3)" }}>
          {span} s
        </span>
      </div>

      {region.kinds.length > 0 && (
        <div style={{ fontSize: 11, color: "var(--ink3)" }}>{region.kinds.map((kind) => kindLabel(kind)).join(" · ")}</div>
      )}

      {conflict && (
        <div style={{ fontSize: 12, color: "var(--danger, #c0392b)", lineHeight: 1.45 }}>
          Overlaps an applied fix ({conflict.map(([from, to]) => `${formatClock(from)}–${formatClock(to)}`).join(", ")}).
          Undo that fix first to change this stretch.
        </div>
      )}
    </div>
  );
}

export function RegionPanel({ detection, regions, conflicts, onRegionChange, duration }: Props) {
  const total = totalSeconds(regions);
  const over = total > REPAIR_TOTAL_LIMIT_S;
  const segments = detection.data?.segments.length ?? 0;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
      <Card>
        <FlagControls title="DETECT" model={detection} />
        {detection.detectEnabled && detection.data && (
          <div className="mono" style={{ fontSize: 11, color: "var(--ink3)", marginTop: 10 }}>
            {segments === 0
              ? "No issues detected."
              : `${segments} ${segments === 1 ? "stretch" : "stretches"} found${
                  detection.data.model ? ` · RMSE ${detection.data.model.rmse_bpm.toFixed(1)} bpm` : ""
                }`}
            <ModelSummary data={detection.data} />
          </div>
        )}
      </Card>

      <Card>
        <div style={HEAD_STYLE}>REGIONS &middot; {regions.length}</div>
        {regions.length === 0 ? (
          <div style={{ fontSize: 12, color: "var(--ink3)", lineHeight: 1.5 }}>
            Nothing marked yet. Switch the toolbar to Add region and drag across the panels, or run a check above to
            seed this list from what it finds.
          </div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
            {regions.map((region) => (
              /* Keyed on id alone: a row is where a Tab lands, and the boxes already rebuild
                 through their own keys when their seconds change, so the row does not need to
                 be torn down and rebuilt for that - it was, and focus landed on the page. */
              <RegionRow
                key={region.id}
                region={region}
                conflict={conflicts[region.id]}
                onRegionChange={onRegionChange}
                duration={duration}
              />
            ))}
            <div
              data-testid="regions-total"
              className="mono"
              style={{ fontSize: 11, color: over ? "var(--danger, #c0392b)" : "var(--ink3)" }}
            >
              {Math.round(total).toLocaleString("en-US")} s of {REPAIR_TOTAL_LIMIT_S.toLocaleString("en-US")} s per
              apply
              {over ? " - a repair covering all of this will be refused until some is removed." : ""}
            </div>
          </div>
        )}
      </Card>
    </div>
  );
}
