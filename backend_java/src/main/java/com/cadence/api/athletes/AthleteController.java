package com.cadence.api.athletes;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.AgreementTrendService;
import com.cadence.api.activities.DerivedStatsRecomputeService;
import com.cadence.api.activities.RunningPowerSourceRecomputeService;
import com.cadence.api.activities.TssRecomputeService;
import com.cadence.api.athletes.dto.AthleteUpdateRequest;
import com.cadence.api.athletes.dto.AthleteUpdateResponse;
import com.cadence.api.athletes.dto.ThresholdHistoryEntryResponse;
import com.cadence.api.athletes.dto.ThresholdHistoryListResponse;
import com.cadence.api.athletes.dto.ThresholdSuggestionResponse;
import com.cadence.api.athletes.dto.ThresholdSummaryEntry;
import com.cadence.api.athletes.dto.ZoneSetReplaceRequest;
import com.cadence.api.athletes.dto.ZoneSetReplaceResponse;
import com.cadence.api.athletes.dto.ZoneSetResponse;
import com.cadence.api.common.AthleteRebuildLock;
import com.cadence.api.common.RecomputeLockRegistry;
import com.cadence.api.common.SseHeartbeat;
import com.cadence.api.common.error.ConflictException;
import com.cadence.api.common.error.NotFoundException;
import com.cadence.api.common.error.ValidationException;
import com.cadence.api.common.paging.DataListResponse;
import com.cadence.api.security.AccessGuard;
import com.cadence.api.users.User;
import com.cadence.api.users.UserMapper;
import com.cadence.api.users.UserService;
import com.cadence.api.users.dto.UserResponse;
import jakarta.validation.Valid;
import java.time.LocalDate;
import java.util.List;
import java.util.Map;
import java.util.concurrent.Executor;
import java.util.concurrent.Executors;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PatchMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.PutMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.ResponseStatus;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.servlet.mvc.method.annotation.SseEmitter;

@RestController
public class AthleteController {

	private static final long HEARTBEAT_INTERVAL_SECONDS = 20;

	private final UserService userService;
	private final UserMapper userMapper;
	private final AthleteService athleteService;
	private final ZoneService zoneService;
	private final FitnessService fitnessService;
	private final TssRecomputeService tssRecomputeService;
	private final DerivedStatsRecomputeService derivedStatsRecomputeService;
	private final RunningPowerSourceRecomputeService runningPowerSourceRecomputeService;
	private final ThresholdHistoryService thresholdHistoryService;
	private final ThresholdSuggestionService thresholdSuggestionService;
	private final ActivityRepository activityRepository;
	private final AgreementTrendService agreementTrendService;
	private final AccessGuard accessGuard;
	private final RecomputeLockRegistry lockRegistry;
	private final Executor taskExecutor = Executors.newVirtualThreadPerTaskExecutor();

	private final com.cadence.api.common.AthleteRebuildLock rebuildLock;

	public AthleteController(UserService userService, UserMapper userMapper, AthleteService athleteService,
			ZoneService zoneService, FitnessService fitnessService, TssRecomputeService tssRecomputeService,
			DerivedStatsRecomputeService derivedStatsRecomputeService,
			RunningPowerSourceRecomputeService runningPowerSourceRecomputeService,
			ThresholdHistoryService thresholdHistoryService,
			ThresholdSuggestionService thresholdSuggestionService, ActivityRepository activityRepository,
			AgreementTrendService agreementTrendService, AccessGuard accessGuard, RecomputeLockRegistry lockRegistry,
			com.cadence.api.common.AthleteRebuildLock rebuildLock) {
		this.rebuildLock = rebuildLock;
		this.userService = userService;
		this.userMapper = userMapper;
		this.athleteService = athleteService;
		this.zoneService = zoneService;
		this.fitnessService = fitnessService;
		this.tssRecomputeService = tssRecomputeService;
		this.derivedStatsRecomputeService = derivedStatsRecomputeService;
		this.runningPowerSourceRecomputeService = runningPowerSourceRecomputeService;
		this.thresholdHistoryService = thresholdHistoryService;
		this.thresholdSuggestionService = thresholdSuggestionService;
		this.activityRepository = activityRepository;
		this.agreementTrendService = agreementTrendService;
		this.accessGuard = accessGuard;
		this.lockRegistry = lockRegistry;
	}

