import { describe, expect, it } from "vitest";
import { segmentToX } from "./flaggedRanges";

describe("segmentToX", () => {
  const times = [0, 10, 20, 30];
  const km = [0, 1, 1, 3]; // stopped between 10 s and 20 s

  it("interpolates between samples and includes the end second", () => {
    expect(segmentToX([5, 24], times, km)).toEqual([0.5, 2]);
  });

  it("clamps to the chart", () => {
    expect(segmentToX([0, 500], times, km)).toEqual([0, 3]);
  });
});
