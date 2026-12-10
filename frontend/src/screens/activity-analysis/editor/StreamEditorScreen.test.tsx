// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { renderWithProviders } from "../../../test/renderWithProviders";
import { StreamEditorScreen } from "./StreamEditorScreen";
import { getActivity, getStreams } from "../../../api/activities";
import type { Activity, StreamsResponse } from "../../../api/types";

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

beforeEach(() => {
  vi.clearAllMocks();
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