	@GetMapping("/v1/athletes/{id}")
	public UserResponse getAthlete(@PathVariable String id) {
		accessGuard.requireRead(id);
		return userMapper.toResponse(userService.getById(id));
	}

	@PatchMapping("/v1/athletes/{id}")
	public AthleteUpdateResponse updateAthlete(@PathVariable String id, @RequestBody AthleteUpdateRequest request) {
		String callerSub = accessGuard.requireWrite(id);
		User athlete = userService.getById(id);
		User setBy = callerSub.equals(id) ? athlete : userService.getById(callerSub);
		AthleteService.Outcome outcome;
		try {
			outcome = athleteService.updateProfile(athlete, request, setBy);
		}
		catch (PreviewRollbackSignal signal) {
			// See PreviewRollbackSignal - updateProfile's preview=true transaction is rolled
			// back (not committed) by the time this is caught; the payload it's carrying was
			// computed before that rollback and is exactly what a real run would have returned.
			outcome = signal.outcome();
		}
		List<String> recomputedWire = outcome.zonesRecomputed().stream().map(ZoneType::wireValue).toList();
		return new AthleteUpdateResponse(userMapper.toResponse(athlete), recomputedWire,
				AthleteUpdateResponse.thresholdEditResultsWireMap(outcome.thresholdResults()));
	}

	@GetMapping("/v1/athletes/{id}/zones")
	public DataListResponse<ZoneSetResponse> listZones(
			@PathVariable String id, @RequestParam(name = "activity_id", required = false) String activityId) {
		accessGuard.requireRead(id);
		User athlete = userService.getById(id);
		// Optional: scope bike_power/run_power/pace's reference to one activity's own threshold
		// snapshot instead of the athlete's current profile - see ZoneService.referenceFor. Must
		// belong to this same athlete, same ownership check as any other athlete-scoped read.
		Activity activity = activityId == null ? null
				: activityRepository.findByIdAndAthleteId(activityId, id)
						.orElseThrow(() -> new NotFoundException("No such activity."));
		List<ZoneSetResponse> zones = zoneService.getAllOrCreate(athlete).stream()
				.map(zs -> new ZoneSetResponse(zs.getType(), zoneService.referenceFor(athlete, zs.getType(), activity), zs.getZones()))
				.toList();
		return new DataListResponse<>(zones);
	}

	@PutMapping("/v1/athletes/{id}/zones/{type}")
	public ZoneSetReplaceResponse replaceZoneSet(@PathVariable String id, @PathVariable ZoneType type,
			@Valid @RequestBody ZoneSetReplaceRequest request) {
		accessGuard.requireWrite(id);
		User athlete = userService.getById(id);
		zoneService.replaceZones(athlete, type, request.zones());
		Double reference = zoneService.referenceFor(athlete, type);
		return new ZoneSetReplaceResponse(type, reference, true);
	}

	@PostMapping("/v1/athletes/{id}/recompute-tss")
	public ResponseEntity<Map<String, Integer>> recomputeTss(@PathVariable String id) {
		accessGuard.requireWrite(id);
		User athlete = userService.getById(id);
		int updated = tssRecomputeService.recomputeForAthlete(athlete);
		return ResponseEntity.ok(Map.of("updated", updated));
	}

