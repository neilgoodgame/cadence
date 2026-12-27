package com.cadence.api.activities;

import com.cadence.api.activities.calc.NormalizedPowerCalculator;
import com.cadence.api.activities.calc.RunningPowerSanitizer;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.users.User;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/**
 * Builds and stores per-activity power/heart-rate histograms for the threshold-decay load term
 * (issue #485, docs/plans/threshold-decay.md section 2.3). Mirrors {@link
 * ActivitySectionsService}'s "own table, no row yet means it hasn't been built, lazy-build on
 * first read" pattern exactly - not something to redesign here. Matches the Python backend's
 * activities/intensity_histogram.py.
 */
@Service
public class ActivityIntensityHistogramService {

	private final RecordRepository recordRepository;
	private final ActivityIntensityHistogramRepository histogramRepository;

	public ActivityIntensityHistogramService(
			RecordRepository recordRepository, ActivityIntensityHistogramRepository histogramRepository) {
		this.recordRepository = recordRepository;
		this.histogramRepository = histogramRepository;
	}

	/** Seconds spent at each rounded value - each entry assumed to cover one second, the same
	 * ~1Hz assumption {@link NormalizedPowerCalculator} already makes (no new assumption
	 * introduced here). Empty with nothing to tally (every sample missing). */
	private static Map<Integer, Integer> tally(List<? extends Number> values) {
		Map<Integer, Integer> counts = new HashMap<>();
		for (Number v : values) {
			if (v == null) {
				continue;
			}
			int key = (int) Math.round(v.doubleValue());
			counts.merge(key, 1, Integer::sum);
		}
		return counts.isEmpty() ? null : counts;
	}

	public record HistogramPair(Map<Integer, Integer> power30s, Map<Integer, Integer> heartrate) {
	}

	/** Pure: `powerSeries`/`hrSeries` -> `(power30sHistogram, heartrateHistogram)`. The caller is
	 * responsible for any gating (e.g. a running-power-source exclusion) - this just tallies
	 * whatever series it's given. Power is smoothed first (via {@link
	 * NormalizedPowerCalculator#rollingMean}); heart rate is tallied raw - the design doc only
	 * calls for smoothing on the power side. */
	public static HistogramPair buildHistogram(List<Integer> powerSeries, List<Integer> hrSeries) {
		boolean anyPower = powerSeries.stream().anyMatch(p -> p != null);
		Map<Integer, Integer> powerHist = anyPower
				? tally(NormalizedPowerCalculator.rollingMean(powerSeries, NormalizedPowerCalculator.WINDOW))
				: null;
		Map<Integer, Integer> hrHist = tally(hrSeries);
		return new HistogramPair(powerHist, hrHist);
	}

	/** (Re)builds and saves the activity's intensity histogram. `powerSeries`/`hrSeries` should
	 * already be gated for running-power-source exclusion if applicable, matching every other
	 * {@code NormalizedPowerCalculator.compute} caller's own convention of gating before the
	 * call. */
	@Transactional
	public ActivityIntensityHistogram rebuildHistogram(Activity activity, List<Integer> powerSeries, List<Integer> hrSeries) {
		HistogramPair histograms = buildHistogram(powerSeries, hrSeries);
		ActivityIntensityHistogram histogram = histogramRepository.findById(activity.getId())
				.orElseGet(() -> new ActivityIntensityHistogram(activity.getId()));
		histogram.setPower30s(histograms.power30s());
		histogram.setHeartrate(histograms.heartrate());
		return histogramRepository.save(histogram);
	}

	/** The stored histogram, built on first read - fetches and gates its own records since
	 * there's no external caller to do it in this path (unlike {@link #rebuildHistogram}'s other
	 * two call sites, which already have a gated series at hand). Use the caller's loaded athlete
	 * for the power source and cap because the activity may have a detached athlete proxy. */
	@Transactional
	public ActivityIntensityHistogram ensureHistogram(Activity activity, User athlete) {
		return histogramRepository.findById(activity.getId()).orElseGet(() -> {
			List<RecordRepository.PowerHeartrate> rows =
					recordRepository.findPowerHeartrateByActivityIdOrderByT(activity.getId());
			List<Integer> powerSeries = rows.stream().map(RecordRepository.PowerHeartrate::getPower).toList();
			if (activity.getSport() == Sport.RUN) {
				powerSeries = activity.matchesRunningPowerPreference(athlete)
						? RunningPowerSanitizer.sanitize(powerSeries, activity.getSport(), athlete.getMaxRunningPowerWatts())
						: Collections.nCopies(powerSeries.size(), null);
			}
			List<Integer> hrSeries = rows.stream().map(RecordRepository.PowerHeartrate::getHeartrateForStats).toList();
			// Insert-if-absent rather than rebuildHistogram's save(): two requests can both miss
			// the findById above and build the same activity's histogram concurrently. Whichever
			// inserts first wins, and both then read that row back.
			HistogramPair histograms = buildHistogram(powerSeries, hrSeries);
			histogramRepository.insertIfAbsent(activity.getId(), toJson(histograms.power30s()),
					toJson(histograms.heartrate()));
			return histogramRepository.findById(activity.getId()).orElseThrow();
		});
	}

	/** {@link #ensureHistogram} for many activities, keyed by activity id: the stored histograms in
	 * one query per 1000 activities, and only the missing ones built one by one. For a caller
	 * reading a long range (DecayLoadService.loadInputs, issue #732 review), where a findById per
	 * activity was most of the cost. */
	@Transactional
	public Map<String, ActivityIntensityHistogram> ensureHistograms(List<Activity> activities, User athlete) {
		Map<String, ActivityIntensityHistogram> byId = new HashMap<>();
		for (int offset = 0; offset < activities.size(); offset += 1000) {
			List<String> ids = activities.subList(offset, Math.min(offset + 1000, activities.size())).stream()
					.map(Activity::getId).toList();
			histogramRepository.findAllById(ids).forEach(h -> byId.put(h.getActivityId(), h));
		}
		for (Activity activity : activities) {
			byId.computeIfAbsent(activity.getId(), id -> ensureHistogram(activity, athlete));
		}
		return byId;
	}

	/** {"watts": seconds, ...} for the jsonb columns - the same shape Hibernate writes for these
	 * Map<Integer, Integer> fields. */
	static String toJson(Map<Integer, Integer> histogram) {
		if (histogram == null) {
			return null;
		}
		StringBuilder json = new StringBuilder("{");
		histogram.entrySet().stream().sorted(Map.Entry.comparingByKey()).forEach(e -> {
			if (json.length() > 1) {
				json.append(',');
			}
			json.append('"').append(e.getKey()).append("\":").append(e.getValue());
		});
		return json.append('}').toString();
	}
}
