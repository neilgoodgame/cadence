package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.assertj.core.api.Assertions.within;

import com.cadence.api.activities.ActivityStreamFlagService.Absorbed;
import com.cadence.api.activities.ActivityStreamFlagService.FlagParams;
import com.cadence.api.activities.ActivityStreamFlagService.FlagSegment;
import com.cadence.api.activities.calc.HrPowerModel;
import com.cadence.api.common.error.ValidationException;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.junit.jupiter.api.Test;

/**
 * Issue #636 (part 1): the gap-bridging and spike-absorption rules, as pure functions (no Spring
 * context). Found on a real wrist lock (Chicago 2025, act_inll0uvbuvljov): dropped HR samples cut
 * an 8-min lock into sub-minimum pieces, and its release step read as a separate spike. Mirrors
 * backend's activities/tests/test_stream_flag_gaps.py.
 */
class StreamFlagGapsTest {

	// b = c = 0: the prediction is the flat intercept, whatever the power.
	private static final HrPowerModel.Model FLAT_MODEL = new HrPowerModel.Model(130.0, 0.0, 0.0, 45, 0.0, 1.0, 1000,
			"activity");

	private static Map<Integer, Integer> hrWithBlock(int blockStart, int blockEnd, int missingStart, int missingEnd) {
		Map<Integer, Integer> hr = new HashMap<>();
		for (int t = 0; t < 420; t++) {
			if (t >= missingStart && t < missingEnd) {
				continue;
			}
			hr.put(t, t >= blockStart && t < blockEnd ? 170 : 130);
		}
		return hr;
	}

	private static Map<Integer, Integer> power() {
		Map<Integer, Integer> power = new HashMap<>();
		for (int t = 0; t < 420; t++) {
			power.put(t, 200);
		}
		return power;
	}

	private static List<List<Integer>> runs(Map<Integer, Integer> hr, int maxGapS) {
		return HrPowerModel.detectModelResiduals(hr, power(), FLAT_MODEL, HrPowerModel.DEFAULT_RESIDUAL_BPM,
				HrPowerModel.DEFAULT_MIN_DURATION_S, maxGapS).stream().map(r -> List.of(r.startT(), r.endT())).toList();
	}

	@Test
	void modelRunExtendsAcrossAnHrDropoutToTheEndOfTheArtefact() {
		// 220-319 off-model, HR missing 300-308: the 11 s tail is below the minimum on its own.
		assertThat(runs(hrWithBlock(220, 320, 300, 309), HrPowerModel.DEFAULT_MAX_GAP_S))
				.containsExactly(List.of(220, 319));
	}

	@Test
	void modelMaxGapZeroKeepsRunsApart() {
		assertThat(runs(hrWithBlock(220, 320, 300, 309), 0)).containsExactly(List.of(220, 299));
	}

	@Test
	void shortOffModelBurstsBridgedIntoALongEnoughRun() {
		Map<Integer, Integer> hr = hrWithBlock(220, 240, 0, 0);
		for (int t = 245; t < 265; t++) {
			hr.put(t, 170);
		}

		assertThat(runs(hr, HrPowerModel.DEFAULT_MAX_GAP_S)).containsExactly(List.of(220, 264));
		assertThat(runs(hr, 4)).isEmpty();
	}

	@Test
	void modelIgnoresTheHrOnsetWindow() {
		Map<Integer, Integer> hr = new HashMap<>();
		for (int t = 0; t < 420; t++) {
			hr.put(t, t < 100 ? 90 : 130);
		}

		assertThat(runs(hr, HrPowerModel.DEFAULT_MAX_GAP_S)).isEmpty();
	}

	@Test
	void hrOnsetWindowIsCountedFromActivityStartNotTheFirstHrSample() {
		Map<Integer, Integer> hr = new HashMap<>();
		for (int t = 200; t < 420; t++) {
			hr.put(t, t < 260 ? 170 : 130); // HR picked up late
		}

		assertThat(runs(hr, HrPowerModel.DEFAULT_MAX_GAP_S)).containsExactly(List.of(200, 259));
	}

	@Test
	void unconfirmedSpikeWideningAConfirmedSegmentUnconfirmsIt() {
		FlagSegment confirmed = new FlagSegment(10, 50, true, List.of("cadence_lock"), 2);

		Absorbed widened = ActivityStreamFlagService.absorbAdjacentSpikes(List.of(confirmed), List.of(spike(52, 53)), 10);
		Absorbed inside = ActivityStreamFlagService.absorbAdjacentSpikes(List.of(confirmed), List.of(spike(20, 21)), 10);

		assertThat(widened.longSegments().get(0).referenceConfirmed()).isFalse();
		assertThat(inside.longSegments()).containsExactly(confirmed);
	}

