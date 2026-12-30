package com.cadence.api.athletes;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.doAnswer;
import static org.mockito.Mockito.spy;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.Record;
import com.cadence.api.activities.RecordId;
import com.cadence.api.activities.RecordRepository;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Random;
import java.util.stream.IntStream;
import java.util.function.BiConsumer;
import org.mockito.ArgumentCaptor;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;

/** currentWindowValue/replayFullHistory - the pure rolling-window algorithm, tested
 * independently of any endpoint. Default thresholdWindowDays=112, thresholdSanityPct=30 unless a
 * test overrides them. */
class ThresholdHistoryCalculatorTest extends IntegrationTest {

	@Autowired
	private ThresholdHistoryCalculator calculator;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private ThresholdHistoryRepository thresholdHistoryRepository;

	private User athlete;

	private User newAthlete(String email, Integer ftp) {
		User user = new User();
		user.setEmail(email);
		user.setName("Test Athlete");
		user.setPassword("irrelevant-for-this-test");
		user.setFtp(ftp);
		return userRepository.save(user);
	}

	private Activity newPowerActivity(User owner, Sport sport, Instant startDate, int power, int durationSeconds) {
		return newPowerActivity(owner, sport, startDate, (Integer) power, durationSeconds, null);
	}

	private Activity newPowerActivity(User owner, Sport sport, Instant startDate, Integer power, int durationSeconds,
			com.cadence.api.athletes.RunningPowerSource powerSource) {
		Activity activity = new Activity();
		activity.setAthlete(owner);
		activity.setSport(sport);
		activity.setName("Ride");
		activity.setStartDate(startDate);
		activity.setMovingTime(durationSeconds);
		activity.setPowerSource(powerSource);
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

	private Activity newPaceActivity(User owner, Instant startDate, int paceSecondsPerKm, int durationSeconds) {
		Activity activity = new Activity();
		activity.setAthlete(owner);
		activity.setSport(Sport.RUN);
		activity.setName("Run");
		activity.setStartDate(startDate);
		activity.setMovingTime(durationSeconds);
		activity = activityRepository.save(activity);
		for (int t = 0; t <= durationSeconds; t++) {
			Record record = new Record();
			record.setId(new RecordId(activity.getId(), startDate.plusSeconds(t)));
			record.setActivity(activity);
			record.setT(t);
			record.setDistanceKm((double) t / paceSecondsPerKm);
			recordRepository.save(record);
		}
		return activity;
	}

	private ThresholdHistory newEntry(
			User owner, ThresholdField field, Activity source, int valueNumeric, LocalDate effectiveFrom, ThresholdHistoryKind kind) {
		ThresholdHistory entry = new ThresholdHistory();
		entry.setAthlete(owner);
		entry.setField(field);
		entry.setValueNumeric(valueNumeric);
		entry.setSourceActivity(source);
		entry.setEffectiveFrom(effectiveFrom);
		entry.setCurrentFrom(effectiveFrom);
		entry.setKind(kind);
		return thresholdHistoryRepository.save(entry);
	}

	private ThresholdHistory newCorrectionOnlyRow(User owner, ThresholdField field, int valueNumeric, LocalDate effectiveFrom) {
		ThresholdHistory entry = new ThresholdHistory();
		entry.setAthlete(owner);
		entry.setField(field);
		entry.setValueNumeric(valueNumeric);
		entry.setEffectiveFrom(effectiveFrom);
		entry.setCurrentFrom(effectiveFrom);
		entry.setKind(ThresholdHistoryKind.MANUAL);
		entry.setCorrectionOnly(true);
		return thresholdHistoryRepository.save(entry);
	}

	// --- currentWindowValue ---

	private ThresholdHistory newPaceEntry(User owner, String valuePace, LocalDate effectiveFrom,
			LocalDate currentFrom, ThresholdHistoryKind kind) {
		ThresholdHistory entry = new ThresholdHistory();
		entry.setAthlete(owner);
		entry.setField(ThresholdField.THRESHOLD_PACE);
		entry.setValuePace(valuePace);
		entry.setEffectiveFrom(effectiveFrom);
		entry.setCurrentFrom(currentFrom);
		entry.setKind(kind);
		return thresholdHistoryRepository.save(entry);
	}

	@Test
	void picksBestQualifyingActivityWithinWindow() {
		athlete = newAthlete("threshold-history-best@example.cc", 200);
		// Both within the default 30% sanity band around ftp=200 (140-260) - this test is about
		// picking the best *qualifying* candidate, not sanity filtering.
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-01T07:00:00Z"), 230, 1200);
		Activity strong = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-15T07:00:00Z"), 250, 1200);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 6, 1));

		assertThat(candidate).isNotNull();
		assertThat(candidate.activityId()).isEqualTo(strong.getId());
		assertThat(candidate.impliedValue()).isEqualTo(Math.round(0.95 * 250));
	}

	@Test
	void ignoresActivitiesOutsideWindow() {
		athlete = newAthlete("threshold-history-window@example.cc", 200);
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2025-01-01T07:00:00Z"), 400, 1200);
		Activity recent = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-15T07:00:00Z"), 250, 1200);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 6, 1));

		assertThat(candidate.activityId()).isEqualTo(recent.getId());
	}

	@Test
	void ignoresWrongSport() {
		athlete = newAthlete("threshold-history-sport@example.cc", 200);
		newPowerActivity(athlete, Sport.RUN, Instant.parse("2026-05-15T07:00:00Z"), 500, 1200); // not a bike ride

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 6, 1));

