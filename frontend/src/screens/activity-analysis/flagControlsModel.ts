import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { detectStreamFlags } from "../../api/activities";
import type { StreamComparisonField, StreamFlagDetector, StreamFlagKind, StreamFlagParams, StreamFlags } from "../../api/types";

/** The state and request half of the detection controls - the other half of issue #671 PR 3's
 * split, kept out of the component file so Fast Refresh stays happy, and because the rules here
 * (which kinds exist, which thresholds a kind shows, what gets sent) deserve testing without a
 * DOM. Behaviour copied verbatim from StreamFlagsCard. */

const KIND_LABELS: Record<StreamFlagKind, string> = {
  all: "All checks",
  contact_loss: "Contact loss",
  cadence_lock: "Cadence lock",
  hr_model: "HR vs power",
  spike: "Spikes",
};

export function kindLabel(kind: StreamFlagKind): string {
  return KIND_LABELS[kind];
}

/** Which kinds make sense for a field. contact_loss on heartrate/cadence only ever confirms
 * against a reference, so it's offered there only when one is given. */
export function kindsFor(field: StreamComparisonField, hasReference: boolean): StreamFlagKind[] {
  if (field === "heartrate") {
    return hasReference
      ? ["contact_loss", "cadence_lock", "hr_model", "spike", "all"]
      : ["all", "cadence_lock", "hr_model", "spike"];
  }
  if (field === "power") return hasReference ? ["contact_loss", "spike", "all"] : ["all", "spike", "contact_loss"];
  return ["contact_loss"];
}

/** Threshold inputs, shown for the kinds that use them. */
export interface ThresholdSpec {
  key: keyof StreamFlagParams;
  label: string;
  step: number;
  kinds: StreamFlagDetector[];
  heartrateOnly?: boolean;
  allOnly?: boolean;
}

export const THRESHOLDS: ThresholdSpec[] = [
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

export interface FlagControlsModel {
  field: StreamComparisonField;
  kind: StreamFlagKind;
  kindOptions: StreamFlagKind[];
  setKind: (kind: StreamFlagKind) => void;
  showThresholds: boolean;
  toggleThresholds: () => void;
  thresholds: Partial<StreamFlagParams>;
  setThreshold: (key: keyof StreamFlagParams, value: number | undefined) => void;
  visibleThresholds: ThresholdSpec[];
  detectEnabled: boolean;
  detecting: boolean;
  isError: boolean;
  error: unknown;
  data: StreamFlags | undefined;
  defaults: StreamFlagParams | undefined;
  /** First press commits the typed thresholds and turns detection on; a later press with nothing
   * changed refetches the same query (a "check again", not a cache hit). */
  detect: () => void;
  /** True from a stream write on this field until the next Detect / Re-detect or detector
   * change: what `data` describes is a stream that no longer exists (issue #683). The editor's
   * region list stops trusting it, and its summary says so, until a check is actually re-run. */
  checksStale: boolean;
  markChecksStale: () => void;
  /** When `data` was last fetched (React Query's own marker; advances on every successful
   * fetch, even one whose answer was deep-equal and kept its object identity). Together with
   * checksStale it lets the editor tell a re-run's fresh answer from the cache it was
   * replaced by - data identity cannot tell them apart (issue #683 review). */
  dataUpdatedAt: number;
}

export function useFlagControls(
  activityId: string,
  field: StreamComparisonField,
  reference?: string,
  ready = true,
): FlagControlsModel {
  const kindOptions = kindsFor(field, reference != null);
  const [kindState, setKindState] = useState<StreamFlagKind>(kindOptions[0]);
  const [detectEnabled, setDetectEnabled] = useState(false);
  const [showThresholds, setShowThresholds] = useState(false);
  const [thresholds, setThresholds] = useState<Partial<StreamFlagParams>>({});
  // What detection actually runs with: the typed thresholds, taken on Detect / Re-detect, so a
  // half-typed number is never sent.
  const [applied, setApplied] = useState<Partial<StreamFlagParams>>({});
  // Issue #683: a detection is a check on request. A write must not hand the editor a re-run it
  // never asked for - the editorWriteKeys carve-out stops the invalidate-triggered one - and
  // this flag covers the paths a key list cannot (a window-focus or reconnect refetch landing
  // after the write): while it is set, neither the seed effect nor the summary trusts the cache.
  const [checksStale, setChecksStale] = useState(false);

  const detectors = activeDetectors(kindState, field);
  const visibleThresholds = THRESHOLDS.filter(
    (t) =>
      t.kinds.some((k) => detectors.includes(k)) &&
      !(t.heartrateOnly && field !== "heartrate") &&
      !(t.allOnly && kindState !== "all"),
  );
  // Only the inputs shown for this kind are sent.
  const visibleOnly = (values: Partial<StreamFlagParams>): Partial<StreamFlagParams> =>
    Object.fromEntries(visibleThresholds.filter((t) => t.key in values).map((t) => [t.key, values[t.key]]));
  const sent = visibleOnly(applied);

  const flagsQuery = useQuery({
    queryKey: ["stream-flags", activityId, field, kindState, reference, sent],
    queryFn: () =>
      Object.keys(sent).length > 0
        ? detectStreamFlags(activityId, field, kindState, reference, sent)
        : detectStreamFlags(activityId, field, kindState, reference),
    enabled: detectEnabled && ready,
    // Checks run on request; a tab-switch or a reconnect is not a request. Defaults elsewhere
    // keep refetching content on focus - this query is a run, not content (issue #683).
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });

  function detect() {
    const unchanged = JSON.stringify(visibleOnly(thresholds)) === JSON.stringify(sent);
    // Any press is a fresh check against the stream as it now stands, stale flag gone with it.
    setChecksStale(false);
    setApplied(thresholds);
    if (!detectEnabled) {
      setDetectEnabled(true);
    } else if (unchanged) {
      void flagsQuery.refetch();
    }
  }

  return {
    field,
    kind: kindState,
    kindOptions,
    // Changing detector is another check-on-request: the fresh run it triggers seeds again, so
    // it clears the stale flag the same way a Detect press does.
    setKind: (kind: StreamFlagKind) => {
      setChecksStale(false);
      setKindState(kind);
    },
    showThresholds,
    toggleThresholds: () => setShowThresholds((v) => !v),
    thresholds,
    setThreshold: (key, value) =>
      setThresholds((prev) => {
        const next = { ...prev };
        if (value === undefined) {
          delete next[key];
        } else {
          next[key] = value;
        }
        return next;
      }),
    visibleThresholds,
    detectEnabled,
    detecting: flagsQuery.isFetching,
    isError: flagsQuery.isError,
    error: flagsQuery.error,
    data: flagsQuery.data,
    defaults: flagsQuery.data?.params,
    detect,
    checksStale,
    markChecksStale: () => setChecksStale(true),
    dataUpdatedAt: flagsQuery.dataUpdatedAt,
  };
}
