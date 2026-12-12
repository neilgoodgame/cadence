import { ApiError } from "../../api/types";
import type { RepairMethod, RepairProposalSegment } from "../../api/types";

/** Issue #671 PR 4. The pieces the activity page's DATA QUALITY card and the stream editor
 * share for reviewing and writing repairs. Kept out of both .tsx files so neither can drift
 * from the other's wording, the way FlagControls/flagControlsModel split did in PR 3. */

export function errorMessage(err: unknown): string {
  return err instanceof ApiError ? err.message : "Something went wrong. Try again.";
}

export const METHOD_LABELS: Record<RepairMethod, string> = {
  auto: "Auto",
  interpolate: "Interpolate",
  model: "From power model",
};

export const FALLBACK_NOTES: Record<NonNullable<RepairProposalSegment["fallback"]>, string> = {
  no_power: "no power stream, so interpolated instead",
  no_model: "no trustworthy power model for this activity, so interpolated instead",
};
