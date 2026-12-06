package com.cadence.api.mcp.tools.athletes;

import com.cadence.api.athletes.ThresholdRebuildJobService;
import com.cadence.api.athletes.dto.ThresholdRebuildJobResponse;
import com.cadence.api.mcp.dispatch.McpScopes;
import com.cadence.api.mcp.dispatch.McpToolAuthorizer;
import com.cadence.api.security.AccessGuard;
import org.springframework.ai.mcp.annotation.McpTool;
import org.springframework.ai.mcp.annotation.McpToolParam;
import org.springframework.stereotype.Component;

/** The MCP counterpart of {@code GET /v1/athletes/{id}/threshold-rebuild-jobs/{job_id}} - so a
 * client that ran merge_activities can tell when the queued rebuild has finished. */
@Component
public class ThresholdRebuildJobTools {

	private final ThresholdRebuildJobService jobService;
	private final AccessGuard accessGuard;
	private final McpToolAuthorizer authorizer;

	public ThresholdRebuildJobTools(ThresholdRebuildJobService jobService, AccessGuard accessGuard,
			McpToolAuthorizer authorizer) {
		this.jobService = jobService;
		this.accessGuard = accessGuard;
		this.authorizer = authorizer;
	}

	@McpTool(name = "get_threshold_rebuild_job", description = "Progress of a background threshold-"
			+ "history/TSS rebuild, by the thresholdRebuildJobId merge_activities returned. status is "
			+ "queued, processing, ready (finished - thresholds and TSS are up to date) or failed. "
			+ "While processing, phase is the step running (ftp, critical_run_power, threshold_pace, "
			+ "then tss) and processedItems/totalItems count activities within that step.",
			annotations = @McpTool.McpAnnotations(
					readOnlyHint = true, destructiveHint = false, idempotentHint = true, openWorldHint = false))
	public ThresholdRebuildJobResponse getThresholdRebuildJob(
			@McpToolParam(description = "The job id, e.g. trb_xxxxxxxxxxxx", required = true) String jobId) {
		authorizer.requireScope(McpScopes.ACTIVITIES_READ);
		String athleteId = accessGuard.effectiveAthleteId();
		accessGuard.requireRead(athleteId);
		return jobService.getJob(athleteId, jobId);
	}
}
