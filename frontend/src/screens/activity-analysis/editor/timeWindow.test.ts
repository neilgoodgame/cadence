import { describe, expect, it } from "vitest";
import {
  MIN_WINDOW_S,
  centerWindow,
  clampWindow,
  formatClock,
  formatWindow,
  fullWindow,
  isFullWindow,
  panWindow,
  parseWindowParams,
  secondsPerUnit,
  windowParams,
  wheelZoomFactor,
  zoomWindow,
} from "./timeWindow";

const LONG = 4164; // 69:24, the length used in the wireframes

describe("clampWindow", () => {
  it("slides a window pushed past the end along the axis instead of shrinking it", () => {
    expect(clampWindow({ from: 4160, to: 4200 }, LONG)).toEqual({ from: 4124, to: LONG });
  });

  it("slides one pushed before the start back to zero, keeping its width", () => {
    expect(clampWindow({ from: -5, to: 5 }, 100)).toEqual({ from: 0, to: 10 });
  });

  it("caps a window wider than the activity at the activity", () => {
    expect(clampWindow({ from: 10, to: 5000 }, 100)).toEqual({ from: 0, to: 100 });
  });

  it("refuses a window narrower than the zoom limit", () => {
    expect(clampWindow({ from: 50, to: 50.5 }, 100)).toEqual({ from: 50, to: 60 });
  });

  it("gives a zero-length activity a zero-length window rather than an inverted one", () => {
    expect(clampWindow({ from: 0, to: 10 }, 0)).toEqual({ from: 0, to: 0 });
  });

  it("leaves a window that is already inside alone", () => {
    expect(clampWindow({ from: 860, to: 990 }, LONG)).toEqual({ from: 860, to: 990 });
  });
});

describe("zoomWindow", () => {
  it("keeps the focus point at the same fraction of the window", () => {
    const zoomed = zoomWindow({ from: 0, to: 100 }, 50, 0.5, 1000);
    expect(zoomed).toEqual({ from: 25, to: 75 });
  });

  it("keeps a zoom near the end of the activity inside it", () => {
    const zoomed = zoomWindow({ from: 900, to: 1000 }, 999, 0.5, 1000);

    expect(zoomed.to).toBeLessThanOrEqual(1000);
    expect(zoomed.to - zoomed.from).toBeCloseTo(50);
  });

  it("stops at the minimum width", () => {
    expect(zoomWindow({ from: 0, to: 12 }, 6, 0.5, 1000)).toEqual({ from: 1, to: 11 });
    expect(zoomWindow({ from: 0, to: MIN_WINDOW_S }, 5, 0.5, 1000)).toEqual({ from: 0, to: MIN_WINDOW_S });
  });

  it("zooms out only as far as the whole activity", () => {
    expect(zoomWindow({ from: 0, to: 600 }, 300, 4, 1000)).toEqual({ from: 0, to: 1000 });
  });

  it("still zooms when the focus point is outside the window, rather than doing nothing", () => {
    expect(zoomWindow({ from: 100, to: 200 }, 260, 0.5, 1000)).toEqual({ from: 210, to: 260 });
  });
});

describe("panWindow and centerWindow", () => {
  it("pans by the given distance, keeping the width", () => {
    expect(panWindow({ from: 100, to: 200 }, -30, 1000)).toEqual({ from: 70, to: 170 });
  });

  it("stops at both ends instead of sliding off the recording", () => {
    expect(panWindow({ from: 90, to: 100 }, 20, 100)).toEqual({ from: 90, to: 100 });
    expect(panWindow({ from: 0, to: 10 }, -20, 100)).toEqual({ from: 0, to: 10 });
  });

  it("recentres on a point, clamping at the edges", () => {
    expect(centerWindow({ from: 100, to: 200 }, 500, 1000)).toEqual({ from: 450, to: 550 });
    expect(centerWindow({ from: 0, to: 40 }, 990, 1000)).toEqual({ from: 960, to: 1000 });
  });
});

describe("clock labels", () => {
  it("runs the minutes past 60 so a long activity reads off the axis", () => {
    expect(formatClock(0)).toBe("0:00");
    expect(formatClock(863)).toBe("14:23");
    expect(formatClock(4164)).toBe("69:24");
    expect(formatWindow({ from: 860, to: 990 })).toBe("14:20-16:30");
    expect(formatWindow(fullWindow(LONG))).toBe("0:00-69:24");
  });

  it("never shows a negative or fractional second", () => {
    expect(formatClock(-3)).toBe("0:00");
    expect(formatClock(863.6)).toBe("14:24");
  });
});

describe("secondsPerUnit", () => {
  it("is the scale a drag is measured against, and 0 for a zero-width chart", () => {
    expect(secondsPerUnit({ from: 0, to: 100 }, 100)).toBe(1);
    expect(secondsPerUnit({ from: 0, to: 100 }, 0)).toBe(0);
  });
});

