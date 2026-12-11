import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { proposeStreamRepair } from "../../../api/activities";
import type { RepairMethod, StreamPatchSummary } from "../../../api/types";
import { Card } from "../../../components/Card";
import { ProposalPanel } from "../ProposalPanel";
import { errorMessage, METHOD_LABELS } from "../repairModel";
import { useStreamWrites } from "../streamWrites";
import { REPAIR_TOTAL_LIMIT_S, totalSeconds } from "./regions";
import type { EditorRegion } from "./regions";
import { formatClock } from "./timeWindow";
import { MONO } from "./chartTheme";
import type { EditorField } from "./editorModel";

/** Issue #671 PR 4. The editor's repair half: what the marked stretches would be filled with
 * (a live proposal, re-fetched whenever the set settles), the Apply that writes exactly that,
 * and the patches already applied with their Undo.
 *
 * The proposal is fetched for the whole set, not per region: the 3,600 s budget and the server's
 * segment rules are per-apply, so the review has to be per-apply too. Apply is gated on the
 * checks the editor already makes - budget and overlap with an applied fix - so a set the
 * deployed server would refuse never becomes a request; and it sends the reviewed proposal's
 * per-segment stats, so if the data moved after the review the server refuses before writing
 * anything. Apply consumes the drawn regions (they become a patch); Undo lands in the applied
 * list and the conflict check above it, so re-marking repaired seconds says so at once. */

interface Props {
  activityId: string;
  athleteId?: string;
  field: EditorField;
  regions: EditorRegion[];
  /** Region id -> applied segments it overlaps; a non-empty record blocks Apply. */
  conflicts: Record<string, [number, number][]>;
  patches: StreamPatchSummary[];
  /** After a successful apply: the drawn regions have become a patch. */
  onApplied: () => void;
}

const HEAD_STYLE: React.CSSProperties = {
  fontFamily: MONO,
  fontSize: 11,
  color: "var(--ink3)",
  letterSpacing: "0.08em",
  marginBottom: 10,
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
  minHeight: 44, // a phone's thumb target; the Apply/Undo pair is the only way out of a mistake
};

const APPLY_BUTTON: React.CSSProperties = {
  ...SMALL_BUTTON,
  border: "none",
  background: "var(--ember)",
  color: "#fff",
  padding: "3px 14px",
};

