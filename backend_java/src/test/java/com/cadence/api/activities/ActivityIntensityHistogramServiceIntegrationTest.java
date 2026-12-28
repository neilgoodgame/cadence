package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;

import com.cadence.api.athletes.DecayLoadService;
import com.cadence.api.athletes.ExcludedThresholdCandidate;
import com.cadence.api.athletes.ExcludedThresholdCandidateRepository;
import com.cadence.api.athletes.RunningPowerSource;
import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdHistory;
import com.cadence.api.athletes.ThresholdHistoryKind;
import com.cadence.api.athletes.ThresholdHistoryRepository;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;

/** The DB-touching half of ActivityIntensityHistogramService (rebuild/ensure, the lazy-backfill
 * path's own gating, cascade delete) and hook point #2 (DerivedStatsRecomputeService, the
 * "Recompute stats" action) - see docs/plans/threshold-decay.md section 5. Mirrors the Python
 * backend's activities/tests/test_intensity_histogram.py. Hook point #1 (ingest) is covered on
 * the Python side by a real upload end to end; the smoothing/tally logic both hooks share is
 * already covered by ActivityIntensityHistogramServiceTest and NormalizedPowerCalculatorTest, so
 * this class exercises the DB-level pattern once rather than duplicating that logic twice. */
class ActivityIntensityHistogramServiceIntegrationTest extends IntegrationTest {

	@Autowired
	private UserRepository userRepository;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private ActivityIntensityHistogramRepository histogramRepository;
	@Autowired
	private ActivityIntensityHistogramService histogramService;
	@Autowired
	private PlatformTransactionManager transactionManager;
	@Autowired
	private DerivedStatsRecomputeService derivedStatsRecomputeService;
	@Autowired
	private DecayLoadService decayLoadService;
	@Autowired
	private ThresholdHistoryRepository thresholdHistoryRepository;
	@Autowired
	private ExcludedThresholdCandidateRepository excludedThresholdCandidateRepository;

	private User newAthlete(String email) {
		User user = new User();
		user.setEmail(email);
		user.setName("Histogram Athlete");
		user.setPassword("irrelevant-for-this-test");
		user.setLthr(160);
		return userRepository.save(user);
	}

	private Activity activityWithRecords(User athlete, Sport sport, int power, int heartrate, int seconds) {
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(sport);
		activity.setName("Histogram " + sport);
		activity.setStartDate(Instant.parse("2026-02-01T08:00:00Z"));
		activity.setMovingTime(seconds);
		activityRepository.save(activity);
		for (int t = 0; t < seconds; t++) {
			Record r = new Record();
			r.setId(new RecordId(activity.getId(), activity.getStartDate().plusSeconds(t)));
			r.setActivity(activity);
			r.setT(t);
			r.setPower(power);
			r.setHeartrate(heartrate);
			recordRepository.save(r);
		}
		return activity;
	}

	@Test
	void rebuildBuildsAndSavesFromGivenSeries() {
		User athlete = newAthlete("histogram-rebuild@example.cc");
		Activity activity = activityWithRecords(athlete, Sport.BIKE, 200, 150, 60);

		ActivityIntensityHistogram histogram =
				histogramService.rebuildHistogram(activity, java.util.Collections.nCopies(60, 200), java.util.Collections.nCopies(60, 150));

		// 60 samples over a 30s window collapse to 60-30+1=31 rolling points; heart rate is
		// tallied raw.
		assertThat(histogram.getPower30s().values().stream().mapToInt(Integer::intValue).sum()).isEqualTo(31);
		assertThat(histogram.getHeartrate()).containsExactly(java.util.Map.entry(150, 60));
	}

	@Test
	void ensureHistogramQueriesItsOwnRecordsWhenNoneStoredYet() {
		User athlete = newAthlete("histogram-ensure@example.cc");
		Activity activity = activityWithRecords(athlete, Sport.BIKE, 210, 155, 45);
		assertThat(histogramRepository.findById(activity.getId())).isEmpty();

		ActivityIntensityHistogram histogram = histogramService.ensureHistogram(activity, athlete);

		assertThat(histogram.getPower30s().values().stream().mapToInt(Integer::intValue).sum()).isEqualTo(45 - 30 + 1);
		assertThat(histogram.getHeartrate()).containsExactly(java.util.Map.entry(155, 45));
		assertThat(histogramRepository.findById(activity.getId())).isPresent();
	}

