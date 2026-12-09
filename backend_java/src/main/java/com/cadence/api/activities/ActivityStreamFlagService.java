package com.cadence.api.activities;

import com.cadence.api.activities.calc.CadenceLockDetector;
import com.cadence.api.activities.calc.DropoutDetector;
import com.cadence.api.activities.calc.HrPowerModel;
import com.cadence.api.activities.calc.ImplausibleJumpDetector;
import com.cadence.api.activities.calc.SpikeDetector;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.common.error.NotFoundException;
import com.cadence.api.common.error.ValidationException;
import com.cadence.api.users.User;
import com.fasterxml.jackson.annotation.JsonCreator;
import com.fasterxml.jackson.annotation.JsonValue;
import java.math.BigDecimal;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/**
 * Issue #540 (phase 6) / #636 (part 1): GET .../streams/flags - one read-only endpoint in front
 * of several pure-computation detectors, with one request/response shape:
 * <ul>
 * <li>CONTACT_LOSS: field=power -&gt; {@link DropoutDetector}; heartrate/cadence -&gt; {@link
 * ImplausibleJumpDetector} (both need a reference to confirm anything, unchanged from #540).</li>
 * <li>CADENCE_LOCK (heartrate): {@link CadenceLockDetector} - HR sitting at step rate.</li>
 * <li>HR_MODEL (heartrate, needs power): {@link HrPowerModel} - HR far from a power-driven
 * prediction.</li>
 * <li>SPIKE (heartrate or power): {@link SpikeDetector} - Hampel filter plus a rate limit.</li>
 * <li>ALL: every kind that applies to the field, merged into one list with kinds per segment.</li>
 * </ul>
 *
 * <p>CADENCE_LOCK, HR_MODEL and SPIKE are reference-free. When a reference stream is given, this
 * service applies one rule to all three: a segment the reference disagrees with is
 * referenceConfirmed; a segment the reference <em>agrees</em> with is dropped (the primary was
 * right after all); with no or too little reference data the segment stays, unconfirmed.
 *
 * <p>Never persists - flags are always recomputed fresh. {@link ActivityStreamPatchService} calls
 * back into this service for its {@code segments="flagged"} case. Mirrors backend's
 * activities/stream_flag_service.py - keep the two in sync.
 */
@Service
public class ActivityStreamFlagService {

	public enum Kind {
		CONTACT_LOSS, CADENCE_LOCK, HR_MODEL, SPIKE, ALL;

		@JsonValue
		public String wireValue() {
			return name().toLowerCase(Locale.ROOT);
		}

		@JsonCreator
		public static Kind fromWireValue(String value) {
			return Kind.valueOf(value.toUpperCase(Locale.ROOT));
		}
	}

	// Order kinds are listed in on a merged segment - contact_loss first, so a run matching both
	// contact_loss and spike (a 200+ bpm freeze is both) reads as contact loss.
	private static final List<String> KIND_ORDER = List.of("contact_loss", "cadence_lock", "hr_model", "spike");

	// Reference rule for the reference-free kinds - see the class Javadoc.
	private static final double REFERENCE_MIN_COVERAGE = 0.5;
	private static final double REFERENCE_HR_DISAGREEMENT_BPM = 15.0;
	private static final double REFERENCE_POWER_RATIO = 0.25;

	// Pooled-fit fallback for HR_MODEL: the athlete's same-sport activities in this window before
	// the target (at most 10, see ActivityRepository).
	private static final Duration RECENT_WINDOW = Duration.ofDays(30);

	// Step-rate lock only means anything on foot: on a bike, HR near 2 x crank cadence is ordinary.
	private static final Set<Sport> FOOT_SPORTS = Set.of(Sport.RUN, Sport.WALK);

	// kind=ALL: a spike within this many seconds of (or overlapping) a cadence_lock or hr_model
	// segment is the edge of that artefact - the lock's release step, or the jump as it engages - so
	// it widens that segment instead of being listed as a separate spike.
	public static final int DEFAULT_SPIKE_ADJACENT_S = 10;

