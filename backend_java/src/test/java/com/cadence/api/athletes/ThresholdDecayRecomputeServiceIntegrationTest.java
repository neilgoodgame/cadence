package com.cadence.api.athletes;

import static org.assertj.core.api.Assertions.assertThat;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityIntensityHistogram;
import com.cadence.api.activities.ActivityIntensityHistogramRepository;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.ActivityService;
import com.cadence.api.activities.PowerFallback;
import com.cadence.api.activities.Record;
import com.cadence.api.activities.RecordId;
import com.cadence.api.activities.RecordRepository;
import com.cadence.api.activities.TssRecomputeService;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.springframework.beans.factory.annotation.Autowired;

/** Integration tests for the decay-enabled wiring (issue #485, slice 3) - ingest, manual edit,
 * refresh, and rebuild all going through ThresholdDecayRecomputeService.resimulateSuffix
 * instead of the cliff-based currentWindowValue/recomputeAndRecord/replayFullHistory path, for a
 * decay-enabled athlete. The pure simulate() mechanics themselves are already covered by
 * ThresholdDecayTest - this class is about the DB-backed plumbing around it. Mirrors the Python
 * backend's athletes/test_threshold_decay_recompute.py. */
class ThresholdDecayRecomputeServiceIntegrationTest extends IntegrationTest {

	@Autowired
	private ThresholdHistoryService thresholdHistoryService;
	@Autowired
	private ActivityService activityService;
	@Autowired
	private TssRecomputeService tss;
	@Autowired
	private ThresholdRebuildJobService jobs;
	@Autowired
	private ThresholdRebuildJobRepository jobRepository;
	@Autowired
	private ThresholdDecayRecomputeService decayRecomputeService;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private ThresholdHistoryRepository thresholdHistoryRepository;

	@Autowired
	private ThresholdExclusionService exclusions;
	@Autowired
	private ActivityIntensityHistogramRepository histograms;

	@Test
	void resumeAfterCorrectionKeepsPreAnchorCorroboration() {
		User athlete = newDecayAthlete("resume-correction-732@example.cc");
		LocalDate day = LocalDate.of(2026, 1, 2);
		Instant start = day.atStartOfDay(ZoneOffset.UTC).toInstant();
		newPowerActivity(athlete, start.minusSeconds(86400), 300, 1200);
		newPowerActivity(athlete, start, 316, 1200);
		newPowerActivity(athlete, start.plusSeconds(2 * 86400), 300, 1200);
		ledgerRow(athlete, day.plusDays(1), 100, true);
		// The 285 W successor needs both preceding rides to pass the corrected sanity check.
		LocalDate expiry = day.plusDays(11);
		decayRecomputeService.resimulateSuffix(athlete, ThresholdField.FTP, day.minusDays(1), expiry, null, null, false, false, false);
		Integer rebuilt = athlete.getFtp();
		decayRecomputeService.resimulateSuffix(athlete, ThresholdField.FTP, expiry, expiry, null, null, false, false, false);
		assertThat(athlete.getFtp()).isEqualTo(rebuilt);
	}

	private Activity runWithLoad(User athlete, LocalDate day, int watts) {
		Activity run = new Activity();
		run.setAthlete(athlete);
		run.setSport(Sport.RUN);
		run.setName("Run");
		run.setMovingTime(3600);
		run.setStartDate(day.atStartOfDay(ZoneOffset.UTC).toInstant());
		run = activityRepository.save(run);
		var histogram = new ActivityIntensityHistogram(run.getId());
		histogram.setPower30s(Map.of(watts, 3600));
		histograms.save(histogram);
		return run;
	}

	@Test
	void combinedPreviewAndBatchUseEachSportsOwnCutoff() {
		User athlete = newDecayAthlete("mixed-761@example.cc");
		athlete.setThresholdDecayEnabled(false);
		userRepository.save(athlete);
		LocalDate day = LocalDate.now();
		LocalDate early = day.minusDays(2);
		var fields = Set.of(ThresholdField.FTP, ThresholdField.CRITICAL_RUN_POWER);
		for (ThresholdField field : fields) {
			ThresholdHistory row = new ThresholdHistory();
			row.setAthlete(athlete);
			row.setField(field);
			row.setKind(ThresholdHistoryKind.MANUAL);
			row.setValueNumeric(250);
			row.setEffectiveFrom(field == ThresholdField.FTP ? early : day.minusDays(1));
			row.setCurrentFrom(row.getEffectiveFrom());
			thresholdHistoryRepository.save(row);
		}
		// The ride already has an FTP reference on this date. Only the run uses the first measurement.
		Activity ride = newPowerActivity(athlete, early.atStartOfDay(ZoneOffset.UTC).toInstant(), 200, 1);
		Activity run = ratingActivity(athlete, Sport.RUN, early);
		Record sample = new Record();
		sample.setActivity(run);
		sample.setId(new RecordId(run.getId(), run.getStartDate()));
		sample.setPower(200);
		recordRepository.save(sample);
		var cutoff = PowerFallback.before(thresholdHistoryRepository, athlete.getId(), fields, day);
		Instant start = day.atStartOfDay(ZoneOffset.UTC).toInstant();
		assertThat(activityRepository.findRecomputeCandidateIdsAfter(athlete.getId(), start, cutoff)).containsExactly(run.getId());
		assertThat(activityRepository.countRecomputeCandidatesAfter(athlete.getId(), start, cutoff)).isOne();
		assertThat(activityRepository.countRecomputeCandidatesAfterExcluding(athlete.getId(), start, cutoff, run.getId())).isZero();
		assertThat(activityRepository.countRecomputeCandidatesAfterExcluding(athlete.getId(), start, cutoff, ride.getId())).isOne();
	}

