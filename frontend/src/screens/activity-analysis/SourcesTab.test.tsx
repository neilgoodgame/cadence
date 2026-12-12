// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { renderWithProviders } from "../../test/renderWithProviders";
import { SourcesTab } from "./SourcesTab";
import { listActivitySources } from "../../api/activities";
import type { Activity, ActivitySourceSummary } from "../../api/types";

vi.mock("../../api/activities");

function activity(overrides: Partial<Activity> = {}): Activity {
  return {
    id: "act_1",
    athlete_id: "usr_1",
    avg_hr: 142,
    avg_power: 250,
    has_gps: false,
    ...overrides,
  } as unknown as Activity;
}

function source(overrides: Partial<ActivitySourceSummary> = {}): ActivitySourceSummary {
  return {
    id: "src_2",
    label: "Tickr X",
    device: "Tickr X",
    sensor_kind: "heartrate",
    origin: "attached",
    source_kind: "hrm",
    created_at: "2026-12-06T10:00:00Z",
    is_primary: false,
    ...overrides,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(listActivitySources).mockResolvedValue([]);
});

describe("SourcesTab", () => {
  it("links both streams to the editor when both were recorded", async () => {
    renderWithProviders(<SourcesTab activity={activity()} />);

    expect(await screen.findByRole("link", { name: /Edit heart rate data/ })).toHaveAttribute(
      "href",
      "/activities/act_1/edit/heartrate",
    );
    expect(screen.getByRole("link", { name: /Edit power data/ })).toHaveAttribute("href", "/activities/act_1/edit/power");
    // The repair story points at the editor now; nothing here offers to run one inline.
    expect(screen.queryByRole("button", { name: "Propose fix" })).not.toBeInTheDocument();
  });

  it("offers no editor link for streams the activity never recorded", async () => {
    renderWithProviders(<SourcesTab activity={activity({ avg_hr: null, avg_power: null })} />);

    // A link whose landing is "this activity recorded no power" is two clicks to nowhere.
    expect(await screen.findByText(/No alternate sensor streams stored/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Edit .* data/ })).not.toBeInTheDocument();
  });

  it("links only the stream that was recorded", async () => {
    renderWithProviders(<SourcesTab activity={activity({ avg_hr: null })} />);

    const power = await screen.findByRole("link", { name: /Edit power data/ });
    expect(power).toHaveAttribute("href", "/activities/act_1/edit/power");
    expect(screen.queryByRole("link", { name: /Edit heart rate data/ })).not.toBeInTheDocument();
  });

  it("keeps the source picker beside the editor entry when a second stream is attached", async () => {
    vi.mocked(listActivitySources).mockResolvedValue([source({ sensor_kind: "power" })]);
    renderWithProviders(<SourcesTab activity={activity()} />);

    // The per-field source selector and comparison entry (issue #503) still work for athletes
    // with a second recording...
    expect(await screen.findByRole("radio", { name: "Make Tickr X the primary power source" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Compare to primary" })).toBeInTheDocument();
    // ...and the editor entry is still the way into repairing the activity's own data.
    expect(screen.getByRole("link", { name: /Edit power data/ })).toBeInTheDocument();
  });
});
