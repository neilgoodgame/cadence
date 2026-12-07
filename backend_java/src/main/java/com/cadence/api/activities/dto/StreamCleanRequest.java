package com.cadence.api.activities.dto;

import com.cadence.api.activities.ActivityStreamFlagService.Kind;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.NotNull;
import java.util.List;
import java.util.Map;

/** POST /v1/activities/{id}/streams/clean request body (issue #636, part 3): {@link
 * RepairProposalRequest}'s fields plus {@code preview} and, optionally, the stats of the
 * proposal the caller reviewed - if the data has since changed so they no longer match, the
 * request is refused with a 409. */
public record StreamCleanRequest(@NotBlank String field, @NotNull Object segments, Kind kind,
		Map<String, Number> params, String method, Integer interpolateMaxS, Boolean preview,
		Boolean excludeFromHrMetrics, List<ProposalStat> proposalStats) {

	public record ProposalStat(Double meanDelta, Integer maxAbsDelta) {
	}

	public boolean previewOrDefault() {
		return preview != null && preview;
	}

	public boolean excludeFromHrMetricsOrDefault() {
		return excludeFromHrMetrics != null && excludeFromHrMetrics;
	}
}
