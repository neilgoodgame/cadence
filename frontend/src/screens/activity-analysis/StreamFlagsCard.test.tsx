// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "../../test/renderWithProviders";
import { StreamFlagsCard } from "./StreamFlagsCard";
import { followQueuedRebuild } from "./watchThresholdRebuild";
import {
  cleanStream,
  detectStreamFlags,
  listStreamPatches,
  patchStream,
  proposeStreamRepair,
  unpatchStream,
} from "../../api/activities";
import type { PatchStreamParams } from "../../api/activities";
import { ApiError } from "../../api/types";
import type {
  QueuedThresholdRebuild,
  RepairProposal,
  StreamFlags,
  StreamPatchResult,
  StreamPatchSummary,
} from "../../api/types";

const NO_REBUILD: QueuedThresholdRebuild = { threshold_rebuild: "not_needed", threshold_rebuild_job_id: null };

vi.mock("../../api/activities");
vi.mock("./watchThresholdRebuild", () => ({ followQueuedRebuild: vi.fn() }));

const PARAMS = {
  tolerance_bpm: 5,
  lock_min_duration_s: 60,
  tau_s: 45,
  residual_bpm: 15,
  model_min_duration_s: 30,
  window_s: 21,
  n_sigma: 3,
  max_rate_bpm_per_s: 4.5,
  lock_max_gap_s: 10,
  model_max_gap_s: 10,
  spike_adjacent_s: 10,
};

function flags(overrides: Partial<StreamFlags> = {}): StreamFlags {
  return {
    field: "heartrate",
    kind: "contact_loss",
    segments: [{ start_t: 100, end_t: 105, reference_confirmed: true, kinds: ["contact_loss"], multiplier: null }],
    params: PARAMS,
    model: null,
    skipped: [],
    ...overrides,
  };
}

function patchResult(overrides: Partial<StreamPatchResult> = {}): StreamPatchResult & QueuedThresholdRebuild {
  return {
    ...NO_REBUILD,
    patch_id: "pat_1",
    field: "heartrate",
    from_source: "src_reference",
    detected_kind: null,
    segments: [[100, 105]],
    counts: { copied: 6, kept_original: 0, nulled: 0, dropouts_nulled: 0 },
    ...overrides,
  };
}

function proposal(overrides: Partial<RepairProposal> = {}): RepairProposal {
  return {
    field: "heartrate",
    method: "auto",
    model: null,
    segments: [
      {
        start_t: 100,
        end_t: 105,
        method_used: "interpolate",
        fallback: null,
        anchors: { left: 130, right: 134 },
        t: [100, 101, 102, 103, 104, 105],
        original: [178, 178, 178, 178, 178, 178],
        proposed: [131, 131, 132, 133, 133, 134],
        stats: { mean_delta: -46.3, max_abs_delta: 47 },
      },
    ],
    ...overrides,
  };
}

// What the server's patch list holds. A write adds to it and an undo marks it undone, as the
// real endpoints do, so the card's refetch after a write sees the new state.
let serverPatches: StreamPatchSummary[] = [];

function summary(overrides: Partial<StreamPatchSummary> = {}): StreamPatchSummary {
  return {
    id: "pat_1",
    field: "heartrate",
    mode: "from_source",
    detected_kind: null,
    exclude_from_hr_metrics: false,
    segments: [[100, 105]],
    created_at: "2026-12-06T10:00:00Z",
    undone_at: null,
    ...overrides,
  };
}

function fakePatch(params: PatchStreamParams): Promise<StreamPatchResult & QueuedThresholdRebuild> {
  if (!params.preview) serverPatches = [summary()];
  return Promise.resolve(patchResult({ patch_id: params.preview ? null : "pat_1" }));
}