describe("parseWindowParams", () => {
  it("reads a usable window out of the query", () => {
    expect(parseWindowParams(new URLSearchParams("from=100&to=200"), 1000)).toEqual({ from: 100, to: 200 });
    expect(parseWindowParams(new URLSearchParams("from=100.5&to=111.25"), 1000)).toEqual({
      from: 100.5,
      to: 111.25,
    });
  });

  it("keeps a window that rounding made slightly too short or too long", () => {
    // The URL only carries tenths of a second, so a 10 s zoom written as ?from=100.1&to=110 reads
    // back 0.1 s short and a window ending on the last sample can read back a tenth past it. Both
    // are still the view someone meant, so they are pulled back inside rather than thrown away.
    const tooShort = parseWindowParams(new URLSearchParams("from=100.1&to=110"), 1000);
    expect(tooShort?.from).toBeCloseTo(100.1, 4);
    expect(tooShort?.to).toBeCloseTo(110.1, 4);

    const pastTheEnd = parseWindowParams(new URLSearchParams("from=990&to=1000.1"), 1000);
    expect(pastTheEnd?.to).toBeCloseTo(1000, 4);
    expect(pastTheEnd!.to - pastTheEnd!.from).toBeCloseTo(10.1, 4);
  });

  it("slides a window that lies past the end back onto the recording", () => {
    expect(parseWindowParams(new URLSearchParams("from=950&to=1000"), 1000)).toEqual({ from: 950, to: 1000 });
    expect(parseWindowParams(new URLSearchParams("from=900&to=1100"), 1000)).toEqual({ from: 800, to: 1000 });
    expect(parseWindowParams(new URLSearchParams("from=-10&to=100"), 1000)).toEqual({ from: 0, to: 110 });
  });

  it("refuses anything it cannot draw, so the page falls back to the whole recording", () => {
    const unusable = [
      "",
      "to=200",
      "from=100",
      "from=200&to=100",
      "from=100&to=100",
      "from=1100&to=1200",
      "from=-200&to=-100",
      "from=abc&to=xyz",
      "from=&to=",
      "from=NaN&to=500",
    ];
    for (const query of unusable) {
      expect(parseWindowParams(new URLSearchParams(query), 1000), query).toBeNull();
    }
  });
});

describe("wheelZoomFactor", () => {
  const factor = (deltaY: number, deltaMode = 0) => wheelZoomFactor(deltaY, deltaMode) ?? 1;

  it("is 1 for anything that is not a zoom", () => {
    // A horizontal swipe has no vertical motion, and one pixel is a shaky hand.
    expect(wheelZoomFactor(0, 0)).toBeNull();
    expect(wheelZoomFactor(-0.5, 0)).toBeNull();
    expect(wheelZoomFactor(0, 1)).toBeNull();
  });

  it("takes a gentle trackpad scroll as a nudge, not a jump to the smallest window", () => {
    // The bug this guards: a fixed 0.8x per event, several times a second, reached the 10 s
    // minimum from a full 69-minute recording in one scroll.
    expect(factor(-4)).toBeGreaterThan(0.97);
    expect(factor(-4)).toBeLessThan(0.99);
  });

  it("takes a whole wheel notch as a whole step, and caps there", () => {
    expect(factor(-100)).toBeCloseTo(0.64, 2);
    // A flung scroll of ten notches is worth one, so it cannot skip the whole range at once.
    expect(factor(-1000)).toBeCloseTo(factor(-100), 4);
  });

  it("reads Firefox's line units and a page scroll at the same size", () => {
    expect(factor(-3, 1)).toBeCloseTo(0.81, 2);
    expect(factor(-100, 1)).toBeCloseTo(factor(-100), 4);
    expect(factor(1, 2)).toBeCloseTo(factor(100), 4);
  });

  it("zooms in downwards and out upwards, and undoes itself", () => {
    const in1 = factor(-100);
    const out1 = factor(100);
    expect(in1).toBeLessThan(1);
    expect(out1).toBeGreaterThan(1);
    expect(in1 * out1).toBeCloseTo(1, 3);
  });
});

describe("windowParams", () => {
  it("writes nothing for an unzoomed editor", () => {
    expect(windowParams(fullWindow(1000), 1000)).toBeNull();
  });

  it("writes a window rounded to tenths of a second", () => {
    expect(windowParams({ from: 100.5, to: 200 }, 1000)).toEqual({ from: "100.5", to: "200" });
  });

  it("round-trips back through the parser", () => {
    const window = { from: 860.25, to: 990.5 };
    const params = windowParams(window, LONG);
    expect(params).not.toBeNull();
    const parsed = parseWindowParams(new URLSearchParams(params!), LONG);
    expect(parsed?.from).toBeCloseTo(window.from, 1);
    expect(parsed?.to).toBeCloseTo(window.to, 1);
  });
});

describe("isFullWindow", () => {
  it("tolerates the rounding a zoom leaves behind", () => {
    expect(isFullWindow({ from: 0, to: 1000 }, 1000)).toBe(true);
    expect(isFullWindow({ from: 0.2, to: 999.7 }, 1000)).toBe(true);
    expect(isFullWindow({ from: 2, to: 1000 }, 1000)).toBe(false);
  });
});
