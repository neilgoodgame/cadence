package com.cadence.api.activities;

import com.cadence.api.activities.ActivityStreamFlagService.Kind;
import com.cadence.api.activities.dto.ActivityResponse;
import com.cadence.api.activities.dto.ActivityWorkoutMatchCandidateResponse;
import com.cadence.api.activities.dto.DetachSourceRequest;
import com.cadence.api.activities.dto.DetachSourceResponse;
import com.cadence.api.activities.dto.WithThresholdRebuild;
import com.cadence.api.activities.dto.MergeActivitiesRequest;
import com.cadence.api.activities.dto.OverlapPairResponse;
import com.cadence.api.activities.dto.SetPrimarySourceRequest;
import com.cadence.api.activities.dto.RepairProposalRequest;
import com.cadence.api.activities.dto.StreamCleanRequest;
import com.cadence.api.activities.dto.StreamPatchRequest;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.common.error.ValidationException;
import com.cadence.api.common.paging.CursorPage;
import com.cadence.api.security.AccessGuard;
import com.cadence.api.workouts.WorkoutMatchScanService;
import jakarta.validation.Valid;
import java.time.LocalDate;
import java.util.List;
import java.util.Map;
import org.springframework.format.annotation.DateTimeFormat;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PatchMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.ResponseStatus;
import org.springframework.web.bind.annotation.RestController;

@RestController
public class ActivityController {

	private final ActivityService activityService;
	private final TssRecomputeService tssRecomputeService;
	private final DerivedStatsRecomputeService derivedStatsRecomputeService;
	private final WorkoutMatchScanService workoutMatchScanService;
	private final ActivityOverlapService activityOverlapService;
	private final ActivityMergeService activityMergeService;
	private final ActivityUnmergeService activityUnmergeService;
	private final ActivitySourceService activitySourceService;
	private final ActivityStreamFlagService activityStreamFlagService;
	private final ActivityStreamPatchService activityStreamPatchService;
	private final ActivityStreamRepairProposalService activityStreamRepairProposalService;
	private final ActivityStreamCleanService activityStreamCleanService;
	private final AccessGuard accessGuard;
	private final DeferredThresholdRebuild deferredRebuild;

	public ActivityController(ActivityService activityService, TssRecomputeService tssRecomputeService,
			DerivedStatsRecomputeService derivedStatsRecomputeService, WorkoutMatchScanService workoutMatchScanService,
			ActivityOverlapService activityOverlapService, ActivityMergeService activityMergeService,
			ActivityUnmergeService activityUnmergeService, ActivitySourceService activitySourceService,
			ActivityStreamFlagService activityStreamFlagService, ActivityStreamPatchService activityStreamPatchService,
			ActivityStreamRepairProposalService activityStreamRepairProposalService,
			ActivityStreamCleanService activityStreamCleanService, AccessGuard accessGuard,
			DeferredThresholdRebuild deferredRebuild) {
		this.activityService = activityService;
		this.tssRecomputeService = tssRecomputeService;
		this.derivedStatsRecomputeService = derivedStatsRecomputeService;
		this.workoutMatchScanService = workoutMatchScanService;
		this.activityOverlapService = activityOverlapService;
		this.activityMergeService = activityMergeService;
		this.activityUnmergeService = activityUnmergeService;
		this.activitySourceService = activitySourceService;
		this.activityStreamFlagService = activityStreamFlagService;
		this.activityStreamPatchService = activityStreamPatchService;
		this.activityStreamRepairProposalService = activityStreamRepairProposalService;
		this.activityStreamCleanService = activityStreamCleanService;
		this.accessGuard = accessGuard;
		this.deferredRebuild = deferredRebuild;
	}

