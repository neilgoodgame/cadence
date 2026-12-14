// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithProviders } from "../../../test/renderWithProviders";
import { StreamEditorScreen } from "./StreamEditorScreen";
import {
  cleanStream,
  detectStreamFlags,
  getActivity,
  getStreams,
  listStreamPatches,
  proposeStreamRepair,
  unpatchStream,
} from "../../../api/activities";
import type {
  Activity,
  RepairProposal,
  RepairProposalSegment,
  StreamFlags,
  StreamPatchSummary,
  StreamsResponse,
} from "../../../api/types";

vi.mock("../../../api/activities");

const ROUTE_PATH = "/activities/:id/edit/:field";

function activity(overrides: Partial<Activity> = {}): Activity {
  return {
    id: "act_1",
    name: "Tempo loop",
    sport: "bike",
    start_date: "2026-11-27T09:00:00Z",
    moving_time: 4164,
    distance_km: 42,
    child_activity_ids: [],
    ...overrides,
  } as unknown as Activity;
}

/** A second of each series, for 0..length-1, so the panels have something to draw. */
function streams(length = 60): StreamsResponse {
  const time = Array.from({ length }, (_, i) => i);
  return {
    object: "streams",
    resolution: "high",
    fields: { time, heartrate: time.map(() => 130), power: time.map(() => 210), cadence: time.map(() => 84) },
  };
}

function renderEditor(route: string, client?: QueryClient) {
  return renderWithProviders(<StreamEditorScreen />, { route, path: ROUTE_PATH, client });
}

function flags(segments: StreamFlags["segments"]): StreamFlags {
  return {
    field: "heartrate",
    kind: "all",
    segments,
    params: {},
    model: null,
    skipped: [],
  } as unknown as StreamFlags;
}

function patch(segments: [number, number][]): StreamPatchSummary {
  return {
    id: "pat_1",
    field: "heartrate",
    mode: "interpolate",
    detected_kind: null,
    exclude_from_hr_metrics: false,
    segments,
    created_at: "2026-12-01T10:00:00Z",
    undone_at: null,
  };
}

/** A full 69-minute ride for the editor under the pointer. */
function ride() {
  vi.mocked(getActivity).mockResolvedValue(activity({ sport: "run" }));
  vi.mocked(getStreams).mockResolvedValue(streams(4165));
}

/** No background rebuild: the shared write hook only starts watching a job the response names,
 * so this keeps the rebuild poller out of every test here. */
const REBUILDLESS = { threshold_rebuild: "not_needed", threshold_rebuild_job_id: null } as const;

/** The proposal the editor would show for one stretch before any Apply; the same stats ride
 * back to the server in the clean body, which is what makes a stale review a 409. */
function proposalSegment(startT: number, endT: number): RepairProposalSegment {
  return {
    start_t: startT,
    end_t: endT,
    method_used: "interpolate",
    fallback: null,
    anchors: { left: 130, right: 131 },
    t: [],
    original: [],
    proposed: [],
    stats: { mean_delta: -2, max_abs_delta: 7 },
  };
}

function proposal(segments: RepairProposalSegment[]): RepairProposal {
  return { field: "heartrate", method: "auto", model: null, segments };
}

beforeEach(() => {
  vi.clearAllMocks();
  // The editor always asks what has already been patched, to warn about overlaps. Tests that
  // care override this.
  vi.mocked(listStreamPatches).mockResolvedValue({ data: [] });
  // The repair preview is live whenever regions exist and nothing blocks them; without a
  // default answer the auto-mock's undefined resolves as a query error on every test that has
  // regions. Tests making an actual preview override it with a real segment.
  vi.mocked(proposeStreamRepair).mockResolvedValue(proposal([]));
});

