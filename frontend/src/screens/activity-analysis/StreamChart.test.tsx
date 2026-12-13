// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "../../test/renderWithProviders";
import { StreamChart } from "./StreamChart";
import { getStreams, listStreamPatches } from "../../api/activities";
import type { Activity, StreamPatchSummary } from "../../api/types";

vi.mock("../../api/activities");

const ACTIVITY = { id: "act_1", has_gps: false, avg_power: null } as unknown as Activity;

function patch(overrides: Partial<StreamPatchSummary> = {}): StreamPatchSummary {
  return {
    id: "pat_1",
    field: "heartrate",
    mode: "from_source",
    detected_kind: null,
    exclude_from_hr_metrics: false,
    segments: [[20, 29]],
    created_at: "2026-12-06T10:00:00Z",
    undone_at: null,
    ...overrides,
  };
}

function mockStreams(fields?: Partial<Record<string, (number | null)[]>>) {
  const time = Array.from({ length: 60 }, (_, i) => i);
  vi.mocked(getStreams).mockResolvedValue({
    object: "streams",
    resolution: "medium",
    fields: {
      time,
      heartrate: time.map(() => 130),
      power: time.map(() => 210),
      cadence: time.map(() => 80),
      ...fields,
    },
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  mockStreams();
  vi.mocked(listStreamPatches).mockResolvedValue({ data: [] });
});

describe("StreamChart", () => {
  it("shades the seconds an applied patch rewrote, and only for the stream on screen", async () => {
    const user = userEvent.setup();
    vi.mocked(listStreamPatches).mockResolvedValue({
      data: [patch({ field: "power", mode: "interpolate", segments: [[20, 29]] })],
    });
    // Heart rate is on screen first; the patch sits on the power stream.
    renderWithProviders(<StreamChart activity={ACTIVITY} />);

    await screen.findByRole("img", { name: "Activity stream chart" });
    expect(screen.queryByTestId("repaired-range")).not.toBeInTheDocument();
    expect(screen.queryByText(/Shaded: repaired by a patch/)).not.toBeInTheDocument();

    // Switch to Power: the repaired stretch belongs to this stream now, so it shows, with the
    // legend that says where to review or undo it.
    await user.click(screen.getByRole("button", { name: "Power" }));

    expect(await screen.findAllByTestId("repaired-range")).toHaveLength(1);
    expect(screen.getByText(/Shaded: repaired by a patch/)).toBeInTheDocument();
    // One fetch for all fields - the chart filters locally rather than refetching per metric.
    expect(listStreamPatches).toHaveBeenCalledTimes(1);
    expect(listStreamPatches).toHaveBeenCalledWith("act_1");
  });

  it("shades neither undone patches nor another field's", async () => {
    const user = userEvent.setup();
    vi.mocked(listStreamPatches).mockResolvedValue({
      data: [
        patch({ id: "pat_1", field: "power", segments: [[30, 39]], undone_at: "2026-12-06T11:00:00Z" }),
        patch({ id: "pat_2", field: "power", segments: [[45, 49]] }),
        patch({ id: "pat_3", field: "heartrate", segments: [[10, 19]] }),
      ],
    });
    // Power is on screen; its only *active* patch is pat_2, so exactly one stretch shades.
    renderWithProviders(<StreamChart activity={{ ...ACTIVITY, avg_power: 250 }} />);

    expect(await screen.findAllByTestId("repaired-range")).toHaveLength(1);

    // On heart rate only the (active) heart-rate patch shades - the two power ones do not, and
    // the undone power patch would not even on its own field.
    await user.click(screen.getByRole("button", { name: "Heart Rate" }));

    expect(await screen.findAllByTestId("repaired-range")).toHaveLength(1);
    expect(screen.getByText(/Shaded: repaired by a patch/)).toBeInTheDocument();
  });

  it("links Edit data to the editor for the stream on screen", async () => {
    const user = userEvent.setup();
    renderWithProviders(<StreamChart activity={{ ...ACTIVITY, avg_power: 250 }} />);

    await screen.findByRole("img", { name: "Activity stream chart" });
    // Power is on screen, and power is what the editor would repair.
    expect(screen.getByRole("link", { name: "Edit data" })).toHaveAttribute(
      "href",
      "/activities/act_1/edit/power",
    );

    // Cadence has no repair path, so its editor is the heart-rate one the guide draws on.
    await user.click(screen.getByRole("button", { name: "Cadence" }));
    expect(screen.getByRole("link", { name: "Edit data" })).toHaveAttribute(
      "href",
      "/activities/act_1/edit/heartrate",
    );
  });

  it("offers no edit for a metric with nothing recorded", async () => {
    const user = userEvent.setup();
    // A pool swim, or any activity whose power was never recorded, viewed on the Power tab.
    mockStreams({ power: Array.from({ length: 60 }, () => null) });
    renderWithProviders(<StreamChart activity={{ ...ACTIVITY, avg_power: 250 }} />);

    await screen.findByRole("img", { name: "Activity stream chart" });
    expect(screen.queryByRole("link", { name: "Edit data" })).not.toBeInTheDocument();

    // Heart rate was recorded, so the same chart does have an editor worth opening.
    await user.click(screen.getByRole("button", { name: "Heart Rate" }));
    expect(screen.getByRole("link", { name: "Edit data" })).toHaveAttribute(
      "href",
      "/activities/act_1/edit/heartrate",
    );
  });
});
