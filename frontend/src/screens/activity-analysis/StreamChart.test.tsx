// @vitest-environment jsdom
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { renderWithProviders } from "../../test/renderWithProviders";
import { StreamChart } from "./StreamChart";
import { getStreams } from "../../api/activities";
import type { Activity, RepairProposalSegment } from "../../api/types";

vi.mock("../../api/activities");

const ACTIVITY = { id: "act_1", has_gps: false, avg_power: null } as unknown as Activity;

const PROPOSAL: RepairProposalSegment = {
  start_t: 20,
  end_t: 29,
  method_used: "interpolate",
  fallback: null,
  anchors: { left: 130, right: 130 },
  t: [20, 21, 22],
  original: [178, 178, 178],
  proposed: [130, 130, 130],
  stats: { mean_delta: -48, max_abs_delta: 48 },
};

function mockStreams() {
  const time = Array.from({ length: 60 }, (_, i) => i);
  vi.mocked(getStreams).mockResolvedValue({
    object: "streams",
    resolution: "medium",
    fields: { time, heartrate: time.map(() => 130), power: time.map(() => null), cadence: time.map(() => 80) },
  });
}

describe("StreamChart", () => {
  it("shades flagged stretches and draws the proposed fill dashed over them", async () => {
    mockStreams();
    renderWithProviders(
      <StreamChart activity={ACTIVITY} flagged={{ heartrate: [[20, 29]] }} proposed={{ heartrate: [PROPOSAL] }} />,
    );

    expect(await screen.findAllByTestId("flagged-range")).toHaveLength(1);
    expect(screen.getAllByTestId("proposed-fill")).toHaveLength(1);
    expect(screen.getByText(/Dashed: proposed replacement/)).toBeInTheDocument();
  });

  it("draws neither when nothing is flagged or proposed", async () => {
    mockStreams();
    renderWithProviders(<StreamChart activity={ACTIVITY} />);

    await screen.findByRole("img", { name: "Activity stream chart" });
    expect(screen.queryByTestId("flagged-range")).not.toBeInTheDocument();
    expect(screen.queryByTestId("proposed-fill")).not.toBeInTheDocument();
  });
});
