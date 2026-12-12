// @vitest-environment jsdom
import { useState } from "react";
import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { proposeStreamRepair } from "../../../api/activities";
import type { RepairProposal, RepairProposalSegment } from "../../../api/types";
import { useRepairPreview } from "./repairPreview";
import type { EditorRegion } from "./regions";

vi.mock("../../../api/activities");

function region(id: string, startT: number, endT: number): EditorRegion {
  return { id, startT, endT, kinds: [], origin: "detected" };
}

function segment(startT: number, endT: number): RepairProposalSegment {
  return {
    start_t: startT,
    end_t: endT,
    method_used: "interpolate",
    fallback: null,
    anchors: { left: 130, right: 131 },
    t: [startT, endT],
    original: [],
    proposed: [],
    stats: { mean_delta: -2, max_abs_delta: 7 },
  };
}

function proposal(segments: RepairProposalSegment[]): RepairProposal {
  return { field: "heartrate", method: "auto", model: null, segments };
}

/** Fresh QueryClient per hook tree, retry off, matching renderWithProviders. */
function Wrapper({ children }: { children: ReactNode }) {
  const [client] = useState(() => new QueryClient({ defaultOptions: { queries: { retry: false } } }));
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

function renderPreview(regions: EditorRegion[], conflicts: Record<string, [number, number][]>) {
  return renderHook(
    ({ regions: rs, conflicts: cs }: { regions: EditorRegion[]; conflicts: Record<string, [number, number][]> }) =>
      useRepairPreview("act_1", "heartrate", rs, cs),
    { wrapper: Wrapper, initialProps: { regions, conflicts } },
  );
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("useRepairPreview", () => {
  it("keeps the previous fill on screen while a re-marked set refetches", async () => {
    vi.mocked(proposeStreamRepair).mockResolvedValue(proposal([segment(931, 949)]));
    const { result, rerender } = renderPreview([region("a", 931, 949)], {});
    await waitFor(() => expect(result.current.data).toBeDefined());

    // The next preview hangs on a promise nothing resolves yet, so the assertions below all
    // land inside the loading window. Re-marking (here: a different stretch) must hold the
    // previous fill over rather than blink the line out between drag and answer.
    let releaseSecond!: (p: RepairProposal) => void;
    vi.mocked(proposeStreamRepair).mockImplementationOnce(
      () =>
        new Promise<RepairProposal>((resolve) => {
          releaseSecond = resolve;
        }),
    );
    rerender({ regions: [region("b", 1000, 1019)], conflicts: {} });

    await waitFor(() => expect(result.current.pending).toBe(true));
    expect(result.current.data?.segments[0].start_t).toBe(931); // held over, not cleared

    releaseSecond(proposal([segment(1000, 1019)]));
    await waitFor(() => expect(result.current.data?.segments[0].start_t).toBe(1000));
  });

  it("hides the fill when the set becomes blocked, even with a cached proposal for it", async () => {
    vi.mocked(proposeStreamRepair).mockResolvedValue(proposal([segment(150, 260)]));
    const { result, rerender } = renderPreview([region("a", 150, 260)], {});
    await waitFor(() => expect(result.current.data).toBeDefined());

    // A patch applied elsewhere now under the marked stretch: the region set never changed, so
    // the fetched proposal is still cached for the key - but a line advertising a repair the
    // editor now refuses is noise. Blocked means no fill, cached or not.
    rerender({ regions: [region("a", 150, 260)], conflicts: { a: [[100, 200]] } });

    expect(result.current.blocked).toBe("Undo the overlapping applied fix first.");
    expect(result.current.data).toBeUndefined();
  });

  it("hides the fill when the re-mark's preview fails", async () => {
    vi.mocked(proposeStreamRepair).mockResolvedValue(proposal([segment(931, 949)]));
    const { result, rerender } = renderPreview([region("a", 931, 949)], {});
    await waitFor(() => expect(result.current.data).toBeDefined());

    // Re-mark, and the new preview comes back refused ("No trusted values around [...] to
    // fill from"). The held-over line belongs to the old set and the new one does not exist:
    // the chart shows neither the failure as a fill. (Truthy, not "defined": error is null
    // while loading, and null would pass a toBeDefined check.)
    vi.mocked(proposeStreamRepair).mockImplementationOnce(() => Promise.reject(new Error("no trusted values")));
    rerender({ regions: [region("b", 1000, 1019)], conflicts: {} });

    await waitFor(() => expect(result.current.error).toBeTruthy());
    expect(result.current.data).toBeUndefined();
  });

  it("drops the held-over fill once no preview is coming, e.g. after Apply", async () => {
    vi.mocked(proposeStreamRepair).mockResolvedValue(proposal([segment(931, 949)]));
    const { result, rerender } = renderPreview([region("a", 931, 949)], {});
    await waitFor(() => expect(result.current.data).toBeDefined());

    // The Apply path ends here: the regions are consumed, so no fetch will replace the
    // proposal. Without the "only while fetching" rule the query keeps feeding the old fill
    // to the chart over the seconds that just became a written patch.
    rerender({ regions: [], conflicts: {} });

    expect(result.current.pending).toBe(false);
    expect(result.current.data).toBeUndefined();
  });
});