	/** See BestEffortController#recompute's Javadoc for why the timeout is 0 (a full account can
	 * legitimately take a long time - a fixed timeout eventually kills any slow-enough account)
	 * and why a per-athlete lock is needed (the background task outlives this connection, so a
	 * disconnected/stalled run can still be going when a retry starts a second one). */
	@PostMapping(value = "/v1/athletes/{id}/recompute-stats", produces = MediaType.TEXT_EVENT_STREAM_VALUE)
	public SseEmitter recomputeStats(@PathVariable String id) {
		accessGuard.requireWrite(id);
		if (!lockRegistry.tryAcquire("derived-stats", id)) {
			throw new ConflictException("A derived-stats recompute is already running for this athlete.");
		}
		User athlete = userService.getById(id);
		SseEmitter emitter = new SseEmitter(0L);
		SseHeartbeat heartbeat = new SseHeartbeat(
				() -> emitter.send(SseEmitter.event().name("heartbeat").data("{}")), HEARTBEAT_INTERVAL_SECONDS);

		taskExecutor.execute(() -> {
			try {
				int updated = derivedStatsRecomputeService.recomputeForAthlete(athlete,
						(current, total) -> sendProgress(emitter, current, total));
				emitter.send(SseEmitter.event().name("done").data("{\"updated\":" + updated + "}"));
				emitter.complete();
			} catch (Exception e) {
				emitter.completeWithError(e);
			} finally {
				heartbeat.close();
				lockRegistry.release("derived-stats", id);
			}
		});

		return emitter;
	}

	private void sendProgress(SseEmitter emitter, int current, int total) {
		try {
			emitter.send(SseEmitter.event().data("{\"current\":" + current + ",\"total\":" + total + "}"));
		} catch (Exception e) {
			// Client disconnected, or the emitter already completed some other way - either
			// way nothing here should interrupt the recompute loop still in progress.
		}
	}

	/** Issue #503 (phase 2): retroactively re-designates every run whose stored powerSource no
	 * longer matches the athlete's *current* runningPowerSource preference - PATCHing the
	 * preference itself never does this automatically (see
	 * RunningPowerSourceRecomputeService's own Javadoc for why: there's no precedent in this
	 * codebase for a settings-only preference change auto-triggering bulk per-activity work, and
	 * this is unbounded - every historical run - unlike the one existing precedent that's bounded
	 * to activities on/after an effective_from date). Same lock/heartbeat/SSE shape as
	 * recomputeStats above. */
	@PostMapping(value = "/v1/athletes/{id}/recompute-running-power-source", produces = MediaType.TEXT_EVENT_STREAM_VALUE)
	public SseEmitter recomputeRunningPowerSource(@PathVariable String id) {
		accessGuard.requireWrite(id);
		if (!lockRegistry.tryAcquire("running-power-source", id)) {
			throw new ConflictException("A running-power-source recompute is already running for this athlete.");
		}
		User athlete = userService.getById(id);
		SseEmitter emitter = new SseEmitter(0L);
		SseHeartbeat heartbeat = new SseHeartbeat(
				() -> emitter.send(SseEmitter.event().name("heartbeat").data("{}")), HEARTBEAT_INTERVAL_SECONDS);

		taskExecutor.execute(() -> {
			try {
				RunningPowerSourceRecomputeService.Result result = runningPowerSourceRecomputeService
						.recomputeForAthlete(athlete, (current, total) -> sendProgress(emitter, current, total));
				emitter.send(SseEmitter.event().name("done")
						.data("{\"swapped\":" + result.swapped() + ",\"skipped\":" + result.skipped() + "}"));
				emitter.complete();
			} catch (Exception e) {
				emitter.completeWithError(e);
			} finally {
				heartbeat.close();
				lockRegistry.release("running-power-source", id);
			}
		});

		return emitter;
	}

