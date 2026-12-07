package com.cadence.api.activities.calc;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.cadence.api.common.error.ValidationException;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.function.IntFunction;
import org.junit.jupiter.api.Test;

/** Issue #636 (part 2): mirrors backend's test_stream_repair_proposal_unit.py - StreamRepair.propose
 * as a pure function. */
class StreamRepairTest {

	// HR = 60 + 0.4 x P~ with a 1 s smoothing constant, so P~ is power lagged by about a second.
	private static final HrPowerModel.Model MODEL = new HrPowerModel.Model(60.0, 0.4, 0.0, 1, 0.9, 2.0, 1000,
			"activity");

	private static Map<Integer, Integer> series(int from, int to, IntFunction<Integer> value) {
		Map<Integer, Integer> out = new HashMap<>();
		for (int t = from; t < to; t++) {
			Integer v = value.apply(t);
			if (v != null) {
				out.put(t, v);
			}
		}
		return out;
	}

	private static List<StreamRepair.SegmentProposal> run(Map<Integer, Integer> hr, Map<Integer, Integer> power,
			HrPowerModel.Model model, String method, int start, int end) {
		return StreamRepair.propose(hr, power, List.of(new StreamRepair.Segment(start, end)), model, method, 30, 40,
				210);
	}

	@Test
	void interpolationIsAStraightLineBetweenTheAnchors() {
		Map<Integer, Integer> hr = series(0, 300, t -> t < 100 ? Integer.valueOf(100) : t >= 200 ? Integer.valueOf(200) : null);

		StreamRepair.SegmentProposal segment = run(hr, null, null, "interpolate", 100, 199).get(0);

		assertThat(segment.anchors().left()).isEqualTo(100.0);
		assertThat(segment.anchors().right()).isEqualTo(200.0);
		assertThat(segment.proposed().get(0)).isEqualTo(101);
		assertThat(segment.proposed().get(99)).isEqualTo(199);
		assertThat(segment.original()).containsOnlyNulls();
	}

	@Test
	void aStretchAtTheStartIsHeldFlatAtTheMedianOfTheFirstTrustedSeconds() {
		Map<Integer, Integer> hr = series(5, 60, t -> 150 + t % 3);

		StreamRepair.SegmentProposal segment = run(hr, null, null, "interpolate", 0, 4).get(0);

		assertThat(segment.anchors().left()).isNull();
		assertThat(segment.proposed()).containsExactly(151, 151, 151, 151, 151);
	}

	@Test
	void noTrustedValuesOnEitherSideIsRejected() {
		assertThatThrownBy(() -> run(series(10, 20, t -> 150), null, null, "auto", 10, 19))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void anchorsSkipSecondsInsideOtherFlaggedStretches() {
		Map<Integer, Integer> hr = series(0, 120, t -> t >= 40 && t < 60 ? 999 : 100);

		List<StreamRepair.SegmentProposal> out = StreamRepair.propose(hr, null,
				List.of(new StreamRepair.Segment(40, 49), new StreamRepair.Segment(50, 59)), null, "interpolate", 30,
				40, 210);

		assertThat(out.get(1).anchors().left()).isEqualTo(100.0);
		assertThat(out.get(0).proposed()).containsOnly(100);
	}

	@Test
	void modelFillIsContinuousWithTheDataAtBothEnds() {
		Map<Integer, Integer> power = series(0, 400, t -> 100 + t);
		Map<Integer, Integer> hr = series(0, 400,
				t -> t >= 150 && t <= 249 ? null : Integer.valueOf((int) Math.rint(60 + 0.4 * (100 + t - 1) + 10)));

		StreamRepair.SegmentProposal segment = run(hr, power, MODEL, "model", 150, 249).get(0);

		assertThat(segment.methodUsed()).isEqualTo("model");
		assertThat(Math.abs(segment.proposed().get(0) - segment.anchors().left())).isLessThanOrEqualTo(1);
		assertThat(Math.abs(segment.proposed().get(99) - segment.anchors().right())).isLessThanOrEqualTo(1);
	}

	@Test
	void valuesAreClampedToThePlausibleBand() {
		Map<Integer, Integer> power = series(0, 300, t -> t >= 100 && t < 160 ? 300 : 100);
		Map<Integer, Integer> hr = series(0, 300, t -> t >= 100 && t < 160 ? null : Integer.valueOf(100));
		HrPowerModel.Model steep = new HrPowerModel.Model(0.0, 1.0, 0.0, 1, 0.9, 2.0, 1000, "activity");

		StreamRepair.SegmentProposal segment = StreamRepair
				.propose(hr, power, List.of(new StreamRepair.Segment(100, 159)), steep, "model", 30, 40, 190).get(0);

		assertThat(segment.proposed()).containsOnly(190);
	}

	@Test
	void autoWithoutPowerFallsBackButAnExplicitModelIsRejected() {
		Map<Integer, Integer> hr = series(0, 200, t -> t >= 80 && t < 120 ? null : Integer.valueOf(120));

		StreamRepair.SegmentProposal segment = run(hr, null, null, "auto", 80, 119).get(0);

		assertThat(segment.methodUsed()).isEqualTo("interpolate");
		assertThat(segment.fallback()).isEqualTo("no_power");
		assertThatThrownBy(() -> run(hr, null, null, "model", 80, 119)).isInstanceOf(ValidationException.class);
	}

	@Test
	void autoWithPowerButNoTrustworthyFitReportsNoModel() {
		Map<Integer, Integer> hr = series(0, 200, t -> t >= 80 && t < 120 ? null : Integer.valueOf(120));

		StreamRepair.SegmentProposal segment = run(hr, series(0, 200, t -> 200), null, "auto", 80, 119).get(0);

		assertThat(segment.fallback()).isEqualTo("no_model");
	}

	@Test
	void statsCompareProposedWithTheOriginalValuesThatExisted() {
		Map<Integer, Integer> hr = series(0, 40, t -> t == 10 ? 180 : t == 11 ? 190 : 100);

		StreamRepair.SegmentProposal segment = run(hr, null, null, "interpolate", 10, 11).get(0);

		assertThat(segment.original()).containsExactly(180, 190);
		assertThat(segment.proposed()).containsExactly(100, 100);
		assertThat(segment.stats().meanDelta()).isEqualTo(-85.0);
		assertThat(segment.stats().maxAbsDelta()).isEqualTo(90);
	}
}