	// Overlapping preview_threshold_decay calls on staging both missed the row and both inserted
	// it, failing one with a duplicate key on activity_intensity_histogram_pkey. Reproduced
	// deterministically: transaction A has inserted the row but not committed when
	// ensureHistogram misses it and tries to insert; once A commits, ensureHistogram must return
	// A's row instead of failing.
	@Test
	void ensureHistogramReturnsTheOtherWritersRowWhenItLosesTheInsertRace() throws Exception {
		User athlete = newAthlete("histogram-race@example.cc");
		Activity activity = activityWithRecords(athlete, Sport.BIKE, 205, 152, 60);
		TransactionTemplate tx = new TransactionTemplate(transactionManager);
		java.util.concurrent.CountDownLatch inserted = new java.util.concurrent.CountDownLatch(1);
		java.util.concurrent.CountDownLatch commit = new java.util.concurrent.CountDownLatch(1);
		java.util.concurrent.ExecutorService pool = java.util.concurrent.Executors.newFixedThreadPool(2);
		try {
			var writerA = pool.submit(() -> tx.executeWithoutResult(status -> {
				ActivityIntensityHistogram row = new ActivityIntensityHistogram(activity.getId());
				row.setHeartrate(Map.of(999, 1)); // distinguishable from what ensureHistogram builds
				histogramRepository.saveAndFlush(row);
				inserted.countDown();
				try {
					commit.await();
				}
				catch (InterruptedException e) {
					Thread.currentThread().interrupt();
				}
			}));
			inserted.await();
			var writerB = pool.submit(() -> histogramService.ensureHistogram(activity, athlete));
			Thread.sleep(500); // let B miss the uncommitted row and block on its insert
			commit.countDown();
			writerA.get(30, java.util.concurrent.TimeUnit.SECONDS);

			ActivityIntensityHistogram result = writerB.get(30, java.util.concurrent.TimeUnit.SECONDS);

			assertThat(result.getHeartrate()).containsExactly(Map.entry(999, 1));
		}
		finally {
			pool.shutdownNow();
		}
	}

	@Test
	void ensureHistogramReusesTheStoredRowRatherThanRebuilding() {
		User athlete = newAthlete("histogram-reuse@example.cc");
		Activity activity = activityWithRecords(athlete, Sport.BIKE, 190, 150, 10);
		ActivityIntensityHistogram first = histogramService.ensureHistogram(activity, athlete);
		first.setPower30s(Map.of(1, 999));
		histogramRepository.save(first);

		ActivityIntensityHistogram second = histogramService.ensureHistogram(activity, athlete);
		assertThat(second.getPower30s()).containsExactly(java.util.Map.entry(1, 999));
	}

	@Test
	void selfQueriedRunActivityIsGatedByRunningPowerPreference() {
		User athlete = newAthlete("histogram-gate@example.cc");
		athlete.setRunningPowerSource(RunningPowerSource.NATIVE);
		userRepository.save(athlete);
		Activity activity = activityWithRecords(athlete, Sport.RUN, 300, 150, 40);
		activity.setPowerSource(RunningPowerSource.STRYD);
		activityRepository.save(activity);

		ActivityIntensityHistogram histogram = histogramService.ensureHistogram(activity, athlete);
		assertThat(histogram.getPower30s()).isNull();
	}

	@Test
	void deletingTheActivityCascades() {
		User athlete = newAthlete("histogram-cascade@example.cc");
		Activity activity = activityWithRecords(athlete, Sport.BIKE, 180, 150, 5);
		histogramService.ensureHistogram(activity, athlete);
		assertThat(histogramRepository.findById(activity.getId())).isPresent();

		activityRepository.delete(activity);
		assertThat(histogramRepository.findById(activity.getId())).isEmpty();
	}

