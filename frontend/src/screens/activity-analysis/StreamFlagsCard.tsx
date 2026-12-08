import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  cleanStream,
  detectStreamFlags,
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
  type StreamFlagKind,
  type StreamFlagParams,
  type StreamFlags,
  type StreamPatchMode,
} from "../../api/types";
import { followQueuedRebuild } from "./watchThresholdRebuild";

function errorMessage(err: unknown): string {
  return err instanceof ApiError ? err.message : "Something went wrong. Try again.";
}

const KIND_LABELS: Record<StreamFlagKind, string> = {
  all: "All checks",
  contact_loss: "Contact loss",
  cadence_lock: "Cadence lock",
  hr_model: "HR vs power",
  spike: "Spikes",
};

/** Which kinds make sense for a field. contact_loss on heartrate/cadence only ever confirms
 * against a reference, so it's offered there only when one is given. */
function kindsFor(field: StreamComparisonField, hasReference: boolean): StreamFlagKind[] {
  if (field === "heartrate") {
    return hasReference
      ? ["contact_loss", "cadence_lock", "hr_model", "spike", "all"]
      : ["all", "cadence_lock", "hr_model", "spike"];
  }
  if (field === "power") return hasReference ? ["contact_loss", "spike", "all"] : ["all", "spike", "contact_loss"];
  return ["contact_loss"];
}

/** Threshold inputs, shown for the kinds that use them. */
const THRESHOLDS: {
  key: keyof StreamFlagParams;
  label: string;
  step: number;
  kinds: StreamFlagDetector[];
  heartrateOnly?: boolean;
  allOnly?: boolean;
}[] = [
  { key: "tolerance_bpm", label: "Lock tolerance (bpm)", step: 0.5, kinds: ["cadence_lock"] },
  { key: "lock_min_duration_s", label: "Lock min length (s)", step: 5, kinds: ["cadence_lock"] },
  { key: "lock_max_gap_s", label: "Lock gap bridged (s)", step: 1, kinds: ["cadence_lock"] },
  { key: "residual_bpm", label: "Model residual (bpm)", step: 1, kinds: ["hr_model"] },
  { key: "model_min_duration_s", label: "Model min length (s)", step: 5, kinds: ["hr_model"] },
  { key: "model_max_gap_s", label: "Model gap bridged (s)", step: 1, kinds: ["hr_model"] },
  { key: "tau_s", label: "Power smoothing τ (s)", step: 5, kinds: ["hr_model"] },
  { key: "window_s", label: "Spike window (s)", step: 2, kinds: ["spike"] },
  { key: "n_sigma", label: "Spike threshold (σ)", step: 0.5, kinds: ["spike"] },
  { key: "max_rate_bpm_per_s", label: "Max HR rate (bpm/s)", step: 0.5, kinds: ["spike"], heartrateOnly: true },
  {
    key: "spike_adjacent_s",
    label: "Spike joins lock within (s)",
    step: 1,
    kinds: ["spike"],
    heartrateOnly: true,
    allOnly: true,
  },
];

