import type { RepairProposalSegment } from "../../api/types";
import { FALLBACK_NOTES } from "./repairModel";

/** What a proposed fix would do, for review. Nothing here has been written. Shared by the
 * activity page's DATA QUALITY card and the editor's repair preview (issue #671 PR 4) so the
 * two describe the same numbers the same way. */
export function ProposalPanel({
  segment,
  unit,
  modelRmse,
}: {
  segment: RepairProposalSegment;
  unit: string;
  modelRmse: number | null;
}) {
  const { stats, anchors } = segment;
  return (
    <div className="mono" style={{ fontSize: 11, color: "var(--ink3)", display: "flex", flexDirection: "column", gap: 2 }}>
      <span>
        Proposed: {segment.method_used === "model" ? "from the power model" : "straight line"}
        {segment.fallback && ` (${FALLBACK_NOTES[segment.fallback]})`}
      </span>
      <span>
        Matched to {anchors.left ?? "start of stream"} → {anchors.right ?? "end of stream"} {unit}
      </span>
      {stats.mean_delta != null && stats.max_abs_delta != null ? (
        <span>
          Changes the existing values by {signed(stats.mean_delta)} {unit} on average, at most {stats.max_abs_delta}{" "}
          {unit}
        </span>
      ) : (
        <span>There were no readings in this stretch to compare with.</span>
      )}
      {segment.method_used === "model" && modelRmse != null && <span>Model fit RMSE {modelRmse.toFixed(1)} bpm</span>}
      <span>Nothing has been changed yet.</span>
    </div>
  );
}

function signed(value: number): string {
  return `${value > 0 ? "+" : ""}${value}`;
}
