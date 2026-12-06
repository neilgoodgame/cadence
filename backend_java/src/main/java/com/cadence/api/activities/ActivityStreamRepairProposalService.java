package com.cadence.api.activities;

import com.cadence.api.activities.ActivityMergeApplyService.Segment;
import com.cadence.api.activities.ActivityStreamFlagService.FlagParams;
import com.cadence.api.activities.ActivityStreamFlagService.Kind;
import com.cadence.api.activities.calc.HrPowerModel;
import com.cadence.api.activities.calc.StreamRepair;
import com.cadence.api.common.error.NotFoundException;
import com.cadence.api.common.error.ValidationException;
import com.cadence.api.users.User;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/**
 * Issue #636 (part 2): proposes replacement values for flagged stretches of a heart rate or power
 * stream, so the athlete can review exactly what would be written before anything is. Read-only:
 * nothing is persisted. Part 3's apply step calls the same {@link StreamRepair#propose} again
 * server-side, so what was reviewed is what gets written. Mirrors backend's
 * stream_repair_proposal.py - keep the two in sync.
 */
@Service
public class ActivityStreamRepairProposalService {

	public static final int DEFAULT_INTERPOLATE_MAX_S = 30;
	private static final Set<String> FIELDS = Set.of("heartrate", "power");
	private static final Set<String> METHODS = Set.of("auto", "interpolate", "model");
	private static final int HR_FLOOR = 40;
	private static final int HR_CEILING = 210;
	private static final double POWER_FTP_MULTIPLE = 2.5;

	/** {@code model} is the fit a model fill used (or would have), null when none applied. */
	public record RepairProposal(String field, String method, HrPowerModel.Model model,
			List<StreamRepair.SegmentProposal> segments) {
	}

	private final ActivityRepository activityRepository;
	private final ActivitySourceService activitySourceService;
	private final ActivityStreamFlagService streamFlagService;
	private final ActivityStreamPatchService streamPatchService;

	public ActivityStreamRepairProposalService(ActivityRepository activityRepository,
			ActivitySourceService activitySourceService, ActivityStreamFlagService streamFlagService,
			ActivityStreamPatchService streamPatchService) {
		this.activityRepository = activityRepository;
		this.activitySourceService = activitySourceService;
		this.streamFlagService = streamFlagService;
		this.streamPatchService = streamPatchService;
	}

