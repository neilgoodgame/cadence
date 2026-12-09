package com.cadence.api.activities.dto;

import com.cadence.api.activities.DeferredThresholdRebuild;
import com.fasterxml.jackson.annotation.JsonUnwrapped;

/** Issue #652: an action's own response, flattened, plus what happened to the threshold-ledger/TSS
 * rebuild it queued - the same {@code threshold_rebuild} / {@code threshold_rebuild_job_id} pair
 * a merge's response carries (issue #648). {@code threshold_rebuild} is {@code queued} (poll the
 * job) or {@code not_needed}; both are null for a preview, which changes nothing. Django adds the
 * same two keys to the same responses. */
public record WithThresholdRebuild<T>(@JsonUnwrapped T result, String thresholdRebuild,
		String thresholdRebuildJobId) {

	public static <T> WithThresholdRebuild<T> of(T result, DeferredThresholdRebuild.Outcome outcome) {
		return new WithThresholdRebuild<>(result, outcome.status(), outcome.jobId());
	}

	public static <T> WithThresholdRebuild<T> preview(T result) {
		return new WithThresholdRebuild<>(result, null, null);
	}
}