		assertThat(candidate).isNull();
	}

	@Test
	void excludesADuplicateMarkedActivity() {
		// Issue #498: a same-ride-twice duplicate shouldn't get a second shot at becoming a
		// threshold candidate the primary already represents - the stronger (250W) effort here
		// is marked as a duplicate, so the weaker (230W) one should win instead.
		athlete = newAthlete("threshold-history-dup@example.cc", 200);
		Activity primary = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-01T07:00:00Z"), 230, 1200);
		Activity duplicate = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-15T07:00:00Z"), 250, 1200);
		duplicate.setPrimaryActivity(primary);
		activityRepository.save(duplicate);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 6, 1));

		assertThat(candidate.activityId()).isEqualTo(primary.getId());
		assertThat(candidate.impliedValue()).isEqualTo(Math.round(0.95 * 230));
	}

	@Test
	void shortActivityDoesNotQualify() {
		athlete = newAthlete("threshold-history-short@example.cc", 200);
		// 10 minutes - shorter than the 20-minute FTP test window.
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-15T07:00:00Z"), 400, 600);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 6, 1));

		assertThat(candidate).isNull();
	}

	@Test
	void excludesOutlierViaSanityCheck() {
		athlete = newAthlete("threshold-history-outlier@example.cc", 200);
		// Implies ~401 (100%+ higher than 200, well past the default 30% sanity band) - treated
		// as implausible (e.g. corrupt power data).
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-15T07:00:00Z"), 422, 1200);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 6, 1));

		assertThat(candidate).isNull();
	}

	@Test
	void firstEverValueHasNoSanityCheck() {
		athlete = newAthlete("threshold-history-fresh@example.cc", null);
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-15T07:00:00Z"), 500, 1200);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 6, 1));

		assertThat(candidate).isNotNull(); // no reference yet - nothing to sanity-check against
		assertThat(candidate.impliedValue()).isEqualTo(Math.round(0.95 * 500));
	}

	@Test
	void sixtyMinDirectUsesRawSixtyMinutePowerNotTheTwentyMinuteMultiplier() {
		athlete = newAthlete("threshold-history-sixty-min@example.cc", 200);
		athlete.setFtpCalculationMethod(FtpCalculationMethod.SIXTY_MIN_DIRECT);
		athlete = userRepository.save(athlete);
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-15T07:00:00Z"), 240, 3600);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 6, 1));

		// The raw 60-min average (240), not 0.95 * 240 (228) - the TWENTY_MIN_TEST default's math.
		assertThat(candidate).isNotNull();
		assertThat(candidate.impliedValue()).isEqualTo(240);
	}

	@Test
	void sixtyMinDirectDoesNotQualifyFromA20MinuteEffort() {
		athlete = newAthlete("threshold-history-sixty-min-short@example.cc", 200);
		athlete.setFtpCalculationMethod(FtpCalculationMethod.SIXTY_MIN_DIRECT);
		athlete = userRepository.save(athlete);
		// Long enough for TWENTY_MIN_TEST, too short for a real 60-minute window.
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-15T07:00:00Z"), 240, 1200);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 6, 1));

		assertThat(candidate).isNull();
	}

	@Test
	void paceLowerIsBetter() {
		athlete = newAthlete("threshold-history-pace@example.cc", null);
		athlete.setThresholdPace("5:00");
		athlete = userRepository.save(athlete);
		newPaceActivity(athlete, Instant.parse("2026-05-01T07:00:00Z"), 280, 3600); // 4:40/km
		Activity faster = newPaceActivity(athlete, Instant.parse("2026-05-15T07:00:00Z"), 270, 3600); // 4:30/km

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.THRESHOLD_PACE, LocalDate.of(2026, 6, 1));

		assertThat(candidate.activityId()).isEqualTo(faster.getId());
		assertThat(candidate.impliedValue()).isCloseTo(270.0, org.assertj.core.data.Offset.offset(1.0));
	}

	@Test
	void criticalRunPowerIgnoresAMatchingActivityWithNoRealPowerDataAtAll() {
		// A real edge case, not hypothetical: under "native" preference, a Stryd-only file (no
		// native power meter at all) resolves to a powerSource that trivially *matches* the
		// preference (both NATIVE, since that's what governed the resolution at ingest), but
		// every sample is genuinely null - bestAverage treats a missing sample as 0W, not "no
		// data," so this must be caught before it reaches that, or a Stryd-only activity
		// ingested under "native" preference would imply an athlete has a 0W critical running
		// power instead of no candidate at all.
		athlete = newAthlete("threshold-history-no-real-power@example.cc", null);
		athlete.setRunningPowerSource(com.cadence.api.athletes.RunningPowerSource.NATIVE);
		athlete = userRepository.save(athlete);
		newPowerActivity(athlete, Sport.RUN, Instant.parse("2026-02-01T07:00:00Z"), (Integer) null, 3600,
				com.cadence.api.athletes.RunningPowerSource.NATIVE);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.CRITICAL_RUN_POWER, LocalDate.of(2026, 2, 15));

		assertThat(candidate).isNull();
	}

	@Test
	void criticalRunPowerIgnoresARunWhosePowerSamplesAreAllZero() {
		// Issue #626, the counterpart of the test above: the power channel isn't absent here, it
		// recorded 0 for every second, so the noneMatch(nonNull) guard passes it through and
		// bestAverage answers 0.0 - and with no criticalRunPower on the athlete yet,
		// withinSanityBand's "nothing to compare it to" passthrough lets that through too. That
		// combination is what filed a measured 0W as a real athlete's current critical running
		// power on staging, so it stays current for 3.5 months.
		athlete = newAthlete("threshold-history-all-zero-power-run@example.cc", null);
		newPowerActivity(athlete, Sport.RUN, Instant.parse("2026-02-01T07:00:00Z"), 0, 3600);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.CRITICAL_RUN_POWER, LocalDate.of(2026, 2, 15));

		assertThat(candidate).isNull();
	}

	@Test
	void ftpIgnoresARideWhosePowerSamplesAreAllZero() {
		// ftp has no all-blanks guard of its own at all, which is why the new check is on the
		// final value rather than on a sample pattern. ftp is null here deliberately - against a
		// set ftp a 0 would already fail the sanity band, so a non-null-ftp athlete would hide
		// the bug from this test.
		athlete = newAthlete("threshold-history-all-zero-power-ride@example.cc", null);
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-15T07:00:00Z"), 0, 1200);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 6, 1));

		assertThat(candidate).isNull();
	}

	@Test
	void ftpIgnoresARideWhosePowerSamplesAreAllZeroUnderSixtyMinDirect() {
		// The other ftp branch computes its own best average, so it needs the same guard - a
		// 60-minute-direct athlete would otherwise get a 0W ftp from a turbo ride that recorded 0
		// throughout, once the ride is long enough to fill the 60-minute window. ftp is null for
		// the same reason as in the test above.
		athlete = newAthlete("threshold-history-all-zero-power-ride-sixty-min@example.cc", null);
		athlete.setFtpCalculationMethod(FtpCalculationMethod.SIXTY_MIN_DIRECT);
		athlete = userRepository.save(athlete);
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-15T07:00:00Z"), 0, 3600);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 6, 1));

		assertThat(candidate).isNull();
	}

	@Test
	void candidateStatusesReportsAZeroPowerRunAsTooShort() {
		// The one visible side effect of the guard, pinned down: such an activity now classifies
		// as TOO_SHORT ("no qualifying effort computed either way") rather than as a computed
		// candidate worth 0W, so list_threshold_candidates stops showing a 0W "implies" line.
		athlete = newAthlete("threshold-history-all-zero-power-status@example.cc", null);
		newPowerActivity(athlete, Sport.RUN, Instant.parse("2026-02-01T07:00:00Z"), 0, 3600);

		List<ThresholdHistoryCalculator.CandidateStatusEntry> statuses = calculator.candidateStatuses(
				athlete, ThresholdField.CRITICAL_RUN_POWER, LocalDate.of(2026, 2, 1), LocalDate.of(2026, 2, 15));

		assertThat(statuses).hasSize(1);
		assertThat(statuses.get(0).status()).isEqualTo(ThresholdHistoryCalculator.CandidateStatus.TOO_SHORT);
		assertThat(statuses.get(0).impliedValue()).isNull();
	}

	@Test
	void currentWindowValueIgnoresAStoredZeroPaceAnchor() {
		// Issue #626 on the read side. A stored thresholdPace of "0:00" is as meaningless as a 0W
		// power and, pace being lower-is-better, actively harmful: the manual anchor added for
		// issue #484 is allowed to *suppress* later activities, so an anchor of 0 pins the
		// athlete's pace at nothing for as long as it stays in the window. This is the one way a
		// non-positive value can still reach a comparison now that impliedValueDetail is guarded -
		// thresholdPace is a String, so unlike the two power fields a 0 is storable.
		athlete = newAthlete("threshold-history-zero-pace-anchor@example.cc", null);
		newPaceEntry(athlete, "0:00", LocalDate.of(2026, 3, 1), LocalDate.of(2026, 3, 1), ThresholdHistoryKind.MANUAL);
		Activity real = newPaceActivity(athlete, Instant.parse("2026-06-10T07:00:00Z"), 300, 3600);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.THRESHOLD_PACE, LocalDate.of(2026, 6, 15));

		assertThat(candidate).isNotNull();
		assertThat(candidate.activityId()).isEqualTo(real.getId());
	}

	@Test
	void ftpExcludesAnActivityWhoseBikePowerSourceDisagreesWithPreference() {
		athlete = newAthlete("threshold-history-bike-power-mismatch@example.cc", 200);
		athlete.setBikePowerSource(com.cadence.api.athletes.BikePowerSource.PEDALS);
		athlete = userRepository.save(athlete);
		Activity activity = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-15T07:00:00Z"), 240, 1200);
		activity.setBikePowerSource(com.cadence.api.athletes.BikePowerSource.TRAINER);
		activityRepository.save(activity);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 6, 1));

		assertThat(candidate).isNull();
	}

	@Test
	void ftpIncludesAnActivityWhoseBikePowerSourceMatchesPreference() {
		athlete = newAthlete("threshold-history-bike-power-match@example.cc", 200);
		athlete.setBikePowerSource(com.cadence.api.athletes.BikePowerSource.PEDALS);
		athlete = userRepository.save(athlete);
		Activity activity = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-15T07:00:00Z"), 240, 1200);
		activity.setBikePowerSource(com.cadence.api.athletes.BikePowerSource.PEDALS);
		activityRepository.save(activity);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 6, 1));

		assertThat(candidate).isNotNull();
		assertThat(candidate.impliedValue()).isEqualTo(Math.round(0.95 * 240));
	}

	@Test
	void ftpIncludesAnUnattachedActivityRegardlessOfPreference() {
		// The common case: bikePowerSource is only ever set by an attach/swap (issue #503 phase
		// 1) - an activity that's never had a second source attached has a null bikePowerSource,
		// which must always match, or every FTP candidate would vanish the moment an athlete sets
		// a preference without ever actually attaching anything.
		athlete = newAthlete("threshold-history-bike-power-unattached@example.cc", 200);
		athlete.setBikePowerSource(com.cadence.api.athletes.BikePowerSource.PEDALS);
		athlete = userRepository.save(athlete);
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-15T07:00:00Z"), 240, 1200);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 6, 1));

		assertThat(candidate).isNotNull();
	}

	// --- currentWindowValue: manual anchor (issue #484) ---

	@Test
	void manualValueIsNotReplacedByALaterLowerActivity() {
		athlete = newAthlete("threshold-history-manual-not-replaced@example.cc", 255);
		newEntry(athlete, ThresholdField.FTP, null, 255, LocalDate.of(2026, 1, 1), ThresholdHistoryKind.MANUAL);
		// Implies ~220W - within the 30% sanity band around 255, but lower than it.
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-02-01T07:00:00Z"), 232, 1200);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 3, 1));

		assertThat(candidate).isNotNull();
		assertThat(candidate.activityId()).isNull();
		assertThat(candidate.impliedValue()).isEqualTo(255);
	}

	@Test
	void manualValueIsReplacedByALaterBetterActivity() {
		athlete = newAthlete("threshold-history-manual-replaced@example.cc", 255);
		newEntry(athlete, ThresholdField.FTP, null, 255, LocalDate.of(2026, 1, 1), ThresholdHistoryKind.MANUAL);
		Activity better = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-02-01T07:00:00Z"), 300, 1200);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 3, 1));

		assertThat(candidate.activityId()).isEqualTo(better.getId());
		assertThat(candidate.impliedValue()).isEqualTo(Math.round(0.95 * 300));
	}

	@Test
	void manualValueAgesOutOfWindowLikeAnyOtherEntry() {
		athlete = newAthlete("threshold-history-manual-ages-out@example.cc", 255);
		athlete.setThresholdWindowDays(30);
		athlete = userRepository.save(athlete);
		newEntry(athlete, ThresholdField.FTP, null, 255, LocalDate.of(2026, 1, 1), ThresholdHistoryKind.MANUAL);
		Activity lower = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-02-15T07:00:00Z"), 232, 1200);

		// More than 30 days after the manual entry - it's left the window, same as a measured one.
		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 3, 1));

		assertThat(candidate.activityId()).isEqualTo(lower.getId());
	}

	@Test
	void aMeasuredAnchorIsUnaffectedByTheManualAnchorFix() {
		// The anchor's own source activity is already in the activities scan and wins there on
		// its own - the manual-anchor candidate must not double-count or otherwise interfere.
		athlete = newAthlete("threshold-history-measured-anchor@example.cc", 200);
		Activity strong = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 270, 1200);
		newEntry(athlete, ThresholdField.FTP, strong, (int) Math.round(0.95 * 270), LocalDate.of(2026, 1, 1),
				ThresholdHistoryKind.MEASURED);
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-02-01T07:00:00Z"), 232, 1200);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 3, 1));

		assertThat(candidate.activityId()).isEqualTo(strong.getId());
	}

	// --- replayFullHistory ---

	@Test
	void replayBuildsLedgerOfChangesOverTime() {
		athlete = newAthlete("threshold-history-replay@example.cc", 200);
		Activity first = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 210, 1200);
		Activity second = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-02-01T07:00:00Z"), 230, 1200);

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries =
				calculator.replayFullHistory(athlete, ThresholdField.FTP);

		assertThat(entries).hasSize(2);
		assertThat(entries.get(0).activityId()).isEqualTo(first.getId());
		assertThat(entries.get(0).value()).isEqualTo(Math.round(0.95 * 210));
		assertThat(entries.get(1).activityId()).isEqualTo(second.getId());
		assertThat(entries.get(1).value()).isEqualTo(Math.round(0.95 * 230));
	}

	@Test
	void candidateStatusesExcludesADuplicateMarkedActivity() {
		// Issue #498: a same-ride-twice duplicate shouldn't appear at all - not even as a
		// classified (QUALIFIED/REJECTED_SANITY) row, since it's not a real second effort.
		athlete = newAthlete("threshold-history-statuses-dup@example.cc", 200);
		Activity primary = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 230, 1200);
		Activity duplicate = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 230, 1200);
		duplicate.setPrimaryActivity(primary);
		activityRepository.save(duplicate);

		List<ThresholdHistoryCalculator.CandidateStatusEntry> statuses =
				calculator.candidateStatuses(athlete, ThresholdField.FTP, LocalDate.of(2026, 1, 1), LocalDate.of(2026, 1, 31));

		assertThat(statuses).extracting(ThresholdHistoryCalculator.CandidateStatusEntry::activityId)
				.containsExactly(primary.getId());
	}

	@Test
	void replayExcludesADuplicateMarkedActivity() {
		// Issue #498: the stronger (260W) effort is marked as a duplicate of the weaker (220W)
		// one - the replay must never let it contribute a ledger entry at all.
		athlete = newAthlete("threshold-history-replay-dup@example.cc", 200);
		Activity primary = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 220, 1200);
		Activity duplicate = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 260, 1200);
		duplicate.setPrimaryActivity(primary);
		activityRepository.save(duplicate);

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries =
				calculator.replayFullHistory(athlete, ThresholdField.FTP);

		assertThat(entries).extracting(ThresholdHistoryCalculator.ThresholdHistoryEntry::activityId)
				.containsExactly(primary.getId());
		assertThat(entries.get(0).value()).isEqualTo(Math.round(0.95 * 220));
	}

	@Test
	void replayDropsValueWhenSourceAgesOut() {
		athlete = newAthlete("threshold-history-ages-out@example.cc", 200);
		Activity strong = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 250, 1200);
		// >112 days later - the earlier ride has aged out of the window by the time this weaker
		// (but still plausible) one is processed, so it becomes the new, lower current value.
		Activity weak = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-08-01T07:00:00Z"), 220, 1200);

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries =
				calculator.replayFullHistory(athlete, ThresholdField.FTP);

		assertThat(entries).hasSize(2);
		assertThat(entries.get(0).activityId()).isEqualTo(strong.getId());
		assertThat(entries.get(1).activityId()).isEqualTo(weak.getId());
		assertThat(entries.get(1).value()).isLessThan(entries.get(0).value());
		// weak wins on its own processing pass here - currentFrom and effectiveFrom coincide.
		assertThat(entries.get(1).currentFrom()).isEqualTo(entries.get(1).effectiveFrom());
	}

	@Test
	void replayCurrentFromLagsEffectiveFromWhenAWorseRowOnlyWinsLater() {
		// The exact real-world scenario this field exists for: a worse-but-still-qualifying ride
		// sits dormant in the window behind a better one, then only becomes current once a THIRD,
		// unrelated, later activity's own processing pass notices the better one has aged out -
		// currentFrom must be stamped with that third activity's date, not the winner's own.
		athlete = newAthlete("threshold-history-cascading-expiry@example.cc", 200);
		Activity better = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 250, 1200);
		Activity worse = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-09T07:00:00Z"), 220, 1200);
		// >112 days after `better` (2026-01-01), but still within 112 days of `worse`
		// (2026-01-09) - and too short (600s < the 1200s FTP test window) to contribute its own
		// candidacy, so it's purely the trigger, not itself a candidate.
		Activity trigger = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-04-25T07:00:00Z"), 999, 600);

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries =
				calculator.replayFullHistory(athlete, ThresholdField.FTP);

		assertThat(entries).extracting(ThresholdHistoryCalculator.ThresholdHistoryEntry::activityId)
				.containsExactly(better.getId(), worse.getId());
		assertThat(entries.get(1).effectiveFrom()).isEqualTo(worse.getStartDate().atZone(java.time.ZoneOffset.UTC).toLocalDate());
		assertThat(entries.get(1).currentFrom()).isEqualTo(trigger.getStartDate().atZone(java.time.ZoneOffset.UTC).toLocalDate());
		assertThat(entries.get(1).effectiveFrom()).isNotEqualTo(entries.get(1).currentFrom());
	}

	@Test
	void replayExcludesOutlierFromLedger() {
		athlete = newAthlete("threshold-history-replay-outlier@example.cc", 200);
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 210, 1200);
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-15T07:00:00Z"), 500, 1200); // implausible spike

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries =
				calculator.replayFullHistory(athlete, ThresholdField.FTP);

		assertThat(entries).hasSize(1); // the spike never enters the ledger
	}

	@Test
	void replayGradualImprovementNotBlockedByCumulativeSanityCheck() {
		// Each step is a plausible jump from the *previous* step, but the total change across
		// all steps (200 -> 285, +42.5%) would fail a naive "vs. the original value" sanity check
		// - checking each candidate against the running reference (not the very first value)
		// must not block genuine, gradual improvement like this.
		athlete = newAthlete("threshold-history-gradual@example.cc", 200);
		Instant startDate = Instant.parse("2026-01-01T07:00:00Z");
		int[] powers = {210, 240, 270, 300};
		for (int i = 0; i < powers.length; i++) {
			newPowerActivity(athlete, Sport.BIKE, startDate.plusSeconds(30L * i * 86400), powers[i], 1200);
		}

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries =
				calculator.replayFullHistory(athlete, ThresholdField.FTP);

		assertThat(entries).hasSize(powers.length);
		assertThat(entries.get(entries.size() - 1).value()).isEqualTo(Math.round(0.95 * powers[powers.length - 1]));
	}

	@Test
	void replayNeverLeadsWithAZeroWattRun() {
		// Issue #626 through the rebuild path rather than the live window - this is how the
		// staging row was actually written, by a full history rebuild on 2026-08-28. Before the
		// guard the 0W run took the ledger first and then disabled the sanity band for the
		// genuine effort behind it as well, since a reference of 0 counts as "no reference".
		athlete = newAthlete("threshold-history-replay-zero-power-run@example.cc", null);
		newPowerActivity(athlete, Sport.RUN, Instant.parse("2026-01-01T07:00:00Z"), 0, 3600);
		Activity real = newPowerActivity(athlete, Sport.RUN, Instant.parse("2026-01-20T07:00:00Z"), 250, 3600);

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries =
				calculator.replayFullHistory(athlete, ThresholdField.CRITICAL_RUN_POWER);

		assertThat(entries).extracting(ThresholdHistoryCalculator.ThresholdHistoryEntry::activityId)
				.containsExactly(real.getId());
		assertThat(entries.get(0).value()).isEqualTo(250);
	}

	@Test
	void replayNeverLeadsWithAZeroWattRide() {
		athlete = newAthlete("threshold-history-replay-zero-power-ride@example.cc", null);
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 0, 1200);
		Activity real = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-20T07:00:00Z"), 250, 1200);

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries =
				calculator.replayFullHistory(athlete, ThresholdField.FTP);

		assertThat(entries).extracting(ThresholdHistoryCalculator.ThresholdHistoryEntry::activityId)
				.containsExactly(real.getId());
		assertThat(entries.get(0).value()).isEqualTo(Math.round(0.95 * 250));
	}

	@Test
	void replayNeverLetsAStoredZeroPacePinTheCurrentPace() {
		athlete = newAthlete("threshold-history-replay-zero-pace-anchor@example.cc", null);
		newPaceEntry(athlete, "0:00", LocalDate.of(2026, 3, 1), LocalDate.of(2026, 3, 1), ThresholdHistoryKind.MANUAL);
		Activity real = newPaceActivity(athlete, Instant.parse("2026-06-10T07:00:00Z"), 300, 3600);

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries =
				calculator.replayFullHistory(athlete, ThresholdField.THRESHOLD_PACE);

		// Without the seedValue guard the anchor above is merged into the window at the same
		// pass as the real effort, stays its front (nothing beats 0 when lower is better), and
		// carries no activityId - so the replay records nothing at all.
		assertThat(entries).extracting(ThresholdHistoryCalculator.ThresholdHistoryEntry::activityId)
				.containsExactly(real.getId());
	}

	// --- replayFullHistory: correction-only row as sanity reference (issue #494) ---

	@Test
	void replayAcceptsALaterActivityUsingACorrectionOnlyRowAsSanityReference() {
		// The #494 motivating case: a sensor-spike reading (400W -> 380 FTP) becomes the window's
		// own reference, then a backdated correction-only row fixes the real value down to 220 -
		// a later, genuinely plausible ride (implies 230) would fail the sanity band against the
		// spike (39.5% off) but passes against the correction (4.5% off), and must now qualify.
		athlete = newAthlete("threshold-history-494-accept@example.cc", 200);
		Activity spike = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 400, 1200);
		newCorrectionOnlyRow(athlete, ThresholdField.FTP, 220, LocalDate.of(2026, 1, 5));
		Activity probe = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-10T07:00:00Z"), 242, 1200); // implies 230
		// >112 days after the spike (so it ages out of the window) but still within 112 days of
		// probe - too short to be a candidate itself, purely the trigger that reveals the window.
		Instant triggerDate = Instant.parse("2026-01-01T07:00:00Z").plusSeconds(113L * 86400);
		newPowerActivity(athlete, Sport.BIKE, triggerDate, 999, 600);

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries =
				calculator.replayFullHistory(athlete, ThresholdField.FTP);

		assertThat(entries).hasSize(2);
		assertThat(entries.get(0).activityId()).isEqualTo(spike.getId());
		assertThat(entries.get(1).activityId()).isEqualTo(probe.getId());
		assertThat(entries.get(1).value()).isEqualTo(230);
		assertThat(entries.get(1).effectiveFrom()).isEqualTo(LocalDate.of(2026, 1, 10));
		assertThat(entries.get(1).currentFrom()).isEqualTo(triggerDate.atZone(ZoneOffset.UTC).toLocalDate());
	}

	@Test
	void replayRejectsALaterActivityUsingACorrectionOnlyRowAsSanityReference() {
		// The mirror case: a ride plausible against the stale spike (380) but implausible against
		// the correction (220) must now be rejected, even though it would have qualified before
		// the correction-only row existed - and the window-max/#484 guarantee is untouched: the
		// correction itself never enters entries or the window.
		athlete = newAthlete("threshold-history-494-reject@example.cc", 200);
		Activity spike = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 400, 1200);
		newCorrectionOnlyRow(athlete, ThresholdField.FTP, 220, LocalDate.of(2026, 1, 5));
		Activity rejected = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-10T07:00:00Z"), 368, 1200); // implies 350
		Instant triggerDate = Instant.parse("2026-01-01T07:00:00Z").plusSeconds(113L * 86400);
		newPowerActivity(athlete, Sport.BIKE, triggerDate, 999, 600);

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries =
				calculator.replayFullHistory(athlete, ThresholdField.FTP);

		assertThat(entries).hasSize(1); // only the spike - rejected never enters the ledger
		assertThat(entries.get(0).activityId()).isEqualTo(spike.getId());
		assertThat(entries).noneMatch(e -> e.activityId().equals(rejected.getId()));
	}

	@Test
	void replayKeepsTheCorrectionOnlySanityReferenceAfterTheWindowEmpties() {
		// Risk 1: the window emptying (currentValue -> null) must not reset the sanity reference
		// to null too, or withinSanityBand's "no reference yet" passthrough would silently accept
		// anything until the next window-max arrives.
		athlete = newAthlete("threshold-history-494-sticky@example.cc", 200);
		athlete.setThresholdWindowDays(10);
		Activity first = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 242, 1200); // implies 230
		newCorrectionOnlyRow(athlete, ThresholdField.FTP, 220, LocalDate.of(2026, 1, 3));
		// >10 days after `first` - the window empties here (no qualifying candidate survives).
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-15T07:00:00Z"), 999, 600);
		// If the reference had reset to null, this (implies 600 - wildly implausible against the
		// 220 correction) would wrongly qualify and become the new current value.
		Activity rejected = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-16T07:00:00Z"), 632, 1200);

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries =
				calculator.replayFullHistory(athlete, ThresholdField.FTP);

		assertThat(entries).hasSize(1);
		assertThat(entries.get(0).activityId()).isEqualTo(first.getId());
		assertThat(entries).noneMatch(e -> e.activityId().equals(rejected.getId()));
	}

	// --- replayFrom (issue #545) ---

	private ThresholdHistory persistRow(User owner, ThresholdField field, Activity source, int power,
			LocalDate effectiveFrom, LocalDate currentFrom) {
		ThresholdHistory entry = new ThresholdHistory();
		entry.setAthlete(owner);
		entry.setField(field);
		entry.setValueNumeric((int) Math.round(0.95 * power)); // same implied-FTP math as the replay
		entry.setSourceActivity(source);
		entry.setEffectiveFrom(effectiveFrom);
		entry.setCurrentFrom(currentFrom);
		entry.setReplayAnchor(currentFrom.equals(effectiveFrom));
		entry.setKind(ThresholdHistoryKind.MEASURED);
		return thresholdHistoryRepository.save(entry);
	}

	private static List<ThresholdHistoryCalculator.ThresholdHistoryEntry> tailFrom(
			List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries, LocalDate fromDate) {
		return entries.stream().filter(e -> !e.currentFrom().isBefore(fromDate)).toList();
	}

	@Test
	void replayFromIgnoresAStoredZeroPaceAnchor() {
		// The tail rebuild is the path that reads the ledger back as seeding state, so it gets
		// the same rule: a stored 0 seeds neither the window nor the sanity reference.
		athlete = newAthlete("threshold-history-replay-from-zero-pace-anchor@example.cc", null);
		newPaceEntry(athlete, "0:00", LocalDate.of(2026, 3, 1), LocalDate.of(2026, 3, 1), ThresholdHistoryKind.MANUAL);
		Activity real = newPaceActivity(athlete, Instant.parse("2026-06-10T07:00:00Z"), 300, 3600);

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries =
				calculator.replayFrom(athlete, ThresholdField.THRESHOLD_PACE, LocalDate.of(2026, 6, 1));

		assertThat(entries).extracting(ThresholdHistoryCalculator.ThresholdHistoryEntry::activityId)
				.containsExactly(real.getId());
	}

	@Test
	void replayFromChecksPreScanCandidatesAgainstTheSeededReferenceNotJustTheAnchor() {
		// The seed-boundary case an anchor-only seed gets wrong: Y (300W) is the true moving
		// reference when C (245W) arrives, but Y is older than fromDate - windowDays and so
		// invisible to a seed that only knows the latest row (A, 280W). Against A's value C
		// would pass the band (12.5%); against Y's it fails (18.3%) - and a full replay rejects
		// it, so replayFrom must too (otherwise C later emits a ledger row the full replay
		// never writes).
		athlete = newAthlete("threshold-history-from-seedref@example.cc", 200);
		athlete.setThresholdWindowDays(10);
		athlete.setThresholdSanityPct(15);
		Activity y = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-17T07:00:00Z"), 300, 1200);
		Activity a = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-23T07:00:00Z"), 280, 1200);
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-26T07:00:00Z"), 245, 1200); // C - borderline
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-28T07:00:00Z"), 999, 600); // too short
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-02-03T07:00:00Z"), 999, 600); // too short

		LocalDate fromDate = LocalDate.of(2026, 1, 30);
		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> full = calculator.replayFullHistory(athlete, ThresholdField.FTP);
		assertThat(full).hasSize(2); // Y on its own date, A when Y ages out (Jan 28)
		assertThat(full.get(1).currentFrom()).isEqualTo(LocalDate.of(2026, 1, 28));

		// The pre-change ledger state: both rows exist with currentFrom before fromDate.
		persistRow(athlete, ThresholdField.FTP, y, 300, LocalDate.of(2026, 1, 17), LocalDate.of(2026, 1, 17));
		persistRow(athlete, ThresholdField.FTP, a, 280, LocalDate.of(2026, 1, 23), LocalDate.of(2026, 1, 28));

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> from =
				calculator.replayFrom(athlete, ThresholdField.FTP, fromDate);

		assertThat(from).isEqualTo(tailFrom(full, fromDate)); // empty - C was rejected in both
	}

	@Test
	void replayFromEmitsACascadingExpiryRowAcrossTheBoundary() {
		// B (240W) never became current before fromDate, so it has no ledger row of its own -
		// a seed built from rows alone can't know it exists. It must still be re-derived by the
		// scan and emit its row (effectiveFrom before fromDate, currentFrom after) when A ages
		// out during the tail.
		athlete = newAthlete("threshold-history-from-cascade@example.cc", 200);
		athlete.setThresholdWindowDays(10);
		Activity a = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 250, 1200);
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-03T07:00:00Z"), 240, 1200); // B - shadowed
		// Jan 12, not Jan 13: with a 10-day window B (Jan 3) ages out ON Jan 13 (the cutoff is
		// strict), so the trigger must land one day earlier for B to still be in the window.
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-12T07:00:00Z"), 999, 600); // too-short trigger

		LocalDate fromDate = LocalDate.of(2026, 1, 5);
		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> full = calculator.replayFullHistory(athlete, ThresholdField.FTP);
		assertThat(full).hasSize(2);
		assertThat(full.get(1).effectiveFrom()).isEqualTo(LocalDate.of(2026, 1, 3));
		assertThat(full.get(1).currentFrom()).isEqualTo(LocalDate.of(2026, 1, 12));

		// The pre-change ledger state: only A's row exists.
		persistRow(athlete, ThresholdField.FTP, a, 250, LocalDate.of(2026, 1, 1), LocalDate.of(2026, 1, 1));

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> from =
				calculator.replayFrom(athlete, ThresholdField.FTP, fromDate);

		assertThat(from).isEqualTo(tailFrom(full, fromDate)); // exactly B's cross-boundary row
		assertThat(from).hasSize(1);
	}

	// --- replayFrom: seeding the correction-only sanity reference (issue #494) ---

	// Issue #744. Stub only the implied values so these comparisons exercise the real ledger and scan.
	private record DayValue(int day, int value) {}

	private void compareReplays(String label, Map<Integer, Integer> rides, List<DayValue> manual,
			List<DayValue> corrections, int... offsets) {
		User owner = newAthlete("threshold-744-" + label + "@example.cc", null);
		owner.setThresholdWindowDays(14);
		LocalDate base = LocalDate.of(2026, 1, 1);
		Map<String, Activity> activities = new HashMap<>();
		Map<String, Integer> values = new HashMap<>();
		rides.forEach((day, value) -> {
			Instant start = base.plusDays(day).atStartOfDay(ZoneOffset.UTC).toInstant();
			Activity ride = newPowerActivity(owner, Sport.BIKE, start, 0, 0);
			activities.put(ride.getId(), ride);
			values.put(ride.getId(), value);
		});
		for (DayValue row : manual) {
			newEntry(owner, ThresholdField.FTP, null, row.value(), base.plusDays(row.day()), ThresholdHistoryKind.MANUAL);
		}
		for (DayValue row : corrections) {
			newCorrectionOnlyRow(owner, ThresholdField.FTP, row.value(), base.plusDays(row.day()));
		}
		var replay = spy(calculator);
		doAnswer(call -> {
			Activity ride = call.getArgument(0);
			int value = values.get(ride.getId());
			return new ThresholdHistoryCalculator.ImpliedValueDetail("20min", value, value);
		}).when(replay).impliedValueDetail(any(), any(), any(), any());
		var full = replay.replayFullHistory(owner, ThresholdField.FTP);
		for (var entry : full) {
			var row = newEntry(owner, ThresholdField.FTP, activities.get(entry.activityId()), (int) entry.value(),
					entry.effectiveFrom(), ThresholdHistoryKind.MEASURED);
			row.setCurrentFrom(entry.currentFrom());
			row.setReplayAnchor(entry.currentFrom().equals(entry.effectiveFrom()));
			thresholdHistoryRepository.save(row);
		}
		for (int offset : offsets) {
			LocalDate start = base.plusDays(offset);
			assertThat(replay.replayFrom(owner, ThresholdField.FTP, start))
					.as("%s from day %d", label, offset).isEqualTo(tailFrom(full, start));
		}
	}

	@Test
	void measuredPromotionScreensFirstEffortInEitherOrder() {
		athlete = newAthlete("measured-order-786@example.cc", 311);
		LocalDate day = LocalDate.of(2026, 1, 1);
		newEntry(athlete, ThresholdField.FTP, null, 311, day, ThresholdHistoryKind.MANUAL);
		Instant first = Instant.parse("2026-01-01T07:00:00Z");
		Activity older = newPowerActivity(athlete, Sport.BIKE, first.plusSeconds(61 * 86400L), 229, 1200);
		Instant start = first.plusSeconds(119 * 86400L);
		LocalDate promoted = day.plusDays(119);
		Activity probe = newPowerActivity(athlete, Sport.BIKE, start, 303, 1200); // 288 W
		Activity shortRide = newPowerActivity(athlete, Sport.BIKE, start.minusSeconds(1), 100, 60);
		for (int offset : List.of(-1, 1)) {
			shortRide.setStartDate(start.plusSeconds(offset));
			activityRepository.save(shortRide);
			var full = calculator.replayFullHistory(athlete, ThresholdField.FTP);
			assertThat(full).containsExactly(new ThresholdHistoryCalculator.ThresholdHistoryEntry(
					ThresholdField.FTP, 218, older.getId(), day.plusDays(61), promoted));
			assertThat(calculator.replayFrom(athlete, ThresholdField.FTP, promoted)).isEqualTo(full);
		}

		// A correction on the promotion date governs the probe without erasing the promotion.
		newCorrectionOnlyRow(athlete, ThresholdField.FTP, 260, promoted);
		var corrected = calculator.replayFullHistory(athlete, ThresholdField.FTP);
		assertThat(corrected).extracting(ThresholdHistoryCalculator.ThresholdHistoryEntry::activityId)
				.containsExactly(older.getId(), probe.getId());
		assertThat(calculator.replayFrom(athlete, ThresholdField.FTP, promoted)).isEqualTo(corrected);
	}

	@Test
	void manualWinnerReplacesExpiredPromotedRideAsSanityReference() {
		athlete = newAthlete("manual-expiry-784@example.cc", 240);
		LocalDate day = LocalDate.of(2026, 1, 1);
		Instant start = Instant.parse("2026-01-01T07:00:00Z");
		Activity first = newPowerActivity(athlete, Sport.BIKE, start, 337, 1200); // 320 W
		Activity second = newPowerActivity(athlete, Sport.BIKE, start.plusSeconds(10 * 86400L), 316, 1200); // 300 W
		newEntry(athlete, ThresholdField.FTP, null, 240, day.plusDays(50), ThresholdHistoryKind.MANUAL);
		// The short rides reveal the 300 W ride, then the older 240 W manual edit.
		for (int offset : List.of(113, 123)) {
			newPowerActivity(athlete, Sport.BIKE, start.plusSeconds(offset * 86400L), 100, 60);
		}
		// 386 W passes against 300 W but must fail against 240 W.
		newPowerActivity(athlete, Sport.BIKE, start.plusSeconds(124 * 86400L), 406, 1200);

		var full = calculator.replayFullHistory(athlete, ThresholdField.FTP);
		LocalDate promoted = day.plusDays(113);
		assertThat(full).extracting(ThresholdHistoryCalculator.ThresholdHistoryEntry::activityId)
				.containsExactly(first.getId(), second.getId());
		assertThat(full.get(1).currentFrom()).isEqualTo(promoted);
		assertThat(calculator.replayFrom(athlete, ThresholdField.FTP, promoted)).isEqualTo(tailFrom(full, promoted));
	}

	@Test
	void manualWinnerScreensFirstEffortRegardlessOfShortRideOrder() {
		athlete = newAthlete("manual-order-784@example.cc", 200);
		LocalDate day = LocalDate.of(2026, 1, 1);
		newEntry(athlete, ThresholdField.FTP, null, 200, day, ThresholdHistoryKind.MANUAL);
		Instant start = Instant.parse("2026-01-03T07:00:00Z");
		Activity spike = newPowerActivity(athlete, Sport.BIKE, start, 500, 1200);
		Activity shortRide = newPowerActivity(athlete, Sport.BIKE, start.minusSeconds(1), 200, 60);
		for (int offset : List.of(-1, 1)) {
			shortRide.setStartDate(start.plusSeconds(offset));
			activityRepository.save(shortRide);
			assertThat(calculator.replayFullHistory(athlete, ThresholdField.FTP)).isEmpty();
			assertThat(calculator.replayFrom(athlete, ThresholdField.FTP, day.plusDays(2))).isEmpty();
		}

		// A newer correction still governs even if a short ride reveals the manual winner first.
		newCorrectionOnlyRow(athlete, ThresholdField.FTP, 400, day.plusDays(1));
		shortRide.setStartDate(start.minusSeconds(1));
		activityRepository.save(shortRide);
		assertThat(calculator.replayFullHistory(athlete, ThresholdField.FTP))
				.extracting(ThresholdHistoryCalculator.ThresholdHistoryEntry::activityId).containsExactly(spike.getId());
	}

	@Test
	void replayFromLosingManualValue() {
		compareReplays("manual", Map.of(21, 249, 37, 268, 40, 290), List.of(new DayValue(22, 184)), List.of(), 40);
	}

	@Test
	void replayFromUnrecordedTie() {
		compareReplays("tie", Map.of(4, 270, 14, 270, 24, 260, 34, 100), List.of(), List.of(), 32);
	}

	@Test
	void replayFromExpiryOnFirstScannedDay() {
		compareReplays("expiry", Map.of(11, 247, 16, 231, 26, 100, 27, 169, 40, 100), List.of(), List.of(), 40);
	}

	@Test
	void replayFromFixedHistories() {
		for (boolean ties : List.of(false, true)) {
			for (int seed = 1; seed <= 16; seed++) {
				Random random = new Random(seed);
				var days = new ArrayList<>(IntStream.range(0, 60).boxed().toList());
				var pool = new ArrayList<>(IntStream.range(150, 300).boxed().toList());
				Collections.shuffle(days, random);
				Collections.shuffle(pool, random);
				java.util.function.IntSupplier value = () -> ties ? 150 + 10 * random.nextInt(15) : pool.removeLast();
				Map<Integer, Integer> rides = new HashMap<>();
				for (int day : days.subList(0, 22)) {
					rides.put(day, value.getAsInt());
				}
				List<DayValue> manual = new ArrayList<>();
				List<DayValue> corrections = new ArrayList<>();
				if (seed % 2 == 1) {
					for (int i = 0; i < 3; i++) {
						manual.add(new DayValue(random.nextInt(45), value.getAsInt()));
					}
				}
				if (seed % 4 >= 2) {
					for (int i = 0; i < 2; i++) {
						corrections.add(new DayValue(random.nextInt(45), value.getAsInt()));
					}
				}
				compareReplays("fixed-" + ties + "-" + seed, rides, manual, corrections, 25, 32, 40, 48);
			}
		}
	}

	@Test
	void replayFromKeepsALaterMeasuredSeedWhenAManualWinnerExpires() {
		athlete = newAthlete("threshold-history-739-manual@example.cc", null);
		athlete.setThresholdWindowDays(14);
		Activity first = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 263, 1200);
		persistRow(athlete, ThresholdField.FTP, first, 263, LocalDate.of(2026, 1, 1), LocalDate.of(2026, 1, 1));
		newEntry(athlete, ThresholdField.FTP, null, 270, LocalDate.of(2026, 1, 3), ThresholdHistoryKind.MANUAL);
		Activity later = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-05T07:00:00Z"), 274, 1200);
		// The 260 W ride becomes current only when the older 270 W manual row expires.
		persistRow(athlete, ThresholdField.FTP, later, 274, LocalDate.of(2026, 1, 5), LocalDate.of(2026, 1, 17));
		newCorrectionOnlyRow(athlete, ThresholdField.FTP, 200, LocalDate.of(2026, 1, 10));
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-11T07:00:00Z"), 100, 1);
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-17T07:00:00Z"), 100, 1);
		LocalDate fromDate = LocalDate.of(2026, 1, 25);
		Activity probe = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-25T07:00:00Z"), 326, 1200);

		var full = calculator.replayFullHistory(athlete, ThresholdField.FTP);
		assertThat(full).extracting(ThresholdHistoryCalculator.ThresholdHistoryEntry::activityId)
				.containsExactly(first.getId(), later.getId(), probe.getId());
		assertThat(full.get(1).currentFrom()).isEqualTo(LocalDate.of(2026, 1, 17));
		assertThat(calculator.replayFrom(athlete, ThresholdField.FTP, fromDate)).isEqualTo(tailFrom(full, fromDate));
	}

	@Test
	void replayFromPreservesCorrectionWhenAWeakerSeedExpires() {
		athlete = newAthlete("threshold-history-739@example.cc", null);
		athlete.setThresholdWindowDays(14);
		Activity first = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 263, 1200);
		Activity best = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-05T07:00:00Z"), 274, 1200);
		persistRow(athlete, ThresholdField.FTP, first, 263, LocalDate.of(2026, 1, 1), LocalDate.of(2026, 1, 1));
		persistRow(athlete, ThresholdField.FTP, best, 274, LocalDate.of(2026, 1, 5), LocalDate.of(2026, 1, 5));
		newCorrectionOnlyRow(athlete, ThresholdField.FTP, 200, LocalDate.of(2026, 1, 10));
		// Both seeds are live on day 11. Expiring 250 W on day 15 cannot change the 260 W winner.
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-11T07:00:00Z"), 100, 1);
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-15T07:00:00Z"), 100, 1);
		LocalDate fromDate = LocalDate.of(2026, 1, 25);
		Activity probe = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-25T07:00:00Z"), 189, 1200);

		var tail = tailFrom(calculator.replayFullHistory(athlete, ThresholdField.FTP), fromDate);
		assertThat(tail).singleElement().satisfies(entry -> {
			assertThat(entry.activityId()).isEqualTo(probe.getId());
			assertThat(entry.value()).isEqualTo(180.0);
		});
		assertThat(calculator.replayFrom(athlete, ThresholdField.FTP, fromDate)).isEqualTo(tail);
	}

	@Test
	void replayFromSeedsTheSanityReferenceFromACorrectionOnlyRowMoreRecentThanTheLastRealChange() {
		// Both the real change (S, 380) and the correction (220) land before scanStart, so this
		// exercises the new seeding comparison itself, not just the live per-activity merge - the
		// correction is the more recent of the two, so it alone must govern the probe's
		// qualification. A naive seed (falling back to the then-empty window, i.e. no reference
		// at all) would wrongly accept the probe regardless of its value - this wouldn't.
		athlete = newAthlete("threshold-history-494-from-correction-wins@example.cc", 200);
		athlete.setThresholdWindowDays(10);
		Activity s = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 400, 1200);
		persistRow(athlete, ThresholdField.FTP, s, 400, LocalDate.of(2026, 1, 1), LocalDate.of(2026, 1, 1));
		newCorrectionOnlyRow(athlete, ThresholdField.FTP, 220, LocalDate.of(2026, 1, 10));
		LocalDate fromDate = LocalDate.of(2026, 1, 30);
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-30T07:00:00Z"), 632, 1200); // implies 600 - rejected

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> from =
				calculator.replayFrom(athlete, ThresholdField.FTP, fromDate);

		assertThat(from).isEmpty();
	}

	@Test
	void replayFromSeedsTheSanityReferenceFromARealChangeMoreRecentThanAStaleCorrection() {
		// The mirror seeding case: the correction (220) is the *stale* one here, predating a real
		// change (S2, 380) that's since superseded it - both before scanStart. The probe must be
		// checked against S2's 380, not the stale correction, and not against the window's own
		// current value either (S2 has aged out of the window itself by the probe's date, but the
		// sanity reference must stay sticky on S2's value regardless - see the Risk 1 guard this
		// mirrors at the seed boundary).
		athlete = newAthlete("threshold-history-494-from-real-change-wins@example.cc", 200);
		newCorrectionOnlyRow(athlete, ThresholdField.FTP, 220, LocalDate.of(2026, 1, 1));
		Activity s2 = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-10T07:00:00Z"), 400, 1200);
		persistRow(athlete, ThresholdField.FTP, s2, 400, LocalDate.of(2026, 1, 10), LocalDate.of(2026, 1, 10));
		LocalDate fromDate = LocalDate.of(2026, 6, 1);
		Activity probe = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-06-01T07:00:00Z"), 474, 1200); // implies 450

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> from =
				calculator.replayFrom(athlete, ThresholdField.FTP, fromDate);

		assertThat(from).hasSize(1);
		assertThat(from.get(0).activityId()).isEqualTo(probe.getId());
		assertThat(from.get(0).value()).isEqualTo(450);
		assertThat(from.get(0).effectiveFrom()).isEqualTo(fromDate);
		assertThat(from.get(0).currentFrom()).isEqualTo(fromDate);
	}

	@Test
	void replayFromSeedingSkipsALeftoverDecayedRowFromASinceDisabledDecayPeriod() {
		// A DECAYED row is never a real window-max event this (purely windowed-max, decay-
		// unaware) replay would ever have produced itself - it's only ever written by
		// ThresholdDecayRecomputeService, for an athlete who had thresholdDecayEnabled at the
		// time. If the athlete later disables decay, that leftover row must not get picked up
		// as the seed's "last real change" just because correctionOnly=false and it's more
		// recent than the true last real (measured/manual) row - it would seed a wildly wrong
		// reference.
		athlete = newAthlete("threshold-history-494-skips-decayed@example.cc", 200);
		athlete.setThresholdWindowDays(10);
		Activity real = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 400, 1200);
		persistRow(athlete, ThresholdField.FTP, real, 400, LocalDate.of(2026, 1, 1), LocalDate.of(2026, 1, 1));
		newEntry(athlete, ThresholdField.FTP, null, 50, LocalDate.of(2026, 1, 5), ThresholdHistoryKind.DECAYED);
		Activity probe = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-20T07:00:00Z"), 368, 1200); // implies 350

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> from =
				calculator.replayFrom(athlete, ThresholdField.FTP, LocalDate.of(2026, 1, 20));

		// Correctly seeded from the real row's 380 (7.9% off, within the 30% default band) - a
		// seed wrongly picking up the DECAYED row's 50 would reject this (600% off) instead.
		assertThat(from).hasSize(1);
		assertThat(from.get(0).activityId()).isEqualTo(probe.getId());
		assertThat(from.get(0).value()).isEqualTo(350);
	}

	// --- Issue #631: corroborated upward outliers escape a junk-low sanity reference ---

	@Test
	void replayEscapesAJunkLowSeedOnceEffortsCorroborate() {
		// The staging case: an easy spin seeds FTP at 59 W, and every real ride after it was
		// more than 30% higher, so the band rejected them all forever.
		athlete = newAthlete("threshold-history-631-escape@example.cc", null);
		Activity junk = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 62, 1200); // 59
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-03-01T07:00:00Z"), 200, 1200); // 190, nothing agrees yet
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-03-10T07:00:00Z"), 210, 1200); // 200, one agrees
		Activity third = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-03-20T07:00:00Z"), 220, 1200); // 209, two agree
		Activity test = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-04-01T07:00:00Z"), 260, 1200); // 247, in band of 209

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries =
				calculator.replayFullHistory(athlete, ThresholdField.FTP);

		assertThat(entries).extracting(ThresholdHistoryCalculator.ThresholdHistoryEntry::activityId)
				.containsExactly(junk.getId(), third.getId(), test.getId());
		assertThat(entries.get(1).value()).isEqualTo(209);
		assertThat(entries.get(2).value()).isEqualTo(247);
	}

	@Test
	void replayStillRejectsASpikeOnlyOneOtherEffortAgreesWith() {
		// Default 112-day window, so nothing here depends on an earlier spike ageing out.
		athlete = newAthlete("threshold-history-631-spike@example.cc", null);
		Activity real = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-01T07:00:00Z"), 210, 1200); // 200
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-05T07:00:00Z"), 420, 1200); // 399
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-07T07:00:00Z"), 420, 1200); // one agrees

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries =
				calculator.replayFullHistory(athlete, ThresholdField.FTP);

		assertThat(entries).extracting(ThresholdHistoryCalculator.ThresholdHistoryEntry::activityId)
				.containsExactly(real.getId());
	}

	@Test
	void aSelfCorroboratedSpikeIsReportedAsCorroborated() {
		// The known limit of corroboration: three readings from one faulty meter agree with each
		// other just as well as three real efforts. It can't be told apart here, so it must stay
		// visible: CORROBORATED, not QUALIFIED, and so reviewable and excludable.
		athlete = newAthlete("threshold-history-631-self@example.cc", 200);
		Activity first = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-05T07:00:00Z"), 420, 1200); // 399
		Activity second = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-07T07:00:00Z"), 420, 1200);
		Activity third = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-09T07:00:00Z"), 420, 1200);

		List<ThresholdHistoryCalculator.CandidateStatusEntry> statuses = calculator.candidateStatuses(
				athlete, ThresholdField.FTP, LocalDate.of(2026, 1, 1), LocalDate.of(2026, 1, 31));

		assertThat(statuses).extracting(
				ThresholdHistoryCalculator.CandidateStatusEntry::activityId,
				ThresholdHistoryCalculator.CandidateStatusEntry::status)
				.containsExactly(
						org.assertj.core.groups.Tuple.tuple(first.getId(), ThresholdHistoryCalculator.CandidateStatus.REJECTED_SANITY),
						org.assertj.core.groups.Tuple.tuple(second.getId(), ThresholdHistoryCalculator.CandidateStatus.REJECTED_SANITY),
						org.assertj.core.groups.Tuple.tuple(third.getId(), ThresholdHistoryCalculator.CandidateStatus.CORROBORATED));
		// It already counts, so it isn't also offered as a "rejected" suggestion to accept.
		assertThat(calculator.rejectedCandidates(athlete, ThresholdField.FTP, LocalDate.of(2026, 1, 31)))
				.extracting(ThresholdHistoryCalculator.RejectedCandidate::activityId)
				.containsExactlyInAnyOrder(first.getId(), second.getId());
	}

	@Test
	void replayNeverCorroboratesAgreeingLowsBelowAStaleReference() {
		// The running case from #631: a year of no-Stryd runs with agreeing junk-low "power"
		// after the window emptied. The stale reference rejecting them is the wanted outcome.
		athlete = newAthlete("threshold-history-631-lows@example.cc", null);
		athlete.setThresholdWindowDays(10);
		Activity real = newPowerActivity(athlete, Sport.RUN, Instant.parse("2026-01-01T07:00:00Z"), 250, 3600);
		newPowerActivity(athlete, Sport.RUN, Instant.parse("2026-01-20T07:00:00Z"), 100, 3600);
		newPowerActivity(athlete, Sport.RUN, Instant.parse("2026-01-21T07:00:00Z"), 100, 3600);
		newPowerActivity(athlete, Sport.RUN, Instant.parse("2026-01-22T07:00:00Z"), 100, 3600);

		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> entries =
				calculator.replayFullHistory(athlete, ThresholdField.CRITICAL_RUN_POWER);

		assertThat(entries).extracting(ThresholdHistoryCalculator.ThresholdHistoryEntry::activityId)
				.containsExactly(real.getId());
	}

	private Activity rideWithClockJump(Instant start) {
		Activity ride = newPowerActivity(athlete, Sport.BIKE, start, 200, 1199);
		// The final sample completes the 20-minute effort after a device clock jump.
		Record last = new Record();
		last.setId(new RecordId(ride.getId(), ride.getStartDate().plusSeconds(49 * 3600)));
		last.setActivity(ride);
		last.setT(1199);
		last.setPower(200);
		recordRepository.save(last);
		return ride;
	}

	@Test
	void mainReplaysBatchCompleteStreamsAndReportEachActivity() {
		athlete = newAthlete("threshold-history-737@example.cc", null);
		LocalDate start = LocalDate.of(2026, 1, 1);
		for (int i = 0; i < 19; i++) {
			newPowerActivity(athlete, Sport.BIKE, start.plusDays(i).atStartOfDay(ZoneOffset.UTC).toInstant(), 0, 0);
		}
		Activity ride = rideWithClockJump(start.plusDays(19).atStartOfDay(ZoneOffset.UTC).toInstant());
		newPowerActivity(athlete, Sport.BIKE, start.plusDays(23).atStartOfDay(ZoneOffset.UTC).toInstant(), 180, 1200);

		ThresholdHistoryCalculator replay = spy(calculator);
		List<Integer> progress = new ArrayList<>();
		BiConsumer<Integer, Integer> report = (current, total) -> {
			assertThat(total).isEqualTo(21);
			progress.add(current);
		};
		var full = replay.replayFullHistory(athlete, ThresholdField.FTP, report);
		assertThat(progress).containsExactlyElementsOf(java.util.stream.IntStream.rangeClosed(1, 21).boxed().toList());
		progress.clear();
		var partial = replay.replayFrom(athlete, ThresholdField.FTP, start.plusDays(10), report);
		assertThat(progress).containsExactlyElementsOf(java.util.stream.IntStream.rangeClosed(1, 21).boxed().toList());

		ArgumentCaptor<List<Activity>> chunks = ArgumentCaptor.captor();
		verify(replay, times(4)).batchedRecordsFor(chunks.capture());
		assertThat(chunks.getAllValues()).extracting(List::size).containsExactly(20, 1, 20, 1);
		assertThat(full).extracting(ThresholdHistoryCalculator.ThresholdHistoryEntry::activityId).containsExactly(ride.getId());
		assertThat(partial).isEqualTo(full);
	}

	@Test
	void replayFromCountsCorroboratorsFromBeforeTheScanStart() {
		// r1 is dated before replayFrom's scan start, so it only reaches the tail through r3's
		// acceptance inside the scan: without the lookback r3 is rejected, the reference stays at
		// the junk 59, and t (one corroborator in its own window) is rejected too.
		athlete = newAthlete("threshold-history-631-from@example.cc", null);
		athlete.setThresholdWindowDays(10);
		Activity junk = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2025-12-20T07:00:00Z"), 62, 1200); // 59
		Activity empty = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-04T07:00:00Z"), 0, 0);
		Activity r1 = rideWithClockJump(Instant.parse("2026-01-05T07:00:00Z"));
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-09T07:00:00Z"), 210, 1200); // r2 200
		Activity r3 = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-14T07:00:00Z"), 220, 1200); // 209
		Activity t = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-01-20T07:00:00Z"), 253, 1200); // 240

		LocalDate fromDate = LocalDate.of(2026, 1, 18);
		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> full = calculator.replayFullHistory(athlete, ThresholdField.FTP);
		assertThat(full).extracting(ThresholdHistoryCalculator.ThresholdHistoryEntry::activityId)
				.containsExactly(junk.getId(), r3.getId(), t.getId());

		persistRow(athlete, ThresholdField.FTP, junk, 59, LocalDate.of(2025, 12, 20), LocalDate.of(2025, 12, 20));
		persistRow(athlete, ThresholdField.FTP, r3, 209, LocalDate.of(2026, 1, 14), LocalDate.of(2026, 1, 14));

		ThresholdHistoryCalculator replay = spy(calculator);
		List<ThresholdHistoryCalculator.ThresholdHistoryEntry> from =
				replay.replayFrom(athlete, ThresholdField.FTP, fromDate);

		verify(replay).batchedRecordsFor(org.mockito.ArgumentMatchers.argThat(chunk ->
				chunk.stream().map(Activity::getId).toList().equals(List.of(empty.getId(), r1.getId()))));
		assertThat(from).isEqualTo(tailFrom(full, fromDate));
		assertThat(from).extracting(ThresholdHistoryCalculator.ThresholdHistoryEntry::activityId).containsExactly(t.getId());
	}

	@Test
	void currentWindowValueAcceptsACorroboratedUpwardOutlier() {
		athlete = newAthlete("threshold-history-631-window@example.cc", 74);
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-01T07:00:00Z"), 200, 1200); // 190
		newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-10T07:00:00Z"), 210, 1200); // 200
		Activity third = newPowerActivity(athlete, Sport.BIKE, Instant.parse("2026-05-20T07:00:00Z"), 220, 1200); // 209

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.of(2026, 6, 1));

		assertThat(candidate).isNotNull();
		assertThat(candidate.activityId()).isEqualTo(third.getId());
		assertThat(candidate.impliedValue()).isEqualTo(209);
	}
}