export function ApplyCard({ activityId, athleteId, field, regions, conflicts, patches, onApplied }: Props) {
  const [method, setMethod] = useState<RepairMethod>("auto");
  const [excludeFromHr, setExcludeFromHr] = useState(false);

  const segments = regions.map((region): [number, number] => [region.startT, region.endT]);
  const setKey = `${segments.map(([from, to]) => `${from}-${to}`).join(",")}|${method}`;

  // Why a repair of the whole set cannot be applied (issue #671's "check limits up front");
  // null means it can, subject to a fresh proposal.
  const blocked =
    Object.keys(conflicts).length > 0
      ? "Undo the overlapping applied fix first."
      : totalSeconds(regions) > REPAIR_TOTAL_LIMIT_S
        ? `That is ${Math.round(totalSeconds(regions)).toLocaleString("en-US")} s of repair, over the ${REPAIR_TOTAL_LIMIT_S.toLocaleString("en-US")} s the server accepts in one apply.`
        : null;

  const proposalQuery = useQuery({
    queryKey: ["stream-repair-proposal", activityId, field, setKey],
    queryFn: () => proposeStreamRepair(activityId, { field: field as "heartrate" | "power", segments, method }),
    // A set the server would refuse never becomes a request either; and Apply only unlocks on
    // the proposal fetched for the regions on screen (the key carries both).
    enabled: regions.length > 0 && blocked === null,
  });

  const writes = useStreamWrites({
    activityId,
    athleteId,
    // The editor's own chart data, the patch list its conflicts read from, and any open
    // proposal - a write changes what all three would say.
    invalidateKeys: () => [
      ["stream-repair-proposal", activityId, field],
      ["stream-patches", activityId, field],
      ["activity-streams-editor", activityId],
    ],
  });

  const unit = field === "power" ? "W" : "bpm";
  const applied = patches.filter((patch) => patch.undone_at === null);
  const proposal = proposalQuery.data;

  return (
    <Card>
      <div style={HEAD_STYLE}>REPAIR</div>

      {regions.length > 0 && (
        <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <label style={{ fontSize: 11, color: "var(--ink3)" }}>
              Fill{" "}
              <select
                value={method}
                onChange={(e) => setMethod(e.target.value as RepairMethod)}
                style={{ fontSize: 11, padding: "2px 4px", background: "var(--card)", color: "var(--ink)" }}
              >
                {(Object.keys(METHOD_LABELS) as RepairMethod[])
                  .filter((m) => m !== "model" || field === "heartrate") // power fills by interpolation only
                  .map((m) => (
                    <option key={m} value={m}>
                      {METHOD_LABELS[m]}
                    </option>
                  ))}
              </select>
            </label>
            <div style={{ flex: 1 }} />
            {field === "heartrate" && (
              <label style={{ fontSize: 11, color: "var(--ink3)", display: "flex", alignItems: "center", gap: 4 }}>
                <input type="checkbox" checked={excludeFromHr} onChange={(e) => setExcludeFromHr(e.target.checked)} />
                Keep out of HR stats
              </label>
            )}
          </div>

          {blocked ? (
            <div style={{ fontSize: 12, color: "var(--danger, #c0392b)", lineHeight: 1.45 }}>
              {blocked} The rest of the set stays on hold until this is resolved.
            </div>
          ) : regions.length > 0 && proposalQuery.isFetching ? (
            <div style={{ fontSize: 12, color: "var(--ink3)" }}>Working out what would replace these stretches…</div>
          ) : proposalQuery.isError ? (
            <div style={{ fontSize: 12, color: "var(--danger, #c0392b)" }}>{errorMessage(proposalQuery.error)}</div>
          ) : (
            proposal && (
              <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                {regions.map((region) => {
                  const segment = proposal.segments.find((s) => s.start_t === region.startT && s.end_t === region.endT);
                  if (!segment) {
                    return null; // a proposal that no longer matches the drawn set keeps Apply locked below
                  }
                  return (
                    <div key={region.id} data-testid="repair-preview">
                      <div className="mono" style={{ fontSize: 12, color: "var(--ink)" }}>
                        {formatClock(region.startT)}&ndash;{formatClock(region.endT)}
                      </div>
                      <ProposalPanel segment={segment} unit={unit} modelRmse={proposal.model?.rmse_bpm ?? null} />
                    </div>
                  );
                })}
                <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
                  <span style={{ fontSize: 11, color: "var(--ink3)" }}>
                    {Math.round(totalSeconds(regions)).toLocaleString("en-US")} s across {regions.length}{" "}
                    {regions.length === 1 ? "stretch" : "stretches"} · the server refills the values itself
                  </span>
                  <div style={{ flex: 1 }} />
                  <button
                    style={APPLY_BUTTON}
                    disabled={!proposal || proposal.segments.length !== regions.length || writes.apply.isPending}
                    onClick={() =>
                      writes.apply.mutate(
                        {
                          field: field as "heartrate" | "power",
                          segments,
                          method,
                          proposal_stats: proposal.segments.map((s) => s.stats),
                          preview: false,
                          ...(field === "heartrate" && excludeFromHr ? { exclude_from_hr_metrics: true } : {}),
                        },
                        {
                          onSuccess: () => {
                            setExcludeFromHr(false);
                            onApplied(); // the drawn stretches became a patch; the list starts fresh
                          },
                        },
                      )
                    }
                  >
                    {writes.apply.isPending ? "Applying…" : `Apply repair (${regions.length})`}
                  </button>
                </div>
                {writes.apply.isError && (
                  <div style={{ fontSize: 12, color: "var(--danger, #c0392b)" }}>{errorMessage(writes.apply.error)}</div>
                )}
              </div>
            )
          )}
        </div>
      )}

      {regions.length === 0 && (
        <div style={{ fontSize: 12, color: "var(--ink3)", lineHeight: 1.5 }}>
          Nothing marked to repair. Drag across the panels (or run a check above) to mark stretches, then review what
          would replace them here.
        </div>
      )}

      {applied.length > 0 && (
        <div style={{ marginTop: 14, paddingTop: 12, borderTop: "1px solid var(--line)" }}>
          <div style={HEAD_STYLE}>APPLIED &middot; {applied.length}</div>
          <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
            {applied.map((patch) => (
              <div
                key={patch.id}
                data-testid="applied-row"
                style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}
              >
                <span className="mono" style={{ fontSize: 12, flex: 1, minWidth: 160 }}>
                  {patch.segments.map(([from, to]) => `${formatClock(from)}–${formatClock(to)}`).join(", ")}
                  {patch.exclude_from_hr_metrics && " · kept out of HR stats"}
                </span>
                <button
                  style={SMALL_BUTTON}
                  disabled={writes.undo.isPending}
                  onClick={() => {
                    if (window.confirm("Undo this repair? The original readings come back.")) {
                      writes.undo.mutate(patch.id);
                    }
                  }}
                >
                  {writes.undo.isPending ? "Undoing…" : "Undo"}
                </button>
              </div>
            ))}
            {writes.undo.isError && (
              <div style={{ fontSize: 12, color: "var(--danger, #c0392b)" }}>{errorMessage(writes.undo.error)}</div>
            )}
          </div>
        </div>
      )}
    </Card>
  );
}