	/**
	 * Every tunable detector threshold, echoed back on every response so a caller can see exactly
	 * what produced the segments. Optional overrides arrive as request params of the same
	 * (snake_case) names.
	 */
	public record FlagParams(double toleranceBpm, int lockMinDurationS, int tauS, double residualBpm,
			int modelMinDurationS, int windowS, double nSigma, double maxRateBpmPerS, int lockMaxGapS,
			int modelMaxGapS, int spikeAdjacentS) {

		public static FlagParams defaults() {
			return new FlagParams(CadenceLockDetector.DEFAULT_TOLERANCE_BPM, CadenceLockDetector.DEFAULT_MIN_DURATION_S,
					HrPowerModel.DEFAULT_TAU_S, HrPowerModel.DEFAULT_RESIDUAL_BPM, HrPowerModel.DEFAULT_MIN_DURATION_S,
					SpikeDetector.DEFAULT_WINDOW_S, SpikeDetector.DEFAULT_N_SIGMA, SpikeDetector.DEFAULT_MAX_RATE_BPM_PER_S,
					CadenceLockDetector.DEFAULT_MAX_GAP_S, HrPowerModel.DEFAULT_MAX_GAP_S, DEFAULT_SPIKE_ADJACENT_S);
		}

		/** Validates and applies overrides; null keeps the default. An even windowS is rounded up
		 * to odd so the Hampel window stays centred. */
		public static FlagParams of(Double toleranceBpm, Integer lockMinDurationS, Integer tauS, Double residualBpm,
				Integer modelMinDurationS, Integer windowS, Double nSigma, Double maxRateBpmPerS, Integer lockMaxGapS,
				Integer modelMaxGapS, Integer spikeAdjacentS) {
			FlagParams d = defaults();
			int window = (int) check("window_s", windowS, 5, 61, d.windowS());
			return new FlagParams(check("tolerance_bpm", toleranceBpm, 0.5, 20, d.toleranceBpm()),
					(int) check("lock_min_duration_s", lockMinDurationS, 10, 3600, d.lockMinDurationS()),
					(int) check("tau_s", tauS, 10, 180, d.tauS()),
					check("residual_bpm", residualBpm, 3, 60, d.residualBpm()),
					(int) check("model_min_duration_s", modelMinDurationS, 5, 3600, d.modelMinDurationS()),
					window % 2 == 0 ? window + 1 : window, check("n_sigma", nSigma, 1, 10, d.nSigma()),
					check("max_rate_bpm_per_s", maxRateBpmPerS, 1, 30, d.maxRateBpmPerS()),
					(int) check("lock_max_gap_s", lockMaxGapS, 0, 300, d.lockMaxGapS()),
					(int) check("model_max_gap_s", modelMaxGapS, 0, 300, d.modelMaxGapS()),
					(int) check("spike_adjacent_s", spikeAdjacentS, 0, 300, d.spikeAdjacentS()));
		}

		private static double check(String name, Number value, double low, double high, double fallback) {
			if (value == null) {
				return fallback;
			}
			double v = value.doubleValue();
			if (!(v >= low && v <= high)) { // written this way so NaN is rejected
				throw new ValidationException(name + " must be between " + plain(low) + " and " + plain(high) + ".", name);
			}
			return v;
		}

		private static String plain(double value) {
			return BigDecimal.valueOf(value).stripTrailingZeros().toPlainString();
		}
	}

	/** One flagged [startT, endT] inclusive span, normalized from whichever detector produced it -
	 * the one shape {@link ActivityStreamPatchService} and the REST response both deal in. kinds
	 * lists every detector that flagged (part of) it; multiplier is the step-rate multiplier for a
	 * cadence lock (null otherwise). referenceConfirmed is always true for CONTACT_LOSS (its
	 * detectors drop anything they can't confirm); for the reference-free kinds see the class
	 * Javadoc. */
	public record FlagSegment(int startT, int endT, boolean referenceConfirmed, List<String> kinds,
			Integer multiplier) {

		public FlagSegment(int startT, int endT, boolean referenceConfirmed) {
			this(startT, endT, referenceConfirmed, List.of(), null);
		}
	}

	/** skipped lists kinds that couldn't run (e.g. hr_model with no power, or too little data to
	 * fit). */
	public record StreamFlagsResult(String field, Kind kind, List<FlagSegment> segments, FlagParams params,
			HrPowerModel.Model model, List<String> skipped) {

		public StreamFlagsResult(String field, Kind kind, List<FlagSegment> segments) {
			this(field, kind, segments, FlagParams.defaults(), null, List.of());
		}
	}

	private final ActivityRepository activityRepository;
	private final ActivitySourceService activitySourceService;

