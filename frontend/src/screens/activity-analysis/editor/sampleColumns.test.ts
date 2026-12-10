import { describe, expect, it } from "vitest";
import { nearestIndex, sampleColumns, sampleOverview } from "./sampleColumns";
import type { LinePoint } from "./sampleColumns";

const FULL = { from: 0, to: 1000 };

describe("sampleColumns", () => {
  it("passes a sparse window through untouched, so a zoomed view is the real series", () => {
    const points = sampleColumns([0, 1, 2], [100, 101, 102], { from: 0, to: 2 }, 100);
    expect(points).toEqual([
      [0, 100],
      [1, 101],
      [2, 102],
    ]);
  });

  it("keeps a one-second spike that a pixel column would otherwise average away", () => {
    const times = (Array.from({ length: 1000 }, (_, i) => i));
    const values = Array.from({ length: 1000 }, (_, i) => (i === 500 ? 500 : 100));
    const points = sampleColumns(times, values, FULL, 20);

    expect(points.some((point) => point[1] === 500)).toBe(true);
    expect(points.length).toBeLessThan(200);
  });

  it("keeps a flat stretch flat without spending a point on every second", () => {
    const times = (Array.from({ length: 1000 }, (_, i) => i));
    const values = Array.from({ length: 1000 }, () => 130);
    const points = sampleColumns(times, values, FULL, 20);

    // One column holds a dozen or so samples; four points is the most any column may emit.
    expect(points.length).toBeLessThanOrEqual(20 * 4 + 2);
    expect(points.every((point) => point[1] === 130)).toBe(true);
  });

  it("leaves a gap where the recording has one, rather than bridging it", () => {
    const times = (Array.from({ length: 200 }, (_, i) => i));
    const values: (number | null)[] = Array.from({ length: 200 }, (_, i) => (i >= 100 && i < 120 ? null : 130));
    const points = sampleColumns(times, values, FULL, 10);

    expect(points.filter((point) => point[1] === null).length).toBeGreaterThan(0);
    const gapStart = points.findIndex((point) => point[1] === null);
    const resumed = points.slice(gapStart).findIndex((point) => point[1] === 130);
    expect(resumed).toBeGreaterThan(0); // the line restarts after the gap instead of joining across it
  });

  it("shows one sample either side of the window so the line reaches the panel edges", () => {
    const times = (Array.from({ length: 100 }, (_, i) => i));
    const values = (Array.from({ length: 100 }, (_, i) => i));
    const points = sampleColumns(times, values, { from: 50, to: 60 }, 2);

    expect(points[0]?.[0]).toBe(49);
    expect(points[points.length - 1]?.[0]).toBe(61);
    expect(points.every((point, i) => i === 0 || (point[0] ?? 0) >= (points[i - 1]?.[0] ?? 0))).toBe(true);
  });

  it("gives nothing for an empty stream or a window with no width", () => {
    expect(sampleColumns([], [], FULL, 20)).toEqual([]);
    expect(sampleColumns([0, 1, 2], [1, 2, 3], { from: 5, to: 5 }, 20)).toEqual([]);
    expect(sampleColumns([0, 1, 2], [1, 2, 3], FULL, 0)).toEqual([]);
  });

  it("handles a stream that is all gaps", () => {
    const times = (Array.from({ length: 1000 }, (_, i) => i));
    const values: (number | null)[] = Array.from({ length: 1000 }, () => null);
    const points = sampleColumns(times, values, FULL, 20);

    expect(points.every((point) => point[1] === null)).toBe(true);
  });
});

describe("sampleOverview", () => {
  it("draws the whole recording at the strip's width", () => {
    const times = (Array.from({ length: 4164 }, (_, i) => i));
    const values = Array.from({ length: 4164 }, (_, i) => (i === 40 ? 178 : 130));
    const points: LinePoint[] = sampleOverview(times, values, 300);

    expect(points.length).toBeLessThan(4164);
    expect(points.some((point) => point[1] === 178)).toBe(true);
    expect(sampleOverview([], [], 300)).toEqual([]);
  });
});

describe("nearestIndex", () => {
  it("names the sample nearest a second", () => {
    const times = [0, 1, 2, 3, 4, 5];
    expect(nearestIndex(times, FULL, 2.4)).toBe(2);
    expect(nearestIndex(times, FULL, 2.6)).toBe(3);
    expect(nearestIndex(times, FULL, 0)).toBe(0);
    expect(nearestIndex(times, FULL, 5)).toBe(5);
  });

  it("declines to name one outside the window", () => {
    const times = [0, 1, 2, 3, 4, 5];
    expect(nearestIndex(times, { from: 2, to: 4 }, 1)).toBe(-1);
    expect(nearestIndex(times, { from: 2, to: 4 }, 4.5)).toBe(-1);
    expect(nearestIndex([], FULL, 1)).toBe(-1);
  });
});
