import { describe, expect, it } from "vitest";
import type { Activity } from "../../../api/types";
import { EDITOR_FIELDS, EDITOR_PANEL_FIELDS, EDITOR_STREAM_FIELDS, editorBlocker, parseEditorField } from "./editorModel";

function activity(sport: Activity["sport"]): Activity {
  return { sport } as unknown as Activity;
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

  it("loads every panel's stream, with time first as the shared axis", () => {
    expect(EDITOR_STREAM_FIELDS[0]).toBe("time");
    expect([...EDITOR_PANEL_FIELDS]).toEqual(["heartrate", "power", "cadence"]);
    expect(EDITOR_PANEL_FIELDS.every((panel) => EDITOR_STREAM_FIELDS.includes(panel))).toBe(true);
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
