package com.cadence.api.activities.calc;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;

/**
 * Issue #636 (part 1, replaces #540 phase 6's correlation detector): detects a wrist HR stream
 * locked onto step rate ("cadence lock" - the optical sensor loses the pulse and reports arm-swing
 * rhythm instead). Detection is by <em>level</em>, not correlation: the common real lock is a
 * steady one (flat HR sitting on flat cadence), which a correlation test can't see because neither
 * series varies. Mirrors backend's activities/cadence_lock_detection.py - keep the two in sync.
 *
 * <p>Reference-free and pure: it only reports what it found. Confirmation against a second HR
 * source is applied by {@code ActivityStreamFlagService}, uniformly across the reference-free
 * detectors.
 */
public final class CadenceLockDetector {

	// 5, not 3: on real wrist locks (Chicago 2025, act_inll0uvbuvljov) HR drifts 4-6 bpm off step
	// rate for seconds at a time while still plainly locked, and 3 bpm split one 8-min lock in three.
	public static final double DEFAULT_TOLERANCE_BPM = 5.0;
	public static final int DEFAULT_MIN_DURATION_S = 60;
	// Steps per minute = cadence x multiplier: x2 when cadence is stored per leg (Garmin's run
	// cadence), x1 when a device already reports steps/min. Ordered so a tie keeps x2.
	private static final int[] MULTIPLIERS = { 2, 1 };
	// Locked stretches separated by at most this many unlocked (or missing-HR) seconds are one lock
	// - a one-off spike, a dropped sample or a single noisy second shouldn't split a 15-min lock.
	public static final int DEFAULT_MAX_GAP_S = 10;

	private CadenceLockDetector() {
	}

	/** {@code endT} inclusive; {@code multiplier} is the step-rate multiplier HR was locked to. */
	public record LockRun(int startT, int endT, int multiplier) {
	}

	/** Stretches where |hr - cadence*multiplier| &lt;= toleranceBpm, with gaps of up to maxGapS
	 * out-of-tolerance or missing-HR seconds bridged, at least minDurationS long. Bridging comes
	 * before the length test, so a lock broken into sub-minute pieces by a few dropped samples is
	 * still one lock. With maxGapS=0 this is exactly the centred rolling form
	 * {@code (hr - steps).abs().rolling(minDurationS, center=True).max() <= toleranceBpm} expanded
	 * back to the seconds its passing windows cover. */
	private static List<FlagRuns.Run> lockedRuns(Map<Integer, Integer> hr, Map<Integer, Integer> cadence,
			int multiplier, double toleranceBpm, int minDurationS, int maxGapS) {
		List<Integer> within = new ArrayList<>();
		for (Map.Entry<Integer, Integer> entry : hr.entrySet()) {
			Integer cadenceValue = cadence.get(entry.getKey());
			if (cadenceValue != null && Math.abs(entry.getValue() - cadenceValue * multiplier) <= toleranceBpm) {
				within.add(entry.getKey());
			}
		}
		return FlagRuns.mergeCloseRuns(FlagRuns.runsFromSeconds(within), maxGapS).stream()
				.filter(run -> run.length() >= minDurationS)
				.toList();
	}

	/** Flags runs where HR sits within toleranceBpm of step rate for at least minDurationS. Gaps of
	 * up to maxGapS seconds are bridged (see lockedRuns). Tries each multiplier and keeps the one
	 * that explains more locked seconds. */
	public static List<LockRun> detectCadenceLock(Map<Integer, Integer> hr, Map<Integer, Integer> cadence,
			double toleranceBpm, int minDurationS, int maxGapS) {
		int bestMultiplier = MULTIPLIERS[0];
		List<FlagRuns.Run> bestRuns = List.of();
		int bestSeconds = 0;
		for (int multiplier : MULTIPLIERS) {
			List<FlagRuns.Run> runs = lockedRuns(hr, cadence, multiplier, toleranceBpm, minDurationS, maxGapS);
			int seconds = runs.stream().mapToInt(FlagRuns.Run::length).sum();
			if (seconds > bestSeconds) {
				bestMultiplier = multiplier;
				bestRuns = runs;
				bestSeconds = seconds;
			}
		}
		int multiplier = bestMultiplier;
		return bestRuns.stream()
				.map(run -> new LockRun(run.startT(), run.endT(), multiplier))
				.toList();
	}

	public static List<LockRun> detectCadenceLock(Map<Integer, Integer> hr, Map<Integer, Integer> cadence,
			double toleranceBpm, int minDurationS) {
		return detectCadenceLock(hr, cadence, toleranceBpm, minDurationS, DEFAULT_MAX_GAP_S);
	}

	public static List<LockRun> detectCadenceLock(Map<Integer, Integer> hr, Map<Integer, Integer> cadence) {
		return detectCadenceLock(hr, cadence, DEFAULT_TOLERANCE_BPM, DEFAULT_MIN_DURATION_S, DEFAULT_MAX_GAP_S);
	}
}
