package com.cadence.api.activities.calc;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

/**
 * Issue #636 (part 1): reference-free short-spike detection for heartrate and power - one-off
 * glitches such as a single 178 bpm second in a 155 bpm run, a 200+ bpm freeze, or 1200 W for
 * 4 s.
 *
 * <p>Two complementary checks, unioned:
 * <ul>
 * <li>Hampel filter: flag a second whose value is more than nSigma robust standard deviations
 * (1.4826 x MAD) from the median of a centred windowS window. Near the stream edges the window is
 * truncated rather than skipped, so a spike at t=0 is still caught.</li>
 * <li>Rate limit (heartrate only): a jump faster than maxRateBpmPerS that jumps back within
 * MAX_SPIKE_RUN_S seconds is a spike. A stream that <em>starts</em> inside a spike is handled by
 * its first jump back. An upward jump just after a hard power step is the start of an effort, not
 * a glitch, and is ignored.</li>
 * </ul>
 *
 * <p>Power additionally needs a level gate - Hampel alone would flag every legitimate sprint: a
 * power spike must also exceed 3x its 60 s rolling median and, when a threshold is known, 1.75 x
 * FTP, and the whole elevated run must be at most 5 s.
 *
 * <p>Runs longer than 30 s (heartrate) / 5 s (power) are left to {@link CadenceLockDetector} /
 * {@link HrPowerModel}. Pure computation. Mirrors backend's activities/spike_detection.py - keep
 * the two in sync.
 */
public final class SpikeDetector {

	public static final int DEFAULT_WINDOW_S = 21;
	public static final double DEFAULT_N_SIGMA = 3.0;
	public static final double DEFAULT_MAX_RATE_BPM_PER_S = 4.5;
	public static final List<String> SUPPORTED_FIELDS = List.of("heartrate", "power");

	private static final double MAD_SCALE = 1.4826;
	// A flat stretch has MAD 0, which would make every 1 bpm wobble an outlier.
	private static final Map<String, Double> MIN_SIGMA = Map.of("heartrate", 3.0, "power", 15.0);
	// Longest run still called a spike. Power's is short because a real sprint can sit at several
	// times FTP for 10 s or more, while meter glitches last a few seconds.
	private static final int MAX_SPIKE_RUN_S = 30;
	private static final Map<String, Integer> MAX_RUN_S = Map.of("heartrate", MAX_SPIKE_RUN_S, "power", 5);
	private static final int MERGE_GAP_S = 2;
	private static final int EFFORT_GRACE_S = 60;
	private static final double POWER_STEP_RATIO = 1.3;
	private static final int POWER_STEP_MIN_W = 30;
	private static final int POWER_STEP_WINDOW_S = 10;
	private static final double POWER_FTP_FACTOR = 1.75;
	private static final double POWER_MEDIAN_FACTOR = 3.0;
	private static final int POWER_MEDIAN_WINDOW_S = 60;

	private SpikeDetector() {
	}

	/** {@code endT} inclusive. */
	public record SpikeRun(int startT, int endT) {
	}

	/** Same as Python's statistics.median: the mean of the two middle values for an even count. */
	static double median(double[] values) {
		double[] sorted = values.clone();
		Arrays.sort(sorted);
		int n = sorted.length;
		return n % 2 == 1 ? sorted[n / 2] : (sorted[n / 2 - 1] + sorted[n / 2]) / 2.0;
	}

	private static double[] windowValues(Map<Integer, Integer> series, int[] ts, int t, int half) {
		int lo = lowerBound(ts, t - half);
		int hi = lowerBound(ts, t + half + 1);
		double[] values = new double[hi - lo];
		for (int i = lo; i < hi; i++) {
			values[i - lo] = series.get(ts[i]);
		}
		return values;
	}

	private static int lowerBound(int[] ts, int value) {
		int index = Arrays.binarySearch(ts, value);
		return index >= 0 ? index : -index - 1;
	}

	private static Set<Integer> hampel(Map<Integer, Integer> series, int[] ts, int windowS, double nSigma,
			double minSigma) {
		int half = windowS / 2;
		Set<Integer> flagged = new HashSet<>();
		for (int t : ts) {
			double[] window = windowValues(series, ts, t, half);
			double m = median(window);
			double[] deviations = Arrays.stream(window).map(v -> Math.abs(v - m)).toArray();
			double sigma = Math.max(MAD_SCALE * median(deviations), minSigma);
			if (Math.abs(series.get(t) - m) > nSigma * sigma) {
				flagged.add(t);
			}
		}
		return flagged;
	}

	/** Seconds where the trailing 10 s mean power rose by &gt;30% (and &gt;30 W) over the 10 s
	 * before. */
	private static List<Integer> powerStepSeconds(Map<Integer, Integer> power) {
		List<Integer> steps = new ArrayList<>();
		if (power == null || power.isEmpty()) {
			return steps;
		}
		int w = POWER_STEP_WINDOW_S;
		int first = Collections.min(power.keySet());
		int last = Collections.max(power.keySet());
		for (int t = first + 2 * w - 1; t <= last; t++) {
			double recent = 0;
			double before = 0;
			for (int x = t - w + 1; x <= t; x++) {
				recent += power.getOrDefault(x, 0);
			}
			for (int x = t - 2 * w + 1; x <= t - w; x++) {
				before += power.getOrDefault(x, 0);
			}
			recent /= w;
			before /= w;
			if (recent > POWER_STEP_RATIO * before && recent - before > POWER_STEP_MIN_W) {
				steps.add(t);
			}
		}
		return steps;
	}