	@ParameterizedTest
	@CsvSource({
			"BIKE,false,false", "BIKE,true,false", "RUN,false,false", "RUN,true,false",
			"BIKE,false,true", "BIKE,true,true", "RUN,false,true", "RUN,true,true"
	})
	void earlierRatingsFollowFirstMeasurement(Sport sport, boolean decay, boolean exclude) {
		User athlete = newDecayAthlete("power-761-" + sport + "-" + decay + "-" + exclude + "@example.cc");
		athlete.setThresholdDecayEnabled(decay);
		ThresholdField field = sport == Sport.BIKE ? ThresholdField.FTP : ThresholdField.CRITICAL_RUN_POWER;
		if (sport == Sport.BIKE) {
			athlete.setFtp(300);
		}
		else {
			athlete.setCriticalRunPower(300);
		}
		userRepository.save(athlete);
		LocalDate day = LocalDate.now();
		Activity early = ratingActivity(athlete, sport, day.minusDays(2));
		for (int t = 0; t < 60; t++) {
			Record sample = new Record();
			sample.setActivity(early);
			sample.setId(new RecordId(early.getId(), early.getStartDate().plusSeconds(t)));
			sample.setT(t);
			sample.setPower(200);
			recordRepository.save(sample);
		}
		Activity best = ratingActivity(athlete, sport, day);
		for (int watts : List.of(230, 300)) {
			ThresholdHistory row = new ThresholdHistory();
			row.setAthlete(athlete);
			row.setField(field);
			row.setEffectiveFrom(watts == 230 ? day.minusDays(1) : day);
			row.setCurrentFrom(row.getEffectiveFrom());
			row.setKind(watts == 230 ? ThresholdHistoryKind.MANUAL : ThresholdHistoryKind.MEASURED);
			row.setSourceActivity(watts == 230 ? null : best);
			row.setValueNumeric(watts);
			thresholdHistoryRepository.save(row);
		}
		tss.recomputeForAthlete(athlete);
		assertThat(activityRepository.findById(early.getId()).orElseThrow().getTss()).isEqualTo(44);
		if (exclude) {
			exclusions.exclude(athlete, field, best.getId(), athlete, false);
		}
		else {
			// The replacement measures 250 W. The later manual 230 W never applies to early.
			Activity replacement = ratingActivity(athlete, sport, day);
			var samples = new java.util.ArrayList<Record>();
			for (int t = 0; t < (sport == Sport.BIKE ? 1200 : 3600); t++) {
				Record sample = new Record();
				sample.setActivity(replacement);
				sample.setId(new RecordId(replacement.getId(), replacement.getStartDate().plusSeconds(t)));
				sample.setT(t);
				sample.setPower(sport == Sport.BIKE ? 263 : 250);
				samples.add(sample);
			}
			recordRepository.saveAll(samples);
			best.setPrimaryActivity(replacement);
			activityRepository.save(best);
			activityService.recomputeAfterDuplicateChange(athlete, Set.of(field), day);
		}
		Activity repaired = activityRepository.findById(early.getId()).orElseThrow();
		tss.recomputeForAthlete(userRepository.findById(athlete.getId()).orElseThrow());
		Activity full = activityRepository.findById(early.getId()).orElseThrow();
		// Exclusion removes the only measurement. Without HR there is no rating.
		assertThat(full.getTss()).isEqualTo(exclude ? 0 : 64);
		assertThat(full.getIntensity()).isEqualTo(exclude ? null : 0.8);
		assertThat(repaired.getTss()).isEqualTo(full.getTss());
		assertThat(repaired.getIntensity()).isEqualTo(full.getIntensity());
	}

	private Activity ratingActivity(User owner, Sport sport, LocalDate day) {
		Activity activity = new Activity();
		activity.setAthlete(owner);
		activity.setSport(sport);
		activity.setStartDate(day.atStartOfDay(ZoneOffset.UTC).toInstant());
		activity.setName("Activity");
		activity.setMovingTime(3600);
		return activityRepository.save(activity);
	}

	@Test
	void deletionOnlyRebuildRestoresThenClearsFtp() {
		User athlete = newDecayAthlete("removed-ftp-762@example.cc");
		athlete.setThresholdWindowDays(90);
		userRepository.save(athlete);
		LocalDate today = LocalDate.now();
		Activity first = newPowerActivity(athlete, today.minusDays(10).atStartOfDay(ZoneOffset.UTC).toInstant(), 250, 1200);
		Activity best = newPowerActivity(athlete, today.atStartOfDay(ZoneOffset.UTC).toInstant(), 300, 1200);
		var fields = Set.of(ThresholdField.FTP);
		var progress = ActivityService.RebuildProgress.NONE;
		activityService.rebuildLedgers(athlete, fields, null, progress);
		assertThat(athlete.getFtp()).isEqualTo(285);

		for (Activity ride : List.of(best, first)) {
			ride.setPrimaryActivity(newPowerActivity(athlete, ride.getStartDate(), 100, 30));
			activityRepository.save(ride);
			activityService.rebuildLedgers(athlete, fields, ride.getStartDate().atZone(ZoneOffset.UTC).toLocalDate(), progress);
			athlete = userRepository.findById(athlete.getId()).orElseThrow();
			var rows = thresholdHistoryRepository.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(
					athlete.getId(), ThresholdField.FTP);
			assertThat(rows).extracting(ThresholdHistory::getValueNumeric)
					.containsExactlyElementsOf(ride == best ? List.of(238) : List.of());
			assertThat(athlete.getFtp()).isEqualTo(ride == best ? 238 : null);
		}
	}

	@Test
	void demotingPowerOnlyDuplicateRefreshesPaceDecay() {
		checkDuplicateRebuild("duplicate-pace-754@example.cc", -1, false);
	}

	@Test
	void combinedRebuildRepairsEarlierPaceAndPowerRatings() {
		checkDuplicateRebuild("combined-759@example.cc", 15, false);
	}

	@Test
	void powerOnlyJobRepairsEarlierPaceAndPowerRatings() {
		checkDuplicateRebuild("job-759@example.cc", 15, true);
	}

