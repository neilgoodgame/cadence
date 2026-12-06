package com.cadence.api.athletes;

import com.fasterxml.jackson.annotation.JsonValue;

/** {@link ThresholdRebuildJob}'s lifecycle - the same four states as Django's
 * BestEffortRecomputeJob and the export/import jobs, so the frontend polls them all alike. */
public enum ThresholdRebuildJobStatus {
	QUEUED, PROCESSING, READY, FAILED;

	@JsonValue
	public String wireValue() {
		return name().toLowerCase();
	}

	public boolean isFinished() {
		return this == READY || this == FAILED;
	}
}