	public ActivityStreamFlagService(ActivityRepository activityRepository, ActivitySourceService activitySourceService) {
		this.activityRepository = activityRepository;
		this.activitySourceService = activitySourceService;
	}

	/** Lazily loaded series for one request, so kind=ALL reads each stream once. */
	private final class Streams {

		private final Activity activity;
		private final String referenceRef;
		private final Map<String, Map<Integer, Integer>> cache = new HashMap<>();

		Streams(Activity activity, String referenceRef) {
			this.activity = activity;
			this.referenceRef = referenceRef;
		}

		Map<Integer, Integer> primary(String field) {
			return load(field, ActivitySourceService.PRIMARY_SOURCE_REF);
		}

		Map<Integer, Integer> reference(String field) {
			return referenceRef == null ? null : load(field, referenceRef);
		}

		private Map<Integer, Integer> load(String field, String ref) {
			return cache.computeIfAbsent(field + "\u0000" + ref,
					key -> activitySourceService.loadFieldSeries(activity, field, ref));
		}
	}

	@Transactional(readOnly = true)
	public StreamFlagsResult detectStreamFlags(String activityId, String field, Kind kind, String reference) {
		return detectStreamFlags(activityId, field, kind, reference, FlagParams.defaults());
	}

	/** kind=CONTACT_LOSS: field power/heartrate/cadence. CADENCE_LOCK/HR_MODEL: heartrate. SPIKE:
	 * heartrate/power. ALL: any valid field. reference, when given, is a source ref ("primary" or
	 * a real ActivitySource id) - the corroborating stream; omitting it is allowed (weaker
	 * evidence). */
	@Transactional(readOnly = true)
	public StreamFlagsResult detectStreamFlags(String activityId, String field, Kind kind, String reference,
			FlagParams params) {
		if (ActivitySourceService.PRIMARY_SOURCE_REF.equals(reference) && kind != Kind.CONTACT_LOSS) {
			// A stream compared with itself always agrees, which would drop every segment.
			throw new ValidationException("kind=" + kind.wireValue() + " needs a reference other than 'primary'.",
					"reference");
		}
		Activity activity = activityRepository.findById(activityId)
				.orElseThrow(() -> new NotFoundException("No such activity."));
		Streams streams = new Streams(activity, reference);
		HrPowerModel.Model model = null;
		List<String> skipped = List.of();
		List<FlagSegment> segments;
		switch (kind) {
			case CONTACT_LOSS -> segments = contactLossSegments(streams, field);
			case CADENCE_LOCK -> {
				segments = cadenceLockSegments(streams, field, params);
				if (!FOOT_SPORTS.contains(activity.getSport())) {
					skipped = List.of("cadence_lock");
				}
			}
			case SPIKE -> segments = spikeSegments(streams, field, params);
			case HR_MODEL -> {
				ModelOutcome outcome = hrModelSegments(streams, field, params);
				segments = outcome.segments();
				model = outcome.model();
				if (model == null) {
					skipped = List.of("hr_model");
				}
			}
			default -> {
				AllOutcome outcome = allSegments(streams, field, params);
				segments = outcome.segments();
				model = outcome.model();
				skipped = outcome.skipped();
			}
		}
		return new StreamFlagsResult(field, kind, segments, params, model, skipped);
	}

	private List<FlagSegment> contactLossSegments(Streams streams, String field) {
		ActivitySourceService.validateField(field);
		Map<Integer, Integer> primary = streams.primary(field);
		Map<Integer, Integer> referenceSeries = streams.reference(field);
		List<String> kinds = List.of("contact_loss");

		List<FlagSegment> segments = new ArrayList<>();
		if (field.equals("power")) {
			// Same single-stream fallback ActivitySourceService.detectPowerDropouts already uses:
			// cadence is only loaded when there's no reference to confirm against.
			Map<Integer, Integer> cadenceSeries = referenceSeries == null ? streams.primary("cadence") : null;
			DropoutDetector.DropoutResult result = DropoutDetector.detectDropouts(primary, referenceSeries, cadenceSeries);
			for (DropoutDetector.DropoutRun run : result.runs()) {
				segments.add(new FlagSegment(run.startT(), run.startT() + run.length() - 1, true, kinds, null));
			}
			return segments;
		}

		ImplausibleJumpDetector.ImplausibleJumpResult result = ImplausibleJumpDetector.detectImplausibleJumps(primary,
				field, referenceSeries);
		for (ImplausibleJumpDetector.ImplausibleRun run : result.runs()) {
			segments.add(new FlagSegment(run.startT(), run.startT() + run.length() - 1, true, kinds, null));
		}
		return segments;
	}

