// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { renderWithProviders } from "../../../test/renderWithProviders";
import { StackedStreamChart } from "./StackedStreamChart";
import type { EditorSeries } from "./seriesMath";
import type { EditorRegion } from "./regions";

function region(id: string, startT: number, endT: number, origin: "detected" | "manual" = "manual"): EditorRegion {
  return { id, startT, endT, kinds: [], origin };
}

/** One sample a second, flat, so a readout has exactly one right answer per series. */
function series(length = 600): EditorSeries {
  const times = Array.from({ length }, (_, i) => i);
  return {
    times,
    heartrate: times.map(() => 130),
    power: times.map(() => 210),
    cadence: times.map(() => 84),
    duration: length - 1,
  };
}

let rect: { mockRestore: () => void } | undefined;

/** jsdom gives every element a zero-sized box, which the chart reads as "nowhere to draw". The
 * viewBox is 960x400, so a box of the same size means a client coordinate is a viewBox one. */
function chartBox() {
  const box = { left: 0, top: 0, width: 960, height: 400, bottom: 0, right: 960, x: 0, y: 0, toJSON: () => ({}) };
  rect = vi.spyOn(SVGElement.prototype, "getBoundingClientRect").mockReturnValue(box as unknown as DOMRect);
}

afterEach(() => {
  rect?.mockRestore();
  rect = undefined;
});

