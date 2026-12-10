// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { renderWithProviders } from "../../test/renderWithProviders";
import { MultisportLegs } from "./MultisportLegs";
import { getActivity } from "../../api/activities";
import type { Activity } from "../../api/types";

vi.mock("../../api/activities");

const SESSION = {
  id: "session_1",
  sport: "multisport",
  child_activity_ids: ["leg_bike", "leg_run"],
} as unknown as Activity;

function leg(id: string, sport: string): Activity {
  return { id, sport, name: `${sport} leg`, moving_time: 3000, distance_km: 40, avg_hr: 132, tss: 120 } as unknown as Activity;
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("MultisportLegs", () => {
  it("lists every leg it managed to load", async () => {
    vi.mocked(getActivity).mockImplementation(async (id: string) =>
      leg(id, id === "leg_bike" ? "bike" : "run"),
    );

    renderWithProviders(<MultisportLegs activity={SESSION} />);

    expect(await screen.findByText("Ride")).toBeInTheDocument();
    expect(screen.getByText("Run")).toBeInTheDocument();
  });

  it("shows a leg whose details failed instead of loading forever", async () => {
    vi.mocked(getActivity).mockImplementation(async (id: string) => {
      if (id === "leg_bike") {
        return leg(id, "bike");
      }
      throw new Error("boom");
    });

    renderWithProviders(<MultisportLegs activity={SESSION} />);

    expect(await screen.findByText(/Couldn't load this leg/i)).toBeInTheDocument();
    expect(screen.queryByText("Loading…")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open it anyway" })).toHaveAttribute("href", "/activities/leg_run");
  });
});
