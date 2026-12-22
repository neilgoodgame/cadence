package com.cadence.api.activities;

import com.cadence.api.activities.ActivityMergeApplyService.Segment;
import com.cadence.api.activities.ActivityStreamFlagService.Kind;
import com.cadence.api.activities.ActivityStreamRepairProposalService.RepairProposal;
import com.cadence.api.activities.calc.HrPowerModel;
import com.cadence.api.activities.calc.StreamRepair;
import com.cadence.api.activities.dto.StreamCleanRequest.ProposalStat;
import com.cadence.api.common.error.ConflictException;
import com.cadence.api.common.error.ValidationException;
import java.time.Instant;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;

/**
 * Issue #636 (part 3): applies a repair to a single-source stream - writes what {@link
 * ActivityStreamRepairProposalService#propose} would propose into the activity's own {@link
 * Record} rows, records it as a {@link StreamPatch} (mode "interpolate" or "model", no
 * fromSource) and runs the same recompute cascade {@link ActivityStreamPatchService} does, so
 * every stat self-heals. Undo is {@link ActivityStreamPatchService#unpatchStream}, unchanged: it
 * restores previousValues whatever the mode.
 *
 * <p>The values written are recomputed here, server-side, by calling propose again with the same
 * inputs - never taken from the client - so what is applied is exactly what a proposal made now
 * would show. A caller that reviewed a proposal can pass its stats; if the data has changed since,
 * they differ and the request is refused (409) before anything is written. Mirrors backend's
 * stream_clean_service.py - keep the two in sync.
 */
@Service
public class ActivityStreamCleanService {

	private static final Logger log = LoggerFactory.getLogger(ActivityStreamCleanService.class);

	public record CleanedSegment(int startT, int endT, String methodUsed, String fallback,
			StreamRepair.Stats stats) {
	}

	/** {@code patchId} is null for a preview, or when there was nothing to repair ({@code mode}
	 * is then null too). */
	public record StreamCleanResult(String patchId, String field, String mode, String detectedKind,
			boolean excludeFromHrMetrics, List<CleanedSegment> segments) {
	}

	public record PatchSummary(String id, String field, String mode, String detectedKind,
			boolean excludeFromHrMetrics, List<List<Integer>> segments, Instant createdAt, Instant undoneAt) {
	}

	private final ActivityStreamRepairProposalService proposalService;
	private final ActivityStreamPatchService patchService;
	private final RecordRepository recordRepository;
	private final StreamPatchRepository streamPatchRepository;
	private final ActivityRepository activityRepository;
	private final ActivityPostProcessingService postProcessingService;

	public ActivityStreamCleanService(ActivityStreamRepairProposalService proposalService,
			ActivityStreamPatchService patchService, RecordRepository recordRepository,
			StreamPatchRepository streamPatchRepository, ActivityRepository activityRepository,
			ActivityPostProcessingService postProcessingService) {
		this.proposalService = proposalService;
		this.patchService = patchService;
		this.recordRepository = recordRepository;
		this.streamPatchRepository = streamPatchRepository;
		this.activityRepository = activityRepository;
		this.postProcessingService = postProcessingService;
	}

	/** The method that filled the most seconds; a tie goes to interpolate. */
	static String dominantMethod(List<StreamRepair.SegmentProposal> segments) {
		int interpolate = 0;
		int model = 0;
		for (StreamRepair.SegmentProposal s : segments) {
			int seconds = s.endT() - s.startT() + 1;
			if (s.methodUsed().equals("model")) {
				model += seconds;
			}
			else {
				interpolate += seconds;
			}
		}
		return model > interpolate ? "model" : "interpolate";
	}

	private static void checkProposalStats(List<StreamRepair.SegmentProposal> applied, List<ProposalStat> reviewed) {
		if (reviewed == null) {
			return;
		}
		boolean same = reviewed.size() == applied.size();
		for (int i = 0; same && i < applied.size(); i++) {
			StreamRepair.Stats actual = applied.get(i).stats();
			same = Objects.equals(actual.meanDelta(), reviewed.get(i).meanDelta())
					&& Objects.equals(actual.maxAbsDelta(), reviewed.get(i).maxAbsDelta());
		}
		if (!same) {
			throw new ConflictException("The data changed since this proposal was made - propose again before applying.");
		}
	}

	/** The fit, with the same snake_case keys the API returns it under. */
	private static Map<String, Object> model(HrPowerModel.Model model) {
		if (model == null) {
			return null;
		}
		Map<String, Object> map = new LinkedHashMap<>();
		map.put("a", model.a());
		map.put("b", model.b());
		map.put("c", model.c());
		map.put("tau_s", model.tauS());
		map.put("r2", model.r2());
		map.put("rmse_bpm", model.rmseBpm());
		map.put("n_samples", model.nSamples());
		map.put("fit_source", model.fitSource());
		return map;
	}

	private Map<String, Object> params(RepairProposal proposal, int interpolateMaxS, Map<String, Number> flagParams) {
		Map<String, Object> params = new LinkedHashMap<>();
		params.put("method", proposal.method());
		params.put("interpolate_max_s", interpolateMaxS);
		params.put("flag_params", flagParams);
		params.put("model", model(proposal.model()));
		List<Map<String, Object>> segments = new ArrayList<>();
		for (StreamRepair.SegmentProposal s : proposal.segments()) {
			Map<String, Object> segment = new LinkedHashMap<>();
			segment.put("start_t", s.startT());
			segment.put("end_t", s.endT());
			segment.put("method_used", s.methodUsed());
			segment.put("fallback", s.fallback());
			segments.add(segment);
		}
		params.put("segments", segments);
		return params;
	}