describe("StackedStreamChart", () => {
  it("names all three series at the pointer", () => {
    chartBox();
    const onWindowChange = vi.fn();

    renderWithProviders(
      <StackedStreamChart series={series()} window={{ from: 0, to: 599 }} onWindowChange={onWindowChange} />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    expect(screen.getByText(/Move the pointer over the panels/)).toBeInTheDocument();

    fireEvent.pointerMove(chart, { clientX: 480, clientY: 100, pointerId: 1, pointerType: "mouse" });

    const readout = screen.getByTestId("crosshair-readout");
    expect(readout.textContent).toContain("HR 130");
    expect(readout.textContent).toContain("Power 210 W");
    // 84 is a crank rate, so it is shown as rpm and untouched.
    expect(readout.textContent).toContain("Cadence 84 rpm");
    expect(screen.getByTestId("crosshair")).toBeInTheDocument();
    expect(onWindowChange).not.toHaveBeenCalled();
  });

  it("shows a run's steps a minute as steps, not halved", () => {
    chartBox();
    const running = series(600);
    running.cadence = running.times.map(() => 162);

    renderWithProviders(
      <StackedStreamChart series={running} window={{ from: 0, to: 599 }} onWindowChange={vi.fn()} />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    fireEvent.pointerMove(chart, { clientX: 480, clientY: 100, pointerId: 1, pointerType: "mouse" });

    expect(screen.getByTestId("crosshair-readout").textContent).toContain("Cadence 162 spm");
    expect(screen.getByText("CADENCE").nextElementSibling?.textContent).toBe("spm");
  });

  it("doubles a run's per-leg cadence to steps, as the backend and Garmin Connect do", () => {
    chartBox();
    // The browser check's watch records runs at 80-85 strides per leg: the true step rate is
    // 168-170, and the guide line must sit there, not at 85 under a 170 heart rate.
    const running = series(600);

    renderWithProviders(
      <StackedStreamChart series={running} window={{ from: 0, to: 599 }} onWindowChange={vi.fn()} sport="run" />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    fireEvent.pointerMove(chart, { clientX: 480, clientY: 100, pointerId: 1, pointerType: "mouse" });

    // Garmin Connect would print 168 spm for this trace; the readout must not say "84 spm".
    expect(screen.getByTestId("crosshair-readout").textContent).toContain("Cadence 168 spm");
    expect(screen.getByText("CADENCE").nextElementSibling?.textContent).toBe("spm");
    expect(screen.getByText("···· 2 × cadence")).toBeInTheDocument();
  });

  it("leaves a run's step-rate cadence undoubled", () => {
    chartBox();
    const running = series(600);
    running.cadence = running.times.map(() => 162);

    renderWithProviders(
      <StackedStreamChart series={running} window={{ from: 0, to: 599 }} onWindowChange={vi.fn()} sport="run" />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    fireEvent.pointerMove(chart, { clientX: 480, clientY: 100, pointerId: 1, pointerType: "mouse" });

    // Same sport, different device: this watch already reports steps, and doubling it would
    // put the guide off the chart.
    expect(screen.getByTestId("crosshair-readout").textContent).toContain("Cadence 162 spm");
    expect(screen.getByText("···· cadence")).toBeInTheDocument();
  });

  it("reads a bike's cadence as rpm even when the numbers say otherwise", () => {
    chartBox();
    const biking = series(600);
    biking.cadence = biking.times.map(() => 162);

    renderWithProviders(
      <StackedStreamChart series={biking} window={{ from: 0, to: 599 }} onWindowChange={vi.fn()} sport="bike" />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    fireEvent.pointerMove(chart, { clientX: 480, clientY: 100, pointerId: 1, pointerType: "mouse" });

    // A sport beats the heuristic: 162 is above the steps threshold, but no one turns a crank at
    // 162, and it is a bike.
    expect(screen.getByTestId("crosshair-readout").textContent).toContain("Cadence 162 rpm");
    expect(screen.getByText("···· 2 × cadence")).toBeInTheDocument();
  });

  it("draws a bike's cadence panel at the rpm it reads, not doubled", () => {
    chartBox();
    const biking = series(600);
    biking.cadence = biking.times.map(() => 90);

    const { container } = renderWithProviders(
      <StackedStreamChart series={biking} window={{ from: 0, to: 599 }} onWindowChange={vi.fn()} sport="bike" />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    fireEvent.pointerMove(chart, { clientX: 480, clientY: 250, pointerId: 1, pointerType: "mouse" });
    expect(screen.getByTestId("crosshair-readout").textContent).toContain("Cadence 90 rpm");

    // The cadence panel's three y-axis labels, read off the drawing: a flat 90 rpm ride sits at
    // 90-91. Scaling the panel by the guide factor put them at 180-181, so the panel and its
    // own "rpm" label named different quantities - and doubling had to be checked at the panel,
    // not just the readout, because the readout was already raw and the drawing was not.
    const labels = [...container.querySelectorAll('text[text-anchor="end"][font-size="9"]')].slice(-3);
    const values = labels.map((label) => Number(label.textContent));
    expect(values).toHaveLength(3);
    expect(values.every((value) => value >= 89 && value <= 92)).toBe(true);
  });

  it("keeps the crosshair off the overview strip, whose clock is a different one", () => {
    chartBox();

    renderWithProviders(<StackedStreamChart series={series()} window={{ from: 0, to: 599 }} onWindowChange={vi.fn()} />);

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    // y 355 is inside the overview strip (344-378), where a crosshair named against the panels'
    // scale would lie.
    fireEvent.pointerMove(chart, { clientX: 480, clientY: 355, pointerId: 1, pointerType: "mouse" });

    expect(screen.queryByTestId("crosshair")).not.toBeInTheDocument();
    expect(screen.getByText(/Move the pointer over the panels/)).toBeInTheDocument();
  });

  it("zooms to the span dragged across the panels", () => {
    chartBox();
    const onWindowChange = vi.fn();

    renderWithProviders(
      <StackedStreamChart series={series()} window={{ from: 0, to: 599 }} onWindowChange={onWindowChange} />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    fireEvent.pointerDown(chart, { clientX: 346, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerMove(chart, { clientX: 796, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerUp(chart, { clientX: 796, clientY: 100, pointerId: 1, pointerType: "mouse" });

    expect(onWindowChange).toHaveBeenCalledTimes(1);
    // x 346 to x 796 is a third to five sixths of the way across the plot, so the window that
    // comes back is a five-minute slice from the middle of the recording, not the whole of it.
    const next = onWindowChange.mock.calls[0]?.[0] as { from: number; to: number } | undefined;
    expect(next).toEqual({ from: expect.closeTo(199.7, 0), to: expect.closeTo(499.2, 0) });
  });

  it("shows where the zoomed window sits in the whole recording", () => {
    chartBox();

    const { container } = renderWithProviders(
      <StackedStreamChart series={series()} window={{ from: 300, to: 400 }} onWindowChange={vi.fn()} />,
    );

    // 300-400 s of a 600 s recording, against the strip's own scale: a sixth of the way along and a
    // sixth wide. Against the panels' scale it would be the full width of the strip every time.
    const handle = container.querySelector('[data-testid="window-handle"]');
    expect(Number(handle?.getAttribute("x"))).toBeCloseTo(46 + (300 / 599) * 900, 0);
    expect(Number(handle?.getAttribute("width"))).toBeCloseTo((100 / 599) * 900, 0);
  });

  it("keeps the traces inside the plot, where the axis labels are not", () => {
    chartBox();

    const { container } = renderWithProviders(
      <StackedStreamChart series={series()} window={{ from: 200, to: 400 }} onWindowChange={vi.fn()} />,
    );

    // A zoomed window is sampled one point either side so the trace runs in from the edge, which
    // used to draw over the y-axis labels in the gutter.
    expect(container.querySelectorAll('g[clip-path="url(#stack-plot)"]')).toHaveLength(3);
    const clip = container.querySelector("#stack-plot rect");
    expect(clip?.getAttribute("x")).toBe("46");
    expect(clip?.getAttribute("width")).toBe("900");
  });

  it("keeps a strip drag following the pointer after it leaves the strip", () => {
    chartBox();
    const onWindowChange = vi.fn();

    renderWithProviders(
      <StackedStreamChart series={series()} window={{ from: 0, to: 100 }} onWindowChange={onWindowChange} />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    fireEvent.pointerDown(chart, { clientX: 646, clientY: 355, pointerId: 1, pointerType: "mouse" });
    // Pressed at about 400 s on the strip, so the 100 s window centres there.
    expect(onWindowChange).toHaveBeenNthCalledWith(1, {
      from: expect.closeTo(349.3, 0),
      to: expect.closeTo(449.3, 0),
    });

    fireEvent.pointerMove(chart, { clientX: 700, clientY: 250, pointerId: 1, pointerType: "mouse" });

    // The pointer has strayed up into the panels, which are drawn to a different scale. The window
    // keeps following the strip and keeps its width, rather than snapping back to the whole
    // recording because the drag changed scale halfway through.
    expect(onWindowChange).toHaveBeenNthCalledWith(2, {
      from: expect.closeTo(385.6, 0),
      to: expect.closeTo(485.6, 0),
    });
  });

  it("leaves a third finger out of a pinch", () => {
    chartBox();
    const onWindowChange = vi.fn();

    renderWithProviders(
      <StackedStreamChart series={series()} window={{ from: 200, to: 400 }} onWindowChange={onWindowChange} />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    fireEvent.pointerDown(chart, { clientX: 300, clientY: 100, pointerId: 1, pointerType: "touch" });
    fireEvent.pointerDown(chart, { clientX: 500, clientY: 100, pointerId: 2, pointerType: "touch" });
    // A third finger used to fall through and replace the pinch with a pan, sliding the chart
    // sideways under someone's hand.
    fireEvent.pointerDown(chart, { clientX: 520, clientY: 120, pointerId: 3, pointerType: "touch" });
    fireEvent.pointerMove(chart, { clientX: 900, clientY: 120, pointerId: 3, pointerType: "touch" });

    expect(onWindowChange).not.toHaveBeenCalled();
  });

  it("leaves the page alone when there is no zoom left to do", () => {
    chartBox();
    const onWindowChange = vi.fn();

    renderWithProviders(
      <StackedStreamChart series={series()} window={{ from: 0, to: 599 }} onWindowChange={onWindowChange} />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    // Already the whole recording, so scrolling out has nowhere to go, and a sideways swipe was
    // never a zoom. Both have to scroll the page rather than be swallowed under the chart.
    fireEvent.wheel(chart, { deltaY: 100, deltaMode: 0, clientX: 480, clientY: 100, cancelable: true });
    fireEvent.wheel(chart, { deltaX: -100, deltaY: 0, deltaMode: 0, clientX: 480, clientY: 100, cancelable: true });
    expect(onWindowChange).not.toHaveBeenCalled();
  });

  it("zooms by the size of the wheel event, not one fixed step per event", () => {
    chartBox();
    const onWindowChange = vi.fn();

    renderWithProviders(
      <StackedStreamChart series={series()} window={{ from: 200, to: 400 }} onWindowChange={onWindowChange} />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    // A trackpad's gentle scroll, then a whole wheel notch, over the same ground.
    fireEvent.wheel(chart, { deltaY: -4, deltaMode: 0, clientX: 480, clientY: 100, cancelable: true });
    fireEvent.wheel(chart, { deltaY: -100, deltaMode: 0, clientX: 480, clientY: 100, cancelable: true });

    expect(onWindowChange).toHaveBeenCalledTimes(2);
    const nudge = onWindowChange.mock.calls[0]?.[0];
    const notch = onWindowChange.mock.calls[1]?.[0];
    // A nudge takes a few percent off the 200 s window; a notch takes a third of it. Equal steps
    // per event meant one gentle scroll jumped straight to the 10 s minimum.
    expect(nudge?.to - nudge?.from).toBeGreaterThan(190);
    expect(notch?.to - notch?.from).toBeLessThan(150);
  });

  it("zooms a long way out on one wheel notch from a zoomed-in view", () => {
    chartBox();
    const onWindowChange = vi.fn();

    renderWithProviders(
      <StackedStreamChart series={series()} window={{ from: 290, to: 310 }} onWindowChange={onWindowChange} />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    fireEvent.wheel(chart, { deltaY: 100, deltaMode: 0, clientX: 480, clientY: 100, cancelable: true });

    expect(onWindowChange).toHaveBeenCalledTimes(1);
    const [next] = onWindowChange.mock.calls[0] ?? [];
    expect(next?.to - next?.from).toBeGreaterThan(30);
  });

  it("adds a region from a drag in Add-region mode, zooming nothing", () => {
    chartBox();
    const onWindowChange = vi.fn();
    const onAddRegion = vi.fn();

    renderWithProviders(
      <StackedStreamChart
        series={series()}
        window={{ from: 0, to: 599 }}
        onWindowChange={onWindowChange}
        mode="region"
        onAddRegion={onAddRegion}
      />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    // The same 346-796 drag that zooms in the other mode (see the zoom test above).
    fireEvent.pointerDown(chart, { clientX: 346, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerMove(chart, { clientX: 796, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerUp(chart, { clientX: 796, clientY: 100, pointerId: 1, pointerType: "mouse" });

    expect(onWindowChange).not.toHaveBeenCalled();
    expect(onAddRegion).toHaveBeenCalledTimes(1);
    expect(onAddRegion).toHaveBeenCalledWith(expect.closeTo(199.7, 0), expect.closeTo(499.2, 0));
  });

  it("lets a finger add a region too, which is the whole point of the mode switch", () => {
    chartBox();
    const onWindowChange = vi.fn();
    const onAddRegion = vi.fn();

    renderWithProviders(
      <StackedStreamChart
        series={series()}
        window={{ from: 0, to: 599 }}
        onWindowChange={onWindowChange}
        mode="region"
        onAddRegion={onAddRegion}
      />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    // Touch in the default mode pans; in Add-region mode it marks, because a phone has no
    // other way to say "this span" and panning has a home in the strip.
    fireEvent.pointerDown(chart, { clientX: 346, clientY: 100, pointerId: 1, pointerType: "touch" });
    fireEvent.pointerMove(chart, { clientX: 796, clientY: 100, pointerId: 1, pointerType: "touch" });
    fireEvent.pointerUp(chart, { clientX: 796, clientY: 100, pointerId: 1, pointerType: "touch" });

    expect(onWindowChange).not.toHaveBeenCalled();
    expect(onAddRegion).toHaveBeenCalledTimes(1);
  });

  it("resizes a region by its edge instead of zooming or marking", () => {
    chartBox();
    const onWindowChange = vi.fn();
    const onAddRegion = vi.fn();
    const onResizeRegion = vi.fn();

    renderWithProviders(
      <StackedStreamChart
        series={series()}
        window={{ from: 0, to: 599 }}
        onWindowChange={onWindowChange}
        regions={[region("r1", 200, 400)]}
        onAddRegion={onAddRegion}
        onResizeRegion={onResizeRegion}
      />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    // x 649 is 2 units from the 400 s edge (46 + 400/599*900 = 647), inside the handle band.
    // Default zoom mode: the handle still wins over zoom-to-span.
    fireEvent.pointerDown(chart, { clientX: 649, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerMove(chart, { clientX: 700, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerUp(chart, { clientX: 700, clientY: 100, pointerId: 1, pointerType: "mouse" });

    expect(onWindowChange).not.toHaveBeenCalled();
    expect(onAddRegion).not.toHaveBeenCalled();
    expect(onResizeRegion).toHaveBeenCalledTimes(1);
    expect(onResizeRegion).toHaveBeenCalledWith("r1", "end", expect.closeTo(435.3, 0));
  });

  it("commits an edge drag once, on release, and only where the pointer was let go", () => {
    chartBox();
    const onResizeRegion = vi.fn();

    renderWithProviders(
      <StackedStreamChart
        series={series()}
        window={{ from: 0, to: 599 }}
        onWindowChange={vi.fn()}
        regions={[region("r1", 200, 400)]}
        onResizeRegion={onResizeRegion}
      />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    // The overshoot that used to be the bug: x 250 is about 136 s, which put the dragged end
    // edge before the region's own start, and the region was deleted mid-drag - one frame of
    // pointer jitter away from a deliberate edit. Coming back to x 380 (~222 s, still inside
    // the region) then resized a region that was no longer there. What the release point is,
    // is the only edit the drag makes.
    fireEvent.pointerDown(chart, { clientX: 649, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerMove(chart, { clientX: 250, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerMove(chart, { clientX: 380, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerUp(chart, { clientX: 380, clientY: 100, pointerId: 1, pointerType: "mouse" });

    expect(onResizeRegion).toHaveBeenCalledTimes(1);
    expect(onResizeRegion).toHaveBeenCalledWith("r1", "end", expect.closeTo(222.3, 0));
  });

  it("does not resize on a jittery press that barely moves", () => {
    chartBox();
    const onResizeRegion = vi.fn();

    renderWithProviders(
      <StackedStreamChart
        series={series()}
        window={{ from: 0, to: 599 }}
        onWindowChange={vi.fn()}
        regions={[region("r1", 200, 400)]}
        onResizeRegion={onResizeRegion}
      />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    // A click meant for the middle of the region, or anywhere, that lands inside the handle
    // band and wobbles 3 px: under the old no-threshold rule that snapped the edge to the
    // pointer - up to 30 seconds of the recording when fully zoomed out.
    fireEvent.pointerDown(chart, { clientX: 649, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerMove(chart, { clientX: 652, clientY: 100, pointerId: 1, pointerType: "mouse" });
    // The preview line follows the drag, which is how the release point gets aimed at.
    expect(screen.getByTestId("resize-preview")).toBeInTheDocument();
    fireEvent.pointerUp(chart, { clientX: 652, clientY: 100, pointerId: 1, pointerType: "mouse" });

    expect(screen.queryByTestId("resize-preview")).not.toBeInTheDocument();
    expect(onResizeRegion).not.toHaveBeenCalled();
  });

  it("does not grab an edge that is off the visible plot", () => {
    chartBox();
    const onWindowChange = vi.fn();
    const onResizeRegion = vi.fn();

    renderWithProviders(
      <StackedStreamChart
        series={series(1200)}
        window={{ from: 400, to: 900 }}
        onWindowChange={onWindowChange}
        regions={[region("offL", 395, 500), region("offR", 600, 903.2)]}
        onResizeRegion={onResizeRegion}
      />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    // Zoomed to 400-900 s: offL's start edge draws at x 37 and offR's end at x 952, both
    // outside the plot column - there is no line or handle on screen to aim at - yet both
    // presses sit inside the 8-unit handle band of one of them. Neither may grab.
    fireEvent.pointerDown(chart, { clientX: 44, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerMove(chart, { clientX: 45, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerUp(chart, { clientX: 45, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerDown(chart, { clientX: 945, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerMove(chart, { clientX: 944, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerUp(chart, { clientX: 944, clientY: 100, pointerId: 1, pointerType: "mouse" });

    expect(onResizeRegion).not.toHaveBeenCalled();
  });

  it("shades regions across the stack and skips the ones off the visible window", () => {
    chartBox();

    const { container } = renderWithProviders(
      <StackedStreamChart
        series={series()}
        window={{ from: 300, to: 400 }}
        onWindowChange={vi.fn()}
        regions={[region("gone", 100, 200), region("here", 340, 360), region("away", 500, 600)]}
      />,
    );

    // Only the middle one crosses the zoomed 300-400 window; drawing the other two would pay
    // for off-screen paint on every zoom gesture.
    const bands = container.querySelectorAll('[data-testid="region-band"]');
    expect(bands).toHaveLength(1);
    expect(bands[0].querySelector("rect")).toHaveAttribute("fill", "#8b7fd6");
  });

  it("draws the proposed fill dashed over the panel it would replace", () => {
    chartBox();

    const { container } = renderWithProviders(
      <StackedStreamChart
        series={series()}
        window={{ from: 0, to: 599 }}
        onWindowChange={vi.fn()}
        previewFill={[
          { field: "heartrate", points: [[100, 150], [200, 160]] },
          { field: "power", points: [[300, 205], [400, 212]] },
        ]}
      />,
    );

    const lines = container.querySelectorAll('[data-testid="preview-line"]');
    expect(lines).toHaveLength(2);
    for (const line of lines) {
      expect(line).toHaveAttribute("stroke-dasharray", "4,3"); // a suggestion, not a fact
    }

    // Each line rides its own field's panel and scale: a heart-rate fill of 150-160 bpm draws
    // inside the HR band (y 6-118), a power fill of 205-212 W inside the power band (130-214).
    const ys = (d: string) =>
      d
        .split(/[ML]/)
        .filter((pair) => pair !== "")
        .map((pair) => Number(pair.split(",")[1]));
    for (const y of ys(lines[0].getAttribute("d") ?? "")) {
      expect(y).toBeGreaterThanOrEqual(6);
      expect(y).toBeLessThanOrEqual(118);
    }
    for (const y of ys(lines[1].getAttribute("d") ?? "")) {
      expect(y).toBeGreaterThanOrEqual(130);
      expect(y).toBeLessThanOrEqual(214);
    }
  });

  it("gives a too-high proposed fill room to read as too high", () => {
    chartBox();

    const { container } = renderWithProviders(
      <StackedStreamChart
        series={series()} // a flat 130 bpm everywhere
        window={{ from: 0, to: 599 }}
        onWindowChange={vi.fn()}
        previewFill={[{ field: "heartrate", points: [[0, 130], [299, 190], [599, 130]] }]}
      />,
    );

    // The preview exists to warn about exactly this: a fill 60 bpm above the trace. Kept to the
    // data's domain it would draw above the panel's top and clip away, warning about nothing;
    // the preview widens the domain, so the whole hump lands inside the panel.
    const line = container.querySelector('[data-testid="preview-line"]');
    const ys = (line?.getAttribute("d") ?? "")
      .split(/[ML]/)
      .filter((pair) => pair !== "")
      .map((pair) => Number(pair.split(",")[1]));
    expect(ys).toHaveLength(3);
    for (const y of ys) {
      expect(y).toBeGreaterThanOrEqual(6);
      expect(y).toBeLessThanOrEqual(118);
    }
  });

  it("draws a conflicted region in the warning colour", () => {
    chartBox();

    const { container } = renderWithProviders(
      <StackedStreamChart
        series={series()}
        window={{ from: 0, to: 599 }}
        onWindowChange={vi.fn()}
        regions={[region("hit", 100, 200)]}
        conflictedRegionIds={new Set(["hit"])}
      />,
    );

    const band = container.querySelector('[data-testid="region-band"]');
    expect(band?.querySelector("rect")).toHaveAttribute("fill", "var(--danger, #c0392b)");
  });

  it("shades repaired seconds behind the regions, and skips ranges off the visible window", () => {
    chartBox();

    const { container } = renderWithProviders(
      <StackedStreamChart
        series={series(1200)}
        window={{ from: 520, to: 800 }}
        onWindowChange={vi.fn()}
        appliedRanges={[[0, 100], [600, 700]]}
        regions={[region("hit", 620, 640)]}
        conflictedRegionIds={new Set(["hit"])}
      />,
    );

    // Only the 600-700 repair crosses the zoomed 520-800 window. The applied band draws first:
    // repaired seconds are context for reading the traces, so a region put over them still
    // reads - in paint order before the panel says so in words - as sitting on top of a fix.
    const shading = container.querySelectorAll('[data-testid="applied-band"], [data-testid="region-band"]');
    expect(shading).toHaveLength(2);
    expect(shading[0]).toHaveAttribute("data-testid", "applied-band");
    expect(shading[0]).toHaveAttribute("fill", "var(--ink3)");
  });

  it("treats a tap and a short drag as neither a zoom nor a pan", () => {
    chartBox();
    const onWindowChange = vi.fn();

    renderWithProviders(
      <StackedStreamChart series={series()} window={{ from: 0, to: 599 }} onWindowChange={onWindowChange} />,
    );

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    fireEvent.pointerDown(chart, { clientX: 400, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerMove(chart, { clientX: 402, clientY: 100, pointerId: 1, pointerType: "mouse" });
    fireEvent.pointerUp(chart, { clientX: 402, clientY: 100, pointerId: 1, pointerType: "mouse" });

    expect(onWindowChange).not.toHaveBeenCalled();
  });
});
