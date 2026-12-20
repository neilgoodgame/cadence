/** Calendar days from today to an ISO "YYYY-MM-DD" date - negative if it's in the past. Compares
 * local midnights, not instants, so "today" is always 0 regardless of time of day. */
export function daysUntil(dateStr: string): number {
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  return Math.round((new Date(dateStr + "T00:00:00").getTime() - today.getTime()) / 86_400_000);
}

/** Today's local calendar date as "YYYY-MM-DD" - for the date inputs the API wants
 * (installed_on / retired_on). Built from local parts, not toISOString(), which is UTC. */
export function todayIso(): string {
  const d = new Date();
  const month = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${d.getFullYear()}-${month}-${day}`;
}