	/** {@code REQUIRES_NEW}, and a {@link StreamPatchPreviewRollbackSignal} for preview - see
	 * {@link ActivityStreamPatchService#patchStream}. */
	@Transactional(propagation = Propagation.REQUIRES_NEW)
	public StreamCleanResult cleanStream(String activityId, String field, Object segments, Kind kind,
			Map<String, Number> flagParams, String method, Integer interpolateMaxS, List<ProposalStat> proposalStats,
			boolean preview, boolean excludeFromHrMetrics) {
		if (excludeFromHrMetrics && !field.equals("heartrate")) {
			throw new ValidationException("Only a heartrate repair can be kept out of HR metrics.",
					"exclude_from_hr_metrics");
		}
		String detectedKind = ActivityStreamPatchService.parseSegments(segments) == null && kind != null
				? kind.wireValue() : null;
		// Lock before propose's own overlap check, and keep both in this transaction as the write.
		patchService.acquirePatchLock(activityId, field);
		RepairProposal proposal = proposalService.propose(activityId, field, segments, kind, flagParams, method,
				interpolateMaxS);
		List<StreamRepair.SegmentProposal> applied = proposal.segments();
		checkProposalStats(applied, proposalStats);

		if (applied.isEmpty() && !preview) {
			// Nothing to repair: an empty row would be inert but "active", making a plain undo ambiguous.
			return new StreamCleanResult(null, field, null, detectedKind, excludeFromHrMetrics, List.of());
		}

		Map<Integer, Integer> wanted = new HashMap<>();
		for (StreamRepair.SegmentProposal s : applied) {
			for (int i = 0; i < s.t().size(); i++) {
				wanted.put(s.t().get(i), s.proposed().get(i));
			}
		}
		// Issue #698: same partition-pruned probe + short-result fallback as
		// ActivityStreamPatchService.restorePreviousValues - previous_values must cover every
		// second the proposal names that exists in record, so a window that came up short is
		// retried unbounded rather than trusted.
		List<Record> rows = List.of();
		RecordLookupWindow window = RecordLookupWindow
				.forActivity(activityRepository.findById(activityId).orElse(null));
		if (window != null) {
			rows = recordRepository.findByActivityIdAndTsBetweenAndTIn(activityId, window.startInclusive(),
					window.endExclusive(), wanted.keySet());
		}
		if (rows.size() < wanted.size()) {
			if (window != null) {
				// Review #699: see the same log in ActivityStreamPatchService.restorePreviousValues.
				log.info("Pruned seconds lookup on {} found {} of {} requested; retrying unbounded.",
						activityId, rows.size(), wanted.size());
			}
			rows = recordRepository.findByActivityIdAndTIn(activityId, wanted.keySet());
		}
		Map<String, Object> previousValues = new LinkedHashMap<>();
		List<Record> changed = new ArrayList<>();
		for (Record row : rows) {
			Object current = ActivityMergeApplyService.getRecordFieldValue(row, field);
			previousValues.put(String.valueOf(row.getT()), current);
			Integer value = wanted.get(row.getT());
			boolean moved = !Objects.equals(current, value);
			if (moved) {
				ActivityMergeApplyService.setRecordFieldValue(row, field, value);
			}
			if (excludeFromHrMetrics) {
				row.setHrExcluded(true);
			}
			if (moved || excludeFromHrMetrics) {
				changed.add(row);
			}
		}
		if (!changed.isEmpty()) {
			recordRepository.saveAll(changed);
		}

		String mode = applied.isEmpty() ? null : dominantMethod(applied);
		List<CleanedSegment> cleaned = applied.stream()
				.map(s -> new CleanedSegment(s.startT(), s.endT(), s.methodUsed(), s.fallback(), s.stats())).toList();
		if (preview) {
			postProcessingService.recomputeActivityLevelOnly(activityId);
			throw new StreamPatchPreviewRollbackSignal(
					new StreamCleanResult(null, field, mode, detectedKind, excludeFromHrMetrics, cleaned));
		}

		postProcessingService.recomputeAfterStreamEdit(activityId, field);
		StreamPatch patch = new StreamPatch();
		patch.setActivity(activityRepository.getReferenceById(activityId));
		patch.setField(field);
		patch.setFromSource(null);
		patch.setMode(mode);
		patch.setParams(params(proposal, interpolateMaxS == null ? ActivityStreamRepairProposalService.DEFAULT_INTERPOLATE_MAX_S
				: interpolateMaxS, flagParams));
		patch.setDetectedKind(detectedKind);
		patch.setExcludeFromHrMetrics(excludeFromHrMetrics);
		List<List<Integer>> segmentsJson = new ArrayList<>();
		for (StreamRepair.SegmentProposal s : applied) {
			segmentsJson.add(List.of(s.startT(), s.endT()));
		}
		patch.setSegments(segmentsJson);
		patch.setPreviousValues(previousValues);
		patch = streamPatchRepository.save(patch);
		return new StreamCleanResult(patch.getId(), field, mode, detectedKind, excludeFromHrMetrics, cleaned);
	}

	/** Every patch on the activity (newest first), applied or undone, so undo survives a page reload. */
	@Transactional(readOnly = true)
	public List<PatchSummary> listPatches(String activityId, String field) {
		List<StreamPatch> patches = field == null || field.isBlank()
				? streamPatchRepository.findByActivityId(activityId)
				: streamPatchRepository.findByActivityIdAndField(activityId, field);
		return patches.stream()
				.sorted(java.util.Comparator.comparing(StreamPatch::getCreatedAt).reversed())
				.map(p -> new PatchSummary(p.getId(), p.getField(), p.getMode(), p.getDetectedKind(), p.isExcludeFromHrMetrics(), p.getSegments(),
						p.getCreatedAt(), p.getUndoneAt()))
				.toList();
	}
}