	/** {@code params} are optional detector thresholds (snake_case names, as on the flags
	 * endpoint), used only when {@code segments} is "flagged". */
	@Transactional(readOnly = true)
	public RepairProposal propose(String activityId, String field, Object segments, Kind kind,
			Map<String, Number> params, String method, Integer interpolateMaxS) {
		String methodUsed = method == null ? "auto" : method;
		int maxS = interpolateMaxS == null ? DEFAULT_INTERPOLATE_MAX_S : interpolateMaxS;
		if (!FIELDS.contains(field)) {
			throw new ValidationException("field must be 'heartrate' or 'power'.", "field");
		}
		if (!METHODS.contains(methodUsed)) {
			throw new ValidationException("method must be one of auto, interpolate, model.", "method");
		}
		if (maxS < 1 || maxS > 600) {
			throw new ValidationException("interpolate_max_s must be between 1 and 600.", "interpolate_max_s");
		}
		if (field.equals("power") && methodUsed.equals("model")) {
			throw new ValidationException("power can only be filled with method=interpolate (or auto).", "method");
		}

		Activity activity = activityRepository.findById(activityId)
				.orElseThrow(() -> new NotFoundException("No such activity."));
		FlagParams flagParams = flagParams(params);

		List<Segment> explicit = ActivityStreamPatchService.parseSegments(segments);
		List<Segment> resolved;
		HrPowerModel.Model flaggedModel = null;
		if (explicit == null) {
			if (kind == null) {
				throw new ValidationException("kind is required when segments='flagged'.", "kind");
			}
			ActivityStreamFlagService.StreamFlagsResult flags = streamFlagService.detectStreamFlags(activityId, field,
					kind, null, flagParams);
			resolved = new ArrayList<>(flags.segments().stream()
					.map(s -> new Segment(s.startT(), s.endT())).toList());
			flaggedModel = flags.model();
		}
		else {
			resolved = new ArrayList<>(explicit);
		}
		resolved.sort(Comparator.comparingInt(Segment::startT));
		for (Segment s : resolved) {
			if (s.startT() < 0 || s.endT() < s.startT()) {
				throw new ValidationException("Each segment needs 0 <= start_t <= end_t.", "segments");
			}
		}
		for (int i = 1; i < resolved.size(); i++) {
			if (resolved.get(i - 1).endT() >= resolved.get(i).startT()) {
				throw new ValidationException("Segments must not overlap.", "segments");
			}
		}
		ActivityStreamPatchService.validateSegments(resolved);
		streamPatchService.rejectOverlap(activityId, field, resolved);

		Map<Integer, Integer> series = activitySourceService.loadFieldSeries(activity, field,
				ActivitySourceService.PRIMARY_SOURCE_REF);
		Map<Integer, Integer> power = null;
		HrPowerModel.Model model = null;
		if (field.equals("heartrate") && !methodUsed.equals("interpolate")) {
			Map<Integer, Integer> loaded = activitySourceService.loadFieldSeries(activity, "power",
					ActivitySourceService.PRIMARY_SOURCE_REF);
			power = loaded.isEmpty() ? null : loaded;
			boolean wantsModel = methodUsed.equals("model")
					|| resolved.stream().anyMatch(s -> s.endT() - s.startT() + 1 >= maxS);
			if (power != null && wantsModel) {
				model = flaggedModel != null ? flaggedModel : streamFlagService.fitHrModelFor(activity, flagParams);
			}
		}

		int low;
		Integer high;
		User athlete = activity.getAthlete();
		if (field.equals("heartrate")) {
			low = Math.max(HR_FLOOR, athlete.getRestingHr() == null ? 0 : athlete.getRestingHr());
			high = athlete.getMaxHr() == null || athlete.getMaxHr() == 0 ? HR_CEILING : athlete.getMaxHr();
		}
		else {
			Integer threshold = activity.getSport() == com.cadence.api.common.domain.Sport.RUN
					? athlete.getCriticalRunPower() : athlete.getFtp();
			low = 0;
			high = threshold == null || threshold == 0 ? null : (int) Math.rint(POWER_FTP_MULTIPLE * threshold);
		}

		List<StreamRepair.SegmentProposal> proposals = StreamRepair.propose(series, power,
				resolved.stream().map(s -> new StreamRepair.Segment(s.startT(), s.endT())).toList(), model,
				methodUsed, maxS, low, high);
		return new RepairProposal(field, methodUsed, model, proposals);
	}

	/** Same overrides as the flags endpoint; absent keys keep their defaults. */
	private static FlagParams flagParams(Map<String, Number> p) {
		if (p == null) {
			return FlagParams.defaults();
		}
		return FlagParams.of(dbl(p, "tolerance_bpm"), integer(p, "lock_min_duration_s"), integer(p, "tau_s"),
				dbl(p, "residual_bpm"), integer(p, "model_min_duration_s"), integer(p, "window_s"),
				dbl(p, "n_sigma"), dbl(p, "max_rate_bpm_per_s"), integer(p, "lock_max_gap_s"),
				integer(p, "model_max_gap_s"), integer(p, "spike_adjacent_s"));
	}

	private static Double dbl(Map<String, Number> p, String key) {
		Number n = p.get(key);
		return n == null ? null : n.doubleValue();
	}

	private static Integer integer(Map<String, Number> p, String key) {
		Number n = p.get(key);
		return n == null ? null : n.intValue();
	}
}