	/** The current value + previous value + staleness for all three fields at once - what the
	 * dashboard widget reads. No recompute - stale just means "will update on the next activity,
	 * or refresh below." */
	@GetMapping("/v1/athletes/{id}/thresholds")
	public Map<String, ThresholdSummaryEntry> getThresholds(@PathVariable String id) {
		accessGuard.requireRead(id);
		User athlete = userService.getById(id);
		return Map.of(
				ThresholdField.FTP.wireValue(), thresholdHistoryService.summaryFor(athlete, ThresholdField.FTP),
				ThresholdField.CRITICAL_RUN_POWER.wireValue(), thresholdHistoryService.summaryFor(athlete, ThresholdField.CRITICAL_RUN_POWER),
				ThresholdField.THRESHOLD_PACE.wireValue(), thresholdHistoryService.summaryFor(athlete, ThresholdField.THRESHOLD_PACE));
	}

	/** The full ledger for one field, most recent first - backs the history screen the dashboard
	 * widget's per-field links lead to. */
	@GetMapping("/v1/athletes/{id}/threshold-history")
	public ThresholdHistoryListResponse getThresholdHistory(@PathVariable String id, @RequestParam ThresholdField field) {
		accessGuard.requireRead(id);
		User athlete = userService.getById(id);
		return new ThresholdHistoryListResponse(field, thresholdHistoryService.ledgerFor(athlete, field));
	}

	/** The dashboard's "this will update on your next activity, or refresh now" manual action -
	 * synchronous, cheap (a single current-window scan for one field, same as the ingest hook). */
	@PostMapping("/v1/athletes/{id}/thresholds/refresh")
	public Map<String, ThresholdSummaryEntry> refreshThreshold(@PathVariable String id, @RequestParam ThresholdField field) {
		accessGuard.requireWrite(id);
		User athlete = userService.getById(id);
		thresholdHistoryService.refreshField(athlete, field);
		thresholdSuggestionService.invalidate(id);
		return getThresholds(id);
	}

	/** Rebuilds the entire history ledger for one field from scratch, replaying the athlete's
	 * activities oldest-first (see ThresholdHistoryService.rebuildHistory). For bootstrapping
	 * history on an existing account, or after changing the window/sanity-check settings. */
	@PostMapping(value = "/v1/athletes/{id}/recompute-threshold-history", produces = MediaType.TEXT_EVENT_STREAM_VALUE)
	public SseEmitter recomputeThresholdHistory(@PathVariable String id, @RequestParam ThresholdField field) {
		accessGuard.requireWrite(id);
		// Issue #648: before the stream opens, with a request's short wait - a rebuild already
		// running for this athlete (a merge's background job, say) is a 409 now, rather than a
		// stream that sits at zero for minutes. Mirrors Django's RecomputeThresholdHistoryView.
		rebuildLock.waitUntilFree(id);
		// Locked per-field, not per-athlete - rebuilding two different fields' ledgers
		// concurrently doesn't race (see ThresholdHistoryService.rebuildHistory), only two
		// rebuilds of the *same* field would.
		String lockKind = "threshold-history-" + field.name();
		if (!lockRegistry.tryAcquire(lockKind, id)) {
			throw new ConflictException("A recompute for this field is already running for this athlete.");
		}
		User athlete = userService.getById(id);
		SseEmitter emitter = new SseEmitter(0L);
		SseHeartbeat heartbeat = new SseHeartbeat(
				() -> emitter.send(SseEmitter.event().name("heartbeat").data("{}")), HEARTBEAT_INTERVAL_SECONDS);

		taskExecutor.execute(() -> {
			// This thread has no request attributes, so a bare acquire() inside the rebuild would
			// wait as background work does - up to 30 minutes of silence, past CloudFront's cut-off,
			// if a job took the lock after the check above. Take it here with a request's wait
			// instead: a ConflictException is the "busy" error event below, within seconds.
			try (AthleteRebuildLock.Hold hold = rebuildLock.holdForThread(id, AthleteRebuildLock.REQUEST_WAIT)) {
				int total = thresholdHistoryService.rebuildHistory(
						athlete, field, (current, totalCount) -> sendProgress(emitter, current, totalCount));
				thresholdSuggestionService.invalidate(id);
				emitter.send(SseEmitter.event().name("done").data("{\"total\":" + total + "}"));
				emitter.complete();
			} catch (ConflictException e) {
				// Another rebuild took the athlete's lock after the check above and held it for the
				// whole (background-length) wait: say so, as Django's stream does.
				try {
					emitter.send(SseEmitter.event().name("error")
							.data("{\"message\":\"" + AthleteRebuildLock.BUSY_MESSAGE + "\"}"));
					emitter.complete();
				} catch (Exception sendFailed) {
					emitter.completeWithError(e);
				}
			} catch (Exception e) {
				emitter.completeWithError(e);
			} finally {
				heartbeat.close();
				lockRegistry.release(lockKind, id);
			}
		});

		return emitter;
	}

