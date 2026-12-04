package com.cadence.api.activities.calc;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;

/**
 * Issue #636 (part 1): power-to-HR model residual check - the general HR plausibility test. HR is
 * modelled as a lagged linear response to power:
 *
 * <pre>HR(t) = a + b * P~(t) + c * t_minutes</pre>
 *
 * <p>where P~ is power exponentially smoothed with time constant tauS (HR kinetics), and c is a
 * small cardiac-drift term. The model is fitted on trusted seconds, and any stretch where measured
 * HR stays more than residualBpm from the prediction for minDurationS or longer is flagged. One
 * check catches locks, dropouts and stuck values without a special rule for each.
 *
 * <p>Pure computation. Choosing which activities to fit on (this one, or the athlete's recent
 * ones) is {@code ActivityStreamFlagService}'s job. Mirrors backend's
 * activities/hr_model_detection.py - keep the two in sync.
 */
public final class HrPowerModel {

	public static final int DEFAULT_TAU_S = 45;
	public static final double DEFAULT_RESIDUAL_BPM = 15.0;
	public static final int DEFAULT_MIN_DURATION_S = 30;
	// HR lags power at the start of an activity by more than P~ alone models, so the opening
	// seconds are left out of both the fit and detection.
	public static final int ONSET_EXCLUDE_S = 120;
	// A fit is trusted for detection when it has this many trusted seconds and predicts them to
	// within MAX_RMSE_FRACTION x residualBpm. RMSE, not R2: a steady run has little HR variance to
	// explain, so its R2 is low even when the model predicts every second within a few bpm.
	public static final int MIN_TRUSTED_SAMPLES = 600;
	public static final double MAX_RMSE_FRACTION = 0.5;
	// After a first fit, seconds with |residual| > this x residualBpm are dropped and the model
	// refitted once.
	private static final double OUTLIER_FACTOR = 2.0;
	// Flagged stretches separated by at most this many seconds (unflagged, or missing HR) are bridged
	// before the minDurationS test, so a short tail after an HR dropout still extends the run to the
	// end of the artefact instead of being dropped as too short on its own.
	public static final int DEFAULT_MAX_GAP_S = 10;
	private static final int MIN_TARGET_INTERCEPT_SAMPLES = 30;

	private HrPowerModel() {
	}

	/** {@code fitSource} is "activity" or "recent". */
	public record Model(double a, double b, double c, int tauS, double r2, double rmseBpm, int nSamples,
			String fitSource) {

		public double predict(double smoothedPower, int t) {
			return a + b * smoothedPower + c * t / 60.0;
		}
	}

	/** {@code meanResidualBpm} is measured minus predicted, averaged over the run (signed). */
	public record ResidualRun(int startT, int endT, double meanResidualBpm) {
	}

	/** One activity's HR and power series, for {@link #fitPooled}. */
	public record Series(Map<Integer, Integer> hr, Map<Integer, Integer> power) {
	}

	private record Sample(int t, double hr, double power) {
	}

	/** Exponential smoothing on a per-second grid from second 0 (start at rest, P~=0) to the last
	 * power sample. Missing seconds count as 0 W. */
	public static Map<Integer, Double> smoothPower(Map<Integer, Integer> power, int tauS) {
		Map<Integer, Double> smoothed = new HashMap<>();
		if (power.isEmpty()) {
			return smoothed;
		}
		double alpha = 1.0 - Math.exp(-1.0 / tauS);
		int last = power.keySet().stream().mapToInt(Integer::intValue).max().orElse(0);
		double value = 0.0;
		for (int t = 0; t <= last; t++) {
			value += alpha * (power.getOrDefault(t, 0) - value);
			smoothed.put(t, value);
		}
		return smoothed;
	}

	/** Gaussian elimination with partial pivoting; null when the system is singular. */
	private static double[] solve(double[][] matrix, double[] rhs) {
		int n = rhs.length;
		double[][] m = new double[n][n + 1];
		for (int i = 0; i < n; i++) {
			System.arraycopy(matrix[i], 0, m[i], 0, n);
			m[i][n] = rhs[i];
		}
		for (int col = 0; col < n; col++) {
			int pivot = col;
			for (int r = col + 1; r < n; r++) {
				if (Math.abs(m[r][col]) > Math.abs(m[pivot][col])) {
					pivot = r;
				}
			}
			if (Math.abs(m[pivot][col]) < 1e-9) {
				return null;
			}
			double[] swap = m[col];
			m[col] = m[pivot];
			m[pivot] = swap;
			for (int r = col + 1; r < n; r++) {
				double factor = m[r][col] / m[col][col];
				for (int k = col; k <= n; k++) {
					m[r][k] -= factor * m[col][k];
				}
			}
		}
		double[] solution = new double[n];
		for (int r = n - 1; r >= 0; r--) {
			double sum = 0;
			for (int k = r + 1; k < n; k++) {
				sum += m[r][k] * solution[k];
			}
			solution[r] = (m[r][n] - sum) / m[r][r];
		}
		return solution;
	}