	private void checkDuplicateRebuild(String email, int duplicateOffset, boolean queued) {
		User athlete = newDecayAthlete(email);
		athlete.setLthr(170);
		athlete.setCriticalRunPower(300);
		userRepository.save(athlete);
		LocalDate day = LocalDate.now().minusDays(16);
		Activity duplicate = runWithLoad(athlete, day.plusDays(duplicateOffset), 0);
		runWithLoad(athlete, day, 300);
		// 200 W counts towards pace load at 250 W, but not at 300 W.
		Activity powered = runWithLoad(athlete, day.plusDays(9), 200);
		Activity hrOnly = runWithLoad(athlete, day.plusDays(12), 0);
		for (Activity run : List.of(powered, hrOnly)) {
			for (int t = 0; t < 60; t++) {
				Record sample = new Record();
				sample.setActivity(run);
				sample.setId(new RecordId(run.getId(), run.getStartDate().plusSeconds(t)));
				sample.setT(t);
				sample.setPower(run == powered ? 200 : null);
				sample.setHeartrate(160);
				recordRepository.save(sample);
			}
		}
		for (int offset : List.of(duplicateOffset - 1, duplicateOffset, 0)) {
			ThresholdHistory row = new ThresholdHistory();
			row.setAthlete(athlete);
			row.setEffectiveFrom(day.plusDays(offset));
			row.setCurrentFrom(day.plusDays(offset));
			row.setKind(offset == duplicateOffset ? ThresholdHistoryKind.MEASURED : ThresholdHistoryKind.MANUAL);
			if (offset == 0) {
				row.setField(ThresholdField.THRESHOLD_PACE);
				row.setValuePace("5:00");
			}
			else {
				row.setField(ThresholdField.CRITICAL_RUN_POWER);
				row.setValueNumeric(offset == duplicateOffset ? 300 : 250);
				row.setSourceActivity(offset == duplicateOffset ? duplicate : null);
			}
			thresholdHistoryRepository.save(row);
		}
		var both = Set.of(ThresholdField.CRITICAL_RUN_POWER, ThresholdField.THRESHOLD_PACE);
		var powerOnly = Set.of(ThresholdField.CRITICAL_RUN_POWER);
		activityService.recomputeAfterDuplicateChange(athlete, Set.of(ThresholdField.THRESHOLD_PACE));
		var original = paceLedger(athlete);
		var before = ratings(powered, hrOnly);
		LocalDate start = day.plusDays(duplicateOffset);
		duplicate.setPrimaryActivity(runWithLoad(athlete, start, 0));
		activityRepository.save(duplicate);
		if (queued) {
			var job = jobs.queue(athlete, duplicate, powerOnly, start);
			var finished = jobRepository.findById(job.getId()).orElseThrow();
			assertThat(finished.getStatus()).isEqualTo(ThresholdRebuildJobStatus.READY);
			// Only the replacement and the earlier powered run need rating.
			assertThat(finished.getTotalItems()).isEqualTo(2);
			athlete = userRepository.findById(athlete.getId()).orElseThrow();
		}
		else {
			activityService.recomputeAfterDuplicateChange(athlete, duplicateOffset > 0 ? both : powerOnly, start);
		}
		var repaired = paceLedger(athlete);
		var after = ratings(powered, hrOnly);

		activityService.recomputeAfterDuplicateChange(athlete, both);
		assertThat(paceLedger(athlete)).isNotEqualTo(original).isEqualTo(repaired);
		assertThat(after).isEqualTo(ratings(powered, hrOnly));
		assertThat(after.powerTss()).isNotEqualTo(before.powerTss());
		assertThat(after.hrTss()).isPositive().isEqualTo(before.hrTss());
	}

	private record Ratings(int powerTss, Double intensity, int hrTss) {}

	private Ratings ratings(Activity powered, Activity hrOnly) {
		Activity run = activityRepository.findById(powered.getId()).orElseThrow();
		return new Ratings(run.getTss(), run.getIntensity(), activityRepository.findById(hrOnly.getId()).orElseThrow().getTss());
	}

	private record PaceRow(LocalDate date, ThresholdHistoryKind kind, String pace) {}

	private List<PaceRow> paceLedger(User athlete) {
		return thresholdHistoryRepository.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(
				athlete.getId(), ThresholdField.THRESHOLD_PACE).stream()
				.map(row -> new PaceRow(row.getEffectiveFrom(), row.getKind(), row.getValuePace()))
				.toList();
	}

	@Test
	void powerChangesRefreshPaceDecay() {
		User athlete = newDecayAthlete("pace-exclusion-732@example.cc");
		athlete.setCriticalRunPower(250);
		athlete = userRepository.save(athlete);
		LocalDate day = LocalDate.now().minusDays(16);
		ThresholdHistory pace = new ThresholdHistory();
		pace.setAthlete(athlete);
		pace.setField(ThresholdField.THRESHOLD_PACE);
		pace.setKind(ThresholdHistoryKind.MANUAL);
		pace.setValuePace("5:00");
		pace.setEffectiveFrom(day);
		pace.setCurrentFrom(day);
		thresholdHistoryRepository.save(pace);
		ThresholdHistory power = new ThresholdHistory();
		power.setAthlete(athlete);
		power.setField(ThresholdField.CRITICAL_RUN_POWER);
		power.setKind(ThresholdHistoryKind.MEASURED);
		power.setSourceActivity(runWithLoad(athlete, day, 300));
		power.setValueNumeric(250);
		power.setCurrentFrom(day);
		power.setEffectiveFrom(day);
		thresholdHistoryRepository.save(power);
		Activity run = runWithLoad(athlete, day.plusDays(9), 200);
		// Exercise expired days both without and with a successor (#735 changes which uses load).
		Activity successor = runWithLoad(athlete, day.plusDays(13), 0);
		for (int t : List.of(0, 3600)) {
			Record sample = new Record();
			sample.setActivity(successor);
			sample.setId(new RecordId(successor.getId(), successor.getStartDate().plusSeconds(t)));
			sample.setT(t);
			sample.setDistanceKm(t / 360.0);
			recordRepository.save(sample);
		}
		decayRecomputeService.resimulateSuffix(athlete, ThresholdField.THRESHOLD_PACE, day, LocalDate.now(), null, null, false, false, false);
		String original = athlete.getThresholdPace();
		exclusions.exclude(athlete, ThresholdField.CRITICAL_RUN_POWER, run.getId(), athlete, false);
		athlete = userRepository.findById(athlete.getId()).orElseThrow();
		String excluded = athlete.getThresholdPace();
		decayRecomputeService.resimulateSuffix(athlete, ThresholdField.THRESHOLD_PACE, day, LocalDate.now(), null, null, false, false, false);
		assertThat(excluded).isEqualTo(athlete.getThresholdPace()).isNotEqualTo(original);
		exclusions.include(athlete, ThresholdField.CRITICAL_RUN_POWER, run.getId(), false);
		athlete = userRepository.findById(athlete.getId()).orElseThrow();
		assertThat(athlete.getThresholdPace()).isEqualTo(original);
		// A later manual power value cannot change earlier pace anchors.
		thresholdHistoryService.recordManualValue(athlete, ThresholdField.CRITICAL_RUN_POWER, 300, null);
		athlete = userRepository.findById(athlete.getId()).orElseThrow();
		assertThat(athlete.getThresholdPace()).isEqualTo(original);
		decayRecomputeService.resimulateSuffix(athlete, ThresholdField.THRESHOLD_PACE, day, LocalDate.now(), null, null, false, false, false);
		assertThat(athlete.getThresholdPace()).isEqualTo(original);
	}

	private User newDecayAthlete(String email) {
		User user = new User();
		user.setEmail(email);
		user.setName("Decay Athlete");
		user.setPassword("irrelevant-for-this-test");
		user.setThresholdDecayEnabled(true);
		user.setThresholdWindowDays(10);
		user.setThresholdSanityPct(50);
		user.setThresholdDecayTauDays(5);
		user.setThresholdDecayMinPct(3);
		user.setThresholdDecayMaxPct(12);
		return userRepository.save(user);
	}

