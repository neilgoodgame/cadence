package com.cadence.api.activities.calc;

import static org.assertj.core.api.Assertions.assertThat;

import com.cadence.api.activities.calc.CadenceLockDetector.LockRun;
import java.util.HashMap;
import java.util.Map;
import org.junit.jupiter.api.Test;

/**
 * Issue #636 (part 1): mirrors backend's activities/tests/test_cadence_lock_detection.py - pure
 * computation, no Spring context. The realistic scenarios live in the shared fixtures
 * ({@link StreamFlagFixturesTest}); these cover the edges.
 */
class CadenceLockDetectorTest {

	private static Map<Integer, Integer> constant(int start, int end, int value) {
		Map<Integer, Integer> series = new HashMap<>();
		for (int t = start; t < end; t++) {
			series.put(t, value);
		}
		return series;
	}

	@Test
	void hrExactlyAtTwiceCadenceForAMinuteIsALock() {
		assertThat(CadenceLockDetector.detectCadenceLock(constant(0, 60, 160), constant(0, 60, 80)))
				.containsExactly(new LockRun(0, 59, 2));
	}

	@Test
	void toleranceIsInclusive() {
		Map<Integer, Integer> hr = constant(0, 60, 163); // 3 bpm above 2 x 80

		assertThat(CadenceLockDetector.detectCadenceLock(hr, constant(0, 60, 80), 3, 60))
				.containsExactly(new LockRun(0, 59, 2));
		assertThat(CadenceLockDetector.detectCadenceLock(hr, constant(0, 60, 80), 2.5, 60)).isEmpty();
	}

	@Test
	void minDurationIsConfigurable() {
		Map<Integer, Integer> hr = constant(0, 30, 160);
		Map<Integer, Integer> cadence = constant(0, 30, 80);

		assertThat(CadenceLockDetector.detectCadenceLock(hr, cadence)).isEmpty();
		assertThat(CadenceLockDetector.detectCadenceLock(hr, cadence, 3, 30)).containsExactly(new LockRun(0, 29, 2));
	}

	@Test
	void aShortHrGapIsBridgedBeforeTheLengthTest() {
		// 40 s + 9 s missing + 40 s: neither piece is a minute alone, bridged they are one lock.
		Map<Integer, Integer> hr = constant(0, 40, 160);
		hr.putAll(constant(49, 89, 160));
		Map<Integer, Integer> cadence = constant(0, 89, 80);

		assertThat(CadenceLockDetector.detectCadenceLock(hr, cadence)).containsExactly(new LockRun(0, 88, 2));
		assertThat(CadenceLockDetector.detectCadenceLock(hr, cadence, 5, 60, 8)).isEmpty();
	}

	@Test
	void maxGapZeroIsTheStrictRollingRule() {
		Map<Integer, Integer> hr = constant(0, 40, 160);
		hr.putAll(constant(41, 90, 160));

		assertThat(CadenceLockDetector.detectCadenceLock(hr, constant(0, 90, 80), 5, 60, 0)).isEmpty();
	}

	@Test
	void runsCloseTogetherMergeIntoOneLock() {
		Map<Integer, Integer> hr = constant(0, 200, 160);
		for (int t = 100; t < 105; t++) {
			hr.put(t, 120); // 5 s off-lock: shorter than the merge gap
		}

		assertThat(CadenceLockDetector.detectCadenceLock(hr, constant(0, 200, 80)))
				.containsExactly(new LockRun(0, 199, 2));
	}

	@Test
	void theMultiplierExplainingMoreSecondsWins() {
		Map<Integer, Integer> hr = constant(0, 100, 80); // 100 s at x1
		hr.putAll(constant(100, 300, 160)); // 200 s at x2

		assertThat(CadenceLockDetector.detectCadenceLock(hr, constant(0, 300, 80)))
				.containsExactly(new LockRun(100, 299, 2));
	}

	@Test
	void noCadenceMeansNoLock() {
		assertThat(CadenceLockDetector.detectCadenceLock(constant(0, 120, 160), Map.of())).isEmpty();
	}
}