/** The detectors a kind runs for a field - "all" expands to every threshold-bearing one. */
function activeDetectors(kind: StreamFlagKind, field: StreamComparisonField): StreamFlagDetector[] {
  if (kind !== "all") return [kind];
  if (field === "heartrate") return ["cadence_lock", "hr_model", "spike"];
  return field === "power" ? ["spike"] : [];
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

function ModelSummary({ data }: { data: StreamFlags }) {
  const lockSkipped = data.skipped.includes("cadence_lock") && (
    <div className="mono" style={{ fontSize: 11, color: "var(--ink3)", marginTop: 8 }}>
      Cadence lock check skipped - it only applies to runs and walks.
    </div>
  );
  if (data.model) {
    const m = data.model;
    return (
      <>
      {lockSkipped}
      <div className="mono" style={{ fontSize: 11, color: "var(--ink3)", marginTop: 8 }}>
        HR model: fitted on {m.fit_source === "activity" ? "this activity" : "recent activities"} · HR ≈{" "}
        {m.a.toFixed(0)} + {m.b.toFixed(2)}×power · RMSE {m.rmse_bpm.toFixed(1)} bpm · {m.n_samples}s
      </div>
      </>
    );
  }
  if (data.skipped.includes("hr_model")) {
    return (
      <>
        {lockSkipped}
        <div className="mono" style={{ fontSize: 11, color: "var(--ink3)", marginTop: 8 }}>
          HR vs power check skipped - no power stream, not enough clean data to fit a model, or a multisport session.
        </div>
      </>
    );
  }
  return lockSkipped || null;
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
  /** For following the threshold/TSS rebuild a write queues (issue #652); without it the
   * rebuild still runs, but the athlete-wide views refresh only on their own. */
  athleteId?: string;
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
  const kindOptions = kindsFor(field, referenceSourceId != null);
  const [kind, setKind] = useState<StreamFlagKind>(kindOptions[0]);
  const [detectEnabled, setDetectEnabled] = useState(false);
  const [showThresholds, setShowThresholds] = useState(false);
  const [thresholds, setThresholds] = useState<Partial<StreamFlagParams>>({});
  // What detection actually runs with: the typed thresholds, taken on Detect / Re-detect, so a
  // half-typed number is never sent.
  const [applied, setApplied] = useState<Partial<StreamFlagParams>>({});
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

  const detectors = activeDetectors(kind, field);
  const visibleThresholds = THRESHOLDS.filter(
    (t) =>
      t.kinds.some((k) => detectors.includes(k)) &&
      !(t.heartrateOnly && field !== "heartrate") &&
      !(t.allOnly && kind !== "all"),
  );
  // Only the inputs shown for this kind are sent.
  const visibleOnly = (values: Partial<StreamFlagParams>): Partial<StreamFlagParams> =>
    Object.fromEntries(visibleThresholds.filter((t) => t.key in values).map((t) => [t.key, values[t.key]]));
  const sent = visibleOnly(applied);

  const flagsQuery = useQuery({
    queryKey: ["stream-flags", activityId, field, kind, referenceSourceId, sent],
    queryFn: () =>
      Object.keys(sent).length > 0
        ? detectStreamFlags(activityId, field, kind, referenceSourceId, sent)
        : detectStreamFlags(activityId, field, kind, referenceSourceId),
    enabled: detectEnabled,
  });
  const defaults = flagsQuery.data?.params;

  function detect() {
    const unchanged = JSON.stringify(visibleOnly(thresholds)) === JSON.stringify(sent);
    setApplied(thresholds);
    if (!detectEnabled) setDetectEnabled(true);
    else if (unchanged) void flagsQuery.refetch();
  }

  const rows: Row[] = useMemo(() => {
    const detected = (flagsQuery.data?.segments ?? [])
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
  }, [flagsQuery.data, appliedPatches]);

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
      <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
        <div className="mono" style={{ fontSize: 11, color: "var(--ink3)", letterSpacing: "0.08em" }}>
          {title}
        </div>
        {kindOptions.length > 1 &&
          kindOptions.map((k) => (
            <button
              key={k}
              onClick={() => setKind(k)}
              style={{
                ...SMALL_BUTTON,
                background: kind === k ? "var(--elev)" : "transparent",
                color: kind === k ? "var(--ink)" : "var(--ink3)",
              }}
            >
              {KIND_LABELS[k]}
            </button>
          ))}
        <button style={SMALL_BUTTON} disabled={flagsQuery.isFetching} onClick={detect}>
          {detectEnabled ? (flagsQuery.isFetching ? "Detecting…" : "Re-detect") : "Detect issues"}
        </button>
        {visibleThresholds.length > 0 && (
          <button
            style={{ ...SMALL_BUTTON, color: "var(--ink3)" }}
            onClick={() => setShowThresholds((v) => !v)}
            aria-expanded={showThresholds}
          >
            {showThresholds ? "Hide thresholds" : "Thresholds"}
          </button>
        )}
      </div>

      {showThresholds && visibleThresholds.length > 0 && (
        <div style={{ display: "flex", flexWrap: "wrap", gap: 12, marginTop: 10 }}>
          {visibleThresholds.map((t) => (
            <label key={t.key} style={{ display: "flex", flexDirection: "column", gap: 3, fontSize: 11, color: "var(--ink3)" }}>
              {t.label}
              <input
                type="number"
                step={t.step}
                value={thresholds[t.key] ?? ""}
                placeholder={defaults ? String(defaults[t.key]) : "default"}
                onChange={(e) => {
                  const value = e.target.value;
                  setThresholds((prev) => {
                    const next = { ...prev };
                    if (value === "") delete next[t.key];
                    else next[t.key] = Number(value);
                    return next;
                  });
                }}
                style={{
                  width: 96,
                  fontSize: 12,
                  padding: "3px 6px",
                  borderRadius: 6,
                  border: "1px solid var(--line)",
                  background: "var(--card)",
                  color: "var(--ink)",
                }}
              />
            </label>
          ))}
        </div>
      )}

      {detectEnabled && flagsQuery.isError && (
        <div style={{ fontSize: 12, color: "var(--danger, #c0392b)", marginTop: 10 }}>
          {errorMessage(flagsQuery.error)}
        </div>
      )}

      {detectEnabled && flagsQuery.data && <ModelSummary data={flagsQuery.data} />}

      {detectEnabled && flagsQuery.data && rows.length === 0 && (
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
                  {row.kinds.length > 0 && kind === "all" &&
                    row.kinds.map((k) => (
                      <span key={k} style={CHIP}>
                        {KIND_LABELS[k]}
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