	@Test
	void recomputeStatsBuildsAHistogramWithSaneTotals() {
		User athlete = newAthlete("histogram-recompute@example.cc");
		Activity activity = activityWithRecords(athlete, Sport.BIKE, 210, 145, 120);
		assertThat(histogramRepository.findById(activity.getId())).isEmpty();

		derivedStatsRecomputeService.recomputeForActivity(activity.getId());

		ActivityIntensityHistogram histogram = histogramRepository.findById(activity.getId()).orElseThrow();
		assertThat(histogram.getPower30s().values().stream().mapToInt(Integer::intValue).sum()).isEqualTo(120 - 30 + 1);
		assertThat(histogram.getHeartrate().values().stream().mapToInt(Integer::intValue).sum()).isEqualTo(120);
	}

	@Test
	void loadByDayAggregatesAcrossActivitiesAndSmoothsTheResult() {
		User athlete = newAthlete("histogram-load@example.cc");
		Activity day1 = activityWithRecords(athlete, Sport.BIKE, 220, 150, 600);
		day1.setStartDate(LocalDate.of(2026, 1, 1).atStartOfDay(ZoneOffset.UTC).toInstant().plusSeconds(8 * 3600));
		activityRepository.save(day1);
		Activity day2 = activityWithRecords(athlete, Sport.BIKE, 220, 150, 600);
		day2.setStartDate(LocalDate.of(2026, 1, 2).atStartOfDay(ZoneOffset.UTC).toInstant().plusSeconds(8 * 3600));
		activityRepository.save(day2);

		Map<LocalDate, Double> series = decayLoadService.loadByDayForAthlete(
				athlete, ThresholdField.FTP, 260.0, 160.0, LocalDate.of(2026, 1, 1), LocalDate.of(2026, 1, 3));

		assertThat(series.keySet()).containsExactly(LocalDate.of(2026, 1, 1), LocalDate.of(2026, 1, 2),
				LocalDate.of(2026, 1, 3)); // through `end`, not just the last activity (issue #732)
		assertThat(series.get(LocalDate.of(2026, 1, 2))).isGreaterThan(series.get(LocalDate.of(2026, 1, 1)));
	}

	// Issue #732 review: THRESHOLD_PACE's decay load is run power against the critical-run-power
	// anchor (plan section 2.3), never the pace anchor's seconds per km read as watts. With a
	// 5:00/km (300 s) pace anchor and 250 W critical run power, a 200 W run is above the 75%
	// cutoff against 250 W (0.8) but below it against "300 W" (0.67). Mirrors Django's
	// PaceLoadReferenceTests.

	private static final LocalDate RUN_DAY = LocalDate.of(2026, 2, 1);

	private double load(User athlete, ThresholdField field, Double anchorValue, LocalDate anchorDate) {
		return decayLoadService.loadByDayForAthlete(athlete, field, anchorValue, 160.0, RUN_DAY, RUN_DAY, anchorDate)
				.getOrDefault(RUN_DAY, 0.0);
	}

	private double heartRateOnlyLoad(User athlete) {
		// No power reference, so activityLoad takes the heart-rate fallback.
		return load(athlete, ThresholdField.CRITICAL_RUN_POWER, null, null);
	}

	@Test
	void firstReadUsesTheAthletesCustomCapForDetachedRuns() {
		User athlete = newAthlete("pace-load-cap@example.cc");
		athlete.setMaxRunningPowerWatts(500);
		userRepository.save(athlete);
		Activity run = activityWithRecords(athlete, Sport.RUN, 501, 150, 60);

		// The query that loads activities completes before the histogram transaction starts.
		Activity detached = activityRepository.findById(run.getId()).orElseThrow();
		ActivityIntensityHistogram histogram = histogramService.ensureHistogram(detached, athlete);
		assertThat(histogram.getPower30s()).isNull();
		assertThat(histogram.getHeartrate()).containsEntry(150, 60);
	}

