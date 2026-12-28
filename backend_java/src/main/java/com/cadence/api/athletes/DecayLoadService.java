package com.cadence.api.athletes;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityIntensityHistogram;
import com.cadence.api.activities.ActivityIntensityHistogramService;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.users.User;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.springframework.stereotype.Service;

/**
 * {@code loadByDay} for {@link ThresholdDecay#simulate}, for real - deliberately thin: read-only
 * (no locking, no writes beyond histogram lazy-backfill, which is already idempotent) and doesn't
 * decide *which* anchor value to measure against - the caller (deferred to the next #485 slice,
 * which wires this into the real recompute paths) passes in whatever anchor was in effect at the
 * relevant point in time, since that's a wiring-layer decision this service has no business
 * making. Matches the Python backend's athletes/decay_load.py::load_by_day_for_athlete.
 */
@Service
public class DecayLoadService {

	private final ActivityRepository activityRepository;
	private final ActivityIntensityHistogramService histogramService;
	private final ZoneService zoneService;
	private final ExcludedThresholdCandidateRepository excludedThresholdCandidateRepository;
	private final ThresholdHistoryRepository thresholdHistoryRepository;

	public DecayLoadService(ActivityRepository activityRepository, ActivityIntensityHistogramService histogramService,
			ZoneService zoneService, ExcludedThresholdCandidateRepository excludedThresholdCandidateRepository,
			ThresholdHistoryRepository thresholdHistoryRepository) {
		this.activityRepository = activityRepository;
		this.histogramService = histogramService;
		this.zoneService = zoneService;
		this.excludedThresholdCandidateRepository = excludedThresholdCandidateRepository;
		this.thresholdHistoryRepository = thresholdHistoryRepository;
	}

	/** The power field whose anchor, and whose detection exclusions, a field's decay load is
	 * measured with. THRESHOLD_PACE has no pace histogram: per section 2.3 of the decay plan it
	 * uses the same run load as CRITICAL_RUN_POWER - run power against the critical-run-power
	 * anchor, with the HR fallback for runs whose power isn't trusted. A pace exclusion (usually
	 * bad GPS) says nothing about the power, so critical run power's exclusions apply. */
	private static ThresholdField loadPowerField(ThresholdField field) {
		return field == ThresholdField.THRESHOLD_PACE ? ThresholdField.CRITICAL_RUN_POWER : field;
	}

	/** The watts {@code field}'s decay load is measured against for an anchor of {@code
	 * anchorValue} set on {@code anchorDate}. For the power fields that's the anchor itself. For
	 * THRESHOLD_PACE it's the critical-run-power anchor in effect on that date (the latest
	 * measured or manual row on or before it), else the first measured running power, else null -
	 * in which case activityLoad takes the HR fallback for every run. Issue #732 review: the pace
	 * anchor (seconds per km) used to be passed in as if it were watts. Mirrors Django's
	 * decay_load.load_power_reference. */
	public Double loadPowerReference(User athlete, ThresholdField field, Double anchorValue, LocalDate anchorDate) {
		if (field != ThresholdField.THRESHOLD_PACE) {
			return anchorValue;
		}
		Integer value = thresholdHistoryRepository
				.findFirstByAthleteIdAndFieldAndCorrectionOnlyFalseAndKindNotAndEffectiveFromLessThanOrderByEffectiveFromDescIdDesc(
						athlete.getId(), ThresholdField.CRITICAL_RUN_POWER, ThresholdHistoryKind.DECAYED,
						anchorDate.plusDays(1))
				.map(ThresholdHistory::getValueNumeric)
				.orElse(null);
		if (value == null || value == 0) {
			value = thresholdHistoryRepository.firstMeasuredPower(athlete.getId(), ThresholdField.CRITICAL_RUN_POWER).orElse(null);
		}
		return value != null && value != 0 ? value.doubleValue() : null;
	}

	private boolean hasAnyPowerReference(User athlete, ThresholdField field) {
		if (field != ThresholdField.THRESHOLD_PACE) {
			return true;
		}
		var first = thresholdHistoryRepository.findFirstByAthleteIdAndFieldAndCorrectionOnlyFalseAndKindNotOrderByEffectiveFromAsc(
				athlete.getId(), ThresholdField.THRESHOLD_PACE, ThresholdHistoryKind.DECAYED);
		return first.isPresent() ? loadPowerReference(athlete, field, null, first.get().getEffectiveFrom()) != null
				: thresholdHistoryRepository.firstMeasuredPower(athlete.getId(), ThresholdField.CRITICAL_RUN_POWER).isPresent();
	}

	private static Sport sportFor(ThresholdField field) {
		return field == ThresholdField.FTP ? Sport.BIKE : Sport.RUN;
	}

