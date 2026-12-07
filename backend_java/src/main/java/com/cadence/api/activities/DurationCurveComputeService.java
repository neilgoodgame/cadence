package com.cadence.api.activities;

import com.cadence.api.activities.calc.DurationCurveCalculator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import org.springframework.stereotype.Service;

/**
 * Core duration-curve computation shared by the upload pipeline and the on-demand recompute
 * endpoint. Callers are responsible for transaction boundaries, for supplying the time-series
 * data, and for skipping {@code Sport.MULTISPORT} parents - a mixed-sport stream compares
 * incomparable efforts (see PostProcessNewActivityTasklet/DurationCurveRecomputeService).
 */
@Service
public class DurationCurveComputeService {

	private final DurationCurveRepository durationCurveRepository;

	public DurationCurveComputeService(DurationCurveRepository durationCurveRepository) {
		this.durationCurveRepository = durationCurveRepository;
	}

	/** Computes and persists whichever of power/HR curves the activity has data for. */
	public void computeForActivity(Activity activity, List<Integer> powerSeries, List<Integer> hrSeries) {
		computeForActivity(activity, powerSeries, hrSeries, null);
	}

	/** {@code hrExcluded} (issue #636 part 3b) marks seconds kept out of the heart-rate curve. */
	public void computeForActivity(Activity activity, List<Integer> powerSeries, List<Integer> hrSeries,
			List<Boolean> hrExcluded) {
		if (powerSeries.stream().anyMatch(Objects::nonNull)) {
			writeCurve(activity, DurationCurveMetric.POWER, powerSeries, BestEffortWindows.POWER_CURVE_DURATIONS, null);
		}
		if (hrSeries.stream().anyMatch(Objects::nonNull)) {
			writeCurve(activity, DurationCurveMetric.HEARTRATE, hrSeries, BestEffortWindows.HR_CURVE_DURATIONS, hrExcluded);
		} else {
			// No HR left to rate (e.g. every second excluded): drop a stale row.
			durationCurveRepository.findByActivityIdAndMetric(activity.getId(), DurationCurveMetric.HEARTRATE)
					.ifPresent(durationCurveRepository::delete);
		}
	}

	private void writeCurve(Activity activity, DurationCurveMetric metric, List<Integer> series, List<Integer> durations,
			List<Boolean> excluded) {
		Map<Integer, Double> points = DurationCurveCalculator.compute(series, durations, excluded);
		if (points.isEmpty()) {
			// Nothing computable now (every window touches an excluded second): drop a stale row.
			durationCurveRepository.findByActivityIdAndMetric(activity.getId(), metric)
					.ifPresent(durationCurveRepository::delete);
			return;
		}
		Map<String, Double> stringKeyedPoints = new LinkedHashMap<>();
		points.forEach((duration, value) -> stringKeyedPoints.put(String.valueOf(duration), value));

		DurationCurve curve = durationCurveRepository.findByActivityIdAndMetric(activity.getId(), metric).orElseGet(DurationCurve::new);
		curve.setActivity(activity);
		curve.setMetric(metric);
		curve.setExtendsTo(series.size());
		curve.setPoints(stringKeyedPoints);
		durationCurveRepository.save(curve);
	}
}