	private static void requireField(String kind, String field, List<String> allowed) {
		if (!allowed.contains(field)) {
			String quoted = String.join(" or ", allowed.stream().map(f -> "'" + f + "'").toList());
			throw new ValidationException("kind=" + kind + " only supports field=" + quoted + ".", "field");
		}
	}

	private static double median(List<Double> values) {
		double[] array = values.stream().mapToDouble(Double::doubleValue).sorted().toArray();
		int n = array.length;
		return n % 2 == 1 ? array[n / 2] : (array[n / 2 - 1] + array[n / 2]) / 2.0;
	}

	private List<FlagSegment> applyReference(List<FlagSegment> segments, Streams streams, String field) {
		Map<Integer, Integer> reference = streams.reference(field);
		if (reference == null) {
			return segments;
		}
		Map<Integer, Integer> primary = streams.primary(field);
		List<FlagSegment> kept = new ArrayList<>();
		for (FlagSegment segment : segments) {
			List<Double> differences = new ArrayList<>();
			List<Double> referenceValues = new ArrayList<>();
			for (int t = segment.startT(); t <= segment.endT(); t++) {
				if (primary.containsKey(t) && reference.containsKey(t)) {
					differences.add((double) Math.abs(primary.get(t) - reference.get(t)));
					referenceValues.add((double) reference.get(t));
				}
			}
			if (differences.size() < REFERENCE_MIN_COVERAGE * (segment.endT() - segment.startT() + 1)) {
				kept.add(segment); // too little reference to judge: keep, unconfirmed
				continue;
			}
			double threshold = field.equals("heartrate") ? REFERENCE_HR_DISAGREEMENT_BPM
					: REFERENCE_POWER_RATIO * median(referenceValues);
			if (median(differences) > threshold) {
				kept.add(new FlagSegment(segment.startT(), segment.endT(), true, segment.kinds(), segment.multiplier()));
			}
			// else: the reference agrees with the primary - not an artefact, dropped
		}
		return kept;
	}

	private List<FlagSegment> cadenceLockSegments(Streams streams, String field, FlagParams params) {
		requireField("cadence_lock", field, List.of("heartrate"));
		if (!FOOT_SPORTS.contains(streams.activity.getSport())) {
			return List.of();
		}
		List<FlagSegment> segments = new ArrayList<>();
		for (CadenceLockDetector.LockRun run : CadenceLockDetector.detectCadenceLock(streams.primary("heartrate"),
				streams.primary("cadence"), params.toleranceBpm(), params.lockMinDurationS(), params.lockMaxGapS())) {
			segments.add(new FlagSegment(run.startT(), run.endT(), false, List.of("cadence_lock"), run.multiplier()));
		}
		return applyReference(segments, streams, "heartrate");
	}

	private static Double thresholdPower(Activity activity) {
		User athlete = activity.getAthlete();
		Integer value = activity.getSport() == Sport.RUN ? athlete.getCriticalRunPower() : athlete.getFtp();
		return value == null || value == 0 ? null : value.doubleValue();
	}

	private List<FlagSegment> spikeSegments(Streams streams, String field, FlagParams params) {
		requireField("spike", field, SpikeDetector.SUPPORTED_FIELDS);
		Map<Integer, Integer> power = streams.primary("power");
		List<FlagSegment> segments = new ArrayList<>();
		for (SpikeDetector.SpikeRun run : SpikeDetector.detectSpikes(streams.primary(field), field,
				power.isEmpty() ? null : power, field.equals("power") ? thresholdPower(streams.activity) : null,
				params.windowS(), params.nSigma(), params.maxRateBpmPerS())) {
			segments.add(new FlagSegment(run.startT(), run.endT(), false, List.of("spike"), null));
		}
		return applyReference(segments, streams, field);
	}