	private static ZoneType zoneTypeFor(ThresholdField field) {
		return switch (field) {
			case FTP -> ZoneType.BIKE_POWER;
			case CRITICAL_RUN_POWER -> ZoneType.RUN_POWER;
			case THRESHOLD_PACE -> ZoneType.PACE;
		};
	}

	/** One activity's inputs to the decay load: its date, its 30 s power histogram (null when its
	 * power isn't trusted for this field - see {@link #loadInputs}) and its heart-rate histogram.
	 * Mirrors Django's decay_load.LoadInput. */
	public record LoadInput(LocalDate day, Map<Integer, Integer> power30s, Map<Integer, Integer> heartrate) {
	}

	/** Every qualifying activity (same sport/primaryActivity-is-null filter {@code
	 * ThresholdHistoryCalculator.currentWindowValue} already uses) in {@code [start, end]}, with
	 * its histograms - read once, so a resimulation that meets several anchors can measure each
	 * one's load from the same list ({@link #loadByDayFromInputs}) rather than re-reading
	 * overlapping ranges per anchor (issue #732 review).
	 *
	 * <p>An activity excluded from threshold detection for the field whose power the load uses
	 * (issue #616) has untrustworthy power, so it counts through its heart rate instead -
	 * activityLoad's own fallback for an activity without usable power. The session still counts
	 * as training, provided the athlete has an LTHR: without one the HR path has no reference, so
	 * it adds no load, the same as any other activity without usable power. */
	public List<LoadInput> loadInputs(User athlete, ThresholdField field, LocalDate start, LocalDate end) {
		Instant startInstant = start.atStartOfDay(ZoneOffset.UTC).toInstant();
		Instant endInstant = end.plusDays(1).atStartOfDay(ZoneOffset.UTC).toInstant();
		List<Activity> activities =
				activityRepository.findForThresholdWindow(athlete.getId(), sportFor(field), startInstant, endInstant);
		Map<String, ActivityIntensityHistogram> histograms = histogramService.ensureHistograms(activities, athlete);
		Set<String> excludedIds = excludedActivityIds(athlete, loadPowerField(field));
		List<LoadInput> inputs = new ArrayList<>(activities.size());
		for (Activity activity : activities) {
			ActivityIntensityHistogram histogram = histograms.get(activity.getId());
			Map<Integer, Integer> power = excludedIds.contains(activity.getId()) ? null : histogram.getPower30s();
			inputs.add(new LoadInput(activity.getStartDate().atZone(ZoneOffset.UTC).toLocalDate(), power,
					histogram.getHeartrate()));
		}
		return inputs;
	}

	/** {@code loadByDay} for {@link ThresholdDecay#simulate} from already-read inputs: each input
	 * dated in {@code [start, end]}, summed per day via {@link DecayLoad#activityLoad} against
	 * {@code reference} (watts - see {@link #loadPowerReference}), then smoothed via {@link
	 * DecayLoad#decayLoadSeries}. */
	public static Map<LocalDate, Double> loadByDayFromInputs(List<LoadInput> inputs, Double reference, Double lthr,
			LocalDate start, LocalDate end) {
		Map<LocalDate, Double> dailyLoads = new HashMap<>();
		for (LoadInput input : inputs) {
			if (!input.day().isBefore(start) && !input.day().isAfter(end)) {
				double load = DecayLoad.activityLoad(input.power30s(), input.heartrate(), reference, lthr);
				dailyLoads.merge(input.day(), load, Double::sum);
			}
		}
		return DecayLoad.decayLoadSeries(dailyLoads, end);
	}

	/** {@link #loadInputs} for {@code [start, end]}, measured against the given anchor by {@link
	 * #loadByDayFromInputs}. No anchor date, so not for THRESHOLD_PACE, which needs one to find
	 * its power reference - use the overload that takes it. */
	public Map<LocalDate, Double> loadByDayForAthlete(
			User athlete, ThresholdField field, Double anchorValue, Double lthr, LocalDate start, LocalDate end) {
		if (field == ThresholdField.THRESHOLD_PACE) {
			throw new IllegalArgumentException("threshold_pace decay load needs anchorDate to find its power reference");
		}
		return loadByDayForAthlete(athlete, field, anchorValue, lthr, start, end, null);
	}

	/** As above, with {@code anchorValue} (native units) turned into the watts the load is measured
	 * against by {@link #loadPowerReference} for an anchor set on {@code anchorDate}. Mirrors
	 * Django's load_by_day_for_athlete with anchor_date. */
	public Map<LocalDate, Double> loadByDayForAthlete(User athlete, ThresholdField field, Double anchorValue, Double lthr,
			LocalDate start, LocalDate end, LocalDate anchorDate) {
		if (field == ThresholdField.THRESHOLD_PACE && anchorDate == null) {
			throw new IllegalArgumentException("threshold_pace decay load needs anchorDate to find its power reference");
		}
		Double reference = anchorDate != null ? loadPowerReference(athlete, field, anchorValue, anchorDate) : anchorValue;
		return loadByDayFromInputs(loadInputs(athlete, field, start, end), reference, lthr, start, end);
	}

