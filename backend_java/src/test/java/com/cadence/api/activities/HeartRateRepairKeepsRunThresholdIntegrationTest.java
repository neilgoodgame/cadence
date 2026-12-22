package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;

import com.cadence.api.activities.ActivityStreamCleanService.StreamCleanResult;
import com.cadence.api.athletes.RunningPowerSource;
import com.cadence.api.athletes.ThresholdDecayRecomputeService;
import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdHistoryRepository;
import com.cadence.api.athletes.ThresholdHistoryService;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.stream.Collectors;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;

/**
 * Issue #732's reported scenario, end to end: an HR-only clean_stream repair on an old run leaves a
 * Stryd athlete's critical run power ledger, stale flag and run IF/TSS alone when power supplies
 * the decay load, and the ledger built incrementally equals two clean replays of the same inputs.
 * Mirrors Django's activities/tests/test_hr_repair_keeps_run_threshold.py.
 *
 * <p>Times are relative to today so "day 330" is now: clean_stream's cascade runs through the real
 * date. Day 0 is an ordinary run whose heart rate has a bad segment; day 10 sets a 330 W anchor;
 * 270 W and 268 W efforts follow on days 265 and 285 (the issue's fixture).
 */
class HeartRateRepairKeepsRunThresholdIntegrationTest extends IntegrationTest {

	private static final ThresholdField FIELD = ThresholdField.CRITICAL_RUN_POWER;
	private static final Map<Integer, Integer> RUNS = Map.of(0, 240, 10, 330, 265, 270, 285, 268);
	private static final int LAST_DAY = 330;
	private static final int BAD_HR_START = 1000;
	private static final int BAD_HR_END = 1059;

	@Autowired
	private ActivityStreamCleanService cleanService;
	@Autowired
	private ThresholdDecayRecomputeService decayRecomputeService;
	@Autowired
	private ThresholdHistoryService thresholdHistoryService;
	@Autowired
	private ThresholdHistoryRepository thresholdHistoryRepository;
	@Autowired
	private TssRecomputeService tssRecomputeService;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private UserRepository userRepository;

	private LocalDate day0;
	private User athlete;
	private final Map<Integer, Activity> runs = new HashMap<>();

	@BeforeEach
	void buildIncrementally() {
		day0 = LocalDate.now().minusDays(LAST_DAY);
		User user = new User();
		user.setEmail("hr-repair-732-" + System.nanoTime() + "@example.cc");
		user.setName("Runner");
		user.setPassword("irrelevant-for-this-test");
		user.setRunningPowerSource(RunningPowerSource.STRYD);
		user.setLthr(165);
		user.setThresholdDecayEnabled(true);
		user.setThresholdWindowDays(112);
		user.setThresholdSanityPct(50);
		user.setThresholdDecayTauDays(28);
		user.setThresholdDecayMinPct(3);
		user.setThresholdDecayMaxPct(12);
		athlete = userRepository.save(user);
		// Incremental: each run as it lands, then the daily job, one day at a time.
		for (int n = 0; n <= LAST_DAY; n++) {
			LocalDate today = day0.plusDays(n);
			if (RUNS.containsKey(n)) {
				runs.put(n, run(today, RUNS.get(n), n == 0));
			}
			decayRecomputeService.resimulateSuffix(athlete, FIELD, today, today, null, null, true, false, false);
		}
		tssRecomputeService.recomputeForAthlete(athlete);
	}

	private Activity run(LocalDate day, int power, boolean badHr) {
		Instant start = day.atStartOfDay(ZoneOffset.UTC).toInstant().plusSeconds(7 * 3600);
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.RUN);
		activity.setName("Run");
		activity.setStartDate(start);
		activity.setMovingTime(3600);
		activity.setPowerSource(RunningPowerSource.STRYD);
		activity = activityRepository.save(activity);
		List<Record> records = new ArrayList<>();
		for (int t = 0; t < 3600; t++) {
			Record record = new Record();
			record.setId(new RecordId(activity.getId(), start.plusSeconds(t)));
			record.setActivity(activity);
			record.setT(t);
			record.setPower(power);
			record.setHeartrate(badHr && t >= BAD_HR_START && t <= BAD_HR_END ? 215 : 150);
			records.add(record);
		}
		recordRepository.saveAll(records);
		return activity;
	}

	private List<String> ledger() {
		return thresholdHistoryRepository.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), FIELD)
				.stream()
				.map(r -> r.getKind() + " " + r.getValueNumeric() + " " + r.getEffectiveFrom() + " " + r.getCurrentFrom()
						+ " " + (r.getSourceActivity() != null ? r.getSourceActivity().getId() : null))
				.toList();
	}

	private Map<String, String> ratings() {
		return activityRepository.findAll().stream()
				.filter(a -> a.getAthlete().getId().equals(athlete.getId()))
				.collect(Collectors.toMap(Activity::getId, a -> a.getIntensity() + "/" + a.getTss()));
	}

	@Test
	void anHrOnlyRepairLeavesThePowerThresholdAlone() {
		List<String> before = ledger();
		Map<String, String> ratingsBefore = ratings();
		boolean stale = thresholdHistoryService.isStale(athlete, FIELD, LocalDate.now());
		assertThat(ratingsBefore).hasSize(RUNS.size()).allSatisfy((id, rating) -> assertThat(rating).doesNotStartWith("null").doesNotEndWith("/0"));
		// Once the 330 W anchor expires (day 123), the 270 W effort governs from day 265: the value
		// eases towards it (tau 28 days) with no floor under it, and is 272 W by day 330 - not the
		// 290 W the old floor held it at (#732).
		assertThat(before.get(0)).startsWith("DECAYED 272 ");
		assertThat(before).anyMatch(row -> row.startsWith("MEASURED 330 " + day0.plusDays(10) + " "));

		StreamCleanResult result = cleanService.cleanStream(runs.get(0).getId(), "heartrate",
				List.of(List.of(BAD_HR_START, BAD_HR_END)), null, null, null, null, null, false, false);

		assertThat(result.patchId()).isNotNull();
		assertThat(recordRepository.findByActivityIdOrderByT(runs.get(0).getId()).subList(BAD_HR_START, BAD_HR_END + 1))
				.allSatisfy(record -> assertThat(record.getHeartrate()).isEqualTo(150));
		assertThat(ledger()).isEqualTo(before);
		assertThat(thresholdHistoryService.isStale(athlete, FIELD, LocalDate.now())).isEqualTo(stale);
		// The repaired run itself is re-rated too, but its power and threshold didn't change.
		assertThat(ratings()).isEqualTo(ratingsBefore);
	}

	@Test
	void incrementalProcessingEqualsTwoCleanReplays() {
		List<String> incremental = ledger();
		for (int i = 0; i < 2; i++) {
			decayRecomputeService.resimulateSuffix(athlete, FIELD, day0, day0.plusDays(LAST_DAY), null, null, true, false,
					false);
			assertThat(ledger()).isEqualTo(incremental);
		}
	}
}