	private List<HrPowerModel.Series> recentSeries(Activity activity) {
		List<HrPowerModel.Series> series = new ArrayList<>();
		// A duplicate target's own primary is the same session, so it must not count - excluded in the
		// query so the limit of 10 applies afterwards. Otherwise this just names the target itself.
		String excludedId = activity.getPrimaryActivity() != null ? activity.getPrimaryActivity().getId() : activity.getId();
		for (Activity other : activityRepository
				.findTop10ByAthleteIdAndSportAndStartDateGreaterThanEqualAndStartDateLessThanAndPrimaryActivityIsNullAndIdNotOrderByStartDateDesc(
						activity.getAthlete().getId(), activity.getSport(), activity.getStartDate().minus(RECENT_WINDOW),
						activity.getStartDate(), excludedId)) {
			Map<Integer, Integer> hr = activitySourceService.loadFieldSeries(other, "heartrate",
					ActivitySourceService.PRIMARY_SOURCE_REF);
			Map<Integer, Integer> power = activitySourceService.loadFieldSeries(other, "power",
					ActivitySourceService.PRIMARY_SOURCE_REF);
			if (!hr.isEmpty() && !power.isEmpty()) {
				series.add(new HrPowerModel.Series(hr, power));
			}
		}
		return series;
	}

	/** The activity's own fit when it's trustworthy, else a pooled fit on recent activities when
	 * that is, else null. Seconds already flagged as a lock or a spike are left out of the fit. */
	private HrPowerModel.Model fitHrModel(Streams streams, FlagParams params) {
		Map<Integer, Integer> hr = streams.primary("heartrate");
		Map<Integer, Integer> power = streams.primary("power");
		Set<Integer> exclude = new HashSet<>();
		List<FlagSegment> flagged = new ArrayList<>(cadenceLockSegments(streams, "heartrate", params));
		flagged.addAll(spikeSegments(streams, "heartrate", params));
		for (FlagSegment segment : flagged) {
			for (int t = segment.startT(); t <= segment.endT(); t++) {
				exclude.add(t);
			}
		}

		HrPowerModel.Model own = HrPowerModel.fitActivity(hr, power, exclude, params.tauS(), params.residualBpm());
		if (HrPowerModel.isTrustworthy(own, params.residualBpm())) {
			return own;
		}
		HrPowerModel.Model pooled = HrPowerModel.fitPooled(recentSeries(streams.activity), hr, power, exclude,
				params.tauS());
		return HrPowerModel.isTrustworthy(pooled, params.residualBpm()) ? pooled : null;
	}

	/** The trusted HR-from-power model for the activity, or null when it has no power stream, is a
	 * multisport session (one fit can't span several sports), or no fit is trustworthy. Used by
	 * ActivityStreamRepairProposalService, which fills a flagged stretch from the prediction. */
	@Transactional(readOnly = true)
	public HrPowerModel.Model fitHrModelFor(Activity activity, FlagParams params) {
		Streams streams = new Streams(activity, null);
		if (activity.getSport() == Sport.MULTISPORT || streams.primary("power").isEmpty()
				|| streams.primary("heartrate").isEmpty()) {
			return null;
		}
		return fitHrModel(streams, params);
	}

	private record ModelOutcome(List<FlagSegment> segments, HrPowerModel.Model model) {
	}

	private ModelOutcome hrModelSegments(Streams streams, String field, FlagParams params) {
		requireField("hr_model", field, List.of("heartrate"));
		if (streams.activity.getSport() == Sport.MULTISPORT) {
			// One fit can't span several sports; the legs are checked on their own.
			return new ModelOutcome(List.of(), null);
		}
		if (streams.primary("power").isEmpty()) {
			throw new ValidationException("kind=hr_model needs a power stream on this activity.", "kind");
		}
		HrPowerModel.Model model = fitHrModel(streams, params);
		if (model == null) {
			return new ModelOutcome(List.of(), null);
		}
		List<FlagSegment> segments = new ArrayList<>();
		for (HrPowerModel.ResidualRun run : HrPowerModel.detectModelResiduals(streams.primary("heartrate"),
				streams.primary("power"), model, params.residualBpm(), params.modelMinDurationS(),
				params.modelMaxGapS())) {
			segments.add(new FlagSegment(run.startT(), run.endT(), false, List.of("hr_model"), null));
		}
		return new ModelOutcome(applyReference(segments, streams, "heartrate"), model);
	}