	@GetMapping("/v1/athletes/{id}/fitness")
	public DataListResponse<FitnessPoint> getFitnessTrend(@PathVariable String id,
			@RequestParam(required = false) LocalDate from, @RequestParam(required = false) LocalDate to) {
		accessGuard.requireRead(id);
		LocalDate effectiveTo = to != null ? to : LocalDate.now();
		LocalDate effectiveFrom = from != null ? from : effectiveTo.minusDays(FitnessService.DEFAULT_FITNESS_WINDOW_DAYS);
		return new DataListResponse<>(fitnessService.computeFitnessSeries(id, effectiveFrom, effectiveTo));
	}

	/** Issue #540 (phase 5): per-activity agreement statistics between two device-class tags for
	 * {@code field}, across the athlete's activities in a date range - see {@link
	 * AgreementTrendService#computeAgreementTrend}. field/device_a/device_b are passed through
	 * (a missing one is a 400 from the service's own vocabulary check, not Spring's
	 * missing-parameter error), same as backend's AgreementTrendView. */
	@GetMapping("/v1/athletes/{id}/streams/agreement")
	public AgreementTrendService.AgreementTrendResponse getAgreementTrend(@PathVariable String id,
			@RequestParam(required = false) String field,
			@RequestParam(name = "device_a", required = false) String deviceA,
			@RequestParam(name = "device_b", required = false) String deviceB,
			@RequestParam(required = false) String sport,
			@RequestParam(name = "from_date", required = false) LocalDate fromDate,
			@RequestParam(name = "to_date", required = false) LocalDate toDate,
			@RequestParam(name = "exclude_dropouts", defaultValue = "true") boolean excludeDropouts,
			@RequestParam(name = "include_duplicates", defaultValue = "false") boolean includeDuplicates) {
		accessGuard.requireRead(id);
		LocalDate effectiveTo = toDate != null ? toDate : LocalDate.now();
		LocalDate effectiveFrom = fromDate != null ? fromDate : effectiveTo.minusDays(FitnessService.DEFAULT_FITNESS_WINDOW_DAYS);
		if (effectiveFrom.isAfter(effectiveTo)) {
			throw new ValidationException("Must not be after to_date.", "from_date");
		}
		AgreementTrendService.AgreementTrendResult result = agreementTrendService.computeAgreementTrend(id, field,
				deviceA, deviceB, sport, effectiveFrom, effectiveTo, excludeDropouts, includeDuplicates);
		return new AgreementTrendService.AgreementTrendResponse(field, deviceA, deviceB, sport, effectiveFrom,
				effectiveTo, result.points(), result.skipped());
	}

	/** Actionable suggestions where the auto-derivation in getThresholds falls short - see
	 * ThresholdSuggestionService's own Javadoc. */
	@GetMapping("/v1/athletes/{id}/threshold-suggestions")
	public DataListResponse<ThresholdSuggestionResponse> listThresholdSuggestions(@PathVariable String id) {
		accessGuard.requireRead(id);
		User athlete = userService.getById(id);
		return new DataListResponse<>(thresholdSuggestionService.listSuggestions(athlete));
	}

