/** The three series the analysis charts can show, and which stream a repair of each would write.
 * Kept out of `EditDataLink` so that file exports only components (fast refresh), and shared by
 * both chart shapes rather than restated in each. */

export type ChartMetric = "power" | "heartrate" | "cadence";

/** Cadence has no repair path of its own, so the Cadence tab opens the heart-rate editor, where the
 * 2 x cadence guide is drawn and where a cadence lock gets repaired. */
export function editorFieldFor(metric: ChartMetric): "heartrate" | "power" {
  return metric === "power" ? "power" : "heartrate";
}
