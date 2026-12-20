import { describe, expect, it } from "vitest";
import {
  componentDisplayName,
  componentWear,
  componentWearStatus,
  currentInstallation,
  formatComponentTotals,
  sortShoesByManufacturerAndName,
} from "./gear";
import type { Component } from "../api/types";

function shoe(manufacturer: string, name: string) {
  return { manufacturer, name };
}

describe("sortShoesByManufacturerAndName", () => {
  it("orders by manufacturer first, then name", () => {
    const shoes = [shoe("Nike", "Zoom Fly"), shoe("Hoka", "Rocket X"), shoe("Nike", "Pegasus")];

    expect(sortShoesByManufacturerAndName(shoes).map((s) => `${s.manufacturer} ${s.name}`)).toEqual([
      "Hoka Rocket X",
      "Nike Pegasus",
      "Nike Zoom Fly",
    ]);
  });

  it("does not mutate the input array", () => {
    const shoes = [shoe("Nike", "Zoom Fly"), shoe("Hoka", "Rocket X")];
    const original = [...shoes];

    sortShoesByManufacturerAndName(shoes);

    expect(shoes).toEqual(original);
  });
});

/** The wear-pick / totals tests pin "now" and build installed_on dates relative to it, so the
 * age maths doesn't drift with the calendar. */
const NOW = new Date("2026-12-20T12:00:00");

function daysAgo(n: number): string {
  const d = new Date(NOW);
  d.setDate(d.getDate() - n);
  const pad = (x: number) => String(x).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function component(overrides: Partial<Component> = {}): Component {
  return {
    id: "cmp_1",
    type: "chain",
    brand: "",
    name: "Chain",
    model: "",
    km: 0,
    hours: 0,
    rides: 0,
    limit_km: null,
    limit_hours: null,
    limit_days: null,
    retired_on: null,
    current_bike_id: "bike_1",
    installations: [{ bike_id: "bike_1", installed_on: daysAgo(63), removed_on: null }],
    ...overrides,
  };
}

describe("componentWear", () => {
  it("picks the axis closest to its limit as a fraction", () => {
    const c = component({ km: 2140, hours: 78.5, limit_km: 4000, limit_hours: 80, limit_days: 90 });

    expect(componentWear(c, NOW)).toEqual({ axis: "hours", fraction: 78.5 / 80 });
  });

  it("ignores axes without a limit", () => {
    // km would be 99% through its limit, but with limit_km null only the hours axis counts.
    const c = component({ km: 990, hours: 30, limit_hours: 100, limit_days: null });

    expect(componentWear(c, NOW)).toEqual({ axis: "hours", fraction: 0.3 });
  });

  it("treats limit 0 as no limit (a cleared limit PATCHes as 0)", () => {
    expect(componentWear(component({ km: 500, limit_km: 0 }), NOW)).toBeNull();
  });

  it("returns null with no limits at all", () => {
    expect(componentWear(component({ km: 1200, hours: 40, rides: 20 }), NOW)).toBeNull();
  });

  it("returns null for a retired component (no wear bar)", () => {
    const c = component({
      retired_on: daysAgo(2),
      km: 3900,
      limit_km: 4000,
      installations: [{ bike_id: "bike_1", installed_on: daysAgo(63), removed_on: daysAgo(2) }],
    });

    expect(componentWear(c, NOW)).toBeNull();
    expect(componentWearStatus(c, NOW)).toBeNull();
  });

  it("measures the days axis against the CURRENT fitting's age", () => {
    // 30 days into a 28-day time limit while km/hours are far from theirs.
    const c = component({
      km: 100,
      hours: 5,
      limit_km: 4000,
      limit_hours: 80,
      limit_days: 28,
      installations: [{ bike_id: "bike_1", installed_on: daysAgo(30), removed_on: null }],
    });

    expect(componentWear(c, NOW)).toEqual({ axis: "days", fraction: 30 / 28 });
  });

  it("drops the days axis when the part is unfitted (last fitting closed)", () => {
    const c = component({
      current_bike_id: null,
      km: 100,
      limit_km: 4000,
      limit_days: 28,
      installations: [
        { bike_id: "bike_a", installed_on: "2026-08-01", removed_on: "2026-11-01" },
        { bike_id: "bike_b", installed_on: "2026-11-01", removed_on: "2026-12-01" },
      ],
    });

    expect(currentInstallation(c)).toBeNull();
    expect(componentWear(c, NOW)).toEqual({ axis: "km", fraction: 0.025 });
  });

  it("uses the last open installation as the current fitting", () => {
    const c = component({
      installations: [
        { bike_id: "bike_a", installed_on: "2026-08-01", removed_on: "2026-11-01" },
        { bike_id: "bike_b", installed_on: "2026-11-01", removed_on: null },
      ],
    });

    expect(currentInstallation(c)?.bike_id).toBe("bike_b");
  });

  it("warns from 90% on components, not the shoes' 85%", () => {
    const almost = component({ km: 3500, limit_km: 4000 }); // 87.5%
    const over = component({ km: 3700, limit_km: 4000 }); // 92.5%

    expect(componentWearStatus(almost, NOW)).toBe("good");
    expect(componentWearStatus(over, NOW)).toBe("soon");
  });
});

describe("formatComponentTotals", () => {
  it("formats km with separators, hours with at most 1 decimal, and the fitting age", () => {
    const c = component({ km: 2140, hours: 78.5, rides: 41 });

    expect(formatComponentTotals(c, NOW)).toBe("2,140 km · 78.5 h · 41 rides · 9 weeks");
  });

  it("renders whole hours without a decimal", () => {
    const c = component({ km: 12_345, hours: 78, rides: 120, installations: [] , current_bike_id: null });

    expect(formatComponentTotals(c, NOW)).toBe("12,345 km · 78 h · 120 rides");
  });

  it("omits the age for an unfitted part and under a whole week fitted", () => {
    const fresh = component({ installations: [{ bike_id: "bike_1", installed_on: daysAgo(3), removed_on: null }] });

    expect(formatComponentTotals(fresh, NOW)).toBe("0 km · 0 h · 0 rides");
  });
});

describe("componentDisplayName", () => {
  it("prefers the name", () => {
    expect(componentDisplayName(component({ name: "Rear tire" }))).toBe("Rear tire");
  });

  it("falls back to brand + model trimmed when the name is empty", () => {
    expect(componentDisplayName(component({ name: "", brand: "Shimano", model: "CN-HG601" }))).toBe("Shimano CN-HG601");
    expect(componentDisplayName(component({ name: "", brand: "Shimano", model: "" }))).toBe("Shimano");
  });

  it("falls back to the humanised type when nothing else is set", () => {
    expect(componentDisplayName(component({ name: "", brand: "", model: "", type: "tyre_rear" }))).toBe("tyre rear");
  });
});
