package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;

import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdHistory;
import com.cadence.api.athletes.ThresholdHistoryKind;
import com.cadence.api.athletes.ThresholdHistoryRepository;
import com.cadence.api.athletes.ThresholdRebuildJobRepository;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneOffset;
import jakarta.persistence.EntityManager;
import org.hibernate.Session;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;

/** recomputeForActivity/recomputeForAthlete read the ThresholdHistory entry effective as of the
 * activity's own date, not the athlete's current profile - the actual bug this ledger feature
 * fixes (it used to silently re-rate every historical activity against the athlete's CURRENT FTP
 * on every recompute). */
class TssRecomputeServiceIntegrationTest extends IntegrationTest {

	@Autowired
	private TssRecomputeService tssRecomputeService;
	@Autowired
	private com.cadence.api.athletes.ThresholdHistoryService historyService;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private ThresholdHistoryRepository thresholdHistoryRepository;
	@Autowired
	private EntityManager entityManager;
	@Autowired
	private PlatformTransactionManager transactionManager;

	private User newAthlete(String email, int ftp) {
		User user = new User();
		user.setEmail(email);
		user.setName("Test Athlete");
		user.setPassword("irrelevant-for-this-test");
		user.setFtp(ftp);
		return userRepository.save(user);
	}

	private Activity newRideWithConstantPower(User athlete, Instant startDate, int historicalFtp, int power, int movingTime) {
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.BIKE);
		activity.setName("Old ride");
		activity.setStartDate(startDate);
		activity.setMovingTime(movingTime);
		activity.setTss(0);
		activity = activityRepository.save(activity);

		ThresholdHistory entry = new ThresholdHistory();
		entry.setAthlete(athlete);
		entry.setField(ThresholdField.FTP);
		entry.setValueNumeric(historicalFtp);
		entry.setSourceActivity(activity);
		LocalDate date = startDate.atZone(ZoneOffset.UTC).toLocalDate();
		entry.setEffectiveFrom(date);
		entry.setCurrentFrom(date);
		thresholdHistoryRepository.save(entry);

