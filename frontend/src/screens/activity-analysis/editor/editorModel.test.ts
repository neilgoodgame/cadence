import { describe, expect, it } from "vitest";
import type { Activity, StreamsResponse } from "../../../api/types";
import { EDITOR_FIELDS, EDITOR_STREAM_FIELDS, editorBlocker, parseEditorField, summarizeStream } from "./editorModel";

function activity(sport: Activity["sport"]): Activity {
  return { sport } as unknown as Activity;
}

function streams(fields: Record<string, (number | null)[]>): StreamsResponse {
  return { object: "streams", resolution: "high", fields };
}

describe("parseEditorField", () => {
  it("accepts only the two streams a repair can write", () => {
    expect(EDITOR_FIELDS).toEqual(["heartrate", "power"]);
    expect(parseEditorField("heartrate")).toBe("heartrate");
    expect(parseEditorField("power")).toBe("power");
  });

  it("refuses anything else, including cadence", () => {
    expect(parseEditorField("cadence")).toBeNull();
    expect(parseEditorField("time")).toBeNull();
    expect(parseEditorField("HEARTRATE")).toBeNull();
    expect(parseEditorField(undefined)).toBeNull();
  });

  it("loads time first, as the shared x axis", () => {
    expect(EDITOR_STREAM_FIELDS[0]).toBe("time");
  });
});

describe("editorBlocker", () => {
  it("refuses a multisport session, whose fit is one piece spanning several sports", () => {
    expect(editorBlocker(activity("multisport"))).toBe("multisport");
  });

  it("allows every other activity, including a multisport leg", () => {
    expect(editorBlocker(activity("bike"))).toBeNull();
    expect(editorBlocker(activity("run"))).toBeNull();
    expect(editorBlocker(activity("transition"))).toBeNull();
  });
});

describe("summarizeStream", () => {
  it("counts the readings that exist and spans them", () => {
    expect(summarizeStream(streams({ power: [250, 3, 180, null] }), "power")).toEqual({
      points: 3,
      range: [3, 250],
    });
  });

  it("treats a missing or all-null stream as no data", () => {
    expect(summarizeStream(undefined, "power")).toEqual({ points: 0, range: null });
    expect(summarizeStream(streams({}), "power")).toEqual({ points: 0, range: null });
    expect(summarizeStream(streams({ heartrate: [null, null, null] }), "heartrate")).toEqual({
      points: 0,
      range: null,
    });
  });

  it("reports a constant stream as a range of one value", () => {
    expect(summarizeStream(streams({ cadence: [90, 90] }), "cadence")).toEqual({ points: 2, range: [90, 90] });
  });
});
