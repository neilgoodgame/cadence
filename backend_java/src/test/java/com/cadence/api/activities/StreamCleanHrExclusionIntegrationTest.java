package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.cadence.api.activities.ActivityMergeApplyService.Segment;
import com.cadence.api.activities.ActivityStreamFlagService.Kind;
import com.cadence.api.activities.ActivityStreamCleanService.StreamCleanResult;
import com.cadence.api.activities.calc.DurationCurveCalculator;
import com.cadence.api.activities.dto.StreamCleanRequest;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.common.error.ConflictException;
import com.cadence.api.common.error.ValidationException;
import com.cadence.api.common.error.ForbiddenException;
import com.cadence.api.mcp.tools.activities.ActivityReadTools;
import com.cadence.api.mcp.tools.activities.ActivityWriteTools;
import com.cadence.api.security.AuthContext;
import com.cadence.api.security.AuthContextHolder;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.tokens.AccessTokenService;
import com.cadence.api.tokens.dto.CreateAccessTokenRequest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.function.BiConsumer;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;

/**
 * Issue #636 (part 3b): clean_stream's excludeFromHrMetrics keeps repaired seconds out of every
 * HR-based stat while leaving the filled values on the stream, power stats alone, and undo giving it
 * all back. Mirrors backend's activities/tests/test_stream_clean_hr_exclusion.py.
 */
@AutoConfigureMockMvc
class StreamCleanHrExclusionIntegrationTest extends IntegrationTest {

	private static final Instant START = Instant.parse("2026-06-01T18:00:00Z");

	@Autowired
	private MockMvc mockMvc;
	@Autowired
	private ActivityStreamCleanService cleanService;
	@Autowired
	private ActivityPostProcessingService postProcessingService;
	@Autowired
	private DurationCurveRepository durationCurveRepository;
	@Autowired
	private BestEffortRepository bestEffortRepository;
	@Autowired
	private ActivityStreamPatchService patchService;
	@Autowired
	private ActivitySourceService sourceService;
	@Autowired
	private ActivityReadTools activityReadTools;
	@Autowired
	private ActivityWriteTools activityWriteTools;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private StreamPatchRepository streamPatchRepository;
	@Autowired
	private ActivitySourceRepository activitySourceRepository;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private AccessTokenService accessTokenService;

	@AfterEach
	void clearAuthContext() {
		AuthContextHolder.clear();
	}

	private User newAthlete(String email) {
		User user = new User();
		user.setEmail(email);
		user.setName("Athlete");
		user.setPassword("irrelevant-for-this-test");
		return userRepository.save(user);
	}

