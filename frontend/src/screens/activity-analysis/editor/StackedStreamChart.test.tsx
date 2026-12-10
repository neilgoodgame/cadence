// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { renderWithProviders } from "../../../test/renderWithProviders";
import { StackedStreamChart } from "./StackedStreamChart";
import type { EditorSeries } from "./seriesMath";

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
 * viewBox is 960x486, so a box of the same size means a client coordinate is a viewBox one. */
function chartBox() {
  const box = { left: 0, top: 0, width: 960, height: 486, bottom: 0, right: 960, x: 0, y: 0, toJSON: () => ({}) };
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

  it("keeps the crosshair off the overview strip, whose clock is a different one", () => {
    chartBox();

    renderWithProviders(<StackedStreamChart series={series()} window={{ from: 0, to: 599 }} onWindowChange={vi.fn()} />);

    const chart = screen.getByRole("img", { name: /stacked on one time axis/ });
    fireEvent.pointerMove(chart, { clientX: 480, clientY: 440, pointerId: 1, pointerType: "mouse" });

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
