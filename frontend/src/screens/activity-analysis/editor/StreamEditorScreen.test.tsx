// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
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
    moving_time: 3600,
    distance_km: 42,
    child_activity_ids: [],
    ...overrides,
  } as unknown as Activity;
}

function streams(fields: Partial<Record<string, (number | null)[]>>): StreamsResponse {
  return { object: "streams", resolution: "high", fields: { time: [0, 1, 2], ...fields } };
}

function renderEditor(route: string) {
  return renderWithProviders(<StreamEditorScreen />, { route, path: ROUTE_PATH });
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("StreamEditorScreen", () => {
  it("loads every series at full resolution and says which one is being repaired", async () => {
    vi.mocked(getActivity).mockResolvedValue(activity());
    vi.mocked(getStreams).mockResolvedValue(
      streams({ heartrate: [160, 60, null, 100, 120], power: [250, 251, 252], cadence: [90, 91, 92] }),
    );

    renderEditor("/activities/act_1/edit/power");

    expect(await screen.findByText("Edit power")).toBeInTheDocument();
    expect(screen.getByText("Heart rate")).toBeInTheDocument();
    expect(screen.getByText("Cadence")).toBeInTheDocument();
    expect(screen.getByText(/4 readings · 60–160 bpm/)).toBeInTheDocument();
    expect(screen.getByText("repair target")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Back to Tempo loop/ })).toHaveAttribute(
      "href",
      "/activities/act_1",
    );
    expect(getStreams).toHaveBeenCalledWith("act_1", ["time", "heartrate", "power", "cadence"], "high");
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
    expect(screen.getByRole("link", { name: /Run/ })).toHaveAttribute(
      "href",
      "/activities/act_run/edit/heartrate",
    );
    expect(screen.getByText(/edited one leg at a time/i)).toBeInTheDocument();
    // Nothing is fetched for a session the editor can't touch.
    expect(getStreams).not.toHaveBeenCalled();
  });

  it("names the editor in the athlete's words, not the panel's", async () => {
    vi.mocked(getActivity).mockResolvedValue(activity());
    vi.mocked(getStreams).mockResolvedValue(streams({ heartrate: [160, 60, 100] }));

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
    expect(screen.getByRole("link", { name: /Back to the activity/ })).toHaveAttribute(
      "href",
      "/activities/act_1",
    );
    expect(getActivity).not.toHaveBeenCalled();
    expect(getStreams).not.toHaveBeenCalled();
  });

  it("says so when the activity has no stream for the field being edited", async () => {
    vi.mocked(getActivity).mockResolvedValue(activity({ sport: "swim" }));
    vi.mocked(getStreams).mockResolvedValue(streams({ heartrate: [130, 131, 132], power: [null, null, null] }));

    renderEditor("/activities/act_1/edit/power");

    expect(await screen.findByText(/recorded no power/i)).toBeInTheDocument();
    expect(screen.getByText("Power")).toBeInTheDocument();
  });

  it("reports a failed stream request instead of an empty editor", async () => {
    vi.mocked(getActivity).mockResolvedValue(activity());
    vi.mocked(getStreams).mockRejectedValue(new Error("boom"));

    renderEditor("/activities/act_1/edit/power");

    expect(await screen.findByText(/Couldn't load the stream/i)).toBeInTheDocument();
  });
});
