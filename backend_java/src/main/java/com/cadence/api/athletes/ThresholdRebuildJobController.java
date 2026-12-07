package com.cadence.api.athletes;

import com.cadence.api.athletes.dto.ThresholdRebuildJobResponse;
import com.cadence.api.security.AccessGuard;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RestController;

/** Progress of a {@link ThresholdRebuildJob} - what the merge dialog polls when the athlete
 * chooses to wait for the rebuild. Same polling contract as Django's best-effort recompute job:
 * a Retry-After header (seconds) while the job is unfinished. */
@RestController
public class ThresholdRebuildJobController {

	static final int RETRY_AFTER_SECONDS = 2;

	private final ThresholdRebuildJobService jobService;
	private final AccessGuard accessGuard;

	public ThresholdRebuildJobController(ThresholdRebuildJobService jobService, AccessGuard accessGuard) {
		this.jobService = jobService;
		this.accessGuard = accessGuard;
	}

	@GetMapping("/v1/athletes/{id}/threshold-rebuild-jobs/{jobId}")
	public ResponseEntity<ThresholdRebuildJobResponse> getJob(@PathVariable String id, @PathVariable String jobId) {
		accessGuard.requireRead(id);
		ThresholdRebuildJobResponse job = jobService.getJob(id, jobId);
		ResponseEntity.BodyBuilder response = ResponseEntity.ok();
		if (!job.status().isFinished()) {
			response.header("Retry-After", String.valueOf(RETRY_AFTER_SECONDS));
		}
		return response.body(job);
	}
}
