import { useState } from "react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { proposeStreamRepair } from "../../../api/activities";
import type { RepairMethod, RepairProposal } from "../../../api/types";
import { REPAIR_TOTAL_LIMIT_S, totalSeconds } from "./regions";
import type { EditorRegion } from "./regions";
import type { EditorField } from "./editorModel";

/** Issue #671 PR 4. The editor's repair preview: whether the marked set can be applied at all,
 * and the proposal fetched for exactly that set and fill method. It lives in a hook (rather
 * than inside ApplyCard) because two components need the same answer: the card shows the stats,
 * and the chart draws the proposed line - and one query with one key keeps them on the same
 * numbers. The key carries the set and the method, and a key change drops the old data, so
 * neither can ever describe a set that is no longer on screen. */

export interface RepairPreview {
  method: RepairMethod;
  setMethod: (method: RepairMethod) => void;
  /** Why the whole set cannot be applied - the per-apply checks (budget, overlap) that the
   * server would answer 409 with; null means it can, subject to a fresh proposal. */
  blocked: string | null;
  /** What to draw and review. Right after a re-mark this may still be the previous set's
   * fill, held one fetch over so the line does not blink; it is never a fill for a blocked or
   * failed set. While a fresh one is loading the card shows "Working out…" instead of stats and
   * Apply, so a held-over fill can only be looked at, never applied from. */
  data?: RepairProposal;
  pending: boolean;
  /** The proposal fetch's failure, null when there is none. */
  error: unknown;
}

export function useRepairPreview(
  activityId: string,
  field: EditorField,
  regions: EditorRegion[],
  conflicts: Record<string, [number, number][]>,
): RepairPreview {
  const [method, setMethod] = useState<RepairMethod>("auto");
  const segments = regions.map((region): [number, number] => [region.startT, region.endT]);
  const setKey = `${segments.map(([from, to]) => `${from}-${to}`).join(",")}|${method}`;

  const blocked =
    Object.keys(conflicts).length > 0
      ? "Undo the overlapping applied fix first."
      : totalSeconds(regions) > REPAIR_TOTAL_LIMIT_S
        ? `That is ${Math.round(totalSeconds(regions)).toLocaleString("en-US")} s of repair, over the ${REPAIR_TOTAL_LIMIT_S.toLocaleString("en-US")} s the server accepts in one apply.`
        : null;

  const query = useQuery({
    queryKey: ["stream-repair-proposal", activityId, field, setKey],
    queryFn: () => proposeStreamRepair(activityId, { field: field as "heartrate" | "power", segments, method }),
    // A set the server would refuse never becomes a request either.
    enabled: regions.length > 0 && blocked === null,
    // Re-marking is editing, not reloading: while the new set's preview is in the air, the
    // previous fill stays on the chart instead of blinking out between the drag and the answer.
    placeholderData: keepPreviousData,
  });

  // But a carried-over proposal is only acceptable while the fresh one is on its way: the fill
  // is advice about the set on screen. Once the preview for that set is NOT coming - blocked
  // (a patch arrived under it), failed, or simply no longer wanted because Apply consumed the
  // regions and the query went disabled - the carried line stops being a preview of anything
  // and has to go; the APPLIED band and the conflict warning take over from it.
  const carried = query.isPlaceholderData && !query.isFetching;
  const data = blocked !== null || query.error !== null || carried ? undefined : query.data;

  return { method, setMethod, blocked, data, pending: query.isFetching, error: query.error };
}

/** One stretch's proposed fill, for the chart: [absolute-second, proposed value] pairs.
 * `segment.t` is absolute seconds and `proposed` lines up with it one for one - verified
 * against the Java service, where each point is built as `t = start + i`. */
export interface PreviewLine {
  field: "heartrate" | "power";
  points: [number, number][];
}

export function previewLines(proposal: RepairProposal | undefined): PreviewLine[] {
  if (!proposal) {
    return [];
  }
  return proposal.segments.map((segment) => ({
    field: proposal.field as "heartrate" | "power",
    points: segment.t.map((t, i) => [t, segment.proposed[i]] as [number, number]),
  }));
}