		for (int t = 0; t < movingTime; t++) {
			Record record = new Record();
			record.setId(new RecordId(activity.getId(), startDate.plusSeconds(t)));
			record.setActivity(activity);
			record.setT(t);
			record.setPower(power);
			recordRepository.save(record);
		}
		return activity;
	}

	@Autowired
	private ActivityService activityService;

	private Activity earlyActivity(User athlete, Sport sport, LocalDate day) {
		Activity early = new Activity();
		early.setAthlete(athlete);
		early.setSport(sport);
		early.setStartDate(day.atStartOfDay(ZoneOffset.UTC).toInstant());
		early.setMovingTime(3600);
		early.setName("Early");
		early = activityRepository.save(early);
		for (int t = 0; t < 60; t++) {
			Record sample = new Record();
			sample.setActivity(early);
			sample.setId(new RecordId(early.getId(), early.getStartDate().plusSeconds(t)));
			sample.setT(t);
			sample.setPower(200);
			recordRepository.save(sample);
		}
		return early;
	}

	@Autowired
	private ThresholdRebuildJobRepository jobs;

	@ParameterizedTest
	@CsvSource({"false,false", "false,true", "true,false", "true,true"})
	void rebuildPreservesProfileOnlyThresholds(boolean decay, boolean full) {
		User athlete = newAthlete("profile-772-" + decay + "-" + full + "@example.cc", 250);
		athlete.setThresholdDecayEnabled(decay);
		athlete.setCriticalRunPower(300);
		athlete.setThresholdPace("4:30");
		userRepository.save(athlete);
		Activity primary = rideWithoutPower(athlete);
		Activity duplicate = rideWithoutPower(athlete);
		if (full) {
			activityService.recomputeAfterDuplicateChange(athlete);
		}
		else {
			activityService.markDuplicate(duplicate.getId(), primary.getId());
			assertProfileOnly(athlete);
			activityService.unmarkDuplicate(duplicate.getId());
		}
		assertProfileOnly(athlete);
	}

	@ParameterizedTest
	@CsvSource({"false,false", "false,true", "true,false", "true,true"})
	void rebuildRemovingLastMeasurementClearsOnlyThatField(boolean decay, boolean full) {
		User athlete = newAthlete("removed-772-" + decay + "-" + full + "@example.cc", 250);
		athlete.setThresholdDecayEnabled(decay);
		athlete.setCriticalRunPower(300);
		userRepository.save(athlete);
		Activity primary = rideWithoutPower(athlete);
		Activity duplicate = newRideWithConstantPower(athlete, primary.getStartDate(), 250, 200, 60);
		if (full) {
			duplicate.setPrimaryActivity(primary);
			activityRepository.save(duplicate);
			activityService.recomputeAfterDuplicateChange(athlete);
		}
		else {
			activityService.markDuplicate(duplicate.getId(), primary.getId());
		}
		User saved = userRepository.findById(athlete.getId()).orElseThrow();
		assertThat(saved.getFtp()).isNull();
		assertThat(saved.getCriticalRunPower()).isEqualTo(300);
	}

	private Activity rideWithoutPower(User athlete) {
		Activity ride = new Activity();
		ride.setAthlete(athlete);
		ride.setSport(Sport.BIKE);
		ride.setName("Ride without power");
		ride.setStartDate(LocalDate.now().minusDays(1).atStartOfDay(ZoneOffset.UTC).toInstant());
		return activityRepository.save(ride);
	}

	private void assertProfileOnly(User athlete) {
		User saved = userRepository.findById(athlete.getId()).orElseThrow();
		assertThat(saved.getFtp()).isEqualTo(250);
		assertThat(saved.getCriticalRunPower()).isEqualTo(300);
		assertThat(saved.getThresholdPace()).isEqualTo("4:30");
		assertThat(thresholdHistoryRepository.countByAthleteId(athlete.getId())).isZero();
	}

	@ParameterizedTest
	@org.junit.jupiter.params.provider.ValueSource(booleans = {false, true})
	void deleteAllSyncsOnlyActivityBackedThresholds(boolean decay) {
		User athlete = newAthlete("delete-all-775-" + decay + "@example.cc", decay ? 275 : 285);
		athlete.setThresholdDecayEnabled(decay);
		athlete.setCriticalRunPower(310);
		athlete.setThresholdPace("4:30");
		userRepository.save(athlete);
		LocalDate day = LocalDate.of(2026, 1, 1);
		newRideWithConstantPower(athlete, day.atStartOfDay(ZoneOffset.UTC).toInstant(), 285, 300, 60);
		if (decay) {
			ThresholdHistory row = new ThresholdHistory();
			row.setAthlete(athlete);
			row.setField(ThresholdField.FTP);
			row.setKind(ThresholdHistoryKind.DECAYED);
			row.setValueNumeric(275);
			row.setEffectiveFrom(day.plusMonths(5));
			row.setCurrentFrom(row.getEffectiveFrom());
			thresholdHistoryRepository.save(row);
		}
		Activity run = earlyActivity(athlete, Sport.RUN, day);
		for (boolean manual : new boolean[] {true, false}) {
			ThresholdHistory pace = new ThresholdHistory();
			pace.setAthlete(athlete);
			pace.setField(ThresholdField.THRESHOLD_PACE);
			pace.setKind(manual ? ThresholdHistoryKind.MANUAL : ThresholdHistoryKind.MEASURED);
			pace.setSourceActivity(manual ? null : run);
			pace.setValuePace(manual ? "4:50" : "4:30");
			pace.setEffectiveFrom(manual ? day.minusMonths(1) : day);
			pace.setCurrentFrom(pace.getEffectiveFrom());
			thresholdHistoryRepository.save(pace);
		}

		activityService.deleteAllActivities(athlete.getId());

		User saved = userRepository.findById(athlete.getId()).orElseThrow();
		assertThat(saved.getFtp()).isNull();
		assertThat(saved.getThresholdPace()).isEqualTo("4:50");
		assertThat(saved.getCriticalRunPower()).isEqualTo(310);
		assertThat(thresholdHistoryRepository.findByAthleteIdOrderByEffectiveFromAscIdAsc(athlete.getId()))
				.extracting(ThresholdHistory::getKind).containsExactly(ThresholdHistoryKind.MANUAL);
	}

	@Test
	void deletingOnlyMeasurementRestoresManualProfileWithDecay() {
		User athlete = newAthlete("profile-769@example.cc", 285);
		athlete.setThresholdDecayEnabled(true);
		userRepository.save(athlete);
		LocalDate day = LocalDate.now().minusDays(1);
		ThresholdHistory manual = new ThresholdHistory();
		manual.setAthlete(athlete);
		manual.setField(ThresholdField.FTP);
		manual.setKind(ThresholdHistoryKind.MANUAL);
		manual.setValueNumeric(230);
		manual.setEffectiveFrom(day.minusDays(1));
		manual.setCurrentFrom(day.minusDays(1));
		thresholdHistoryRepository.save(manual);
		Activity source = newRideWithConstantPower(athlete, day.atStartOfDay(ZoneOffset.UTC).toInstant(), 285, 300, 60);
		activityService.deleteActivity(source.getId());
		assertThat(thresholdHistoryRepository.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(
				athlete.getId(), ThresholdField.FTP)).extracting(ThresholdHistory::getValueNumeric).containsExactly(230);
		assertThat(userRepository.findById(athlete.getId()).orElseThrow().getFtp()).isEqualTo(230);
	}

	@ParameterizedTest
	@org.junit.jupiter.params.provider.ValueSource(booleans = {false, true})
	void deletingPaceSourcePreservesProfileOnlyRunningPower(boolean decay) {
		User athlete = newAthlete("pace-769-" + decay + "@example.cc", 250);
		athlete.setCriticalRunPower(250);
		athlete.setThresholdDecayEnabled(decay);
		userRepository.save(athlete);
		LocalDate day = LocalDate.now().minusDays(1);
		Activity source = earlyActivity(athlete, Sport.RUN, day);
		ThresholdHistory pace = new ThresholdHistory();
		pace.setAthlete(athlete);
		pace.setField(ThresholdField.THRESHOLD_PACE);
		pace.setKind(ThresholdHistoryKind.MEASURED);
		pace.setValuePace("4:30");
		pace.setSourceActivity(source);
		pace.setEffectiveFrom(day);
		pace.setCurrentFrom(day);
		thresholdHistoryRepository.save(pace);
		activityService.deleteActivity(source.getId());
		assertThat(jobs.findAll()).filteredOn(job -> job.getAthlete().getId().equals(athlete.getId()))
				.singleElement().satisfies(job -> assertThat(job.getFields()).containsExactly("threshold_pace"));
		assertThat(userRepository.findById(athlete.getId()).orElseThrow().getCriticalRunPower()).isEqualTo(250);
	}

	private void assertRunningRebuild(User athlete) {
		assertThat(jobs.findAll()).filteredOn(job -> job.getAthlete().getId().equals(athlete.getId()))
				.singleElement().satisfies(job -> assertThat(job.getFields()).containsExactly("critical_run_power", "threshold_pace"));
	}

	@Test
	void deletingLaterMeasurementRestoresPreviousPower() {
		User athlete = newAthlete("later-769@example.cc", 285);
		LocalDate day = LocalDate.now().minusDays(2);
		newRideWithConstantPower(athlete, day.minusDays(1).atStartOfDay(ZoneOffset.UTC).toInstant(), 200, 200, 60);
		Activity source = newRideWithConstantPower(athlete, day.atStartOfDay(ZoneOffset.UTC).toInstant(), 285, 300, 60);
		Activity later = earlyActivity(athlete, Sport.BIKE, day.plusDays(1));
		tssRecomputeService.recomputeForAthlete(athlete);
		assertRating(later, 49, 0.702);
		activityService.deleteActivity(source.getId());
		assertRating(later, 100, 1.0);
	}

	@ParameterizedTest
	@CsvSource({"BIKE,false", "BIKE,true", "RUN,false", "RUN,true"})
	void deletingFirstMeasurementUsesNextThenClearsRating(Sport sport, boolean decay) {
		User athlete = newAthlete("delete-767-" + sport + "-" + decay + "@example.cc", 250);
		athlete.setCriticalRunPower(250);
		athlete.setThresholdDecayEnabled(decay);
		userRepository.save(athlete);
		LocalDate day = LocalDate.now().minusDays(5);
		Activity early = earlyActivity(athlete, sport, day);
		Activity later = earlyActivity(athlete, sport, day.plusDays(3));
		if (sport == Sport.RUN) {
			ThresholdHistory pace = new ThresholdHistory();
			pace.setAthlete(athlete);
			pace.setField(ThresholdField.THRESHOLD_PACE);
			pace.setKind(ThresholdHistoryKind.MANUAL);
			pace.setValuePace("4:30");
			pace.setEffectiveFrom(day);
			pace.setCurrentFrom(day);
			thresholdHistoryRepository.save(pace);
		}
		Activity parent = new Activity();
		parent.setAthlete(athlete);
		parent.setSport(Sport.MULTISPORT);
		parent.setName("Race");
		parent.setStartDate(day.plusDays(1).atStartOfDay(ZoneOffset.UTC).toInstant());
		parent = activityRepository.save(parent);
		Activity source = null;
		for (int watts : java.util.List.of(300, 250)) {
			day = day.plusDays(1);
			source = new Activity();
			source.setAthlete(athlete);
			source.setSport(sport);
			source.setName("Source");
			source.setStartDate(day.atStartOfDay(ZoneOffset.UTC).toInstant());
			source.setParentActivity(watts == 300 ? parent : null);
			source.setMovingTime(3600);
			source = activityRepository.save(source);
			if (watts == 250) {
				// The inline rebuild must be able to rediscover the surviving measurement.
				var samples = new java.util.ArrayList<Record>();
				for (int t = 0; t < (sport == Sport.BIKE ? 1200 : 3600); t++) {
					Record sample = new Record();
					sample.setActivity(source);
					sample.setId(new RecordId(source.getId(), source.getStartDate().plusSeconds(t)));
					sample.setT(t);
					sample.setPower(sport == Sport.BIKE ? 263 : 250);
					samples.add(sample);
				}
				recordRepository.saveAll(samples);
			}
			ThresholdHistory entry = new ThresholdHistory();
			entry.setAthlete(athlete);
			entry.setField(sport == Sport.BIKE ? ThresholdField.FTP : ThresholdField.CRITICAL_RUN_POWER);
			entry.setKind(ThresholdHistoryKind.MEASURED);
			entry.setSourceActivity(source);
			entry.setValueNumeric(watts);
			entry.setEffectiveFrom(day);
			entry.setCurrentFrom(day);
			thresholdHistoryRepository.save(entry);
		}
		tssRecomputeService.recomputeForAthlete(athlete);
		assertRating(early, 44, 0.667);
		activityService.deleteActivity(parent.getId());
		if (sport == Sport.RUN) {
			assertRunningRebuild(athlete);
		}
		assertRating(early, 64, 0.8);
		assertRating(later, 64, 0.8);
		activityService.deleteActivity(source.getId());
		assertRating(early, 0, null);
		assertRating(later, 0, null);
		User saved = userRepository.findById(athlete.getId()).orElseThrow();
		assertThat(sport == Sport.BIKE ? saved.getFtp() : saved.getCriticalRunPower()).isNull();
	}

	private void assertRating(Activity activity, int tss, Double intensity) {
		Activity rated = activityRepository.findById(activity.getId()).orElseThrow();
		assertThat(rated.getTss()).isEqualTo(tss);
		assertThat(rated.getIntensity()).isEqualTo(intensity);
	}

	@ParameterizedTest
	@CsvSource({"BIKE,false", "BIKE,true", "RUN,false", "RUN,true"})
	void beforeHistoryOnlyMeasurementsCanSupplyPower(Sport sport, boolean decay) {
		User athlete = newAthlete("history-765-" + sport + "-" + decay + "@example.cc", 300);
		athlete.setThresholdDecayEnabled(decay);
		athlete.setCriticalRunPower(300);
		userRepository.save(athlete);
		LocalDate day = LocalDate.now().minusDays(5);
		Activity early = earlyActivity(athlete, sport, day);
		assertThat(tssRecomputeService.recomputeForActivity(early.getId())).isZero();
		for (int watts : java.util.List.of(250, 300, 350)) {
			day = day.plusDays(1);
			ThresholdHistory entry = new ThresholdHistory();
			entry.setAthlete(athlete);
			entry.setField(sport == Sport.BIKE ? ThresholdField.FTP : ThresholdField.CRITICAL_RUN_POWER);
			entry.setKind(watts == 250 ? ThresholdHistoryKind.MANUAL : ThresholdHistoryKind.MEASURED);
			Activity source = new Activity();
			source.setAthlete(athlete);
			source.setName("Upload");
			source.setSport(sport);
			source.setStartDate(day.atStartOfDay(ZoneOffset.UTC).toInstant());
			source = activityRepository.save(source);
			if (watts != 250) {
				entry.setSourceActivity(source);
			}
			entry.setValueNumeric(watts);
			entry.setEffectiveFrom(day);
			entry.setCurrentFrom(day);
			thresholdHistoryRepository.save(entry);
			athlete.setFtp(watts);
			athlete.setCriticalRunPower(watts);
			userRepository.save(athlete);
			if (watts == 300) {
				historyService.rerateFirstMeasurements(athlete, new com.cadence.api.athletes.ThresholdHistoryService.FirstMeasurements(null, null));
			}
			else {
				tssRecomputeService.recomputeForAthlete(athlete);
			}
			Activity rated = activityRepository.findById(early.getId()).orElseThrow();
			assertThat(rated.getTss()).isEqualTo(watts == 250 ? 0 : 44);
			assertThat(rated.getIntensity()).isEqualTo(watts == 250 ? null : 0.667);
		}
	}

	@Test
	void recomputeForActivityUsesTheHistoricalValueNotTheCurrentFtp() {
		// Athlete's FTP has since gone up to 300 - the ride's own 200 historical value should still win.
		User athlete = newAthlete("tss-recompute-single@example.cc", 300);
		Activity activity = newRideWithConstantPower(athlete, Instant.parse("2026-01-01T07:00:00Z"), 200, 200, 3600);

		int tss = tssRecomputeService.recomputeForActivity(activity.getId());

		// 200W at a 200W historical FTP for a full hour = 100 TSS, not the ~44 a re-rate against
		// the athlete's current 300 FTP would silently have produced.
		assertThat(tss).isEqualTo(100);
		Activity reloaded = activityRepository.findById(activity.getId()).orElseThrow();
		assertThat(reloaded.getTss()).isEqualTo(100);
	}

	@Test
	void recomputeForActivityNowAlsoSetsIntensityAlongsideTss() {
		// Symmetric issue-481 fix: "Recompute TSS" used to leave intensity untouched.
		User athlete = newAthlete("recompute-tss-intensity-fix@example.cc", 255);
		Activity activity = newRideWithConstantPower(athlete, Instant.parse("2026-01-01T07:00:00Z"), 255, 185, 11916);

		tssRecomputeService.recomputeForActivity(activity.getId());

		Activity reloaded = activityRepository.findById(activity.getId()).orElseThrow();
		assertThat(reloaded.getIntensity()).isCloseTo(0.725, org.assertj.core.data.Offset.offset(0.0005));
		assertThat(reloaded.getTss()).isEqualTo(174);
	}

	@Test
	void recomputeForAthleteUsesEachActivitysOwnHistoricalValue() {
		// Distinct dates - each ride's ledger entry has its own effectiveFrom, so a same-day
		// collision between two different historical values for the same athlete/field can't
		// happen (the ledger only ever holds one truth per athlete/field/date, same as production).
		User athlete = newAthlete("tss-recompute-bulk@example.cc", 300);
		Activity lowerFtpRide =
				newRideWithConstantPower(athlete, Instant.parse("2026-01-01T07:00:00Z"), 200, 200, 3600);
		Activity higherFtpRide =
				newRideWithConstantPower(athlete, Instant.parse("2026-02-01T07:00:00Z"), 300, 300, 3600);

		int updated = tssRecomputeService.recomputeForAthlete(athlete);

		assertThat(updated).isEqualTo(2);
		assertThat(activityRepository.findById(lowerFtpRide.getId()).orElseThrow().getTss()).isEqualTo(100);
		assertThat(activityRepository.findById(higherFtpRide.getId()).orElseThrow().getTss()).isEqualTo(100);
	}

	@Test
	void aBulkReRateKeepsNoRecordEntitiesInThePersistenceContext() {
		// #616: a threshold exclusion re-rated ~19 months of rides inside one transaction and
		// took the staging backend OOM - every Record entity rate() loaded stayed managed until
		// commit. It now reads (power, heartrate) as scalars, so none should be left behind.
		User athlete = newAthlete("tss-rerate-no-records@example.cc", 250);
		newRideWithConstantPower(athlete, Instant.parse("2026-01-01T07:00:00Z"), 250, 200, 600);
		newRideWithConstantPower(athlete, Instant.parse("2026-01-02T07:00:00Z"), 250, 220, 600);

		int managedEntities = new TransactionTemplate(transactionManager).execute(status -> {
			tssRecomputeService.recomputeForAthleteFrom(athlete, Instant.parse("2026-01-01T00:00:00Z"));
			return entityManager.unwrap(Session.class).getStatistics().getEntityCount();
		});

		// 1,200 records were scanned; what's left managed is the two activities, the athlete and
		// their zone/ledger rows - a handful, never a stream's worth.
		assertThat(managedEntities).isLessThan(50);
		assertThat(activityRepository.findRecomputeCandidates(athlete.getId())).allSatisfy(a -> assertThat(a.getTss()).isPositive());
	}
}
