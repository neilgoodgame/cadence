import { describe, expect, it } from "vitest";
import type { StreamsResponse } from "../../../api/types";
import { buildSeries, cadenceStyle, valueRange, windowDomain } from "./seriesMath";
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
  it("doubles a crank or stride rate so it sits where heart rate does, when the sport is unknown", () => {
    expect(cadenceStyle(undefined, [80, 81, 79])).toEqual({ unit: "rpm", factor: 2 });
  });

  it("leaves a steps-per-minute reading alone when the sport is unknown", () => {
    expect(cadenceStyle(undefined, [160, 162, 158])).toEqual({ unit: "spm", factor: 1 });
  });

  it("decides on the middle of the distribution, not on one wild reading, when the sport is unknown", () => {
    // The median, not the maximum: one wild reading should not decide which unit the whole
    // activity is in.
    expect(cadenceStyle(undefined, [80, 82, 79, 81, 200])).toEqual({ unit: "rpm", factor: 2 });
    expect(cadenceStyle(undefined, [null, null])).toEqual({ unit: "rpm", factor: 2 });
    expect(cadenceStyle(undefined, [])).toEqual({ unit: "rpm", factor: 2 });
  });

  it("takes the unit from the sport and the factor from the readings", () => {
    // Your watch records a run per leg, at 80-85: strides, so the editor doubles to 168 steps.
    // CadenceLockDetector does the same doubling on the backend for the same reason.
    expect(cadenceStyle("run", [84])).toEqual({ unit: "spm", factor: 2 });
    // A watch that already prints steps must not be doubled again: the sport says run, the
    // numbers say steps-per-minute.
    expect(cadenceStyle("run", [162])).toEqual({ unit: "spm", factor: 1 });
    expect(cadenceStyle("walk", [95])).toEqual({ unit: "spm", factor: 2 });
    // A bike's crank is never steps, whatever the number says.
    expect(cadenceStyle("bike", [162])).toEqual({ unit: "rpm", factor: 2 });
  });
});

describe("windowDomain", () => {
  const ride: EditorSeries = {
    times: [0, 1],
    heartrate: [130, 170],
    power: [120, 380],
    cadence: [80, 95],
    duration: 1,
  };

  it("measures only the zoomed window, so a spike inside it fills the panel", () => {
    const times = Array.from({ length: 600 }, (_, i) => i);
    const heartrate = times.map(() => 130);
    heartrate[300] = 170;
    const series: EditorSeries = { times, heartrate, power: [], cadence: [], duration: 599 };

    // The spike is inside 290-310, so that window's axis is 130-170 no matter how flat the rest
    // of the hour is - and a window without the spike keeps its own flat scale rather than the
    // spike's, which is the point of zooming.
    expect(windowDomain("heartrate", series, { from: 290, to: 310 }, 1, 1, 900)).toEqual([130, 170]);
    expect(windowDomain("heartrate", series, { from: 100, to: 280 }, 1, 1, 900)).toEqual([130, 131]);
  });

  it("makes room for the guide line without doubling the trace it is compared with", () => {
    // The axis has to reach 190 (2 x the 95 stride rate) to show the guide, and it used to reach
    // 340: doubling the maximum of heart rate *and* cadence together put most of a 130-170 trace
    // below its own panel, over the power panel.
    expect(windowDomain("heartrate", ride, { from: 0, to: 1 }, 1, 2, 900)).toEqual([130, 190]);
  });

  it("leaves a steps-a-minute guide alone", () => {
    expect(windowDomain("heartrate", { ...ride, cadence: [158, 164] }, { from: 0, to: 1 }, 1, 1, 900)).toEqual([130, 170]);
  });

  it("reads power from zero and cadence off its own readings", () => {
    expect(windowDomain("power", ride, { from: 0, to: 1 }, 1, 1, 900)).toEqual([0, 380]);
    expect(windowDomain("cadence", ride, { from: 0, to: 1 }, 1, 1, 900)).toEqual([80, 95]);
  });

  it("scales a per-leg cadence panel by the factor, so panel and guide line agree", () => {
    // A run's watch counts strides per leg, so the panel prints steps: the axis has to reach 190
    // (2 x the 95 stride rate) or the doubled trace runs off the top of its own panel.
    expect(windowDomain("cadence", ride, { from: 0, to: 1 }, 2, 1, 900)).toEqual([160, 190]);
  });

  it("leaves an rpm cadence panel raw even where the guide line doubles", () => {
    // A bike's panel is labelled rpm, so its axis spans crank rates: 80-95, not 160-190 under
    // an rpm label. The guide line still rides at 2 x, which is why ownScale and guideScale are
    // separate arguments - the bike and the unknown-sport watch both land here.
    expect(windowDomain("cadence", ride, { from: 0, to: 1 }, 1, 2, 900)).toEqual([80, 95]);
  });

  it("says there is nothing to draw for a panel with no readings", () => {
    expect(windowDomain("power", { ...ride, power: [null, null] }, { from: 0, to: 1 }, 1, 1, 900)).toBeNull();
    // A window with nothing in it, even when the series around it has plenty.
    const times = Array.from({ length: 600 }, (_, i) => i);
    const heartrate = times.map(() => 130);
    const series: EditorSeries = { times, heartrate, power: [], cadence: [], duration: 599 };
    expect(windowDomain("power", series, { from: 100, to: 130 }, 1, 1, 900)).toBeNull();
  });

  it("reads a stream longer than Safari's spread limit", () => {
    // Math.max(...cadence) throws past roughly 65,000 arguments, which is about an 18-hour
    // recording at 1 Hz. A real ride, not a hypothetical one. The window path samples per column
    // instead, so the limit is gone - kept as a test because 200k points is still the size of a
    // real recording that has to survive it.
    const times = Array.from({ length: 200_000 }, (_, i) => i);
    const cadence = new Array(200_000).fill(84);
    cadence[cadence.length - 1] = 94;
    const heartrate = new Array(200_000).fill(150);
    heartrate[0] = 130;
    const series: EditorSeries = { times, heartrate, power: [], cadence, duration: 199_999 };

    // The guide rides at 2 x, so the HR axis has to reach 188 (2 x the last 94 stride rate).
    expect(windowDomain("heartrate", series, { from: 0, to: 199_999 }, 1, 2, 900)).toEqual([130, 188]);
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