	@GetMapping("/v1/activities")
	public CursorPage<ActivityResponse> listActivities(
			@RequestParam(required = false) String q,
			@RequestParam(required = false) String sort,
			@RequestParam(required = false) Sport sport,
			@RequestParam(required = false) Environment environment,
			@RequestParam(required = false) String tag,
			@RequestParam(name = "bike_id", required = false) String bikeId,
			@RequestParam(name = "shoe_id", required = false) String shoeId,
			@RequestParam(required = false) @DateTimeFormat(iso = DateTimeFormat.ISO.DATE) LocalDate after,
			@RequestParam(required = false) @DateTimeFormat(iso = DateTimeFormat.ISO.DATE) LocalDate before,
			@RequestParam(defaultValue = "50") int limit,
			@RequestParam(required = false) String cursor) {
		String athleteId = accessGuard.effectiveAthleteId();
		accessGuard.requireRead(athleteId);
		int effectiveLimit = Math.max(1, Math.min(limit, 200));
		String effectiveQuery = mergeSortIntoQuery(q, sort);
		return activityService.list(athleteId, effectiveQuery, sport, environment, tag, after, before, cursor, effectiveLimit, bikeId, shoeId);
	}

	/** Issue #498's detection backbone: pairs of this athlete's activities whose recorded
	 * intervals intersect - see {@link ActivityOverlapRepository}'s Javadoc for the full design. */
	@GetMapping("/v1/activities/overlaps")
	public CursorPage<OverlapPairResponse> listOverlaps(
			@RequestParam(name = "activityId", required = false) String activityId,
			@RequestParam(required = false) Sport sport,
			@RequestParam(name = "crossSport", defaultValue = "false") boolean crossSport,
			@RequestParam(required = false) String device,
			@RequestParam(name = "otherDevice", required = false) String otherDevice,
			@RequestParam(required = false) Environment environment,
			@RequestParam(required = false) @DateTimeFormat(iso = DateTimeFormat.ISO.DATE) LocalDate from,
			@RequestParam(required = false) @DateTimeFormat(iso = DateTimeFormat.ISO.DATE) LocalDate to,
			@RequestParam(name = "minDurationSeconds", required = false) Integer minDurationSeconds,
			@RequestParam(name = "otherHas", required = false) List<String> otherHas,
			@RequestParam(name = "minOverlapPct", required = false) Double minOverlapPct,
			@RequestParam(name = "maxStartDeltaSeconds", required = false) Long maxStartDeltaSeconds,
			@RequestParam(name = "includeResolved", defaultValue = "false") boolean includeResolved,
			@RequestParam(defaultValue = "50") int limit,
			@RequestParam(required = false) String cursor) {
		String athleteId = accessGuard.effectiveAthleteId();
		accessGuard.requireRead(athleteId);
		int effectiveLimit = Math.max(1, Math.min(limit, 200));
		return activityOverlapService.findOverlaps(athleteId, activityId, sport, crossSport, device, otherDevice,
				environment, from, to, minDurationSeconds, otherHas != null ? otherHas : List.of(), minOverlapPct,
				maxStartDeltaSeconds, includeResolved, cursor, effectiveLimit);
	}

