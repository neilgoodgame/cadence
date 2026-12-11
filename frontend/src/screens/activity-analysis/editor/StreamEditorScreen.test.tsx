// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { renderWithProviders } from "../../../test/renderWithProviders";
import { StreamEditorScreen } from "./StreamEditorScreen";
import { detectStreamFlags, getActivity, getStreams, listStreamPatches } from "../../../api/activities";
import type { Activity, StreamFlags, StreamPatchSummary, StreamsResponse } from "../../../api/types";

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

function renderEditor(route: string) {
  return renderWithProviders(<StreamEditorScreen />, { route, path: ROUTE_PATH });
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

beforeEach(() => {
  vi.clearAllMocks();
  // The editor always asks what has already been patched, to warn about overlaps. Tests that
  // care override this.
  vi.mocked(listStreamPatches).mockResolvedValue({ data: [] });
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