	private static double[] leastSquares(List<double[]> rows, List<Double> ys) {
		int width = rows.get(0).length;
		double[][] xtx = new double[width][width];
		double[] xty = new double[width];
		for (int k = 0; k < rows.size(); k++) {
			double[] row = rows.get(k);
			for (int i = 0; i < width; i++) {
				for (int j = 0; j < width; j++) {
					xtx[i][j] += row[i] * row[j];
				}
				xty[i] += row[i] * ys.get(k);
			}
		}
		return solve(xtx, xty);
	}

	private static double median(double[] sorted) {
		int n = sorted.length;
		return n % 2 == 1 ? sorted[n / 2] : (sorted[n / 2 - 1] + sorted[n / 2]) / 2.0;
	}

	private static double rmse(List<Double> ys, List<Double> predicted) {
		double sum = 0;
		for (int i = 0; i < ys.size(); i++) {
			sum += Math.pow(ys.get(i) - predicted.get(i), 2);
		}
		return Math.sqrt(sum / ys.size());
	}

	private static double r2(List<Double> ys, List<Double> predicted) {
		double mean = ys.stream().mapToDouble(Double::doubleValue).average().orElse(0);
		double ssTot = 0;
		double ssRes = 0;
		for (int i = 0; i < ys.size(); i++) {
			ssTot += Math.pow(ys.get(i) - mean, 2);
			ssRes += Math.pow(ys.get(i) - predicted.get(i), 2);
		}
		return ssTot == 0 ? 0.0 : 1.0 - ssRes / ssTot;
	}

	private static List<Sample> trustedSamples(Map<Integer, Integer> hr, Map<Integer, Double> smoothed,
			Set<Integer> exclude) {
		List<Sample> samples = new ArrayList<>();
		if (hr.isEmpty()) {
			return samples;
		}
		TreeSet<Integer> ts = new TreeSet<>(hr.keySet());
		int onsetEnd = ts.first() + ONSET_EXCLUDE_S;
		for (int t : ts) {
			if (t >= onsetEnd && !exclude.contains(t) && smoothed.containsKey(t)) {
				samples.add(new Sample(t, hr.get(t), smoothed.get(t)));
			}
		}
		return samples;
	}

	private static double[] fit(List<Sample> samples) {
		if (samples.size() < 3) {
			return null;
		}
		List<double[]> rows = new ArrayList<>();
		List<Double> ys = new ArrayList<>();
		for (Sample s : samples) {
			rows.add(new double[] { 1.0, s.power(), s.t() / 60.0 });
			ys.add(s.hr());
		}
		return leastSquares(rows, ys);
	}

	private static double predict(double a, double b, double c, Sample s) {
		return a + b * s.power() + c * s.t() / 60.0;
	}

	/** Fits the model on one activity's trusted seconds ({@code exclude} = seconds other
	 * detectors already flagged), then refits once without the worst outliers. */
	public static Model fitActivity(Map<Integer, Integer> hr, Map<Integer, Integer> power, Set<Integer> exclude,
			int tauS, double residualBpm) {
		List<Sample> samples = trustedSamples(hr, smoothPower(power, tauS), exclude);
		double[] coefficients = fit(samples);
		if (coefficients == null) {
			return null;
		}
		double[] first = coefficients;
		List<Sample> kept = samples.stream()
				.filter(s -> Math.abs(s.hr() - predict(first[0], first[1], first[2], s)) <= OUTLIER_FACTOR * residualBpm)
				.toList();
		double[] refit = fit(kept);
		if (refit != null) {
			samples = kept;
			coefficients = refit;
		}
		double a = coefficients[0];
		double b = coefficients[1];
		double c = coefficients[2];
		List<Double> ys = samples.stream().map(Sample::hr).toList();
		List<Double> predicted = samples.stream().map(s -> predict(a, b, c, s)).toList();
		return new Model(a, b, c, tauS, r2(ys, predicted), rmse(ys, predicted), samples.size(), "activity");
	}

