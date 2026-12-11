import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  cleanStream,
  listStreamPatches,
  patchStream,
  proposeStreamRepair,
  unpatchStream,
} from "../../api/activities";
import {
  ApiError,
  type RepairMethod,
  type RepairProposalSegment,
  type StreamComparisonField,
  type StreamFlagDetector,
  type StreamPatchMode,
} from "../../api/types";
import { FlagControls, ModelSummary } from "./FlagControls";
import { kindLabel, useFlagControls } from "./flagControlsModel";
import { followQueuedRebuild } from "./watchThresholdRebuild";

function errorMessage(err: unknown): string {
  return err instanceof ApiError ? err.message : "Something went wrong. Try again.";
}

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

const SMALL_PRIMARY_BUTTON: React.CSSProperties = {
  ...SMALL_BUTTON,
  border: "none",
  background: "var(--ember)",
  color: "#fff",
};

const CHIP: React.CSSProperties = {
  fontSize: 10,
  padding: "1px 6px",
  borderRadius: 999,
  border: "1px solid var(--line)",
  color: "var(--ink2)",
};

const METHOD_LABELS: Record<RepairMethod, string> = {
  auto: "Auto",
  interpolate: "Interpolate",
  model: "From power model",
};

const FALLBACK_NOTES: Record<NonNullable<RepairProposalSegment["fallback"]>, string> = {
  no_power: "no power stream, so interpolated instead",
  no_model: "no trustworthy power model for this activity, so interpolated instead",
};

const APPLIED_LABELS: Record<StreamPatchMode, string> = {
  from_source: "Patched ✓",
  interpolate: "Repaired (straight line) ✓",
  model: "Repaired (power model) ✓",
};

function signed(value: number): string {
  return `${value > 0 ? "+" : ""}${value}`;
}

/** What a proposed fix would do, for review. Nothing here has been written. */
function ProposalPanel({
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
          Changes the existing values by {signed(stats.mean_delta)} {unit} on average, at most {stats.max_abs_delta} {unit}
        </span>
      ) : (
        <span>There were no readings in this stretch to compare with.</span>
      )}
      {segment.method_used === "model" && modelRmse != null && <span>Model fit RMSE {modelRmse.toFixed(1)} bpm</span>}
      <span>Nothing has been changed yet.</span>
    </div>
  );
}

function segmentKey(startT: number, endT: number): string {
  return `${startT}-${endT}`;
}

/** A row in the rendered list - either a freshly live-detected segment (patchId null) or a
 * patch this session already applied (patchId set). A row stays in the "applied" shape even
 * once the underlying issue it fixed no longer shows up in a fresh detectStreamFlags result -
 * otherwise a successful patch would make its own "Undo" button vanish the instant the fix
 * worked, which is exactly backwards: that's the one moment an athlete most plausibly wants
 * Undo available. */
interface Row {
  key: string;
  startT: number;
  endT: number;
  referenceConfirmed: boolean;
  kinds: StreamFlagDetector[];
  multiplier: 1 | 2 | null;
  appliedPatchId: string | null;
  /** How an applied row was filled; null for a detected one. */
  appliedMode: StreamPatchMode | null;
  /** An applied row whose repaired seconds are kept out of HR-based stats. */
  appliedExcludedFromHr: boolean;
}

/** Issues #540 (phase 6) / #636: detect -> propose a fix -> apply -> undo for one field's bad
 * stretches. With a reference source a stretch can also be patched from it (preview -> patch);
 * without one, "Propose fix" fills it by interpolation or from the power model (#636 part 2) and
 * "Apply" writes exactly that (part 3).
 *
 * What is applied comes from GET .../streams/patches, not session state, so an applied patch
 * (and its Undo) is still there after a reload, and patches made elsewhere (e.g. by an MCP
 * client) show up too. Undo always passes the patch id, so it never depends on how many patches
 * are active on the activity. */