	private static boolean inEffortGrace(int t, List<Integer> stepSeconds) {
		int index = Collections.binarySearch(stepSeconds, t - EFFORT_GRACE_S);
		int i = index >= 0 ? index : -index - 1;
		return i < stepSeconds.size() && stepSeconds.get(i) <= t;
	}

	/** Jump away -&gt; hold -&gt; jump back within MAX_SPIKE_RUN_S. A stream that starts high and
	 * drops within MAX_SPIKE_RUN_S (with no jump before it) started inside a spike. */
	private static Set<Integer> rateSpikes(Map<Integer, Integer> series, int[] ts, double maxRate,
			Map<Integer, Integer> power) {
		List<Integer> stepSeconds = powerStepSeconds(power);
		Set<Integer> flagged = new HashSet<>();
		Integer openT = null;
		int openSign = 0;
		boolean seenJump = false;
		int firstT = ts[0];
		for (int i = 1; i < ts.length; i++) {
			int prev = ts[i - 1];
			int t = ts[i];
			if (openT != null && t - openT > MAX_SPIKE_RUN_S) {
				openT = null; // never came back: a level shift, not a spike
				openSign = 0;
			}
			if (t - prev != 1) {
				continue;
			}
			int delta = series.get(t) - series.get(prev);
			if (Math.abs(delta) <= maxRate) {
				continue;
			}
			int sign = delta > 0 ? 1 : -1;
			if (openT != null) {
				if (sign == -openSign) { // jumped back: [openT, t) was the spike
					addPresent(flagged, series, openT, t);
					openT = null;
					openSign = 0;
				}
			}
			else if (!seenJump && sign < 0 && t - firstT <= MAX_SPIKE_RUN_S) {
				// The stream's first jump is a drop soon after the start: it began inside a spike.
				addPresent(flagged, series, firstT, t);
			}
			else if (!(sign > 0 && inEffortGrace(t, stepSeconds))) {
				openT = t;
				openSign = sign;
			}
			seenJump = true;
		}
		if (openT != null && ts[ts.length - 1] - openT < MAX_SPIKE_RUN_S) {
			for (int t : ts) { // the stream ends inside a spike
				if (t >= openT) {
					flagged.add(t);
				}
			}
		}
		return flagged;
	}

	/** Adds the seconds in [from, toExclusive) that have a sample. */
	private static void addPresent(Set<Integer> flagged, Map<Integer, Integer> series, int from, int toExclusive) {
		for (int x = from; x < toExclusive; x++) {
			if (series.containsKey(x)) {
				flagged.add(x);
			}
		}
	}

	/** A consecutive run of elevated seconds (above 3x the 60 s rolling median, and 1.75 x
	 * thresholdPower when known) is a spike when it contains a Hampel candidate and lasts at most
	 * 5 s - measured on the whole elevated run, because Hampel alone only flags the edges of a
	 * longer real sprint. */
	private static Set<Integer> powerSpikes(Map<Integer, Integer> power, int[] ts, Set<Integer> candidates,
			Double thresholdPower) {
		int half = POWER_MEDIAN_WINDOW_S / 2;
		List<Integer> elevated = new ArrayList<>();
		for (int t : ts) {
			if (power.get(t) <= POWER_MEDIAN_FACTOR * median(windowValues(power, ts, t, half))) {
				continue;
			}
			if (thresholdPower != null && power.get(t) <= POWER_FTP_FACTOR * thresholdPower) {
				continue;
			}
			elevated.add(t);
		}
		Set<Integer> flagged = new HashSet<>();
		for (FlagRuns.Run run : FlagRuns.runsFromSeconds(elevated)) {
			if (run.length() > MAX_RUN_S.get("power")) {
				continue;
			}
			boolean hasCandidate = false;
			for (int t = run.startT(); t <= run.endT(); t++) {
				hasCandidate |= candidates.contains(t);
			}
			if (hasCandidate) {
				for (int t = run.startT(); t <= run.endT(); t++) {
					flagged.add(t);
				}
			}
		}
		return flagged;
	}

	/** field="heartrate": Hampel plus the rate rule; power (optional) only feeds the
	 * start-of-effort grace. field="power": Hampel plus the level gate; thresholdPower (FTP or
	 * critical run power, optional) tightens the gate. */
	public static List<SpikeRun> detectSpikes(Map<Integer, Integer> series, String field, Map<Integer, Integer> power,
			Double thresholdPower, int windowS, double nSigma, double maxRateBpmPerS) {
		if (!SUPPORTED_FIELDS.contains(field)) {
			throw new IllegalArgumentException("spike detection supports " + SUPPORTED_FIELDS + ", not " + field);
		}
		int[] ts = series.keySet().stream().mapToInt(Integer::intValue).sorted().toArray();
		if (ts.length < 2) {
			return List.of();
		}
		Set<Integer> flagged = hampel(series, ts, windowS, nSigma, MIN_SIGMA.get(field));
		if (field.equals("heartrate")) {
			flagged.addAll(rateSpikes(series, ts, maxRateBpmPerS, power));
		}
		else {
			flagged = powerSpikes(series, ts, flagged, thresholdPower);
		}
		int maxRun = MAX_RUN_S.get(field);
		return FlagRuns.runsFromSeconds(flagged, MERGE_GAP_S + 1).stream()
				.filter(run -> run.length() <= maxRun)
				.map(run -> new SpikeRun(run.startT(), run.endT()))
				.toList();
	}

	public static List<SpikeRun> detectSpikes(Map<Integer, Integer> series, String field, Map<Integer, Integer> power,
			Double thresholdPower) {
		return detectSpikes(series, field, power, thresholdPower, DEFAULT_WINDOW_S, DEFAULT_N_SIGMA,
				DEFAULT_MAX_RATE_BPM_PER_S);
	}
}
