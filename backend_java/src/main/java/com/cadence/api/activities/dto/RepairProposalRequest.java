package com.cadence.api.activities.dto;

import com.cadence.api.activities.ActivityStreamFlagService.Kind;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.NotNull;
import java.util.Map;

/** POST /v1/activities/{id}/streams/repair-proposal request body (issue #636, part 2).
 * {@code segments} is a list of {@code [startT, endT]} pairs or the literal {@code "flagged"}
 * (parsed by {@code ActivityStreamPatchService#parseSegments}, like the patch request).
 * {@code kind} (required then) and {@code params} (detector thresholds, named after
 * {@code FlagParams}' snake_case fields) only apply to {@code "flagged"}. {@code method} is
 * {@code auto} (default), {@code interpolate} or {@code model}. */
public record RepairProposalRequest(@NotBlank String field, @NotNull Object segments, Kind kind,
		Map<String, Number> params, String method, Integer interpolateMaxS) {
}
