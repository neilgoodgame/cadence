// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "../../test/renderWithProviders";
import { MultisportStreamChart } from "./MultisportStreamChart";
import { getActivity, getStreams } from "../../api/activities";
import type { Activity, StreamsResponse } from "../../api/types";

vi.mock("../../api/activities");

const SESSION = {
  id: "session_1",
  has_gps: true,
  avg_power: null,
  child_activity_ids: ["leg_bike", "leg_run"],
} as unknown as Activity;

/** What each leg of the session answers with. Anything the charts ask for that is not listed here
 * comes back empty rather than throwing, so a mistake in the fixture shows up as a flat chart. */
function session(legs: Record<string, { sport: string; fields?: Partial<Record<string, (number | null)[]>> }>) {
  vi.mocked(getActivity).mockImplementation(async (id: string) => {
    return { id, sport: legs[id]?.sport ?? "bike", moving_time: 1200, distance_km: 30 } as unknown as Activity;
  });
  vi.mocked(getStreams).mockImplementation(async (id: string) => {
    return {
      object: "streams",
      resolution: "medium",
      fields: { time: [0, 1, 2], heartrate: [130, 131, 132], power: [210, 211, 212], cadence: [80, 80, 80], ...legs[id]?.fields },
    } as StreamsResponse;
  });
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("MultisportStreamChart", () => {
  it("links Edit data to the session's editor, which hands over to the legs", async () => {
    session({ leg_bike: { sport: "bike" }, leg_run: { sport: "run" } });

    renderWithProviders(<MultisportStreamChart activity={SESSION} />);

    // A session is fitted as one piece, so no editor takes the whole session: what this link opens
    // is the page that says so and lists the legs.
    expect(await screen.findByRole("link", { name: "Edit data" })).toHaveAttribute(
      "href",
      "/activities/session_1/edit/heartrate",
    );
  });

  it("offers no edit for a stream with nothing recorded", async () => {
    const user = userEvent.setup();
    const none = { power: [null, null, null] };
    session({ leg_bike: { sport: "swim", fields: none }, leg_run: { sport: "run", fields: none } });

    renderWithProviders(<MultisportStreamChart activity={SESSION} />);

    // Heart rate was recorded, so an edit is worth offering - until you move off it.
    expect(await screen.findAllByRole("img", { name: /leg stream chart/ })).toHaveLength(2);
    expect(screen.getByRole("link", { name: "Edit data" })).toHaveAttribute(
      "href",
      "/activities/session_1/edit/heartrate",
    );

    await user.click(screen.getByRole("button", { name: "Power" }));
    expect(screen.queryByRole("link", { name: "Edit data" })).not.toBeInTheDocument();
  });

  it("says so when a leg's stream never arrives, instead of loading forever", async () => {
    vi.mocked(getActivity).mockImplementation(async (id: string) => {
      if (id === "leg_bike") {
        return { id, sport: "bike", moving_time: 1200, distance_km: 30 } as unknown as Activity;
      }
      throw new Error("boom");
    });
    vi.mocked(getStreams).mockResolvedValue({
      object: "streams",
      resolution: "medium",
      fields: { time: [0, 1, 2], heartrate: [130, 131, 132] },
    });

    renderWithProviders(<MultisportStreamChart activity={SESSION} />);

    expect(await screen.findByText(/Couldn't load every leg's stream/i)).toBeInTheDocument();
    expect(screen.queryByText("Loading streams…")).not.toBeInTheDocument();
  });
});
