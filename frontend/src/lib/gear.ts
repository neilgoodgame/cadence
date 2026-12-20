import type { Component, Installation, Shoe } from "../api/types";

export type WearStatus = "good" | "soon" | "replace";

export const WEAR_STATUS_COLOR: Record<WearStatus, string> = {
  good: "#2fa66a",
  soon: "#f0a02e",
  replace: "#e0442e",
};

export const WEAR_STATUS_LABEL: Record<WearStatus, string> = {
  good: "Good",
  soon: "Soon",
  replace: "Replace",
};

/** Warning fraction at which "soon" starts. Shoes keep the original 85% (design prototype);
 * components use the 90% from issue #690. */
const SHOE_SOON_AT = 0.85;
export const COMPONENT_SOON_AT = 0.9;

function wearStatusFromFraction(fraction: number, soonAt: number = SHOE_SOON_AT): WearStatus {
  if (fraction >= 1.0) return "replace";
  if (fraction >= soonAt) return "soon";
  return "good";
}

/** No server-side computed wear state exists (confirmed against both backends) - km/limit_km
 * thresholds taken from the design prototype: >=100% replace, >=85% soon, else good. */
export function wearStatus(km: number, limitKm: number): WearStatus {
  if (limitKm <= 0) return "good";
  return wearStatusFromFraction(km / limitKm);
}

/** Shared ordering for every place shoes are listed (the gear screen's grid/table and the
 * activity header's shoe picker) - manufacturer first, then name, both case-insensitive. */
export function sortShoesByManufacturerAndName<T extends Pick<Shoe, "manufacturer" | "name">>(shoes: T[]): T[] {
  return [...shoes].sort(
    (a, b) => a.manufacturer.localeCompare(b.manufacturer) || a.name.localeCompare(b.name),
  );
}

/** Which of the three wear axes a component's single wear bar tracks. */
export type WearAxis = "km" | "hours" | "days";

export interface ComponentWear {
  axis: WearAxis;
  /** used / limit for the picked axis, uncapped (can exceed 1). */
  fraction: number;
}

/** The currently-open fitting: the last installations entry with removed_on null (entries are
 * oldest-first). Null when the part is unfitted - which includes retired parts, since retiring
 * closes the fitting. */
export function currentInstallation(component: Component): Installation | null {
  if (component.retired_on) return null;
  const open = [...component.installations].reverse().find((i) => i.removed_on === null);
  return open ?? null;
}

/** Days the CURRENT fitting has been open (0 = fitted today; a future installed_on clamps to
 * 0), or null when the part is unfitted. Compares local midnights like dates.daysUntil. */
export function fittingAgeDays(component: Component, now: Date = new Date()): number | null {
  const fitting = currentInstallation(component);
  if (!fitting) return null;
  const start = new Date(`${fitting.installed_on}T00:00:00`);
  const end = new Date(now);
  end.setHours(0, 0, 0, 0);
  return Math.max(0, Math.round((end.getTime() - start.getTime()) / 86_400_000));
}

/** True while a limit counts toward wear: null and <=0 both mean "no limit set" (a cleared
 * limit is PATCHed as 0 - the API can't express clearing with null). */
function limitActive(limit: number | null): limit is number {
  return limit != null && limit > 0;
}

/**
 * The component's single wear bar: the axis CLOSEST to its limit (highest used/limit fraction)
 * among km, hours and days. Only axes with an active limit count; the days axis compares the
 * current fitting's age against limit_days and only exists while the part is fitted. Null when
 * retired (no bar shown) or when no limit is set at all.
 */
export function componentWear(component: Component, now: Date = new Date()): ComponentWear | null {
  if (component.retired_on) return null;
  const ageDays = fittingAgeDays(component, now);
  const axes: { axis: WearAxis; used: number; limit: number | null }[] = [
    { axis: "km", used: component.km, limit: component.limit_km },
    { axis: "hours", used: component.hours, limit: component.limit_hours },
    ...(ageDays !== null ? [{ axis: "days" as const, used: ageDays, limit: component.limit_days }] : []),
  ];
  let best: ComponentWear | null = null;
  for (const a of axes) {
    if (!limitActive(a.limit)) continue;
    const fraction = a.used / a.limit;
    if (!best || fraction > best.fraction) best = { axis: a.axis, fraction };
  }
  return best;
}

/** Wear status for the row/banner colouring, at the component threshold (warn from 90%).
 * Null for retired parts and for parts with no limits - neither shows a wear state. */
export function componentWearStatus(component: Component, now: Date = new Date()): WearStatus | null {
  const wear = componentWear(component, now);
  return wear ? wearStatusFromFraction(wear.fraction, COMPONENT_SOON_AT) : null;
}

/** "86% - by hours" (issue #690 label format). */
export function formatComponentWearLabel(wear: ComponentWear): string {
  return `${Math.round(wear.fraction * 100)}% - by ${wear.axis}`;
}

/** Hours with at most 1 decimal: 78 -> "78", 78.04 -> "78", 78.5 -> "78.5". */
function formatHours(hours: number): string {
  const rounded = Math.round(hours * 10) / 10;
  return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1);
}

/**
 * The ComponentRow totals line: "2,140 km · 78 h · 41 rides · 9 weeks" - thousands separators
 * on km, hours with at most 1 decimal, rides, then the age of the CURRENT fitting in whole
 * weeks (omitted when the part is unfitted or the fitting is under a week old).
 */
export function formatComponentTotals(component: Component, now: Date = new Date()): string {
  const parts = [
    `${component.km.toLocaleString("en-GB")} km`,
    `${formatHours(component.hours)} h`,
    `${component.rides} rides`,
  ];
  const ageDays = fittingAgeDays(component, now);
  if (ageDays !== null && ageDays >= 7) {
    parts.push(`${Math.floor(ageDays / 7)} weeks`);
  }
  return parts.join(" · ");
}

/** A component's display name: its own name, else "{brand} {model}" (extra/trailing spaces
 * trimmed), else the humanised type. */
export function componentDisplayName(component: Component): string {
  const name = (component.name ?? "").trim();
  if (name) return name;
  const brandModel = `${component.brand ?? ""} ${component.model ?? ""}`.replace(/\s+/g, " ").trim();
  if (brandModel) return brandModel;
  return component.type.replace(/_/g, " ");
}