describe("StreamEditorScreen", () => {
  it("loads every series at full resolution and stacks all three", async () => {
    vi.mocked(getActivity).mockResolvedValue(activity());
    vi.mocked(getStreams).mockResolvedValue(streams(4165));

    renderEditor("/activities/act_1/edit/power");

    expect(await screen.findByText("Edit power")).toBeInTheDocument();
    expect(screen.getByText("HEART RATE")).toBeInTheDocument();
    expect(screen.getByText("POWER")).toBeInTheDocument();
    expect(screen.getByText("CADENCE")).toBeInTheDocument();
    expect(screen.getByText(/2 × cadence/)).toBeInTheDocument();
    expect(screen.getByText("Window 0:00-69:24")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Ride on/ })).toHaveAttribute("href", "/activities/act_1");
    expect(getStreams).toHaveBeenCalledWith("act_1", ["time", "heartrate", "power", "cadence"], "high");
  });

  it("zooms to the span dragged across the panels", async () => {
    const svgBox = { left: 0, top: 0, width: 960, height: 486, bottom: 0, right: 960, x: 0, y: 0, toJSON: () => ({}) };
    const rect = vi.spyOn(SVGElement.prototype, "getBoundingClientRect").mockReturnValue(svgBox as DOMRect);
    vi.mocked(getActivity).mockResolvedValue(activity());
    vi.mocked(getStreams).mockResolvedValue(streams(4165));

    renderEditor("/activities/act_1/edit/heartrate");

    const chart = await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.pointerDown(chart, { clientX: 400, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerMove(chart, { clientX: 700, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerUp(chart, { clientX: 700, clientY: 100, pointerId: 1, pointerType: "mouse" });

    // The dragged span was roughly 27 minutes to 47 minutes of the ride; what matters is that the
    // window is now that span rather than the whole recording.
    const label = await screen.findByTestId("window-readout");
    expect(label.textContent).not.toBe("Window 0:00-69:24");
    expect(label.textContent).toMatch(/^Window \d+:\d\d-\d+:\d\d$/);
    rect.mockRestore();
  });

  it("adds a region by dragging in Add region mode, and lists it for editing", async () => {
    const svgBox = { left: 0, top: 0, width: 960, height: 486, bottom: 0, right: 960, x: 0, y: 0, toJSON: () => ({}) };
    const rect = vi.spyOn(SVGElement.prototype, "getBoundingClientRect").mockReturnValue(svgBox as DOMRect);
    ride();

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    // The same drag that zoomed in the previous test, now in the other mode.
    fireEvent.click(screen.getByRole("button", { name: "Add region" }));
    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    fireEvent.pointerDown(chart, { clientX: 200, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerMove(chart, { clientX: 400, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerUp(chart, { clientX: 400, clientY: 100, pointerId: 1, pointerType: "mouse" });

    expect(await screen.findByTestId("region-row")).toBeInTheDocument();
    expect(screen.getByText(/added by hand/)).toBeInTheDocument();
    expect(screen.getByTestId("window-readout").textContent).toBe("Window 0:00-69:24");
    rect.mockRestore();
  });

  it("seeds the region list from Detect and keeps hand-drawn edits out of its reach", async () => {
    ride();
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([
        { start_t: 25, end_t: 913, reference_confirmed: true, kinds: ["cadence_lock"], multiplier: 2 },
        { start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null },
      ]),
    );

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    expect(await screen.findByText("2 stretches found")).toBeInTheDocument();
    // Both seeded stretches in the panel; and the editor asked for the merged "all" checks for
    // the field in the URL, with no reference.
    expect(await screen.findAllByTestId("region-row")).toHaveLength(2);
    expect(detectStreamFlags).toHaveBeenCalledWith("act_1", "heartrate", "all", undefined);
    expect(screen.getAllByText("detected")).toHaveLength(2);
  });

  it("warns where a region overlaps an applied patch instead of letting it reach a 409", async () => {
    ride();
    vi.mocked(listStreamPatches).mockResolvedValue({ data: [patch([[100, 200]])] });
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([{ start_t: 150, end_t: 260, reference_confirmed: true, kinds: ["spike"], multiplier: null }]),
    );

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    expect(await screen.findByTestId("region-row")).toBeInTheDocument();
    expect(await screen.findByText(/Overlaps an applied fix \(1:40–3:20\)/)).toBeInTheDocument();
    expect(screen.getByText(/Undo that fix first/)).toBeInTheDocument();
    // The refusal is up-front: a set the deployed server would answer 409 never reaches it, so
    // the editor asks for no preview of it and offers no Apply for it either.
    expect(screen.queryByRole("button", { name: /Apply repair/ })).not.toBeInTheDocument();
    expect(proposeStreamRepair).not.toHaveBeenCalled();
  });

  it("flags regions that run over the 3,600 s per-apply budget", async () => {
    ride();
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([
        { start_t: 0, end_t: 2000, reference_confirmed: true, kinds: ["spike"], multiplier: null },
        { start_t: 2500, end_t: 4500, reference_confirmed: true, kinds: ["spike"], multiplier: null },
      ]),
    );

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    // 3,666 s of regions, both end seconds counted (2,001 + 1,665; the 4,500 s end is clamped
    // to the 4,164 s recording). That is exactly what the server sums against its 3,600 s cap
    // - spans instead would under-count by a second per region. Over budget either way, so the
    // count says so before any Apply exists to be refused.
    expect(await screen.findByTestId("regions-total")).toHaveTextContent("3,666 s of 3,600 s per apply");
    expect(screen.getByText(/will be refused/)).toBeInTheDocument();
    // Same up-front refusal as an overlap: no preview fetch, no Apply, for a set the server's
    // per-apply budget would reject.
    expect(screen.queryByRole("button", { name: /Apply repair/ })).not.toBeInTheDocument();
    expect(proposeStreamRepair).not.toHaveBeenCalled();
  });

  it("previews the marked stretches, applies exactly what it showed, and keeps the result undable", async () => {
    ride();
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
    );
    vi.mocked(proposeStreamRepair).mockResolvedValue(proposal([proposalSegment(931, 949)]));
    vi.mocked(cleanStream).mockResolvedValue({
      patch_id: "pat_7",
      field: "heartrate",
      mode: "interpolate",
      detected_kind: null,
      exclude_from_hr_metrics: false,
      segments: [
        { start_t: 931, end_t: 949, method_used: "interpolate", fallback: null, stats: { mean_delta: -2, max_abs_delta: 7 } },
      ],
      ...REBUILDLESS,
    });
    vi.mocked(unpatchStream).mockResolvedValue({
      patch_id: "pat_1",
      undone_at: "2026-12-11T10:00:00Z",
      ...REBUILDLESS,
    });
    // One read of the patch list, twice: nothing applied at first; the refetch the write
    // triggers answers with the patch it just made, which is what the APPLIED list and the
    // chart's grey shading - and the next conflict check - read from.
    let patchesRead = 0;
    vi.mocked(listStreamPatches).mockImplementation(async () => {
      patchesRead += 1;
      return { data: patchesRead > 1 ? [patch([[931, 949]])] : [] };
    });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    // The preview arrives for the drawn set: the editor asked for a repair proposal over exactly
    // the region on screen, and what it got back is on screen twice - as the stats card and as
    // the dashed line across the heart-rate panel, which is how a bad fill gets caught.
    const preview = await screen.findByTestId("repair-preview");
    expect(preview).toHaveTextContent("Proposed: straight line");
    expect(preview).toHaveTextContent("Nothing has been changed yet.");
    expect(screen.getAllByTestId("preview-line")).toHaveLength(1);
    expect(proposeStreamRepair).toHaveBeenCalledWith("act_1", {
      field: "heartrate",
      segments: [[931, 949]],
      method: "auto",
    });

    fireEvent.click(screen.getByRole("button", { name: "Apply repair (1)" }));

    // The write carries exactly the set on screen, plus the reviewed proposal's stats - which
    // is what makes a stale review a 409 rather than a blind overwrite.
    await waitFor(() =>
      expect(cleanStream).toHaveBeenCalledWith("act_1", {
        field: "heartrate",
        segments: [[931, 949]],
        method: "auto",
        proposal_stats: [{ mean_delta: -2, max_abs_delta: 7 }],
        preview: false,
      }),
    );

    // Applying consumes the marks: 931-949 stops being a drawn region and becomes a patch with
    // its own Undo. The preview goes with it - no stale dashed line over seconds that are now
    // fact - while the grey applied-band takes over (the chart test covers that one).
    const applied = await screen.findByTestId("applied-row");
    expect(applied).toHaveTextContent(/15:31.15:49/);
    expect(screen.queryByTestId("region-row")).not.toBeInTheDocument();
    expect(screen.queryAllByTestId("preview-line")).toHaveLength(0);

    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(confirm).toHaveBeenCalledWith("Undo this repair? The original readings come back.");
    await waitFor(() => expect(unpatchStream).toHaveBeenCalledWith("act_1", "pat_1"));
  });

  it("keeps the marks and says so when the server refuses the write", async () => {
    ride();
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
    );
    vi.mocked(proposeStreamRepair).mockResolvedValue(proposal([proposalSegment(931, 949)]));
    vi.mocked(cleanStream).mockRejectedValue(new Error("the proposal is stale"));

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    await screen.findByTestId("repair-preview");
    fireEvent.click(screen.getByRole("button", { name: "Apply repair (1)" }));

    // A refused write must not eat the work: the regions stay marked and reviewable, and the
    // reason is on screen instead of a vanished list.
    expect(await screen.findByText(/Something went wrong/)).toBeInTheDocument();
    expect(screen.getByTestId("region-row")).toBeInTheDocument();
    expect(screen.queryByTestId("applied-row")).not.toBeInTheDocument();
  });

  it("keeps a region intact while its End box is being typed in, and applies the box on blur", async () => {
    ride();
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
    );

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    const end = await screen.findByLabelText("End for region 15:49");
    // Someone typing 960 into 950 passes through 9, which is before the region's own start.
    // While the box committed on every keystroke, the region died at the "9" and the rest of
    // the typing was spent on a region that no longer existed.
    fireEvent.change(end, { target: { value: "9" } });
    expect(screen.getByTestId("region-row")).toBeInTheDocument();
    expect(screen.getByText("19 s")).toBeInTheDocument();

    fireEvent.change(end, { target: { value: "960" } });
    fireEvent.blur(end);

    // 931-960 now: the whole number that was typed, applied once, on blur.
    expect(await screen.findByText("30 s")).toBeInTheDocument();
    expect(screen.queryByText("19 s")).not.toBeInTheDocument();
  });

  it("keeps focus in the End box when a valid Start value commits on blur", async () => {
    ride();
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
    );

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    await screen.findByTestId("region-row");
    const start = screen.getByLabelText("Start for region 15:31");
    const end = screen.getByLabelText("End for region 15:49");
    // Tab means Start blurs *as* End takes focus. Committing Start then rebuilt every box in
    // the row (a revision bump plus a row key that counted the seconds), which threw away the
    // End box mid-Tab and dropped focus to the page - so typing a start and an end in one go
    // took two clicks. A valid commit must leave a box it did not change alone.
    end.focus();
    fireEvent.change(start, { target: { value: "900" } });
    fireEvent.blur(start);

    expect(screen.getByLabelText("End for region 15:49")).toBe(end); // same box, not a rebuild
    expect(document.activeElement).toBe(end);
    // And the edit landed: 900-949.
    expect(await screen.findByText("50 s")).toBeInTheDocument();
  });

  it("refuses an End typed at or before the Start instead of deleting the region", async () => {
    ride();
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
    );

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    const end = await screen.findByLabelText("End for region 15:49");
    // An End at or before the Start used to mean deletion: the resize reached the reducer, the
    // reducer's normalize read end<=start as a shrink-to-delete, and a mistyped number ate the
    // region without a trace. The row now stays, with the reason where the mistyping happened -
    // deleting a stretch is Remove's job, where it reads as one.
    fireEvent.change(end, { target: { value: "800" } });
    fireEvent.blur(end);

    expect(await screen.findByText(/End must be later than the start - use Remove/)).toBeInTheDocument();
    expect(screen.getByTestId("region-row")).toBeInTheDocument();
    expect(screen.getByText("19 s")).toBeInTheDocument();
    // And the box shows the region's own end second again, not the 800 that was refused.
    expect(screen.getByLabelText("End for region 15:49")).toHaveValue(949);
  });

  it("refuses a Start typed at or after the End, the same way", async () => {
    ride();
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
    );

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    const start = await screen.findByLabelText("Start for region 15:31");
    // Dragged edges clamp and merge, but a typed reversal is not a merge someone meant.
    fireEvent.change(start, { target: { value: "960" } });
    fireEvent.blur(start);

    expect(await screen.findByText(/Start must be earlier than the end - use Remove/)).toBeInTheDocument();
    expect(screen.getByTestId("region-row")).toBeInTheDocument();
    expect(screen.getByText("19 s")).toBeInTheDocument();
    expect(screen.getByLabelText("Start for region 15:31")).toHaveValue(931);
  });

  it("shows the whole second a fractional entry rounds to, not the fraction", async () => {
    ride();
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
    );

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    const end = await screen.findByLabelText("End for region 15:49");
    // 949.4 rounds to 949, which is where the region already ends, so nothing needs writing.
    // The bug was in what stayed visible, not what was written: the box went on showing 949.4,
    // advertising a fraction the region (and the whole-second wire format) cannot have.
    fireEvent.change(end, { target: { value: "949.4" } });
    fireEvent.blur(end);

    expect(await screen.findByTestId("region-row")).toBeInTheDocument();
    expect(screen.getByText("19 s")).toBeInTheDocument();
    expect(screen.getByLabelText("End for region 15:49")).toHaveValue(949);
  });

  it("echoes the clamped second back when a typed entry cannot land where it says", async () => {
    ride();
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([{ start_t: 0, end_t: 4164, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
    );

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    // A region over the whole recording: its edges sit at the two clamp bounds already.
    const start = await screen.findByLabelText("Start for region 0:00");
    // -5 clamps to 0, where the Start already sat. The edit "went through" and changed nothing
    // - the box must not keep advertising -5, which is not a second this activity has.
    fireEvent.change(start, { target: { value: "-5" } });
    fireEvent.blur(start);
    expect(screen.getByLabelText("Start for region 0:00")).toHaveValue(0);
    expect(screen.getByText("4165 s")).toBeInTheDocument();

    const end = screen.getByLabelText("End for region 69:24");
    fireEvent.change(end, { target: { value: "99999" } });
    fireEvent.blur(end);
    expect(screen.getByLabelText("End for region 69:24")).toHaveValue(4164);
    expect(screen.getByText("4165 s")).toBeInTheDocument();
  });

  it("drops the reversal notice when a chart-edge drag changes the stretch instead", async () => {
    // The panel is 960x400 by viewBox, so with a same-sized box a client coordinate is a
    // viewBox one (same trick StackedStreamChart.test.tsx uses; jsdom's default zero box reads
    // as "nowhere to draw" and the chart would ignore every pointer event).
    const box = { left: 0, top: 0, width: 960, height: 400, bottom: 0, right: 960, x: 0, y: 0, toJSON: () => ({}) };
    const rectSpy = vi.spyOn(SVGElement.prototype, "getBoundingClientRect").mockReturnValue(box as unknown as DOMRect);
    ride();
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
    );

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    const end = await screen.findByLabelText("End for region 15:49");
    fireEvent.change(end, { target: { value: "800" } });
    fireEvent.blur(end);
    expect(await screen.findByText(/End must be later than the start/)).toBeInTheDocument();

    // The notice complained about a second pair that no longer exists. The chart is on its full
    // 0-4164 s window here, and a press at x 252 lands in the 16-unit-wide handle band around
    // the region's drawn end edge (x ~250 at 949 s; verified by debug run: off-band presses
    // zoom instead, nothing moves), so the drag reads as "move this end edge" - and releasing
    // at x 270 commits the second under the pointer, ~1036, well past the 6-unit threshold.
    // That is the region changing with no typing involved - the one way a stale notice could
    // otherwise survive under a box that is fine now.
    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    fireEvent.pointerDown(chart, { clientX: 252, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerMove(chart, { clientX: 262, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerUp(chart, { clientX: 270, clientY: 100, pointerId: 1, pointerType: "mouse" });

    // Proof it landed: the row re-headed to a new pair (and says "added by hand" - a resize
    // makes the region manual), the End box rebuilt at the new second...
    expect(await screen.findByTestId("region-row")).toHaveTextContent(/15:31–17:16/);
    expect(screen.getByLabelText("End for region 17:16")).toBeInTheDocument();
    // ...and the reversal notice is gone with the pair it complained about.
    expect(screen.queryByText(/End must be later than the start/)).not.toBeInTheDocument();
    rectSpy.mockRestore();
  });

  // Issue #683: after a write the check that seeded the regions describes a stream that no
  // longer exists, and re-running it - let alone re-seeding from it - is not "checks when
  // asked". Each test below waits a beat after the write before asserting, so the wrong chain
  // (invalidate -> refetch -> re-seed -> second Apply) gets its full chance to fire first.

  function applyWriteMocks() {
    vi.mocked(proposeStreamRepair).mockResolvedValue(proposal([proposalSegment(931, 949)]));
    vi.mocked(cleanStream).mockResolvedValue({
      patch_id: "pat_7",
      field: "heartrate",
      mode: "interpolate",
      detected_kind: null,
      exclude_from_hr_metrics: false,
      segments: [
        { start_t: 931, end_t: 949, method_used: "interpolate", fallback: null, stats: { mean_delta: -2, max_abs_delta: 7 } },
      ],
      ...REBUILDLESS,
    });
    let patchesRead = 0;
    vi.mocked(listStreamPatches).mockImplementation(async () => {
      patchesRead += 1;
      return { data: patchesRead > 1 ? [patch([[931, 949]])] : [] };
    });
  }

  const settle = (ms = 50) => new Promise((resolve) => setTimeout(resolve, ms));

  it("does not re-run detection or re-seed regions after Apply", async () => {
    ride();
    // If a write does re-run the check, it comes back different - it is fitting the model to a
    // stream the repair just changed. Same-object answers would hide the bug behind React Query
    // handing the effect an unchanged data reference.
    vi.mocked(detectStreamFlags)
      .mockResolvedValueOnce(
        flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
      )
      .mockResolvedValue(
        flags([
          { start_t: 25, end_t: 913, reference_confirmed: true, kinds: ["cadence_lock"], multiplier: 2 },
          { start_t: 2000, end_t: 2099, reference_confirmed: false, kinds: ["spike"], multiplier: null },
        ]),
      );
    applyWriteMocks();

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    fireEvent.click(await screen.findByRole("button", { name: "Apply repair (1)" }));
    await screen.findByTestId("applied-row");
    await settle();

    // Apply consumed the marked stretches; nothing may hand them back. And the only detection
    // call is still the user's Detect - the write runs no check of its own, so no model gets
    // refitted on data the repair just invented.
    expect(screen.queryByTestId("region-row")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Apply repair/ })).not.toBeInTheDocument();
    expect(detectStreamFlags).toHaveBeenCalledTimes(1);
    // The summary says what it is: a result from before the write, not a current fact.
    expect(screen.getByText(/before the last write/)).toBeInTheDocument();
  });

  it("seeds regions from an explicit Re-detect after Apply, against the changed stream", async () => {
    ride();
    vi.mocked(detectStreamFlags)
      .mockResolvedValueOnce(
        flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
      )
      .mockResolvedValue(
        flags([
          { start_t: 25, end_t: 913, reference_confirmed: true, kinds: ["cadence_lock"], multiplier: 2 },
          { start_t: 2000, end_t: 2099, reference_confirmed: false, kinds: ["spike"], multiplier: null },
        ]),
      );
    applyWriteMocks();

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    fireEvent.click(await screen.findByRole("button", { name: "Apply repair (1)" }));
    await screen.findByTestId("applied-row");
    await settle();
    expect(screen.queryByTestId("region-row")).not.toBeInTheDocument();

    // The same fresh result becomes legitimate the moment the person asks for a check: Re-detect
    // after the write runs against the stream as it now stands, and seeds what it finds.
    fireEvent.click(screen.getByRole("button", { name: "Re-detect" }));

    expect(await screen.findByText("0:25–15:13")).toBeInTheDocument();
    expect(screen.getByText("33:20–34:59")).toBeInTheDocument();
    await waitFor(() => expect(detectStreamFlags).toHaveBeenCalledTimes(2));
    expect(detectStreamFlags).toHaveBeenLastCalledWith("act_1", "heartrate", "all", undefined);
  });

  it("leaves the marked set alone after an Undo, and runs no detection for it", async () => {
    ride();
    vi.mocked(listStreamPatches).mockResolvedValue({ data: [patch([[1500, 1600]])] });
    vi.mocked(detectStreamFlags)
      .mockResolvedValueOnce(
        flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
      )
      .mockResolvedValue(
        flags([
          { start_t: 25, end_t: 913, reference_confirmed: true, kinds: ["cadence_lock"], multiplier: 2 },
          { start_t: 2000, end_t: 2099, reference_confirmed: false, kinds: ["spike"], multiplier: null },
        ]),
      );
    vi.mocked(unpatchStream).mockResolvedValue({
      patch_id: "pat_1",
      undone_at: "2026-12-11T10:00:00Z",
      ...REBUILDLESS,
    });
    vi.spyOn(window, "confirm").mockReturnValue(true);

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));
    await screen.findByTestId("region-row");

    const undo = await screen.findByRole("button", { name: "Undo" });
    fireEvent.click(undo);
    await waitFor(() => expect(unpatchStream).toHaveBeenCalledWith("act_1", "pat_1"));
    await settle();

    // The undo restored the original values under the marked stretch, but the marks are what
    // the person made, from their own Detect - they stay until Re-detect or Remove changes
    // them. And no second detection ran behind the undo.
    expect(screen.getAllByTestId("region-row")).toHaveLength(1);
    expect(screen.getByText("15:31–15:49")).toBeInTheDocument();
    expect(detectStreamFlags).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/before the last write/)).toBeInTheDocument();
  });

  it("leaves a region drawn by hand after Apply alone", async () => {
    const box = { left: 0, top: 0, width: 960, height: 400, bottom: 0, right: 960, x: 0, y: 0, toJSON: () => ({}) };
    const rectSpy = vi.spyOn(SVGElement.prototype, "getBoundingClientRect").mockReturnValue(box as unknown as DOMRect);
    ride();
    vi.mocked(detectStreamFlags)
      .mockResolvedValueOnce(
        flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
      )
      .mockResolvedValue(
        flags([
          { start_t: 25, end_t: 913, reference_confirmed: true, kinds: ["cadence_lock"], multiplier: 2 },
          { start_t: 2000, end_t: 2099, reference_confirmed: false, kinds: ["spike"], multiplier: null },
        ]),
      );
    applyWriteMocks();

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));
    fireEvent.click(await screen.findByRole("button", { name: "Apply repair (1)" }));
    await screen.findByTestId("applied-row");
    await settle();

    fireEvent.click(screen.getByRole("button", { name: "Add region" }));
    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    // x 500-700 over the full 0-4164 s window: about 2169 s to 3036 s, nowhere near the
    // repaired 931-949 - nothing for a re-seed to merge with, if a re-seed came.
    fireEvent.pointerDown(chart, { clientX: 500, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerMove(chart, { clientX: 600, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerUp(chart, { clientX: 700, clientY: 100, pointerId: 1, pointerType: "mouse" });

    // The one region is the hand-drawn one; nothing re-seeded itself alongside it.
    expect(await screen.findAllByTestId("region-row")).toHaveLength(1);
    expect(screen.getByText(/added by hand/)).toBeInTheDocument();
    expect(screen.queryByText("detected")).not.toBeInTheDocument();
    expect(detectStreamFlags).toHaveBeenCalledTimes(1);
    rectSpy.mockRestore();
  });

  it("re-seeds when a Re-detect confirms the old answer against the changed stream", async () => {
    // The PR-review case: every detectStreamFlags call resolves to the SAME object, so React
    // Query's structural sharing hands the effect a data reference that never changed. A seed
    // guard keyed on that identity reads the honest post-write re-check as already-seeded and
    // swallows it - and after Undo the restored stream means the old answer is the current
    // truth, so there is nothing left to bring the region back.
    ride();
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
    );
    applyWriteMocks();
    vi.mocked(unpatchStream).mockResolvedValue({
      patch_id: "pat_1",
      undone_at: "2026-12-11T10:00:00Z",
      ...REBUILDLESS,
    });
    vi.spyOn(window, "confirm").mockReturnValue(true);

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));
    expect(await screen.findByTestId("region-row")).toHaveTextContent("15:31–15:49");

    fireEvent.click(await screen.findByRole("button", { name: "Apply repair (1)" }));
    await screen.findByTestId("applied-row");
    await settle();

    // Undo restores the original readings under the stretch. It is not a request for a check,
    // so nothing re-runs or re-seeds here.
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(unpatchStream).toHaveBeenCalledWith("act_1", "pat_1"));
    await settle();
    expect(screen.queryByTestId("region-row")).not.toBeInTheDocument();
    expect(screen.getByText(/before the last write/)).toBeInTheDocument();

    // Now the person asks again. The answer is deep-equal to the cached pre-write run, but it
    // was fetched against the restored stream: it must seed, not read as already-seeded.
    fireEvent.click(screen.getByRole("button", { name: "Re-detect" }));

    expect(await screen.findByTestId("region-row")).toHaveTextContent("15:31–15:49");
    expect(detectStreamFlags).toHaveBeenCalledTimes(2);
  });

  it("drops the chart frames a write makes stale, so no view repaints them", async () => {
    // Part 2 of #683, from the staging capture: invalidating the chart keys only marks them
    // stale while the editor is open, and the page's remount then draws that pre-write frame
    // for as long as the refetch takes (4.6 s measured, 13 s behind a slow Undo). The editor's
    // write now CLEARS them instead: seeded here as the activity page's cache would be after
    // an earlier visit, and checked as the page would find it after navigating back.
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const staleChart = streams(4165); // the page's "medium" frame of the pre-repair stream
    const stalePatches = { data: [patch([[2000, 2099]])] }; // its band list, pre-repair too
    client.setQueryData(["activity-streams-chart", "act_1"], staleChart);
    client.setQueryData(["stream-patches", "act_1"], stalePatches);
    ride();
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
    );
    applyWriteMocks();
    vi.mocked(unpatchStream).mockResolvedValue({
      patch_id: "pat_1",
      undone_at: "2026-12-11T10:00:00Z",
      ...REBUILDLESS,
    });
    vi.spyOn(window, "confirm").mockReturnValue(true);

    renderEditor("/activities/act_1/edit/heartrate", client);

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    fireEvent.click(await screen.findByRole("button", { name: "Apply repair (1)" }));
    await screen.findByTestId("applied-row");
    await settle();

    // After Apply: the page-only frames (unwatched while the editor is open) are GONE, not
    // just marked - so navigating back cannot repaint them. The editor's own open reads stay
    // mounted and refetch in place: its series key still holds data (never torn down), and
    // its patch read is a deeper key than the cleared page one.
    expect(client.getQueryData(["activity-streams-chart", "act_1"])).toBeUndefined();
    expect(client.getQueryData(["stream-patches", "act_1"])).toBeUndefined();
    expect(client.getQueryData(["activity-streams-editor", "act_1"])).toBeDefined();

    // Undo clears them again - it moves the data just as much as Apply does, and this is the
    // write the capture measured at 13.5 s with 5-10 s stale reads inside it.
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(unpatchStream).toHaveBeenCalledWith("act_1", "pat_1"));
    await settle();
    expect(client.getQueryData(["activity-streams-chart", "act_1"])).toBeUndefined();
    expect(client.getQueryData(["stream-patches", "act_1"])).toBeUndefined();
  });

  // PR-review follow-up: the clearing pass must not tear the editor down. React Query
  // notifies on a timer, so fast-resolving mocks hide the loading window; these mocks keep
  // the stream (and unpatch) in flight long enough that any unmount-and-remount would show.

  it("survives a slow stream refetch after Apply without losing the session", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(["activity-streams-chart", "act_1"], streams(4165));
    ride();
    vi.mocked(getStreams).mockImplementation(async () => {
      await new Promise((resolve) => setTimeout(resolve, 80));
      return streams(4165);
    });
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
    );
    applyWriteMocks();

    renderEditor("/activities/act_1/edit/heartrate", client);

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    fireEvent.click(await screen.findByRole("button", { name: "Apply repair (1)" }));
    await waitFor(() => expect(cleanStream).toHaveBeenCalled());
    await settle(250); // the 80 ms refetch, twice over: the teardown window must have passed

    // The editor kept its session: detection still on (Re-detect, not Detect issues), the
    // write still marked stale, and Apply consumed the marks WITHOUT handing them back over
    // the seconds it just repaired.
    expect(screen.getByRole("button", { name: "Re-detect" })).toBeInTheDocument();
    expect(screen.getByText(/before the last write/)).toBeInTheDocument();
    expect(screen.queryByTestId("region-row")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Apply repair/ })).not.toBeInTheDocument();
    expect(detectStreamFlags).toHaveBeenCalledTimes(1);
  });

  it("survives a slow stream refetch after Undo with the marked set intact", async () => {
    ride();
    vi.mocked(getStreams).mockImplementation(async () => {
      await new Promise((resolve) => setTimeout(resolve, 80));
      return streams(4165);
    });
    vi.mocked(listStreamPatches).mockResolvedValue({ data: [patch([[1500, 1600]])] });
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
    );
    vi.mocked(unpatchStream).mockImplementation(async () => {
      await new Promise((resolve) => setTimeout(resolve, 80));
      return { patch_id: "pat_1", undone_at: "2026-12-11T10:00:00Z", ...REBUILDLESS };
    });
    vi.spyOn(window, "confirm").mockReturnValue(true);

    renderEditor("/activities/act_1/edit/heartrate");

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));

    const undo = await screen.findByRole("button", { name: "Undo" });
    fireEvent.click(undo);
    await waitFor(() => expect(unpatchStream).toHaveBeenCalledWith("act_1", "pat_1"));
    await settle(250);

    // The marked stretch was the person's, made from their own Detect: the Undo restores
    // values under it, it does not restart the editor session.
    expect(screen.getByRole("button", { name: "Re-detect" })).toBeInTheDocument();
    expect(screen.getByText(/before the last write/)).toBeInTheDocument();
    expect(screen.getAllByTestId("region-row")).toHaveLength(1);
    expect(screen.getByText("15:31–15:49")).toBeInTheDocument();
    expect(detectStreamFlags).toHaveBeenCalledTimes(1);
  });

  it("does not fill the regions from a cached detection the user did not ask for on this visit", async () => {
    // A detection result can still be sitting in the 5-minute query cache from an earlier
    // visit - possibly from BEFORE a write done elsewhere. Opening the editor must not pour
    // it into the regions before anyone asked for a check.
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(["stream-flags", "act_1", "heartrate", "all", undefined, {}], flags([
      { start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null },
    ]));
    ride();
    vi.mocked(detectStreamFlags).mockResolvedValue(
      flags([{ start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null }]),
    );

    renderEditor("/activities/act_1/edit/heartrate", client);

    await screen.findByRole("img", { name: /stacked on one time axis/ });

    // Cached answer visible, but no press, no seed.
    expect(screen.queryByTestId("region-row")).not.toBeInTheDocument();

    // And the same result seeds the moment it is asked for.
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));
    expect(await screen.findByTestId("region-row")).toBeInTheDocument();
  });

  // Leftover from the second PR review: pressing Detect must not paint the SAVED result of an
  // earlier visit while the new check runs (and must not keep it if the check fails). The
  // 150 ms mocks keep the window open; the 40 ms probes catch the flash that fast mocks skip.

  it("does not paint a saved check's stretches while the new check is running", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(["stream-flags", "act_1", "heartrate", "all", undefined, {}], flags([
      { start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null },
    ]));
    ride();
    vi.mocked(detectStreamFlags).mockImplementation(async () => {
      await new Promise((resolve) => setTimeout(resolve, 150));
      return flags([{ start_t: 2000, end_t: 2099, reference_confirmed: false, kinds: ["spike"], multiplier: null }]);
    });

    renderEditor("/activities/act_1/edit/heartrate", client);

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    expect(screen.queryByText("15:31–15:49")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));
    await new Promise((resolve) => setTimeout(resolve, 40));

    // 40 ms in: the check is mid-flight and the saved 15:31-15:49 must not be on the list.
    expect(screen.queryByText("15:31–15:49")).not.toBeInTheDocument();

    // 150 ms in: the fresh answer arrives, and THAT is what shows.
    expect(await screen.findByText("33:20–34:59")).toBeInTheDocument();
  });

  it("keeps the list empty when a re-check on a saved result fails", async () => {
    // The lasting half of the leftover: a flash is ugly, but a FAILED check would leave the old
    // stretches in place indefinitely - possibly predating a repair made since they were found.
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(["stream-flags", "act_1", "heartrate", "all", undefined, {}], flags([
      { start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null },
    ]));
    ride();
    vi.mocked(detectStreamFlags).mockImplementation(async () => {
      await new Promise((resolve) => setTimeout(resolve, 60));
      throw new Error("the check failed");
    });

    renderEditor("/activities/act_1/edit/heartrate", client);

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));
    await settle(250);

    expect(screen.queryByTestId("region-row")).not.toBeInTheDocument();
    expect(detectStreamFlags).toHaveBeenCalledTimes(1);
  });

  it("does not paint a switched detector's saved result either", async () => {
    // Same hole, second flavour: the person ran two detectors earlier, switches to the cached
    // one now, and presses Detect - neither the switch nor the press may fill the list from
    // what was saved before the write that happens to be in that detector's cache.
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(["stream-flags", "act_1", "heartrate", "all", undefined, {}], flags([
      { start_t: 931, end_t: 949, reference_confirmed: false, kinds: ["spike"], multiplier: null },
    ]));
    client.setQueryData(["stream-flags", "act_1", "heartrate", "spike", undefined, {}], flags([
      { start_t: 25, end_t: 913, reference_confirmed: false, kinds: ["spike"], multiplier: null },
    ]));
    ride();
    vi.mocked(detectStreamFlags).mockImplementation(async () => {
      await new Promise((resolve) => setTimeout(resolve, 150));
      return flags([{ start_t: 3000, end_t: 3050, reference_confirmed: false, kinds: ["spike"], multiplier: null }]);
    });

    renderEditor("/activities/act_1/edit/heartrate", client);

    await screen.findByRole("img", { name: /stacked on one time axis/ });
    fireEvent.click(screen.getByRole("button", { name: "Spikes" }));
    expect(screen.queryByText("0:25–15:13")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Detect issues" }));
    await new Promise((resolve) => setTimeout(resolve, 40));
    expect(screen.queryByText("0:25–15:13")).not.toBeInTheDocument();

    expect(await screen.findByText("50:00–50:50")).toBeInTheDocument();
  });

  it("refuses a multisport session and points at each leg instead", async () => {
    vi.mocked(getActivity).mockImplementation(async (id: string) => {
      if (id === "act_1") {
        return activity({ sport: "multisport", child_activity_ids: ["act_bike", "act_run"] });
      }
      if (id === "act_bike") {
        return activity({ id: "act_bike", name: "Bike leg", sport: "bike", moving_time: 3000 });
      }
      return activity({ id: "act_run", name: "Run leg", sport: "run", moving_time: 600 });
    });

    renderEditor("/activities/act_1/edit/heartrate");

    const bike = await screen.findByRole("link", { name: /Ride/ });
    expect(bike).toHaveAttribute("href", "/activities/act_bike/edit/heartrate");
    expect(screen.getByRole("link", { name: /Run/ })).toHaveAttribute("href", "/activities/act_run/edit/heartrate");
    expect(screen.getByText(/edited one leg at a time/i)).toBeInTheDocument();
    // Nothing is fetched for a session the editor cannot touch.
    expect(getStreams).not.toHaveBeenCalled();
  });

  it("names the editor in the athlete's words, not the panel's", async () => {
    vi.mocked(getActivity).mockResolvedValue(activity());
    vi.mocked(getStreams).mockResolvedValue(streams());

    renderEditor("/activities/act_1/edit/heartrate");

    // Not "Edit heartrate", which is what lowercasing the panel label gave - and this is the first
    // title a cadence tab's Edit data link lands on, since cadence has no editor of its own.
    expect(await screen.findByRole("heading", { name: "Edit heart rate" })).toBeInTheDocument();
  });

  it("keeps a way through when a leg's details never arrive", async () => {
    vi.mocked(getActivity).mockImplementation(async (id: string) => {
      if (id === "act_1") {
        return activity({ sport: "multisport", child_activity_ids: ["act_bike", "act_run"] });
      }
      if (id === "act_bike") {
        return activity({ id: "act_bike", name: "Bike leg", sport: "bike", moving_time: 3000 });
      }
      throw new Error("boom");
    });

    renderEditor("/activities/act_1/edit/heartrate");

    expect(await screen.findByText(/Couldn't load this leg/i)).toBeInTheDocument();
    // The leg that failed stays reachable: its own editor refetches it and reports what it finds.
    expect(screen.getByRole("link", { name: /Open it anyway/ })).toHaveAttribute(
      "href",
      "/activities/act_run/edit/heartrate",
    );
    expect(screen.getByRole("link", { name: /Ride/ })).toHaveAttribute("href", "/activities/act_bike/edit/heartrate");
  });

  it("refuses a field with no repair path without fetching anything", async () => {
    renderEditor("/activities/act_1/edit/cadence");

    expect(await screen.findByText("Nothing to edit here")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Back to the activity/ })).toHaveAttribute("href", "/activities/act_1");
    expect(getActivity).not.toHaveBeenCalled();
    expect(getStreams).not.toHaveBeenCalled();
  });

  it("says so when the activity has no stream for the field being edited", async () => {
    vi.mocked(getActivity).mockResolvedValue(activity({ sport: "swim" }));
    vi.mocked(getStreams).mockResolvedValue({
      object: "streams",
      resolution: "high",
      fields: { time: [0, 1, 2], heartrate: [130, 131, 132], power: [null, null, null], cadence: [null, null, null] },
    });

    renderEditor("/activities/act_1/edit/power");

    expect(await screen.findByText(/recorded no power/i)).toBeInTheDocument();
  });

  it("reports a failed stream request instead of an empty chart", async () => {
    vi.mocked(getActivity).mockResolvedValue(activity());
    vi.mocked(getStreams).mockRejectedValue(new Error("boom"));

    renderEditor("/activities/act_1/edit/power");

    expect(await screen.findByText(/Couldn.t load the stream/i)).toBeInTheDocument();
  });
});
