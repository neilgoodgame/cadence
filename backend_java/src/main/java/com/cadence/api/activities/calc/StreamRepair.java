package com.cadence.api.activities.calc;

import com.cadence.api.common.error.ValidationException;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;

/**
 * Issue #636 (part 2): proposes replacement values for flagged stretches of a heart rate or power
 * stream - mirrors backend's activities/stream_repair_proposal.propose, keep the two in sync.
 *
 * <p>Fill methods: {@code interpolate} draws a straight line between the trusted values just
 * outside each end of the stretch; {@code model} uses the HR-from-power prediction ({@link
 * HrPowerModel}) shifted so it meets those values without a step; {@code auto} interpolates
 * stretches shorter than {@code interpolateMaxS} and uses the model for longer ones, falling back
 * to interpolation when there is no usable model. Pure: {t: value} series in, proposals out.
 */
public final class StreamRepair {

	// Trusted seconds each anchor is the median of; a stretch at the very start or end of the
	// stream has only one side, so that side uses more seconds.
	private static final int ANCHOR_SECONDS = 5;
	private static final int ONE_SIDED_ANCHOR_SECONDS = 10;

	private StreamRepair() {
	}

	public record Segment(int startT, int endT) {
	}

	public record Anchors(Double left, Double right) {
	}

	public record Stats(Double meanDelta, Integer maxAbsDelta) {
	}

	/** {@code fallback} is why {@code methodUsed} isn't what was asked for: "no_power" or
	 * "no_model". {@code original} has nulls where the stream had no reading. */
	public record SegmentProposal(int startT, int endT, String methodUsed, String fallback, Anchors anchors,
			List<Integer> t, List<Integer> original, List<Integer> proposed, Stats stats) {
	}

	private static double median(List<Integer> values) {
		List<Integer> sorted = values.stream().sorted().toList();
		int n = sorted.size();
		return n % 2 == 1 ? sorted.get(n / 2) : (sorted.get(n / 2 - 1) + sorted.get(n / 2)) / 2.0;
	}

	private static Anchors anchors(Map<Integer, Integer> series, Set<Integer> flagged, int start, int end) {
		TreeSet<Integer> trusted = new TreeSet<>();
		for (Integer t : series.keySet()) {
			if (!flagged.contains(t)) {
				trusted.add(t);
			}
		}
		List<Integer> left = new ArrayList<>(trusted.headSet(start, false));
		List<Integer> right = new ArrayList<>(trusted.tailSet(end, false));
		int leftN = right.isEmpty() ? ONE_SIDED_ANCHOR_SECONDS : ANCHOR_SECONDS;
		int rightN = left.isEmpty() ? ONE_SIDED_ANCHOR_SECONDS : ANCHOR_SECONDS;
		Double leftValue = left.isEmpty() ? null
				: median(left.subList(Math.max(0, left.size() - leftN), left.size()).stream().map(series::get).toList());
		Double rightValue = right.isEmpty() ? null
				: median(right.subList(0, Math.min(rightN, right.size())).stream().map(series::get).toList());
		return new Anchors(leftValue, rightValue);
	}

	private static double[] interpolate(int start, int end, Double left, Double right) {
		int n = end - start + 1;
		double[] out = new double[n];
		for (int i = 0; i < n; i++) {
			// The anchors sit one second outside the stretch, so n seconds are n + 1 steps wide.
			out[i] = left == null ? right : right == null ? left : left + (right - left) * (i + 1) / (n + 1);
		}
		return out;
	}

	/** The model's prediction shifted by the gap between each anchor and the prediction beside it
	 * (blended across the stretch); null when power doesn't cover the stretch. */
	private static double[] modelFill(int start, int end, Double left, Double right, HrPowerModel.Model model,
			Map<Integer, Double> smoothed) {
		int from = left != null ? start - 1 : start;
		int toExclusive = right != null ? end + 2 : end + 1;
		for (int t = from; t < toExclusive; t++) {
			if (!smoothed.containsKey(t)) {
				return null;
			}
		}
		Double shiftLeft = left == null ? null : left - model.predict(smoothed.get(start - 1), start - 1);
		Double shiftRight = right == null ? null : right - model.predict(smoothed.get(end + 1), end + 1);
		int n = end - start + 1;
		double[] out = new double[n];
		for (int i = 0; i < n; i++) {
			int t = start + i;
			double shift;
			if (shiftLeft == null || shiftRight == null) {
				shift = shiftLeft == null ? shiftRight : shiftLeft;
			}
			else {
				shift = shiftLeft + (shiftRight - shiftLeft) * (i + 1) / (n + 1);
			}
			out[i] = model.predict(smoothed.get(t), t) + shift;
		}
		return out;
	}

	/** {@code segments} must be sorted and non-overlapping. {@code power} and {@code model} are
	 * only used for heartrate (pass null otherwise). Values are rounded (half to even, like
	 * Python's round) and clamped to [low, high]; a null {@code high} means no upper bound. */
	public static List<SegmentProposal> propose(Map<Integer, Integer> series, Map<Integer, Integer> power,
			List<Segment> segments, HrPowerModel.Model model, String method, int interpolateMaxS, int low,
			Integer high) {
		Set<Integer> flagged = new HashSet<>();
		for (Segment s : segments) {
			for (int t = s.startT(); t <= s.endT(); t++) {
				flagged.add(t);
			}
		}
		boolean hasPower = power != null && !power.isEmpty();
		Map<Integer, Double> smoothed = hasPower && model != null ? HrPowerModel.smoothPower(power, model.tauS())
				: Map.of();
		List<SegmentProposal> proposals = new ArrayList<>();
		for (Segment s : segments) {
			int start = s.startT();
			int end = s.endT();
			Anchors anchors = anchors(series, flagged, start, end);
			if (anchors.left() == null && anchors.right() == null) {
				throw new ValidationException(
						"No trusted values around [" + start + ", " + end + "] to fill from.", "segments");
			}

			String asked = method.equals("auto") ? (end - start + 1 < interpolateMaxS ? "interpolate" : "model")
					: method;
			String fallback = null;
			double[] values = null;
			if (asked.equals("model")) {
				values = model == null ? null : modelFill(start, end, anchors.left(), anchors.right(), model, smoothed);
				if (values == null) {
					if (method.equals("model")) {
						throw new ValidationException(
								"method=model needs a power stream and a trustworthy fit covering the segment.", "method");
					}
					fallback = !hasPower ? "no_power" : "no_model";
				}
			}
			String used = values != null ? "model" : "interpolate";
			if (values == null) {
				values = interpolate(start, end, anchors.left(), anchors.right());
			}

			List<Integer> ts = new ArrayList<>();
			List<Integer> original = new ArrayList<>();
			List<Integer> proposed = new ArrayList<>();
			long deltaSum = 0;
			int deltaCount = 0;
			int maxAbs = 0;
			for (int i = 0; i < values.length; i++) {
				int t = start + i;
				int rounded = (int) Math.rint(values[i]);
				int value = Math.max(low, high == null ? rounded : Math.min(high, rounded));
				Integer was = series.get(t);
				ts.add(t);
				original.add(was);
				proposed.add(value);
				if (was != null) {
					deltaSum += value - was;
					deltaCount++;
					maxAbs = Math.max(maxAbs, Math.abs(value - was));
				}
			}
			Stats stats = deltaCount == 0 ? new Stats(null, null)
					: new Stats(Math.rint((double) deltaSum / deltaCount * 10) / 10.0, maxAbs);
			proposals.add(new SegmentProposal(start, end, used, fallback, anchors, ts, original, proposed, stats));
		}
		return proposals;
	}
}
