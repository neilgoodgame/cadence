import { describe, expect, it } from "vitest";
import type { StreamsResponse } from "../../../api/types";
import { buildSeries, cadenceGuideFactor, cadenceUnit, panelRange, valueRange } from "./seriesMath";
import type { EditorSeries } from "./seriesMath";

function streams(fields: Record<string, (number | null)[]>): StreamsResponse {
  return { object: "streams", resolution: "high", fields };
}

describe("buildSeries", () => {
  it("keeps the columns aligned index by index", () => {
    const series = buildSeries(
      streams({ time: [0, 1, 2], heartrate: [130, null, 132], power: [250, 251, null], cadence: [80, 80, 80] }),
    );

    expect(series.times).toEqual([0, 1, 2]);
    expect(series.heartrate).toEqual([130, null, 132]);
    expect(series.power).toEqual([250, 251, null]);
    expect(series.duration).toBe(2);
  });

  it("counts the recording's length from the last sample", () => {
    expect(buildSeries(streams({ time: [0, 100.5] })).duration).toBe(100.5);
  });

  it("gives an empty series, not a broken one, when nothing came back", () => {
    const series = buildSeries(undefined);

    expect(series.times).toEqual([]);
    expect(series.heartrate).toEqual([]);
    expect(series.duration).toBe(0);
  });

  it("treats a hole in the stream as a gap, and a missing time column as one sample a second", () => {
    const withHoles = buildSeries(streams({ heartrate: [130, null] }));

    expect(withHoles.times).toEqual([0, 1]);
    expect(withHoles.heartrate).toEqual([130, null]);
  });
});

describe("cadence units", () => {
  it("doubles a crank or stride rate so it sits where heart rate does", () => {
    expect(cadenceGuideFactor([80, 81, 79])).toBe(2);
    expect(cadenceUnit([80, 81, 79])).toBe("rpm");
  });

  it("leaves a steps-per-minute reading alone", () => {
    expect(cadenceGuideFactor([160, 162, 158])).toBe(1);
    expect(cadenceUnit([160, 162, 158])).toBe("spm");
  });

  it("decides on the middle of the distribution, not on one wild reading", () => {
    const mostlyCadence = [80, 82, 79, 81, 200];

    expect(cadenceGuideFactor(mostlyCadence)).toBe(2);
    expect(cadenceGuideFactor([null, null])).toBe(2);
    expect(cadenceGuideFactor([])).toBe(2);
  });
});

describe("panelRange", () => {
  const ride: EditorSeries = {
    times: [0, 1],
    heartrate: [130, 170],
    power: [120, 380],
    cadence: [80, 95],
    duration: 1,
  };

  it("makes room for the guide line without doubling the trace it is compared with", () => {
    // The axis has to reach 190 (2 x the 95 stride rate) to show the guide, and it used to reach
    // 340: doubling the maximum of heart rate *and* cadence together put most of a 130-170 trace
    // below its own panel, over the power panel.
    expect(panelRange("heartrate", ride, 2)).toEqual([130, 190]);
  });

  it("leaves a steps-a-minute guide alone", () => {
    expect(panelRange("heartrate", { ...ride, cadence: [158, 164] }, 1)).toEqual([130, 170]);
  });

  it("reads power from zero and cadence off its own readings", () => {
    expect(panelRange("power", ride, 2)).toEqual([0, 380]);
    expect(panelRange("cadence", ride, 2)).toEqual([80, 95]);
  });

  it("says there is nothing to draw for a panel with no readings", () => {
    expect(panelRange("power", { ...ride, power: [null, null] }, 2)).toBeNull();
  });

  it("reads a stream longer than Safari's spread limit", () => {
    // Math.max(...cadence) throws past roughly 65,000 arguments, which is about an 18-hour
    // recording at 1 Hz. A real ride, not a hypothetical one.
    const cadence = new Array(200_000).fill(84);
    cadence[cadence.length - 1] = 94;
    const heartrate = new Array(200_000).fill(150);
    heartrate[0] = 130;

    expect(panelRange("heartrate", { ...ride, heartrate, cadence }, 2)).toEqual([130, 188]);
  });
});

describe("valueRange", () => {
  it("spans the readings it can see", () => {
    expect(valueRange([130, 90, 172, null])).toEqual([90, 172]);
    expect(valueRange([130])).toEqual([130, 130]);
  });

  it("says there is nothing to draw when the stream is empty or all gaps", () => {
    expect(valueRange([])).toBeNull();
    expect(valueRange([null, null])).toBeNull();
  });
});