	@GetMapping("/v1/activities/{id}")
	public ActivityResponse getActivity(@PathVariable String id) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireRead(activity.getAthlete().getId());
		return activityService.toResponse(activity);
	}

	@PatchMapping("/v1/activities/{id}")
	public ActivityResponse updateActivity(@PathVariable String id, @RequestBody Map<String, Object> body) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireWrite(activity.getAthlete().getId());
		Activity updated = activityService.updateActivity(activity, body);
		return activityService.toResponse(updated);
	}

	/** Ranks the athlete's own workout library against this activity's actual power stream - the
	 * reverse direction of WorkoutMatchScan (that scans an athlete's activities for a given
	 * workout; this scans an athlete's workouts for a given activity). Cheap enough to run
	 * synchronously, unlike the forward direction: one activity's record stream, fetched once by
	 * rankWorkoutsForActivity, against however many workouts survive the duration/scannability
	 * pre-filters. Purely a suggestion list - applying a match is still the existing manual
	 * PATCH's workoutId. */
	@GetMapping("/v1/activities/{id}/workout-match-candidates")
	public List<ActivityWorkoutMatchCandidateResponse> getWorkoutMatchCandidates(
			@PathVariable String id, @RequestParam(required = false) Integer toleranceSeconds) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireRead(activity.getAthlete().getId());
		if (toleranceSeconds != null && toleranceSeconds < 0) {
			throw new ValidationException("Must not be negative.", "toleranceSeconds");
		}
		List<WorkoutMatchScanService.RankedWorkout> ranked = toleranceSeconds != null
				? workoutMatchScanService.findCandidateWorkoutsForActivity(activity, toleranceSeconds)
				: workoutMatchScanService.findCandidateWorkoutsForActivity(activity);
		return ranked.stream()
				.map(candidate -> new ActivityWorkoutMatchCandidateResponse(candidate.workout().getId(),
						candidate.workout().getName(), candidate.correlation(), candidate.coverage(), candidate.impliedFtp(),
						Math.abs(candidate.workout().getDuration() - activity.getMovingTime())))
				.toList();
	}

	@DeleteMapping("/v1/activities")
	@ResponseStatus(HttpStatus.NO_CONTENT)
	public void deleteAllActivities() {
		String athleteId = accessGuard.effectiveAthleteId();
		accessGuard.requireWrite(athleteId);
		activityService.deleteAllActivities(athleteId);
	}

	@PostMapping("/v1/activities/{id}/recompute-tss")
	public ActivityResponse recomputeTss(@PathVariable String id) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireWrite(activity.getAthlete().getId());
		tssRecomputeService.recomputeForActivity(id);
		return activityService.toResponse(activityService.getActivity(id));
	}

	@PostMapping("/v1/activities/{id}/recompute-stats")
	public ActivityResponse recomputeStats(@PathVariable String id) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireWrite(activity.getAthlete().getId());
		derivedStatsRecomputeService.recomputeForActivity(id);
		return activityService.toResponse(activityService.getActivity(id));
	}

	/** Issue #501 (phase 1): {@code id} is the merge target. See
	 * {@link ActivityMergeService#runMerge} for the orchestration; {@code preview=true} runs the
	 * real merge inside a rolled-back transaction, so its result can never disagree with a later
	 * real merge of the same request. Returns the service's own result record directly rather
	 * than a dedicated dto - its shape already is the API response. */
	@PostMapping("/v1/activities/{id}/merge")
	public ActivityMergeService.MergeResult mergeActivity(@PathVariable String id,
			@Valid @RequestBody MergeActivitiesRequest request) {
		Activity target = activityService.getActivity(id);
		accessGuard.requireWrite(target.getAthlete().getId());
		Activity source = activityService.getActivity(request.sourceId());
		accessGuard.requireWrite(source.getAthlete().getId());

		try {
			return activityMergeService.runMerge(id, request.sourceId(), request.fields(), request.nullPolicy(),
					request.offsetSeconds(), request.hideSourceOrDefault(), request.previewOrDefault(),
					request.copyModeOrDefault(), request.sourceKind(), request.zeroPolicyOrDefault(),
					request.thresholdRebuildOrDefault());
		}
		catch (MergePreviewRollbackSignal signal) {
			// See MergePreviewRollbackSignal - runMerge's preview=true transaction is rolled
			// back (not committed) by the time this is caught; the payload it's carrying was
			// computed before that rollback and is exactly what a real run would have returned.
			return signal.result();
		}
	}

	/** Issue #501 (phase 1): undoes one of {@code id}'s active merges - the only one, unless an
	 * optional {@code merge_id} body field (issue #542) picks a specific one among several. See
	 * {@link ActivityUnmergeService#undoMerge} for the orchestration. */
	@PostMapping("/v1/activities/{id}/unmerge")
	public WithThresholdRebuild<ActivityResponse> unmergeActivity(@PathVariable String id,
			@RequestBody(required = false) Map<String, Object> body) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireWrite(activity.getAthlete().getId());
		String mergeId = body == null ? null : (String) body.get("merge_id");
		DeferredThresholdRebuild.Outcome rebuild;
		// Issue #652: the athlete-wide rebuild is queued as a job, not run inside this request.
		try (DeferredThresholdRebuild.Scope scope = deferredRebuild.open()) {
			activityUnmergeService.undoMerge(id, mergeId);
			rebuild = scope.outcome();
		}
		return WithThresholdRebuild.of(activityService.toResponse(activityService.getActivity(id)), rebuild);
	}

	/** Issue #503 (phase 1): every non-primary stream kept alongside {@code id} - see {@link
	 * ActivitySourceService#listSources}. */
	@GetMapping("/v1/activities/{id}/sources")
	public List<ActivitySourceService.SourceSummary> listActivitySources(@PathVariable String id) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireRead(activity.getAthlete().getId());
		return activitySourceService.listSources(id);
	}

	/** Issue #503 (phase 4): agreement statistics between two of {@code id}'s stored streams for
	 * {@code field} - either side may be {@code "primary"} (the activity's current live stream)
	 * or a real source id from {@link #listActivitySources}. See {@link
	 * ActivitySourceService#compareStreams}. */
	@GetMapping("/v1/activities/{id}/streams/compare")
	public ActivitySourceService.CompareStreamsResult compareStreams(@PathVariable String id,
			@RequestParam String field, @RequestParam String a, @RequestParam String b,
			@RequestParam(name = "zone_breakdown", defaultValue = "false") boolean zoneBreakdown,
			@RequestParam(name = "exclude_dropouts", defaultValue = "true") boolean excludeDropouts) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireRead(activity.getAthlete().getId());
		return activitySourceService.compareStreams(id, field, a, b, zoneBreakdown, excludeDropouts);
	}

	/** Issue #540 (phase 6) / #636: detects contact-loss, cadence-lock, HR-model or spike runs on
	 * one of {@code id}'s streams, read-only, never persisted. Optional threshold overrides are
	 * named after {@link ActivityStreamFlagService.FlagParams}' (snake_case) fields. See {@link
	 * ActivityStreamFlagService#detectStreamFlags}. */
	@GetMapping("/v1/activities/{id}/streams/flags")
	public ActivityStreamFlagService.StreamFlagsResult detectStreamFlags(@PathVariable String id,
			@RequestParam String field, @RequestParam Kind kind,
			@RequestParam(required = false) String reference,
			@RequestParam(name = "tolerance_bpm", required = false) Double toleranceBpm,
			@RequestParam(name = "lock_min_duration_s", required = false) Integer lockMinDurationS,
			@RequestParam(name = "tau_s", required = false) Integer tauS,
			@RequestParam(name = "residual_bpm", required = false) Double residualBpm,
			@RequestParam(name = "model_min_duration_s", required = false) Integer modelMinDurationS,
			@RequestParam(name = "window_s", required = false) Integer windowS,
			@RequestParam(name = "n_sigma", required = false) Double nSigma,
			@RequestParam(name = "max_rate_bpm_per_s", required = false) Double maxRateBpmPerS,
			@RequestParam(name = "lock_max_gap_s", required = false) Integer lockMaxGapS,
			@RequestParam(name = "model_max_gap_s", required = false) Integer modelMaxGapS,
			@RequestParam(name = "spike_adjacent_s", required = false) Integer spikeAdjacentS) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireRead(activity.getAthlete().getId());
		ActivityStreamFlagService.FlagParams params = ActivityStreamFlagService.FlagParams.of(toleranceBpm,
				lockMinDurationS, tauS, residualBpm, modelMinDurationS, windowS, nSigma, maxRateBpmPerS, lockMaxGapS,
				modelMaxGapS, spikeAdjacentS);
		return activityStreamFlagService.detectStreamFlags(id, field, kind, reference, params);
	}

	/** Issue #636 (part 2): proposes replacement values for flagged stretches. Read-only - a POST
	 * only because the body can be large. See {@link ActivityStreamRepairProposalService#propose}. */
	@PostMapping("/v1/activities/{id}/streams/repair-proposal")
	public ActivityStreamRepairProposalService.RepairProposal proposeStreamRepair(@PathVariable String id,
			@Valid @RequestBody RepairProposalRequest request) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireRead(activity.getAthlete().getId());
		return activityStreamRepairProposalService.propose(id, request.field(), request.segments(), request.kind(),
				request.params(), request.method(), request.interpolateMaxS());
	}

	/** Issue #540 (phase 6): applies (or previews) a {@link StreamPatch}. See {@link
	 * ActivityStreamPatchService#patchStream}. */
	@PostMapping("/v1/activities/{id}/streams/patch")
	public WithThresholdRebuild<ActivityStreamPatchService.StreamPatchResult> patchStream(@PathVariable String id,
			@Valid @RequestBody StreamPatchRequest request) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireWrite(activity.getAthlete().getId());
		List<ActivityMergeApplyService.Segment> segments = ActivityStreamPatchService.parseSegments(request.segments());
		try (DeferredThresholdRebuild.Scope scope = deferredRebuild.open()) {
			ActivityStreamPatchService.StreamPatchResult result = activityStreamPatchService.patchStream(id,
					request.field(), request.fromSource(), segments, request.kind(), request.reference(),
					request.previewOrDefault());
			return request.previewOrDefault() ? WithThresholdRebuild.preview(result)
					: WithThresholdRebuild.of(result, scope.outcome());
		}
		catch (StreamPatchPreviewRollbackSignal signal) {
			// See StreamPatchPreviewRollbackSignal - patchStream's preview=true transaction is
			// rolled back (not committed) by the time this is caught; the payload it's carrying
			// was computed before that rollback and is exactly what a real call would have
			// returned.
			return WithThresholdRebuild.preview(signal.result());
		}
	}

	/** Issue #636 (part 3): applies (or previews) a repair of a single-source stream. See {@link
	 * ActivityStreamCleanService#cleanStream}. */
	@PostMapping("/v1/activities/{id}/streams/clean")
	public WithThresholdRebuild<ActivityStreamCleanService.StreamCleanResult> cleanStream(@PathVariable String id,
			@Valid @RequestBody StreamCleanRequest request) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireWrite(activity.getAthlete().getId());
		try (DeferredThresholdRebuild.Scope scope = deferredRebuild.open()) {
			ActivityStreamCleanService.StreamCleanResult result = activityStreamCleanService.cleanStream(id,
					request.field(), request.segments(), request.kind(), request.params(), request.method(),
					request.interpolateMaxS(), request.proposalStats(), request.previewOrDefault(),
					request.excludeFromHrMetricsOrDefault());
			return request.previewOrDefault() ? WithThresholdRebuild.preview(result)
					: WithThresholdRebuild.of(result, scope.outcome());
		}
		catch (StreamPatchPreviewRollbackSignal signal) {
			return WithThresholdRebuild.preview(signal.result());
		}
	}

	/** Issue #636 (part 3): every stream patch on the activity, applied or undone. */
	@GetMapping("/v1/activities/{id}/streams/patches")
	public Map<String, Object> listStreamPatches(@PathVariable String id,
			@RequestParam(required = false) String field) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireRead(activity.getAthlete().getId());
		return Map.of("object", "list", "data", activityStreamCleanService.listPatches(id, field));
	}

	/** Issue #540 (phase 6): undoes an active {@link StreamPatch}. {@code patch_id} is required
	 * only if more than one active patch exists on this activity, same rule as POST .../unmerge's
	 * {@code merge_id}. See {@link ActivityStreamPatchService#unpatchStream}. */
	@PostMapping("/v1/activities/{id}/streams/unpatch")
	public Map<String, Object> unpatchStream(@PathVariable String id,
			@RequestBody(required = false) Map<String, Object> body) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireWrite(activity.getAthlete().getId());
		String patchId = body == null ? null : (String) body.get("patch_id");
		StreamPatch patch;
		DeferredThresholdRebuild.Outcome rebuild;
		try (DeferredThresholdRebuild.Scope scope = deferredRebuild.open()) {
			patch = activityStreamPatchService.unpatchStream(id, patchId);
			rebuild = scope.outcome();
		}
		Map<String, Object> response = new java.util.LinkedHashMap<>();
		response.put("patch_id", patch.getId());
		response.put("undone_at", patch.getUndoneAt());
		response.put("threshold_rebuild", rebuild.status());
		response.put("threshold_rebuild_job_id", rebuild.jobId());
		return response;
	}

	/** Issue #503 (phase 1): swaps {@code id}'s current primary stream for {@code field} with the
	 * named source's. See {@link ActivitySourceService#setPrimarySource}. */
	@PostMapping("/v1/activities/{id}/primary-source")
	public WithThresholdRebuild<ActivityResponse> setPrimarySource(@PathVariable String id,
			@Valid @RequestBody SetPrimarySourceRequest request) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireWrite(activity.getAthlete().getId());
		DeferredThresholdRebuild.Outcome rebuild;
		try (DeferredThresholdRebuild.Scope scope = deferredRebuild.open()) {
			activitySourceService.setPrimarySource(id, request.field(), request.sourceId());
			rebuild = scope.outcome();
		}
		return WithThresholdRebuild.of(activityService.toResponse(activityService.getActivity(id)), rebuild);
	}

	/** Issue #542: removes an attached source that was never part of a tracked {@link Merge} at
	 * all (e.g. a pre-fix orphaned attach), swapping back to the previous primary first if
	 * needed. See {@link ActivitySourceService#detachSource}; {@code preview=true} runs the real
	 * detach inside a rolled-back transaction, same technique as {@code .../merge}'s own preview. */
	@PostMapping("/v1/activities/{id}/detach-source")
	public WithThresholdRebuild<DetachSourceResponse> detachSource(@PathVariable String id,
			@Valid @RequestBody DetachSourceRequest request) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireWrite(activity.getAthlete().getId());
		DeferredThresholdRebuild.Outcome rebuild;
		boolean needsRestore;
		try (DeferredThresholdRebuild.Scope scope = deferredRebuild.open()) {
			needsRestore = activitySourceService.detachSource(id, request.sourceId(), request.previewOrDefault());
			rebuild = scope.outcome();
		}
		catch (DetachSourcePreviewRollbackSignal signal) {
			// See DetachSourcePreviewRollbackSignal - detachSource's preview=true transaction is
			// rolled back (not committed) by the time this is caught, so the activity is reloaded
			// completely unchanged; only needsRestore (computed before the rollback) reflects
			// what a real call would have done.
			return WithThresholdRebuild.preview(new DetachSourceResponse(
					activityService.toResponse(activityService.getActivity(id)), signal.needsRestore()));
		}
		DetachSourceResponse response = new DetachSourceResponse(
				activityService.toResponse(activityService.getActivity(id)), needsRestore);
		return request.previewOrDefault() ? WithThresholdRebuild.preview(response)
				: WithThresholdRebuild.of(response, rebuild);
	}

	@DeleteMapping("/v1/activities/{id}")
	@ResponseStatus(HttpStatus.NO_CONTENT)
	public void deleteActivity(@PathVariable String id) {
		Activity activity = activityService.getActivity(id);
		accessGuard.requireWrite(activity.getAthlete().getId());
		activityService.deleteActivity(id);
	}

	/** {@code sort} (a separate query param, e.g. {@code -tss}) only applies when the CQL query has no {@code orderby} of its own. */
	private String mergeSortIntoQuery(String q, String sort) {
		if (sort == null || sort.isBlank()) {
			return q;
		}
		String direction = sort.startsWith("-") ? "desc" : "asc";
		String field = sort.startsWith("-") ? sort.substring(1) : sort;
		String sortClause = "orderby " + field + " " + direction;
		if (q == null || q.isBlank()) {
			return sortClause;
		}
		return q.toLowerCase().contains("orderby") ? q : q + " " + sortClause;
	}
}