	@Test
	void paceLoadIsRunPowerAgainstTheCriticalRunPowerAnchor() {
		User athlete = newAthlete("pace-load-crp@example.cc");
		activityWithRecords(athlete, Sport.RUN, 200, 150, 120);
		saveAnchor(athlete, ThresholdField.CRITICAL_RUN_POWER, 250, LocalDate.of(2026, 1, 1));

		double pace = load(athlete, ThresholdField.THRESHOLD_PACE, 300.0, LocalDate.of(2026, 1, 5));
		assertThat(pace).isPositive();
		assertThat(pace).isEqualTo(load(athlete, ThresholdField.CRITICAL_RUN_POWER, 250.0, LocalDate.of(2026, 1, 5)));
		// The old reference - the pace number as watts - classifies the same run as no load at all.
		assertThat(load(athlete, ThresholdField.CRITICAL_RUN_POWER, 300.0, LocalDate.of(2026, 1, 5))).isZero();
	}

	@Test
	void paceLoadUsesTheCriticalRunPowerAnchorInEffectOnThePaceAnchorsDate() {
		User athlete = newAthlete("pace-load-in-effect@example.cc");
		activityWithRecords(athlete, Sport.RUN, 200, 150, 120);
		saveAnchor(athlete, ThresholdField.CRITICAL_RUN_POWER, 250, LocalDate.of(2026, 1, 1));
		saveAnchor(athlete, ThresholdField.CRITICAL_RUN_POWER, 300, LocalDate.of(2026, 1, 20));

		assertThat(load(athlete, ThresholdField.THRESHOLD_PACE, 300.0, LocalDate.of(2026, 1, 5))).isPositive();
		assertThat(load(athlete, ThresholdField.THRESHOLD_PACE, 300.0, LocalDate.of(2026, 1, 20))).isZero();
	}

	@Test
	void paceLoadUsesFirstMeasurementOrHeartRateBeforePowerHistory() {
		User athlete = newAthlete("pace-load-fallback@example.cc");
		activityWithRecords(athlete, Sport.RUN, 200, 150, 120);
		double heartRateOnly = heartRateOnlyLoad(athlete);
		assertThat(heartRateOnly).isPositive();
		assertThat(load(athlete, ThresholdField.THRESHOLD_PACE, 300.0, LocalDate.of(2026, 1, 5))).isEqualTo(heartRateOnly);

		athlete.setCriticalRunPower(250);
		userRepository.save(athlete);
		assertThat(load(athlete, ThresholdField.THRESHOLD_PACE, 300.0, LocalDate.of(2026, 1, 5))).isEqualTo(heartRateOnly);
		saveAnchor(athlete, ThresholdField.CRITICAL_RUN_POWER, 250, LocalDate.of(2026, 1, 7));
		saveAnchor(athlete, ThresholdField.CRITICAL_RUN_POWER, 300, LocalDate.of(2026, 1, 8));
		assertThat(load(athlete, ThresholdField.THRESHOLD_PACE, 300.0, LocalDate.of(2026, 1, 5)))
				.isEqualTo(load(athlete, ThresholdField.CRITICAL_RUN_POWER, 250.0, LocalDate.of(2026, 1, 5)));
	}

	@Test
	void criticalRunPowerExclusionsDecideThePaceLoadsHeartRateFallback() {
		User athlete = newAthlete("pace-load-exclusions@example.cc");
		Activity run = activityWithRecords(athlete, Sport.RUN, 200, 150, 120);
		saveAnchor(athlete, ThresholdField.CRITICAL_RUN_POWER, 250, LocalDate.of(2026, 1, 1));
		double withPower = load(athlete, ThresholdField.THRESHOLD_PACE, 300.0, LocalDate.of(2026, 1, 5));

		exclude(athlete, run, ThresholdField.THRESHOLD_PACE);
		// A pace exclusion (bad GPS) leaves the power trusted.
		assertThat(load(athlete, ThresholdField.THRESHOLD_PACE, 300.0, LocalDate.of(2026, 1, 5))).isEqualTo(withPower);

		exclude(athlete, run, ThresholdField.CRITICAL_RUN_POWER);
		assertThat(load(athlete, ThresholdField.THRESHOLD_PACE, 300.0, LocalDate.of(2026, 1, 5)))
				.isEqualTo(heartRateOnlyLoad(athlete));
	}