	@Test
	void pooledInterceptIgnoresALongBadStretch() {
		Map<Integer, Integer> power = new HashMap<>();
		for (int t = 0; t < 900; t++) {
			power.put(t, 150 + (t / 60) % 5 * 30);
		}
		Map<Integer, Double> smoothed = HrPowerModel.smoothPower(power, 45);
		Map<Integer, Integer> recentHr = new HashMap<>();
		Map<Integer, Integer> targetHr = new HashMap<>();
		for (int t = 0; t < 900; t++) {
			int hr = (int) Math.round(100 + 0.2 * smoothed.get(t));
			recentHr.put(t, hr);
			targetHr.put(t, t >= 540 ? hr - 50 : hr); // 40% of the target reads 50 bpm low
		}

		HrPowerModel.Model model = HrPowerModel.fitPooled(List.of(new HrPowerModel.Series(recentHr, power)), targetHr,
				power, Set.of(), 45);

		assertThat(model.a()).isCloseTo(100, within(2.0));
	}

	@Test
	void nanThresholdIsRejected() {
		assertThatThrownBy(() -> FlagParams.of(Double.NaN, null, null, null, null, null, null, null, null, null, null))
				.isInstanceOf(ValidationException.class);
	}

	private static FlagSegment lock(int start, int end) {
		return new FlagSegment(start, end, false, List.of("cadence_lock"), 2);
	}

	private static FlagSegment spike(int start, int end) {
		return new FlagSegment(start, end, false, List.of("spike"), null);
	}

	@Test
	void spikeNextToALockWidensTheLock() {
		Absorbed absorbed = ActivityStreamFlagService.absorbAdjacentSpikes(List.of(lock(37, 487)),
				List.of(spike(499, 502)), 12);

		assertThat(absorbed.longSegments()).containsExactly(lock(37, 502));
		assertThat(absorbed.spikes()).isEmpty();
	}

	@Test
	void spikeInsideALockIsAbsorbedWithoutAddingAKind() {
		Absorbed absorbed = ActivityStreamFlagService.absorbAdjacentSpikes(List.of(lock(100, 400)),
				List.of(spike(200, 200)), 10);

		assertThat(absorbed.longSegments()).containsExactly(lock(100, 400));
		assertThat(absorbed.spikes()).isEmpty();
	}

	@Test
	void spikeBeyondTheAdjacencyWindowStaysSeparate() {
		Absorbed absorbed = ActivityStreamFlagService.absorbAdjacentSpikes(List.of(lock(37, 487)), List.of(spike(0, 1)),
				10);

		assertThat(absorbed.longSegments()).containsExactly(lock(37, 487));
		assertThat(absorbed.spikes()).containsExactly(spike(0, 1));
	}

	@Test
	void adjacencyZeroAbsorbsOnlyTouchingOrOverlappingSpikes() {
		Absorbed absorbed = ActivityStreamFlagService.absorbAdjacentSpikes(List.of(lock(10, 20)),
				List.of(spike(21, 22), spike(24, 25)), 0);

		assertThat(absorbed.longSegments()).containsExactly(lock(10, 22));
		assertThat(absorbed.spikes()).containsExactly(spike(24, 25));
	}

	@Test
	void spikeJoinsTheNearerOfTwoSegments() {
		FlagSegment hrModel = new FlagSegment(60, 80, false, List.of("hr_model"), null);
		Absorbed absorbed = ActivityStreamFlagService.absorbAdjacentSpikes(List.of(lock(10, 50), hrModel),
				List.of(spike(55, 56)), 10);

		assertThat(absorbed.longSegments())
				.containsExactly(lock(10, 50), new FlagSegment(55, 80, false, List.of("hr_model"), null));
	}

	@Test
	void newParamsDefaultAndValidate() {
		FlagParams params = FlagParams.defaults();
		assertThat(params.toleranceBpm()).isEqualTo(5.0);
		assertThat(List.of(params.lockMaxGapS(), params.modelMaxGapS(), params.spikeAdjacentS()))
				.containsExactly(10, 10, 10);
		assertThat(FlagParams.of(null, null, null, null, null, null, null, null, 0, null, 30).spikeAdjacentS())
				.isEqualTo(30);
	}
}
