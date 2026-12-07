package com.cadence.api.athletes.dto;

import com.cadence.api.athletes.ThresholdRebuildJob;
import com.cadence.api.athletes.ThresholdRebuildJobStatus;
import java.time.Instant;
import java.time.LocalDate;
import java.util.List;

/** GET /v1/athletes/{id}/threshold-rebuild-jobs/{job_id}. {@code phase}/{@code processedItems}/
 * {@code totalItems} describe the step in progress: each threshold field's ledger in turn, then
 * {@code "tss"} - the counts restart at each phase. */
public record ThresholdRebuildJobResponse(String id, ThresholdRebuildJobStatus status, String phase,
		int processedItems, Integer totalItems, String errorMessage, String activityId, List<String> fields,
		LocalDate fromDate, Instant createdAt, Instant startedAt, Instant completedAt, String object) {

	public static ThresholdRebuildJobResponse from(ThresholdRebuildJob job) {
		return new ThresholdRebuildJobResponse(job.getId(), job.getStatus(), job.getPhase(), job.getProcessedItems(),
				job.getTotalItems(), job.getErrorMessage(), job.getActivity() == null ? null : job.getActivity().getId(),
				job.getFields(), job.getFromDate(), job.getCreatedAt(), job.getStartedAt(), job.getCompletedAt(),
				"threshold_rebuild_job");
	}
}