	private void exclude(User athlete, Activity activity, ThresholdField field) {
		ExcludedThresholdCandidate exclusion = new ExcludedThresholdCandidate();
		exclusion.setAthlete(athlete);
		exclusion.setField(field);
		exclusion.setActivity(activity);
		excludedThresholdCandidateRepository.save(exclusion);
	}

	private ThresholdHistory saveAnchor(User athlete, int value, LocalDate effectiveFrom) {
		return saveAnchor(athlete, ThresholdField.FTP, value, effectiveFrom);
	}

	private ThresholdHistory saveAnchor(User athlete, ThresholdField field, int value, LocalDate effectiveFrom) {
		ThresholdHistory anchor = new ThresholdHistory();
		anchor.setAthlete(athlete);
		anchor.setField(field);
		anchor.setValueNumeric(value);
		anchor.setEffectiveFrom(effectiveFrom);
		anchor.setCurrentFrom(effectiveFrom);
		anchor.setKind(ThresholdHistoryKind.MEASURED);
		return thresholdHistoryRepository.save(anchor);
	}

	// Issue #487: DecayLoadService#aboveZ2LoadForActivity - activityLoad for exactly one
	// activity, resolving its own histogram and in-effect reference.

	@Test
	void aboveZ2LoadForActivityReturnsNullWithNoHistogramDataAtAll() {
		User athlete = newAthlete("above-z2-no-histogram@example.cc");
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.BIKE);
		activity.setName("No records");
		activity.setStartDate(Instant.parse("2026-02-01T08:00:00Z"));
		activity = activityRepository.save(activity);

		assertThat(decayLoadService.aboveZ2LoadForActivity(activity, athlete, ThresholdField.FTP, null)).isNull();
	}

	@Test
	void aboveZ2LoadForActivityReturnsNullWithNoInEffectAnchorEvenWithALiveFtp() {
		User athlete = newAthlete("above-z2-no-anchor@example.cc");
		athlete.setFtp(260);
		athlete = userRepository.save(athlete);
		Activity activity = activityWithRecords(athlete, Sport.BIKE, 220, 150, 3600);

		assertThat(decayLoadService.aboveZ2LoadForActivity(activity, athlete, ThresholdField.FTP, null)).isNull();
	}

	@Test
	void aboveZ2LoadForActivityResolvesTheAnchorInEffectOnTheActivitysOwnDate() {
		User athlete = newAthlete("above-z2-resolves-anchor@example.cc");
		saveAnchor(athlete, 260, LocalDate.of(2026, 1, 1));
		Activity activity = activityWithRecords(athlete, Sport.BIKE, (int) Math.round(0.80 * 260), 150, 3600);

		Double load = decayLoadService.aboveZ2LoadForActivity(activity, athlete, ThresholdField.FTP, null);

		assertThat(load).isNotNull().isGreaterThan(0.0);
	}

	@Test
	void aboveZ2LoadForActivityExplicitReferenceOverridesTheInEffectAnchor() {
		User athlete = newAthlete("above-z2-override@example.cc");
		saveAnchor(athlete, 260, LocalDate.of(2026, 1, 1));
		Activity activity = activityWithRecords(athlete, Sport.BIKE, (int) Math.round(0.80 * 300), 150, 3600);

		Double withOverride = decayLoadService.aboveZ2LoadForActivity(activity, athlete, ThresholdField.FTP, 300.0);
		Double withoutOverride = decayLoadService.aboveZ2LoadForActivity(activity, athlete, ThresholdField.FTP, null);

		assertThat(withOverride).isNotEqualTo(withoutOverride);
	}

	@Test
	void aboveZ2LoadForActivityIsZeroWhenNothingClearsTheCutoff() {
		User athlete = newAthlete("above-z2-below-cutoff@example.cc");
		saveAnchor(athlete, 260, LocalDate.of(2026, 1, 1));
		Activity activity = activityWithRecords(athlete, Sport.BIKE, (int) Math.round(0.50 * 260), 150, 3600);

		assertThat(decayLoadService.aboveZ2LoadForActivity(activity, athlete, ThresholdField.FTP, null)).isEqualTo(0.0);
	}
}