	private Activity newActivity(User athlete, int count, BiConsumer<Record, Integer> customize) {
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.RUN);
		activity.setName("Run");
		activity.setStartDate(START);
		activity = activityRepository.save(activity);
		List<Record> records = new ArrayList<>();
		for (int t = 0; t < count; t++) {
			Record record = new Record();
			record.setId(new RecordId(activity.getId(), START.plusSeconds(t)));
			record.setActivity(activity);
			record.setT(t);
			customize.accept(record, t);
			records.add(record);
		}
		recordRepository.saveAll(records);
		return activity;
	}

	private String bearer(User user) {
		return "Bearer " + accessTokenService
				.create(user, new CreateAccessTokenRequest("clean-test", List.of("activities:read", "activities:write"), null, null),
						Set.of())
				.secret();
	}

	private int heartrateAt(Activity activity, int t) {
		return recordRepository.findByActivityIdOrderByT(activity.getId()).get(t).getHeartrate();
	}

	/** 100 bpm, a 150 plateau across t=60..159, and a glitch of 200 at t=100..109. */
	private Activity plateau(String email) {
		User athlete = newAthlete(email);
		return newActivity(athlete, 300, (record, t) -> {
			record.setHeartrate(t >= 100 && t < 110 ? 200 : (t >= 60 && t < 160 ? 150 : 100));
			record.setPower(200 + t % 7);
		});
	}

	private StreamCleanResult clean(Activity activity, boolean exclude, boolean preview) {
		try {
			return cleanService.cleanStream(activity.getId(), "heartrate", List.of(List.of(100, 109)), null, null,
					"interpolate", null, null, preview, exclude);
		}
		catch (StreamPatchPreviewRollbackSignal signal) {
			return signal.result();
		}
	}

	private List<Integer> excludedTs(Activity activity) {
		return recordRepository.findByActivityIdOrderByT(activity.getId()).stream().filter(Record::isHrExcluded)
				.map(Record::getT).toList();
	}

	private Double hrCurve60(Activity activity) {
		return durationCurveRepository.findByActivityIdAndMetric(activity.getId(), DurationCurveMetric.HEARTRATE)
				.orElseThrow().getPoints().get("60");
	}

	@Test
	void aWindowTouchingAnExcludedSecondIsSkippedNotZeroFilled() {
		List<Integer> values = new java.util.ArrayList<>();
		for (int i = 0; i < 20; i++) {
			values.add(i < 10 ? 150 : 100);
		}
		List<Boolean> excluded = new java.util.ArrayList<>();
		for (int i = 0; i < 20; i++) {
			excluded.add(i == 5);
		}

		assertThat(DurationCurveCalculator.bestAverage(values, 5, excluded)).isEqualTo(150.0);
		assertThat(DurationCurveCalculator.bestAverage(values, 8, excluded)).isEqualTo(125.0);
		assertThat(DurationCurveCalculator.bestAverage(values, 15, excluded)).isNull();
		assertThat(DurationCurveCalculator.bestAverage(List.of(1, 5, 3, 5), 2, null)).isEqualTo(4.0);
	}

	@Test
	void theWholeActivityPointIsTheMeanOfWhatRemains() {
		List<Integer> series = new java.util.ArrayList<>();
		List<Boolean> excluded = new java.util.ArrayList<>();
		for (int i = 0; i < 20; i++) {
			series.add(i < 10 ? 100 : 200);
			excluded.add(i >= 10 && i < 15);
		}

		assertThat(DurationCurveCalculator.compute(series, List.of(5), excluded)).containsEntry(20, 133.3);
	}

	@Test
	void anExcludedRepairKeepsTheValuesButFlagsTheSeconds() {
		Activity activity = plateau("java-hrx-flag@example.cc");

		StreamCleanResult result = clean(activity, true, false);

		assertThat(result.excludeFromHrMetrics()).isTrue();
		assertThat(excludedTs(activity)).containsExactlyElementsOf(java.util.stream.IntStream.range(100, 110).boxed().toList());
		assertThat(heartrates(activity).subList(100, 110)).containsOnly(150);
		assertThat(streamPatchRepository.findById(result.patchId()).orElseThrow().isExcludeFromHrMetrics()).isTrue();
	}

	@Test
	void hrStatsSkipTheExcludedSecondsButPowerStatsDoNot() {
		Activity counted = plateau("java-hrx-counted@example.cc");
		Activity skipped = plateau("java-hrx-skipped@example.cc");
		clean(counted, false, false);
		clean(skipped, true, false);
		Activity countedNow = activityRepository.findById(counted.getId()).orElseThrow();
		Activity skippedNow = activityRepository.findById(skipped.getId()).orElseThrow();

		// Filled to 150, a 60 s window of 150 exists across the block. Excluded, every window touching
		// it is skipped, and the best clean one is 10x100 + 50x150 = 141.7.
		assertThat(hrCurve60(counted)).isEqualTo(150.0);
		assertThat(hrCurve60(skipped)).isEqualTo(141.7);
		List<Integer> kept = new java.util.ArrayList<>();
		List<Integer> all = heartrates(skipped);
		for (int t = 0; t < all.size(); t++) {
			if (t < 100 || t >= 110) {
				kept.add(all.get(t));
			}
		}
		assertThat(skippedNow.getAvgHr())
				.isEqualTo((int) Math.round(kept.stream().mapToInt(Integer::intValue).average().orElseThrow()));
		assertThat(skippedNow.getAvgPower()).isEqualTo(countedNow.getAvgPower());
		assertThat(skippedNow.getMaxPower()).isEqualTo(countedNow.getMaxPower());
		assertThat(skippedNow.getNormPower()).isEqualTo(countedNow.getNormPower());
	}

	@Test
	void aRecomputeWithNoUsableHrDropsTheStaleCurveAndEfforts() {
		Activity activity = plateau("java-hrx-stale@example.cc");
		postProcessingService.recomputeAfterMerge(activity.getId());
		assertThat(durationCurveRepository.findByActivityIdAndMetric(activity.getId(), DurationCurveMetric.HEARTRATE))
				.isPresent();
		assertThat(bestEffortRepository.findAll().stream()
				.anyMatch(e -> e.getActivity().getId().equals(activity.getId()) && "bpm".equals(e.getUnit()))).isTrue();

		List<Record> records = recordRepository.findByActivityIdOrderByT(activity.getId());
		records.forEach(r -> r.setHrExcluded(true));
		recordRepository.saveAll(records);
		postProcessingService.recomputeAfterMerge(activity.getId());

		assertThat(durationCurveRepository.findByActivityIdAndMetric(activity.getId(), DurationCurveMetric.HEARTRATE))
				.isEmpty();
		assertThat(bestEffortRepository.findAll().stream()
				.anyMatch(e -> e.getActivity().getId().equals(activity.getId()) && "bpm".equals(e.getUnit()))).isFalse();
	}

	@Test
	void undoGivesTheSecondsAndTheOriginalStatsBack() {
		Activity activity = plateau("java-hrx-undo@example.cc");
		List<Integer> before = heartrates(activity);
		postProcessingService.recomputeAfterMerge(activity.getId());
		Activity original = activityRepository.findById(activity.getId()).orElseThrow();
		Integer originalAvg = original.getAvgHr();
		Integer originalMax = original.getMaxHr();
		Double originalCurve = hrCurve60(activity);
		StreamCleanResult result = clean(activity, true, false);

		patchService.unpatchStream(activity.getId(), result.patchId());

		assertThat(excludedTs(activity)).isEmpty();
		assertThat(heartrates(activity)).isEqualTo(before);
		Activity restored = activityRepository.findById(activity.getId()).orElseThrow();
		assertThat(restored.getAvgHr()).isEqualTo(originalAvg);
		assertThat(restored.getMaxHr()).isEqualTo(originalMax);
		assertThat(hrCurve60(activity)).isEqualTo(originalCurve);
	}

	@Test
	void previewFlagsNothing() {
		Activity activity = plateau("java-hrx-preview@example.cc");

		StreamCleanResult result = clean(activity, true, true);

		assertThat(result.patchId()).isNull();
		assertThat(excludedTs(activity)).isEmpty();
	}

	@Test
	void onlyAHeartrateRepairCanBeExcluded() {
		Activity activity = plateau("java-hrx-power@example.cc");

		assertThatThrownBy(() -> cleanService.cleanStream(activity.getId(), "power", List.of(List.of(100, 109)), null,
				null, null, null, null, false, true)).isInstanceOf(ValidationException.class);
	}

	@Test
	void swappingThePrimaryHeartRateSourceGivesTheSecondsBack() {
		Activity activity = plateau("java-hrx-swap@example.cc");
		Activity other = newActivity(activity.getAthlete(), 300, (record, t) -> record.setHeartrate(140));
		ActivitySourceService.AttachResult attach = sourceService.attachStream(activity.getId(), other.getId(),
				"heartrate", 0, false, "strap");
		clean(activity, true, false);
		assertThat(excludedTs(activity)).hasSize(10);

		sourceService.setPrimarySource(activity.getId(), "heartrate", attach.sourceId());

		assertThat(excludedTs(activity)).isEmpty();
		assertThat(streamPatchRepository.findByActivityIdAndField(activity.getId(), "heartrate").get(0).getUndoneAt())
				.isNotNull();
	}

	@Test
	void theFlagShowsInTheListingAndOnTheRestResponse() throws Exception {
		Activity activity = plateau("java-hrx-rest@example.cc");
		User athlete = activity.getAthlete();

		mockMvc.perform(post("/v1/activities/" + activity.getId() + "/streams/clean")
				.header("Authorization", bearer(athlete)).contentType(MediaType.APPLICATION_JSON)
				.content("{\"field\":\"heartrate\",\"segments\":[[100,109]],\"method\":\"interpolate\","
						+ "\"exclude_from_hr_metrics\":true}"))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.exclude_from_hr_metrics").value(true));
		mockMvc.perform(get("/v1/activities/" + activity.getId() + "/streams/patches")
				.header("Authorization", bearer(athlete)))
				.andExpect(status().isOk())
				.andExpect(jsonPath("$.data[0].exclude_from_hr_metrics").value(true));
	}

	private List<Integer> heartrates(Activity activity) {
		return recordRepository.findByActivityIdOrderByT(activity.getId()).stream().map(Record::getHeartrate).toList();
	}
}