	@PostMapping("/v1/athletes/{id}/threshold-suggestions/{suggestionId}/accept")
	public ThresholdHistoryEntryResponse acceptThresholdSuggestion(@PathVariable String id, @PathVariable String suggestionId) {
		accessGuard.requireWrite(id);
		User athlete = userService.getById(id);
		ThresholdHistory entry = thresholdSuggestionService.accept(athlete, suggestionId);
		if (entry == null) {
			throw new NotFoundException("No such suggestion.");
		}
		Object value = entry.getField() == ThresholdField.THRESHOLD_PACE ? entry.getValuePace() : entry.getValueNumeric();
		String sourceActivityId = entry.getSourceActivity() != null ? entry.getSourceActivity().getId() : null;
		String setByUserId = entry.getSetBy() != null ? entry.getSetBy().getId() : null;
		return new ThresholdHistoryEntryResponse(
				value, sourceActivityId, entry.getEffectiveFrom(), entry.getCurrentFrom(), setByUserId, entry.getKind(),
				entry.isCorrectionOnly(), entry.getCreatedAt());
	}

	@DeleteMapping("/v1/athletes/{id}/threshold-suggestions/{suggestionId}/accept")
	@ResponseStatus(org.springframework.http.HttpStatus.NO_CONTENT)
	public void undoAcceptThresholdSuggestion(@PathVariable String id, @PathVariable String suggestionId) {
		accessGuard.requireWrite(id);
		User athlete = userService.getById(id);
		String[] parts = parseSuggestionId(suggestionId, "rejected");
		thresholdSuggestionService.undoAccept(athlete, ThresholdField.fromWireValue(parts[0]), parts[1]);
	}

	@PostMapping("/v1/athletes/{id}/threshold-suggestions/{suggestionId}/dismiss")
	@ResponseStatus(org.springframework.http.HttpStatus.NO_CONTENT)
	public void dismissThresholdSuggestion(@PathVariable String id, @PathVariable String suggestionId) {
		accessGuard.requireWrite(id);
		User athlete = userService.getById(id);
		if (!thresholdSuggestionService.dismiss(athlete, suggestionId)) {
			throw new NotFoundException("No such suggestion.");
		}
	}

	@DeleteMapping("/v1/athletes/{id}/threshold-suggestions/{suggestionId}/dismiss")
	@ResponseStatus(org.springframework.http.HttpStatus.NO_CONTENT)
	public void undoDismissThresholdSuggestion(@PathVariable String id, @PathVariable String suggestionId) {
		accessGuard.requireWrite(id);
		User athlete = userService.getById(id);
		String[] parts = suggestionId.split(":", 3);
		if (parts.length != 3) {
			throw new NotFoundException("No such suggestion.");
		}
		ThresholdSuggestionDismissal.Kind kind = "rejected".equals(parts[1]) ? ThresholdSuggestionDismissal.Kind.REJECTED
				: "upcoming_drop".equals(parts[1]) ? ThresholdSuggestionDismissal.Kind.UPCOMING_DROP : null;
		if (kind == null) {
			throw new NotFoundException("No such suggestion.");
		}
		thresholdSuggestionService.undoDismiss(athlete, ThresholdField.fromWireValue(parts[0]), kind, parts[2]);
	}

	/** field:kind:key -> [field, key], 404 (not a body-validation failure - this is a resource
	 * lookup) for a malformed id or the wrong kind for this action. */
	private static String[] parseSuggestionId(String suggestionId, String expectedKind) {
		String[] parts = suggestionId.split(":", 3);
		if (parts.length != 3 || !parts[1].equals(expectedKind)) {
			throw new NotFoundException("No such suggestion.");
		}
		return new String[] { parts[0], parts[2] };
	}
}