	/** Whether {@code activity}'s heart rate counts towards {@code field}'s decay load - {@link
	 * DecayLoad#activityLoad}'s HR fallback, which applies only without usable power (none
	 * recorded, excluded from detection of the field whose power the load uses, or - for
	 * THRESHOLD_PACE - no critical run power to measure it against), and only for a
	 * decay-enabled athlete with an LTHR. Issue #732: this is the one way a heart-rate edit can
	 * change a threshold ledger. */
	public boolean heartrateFeedsLoad(User athlete, Activity activity, ThresholdField field) {
		if (!athlete.isThresholdDecayEnabled() || athlete.getLthr() == null || athlete.getLthr() == 0) {
			return false;
		}
		Map<Integer, Integer> power = histogramService.ensureHistogram(activity, athlete).getPower30s();
		return power == null || power.isEmpty()
				|| excludedActivityIds(athlete, loadPowerField(field)).contains(activity.getId())
				|| !hasAnyPowerReference(athlete, field);
	}

	/** Issue #487: {@link DecayLoad#activityLoad} for exactly one activity, resolving its own
	 * histogram and reference threshold - the per-activity number {@code
	 * listActivityAboveZ2Load} exposes directly, and the per-day building block {@code
	 * computeAboveZ2FitnessSeries} sums into a CTL/ATL series. {@code athlete} is taken
	 * explicitly, not read off {@code activity.getAthlete()} - this is called from a batch over
	 * many activities outside any one transaction, so a lazy association on an activity fetched
	 * in an earlier (already-closed) transaction would throw {@code LazyInitializationException}
	 * (same gotcha as backend_java/CLAUDE.md's "controller loads an entity, lazy associations
	 * can't be read" note); the caller already has the athlete loaded anyway. {@code reference}
	 * overrides the activity's own in-effect anchor ({@link ZoneService#referenceFor(User,
	 * ZoneType, Activity)}) when given, e.g. to ask "what if FTP had been X the whole time" for
	 * calibration - never applies to the HR fallback's own lthr, which (like {@link
	 * #loadByDayForAthlete}) always reads the athlete's current stored value. Returns null (not
	 * 0.0) when there's no histogram data at all, or no reference to measure it against - {@link
	 * DecayLoad#activityLoad} itself conflates either of those with "zero load above cutoff",
	 * this wrapper doesn't.
	 *
	 * <p>For {@code THRESHOLD_PACE}, referenceFor resolves a pace-in-seconds number - if the same
	 * activity also has a power histogram, activityLoad's power branch would divide watts by that
	 * pace number, which is nonsensical. {@link #loadByDayForAthlete} measures pace load against
	 * the critical-run-power anchor instead ({@link #loadPowerReference}, issue #732 review); this
	 * per-activity wrapper, which feeds listActivityAboveZ2Load rather than decay, still has the
	 * old behaviour. */
	public Double aboveZ2LoadForActivity(Activity activity, User athlete, ThresholdField field, Double reference) {
		return aboveZ2LoadForActivity(activity, athlete, field, reference, excludedActivityIds(athlete, field));
	}

	/** The excluded-activity ids for (athlete, field), for a caller looping over many activities
	 * to load once and pass to {@link #aboveZ2LoadForActivity(Activity, User, ThresholdField,
	 * Double, Set)} instead of one query per activity. */
	public Set<String> excludedActivityIds(User athlete, ThresholdField field) {
		return new HashSet<>(excludedThresholdCandidateRepository.findActivityIdsByAthleteIdAndField(athlete.getId(), field));
	}

	public Double aboveZ2LoadForActivity(Activity activity, User athlete, ThresholdField field, Double reference,
			Set<String> excludedIds) {
		ActivityIntensityHistogram histogram = histogramService.ensureHistogram(activity, athlete);
		// Same HR fallback as loadByDayForAthlete for an activity excluded from this field's
		// threshold detection (issue #616).
		Map<Integer, Integer> power = excludedIds.contains(activity.getId()) ? null : histogram.getPower30s();
		if (power == null && histogram.getHeartrate() == null) {
			return null;
		}
		Double effectiveReference =
				reference != null ? reference : zoneService.referenceFor(athlete, zoneTypeFor(field), activity);
		if (effectiveReference == null || effectiveReference == 0.0) {
			return null;
		}
		Double lthr = athlete.getLthr() != null ? athlete.getLthr().doubleValue() : null;
		return DecayLoad.activityLoad(power, histogram.getHeartrate(), effectiveReference, lthr);
	}
}
