import { describe, expect, it } from "vitest";
import { segmentToX, timeToX } from "./flaggedRanges";

describe("timeToX", () => {
  it("interpolates between samples and clamps outside them", () => {
    expect(timeToX(15, [0, 10, 20], [0, 1, 3])).toBe(2);
    expect(timeToX(-5, [0, 10, 20], [0, 1, 3])).toBe(0);
    expect(timeToX(99, [0, 10, 20], [0, 1, 3])).toBe(3);
  });
});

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