	private Activity newPowerActivity(User owner, Instant startDate, int power, int durationSeconds) {
		Activity activity = new Activity();
		activity.setAthlete(owner);
		activity.setSport(Sport.BIKE);
		activity.setName("Ride");
		activity.setStartDate(startDate);
		activity.setMovingTime(durationSeconds);
		activity = activityRepository.save(activity);
		for (int t = 0; t < durationSeconds; t++) {
			Record record = new Record();
			record.setId(new RecordId(activity.getId(), startDate.plusSeconds(t)));
			record.setActivity(activity);
			record.setT(t);
			record.setPower(power);
			recordRepository.save(record);
		}
		return activity;
	}

	@Test
	void recomputeForActivityCreatesAMeasuredAnchorForADecayEnabledAthlete() {
		// recomputeForActivity resimulates the whole suffix through the real today (design doc
		// 4.2) - an activity dated this far in the past (relative to windowDays=10) will have
		// long since decayed away from its own anchor value by the time the real clock catches
		// up, so this only checks the FIRST (measured, anchor) row, not the athlete's live value.
		User athlete = newDecayAthlete("decay-ingest@example.cc");
		Instant start = LocalDate.of(2026, 1, 1).atStartOfDay(ZoneOffset.UTC).toInstant();
		Activity activity = newPowerActivity(athlete, start, 260, 1200);

		thresholdHistoryService.recomputeForActivity(activity);

		List<ThresholdHistory> rows = thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP);
		ThresholdHistory first = rows.get(rows.size() - 1);
		assertThat(first.getKind()).isEqualTo(ThresholdHistoryKind.MEASURED);
		assertThat(first.getValueNumeric()).isEqualTo(Math.round(0.95 * 260));
		assertThat(first.getEffectiveFrom()).isEqualTo(LocalDate.of(2026, 1, 1));
	}

	@Test
	void decayDisabledAthleteIsUnaffectedByTheNewWiring() {
		User athlete = new User();
		athlete.setEmail("decay-old-path@example.cc");
		athlete.setName("Old Path");
		athlete.setPassword("irrelevant-for-this-test");
		athlete = userRepository.save(athlete);
		assertThat(athlete.isThresholdDecayEnabled()).isFalse();
		Instant start = LocalDate.of(2026, 1, 1).atStartOfDay(ZoneOffset.UTC).toInstant();
		Activity activity = newPowerActivity(athlete, start, 260, 1200);

		thresholdHistoryService.recomputeForActivity(activity);

		ThresholdHistory entry = thresholdHistoryRepository
				.findFirstByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP).orElseThrow();
		assertThat(entry.getKind()).isEqualTo(ThresholdHistoryKind.MEASURED);
		assertThat(entry.getEffectiveFrom()).isEqualTo(entry.getCurrentFrom());
	}

	@Test
	void decayedRowsAccumulateOverAMultiDayResimulation() {
		User athlete = newDecayAthlete("decay-multiday@example.cc");
		LocalDate anchorDate = LocalDate.of(2026, 1, 1);
		Instant start = anchorDate.atStartOfDay(ZoneOffset.UTC).toInstant();
		Activity activity = newPowerActivity(athlete, start, 260, 1200);
		thresholdHistoryService.recomputeForActivity(activity);

		LocalDate expiry = anchorDate.plusDays(athlete.getThresholdWindowDays() + 1L);
		LocalDate end = expiry.plusDays(30);
		ThresholdDecayRecomputeService.ResimulateResult result =
				decayRecomputeService.resimulateSuffix(athlete, ThresholdField.FTP, expiry, end, null, null, true, false, false);

		assertThat(result.changed()).isTrue();
		List<ThresholdHistory> decayed = thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP)
				.stream().filter(e -> e.getKind() == ThresholdHistoryKind.DECAYED).toList();
		assertThat(decayed).isNotEmpty();
		assertThat(decayed.get(decayed.size() - 1).getValueNumeric()).isLessThan(260);
	}

	// issue #494's decay-on half: a manual anchor correction can make a later ride, rejected
	// under the old anchor, newly plausible - collectQualificationDiff must surface that as a
	// wouldRequalify entry even though nothing is persisted differently about the ride itself
	// (it simply has no measured row yet, before or after the correction decides it).
	@Test
	void qualificationDiffDetectsARideThatWouldNowQualify() {
		User athlete = newDecayAthlete("decay-494-qualify@example.cc");
		athlete.setThresholdSanityPct(20);
		userRepository.save(athlete);
		newPowerActivity(athlete, LocalDate.of(2026, 1, 1).atStartOfDay(ZoneOffset.UTC).toInstant(), 400, 1200); // implies 380
		// Seed only through the test horizon. Deleting later decay rows would trigger a real re-rate of the probe.
		decayRecomputeService.resimulateSuffix(athlete, ThresholdField.FTP,
				LocalDate.of(2026, 1, 1), LocalDate.of(2026, 1, 10), null, null, true, false, false);
		Activity probe = newPowerActivity(athlete, LocalDate.of(2026, 1, 8).atStartOfDay(ZoneOffset.UTC).toInstant(), 632, 1200); // implies 600

		// Without the correction, 600 is 57.9% off the 380 anchor - well outside the 20% band.
		ThresholdDecayRecomputeService.ResimulateResult baseline = decayRecomputeService.resimulateSuffix(
				athlete, ThresholdField.FTP, LocalDate.of(2026, 1, 5), LocalDate.of(2026, 1, 10), null, null, true, false, false);
		assertThat(thresholdHistoryRepository.findBySourceActivityId(probe.getId())).isEmpty();

		ThresholdDecay.ManualEntry correction = new ThresholdDecay.ManualEntry(LocalDate.of(2026, 1, 5), 580.0, null, false);
		ThresholdDecayRecomputeService.ResimulateResult result = decayRecomputeService.resimulateSuffix(
				athlete, ThresholdField.FTP, LocalDate.of(2026, 1, 5), LocalDate.of(2026, 1, 10), correction, null, true, false, true);

		assertThat(baseline.reratedCount()).isEqualTo(0); // sanity-check the "before" state above is real
		assertThat(result.wouldRequalify()).hasSize(1);
		var diff = result.wouldRequalify().get(0);
		assertThat(diff.oldActivityId()).isNull();
		assertThat(diff.newActivityId()).isEqualTo(probe.getId());
		assertThat(diff.oldValue()).isNull();
		assertThat(diff.newValue()).isEqualTo(600);
		assertThat(diff.currentFrom()).isEqualTo(LocalDate.of(2026, 1, 8));
		ThresholdHistory probeRow = thresholdHistoryRepository.findBySourceActivityId(probe.getId()).get(0);
		assertThat(probeRow.getValueNumeric()).isEqualTo(600); // the diff matches what was actually persisted
	}

	@Test
	void qualificationDiffIsEmptyWhenNothingWouldRequalify() {
		User athlete = newDecayAthlete("decay-494-noop@example.cc");
		athlete.setThresholdSanityPct(20);
		userRepository.save(athlete);
		Activity anchor = newPowerActivity(athlete, LocalDate.of(2026, 1, 1).atStartOfDay(ZoneOffset.UTC).toInstant(), 260, 1200);
		thresholdHistoryService.recomputeForActivity(anchor);

		ThresholdDecay.ManualEntry correction = new ThresholdDecay.ManualEntry(LocalDate.of(2026, 1, 5), 247.0, null, false);
		ThresholdDecayRecomputeService.ResimulateResult result = decayRecomputeService.resimulateSuffix(
				athlete, ThresholdField.FTP, LocalDate.of(2026, 1, 5), LocalDate.of(2026, 1, 10), correction, null, true, false, true);

		assertThat(result.wouldRequalify()).isEmpty();
	}

	@Test
	void refreshFieldAppendsOnlyAndEmitsADecayedRowOncePastExpiry() {
		// refreshField always resimulates through the real LocalDate.now() internally, with no
		// way to inject a fixed "today" - so this brings the ledger up to a known state as of
		// yesterday (relative to the real clock) via a directly-controlled resimulateSuffix call
		// first, then calls the real refreshField and confirms it only ever appends.
		User athlete = newDecayAthlete("decay-refresh@example.cc");
		LocalDate anchorDate = LocalDate.now().minusDays(athlete.getThresholdWindowDays() + 3L);
		Instant start = anchorDate.atStartOfDay(ZoneOffset.UTC).toInstant();
		newPowerActivity(athlete, start, 260, 1200);
		LocalDate yesterday = LocalDate.now().minusDays(1);
		decayRecomputeService.resimulateSuffix(athlete, ThresholdField.FTP, anchorDate, yesterday, null, null, true, false, false);
		Set<Long> idsBefore = new HashSet<>(thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP)
				.stream().map(ThresholdHistory::getId).toList());
		assertThat(idsBefore.size()).isGreaterThan(1);

		boolean changed = thresholdHistoryService.refreshField(athlete, ThresholdField.FTP);

		assertThat(changed).isTrue();
		List<ThresholdHistory> rowsAfter =
				thresholdHistoryRepository.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP);
		List<ThresholdHistory> newRows = rowsAfter.stream().filter(e -> !idsBefore.contains(e.getId())).toList();
		assertThat(newRows).hasSize(1);
		assertThat(newRows.get(0).getCurrentFrom()).isEqualTo(LocalDate.now());
		assertThat(newRows.get(0).getKind()).isEqualTo(ThresholdHistoryKind.DECAYED);
		assertThat(rowsAfter.stream().filter(e -> idsBefore.contains(e.getId())).count()).isEqualTo(idsBefore.size());
	}

	@Test
	void manualEditCreatesItsOwnRowWithSetByViaResimulation() {
		User athlete = newDecayAthlete("decay-manual@example.cc");
		User coach = new User();
		coach.setEmail("decay-coach@example.cc");
		coach.setName("Coach");
		coach.setPassword("irrelevant-for-this-test");
		coach = userRepository.save(coach);

		ThresholdHistoryService.ManualEditResult result =
				thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 255, null, coach, null, true, false);

		assertThat(result.changed()).isTrue();
		assertThat(result.becameCurrent()).isTrue();
		assertThat(result.isCorrectionOnly()).isFalse();
		ThresholdHistory entry = thresholdHistoryRepository
				.findFirstByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP).orElseThrow();
		assertThat(entry.getKind()).isEqualTo(ThresholdHistoryKind.MANUAL);
		assertThat(entry.getValueNumeric()).isEqualTo(255);
		assertThat(entry.getSetBy().getId()).isEqualTo(coach.getId());
	}

	@Test
	void correctionOnlyEditStillUsesTheDirectWritePath() {
		// recordManualValue has no asOf override (unlike the Python backend's) - staleOnArrival
		// is always computed against the real LocalDate.now(), so laterDate must be "now" itself
		// for the first edit to actually become current (not stale on arrival); the backdated
		// one then becomes correction-only via hasLaterRow, not staleness.
		User athlete = newDecayAthlete("decay-correction@example.cc");
		LocalDate laterDate = LocalDate.now();
		thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 250, null, athlete, laterDate, true, false);

		ThresholdHistoryService.ManualEditResult backdated = thresholdHistoryService.recordManualValue(
				athlete, ThresholdField.FTP, 230, null, athlete, laterDate.minusDays(5), true, false);

		assertThat(backdated.changed()).isTrue();
		assertThat(backdated.isCorrectionOnly()).isTrue();
		assertThat(backdated.becameCurrent()).isFalse();
		ThresholdHistory current = thresholdHistoryRepository
				.findFirstByAthleteIdAndFieldAndCorrectionOnlyFalseOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP)
				.orElseThrow();
		assertThat(current.getValueNumeric()).isEqualTo(250);
	}

	private record UnderReadSetup(User athlete, Activity probe, LocalDate today) {
	}

	/** Issue #605 setup: a 300 W anchor (an under-reading sensor) and a 390 W ride four days
	 * later that's 30% off it - rejected by a 20% band, so the ledger has no row for it. Dated
	 * relative to the real today, since recordManualValue has no asOf override - in UTC, the
	 * zone ThresholdHistoryCalculator.dateOf dates activities in. */
	private UnderReadSetup underReadAnchorAndProbe(String email) {
		User athlete = newDecayAthlete(email);
		athlete.setThresholdSanityPct(20);
		athlete = userRepository.save(athlete);
		LocalDate today = LocalDate.now(ZoneOffset.UTC);
		LocalDate anchorDate = today.minusDays(19);
		newPowerActivity(athlete, anchorDate.atTime(7, 0).toInstant(ZoneOffset.UTC), 316, 1200); // implies 300
		Activity probe = newPowerActivity(athlete, anchorDate.plusDays(4).atTime(7, 0).toInstant(ZoneOffset.UTC), 411, 1200); // implies 390
		decayRecomputeService.resimulateSuffix(athlete, ThresholdField.FTP, anchorDate, today, null, null, true, false, false);
		assertThat(probeRow(athlete, probe)).isEmpty();
		return new UnderReadSetup(athlete, probe, today);
	}

	private List<ThresholdHistory> probeRow(User athlete, Activity probe) {
		return thresholdHistoryRepository.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP)
				.stream()
				.filter(r -> r.getSourceActivity() != null && r.getSourceActivity().getId().equals(probe.getId()))
				.toList();
	}

	// Issue #605: before, wouldRequalify was always empty for this combination.
	@Test
	void correctionOnlyPreviewReportsARideThatWouldRequalify() {
		UnderReadSetup setup = underReadAnchorAndProbe("decay-605-requalify@example.cc");

		// 18 days back is past the 10-day window - stale on arrival, so correction-only.
		ThresholdHistoryService.ManualEditResult result = thresholdHistoryService.recordManualValue(
				setup.athlete(), ThresholdField.FTP, 400, null, setup.athlete(), setup.today().minusDays(18), false, true);

		assertThat(result.isCorrectionOnly()).isTrue();
		assertThat(result.wouldRequalify()).hasSize(1);
		var diff = result.wouldRequalify().get(0);
		assertThat(diff.oldActivityId()).isNull();
		assertThat(diff.newActivityId()).isEqualTo(setup.probe().getId());
		assertThat(diff.newValue()).isEqualTo(390);
		assertThat(diff.currentFrom()).isEqualTo(setup.today().minusDays(15));
	}

	@Test
	void correctionOnlyPreviewIsEmptyWhenNothingWouldRequalify() {
		UnderReadSetup setup = underReadAnchorAndProbe("decay-605-empty@example.cc");

		// 310 is barely a correction - the probe is still 25.8% off it.
		ThresholdHistoryService.ManualEditResult result = thresholdHistoryService.recordManualValue(
				setup.athlete(), ThresholdField.FTP, 310, null, setup.athlete(), setup.today().minusDays(18), false, true);

		assertThat(result.isCorrectionOnly()).isTrue();
		assertThat(result.wouldRequalify()).isEmpty();
	}

	// Issue #605 review: a real correction-only save resimulates from the correction's own date
	// straight away - no later ingest/refresh needed, so nothing is left half-applied. The
	// preview's prediction holds, and the correction itself never becomes a ledger value.
	@Test
	void savingACorrectionAppliesItFromItsOwnDate() {
		UnderReadSetup setup = underReadAnchorAndProbe("decay-605-real@example.cc");

		thresholdHistoryService.recordManualValue(
				setup.athlete(), ThresholdField.FTP, 400, null, setup.athlete(), setup.today().minusDays(18), false, false);

		List<ThresholdHistory> rows = probeRow(setup.athlete(), setup.probe());
		assertThat(rows).hasSize(1);
		assertThat(rows.get(0).getValueNumeric()).isEqualTo(390);
		assertThat(rows.get(0).getKind()).isEqualTo(ThresholdHistoryKind.MEASURED);
		assertThat(thresholdHistoryRepository.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(
				setup.athlete().getId(), ThresholdField.FTP).stream()
				.filter(r -> !r.isCorrectionOnly() && Integer.valueOf(400).equals(r.getValueNumeric())))
				.isEmpty();
	}

	// Issue #605 review: a correction stored before #605 (never applied, so the ledger still
	// lacks the probe's row) must not show up as a consequence of an unrelated new edit.
	@Test
	void correctionOnlyPreviewIgnoresDriftItDidNotCause() {
		UnderReadSetup setup = underReadAnchorAndProbe("decay-605-drift@example.cc");
		ThresholdHistory old = new ThresholdHistory();
		old.setAthlete(setup.athlete());
		old.setField(ThresholdField.FTP);
		old.setValueNumeric(400);
		old.setEffectiveFrom(setup.today().minusDays(18));
		old.setCurrentFrom(setup.today().minusDays(18));
		old.setKind(ThresholdHistoryKind.MANUAL);
		old.setCorrectionOnly(true);
		thresholdHistoryRepository.save(old);

		// Dated before the old correction (on the anchor's own day), so it changes nothing after it.
		ThresholdHistoryService.ManualEditResult result = thresholdHistoryService.recordManualValue(
				setup.athlete(), ThresholdField.FTP, 305, null, setup.athlete(), setup.today().minusDays(19), false, true);

		assertThat(result.isCorrectionOnly()).isTrue();
		assertThat(result.wouldRequalify()).isEmpty();
	}

	private ThresholdHistory ledgerRow(User athlete, LocalDate effectiveFrom, int value, boolean correctionOnly) {
		ThresholdHistory row = new ThresholdHistory();
		row.setAthlete(athlete);
		row.setField(ThresholdField.FTP);
		row.setValueNumeric(value);
		row.setEffectiveFrom(effectiveFrom);
		row.setCurrentFrom(effectiveFrom);
		row.setKind(ThresholdHistoryKind.MANUAL);
		row.setCorrectionOnly(correctionOnly);
		return thresholdHistoryRepository.save(row);
	}

	// Issue #607: a correction-only row is only ever a sanity-band reference (#605), so it must
	// never seed a resimulation's anchor or starting value.
	@Test
	void resimulationSeedsFromTheLatestNonCorrectionRow() {
		User athlete = newDecayAthlete("decay-607-seed@example.cc");
		LocalDate day0 = LocalDate.of(2026, 1, 1);
		ledgerRow(athlete, day0, 300, false);
		ledgerRow(athlete, day0.plusDays(2), 400, true);

		// Past the 10-day window, so it decays - away from 300, never from the 400 correction.
		LocalDate end = day0.plusDays(15);
		decayRecomputeService.resimulateSuffix(athlete, ThresholdField.FTP, end, end, null, null, true, false, false);

		List<ThresholdHistory> decayed = thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP)
				.stream().filter(e -> e.getKind() == ThresholdHistoryKind.DECAYED).toList();
		assertThat(decayed).isNotEmpty().allSatisfy(row -> assertThat(row.getValueNumeric()).isLessThan(300));
		assertThat(userRepository.findById(athlete.getId()).orElseThrow().getFtp()).isLessThan(300);
	}

	@Test
	void rebuildKeepsManualRowsAndRegeneratesMeasuredAndDecayed() {
		User athlete = newDecayAthlete("decay-rebuild@example.cc");
		LocalDate manualDate = LocalDate.of(2026, 1, 1);
		// Lower than the activity's own implied value (round(0.95*260)=247) below, so the
		// activity legitimately beats it as an upward reset.
		thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 200, null, athlete, manualDate, true, false);
		Instant activityStart = LocalDate.of(2026, 1, 10).atStartOfDay(ZoneOffset.UTC).toInstant();
		Activity activity = newPowerActivity(athlete, activityStart, 260, 1200);
		thresholdHistoryService.recomputeForActivity(activity);
		ThresholdHistory strayDecayed = new ThresholdHistory();
		strayDecayed.setAthlete(athlete);
		strayDecayed.setField(ThresholdField.FTP);
		strayDecayed.setValueNumeric(240);
		strayDecayed.setEffectiveFrom(LocalDate.of(2026, 2, 1));
		strayDecayed.setCurrentFrom(LocalDate.of(2026, 2, 1));
		strayDecayed.setKind(ThresholdHistoryKind.DECAYED);
		Long strayDecayedId = thresholdHistoryRepository.save(strayDecayed).getId();

		thresholdHistoryService.rebuildHistory(athlete, ThresholdField.FTP, (current, total) -> { });

		List<ThresholdHistory> rows =
				thresholdHistoryRepository.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP);
		assertThat(rows).anyMatch(e -> e.getValueNumeric() != null && e.getValueNumeric() == 200);
		assertThat(rows).noneMatch(e -> e.getId().equals(strayDecayedId));
		assertThat(rows).anyMatch(e -> e.getKind() == ThresholdHistoryKind.MEASURED);
	}

	// Issue #487: the read-only half of resimulateSuffix, for previewThresholdDecay.

	@Test
	void gatherPreviewStepsNeverWritesToTheLedgerOrTheAthletesLiveValue() {
		User athlete = newDecayAthlete("preview-no-write@example.cc");
		LocalDate anchorDate = LocalDate.of(2026, 1, 1);
		Instant start = anchorDate.atStartOfDay(ZoneOffset.UTC).toInstant();
		Activity activity = newPowerActivity(athlete, start, 260, 1200);
		thresholdHistoryService.recomputeForActivity(activity);
		athlete = userRepository.findById(athlete.getId()).orElseThrow();
		LocalDate expiry = anchorDate.plusDays(athlete.getThresholdWindowDays() + 1L);
		LocalDate end = expiry.plusDays(30);
		List<Long> idsBefore = thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP).stream()
				.map(ThresholdHistory::getId).toList();
		Integer ftpBefore = athlete.getFtp();

		ThresholdDecayRecomputeService.PreviewResult result =
				decayRecomputeService.gatherPreviewSteps(athlete, ThresholdField.FTP, expiry, end, null, null, null);

		assertThat(result.steps()).isNotEmpty();
		List<Long> idsAfter = thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP).stream()
				.map(ThresholdHistory::getId).toList();
		assertThat(idsAfter).isEqualTo(idsBefore);
		User reloaded = userRepository.findById(athlete.getId()).orElseThrow();
		assertThat(reloaded.getFtp()).isEqualTo(ftpBefore);
	}

	// A preview's series ran on silently past existing manual entries: they reset the anchor as
	// already-recorded rows, so the value changed with no visible row and a 2-year preview looked
	// like it stopped early. They now appear as kind "manual" rows. Mirrors the Python test.
	@Test
	void gatherPreviewStepsOverALongRangeEndingWithManualEntriesCoversUpToTo() {
		User athlete = newDecayAthlete("decay-preview-manual-rows@example.cc");
		LocalDate day0 = LocalDate.of(2025, 1, 1);
		ledgerRow(athlete, day0, 300, false);
		ledgerRow(athlete, day0.plusDays(690), 260, false);
		ledgerRow(athlete, day0.plusDays(700), 255, false);
		int rowsBefore = thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP).size();
		LocalDate end = day0.plusDays(705); // 255 is still inside the 10-day window here

		List<ThresholdDecay.Step> steps = decayRecomputeService
				.gatherPreviewSteps(athlete, ThresholdField.FTP, day0.plusDays(1), end, null, null, null).steps();

		assertThat(steps).filteredOn(step -> "manual".equals(step.kind()))
				.extracting(ThresholdDecay.Step::effectiveFrom, step -> (int) Math.round(step.value()))
				.containsExactly(org.assertj.core.groups.Tuple.tuple(day0.plusDays(690), 260),
						org.assertj.core.groups.Tuple.tuple(day0.plusDays(700), 255));
		ThresholdDecay.Step last = steps.get(steps.size() - 1);
		assertThat(last.kind()).isEqualTo("manual");
		assertThat(Math.round(last.value())).isEqualTo(255);
		assertThat(thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP)).hasSize(rowsBefore);
	}

	// Documents the boundary behaviour: simulate() is causal, so a preview's first part is
	// identical to the matching part of a longer preview. The second part of a split starts from
	// the real ledger instead of the first part's simulated value, so it may differ.
	@Test
	void gatherPreviewStepsSplitRunMatchesTheContinuousOneUpToTheSplit() {
		User athlete = newDecayAthlete("decay-preview-split@example.cc");
		LocalDate day0 = LocalDate.of(2025, 1, 1);
		ledgerRow(athlete, day0, 300, false);
		ledgerRow(athlete, day0.plusDays(200), 280, false);
		LocalDate start = day0.plusDays(1);
		LocalDate split = day0.plusDays(120);
		LocalDate end = day0.plusDays(365);

		List<ThresholdDecay.Step> continuous = decayRecomputeService
				.gatherPreviewSteps(athlete, ThresholdField.FTP, start, end, null, null, null).steps();
		List<ThresholdDecay.Step> firstHalf = decayRecomputeService
				.gatherPreviewSteps(athlete, ThresholdField.FTP, start, split, null, null, null).steps();

		assertThat(firstHalf).hasSizeGreaterThan(1);
		assertThat(firstHalf).isEqualTo(continuous.stream().filter(step -> !step.currentFrom().isAfter(split)).toList());
	}

	@Test
	void gatherPreviewStepsDefaultsToTheAthletesOwnSettingsWhenNothingIsOverridden() {
		User athlete = newDecayAthlete("preview-defaults@example.cc");
		Instant start = LocalDate.of(2026, 1, 1).atStartOfDay(ZoneOffset.UTC).toInstant();
		Activity activity = newPowerActivity(athlete, start, 260, 1200);
		thresholdHistoryService.recomputeForActivity(activity);

		ThresholdDecayRecomputeService.PreviewResult result = decayRecomputeService.gatherPreviewSteps(
				athlete, ThresholdField.FTP, LocalDate.of(2026, 1, 1), LocalDate.of(2026, 2, 1), null, null, null);

		assertThat(result.settingsUsed().tauDays()).isEqualTo(athlete.getThresholdDecayTauDays());
		assertThat(result.settingsUsed().minPct()).isEqualTo(athlete.getThresholdDecayMinPct());
		assertThat(result.settingsUsed().maxPct()).isEqualTo(athlete.getThresholdDecayMaxPct());
	}

	@Test
	void gatherPreviewStepsOverridesOnlyTheParamsActuallyGiven() {
		User athlete = newDecayAthlete("preview-partial-override@example.cc");
		Instant start = LocalDate.of(2026, 1, 1).atStartOfDay(ZoneOffset.UTC).toInstant();
		Activity activity = newPowerActivity(athlete, start, 260, 1200);
		thresholdHistoryService.recomputeForActivity(activity);

		ThresholdDecayRecomputeService.PreviewResult result = decayRecomputeService.gatherPreviewSteps(
				athlete, ThresholdField.FTP, LocalDate.of(2026, 1, 1), LocalDate.of(2026, 2, 1), 99.0, null, null);

		assertThat(result.settingsUsed().tauDays()).isEqualTo(99.0);
		assertThat(result.settingsUsed().minPct()).isEqualTo(athlete.getThresholdDecayMinPct());
		assertThat(result.settingsUsed().maxPct()).isEqualTo(athlete.getThresholdDecayMaxPct());
	}

	@Test
	void gatherPreviewStepsForcesEnabledEvenForADecayDisabledAthlete() {
		// simulateDisabled (the cliff-based legacy path) can never emit a DECAYED kind step -
		// only simulateEnabled can. Seeing one here proves the forced enabled=true actually took
		// effect, not just that settingsUsed reports it.
		User athlete = new User();
		athlete.setEmail("preview-forces-enabled@example.cc");
		athlete.setName("Preview Forces Enabled");
		athlete.setPassword("irrelevant-for-this-test");
		athlete.setThresholdWindowDays(10);
		athlete.setThresholdSanityPct(50);
		athlete.setThresholdDecayTauDays(5);
		athlete.setThresholdDecayMinPct(3);
		athlete.setThresholdDecayMaxPct(12);
		athlete = userRepository.save(athlete);
		assertThat(athlete.isThresholdDecayEnabled()).isFalse();
		LocalDate anchorDate = LocalDate.of(2026, 1, 1);
		Instant start = anchorDate.atStartOfDay(ZoneOffset.UTC).toInstant();
		Activity activity = newPowerActivity(athlete, start, 260, 1200);
		thresholdHistoryService.recomputeForActivity(activity);
		LocalDate expiry = anchorDate.plusDays(athlete.getThresholdWindowDays() + 1L);

		ThresholdDecayRecomputeService.PreviewResult result = decayRecomputeService.gatherPreviewSteps(
				athlete, ThresholdField.FTP, expiry, expiry.plusDays(30), null, null, null);

		assertThat(result.settingsUsed().enabled()).isTrue();
		assertThat(result.steps()).anyMatch(step -> step.kind().equals(ThresholdDecay.DECAYED));
	}

	/** Issue #732: the daily job's ledger and a cold rebuild of it must agree, and rebuilding
	 * again must change nothing. */
	@Test
	void dailyResimulationEqualsARebuildFromTheFirstActivity() {
		User athlete = newDecayAthlete("decay-732-daily@example.cc");
		LocalDate day0 = LocalDate.of(2026, 1, 1);
		LocalDate end = day0.plusDays(35);
		for (LocalDate today = day0; !today.isAfter(end); today = today.plusDays(1)) {
			long n = java.time.temporal.ChronoUnit.DAYS.between(day0, today);
			if (n == 0 || (n < 30 && n % 3 == 2)) {
				newPowerActivity(athlete, today.atStartOfDay(ZoneOffset.UTC).toInstant(), n == 0 ? 260 : 235, 1200);
			}
			decayRecomputeService.resimulateSuffix(athlete, ThresholdField.FTP, today, today, null, null, true, false, false);
		}

		List<String> incremental = ledgerOf(athlete);
		assertThat(incremental).anyMatch(row -> row.startsWith("DECAYED"));
		for (int i = 0; i < 2; i++) {
			decayRecomputeService.resimulateSuffix(athlete, ThresholdField.FTP, day0, end, null, null, true, false, false);
			assertThat(ledgerOf(athlete)).isEqualTo(incremental);
		}
	}

	@Autowired
	private ZoneService zones;

	@Test
	void runningHistoryAndRatingsSurviveHrRepairAndRepeatedReplay() {
		User athlete = newDecayAthlete("hr-replay-732@example.cc");
		athlete.setThresholdWindowDays(112);
		athlete.setThresholdDecayTauDays(28);
		userRepository.save(athlete);
		LocalDate start = LocalDate.now().minusDays(330);
		var runs = new java.util.HashMap<Integer, Activity>();
		var repair = new java.util.ArrayList<Record>();
		for (int[] effort : new int[][] {{0,200}, {10,330}, {265,270}, {285,268}}) {
			Activity run = ratingActivity(athlete, Sport.RUN, start.plusDays(effort[0]));
			run.setMovingTime(effort[0] == 0 ? 60 : 3600);
			activityRepository.save(run);
			var samples = new java.util.ArrayList<Record>();
			for (int t = 0; t < run.getMovingTime(); t++) {
				Record sample = new Record();
				sample.setActivity(run);
				sample.setId(new RecordId(run.getId(), run.getStartDate().plusSeconds(t)));
				sample.setT(t);
				sample.setPower(effort[1]);
				sample.setHeartrate(140);
				samples.add(sample);
			}
			recordRepository.saveAll(samples);
			if (effort[0] == 0) {
				repair.addAll(samples.subList(0, 10));
			}
			runs.put(effort[0], run);
			thresholdHistoryService.recomputeForActivity(run);
		}
		tss.recomputeForAthlete(athlete);
		ThresholdField field = ThresholdField.CRITICAL_RUN_POWER;
		var before = runLedger(athlete);
		for (int i = 0; i <= 2; i++) {
			if (i > 0) {
				activityService.recomputeAfterDuplicateChange(athlete, Set.of(field), start);
			}
			assertThat(runLedger(athlete)).isEqualTo(before);
			User saved = userRepository.findById(athlete.getId()).orElseThrow();
			Activity recent = activityRepository.findById(runs.get(285).getId()).orElseThrow();
			assertThat(saved.getCriticalRunPower()).isEqualTo(272);
			assertThat(zones.referenceFor(saved, ZoneType.RUN_POWER, recent)).isEqualTo(280.0);
			assertThat(recent.getIntensity()).isEqualTo(0.957);
			assertThat(recent.getTss()).isEqualTo(92);
			assertThat(thresholdHistoryService.isStale(saved, field, LocalDate.now())).isTrue();
			if (i == 0) {
				repair.forEach(sample -> sample.setHrExcluded(true));
				recordRepository.saveAll(repair);
			}
		}
	}

	private List<String> runLedger(User athlete) {
		return thresholdHistoryRepository.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(
				athlete.getId(), ThresholdField.CRITICAL_RUN_POWER).stream()
				.map(r -> r.getKind() + " " + r.getEffectiveFrom() + " " + r.getCurrentFrom() + " " + r.getValueNumeric()
						+ " " + (r.getSourceActivity() == null ? "" : r.getSourceActivity().getId())).toList();
	}

	private List<String> ledgerOf(User athlete) {
		return thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP).stream()
				.map(r -> r.getKind() + " " + r.getValueNumeric() + " " + r.getCurrentFrom()).toList();
	}
}