	/** Overlapping or touching segments merge into one: kinds unioned in KIND_ORDER, confirmed
	 * only if every part was, multiplier kept from whichever part had one. */
	public static List<FlagSegment> mergeSegments(List<FlagSegment> segments) {
		List<FlagSegment> sorted = segments.stream()
				.sorted(Comparator.comparingInt(FlagSegment::startT).thenComparingInt(FlagSegment::endT))
				.toList();
		List<FlagSegment> merged = new ArrayList<>();
		for (FlagSegment segment : sorted) {
			if (!merged.isEmpty() && segment.startT() <= merged.get(merged.size() - 1).endT() + 1) {
				FlagSegment last = merged.remove(merged.size() - 1);
				Set<String> kinds = new LinkedHashSet<>(last.kinds());
				kinds.addAll(segment.kinds());
				merged.add(new FlagSegment(last.startT(), Math.max(last.endT(), segment.endT()),
						last.referenceConfirmed() && segment.referenceConfirmed(),
						KIND_ORDER.stream().filter(kinds::contains).toList(),
						last.multiplier() != null ? last.multiplier() : segment.multiplier()));
			}
			else {
				merged.add(segment);
			}
		}
		return merged;
	}

	private record AllOutcome(List<FlagSegment> segments, HrPowerModel.Model model, List<String> skipped) {
	}

	/** Long (cadence_lock / hr_model) segments widened by the spikes they absorbed, and the spikes
	 * left over. */
	public record Absorbed(List<FlagSegment> longSegments, List<FlagSegment> spikes) {
	}

	/** Folds each spike that overlaps or lies within adjacentS seconds of a long segment into the
	 * nearest such segment, widening it; the rest stay separate spikes. */
	public static Absorbed absorbAdjacentSpikes(List<FlagSegment> longSegments, List<FlagSegment> spikes,
			int adjacentS) {
		List<FlagSegment> widened = new ArrayList<>(longSegments);
		List<FlagSegment> remaining = new ArrayList<>();
		for (FlagSegment spike : spikes) {
			int best = -1;
			int bestGap = Integer.MAX_VALUE;
			for (int i = 0; i < widened.size(); i++) {
				FlagSegment seg = widened.get(i);
				int gap = Math.max(Math.max(spike.startT() - seg.endT() - 1, seg.startT() - spike.endT() - 1), 0);
				if (gap <= adjacentS && gap < bestGap) {
					best = i;
					bestGap = gap;
				}
			}
			if (best < 0) {
				remaining.add(spike);
				continue;
			}
			FlagSegment seg = widened.get(best);
			widened.set(best, new FlagSegment(Math.min(seg.startT(), spike.startT()), Math.max(seg.endT(), spike.endT()),
					// Widening with an unconfirmed spike leaves the whole segment unconfirmed; a spike
					// already inside the segment adds nothing to it.
					seg.referenceConfirmed() && (spike.referenceConfirmed()
							|| (seg.startT() <= spike.startT() && spike.endT() <= seg.endT())),
					seg.kinds(), seg.multiplier()));
		}
		return new Absorbed(widened, remaining);
	}

	private AllOutcome allSegments(Streams streams, String field, FlagParams params) {
		ActivitySourceService.validateField(field);
		List<FlagSegment> contactLoss = contactLossSegments(streams, field);
		List<FlagSegment> longSegments = new ArrayList<>();
		HrPowerModel.Model model = null;
		List<String> skipped = new ArrayList<>();
		if (field.equals("heartrate")) {
			if (FOOT_SPORTS.contains(streams.activity.getSport())) {
				longSegments.addAll(cadenceLockSegments(streams, field, params));
			}
			else {
				skipped.add("cadence_lock");
			}
			if (!streams.primary("power").isEmpty()) {
				ModelOutcome outcome = hrModelSegments(streams, field, params);
				longSegments.addAll(outcome.segments());
				model = outcome.model();
				if (model == null) {
					skipped.add("hr_model");
				}
			}
			else {
				skipped.add("hr_model");
			}
		}
		List<FlagSegment> spikes = SpikeDetector.SUPPORTED_FIELDS.contains(field)
				? spikeSegments(streams, field, params)
				: List.of();
		Absorbed absorbed = absorbAdjacentSpikes(longSegments, spikes, params.spikeAdjacentS());
		List<FlagSegment> segments = new ArrayList<>(contactLoss);
		segments.addAll(absorbed.longSegments());
		segments.addAll(absorbed.spikes());
		return new AllOutcome(mergeSegments(segments), model, skipped);
	}
}