describe("StreamFlagsCard", () => {
  beforeEach(() => {
    serverPatches = [];
    vi.mocked(listStreamPatches).mockImplementation(() => Promise.resolve({ data: serverPatches }));
    vi.mocked(unpatchStream).mockImplementation(() => {
      serverPatches = serverPatches.map((p) => ({ ...p, undone_at: "2026-12-06T11:00:00Z" }));
      return Promise.resolve({ patch_id: "pat_1", undone_at: "2026-12-06T11:00:00Z", ...NO_REBUILD });
    });
  });

  it("detects and lists a flagged segment", async () => {
    const user = userEvent.setup();
    vi.mocked(detectStreamFlags).mockResolvedValue(flags());
    renderWithProviders(
      <StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" referenceSourceId="src_reference" referenceLabel="Tickr" />,
    );

    await user.click(screen.getByRole("button", { name: "Detect issues" }));

    expect(await screen.findByText("t=100–105 (6s)")).toBeInTheDocument();
    expect(detectStreamFlags).toHaveBeenCalledWith("act_1", "heartrate", "contact_loss", "src_reference");
  });

  it("shows a cadence-lock toggle only for heartrate, and passes the chosen kind through", async () => {
    const user = userEvent.setup();
    vi.mocked(detectStreamFlags).mockResolvedValue(flags({ kind: "cadence_lock", segments: [] }));
    renderWithProviders(
      <StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" referenceSourceId="src_reference" referenceLabel="Tickr" />,
    );

    await user.click(screen.getByRole("button", { name: "Cadence lock" }));
    await user.click(screen.getByRole("button", { name: "Detect issues" }));

    expect(await screen.findByText("No issues detected.")).toBeInTheDocument();
    expect(detectStreamFlags).toHaveBeenCalledWith("act_1", "heartrate", "cadence_lock", "src_reference");
  });

  it("marks an unconfirmed cadence-lock segment as such", async () => {
    const user = userEvent.setup();
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags({
        kind: "cadence_lock",
        segments: [{ start_t: 10, end_t: 69, reference_confirmed: false, kinds: ["cadence_lock"], multiplier: 2 }],
      }),
    );
    renderWithProviders(
      <StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" referenceSourceId="src_reference" referenceLabel="Tickr" />,
    );

    await user.click(screen.getByRole("button", { name: "Cadence lock" }));
    await user.click(screen.getByRole("button", { name: "Detect issues" }));

    expect(await screen.findByText("unconfirmed - no reference corroboration")).toBeInTheDocument();
    expect(screen.getByText("HR ≈ cadence × 2")).toBeInTheDocument();
  });

  it("without a reference, defaults to all checks, lists each segment's kinds and offers no patch", async () => {
    const user = userEvent.setup();
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags({
        kind: "all",
        segments: [
          { start_t: 30, end_t: 899, reference_confirmed: false, kinds: ["cadence_lock", "spike"], multiplier: 2 },
        ],
        model: {
          a: 62,
          b: 0.24,
          c: 0.1,
          tau_s: 45,
          r2: 0.4,
          rmse_bpm: 3.2,
          n_samples: 3000,
          fit_source: "activity",
        },
      }),
    );
    renderWithProviders(<StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" />);

    expect(screen.queryByRole("button", { name: "Contact loss" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Detect issues" }));

    expect(await screen.findByText("t=30–899 (870s)")).toBeInTheDocument();
    expect(detectStreamFlags).toHaveBeenCalledWith("act_1", "heartrate", "all", undefined);
    expect(screen.getByText("Cadence lock", { selector: "span" })).toBeInTheDocument();
    expect(screen.getByText("Spikes", { selector: "span" })).toBeInTheDocument();
    expect(screen.getByText(/fitted on this activity/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Patch from/ })).not.toBeInTheDocument();
  });

  it("says when the HR vs power check was skipped", async () => {
    const user = userEvent.setup();
    vi.mocked(detectStreamFlags).mockResolvedValue(flags({ kind: "all", segments: [], skipped: ["hr_model"] }));
    renderWithProviders(<StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" />);

    await user.click(screen.getByRole("button", { name: "Detect issues" }));

    expect(await screen.findByText(/HR vs power check skipped/)).toBeInTheDocument();
  });

  it("passes threshold overrides through to detection", async () => {
    const user = userEvent.setup();
    vi.mocked(detectStreamFlags).mockResolvedValue(flags({ kind: "cadence_lock", segments: [] }));
    renderWithProviders(<StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" />);

    await user.click(screen.getByRole("button", { name: "Cadence lock" }));
    await user.click(screen.getByRole("button", { name: "Thresholds" }));
    await user.type(screen.getByLabelText("Lock min length (s)"), "30");
    await user.click(screen.getByRole("button", { name: "Detect issues" }));

    await waitFor(() =>
      expect(detectStreamFlags).toHaveBeenCalledWith("act_1", "heartrate", "cadence_lock", undefined, {
        lock_min_duration_s: 30,
      }),
    );
  });

  it("sends a typed threshold only on Re-detect, and only for kinds that show it", async () => {
    const user = userEvent.setup();
    vi.mocked(detectStreamFlags).mockClear();
    vi.mocked(detectStreamFlags).mockResolvedValue(flags({ kind: "cadence_lock", segments: [] }));
    renderWithProviders(<StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" />);

    await user.click(screen.getByRole("button", { name: "Cadence lock" }));
    await user.click(screen.getByRole("button", { name: "Detect issues" }));
    await screen.findByText("No issues detected.");
    await user.click(screen.getByRole("button", { name: "Thresholds" }));
    await user.type(screen.getByLabelText("Lock min length (s)"), "120");

    expect(detectStreamFlags).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: "Re-detect" }));
    await waitFor(() => expect(detectStreamFlags).toHaveBeenCalledTimes(2));
    expect(detectStreamFlags).toHaveBeenLastCalledWith("act_1", "heartrate", "cadence_lock", undefined, {
      lock_min_duration_s: 120,
    });

    await user.click(screen.getByRole("button", { name: "Spikes" }));
    await waitFor(() => expect(detectStreamFlags).toHaveBeenLastCalledWith("act_1", "heartrate", "spike", undefined));
  });

  it("says when the cadence lock check was skipped", async () => {
    const user = userEvent.setup();
    vi.mocked(detectStreamFlags).mockResolvedValue(flags({ kind: "all", segments: [], skipped: ["cadence_lock"] }));
    renderWithProviders(<StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" />);

    await user.click(screen.getByRole("button", { name: "Detect issues" }));

    expect(await screen.findByText(/Cadence lock check skipped/)).toBeInTheDocument();
  });

  it("offers only spike and contact-loss checks for power", () => {
    renderWithProviders(<StreamFlagsCard activityId="act_1" athleteId="usr_1" field="power" />);

    expect(screen.getByRole("button", { name: "Spikes" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cadence lock" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "HR vs power" })).not.toBeInTheDocument();
  });

  it("previews then applies a patch, replacing the button with Patched + Undo", async () => {
    const user = userEvent.setup();
    vi.mocked(detectStreamFlags).mockResolvedValue(flags());
    vi.mocked(patchStream).mockImplementation((_id, params) => fakePatch(params));
    renderWithProviders(
      <StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" referenceSourceId="src_reference" referenceLabel="Tickr" />,
    );
    await user.click(screen.getByRole("button", { name: "Detect issues" }));
    await screen.findByText("t=100–105 (6s)");

    await user.click(screen.getByRole("button", { name: "Patch from Tickr" }));

    expect(await screen.findByText("copied 6, nulled 0")).toBeInTheDocument();
    expect(patchStream).toHaveBeenCalledWith("act_1", {
      field: "heartrate",
      from_source: "src_reference",
      segments: [[100, 105]],
      preview: true,
    });

    await user.click(screen.getByRole("button", { name: "Apply patch" }));

    expect(patchStream).toHaveBeenCalledWith("act_1", {
      field: "heartrate",
      from_source: "src_reference",
      segments: [[100, 105]],
      preview: false,
    });
    expect(await screen.findByText("Patched ✓")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Undo" })).toBeInTheDocument();
    // Issue #652: the applied patch's queued rebuild is followed, for this athlete.
    expect(followQueuedRebuild).toHaveBeenCalledWith(
      expect.anything(),
      "usr_1",
      expect.objectContaining({ patch_id: "pat_1" }),
    );
  });

  it("keeps showing Patched + Undo once the fix makes the segment stop being re-detected", async () => {
    // Regression test: a live browser run caught this - invalidateAfterWrite refetches
    // detectStreamFlags after a successful patch, and a *real* backend correctly stops
    // flagging a run it just fixed. If the rendered rows were taken directly from the query
    // result instead of a session-tracked applied-patches map, the segment (and its Undo
    // button) would silently vanish the instant the patch worked - exactly backwards, since
    // that's the one moment an athlete most plausibly wants Undo available. A static mock
    // response (as the other tests here use) can't catch this; this one changes what the mock
    // returns on the second call, the way a real backend would.
    const user = userEvent.setup();
    vi.mocked(detectStreamFlags)
      .mockResolvedValueOnce(flags())
      .mockResolvedValueOnce(flags({ segments: [] }));
    vi.mocked(patchStream).mockImplementation((_id, params) => fakePatch(params));
    renderWithProviders(
      <StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" referenceSourceId="src_reference" referenceLabel="Tickr" />,
    );
    await user.click(screen.getByRole("button", { name: "Detect issues" }));
    await screen.findByText("t=100–105 (6s)");
    await user.click(screen.getByRole("button", { name: "Patch from Tickr" }));
    await screen.findByText("copied 6, nulled 0");

    await user.click(screen.getByRole("button", { name: "Apply patch" }));

    await waitFor(() => expect(detectStreamFlags).toHaveBeenCalledTimes(2));
    expect(await screen.findByText("Patched ✓")).toBeInTheDocument();
    expect(screen.getByText("t=100–105 (6s)")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Undo" })).toBeInTheDocument();
    expect(screen.queryByText("No issues detected.")).not.toBeInTheDocument();
  });

  it("undoes an applied patch after confirmation", async () => {
    const user = userEvent.setup();
    vi.spyOn(window, "confirm").mockReturnValue(true);
    vi.mocked(detectStreamFlags).mockResolvedValue(flags());
    vi.mocked(patchStream).mockImplementation((_id, params) => fakePatch(params));
    renderWithProviders(
      <StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" referenceSourceId="src_reference" referenceLabel="Tickr" />,
    );
    await user.click(screen.getByRole("button", { name: "Detect issues" }));
    await screen.findByText("t=100–105 (6s)");
    await user.click(screen.getByRole("button", { name: "Patch from Tickr" }));
    await screen.findByText("copied 6, nulled 0");
    await user.click(screen.getByRole("button", { name: "Apply patch" }));
    await screen.findByText("Patched ✓");

    await user.click(screen.getByRole("button", { name: "Undo" }));

    expect(window.confirm).toHaveBeenCalledWith("Undo this patch? This restores the original values.");
    await waitFor(() => expect(unpatchStream).toHaveBeenCalledWith("act_1", "pat_1"));
    expect(await screen.findByRole("button", { name: "Patch from Tickr" })).toBeInTheDocument();
  });

  it("reports flagged segments up via onSegmentsChange", async () => {
    const user = userEvent.setup();
    const onSegmentsChange = vi.fn();
    vi.mocked(detectStreamFlags).mockResolvedValue(flags());
    renderWithProviders(
      <StreamFlagsCard
        activityId="act_1"
        athleteId="usr_1"
        field="heartrate"
        referenceSourceId="src_reference"
        referenceLabel="Tickr"
        onSegmentsChange={onSegmentsChange}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Detect issues" }));

    await waitFor(() => expect(onSegmentsChange).toHaveBeenCalledWith([[100, 105]]));
  });

  it("proposes a fix for a segment, shows what it would do and reports it up, without writing anything", async () => {
    const user = userEvent.setup();
    const onProposalChange = vi.fn();
    vi.mocked(detectStreamFlags).mockResolvedValue(flags());
    vi.mocked(proposeStreamRepair).mockResolvedValue(proposal());
    renderWithProviders(
      <StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" onProposalChange={onProposalChange} />,
    );
    await user.click(screen.getByRole("button", { name: "Detect issues" }));

    await user.click(await screen.findByRole("button", { name: "Propose fix" }));

    expect(await screen.findByText("Matched to 130 → 134 bpm")).toBeInTheDocument();
    expect(screen.getByText(/Changes the existing values by -46.3 bpm on average, at most 47 bpm/)).toBeInTheDocument();
    expect(screen.getByText("Nothing has been changed yet.")).toBeInTheDocument();
    expect(proposeStreamRepair).toHaveBeenCalledWith("act_1", {
      field: "heartrate",
      segments: [[100, 105]],
      method: "auto",
    });
    await waitFor(() => expect(onProposalChange).toHaveBeenLastCalledWith(proposal().segments));
    expect(patchStream).not.toHaveBeenCalled();
  });

  it("asks again when the fill method changes, and clears the overlay on Close", async () => {
    const user = userEvent.setup();
    const onProposalChange = vi.fn();
    vi.mocked(detectStreamFlags).mockResolvedValue(flags());
    vi.mocked(proposeStreamRepair).mockResolvedValue(proposal());
    renderWithProviders(
      <StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" onProposalChange={onProposalChange} />,
    );
    await user.click(screen.getByRole("button", { name: "Detect issues" }));
    await user.click(await screen.findByRole("button", { name: "Propose fix" }));
    await screen.findByText("Nothing has been changed yet.");

    await user.selectOptions(screen.getByRole("combobox"), "interpolate");

    await waitFor(() =>
      expect(proposeStreamRepair).toHaveBeenLastCalledWith("act_1", {
        field: "heartrate",
        segments: [[100, 105]],
        method: "interpolate",
      }),
    );
    await user.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => expect(onProposalChange).toHaveBeenLastCalledWith([]));
    expect(screen.getByRole("button", { name: "Propose fix" })).toBeInTheDocument();
  });

  it("says why a fill fell back to a straight line, and offers the power model for heart rate only", async () => {
    const user = userEvent.setup();
    vi.mocked(detectStreamFlags).mockResolvedValue(flags());
    vi.mocked(proposeStreamRepair).mockResolvedValue(
      proposal({
        segments: [{ ...proposal().segments[0], fallback: "no_power", anchors: { left: null, right: 134 } }],
      }),
    );
    renderWithProviders(<StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" />);
    await user.click(screen.getByRole("button", { name: "Detect issues" }));
    await user.click(await screen.findByRole("button", { name: "Propose fix" }));

    expect(await screen.findByText(/no power stream, so interpolated instead/)).toBeInTheDocument();
    expect(screen.getByText("Matched to start of stream → 134 bpm")).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "From power model" })).toBeInTheDocument();
  });

  it("does not offer the power model when fixing power", async () => {
    const user = userEvent.setup();
    vi.mocked(detectStreamFlags).mockResolvedValue(flags({ field: "power", kind: "spike" }));
    vi.mocked(proposeStreamRepair).mockResolvedValue(proposal({ field: "power" }));
    renderWithProviders(<StreamFlagsCard activityId="act_1" athleteId="usr_1" field="power" />);
    await user.click(screen.getByRole("button", { name: "Detect issues" }));
    await user.click(await screen.findByRole("button", { name: "Propose fix" }));

    await screen.findByText("Nothing has been changed yet.");
    expect(screen.queryByRole("option", { name: "From power model" })).not.toBeInTheDocument();
    expect(screen.getByText(/Changes the existing values by .* W on average/)).toBeInTheDocument();
  });

  it("applies the proposal on screen, sending the stats it reviewed, and shows it as repaired with Undo", async () => {
    const user = userEvent.setup();
    vi.mocked(detectStreamFlags).mockResolvedValue(flags());
    vi.mocked(proposeStreamRepair).mockResolvedValue(proposal());
    vi.mocked(cleanStream).mockImplementation(() => {
      serverPatches = [summary({ mode: "interpolate" })];
      return Promise.resolve({
        patch_id: "pat_1",
        field: "heartrate",
        mode: "interpolate",
        detected_kind: null,
        exclude_from_hr_metrics: false,
        segments: [],
        ...NO_REBUILD,
      });
    });
    renderWithProviders(<StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" />);
    await user.click(screen.getByRole("button", { name: "Detect issues" }));
    await user.click(await screen.findByRole("button", { name: "Propose fix" }));
    await screen.findByText("Nothing has been changed yet.");

    await user.click(screen.getByRole("button", { name: "Apply" }));

    expect(cleanStream).toHaveBeenCalledWith("act_1", {
      field: "heartrate",
      segments: [[100, 105]],
      method: "auto",
      proposal_stats: [{ mean_delta: -46.3, max_abs_delta: 47 }],
      preview: false,
    });
    expect(await screen.findByText("Repaired (straight line) ✓")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Undo" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Propose fix" })).not.toBeInTheDocument();
  });

  it("shows why Apply was refused, and leaves the proposal open to try again", async () => {
    const user = userEvent.setup();
    vi.mocked(detectStreamFlags).mockResolvedValue(flags());
    vi.mocked(proposeStreamRepair).mockResolvedValue(proposal());
    vi.mocked(cleanStream).mockRejectedValue(
      new ApiError(409, {
        error: {
          type: "conflict",
          code: "conflict",
          message: "The data changed since this proposal was made - propose again before applying.",
          param: null,
        },
      }),
    );
    renderWithProviders(<StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" />);
    await user.click(screen.getByRole("button", { name: "Detect issues" }));
    await user.click(await screen.findByRole("button", { name: "Propose fix" }));
    await screen.findByText("Nothing has been changed yet.");

    await user.click(screen.getByRole("button", { name: "Apply" }));

    expect(await screen.findByText(/The data changed since this proposal was made/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Apply" })).toBeInTheDocument();
  });

  it("lists patches already applied before the user does anything, and undoes one by id", async () => {
    const user = userEvent.setup();
    vi.spyOn(window, "confirm").mockReturnValue(true);
    serverPatches = [summary({ id: "pat_9", mode: "model", segments: [[300, 400]] })];
    renderWithProviders(<StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" />);

    expect(await screen.findByText("t=300–400 (101s)")).toBeInTheDocument();
    expect(screen.getByText("Repaired (power model) ✓")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Undo" }));

    await waitFor(() => expect(unpatchStream).toHaveBeenCalledWith("act_1", "pat_9"));
    await waitFor(() => expect(screen.queryByText("t=300–400 (101s)")).not.toBeInTheDocument());
  });

  it("ignores patches that were undone or belong to another field", async () => {
    serverPatches = [
      summary({ id: "pat_2", undone_at: "2026-12-06T09:00:00Z" }),
      summary({ id: "pat_3", field: "power", segments: [[10, 20]] }),
    ];
    renderWithProviders(<StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" />);

    await waitFor(() => expect(listStreamPatches).toHaveBeenCalledWith("act_1", "heartrate"));
    expect(screen.queryByRole("button", { name: "Undo" })).not.toBeInTheDocument();
  });

  it("sends exclude_from_hr_metrics when the box is ticked, and says so once applied", async () => {
    const user = userEvent.setup();
    vi.mocked(detectStreamFlags).mockResolvedValue(flags());
    vi.mocked(proposeStreamRepair).mockResolvedValue(proposal());
    vi.mocked(cleanStream).mockImplementation(() => {
      serverPatches = [summary({ mode: "interpolate", exclude_from_hr_metrics: true })];
      return Promise.resolve({
        patch_id: "pat_1",
        field: "heartrate",
        mode: "interpolate",
        detected_kind: null,
        exclude_from_hr_metrics: true,
        segments: [],
        ...NO_REBUILD,
      });
    });
    renderWithProviders(<StreamFlagsCard activityId="act_1" athleteId="usr_1" field="heartrate" />);
    await user.click(screen.getByRole("button", { name: "Detect issues" }));
    await user.click(await screen.findByRole("button", { name: "Propose fix" }));
    await screen.findByText("Nothing has been changed yet.");

    await user.click(screen.getByRole("checkbox", { name: "Exclude from HR metrics" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));

    expect(cleanStream).toHaveBeenCalledWith(
      "act_1",
      expect.objectContaining({ exclude_from_hr_metrics: true, preview: false }),
    );
    expect(await screen.findByText(/Repaired \(straight line\) ✓ · kept out of HR stats/)).toBeInTheDocument();
  });

  it("does not offer the HR exclusion when fixing power", async () => {
    const user = userEvent.setup();
    vi.mocked(detectStreamFlags).mockResolvedValue(flags({ field: "power", kind: "spike" }));
    vi.mocked(proposeStreamRepair).mockResolvedValue(proposal({ field: "power" }));
    renderWithProviders(<StreamFlagsCard activityId="act_1" athleteId="usr_1" field="power" />);
    await user.click(screen.getByRole("button", { name: "Detect issues" }));
    await user.click(await screen.findByRole("button", { name: "Propose fix" }));

    await screen.findByText("Nothing has been changed yet.");
    expect(screen.queryByRole("checkbox", { name: "Exclude from HR metrics" })).not.toBeInTheDocument();
  });
});
