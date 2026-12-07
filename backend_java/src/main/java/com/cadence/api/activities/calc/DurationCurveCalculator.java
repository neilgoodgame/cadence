package com.cadence.api.activities.calc;

import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/** Sliding-window best average over a series (power or heart rate), for duration curves and best-effort windows alike. */
public final class DurationCurveCalculator {

	/** Best average over exactly {@code window} samples, or {@code null} if the series is shorter than the window. */
	public static Double bestAverage(List<Integer> series, int window) {
		return bestAverage(series, window, null);
	}

	/** As {@link #bestAverage(List, int)}, but with {@code excluded} (issue #636 part 3b) a window that
	 * contains any excluded second is skipped outright - those seconds are not zero-filled and no window
	 * spanning one counts - and {@code null} is returned if no window is left. */
	public static Double bestAverage(List<Integer> series, int window, List<Boolean> excluded) {
		int n = series.size();
		if (window > n || window <= 0) {
			return null;
		}
		if (excluded != null && excluded.stream().anyMatch(Boolean.TRUE::equals)) {
			long[] valuePrefix = new long[n + 1];
			int[] badPrefix = new int[n + 1];
			for (int i = 0; i < n; i++) {
				valuePrefix[i + 1] = valuePrefix[i] + orZero(series.get(i));
				badPrefix[i + 1] = badPrefix[i] + (Boolean.TRUE.equals(excluded.get(i)) ? 1 : 0);
			}
			Double bestMasked = null;
			for (int start = 0; start + window <= n; start++) {
				if (badPrefix[start + window] - badPrefix[start] != 0) {
					continue;
				}
				double avg = (valuePrefix[start + window] - valuePrefix[start]) / (double) window;
				if (bestMasked == null || avg > bestMasked) {
					bestMasked = avg;
				}
			}
			return bestMasked;
		}
		long windowSum = 0;
		for (int i = 0; i < window; i++) {
			windowSum += orZero(series.get(i));
		}
		double best = windowSum / (double) window;
		for (int i = window; i < n; i++) {
			windowSum += orZero(series.get(i)) - orZero(series.get(i - window));
			double avg = windowSum / (double) window;
			if (avg > best) {
				best = avg;
			}
		}
		return best;
	}

	/** bestAverage's own value, plus the winning window's start index - durability's startOffsetS needs to
	 * know *where* the best window was, not just its value. */
	public record BestWindow(double average, int startIndex) {}

	public static BestWindow bestAverageWithOffset(List<Integer> series, int window) {
		int n = series.size();
		if (window > n || window <= 0) {
			return null;
		}
		long windowSum = 0;
		for (int i = 0; i < window; i++) {
			windowSum += orZero(series.get(i));
		}
		double best = windowSum / (double) window;
		int bestStart = 0;
		for (int i = window; i < n; i++) {
			windowSum += orZero(series.get(i)) - orZero(series.get(i - window));
			double avg = windowSum / (double) window;
			if (avg > best) {
				best = avg;
				bestStart = i - window + 1;
			}
		}
		return new BestWindow(best, bestStart);
	}

	/** A point per duration that the series is at least as long as, e.g. {@code {5: 712.0, 300: 351.0}}. */
	public static Map<Integer, Double> compute(List<Integer> series, List<Integer> durations) {
		return compute(series, durations, null);
	}

	/** {@code excluded} (issue #636 part 3b) marks seconds kept out of the stat: no window containing one
	 * counts. The final whole-activity point is then the mean over the seconds that remain, as the
	 * activity's own average is. */
	public static Map<Integer, Double> compute(List<Integer> series, List<Integer> durations, List<Boolean> excluded) {
		Map<Integer, Double> points = new LinkedHashMap<>();
		for (int duration : durations) {
			Double best = bestAverage(series, duration, excluded);
			if (best != null) {
				points.put(duration, round1(best));
			}
		}
		// The contract documents that a curve extends to the full activity length when it
		// exceeds the longest standard window (the API's extendsTo field already reflects
		// this), with the final point being the whole-activity average - a "window == the
		// whole series" sliding window has exactly one position, so this is just its one value.
		int n = series.size();
		int longestStandardWindow = durations.stream().mapToInt(Integer::intValue).max().orElse(0);
		if (n > longestStandardWindow) {
			Double wholeActivityAvg;
			if (excluded != null && excluded.stream().anyMatch(Boolean.TRUE::equals)) {
				long sum = 0;
				int kept = 0;
				for (int i = 0; i < n; i++) {
					if (!Boolean.TRUE.equals(excluded.get(i))) {
						sum += orZero(series.get(i));
						kept++;
					}
				}
				wholeActivityAvg = kept == 0 ? null : sum / (double) kept;
			}
			else {
				wholeActivityAvg = bestAverage(series, n);
			}
			if (wholeActivityAvg != null) {
				points.put(n, round1(wholeActivityAvg));
			}
		}
		return points;
	}

	private static int orZero(Integer v) {
		return v != null ? v : 0;
	}

	private static double round1(double v) {
		return Math.round(v * 10) / 10.0;
	}

	private DurationCurveCalculator() {
	}
}