export function StreamFlagsCard({
  activityId,
  athleteId,
  field,
  referenceSourceId,
  referenceLabel,
  title = "DATA QUALITY",
  onSegmentsChange,
  onProposalChange,
}: {
  activityId: string;
  /** For following the threshold/TSS rebuild a write queues (issue #652), so the athlete-wide
   * views refresh when it lands. */
  athleteId: string;
  field: StreamComparisonField;
  referenceSourceId?: string;
  referenceLabel?: string;
  title?: string;
  onSegmentsChange?: (segments: [number, number][]) => void;
  /** The proposed replacement for the segment being reviewed (empty when none is). Same
   * stable-callback requirement as onSegmentsChange. */
  onProposalChange?: (segments: RepairProposalSegment[]) => void;
}) {
  const queryClient = useQueryClient();
  const flags = useFlagControls(activityId, field, referenceSourceId);
  const [previewingKey, setPreviewingKey] = useState<string | null>(null);
  // The segment whose proposed fix is open, and how it's being filled. Only one at a time.
  const [proposing, setProposing] = useState<{ key: string; method: RepairMethod } | null>(null);
  // Whether Apply keeps the repaired seconds out of HR-based stats (heart rate only).
  const [excludeFromHr, setExcludeFromHr] = useState(false);
  // Applied patches for this field, from the server - keyed by segmentKey below so an applied
  // patch keeps rendering (see Row's own docstring) even once flagsQuery no longer reports it.
  const patchesQuery = useQuery({
    queryKey: ["stream-patches", activityId, field],
    queryFn: () => listStreamPatches(activityId, field),
  });
  const appliedPatches = useMemo(() => {
    const result: Record<
      string,
      { startT: number; endT: number; patchId: string; mode: StreamPatchMode; excludedFromHr: boolean }
    > = {};
    for (const patch of patchesQuery.data?.data ?? []) {
      if (patch.undone_at != null || patch.field !== field) continue;
      for (const [startT, endT] of patch.segments) {
        result[segmentKey(startT, endT)] = {
          startT,
          endT,
          patchId: patch.id,
          mode: patch.mode,
          excludedFromHr: patch.exclude_from_hr_metrics,
        };
      }
    }
    return result;
  }, [patchesQuery.data, field]);

  const rows: Row[] = useMemo(() => {
    const detected = (flags.data?.segments ?? [])
      .filter((s) => !(segmentKey(s.start_t, s.end_t) in appliedPatches))
      .map(
        (s): Row => ({
          key: segmentKey(s.start_t, s.end_t),
          startT: s.start_t,
          endT: s.end_t,
          referenceConfirmed: s.reference_confirmed,
          kinds: s.kinds ?? [],
          multiplier: s.multiplier ?? null,
          appliedPatchId: null,
          appliedMode: null,
          appliedExcludedFromHr: false,
        }),
      );
    const applied = Object.entries(appliedPatches).map(
      ([key, v]): Row => ({
        key,
        startT: v.startT,
        endT: v.endT,
        referenceConfirmed: true,
        kinds: [],
        multiplier: null,
        appliedPatchId: v.patchId,
        appliedMode: v.mode,
        appliedExcludedFromHr: v.excludedFromHr,
      }),
    );
    return [...detected, ...applied].sort((a, b) => a.startT - b.startT);
  }, [flags.data, appliedPatches]);

  useEffect(() => {
    onSegmentsChange?.(rows.map((r): [number, number] => [r.startT, r.endT]));
  }, [rows, onSegmentsChange]);

  const previewingRow = rows.find((r) => r.key === previewingKey) ?? null;
  const previewQuery = useQuery({
    queryKey: ["stream-patch-preview", activityId, field, referenceSourceId, previewingKey],
    queryFn: () =>
      patchStream(activityId, {
        field,
        from_source: referenceSourceId!,
        segments: [[previewingRow!.startT, previewingRow!.endT]],
        preview: true,
      }),
    enabled: previewingRow != null && referenceSourceId != null,
  });

  const proposingRow = rows.find((r) => r.key === proposing?.key) ?? null;
  const proposalQuery = useQuery({
    queryKey: ["stream-repair-proposal", activityId, field, proposing?.key, proposing?.method],
    queryFn: () =>
      proposeStreamRepair(activityId, {
        field: field as "heartrate" | "power",
        segments: [[proposingRow!.startT, proposingRow!.endT]],
        method: proposing!.method,
      }),
    enabled: proposingRow != null && (field === "heartrate" || field === "power"),
  });
  const proposalSegments = proposalQuery.data?.segments;

  useEffect(() => {
    onProposalChange?.(proposingRow ? (proposalSegments ?? []) : []);
  }, [proposingRow, proposalSegments, onProposalChange]);

  // Everything derived from the stream: the chart, the activity's own stats, its duration
  // curves and sections, and the athlete's best efforts.
  function invalidateAfterWrite() {
    queryClient.invalidateQueries({ queryKey: ["stream-comparison", activityId, field] });
    queryClient.invalidateQueries({ queryKey: ["stream-flags", activityId, field] });
    queryClient.invalidateQueries({ queryKey: ["stream-patches", activityId] });
    queryClient.invalidateQueries({ queryKey: ["activity", activityId] });
    queryClient.invalidateQueries({ queryKey: ["activity-streams-chart", activityId] });
    queryClient.invalidateQueries({ queryKey: ["activity-curve", activityId] });
    queryClient.invalidateQueries({ queryKey: ["activity-sections", activityId] });
    queryClient.invalidateQueries({ queryKey: ["best-efforts"] });
  }

  const patchMutation = useMutation({
    mutationFn: (row: Row) =>
      patchStream(activityId, {
        field,
        from_source: referenceSourceId!,
        segments: [[row.startT, row.endT]],
        preview: false,
      }),
    onSuccess: (patched) => {
      setPreviewingKey(null);
      setProposing(null);
      invalidateAfterWrite();
      followQueuedRebuild(queryClient, athleteId, patched);
    },
  });

  // Applies exactly the proposal on screen: the server recomputes the values itself, and the
  // stats the athlete reviewed are sent so it refuses (409) if the data has changed since.
  const cleanMutation = useMutation({
    mutationFn: (row: Row) =>
      cleanStream(activityId, {
        field: field as "heartrate" | "power",
        segments: [[row.startT, row.endT]],
        method: proposing!.method,
        proposal_stats: proposalSegments?.map((s) => s.stats),
        preview: false,
        ...(field === "heartrate" && excludeFromHr ? { exclude_from_hr_metrics: true } : {}),
      }),
    onSuccess: (cleaned) => {
      setProposing(null);
      setExcludeFromHr(false);
      invalidateAfterWrite();
      followQueuedRebuild(queryClient, athleteId, cleaned);
    },
  });

  const undoMutation = useMutation({
    mutationFn: (patchId: string) => unpatchStream(activityId, patchId),
    onSuccess: (undone) => {
      invalidateAfterWrite();
      followQueuedRebuild(queryClient, athleteId, undone);
    },
  });

  return (
    <div style={{ marginTop: 14, paddingTop: 14, borderTop: "1px solid var(--line)" }}>
      <FlagControls title={title} model={flags} />

      {flags.detectEnabled && flags.data && <ModelSummary data={flags.data} />}

      {flags.detectEnabled && flags.data && rows.length === 0 && (
        <div style={{ fontSize: 12, color: "var(--ink3)", marginTop: 10 }}>No issues detected.</div>
      )}

      {rows.length > 0 && (
        <div style={{ display: "flex", flexDirection: "column", gap: 8, marginTop: 10 }}>
          {rows.map((row) => {
            const isPreviewing = previewingKey === row.key;
            return (
              <div
                key={row.key}
                style={{
                  display: "flex",
                  flexDirection: "column",
                  gap: 6,
                  padding: "8px 10px",
                  background: "var(--elev)",
                  borderRadius: 8,
                }}
              >
                <div style={{ display: "flex", alignItems: "center", gap: 10, fontSize: 12, flexWrap: "wrap" }}>
                  <span className="mono" style={{ color: "var(--ink)" }}>
                    t={row.startT}–{row.endT} ({row.endT - row.startT + 1}s)
                  </span>
                  {row.kinds.length > 0 && flags.kind === "all" &&
                    row.kinds.map((k) => (
                      <span key={k} style={CHIP}>
                        {kindLabel(k)}
                      </span>
                    ))}
                  {row.multiplier != null && (
                    <span className="mono" style={{ fontSize: 10, color: "var(--ink3)" }}>
                      HR ≈ cadence × {row.multiplier}
                    </span>
                  )}
                  {!row.referenceConfirmed && (
                    <span className="mono" style={{ fontSize: 10, color: "var(--ink3)" }}>
                      unconfirmed - no reference corroboration
                    </span>
                  )}
                  <div style={{ flex: 1 }} />
                  {row.appliedPatchId ? (
                    <>
                      <span style={{ color: "var(--ink3)" }}>{APPLIED_LABELS[row.appliedMode ?? "from_source"]}
                        {row.appliedExcludedFromHr && " · kept out of HR stats"}
                      </span>
                      <button
                        style={SMALL_BUTTON}
                        disabled={undoMutation.isPending}
                        onClick={() => {
                          if (window.confirm("Undo this patch? This restores the original values.")) {
                            undoMutation.mutate(row.appliedPatchId!);
                          }
                        }}
                      >
                        {undoMutation.isPending ? "Undoing…" : "Undo"}
                      </button>
                    </>
                  ) : (
                    <>
                      {(field === "heartrate" || field === "power") && proposing?.key !== row.key && (
                        <button style={SMALL_BUTTON} onClick={() => setProposing({ key: row.key, method: "auto" })}>
                          Propose fix
                        </button>
                      )}
                      {!isPreviewing && referenceSourceId != null && (
                        <button style={SMALL_BUTTON} onClick={() => setPreviewingKey(row.key)}>
                          Patch from {referenceLabel ?? "reference"}
                        </button>
                      )}
                    </>
                  )}
                </div>

                {proposing?.key === row.key && !row.appliedPatchId && (
                  <div style={{ display: "flex", flexDirection: "column", gap: 6, fontSize: 11 }}>
                    <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                      <label style={{ color: "var(--ink3)" }}>
                        Fill{" "}
                        <select
                          value={proposing.method}
                          onChange={(e) => setProposing({ key: row.key, method: e.target.value as RepairMethod })}
                          style={{ fontSize: 11, padding: "2px 4px", background: "var(--card)", color: "var(--ink)" }}
                        >
                          {(Object.keys(METHOD_LABELS) as RepairMethod[])
                            .filter((m) => m !== "model" || field === "heartrate")
                            .map((m) => (
                              <option key={m} value={m}>
                                {METHOD_LABELS[m]}
                              </option>
                            ))}
                        </select>
                      </label>
                      <div style={{ flex: 1 }} />
                      {field === "heartrate" && (
                        <label style={{ color: "var(--ink3)", display: "flex", alignItems: "center", gap: 4 }}>
                          <input
                            type="checkbox"
                            checked={excludeFromHr}
                            onChange={(e) => setExcludeFromHr(e.target.checked)}
                          />
                          Exclude from HR metrics
                        </label>
                      )}
                      <button style={SMALL_BUTTON} onClick={() => setProposing(null)}>
                        Close
                      </button>
                      <button
                        style={SMALL_PRIMARY_BUTTON}
                        disabled={!proposalSegments?.[0] || proposalQuery.isFetching || cleanMutation.isPending}
                        onClick={() => cleanMutation.mutate(row)}
                      >
                        {cleanMutation.isPending ? "Applying…" : "Apply"}
                      </button>
                    </div>
                    {proposalQuery.isLoading && <span style={{ color: "var(--ink3)" }}>Working out a fix…</span>}
                    {proposalQuery.isError && (
                      <span style={{ color: "var(--danger, #c0392b)" }}>{errorMessage(proposalQuery.error)}</span>
                    )}
                    {proposalSegments?.[0] && (
                      <ProposalPanel
                        segment={proposalSegments[0]}
                        unit={field === "power" ? "W" : "bpm"}
                        modelRmse={proposalQuery.data?.model?.rmse_bpm ?? null}
                      />
                    )}
                  </div>
                )}

                {isPreviewing && !row.appliedPatchId && (
                  <div style={{ display: "flex", alignItems: "center", gap: 10, fontSize: 11 }}>
                    {previewQuery.isLoading && <span style={{ color: "var(--ink3)" }}>Previewing…</span>}
                    {previewQuery.isError && (
                      <span style={{ color: "var(--danger, #c0392b)" }}>{errorMessage(previewQuery.error)}</span>
                    )}
                    {previewQuery.data && (
                      <span className="mono" style={{ color: "var(--ink3)" }}>
                        copied {previewQuery.data.counts.copied}, nulled {previewQuery.data.counts.nulled}
                      </span>
                    )}
                    <div style={{ flex: 1 }} />
                    <button style={SMALL_BUTTON} onClick={() => setPreviewingKey(null)}>
                      Cancel
                    </button>
                    <button
                      style={SMALL_PRIMARY_BUTTON}
                      disabled={!previewQuery.data || patchMutation.isPending}
                      onClick={() => patchMutation.mutate(row)}
                    >
                      {patchMutation.isPending ? "Applying…" : "Apply patch"}
                    </button>
                  </div>
                )}
                {cleanMutation.isError && proposing?.key === row.key && (
                  <div style={{ fontSize: 11, color: "var(--danger, #c0392b)" }}>{errorMessage(cleanMutation.error)}</div>
                )}
                {patchMutation.isError && patchMutation.variables?.key === row.key && (
                  <div style={{ fontSize: 11, color: "var(--danger, #c0392b)" }}>{errorMessage(patchMutation.error)}</div>
                )}
              </div>
            );
          })}
        </div>
      )}
      {undoMutation.isError && (
        <div style={{ fontSize: 11, color: "var(--danger, #c0392b)", marginTop: 6 }}>{errorMessage(undoMutation.error)}</div>
      )}
    </div>
  );
}