	/** Fits shared b and c across several activities, each with its own intercept (the
	 * fixed-effects "within" estimator), for when the target activity alone is too short or too
	 * noisy. The returned intercept is the target's own when it has enough trusted seconds, else
	 * the mean across activities. */
	public static Model fitPooled(List<Series> activities, Map<Integer, Integer> targetHr,
			Map<Integer, Integer> targetPower, Set<Integer> targetExclude, int tauS) {
		List<List<Sample>> groups = new ArrayList<>();
		for (Series series : activities) {
			List<Sample> samples = trustedSamples(series.hr(), smoothPower(series.power(), tauS), Set.of());
			if (samples.size() >= 3) {
				groups.add(samples);
			}
		}
		if (groups.isEmpty()) {
			return null;
		}

		List<double[]> rows = new ArrayList<>();
		List<Double> ys = new ArrayList<>();
		for (List<Sample> samples : groups) {
			double meanH = samples.stream().mapToDouble(Sample::hr).average().orElse(0);
			double meanP = samples.stream().mapToDouble(Sample::power).average().orElse(0);
			double meanT = samples.stream().mapToDouble(s -> s.t() / 60.0).average().orElse(0);
			for (Sample s : samples) {
				rows.add(new double[] { s.power() - meanP, s.t() / 60.0 - meanT });
				ys.add(s.hr() - meanH);
			}
		}
		double[] solution = leastSquares(rows, ys);
		if (solution == null) {
			return null;
		}
		double b = solution[0];
		double c = solution[1];

		List<Double> intercepts = new ArrayList<>();
		for (List<Sample> samples : groups) {
			intercepts.add(samples.stream().mapToDouble(s -> s.hr() - b * s.power() - c * s.t() / 60.0).average().orElse(0));
		}
		List<Sample> targetSamples = trustedSamples(targetHr, smoothPower(targetPower, tauS), targetExclude);
		double a = targetSamples.size() >= MIN_TARGET_INTERCEPT_SAMPLES
				// Median, not mean: a long bad stretch no other detector caught must not drag the baseline.
				? median(targetSamples.stream().mapToDouble(s -> s.hr() - b * s.power() - c * s.t() / 60.0).sorted().toArray())
				: intercepts.stream().mapToDouble(Double::doubleValue).average().orElse(0);

		List<Double> allYs = new ArrayList<>();
		List<Double> allPredicted = new ArrayList<>();
		for (int g = 0; g < groups.size(); g++) {
			for (Sample s : groups.get(g)) {
				allYs.add(s.hr());
				allPredicted.add(predict(intercepts.get(g), b, c, s));
			}
		}
		return new Model(a, b, c, tauS, r2(allYs, allPredicted), rmse(allYs, allPredicted), allYs.size(), "recent");
	}

	/** Flags stretches where |HR - predicted| exceeds residualBpm: flagged seconds separated by up
	 * to maxGapS are bridged first, then runs shorter than minDurationS are dropped. */
	public static List<ResidualRun> detectModelResiduals(Map<Integer, Integer> hr, Map<Integer, Integer> power,
			Model model, double residualBpm, int minDurationS, int maxGapS) {
		Map<Integer, Double> smoothed = smoothPower(power, model.tauS());
		Map<Integer, Double> residuals = new HashMap<>();
		List<Integer> flagged = new ArrayList<>();
		int onsetEnd = hr.keySet().stream().mapToInt(Integer::intValue).min().orElse(0) + ONSET_EXCLUDE_S;
		for (Map.Entry<Integer, Integer> entry : hr.entrySet()) {
			Double p = smoothed.get(entry.getKey());
			if (p == null || entry.getKey() < onsetEnd) {
				continue;
			}
			double residual = entry.getValue() - model.predict(p, entry.getKey());
			residuals.put(entry.getKey(), residual);
			if (Math.abs(residual) > residualBpm) {
				flagged.add(entry.getKey());
			}
		}
		List<FlagRuns.Run> longRuns = FlagRuns.mergeCloseRuns(FlagRuns.runsFromSeconds(flagged), maxGapS).stream()
				.filter(run -> run.length() >= minDurationS)
				.toList();
		List<ResidualRun> runs = new ArrayList<>();
		for (FlagRuns.Run run : longRuns) {
			double sum = 0;
			int n = 0;
			for (int t = run.startT(); t <= run.endT(); t++) {
				Double residual = residuals.get(t);
				if (residual != null) {
					sum += residual;
					n++;
				}
			}
			runs.add(new ResidualRun(run.startT(), run.endT(), sum / n));
		}
		return runs;
	}

	public static boolean isTrustworthy(Model model, double residualBpm) {
		return model != null && model.nSamples() >= MIN_TRUSTED_SAMPLES
				&& model.rmseBpm() <= MAX_RMSE_FRACTION * residualBpm;
	}
}
