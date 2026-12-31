package com.cadence.api.athletes;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.ActivityService;
import com.cadence.api.activities.Record;
import com.cadence.api.activities.RecordId;
import com.cadence.api.activities.RecordRepository;
import com.cadence.api.activities.TssRecomputeService;
import com.cadence.api.athletes.dto.AthleteUpdateRequest;
import com.cadence.api.athletes.dto.ThresholdSummaryEntry;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.common.error.ValidationException;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.List;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;

/** recordManualValue - a manually-entered threshold (see AthleteService.updateProfile) is
 * trusted unconditionally and functions as an initial value (or a correction) exactly like any
 * other ledger entry from that point on. */
class ThresholdHistoryServiceIntegrationTest extends IntegrationTest {

	@Autowired
	private ActivityService activityService;
	@Autowired
	private ThresholdSuggestionService suggestions;
	@Autowired
	private ThresholdHistoryService thresholdHistoryService;
	@Autowired
	private AthleteService athleteService;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private ThresholdHistoryRepository thresholdHistoryRepository;
	@Autowired
	private ZoneService zoneService;
	@Autowired
	private ThresholdHistoryCalculator calculator;
	@Autowired
	private ThresholdDecayRecomputeService decayRecomputeService;
	@Autowired
	private TssRecomputeService tssRecomputeService;

	private User newAthlete(String email) {
		User user = new User();
		user.setEmail(email);
		user.setName("Test Athlete");
		user.setPassword("irrelevant-for-this-test");
		return userRepository.save(user);
	}

	// Mirrors ThresholdHistoryCalculatorTest's own helper - a local copy rather than a
	// cross-test-class import, matching this codebase's existing convention (see
	// ThresholdHistoryCalculator.mmssToSeconds's comment for the same reasoning).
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

	private Activity newPaceActivity(User owner, Instant startDate, double paceSecondsPerKm, int durationSeconds) {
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
			record.setDistanceKm(t / paceSecondsPerKm);
			recordRepository.save(record);
		}
		return activity;
	}

	private ThresholdHistory newEntry(User owner, ThresholdField field, int valueNumeric, LocalDate effectiveFrom, ThresholdHistoryKind kind) {
		ThresholdHistory entry = new ThresholdHistory();
		entry.setAthlete(owner);
		entry.setField(field);
		entry.setValueNumeric(valueNumeric);
		entry.setSourceActivity(null);
		entry.setEffectiveFrom(effectiveFrom);
		entry.setCurrentFrom(effectiveFrom);
		entry.setKind(kind);
		return thresholdHistoryRepository.save(entry);
	}

	@Test
	void seedsTheInitialValueWhenNoEntryExists() {
		User athlete = newAthlete("manual-threshold-seed@example.cc");

		var result = thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 250, null);

		assertThat(result.changed()).isTrue();
		assertThat(result.becameCurrent()).isTrue();
		assertThat(result.isCorrectionOnly()).isFalse();
		ThresholdHistory entry = thresholdHistoryRepository
				.findFirstByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP).orElseThrow();
		assertThat(entry.getValueNumeric()).isEqualTo(250);
		assertThat(entry.getSourceActivity()).isNull();
		assertThat(entry.getEffectiveFrom()).isEqualTo(LocalDate.now());
		assertThat(entry.getCurrentFrom()).isEqualTo(LocalDate.now());
	}

	@Test
	void noOpWhenTheValueMatchesTheLatestEntry() {
		User athlete = newAthlete("manual-threshold-noop@example.cc");
		thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 250, null);

		var result = thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 250, null);

		assertThat(result.changed()).isFalse();
		assertThat(thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP)).hasSize(1);
	}

	@Test
	void recordsACorrectionEvenThoughItIsADecrease() {
		// No sanity-band check for a manual entry - a human directly declaring a number is
		// trusted, unlike an automatically-detected candidate that needs outlier protection.
		User athlete = newAthlete("manual-threshold-decrease@example.cc");
		thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 300, null);

		var result = thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 180, null);

		assertThat(result.changed()).isTrue();
		List<ThresholdHistory> entries = thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP);
		assertThat(entries).hasSize(2);
		assertThat(entries.get(0).getValueNumeric()).isEqualTo(180);
	}

	@Test
	void thresholdPaceStoresTheMmssString() {
		User athlete = newAthlete("manual-threshold-pace@example.cc");

		var result = thresholdHistoryService.recordManualValue(athlete, ThresholdField.THRESHOLD_PACE, null, "4:15");

		assertThat(result.changed()).isTrue();
		ThresholdHistory entry = thresholdHistoryRepository
				.findFirstByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.THRESHOLD_PACE).orElseThrow();
		assertThat(entry.getValuePace()).isEqualTo("4:15");
		assertThat(entry.getValueNumeric()).isNull();
	}

	// --- Backdating (issue #493): effectiveFrom, "became current", correction-only rows ---

	@Test
	void backdatedWithNoLaterRowBecomesCurrentAndRerates() {
		User athlete = newAthlete("manual-threshold-backdated-current@example.cc");
		LocalDate backdate = LocalDate.now().minusDays(10);
		Activity activity = newPowerActivity(athlete, backdate.atStartOfDay(java.time.ZoneOffset.UTC).toInstant(), 185, 11916);

		var result = thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 247, null, athlete, backdate, true, false);

		assertThat(result.changed()).isTrue();
		assertThat(result.becameCurrent()).isTrue();
		assertThat(result.isCorrectionOnly()).isFalse();
		assertThat(result.reratedCount()).isEqualTo(1);
		ThresholdHistory entry = thresholdHistoryRepository
				.findFirstByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP).orElseThrow();
		assertThat(entry.getEffectiveFrom()).isEqualTo(backdate);
		assertThat(entry.getCurrentFrom()).isEqualTo(backdate);
		assertThat(entry.isCorrectionOnly()).isFalse();
		assertThat(athlete.getFtp()).isEqualTo(247);
		Activity reloaded = activityRepository.findById(activity.getId()).orElseThrow();
		assertThat(reloaded.getIntensity()).isNotNull();
	}

	@Test
	void backdatedWithALaterRowIsCorrectionOnly() {
		User athlete = newAthlete("manual-threshold-backdated-correction@example.cc");
		thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 255, null); // today, the later row

		var result = thresholdHistoryService.recordManualValue(
				athlete, ThresholdField.FTP, 247, null, athlete, LocalDate.now().minusDays(10), true, false);

		assertThat(result.changed()).isTrue();
		assertThat(result.becameCurrent()).isFalse();
		assertThat(result.isCorrectionOnly()).isTrue();
		assertThat(athlete.getFtp()).isEqualTo(255); // unchanged - the later row is still current
		assertThat(thresholdHistoryService.isStale(athlete, ThresholdField.FTP, LocalDate.now())).isFalse();
	}

	// --- isStale under decay (issue #485, phase 10) ---

	private User newDecayAthlete608(String email, boolean decayEnabled) {
		User athlete = newAthlete(email);
		athlete.setThresholdDecayEnabled(decayEnabled);
		athlete.setThresholdWindowDays(10);
		athlete.setThresholdSanityPct(50);
		athlete.setThresholdDecayTauDays(5);
		athlete.setThresholdDecayMinPct(3);
		athlete.setThresholdDecayMaxPct(12);
		return userRepository.save(athlete);
	}

	// Issue #608: a decay-on ledger has a decayed row nearly every day of a glide, which used to
	// make almost every backdated edit correction-only. recordManualValue has no asOf override,
	// so the dates are relative to the real today.
	@Test
	void backdatedEditInsideTheWindowBecomesCurrentDespiteLaterDecayedRows() {
		User athlete = newDecayAthlete608("decay-608-on@example.cc", true);
		LocalDate today = LocalDate.now();
		newEntry(athlete, ThresholdField.FTP, 300, today.minusDays(20), ThresholdHistoryKind.MANUAL);
		newEntry(athlete, ThresholdField.FTP, 290, today.minusDays(2), ThresholdHistoryKind.DECAYED);
		newEntry(athlete, ThresholdField.FTP, 288, today.minusDays(1), ThresholdHistoryKind.DECAYED);
		LocalDate editDate = today.minusDays(3);

		var result = thresholdHistoryService.recordManualValue(
				athlete, ThresholdField.FTP, 280, null, athlete, editDate, true, false);

		assertThat(result.becameCurrent()).isTrue();
		assertThat(result.isCorrectionOnly()).isFalse();
		List<ThresholdHistory> rows = thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP);
		assertThat(rows).filteredOn(r -> r.getKind() == ThresholdHistoryKind.MANUAL && r.getEffectiveFrom().equals(editDate))
				.singleElement()
				.satisfies(r -> {
					assertThat(r.getValueNumeric()).isEqualTo(280);
					assertThat(r.isCorrectionOnly()).isFalse();
				});
		// The resimulation from the edit's date replaced the old glide's later decayed rows.
		assertThat(rows).filteredOn(r -> r.getKind() == ThresholdHistoryKind.DECAYED && r.getEffectiveFrom().isAfter(editDate))
				.isEmpty();
		assertThat(userRepository.findById(athlete.getId()).orElseThrow().getFtp()).isEqualTo(280);
	}

	// #610 review: a correction-only row is never the live value with decay on - including one
	// the #608 bug itself saved correction-only, which mustn't keep blocking later edits.
	@Test
	void backdatedEditDuringDecayIsNotBlockedByALaterCorrectionOnlyRow() {
		User athlete = newDecayAthlete608("decay-608-correction@example.cc", true);
		LocalDate today = LocalDate.now();
		newEntry(athlete, ThresholdField.FTP, 300, today.minusDays(20), ThresholdHistoryKind.MANUAL);
		ThresholdHistory correction = newEntry(athlete, ThresholdField.FTP, 290, today.minusDays(1), ThresholdHistoryKind.MANUAL);
		correction.setCorrectionOnly(true);
		thresholdHistoryRepository.save(correction);

		var result = thresholdHistoryService.recordManualValue(
				athlete, ThresholdField.FTP, 280, null, athlete, today.minusDays(3), true, false);

		assertThat(result.becameCurrent()).isTrue();
		assertThat(result.isCorrectionOnly()).isFalse();
		assertThat(userRepository.findById(athlete.getId()).orElseThrow().getFtp()).isEqualTo(280);
	}

	@Test
	void backdatedEditDuringDecayIsStillCorrectionOnlyBehindALaterNonDecayedRow() {
		User athlete = newDecayAthlete608("decay-608-manual@example.cc", true);
		LocalDate today = LocalDate.now();
		newEntry(athlete, ThresholdField.FTP, 300, today.minusDays(1), ThresholdHistoryKind.MANUAL);

		var result = thresholdHistoryService.recordManualValue(
				athlete, ThresholdField.FTP, 280, null, athlete, today.minusDays(3), true, false);

		assertThat(result.isCorrectionOnly()).isTrue();
		assertThat(result.becameCurrent()).isFalse();
	}

	// Nothing regenerates a decayed row left over from a since-disabled decay period, so for a
	// decay-off athlete it really does still outrank the backdated edit.
	@Test
	void decayOffStillCountsALeftoverDecayedRowAsLater() {
		User athlete = newDecayAthlete608("decay-608-off@example.cc", false);
		LocalDate today = LocalDate.now();
		newEntry(athlete, ThresholdField.FTP, 300, today.minusDays(8), ThresholdHistoryKind.MANUAL);
		newEntry(athlete, ThresholdField.FTP, 290, today.minusDays(1), ThresholdHistoryKind.DECAYED);

		var result = thresholdHistoryService.recordManualValue(
				athlete, ThresholdField.FTP, 280, null, athlete, today.minusDays(3), true, false);

		assertThat(result.isCorrectionOnly()).isTrue();
		assertThat(result.becameCurrent()).isFalse();
	}

	@Test
	void isStaleStaysTrueWhileAValueIsActivelyDecaying() {
		// Decay is on and the anchor (2026-01-01) has aged out of a 30-day window, but a decayed
		// row dated "today" (2026-03-01) sits on top of the ledger. isStale must look at the
		// anchor, not that fresh decayed row - so it stays true for the whole duration of the glide.
		User athlete = newAthlete("stale-decay-active@example.cc");
		athlete.setThresholdWindowDays(30);
		athlete.setThresholdDecayEnabled(true);
		userRepository.save(athlete);
		newEntry(athlete, ThresholdField.FTP, 250, LocalDate.of(2026, 1, 1), ThresholdHistoryKind.MEASURED);
		newEntry(athlete, ThresholdField.FTP, 245, LocalDate.of(2026, 3, 1), ThresholdHistoryKind.DECAYED);

		assertThat(thresholdHistoryService.isStale(athlete, ThresholdField.FTP, LocalDate.of(2026, 3, 1))).isTrue();
	}

	@Test
	void isStaleSkipsDecayedRowsToFindTheAnchorAfterDecayIsDisabled() {
		// Decay was on long enough to accumulate decayed rows, then turned off (the default). The
		// stale decayed rows are still sitting at the top of the ledger - the most recent dated
		// "today" (2026-03-01) - but the lookup must skip all of them to reach the real anchor
		// underneath, which has aged out.
		User athlete = newAthlete("stale-decay-disabled@example.cc");
		athlete.setThresholdWindowDays(30);
		userRepository.save(athlete);
		newEntry(athlete, ThresholdField.FTP, 250, LocalDate.of(2026, 1, 1), ThresholdHistoryKind.MEASURED);
		newEntry(athlete, ThresholdField.FTP, 248, LocalDate.of(2026, 2, 15), ThresholdHistoryKind.DECAYED);
		newEntry(athlete, ThresholdField.FTP, 245, LocalDate.of(2026, 3, 1), ThresholdHistoryKind.DECAYED);

		assertThat(thresholdHistoryService.isStale(athlete, ThresholdField.FTP, LocalDate.of(2026, 3, 1))).isTrue();
	}

	@Test
	void summaryForReportsStaleWhileAValueIsActivelyDecaying() {
		// summaryFor's own `stale` field used to be computed inline from the plain
		// correctionOnly-filtered "latest" row - the same bug isStale had before this fix, just
		// duplicated - so it stayed false for the whole duration of a decay glide. It must now
		// agree with isStale (see ThresholdSummaryEntry's own Javadoc, which already documented
		// that intent). summaryFor has no asOf parameter (always LocalDate.now()), so - unlike
		// the isStale tests above - the fixture dates must be relative to the real clock: an
		// anchor well outside the 30-day window, and a decayed row dated today, exactly like the
		// daily decay job would leave the ledger.
		User athlete = newAthlete("summary-stale-decay@example.cc");
		athlete.setThresholdWindowDays(30);
		athlete.setThresholdDecayEnabled(true);
		userRepository.save(athlete);
		newEntry(athlete, ThresholdField.FTP, 250, LocalDate.now().minusDays(40), ThresholdHistoryKind.MEASURED);
		newEntry(athlete, ThresholdField.FTP, 245, LocalDate.now(), ThresholdHistoryKind.DECAYED);

		ThresholdSummaryEntry summary = thresholdHistoryService.summaryFor(athlete, ThresholdField.FTP);

		assertThat(summary.stale()).isTrue();
	}

	@Test
	void summaryForAndPreviousBothSkipAnIntermediateDecayedRowToReachTheRealAnchor() {
		// anchor (250, 40 days ago) -> an intermediate decayed row (248, 20 days ago) -> today's
		// decayed row (245, current). Both "previous" and the decay object's anchor must skip
		// the intermediate decayed row to reach the real anchor underneath. Zero activities, so
		// the math is fully deterministic: decayLoadRatio -> 1.0 (loadAtAnchor < 1),
		// currentWindowValue -> null -> decayTarget's "no successor" branch, where the ratio sets
		// the amplitude (issue #732): anchor * (1 - minPct/100) = 250 * 0.96 = 240.
		User athlete = newAthlete("decay-object-summary@example.cc");
		athlete.setThresholdWindowDays(30);
		athlete.setThresholdDecayEnabled(true);
		athlete.setThresholdDecayMinPct(4);
		athlete.setThresholdDecayMaxPct(12);
		userRepository.save(athlete);
		LocalDate anchorDate = LocalDate.now().minusDays(40);
		newEntry(athlete, ThresholdField.FTP, 250, anchorDate, ThresholdHistoryKind.MEASURED);
		newEntry(athlete, ThresholdField.FTP, 248, LocalDate.now().minusDays(20), ThresholdHistoryKind.DECAYED);
		newEntry(athlete, ThresholdField.FTP, 245, LocalDate.now(), ThresholdHistoryKind.DECAYED);

		ThresholdSummaryEntry summary = thresholdHistoryService.summaryFor(athlete, ThresholdField.FTP);

		assertThat(summary.value()).isEqualTo(245);
		assertThat(summary.previousValue()).isEqualTo(250);
		assertThat(summary.kind()).isEqualTo(ThresholdHistoryKind.DECAYED);
		assertThat(summary.decay()).isNotNull();
		assertThat(summary.decay().anchorValue()).isEqualTo(250);
		assertThat(summary.decay().anchorEffectiveFrom()).isEqualTo(anchorDate);
		assertThat(summary.decay().decayingSince()).isEqualTo(anchorDate.plusDays(31));
		assertThat(summary.decay().target()).isEqualTo(240);
	}

	@Test
	void expiredSuccessorCannotRaiseTheDisplayedPowerTarget() {
		User athlete = newAthlete("decay-expired-power@example.cc");
		newEntry(athlete, ThresholdField.FTP, 330, LocalDate.now().minusDays(330), ThresholdHistoryKind.MEASURED);
		newEntry(athlete, ThresholdField.FTP, 269, LocalDate.now(), ThresholdHistoryKind.DECAYED);

		assertThat(thresholdHistoryService.summaryFor(athlete, ThresholdField.FTP).decay().target()).isEqualTo(269);
	}

	@Test
	void expiredSuccessorCannotSpeedUpTheDisplayedPaceTarget() {
		User athlete = newAthlete("decay-expired-pace@example.cc");
		for (String pace : List.of("4:00", "5:00")) {
			boolean anchor = pace.equals("4:00");
			ThresholdHistory entry = new ThresholdHistory();
			entry.setAthlete(athlete);
			entry.setField(ThresholdField.THRESHOLD_PACE);
			entry.setValuePace(pace);
			entry.setEffectiveFrom(anchor ? LocalDate.now().minusDays(330) : LocalDate.now());
			entry.setCurrentFrom(entry.getEffectiveFrom());
			entry.setKind(anchor ? ThresholdHistoryKind.MEASURED : ThresholdHistoryKind.DECAYED);
			thresholdHistoryRepository.save(entry);
		}

		assertThat(thresholdHistoryService.summaryFor(athlete, ThresholdField.THRESHOLD_PACE).decay().target())
				.isEqualTo("5:00");
	}

	@Test
	void summaryForHasNoDecayObjectWhenCurrentIsMeasured() {
		User athlete = newAthlete("decay-object-summary-measured@example.cc");
		userRepository.save(athlete);
		newEntry(athlete, ThresholdField.FTP, 250, LocalDate.now().minusDays(10), ThresholdHistoryKind.MEASURED);
		newEntry(athlete, ThresholdField.FTP, 260, LocalDate.now(), ThresholdHistoryKind.MEASURED);

		ThresholdSummaryEntry summary = thresholdHistoryService.summaryFor(athlete, ThresholdField.FTP);

		assertThat(summary.value()).isEqualTo(260);
		assertThat(summary.previousValue()).isEqualTo(250);
		assertThat(summary.kind()).isEqualTo(ThresholdHistoryKind.MEASURED);
		assertThat(summary.decay()).isNull();
	}

	@Test
	void rerateActivitiesFalseLeavesRatingsUnchangedUntilRecompute() {
		User athlete = newAthlete("manual-threshold-no-rerate@example.cc");
		Activity activity = newPowerActivity(athlete, Instant.now(), 185, 11916);

		var result = thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 255, null, athlete, null, false, false);

		assertThat(result.changed()).isTrue();
		assertThat(result.reratedCount()).isEqualTo(0);
		Activity reloaded = activityRepository.findById(activity.getId()).orElseThrow();
		assertThat(reloaded.getIntensity()).isNull();

		boolean recomputed = tssRecomputeService.rate(reloaded, athlete);

		assertThat(recomputed).isTrue();
		assertThat(reloaded.getIntensity()).isNotNull();
	}

	// Goes through AthleteService.updateProfile (not a direct recordManualValue call, unlike
	// every other test in this class) - preview=true only actually rolls back when it's the
	// real, owning transaction (AthleteService.updateProfile, one per PATCH /v1/athletes/{id})
	// that decides to throw PreviewRollbackSignal, not a lone recordManualValue call. Calling
	// recordManualValue directly here, as this test used to, makes IT the owning transaction -
	// it would commit normally (nothing left to mark it rollback-only), silently defeating the
	// very thing this test means to check. See PreviewRollbackSignal's own comment.
	@Test
	void previewPersistsNothingAndMatchesARealRun() {
		User athlete = newAthlete("manual-threshold-preview@example.cc");
		Activity activity = newPowerActivity(athlete, Instant.now(), 185, 11916);

		AthleteService.Outcome previewOutcome;
		try {
			athleteService.updateProfile(athlete, previewRequest(255, true));
			throw new AssertionError("Expected PreviewRollbackSignal - preview=true didn't roll back.");
		}
		catch (PreviewRollbackSignal signal) {
			previewOutcome = signal.outcome();
		}

		assertThat(thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP)).isEmpty();
		Activity reloaded = activityRepository.findById(activity.getId()).orElseThrow();
		assertThat(reloaded.getIntensity()).isNull();
		var previewResult = previewOutcome.thresholdResults().get(ThresholdField.FTP);
		assertThat(previewResult.wouldRerate()).hasSize(1);
		var diff = previewResult.wouldRerate().get(0);
		assertThat(diff.activityId()).isEqualTo(activity.getId());
		assertThat(diff.newIntensity()).isNotNull();

		AthleteService.Outcome realOutcome = athleteService.updateProfile(athlete, previewRequest(255, false));

		var realResult = realOutcome.thresholdResults().get(ThresholdField.FTP);
		assertThat(realResult.reratedCount()).isEqualTo(1);
		Activity afterReal = activityRepository.findById(activity.getId()).orElseThrow();
		assertThat(afterReal.getIntensity()).isEqualTo(diff.newIntensity());
	}

	// null/false for every field but ftp/rerateActivities/preview - matches this test's own
	// direct recordManualValue(..., effectiveFrom=null, rerateActivities=true, ...) call before
	// it was rewritten to go through AthleteService.updateProfile.
	private AthleteUpdateRequest previewRequest(int ftp, boolean preview) {
		return new AthleteUpdateRequest(null, null, null, ftp, null, null, null, null, null, null, null, null, null, null,
				null, null, null, null, null, null, null, null, null, null, null, null, null, null, null, null, null, null,
				null, null, null, null, true, preview, null, null, null, null, null, null, null, null, null, null);
	}

	// As previewRequest, but with an explicit effectiveFrom (issue #493/#494 backdating).
	private AthleteUpdateRequest backdatedPreviewRequest(int ftp, LocalDate effectiveFrom, boolean preview) {
		return new AthleteUpdateRequest(null, null, null, ftp, null, null, null, null, null, null, null, null, null, null,
				null, null, null, null, null, null, null, null, null, null, null, null, null, null, null, null, null, null,
				null, null, null, effectiveFrom, true, preview, null, null, null, null, null, null, null, null, null, null);
	}

	// issue #494: the decay-off half - a correction-only row (Piece A's new sanity reference)
	// can make a later ride, rejected under the stale spike reference, newly plausible - preview
	// must surface that as a wouldRequalify entry, matching exactly what a real rebuild from the
	// correction's own date would produce (see the equivalent
	// ThresholdHistoryCalculatorTest.replayAcceptsALaterActivityUsingACorrectionOnlyRowAsSanityReference
	// for the replay-level version of this same scenario).
	@Test
	void previewReportsWouldRequalifyForABackdatedCorrectionOnlyEdit() {
		User athlete = newAthlete("manual-threshold-494-accept@example.cc");
		Activity spike = newPowerActivity(athlete, Instant.parse("2026-01-01T07:00:00Z"), 400, 1200);
		ThresholdHistory spikeRow = new ThresholdHistory();
		spikeRow.setAthlete(athlete);
		spikeRow.setField(ThresholdField.FTP);
		spikeRow.setValueNumeric(380);
		spikeRow.setSourceActivity(spike);
		spikeRow.setEffectiveFrom(LocalDate.of(2026, 1, 1));
		spikeRow.setCurrentFrom(LocalDate.of(2026, 1, 1));
		spikeRow.setKind(ThresholdHistoryKind.MEASURED);
		thresholdHistoryRepository.save(spikeRow);
		Activity probe = newPowerActivity(athlete, Instant.parse("2026-01-10T07:00:00Z"), 242, 1200); // implies 230
		Instant triggerInstant = Instant.parse("2026-01-01T07:00:00Z").plusSeconds(113L * 86400);
		newPowerActivity(athlete, triggerInstant, 999, 600);

		AthleteService.Outcome previewOutcome;
		try {
			athleteService.updateProfile(athlete, backdatedPreviewRequest(220, LocalDate.of(2026, 1, 5), true));
			throw new AssertionError("Expected PreviewRollbackSignal - preview=true didn't roll back.");
		}
		catch (PreviewRollbackSignal signal) {
			previewOutcome = signal.outcome();
		}

		var result = previewOutcome.thresholdResults().get(ThresholdField.FTP);
		assertThat(result.isCorrectionOnly()).isTrue();
		assertThat(thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP)).hasSize(1);
		assertThat(result.wouldRequalify()).hasSize(1);
		var diff = result.wouldRequalify().get(0);
		assertThat(diff.oldActivityId()).isNull();
		assertThat(diff.newActivityId()).isEqualTo(probe.getId());
		assertThat(diff.oldValue()).isNull();
		assertThat(diff.newValue()).isEqualTo(230);
		assertThat(diff.currentFrom()).isEqualTo(triggerInstant.atZone(ZoneOffset.UTC).toLocalDate());
	}

	@Test
	void previewReportsNoRequalificationWhenNothingWouldChange() {
		User athlete = newAthlete("manual-threshold-494-noop@example.cc");
		Activity spike = newPowerActivity(athlete, Instant.parse("2026-01-01T07:00:00Z"), 400, 1200);
		ThresholdHistory spikeRow = new ThresholdHistory();
		spikeRow.setAthlete(athlete);
		spikeRow.setField(ThresholdField.FTP);
		spikeRow.setValueNumeric(380);
		spikeRow.setSourceActivity(spike);
		spikeRow.setEffectiveFrom(LocalDate.of(2026, 1, 1));
		spikeRow.setCurrentFrom(LocalDate.of(2026, 1, 1));
		spikeRow.setKind(ThresholdHistoryKind.MEASURED);
		thresholdHistoryRepository.save(spikeRow);

		AthleteService.Outcome previewOutcome;
		try {
			athleteService.updateProfile(athlete, backdatedPreviewRequest(220, LocalDate.of(2026, 1, 5), true));
			throw new AssertionError("Expected PreviewRollbackSignal - preview=true didn't roll back.");
		}
		catch (PreviewRollbackSignal signal) {
			previewOutcome = signal.outcome();
		}

		var result = previewOutcome.thresholdResults().get(ThresholdField.FTP);
		assertThat(result.isCorrectionOnly()).isTrue();
		assertThat(result.wouldRequalify()).isEmpty();
	}

	@Test
	void futureDateIsRejected() {
		User athlete = newAthlete("manual-threshold-future@example.cc");

		assertThatThrownBy(() -> thresholdHistoryService.recordManualValue(
				athlete, ThresholdField.FTP, 250, null, athlete, LocalDate.now().plusDays(1), true, false))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void dateBeforeFirstActivityIsRejected() {
		User athlete = newAthlete("manual-threshold-before-first@example.cc");
		newPowerActivity(athlete, Instant.now().minus(5, java.time.temporal.ChronoUnit.DAYS), 200, 1200);

		assertThatThrownBy(() -> thresholdHistoryService.recordManualValue(
				athlete, ThresholdField.FTP, 250, null, athlete, LocalDate.now().minusDays(10), true, false))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void dateOutsideWindowIsAllowedAsCorrectionOnly() {
		User athlete = newAthlete("manual-threshold-outside-window@example.cc");
		athlete.setThresholdWindowDays(112);
		userRepository.save(athlete);

		var result = thresholdHistoryService.recordManualValue(
				athlete, ThresholdField.FTP, 250, null, athlete, LocalDate.now().minusDays(200), true, false);

		assertThat(result.changed()).isTrue();
		assertThat(result.becameCurrent()).isFalse();
		assertThat(result.isCorrectionOnly()).isTrue();
	}

	@Test
	void correctionOnlyRowDoesNotBlockALaterLowerActivity() {
		// Issue #484's fix treats the latest *current* manual row as an anchor a later lower
		// activity can't replace early - a correction-only row must not get that treatment.
		User athlete = newAthlete("manual-threshold-correction-anchor@example.cc");
		athlete.setThresholdWindowDays(112);
		userRepository.save(athlete);
		thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 255, null); // the real current anchor
		thresholdHistoryService.recordManualValue(
				athlete, ThresholdField.FTP, 250, null, athlete, LocalDate.now().minusDays(200), true, false); // correction-only
		newPowerActivity(athlete, Instant.now().plus(1, java.time.temporal.ChronoUnit.DAYS), 230, 1200);

		ThresholdHistoryCalculator.Candidate candidate =
				calculator.currentWindowValue(athlete, ThresholdField.FTP, LocalDate.now().plusDays(5));

		assertThat(candidate.activityId()).isNull();
		assertThat(candidate.impliedValue()).isEqualTo(255);
	}

	@Test
	void noOpWhenValueAlreadyInEffectAtTheGivenDate() {
		User athlete = newAthlete("manual-threshold-noop-backdate@example.cc");
		thresholdHistoryService.recordManualValue(
				athlete, ThresholdField.FTP, 250, null, athlete, LocalDate.now().minusDays(60), true, false);

		var result = thresholdHistoryService.recordManualValue(
				athlete, ThresholdField.FTP, 250, null, athlete, LocalDate.now().minusDays(30), true, false);

		assertThat(result.changed()).isFalse();
		assertThat(thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP)).hasSize(1);
	}

	@Test
	void aManualEntryBecomesTheActivityScopedReferenceGoingForward() {
		User athlete = newAthlete("manual-threshold-reference@example.cc");
		thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 250, null);
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.BIKE);
		activity.setName("Ride");
		activity.setStartDate(Instant.now().plusSeconds(3600));
		activity = activityRepository.save(activity);

		assertThat(zoneService.referenceFor(athlete, ZoneType.BIKE_POWER, activity)).isEqualTo(250.0);
	}

	// Regression test for a real bug found live: a manually-entered value effective from today
	// permanently outranks any activity-based candidate dated earlier than today, however
	// different its value - recomputeAndRecord used to record it anyway, appending a dead row
	// that could never actually become current (see summaryFor/ledgerFor: "current" is whichever
	// row has the latest effective_from) and would keep re-inserting itself, with a new id, every
	// time the ingest hook or a manual refresh re-evaluated the same activity. Seen for real: a
	// stale manual FTP entry (255W) outranked a genuine 225W ride-based candidate dated three
	// weeks earlier, and every re-trigger silently added another identical dead 225W row.
	@Test
	void refreshDoesNotRecordACandidateDatedBeforeTheCurrentEntry() {
		User athlete = newAthlete("refresh-dated-before-current@example.cc");
		thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 255, null);
		// 237W best-20min * 0.95 FTP_TEST_MULTIPLIER = 225.15, rounds to 225 - deliberately
		// different from the manual 255 so a naive value-only diff check would record it.
		newPowerActivity(athlete, Instant.now().minus(30, java.time.temporal.ChronoUnit.DAYS), 237, 1200);

		boolean changed = thresholdHistoryService.refreshField(athlete, ThresholdField.FTP);

		assertThat(changed).isFalse();
		List<ThresholdHistory> entries = thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP);
		assertThat(entries).hasSize(1);
		assertThat(entries.get(0).getValueNumeric()).isEqualTo(255);
	}

	// Regression test for issue #484: currentWindowValue's activity-only scan couldn't see a
	// manual row at all, so the first later qualifying activity replaced it immediately, however
	// low - not "ages out after thresholdWindowDays" as openapi.yaml already documented.
	@Test
	void refreshDoesNotReplaceAManualValueWithALaterLowerActivity() {
		User athlete = newAthlete("refresh-manual-not-replaced@example.cc");
		newEntry(athlete, ThresholdField.FTP, 255, LocalDate.now().minusDays(20), ThresholdHistoryKind.MANUAL);
		// 237W best-20min * 0.95 = 225 - lower than the manual 255, but otherwise a perfectly
		// qualifying candidate, dated after the manual entry and still well within the window.
		newPowerActivity(athlete, Instant.now().minus(10, java.time.temporal.ChronoUnit.DAYS), 237, 1200);

		boolean changed = thresholdHistoryService.refreshField(athlete, ThresholdField.FTP);

		assertThat(changed).isFalse();
		List<ThresholdHistory> entries = thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP);
		assertThat(entries).hasSize(1);
		assertThat(entries.get(0).getValueNumeric()).isEqualTo(255);
	}

	@Test
	void uploadCanPromoteAnOlderEffortAfterManualExpiry() {
		User athlete = newAthlete("older-effort-765@example.cc");
		Activity early = newPowerActivity(athlete, Instant.now().minusSeconds(130 * 86400L), 200, 60);
		newEntry(athlete, ThresholdField.FTP, 255, LocalDate.now().minusDays(120), ThresholdHistoryKind.MANUAL);
		Activity winner = newPowerActivity(athlete, Instant.now().minusSeconds(10 * 86400L), 240, 1200);
		Activity trigger = newPowerActivity(athlete, Instant.now(), 150, 60);
		var before = thresholdHistoryService.firstMeasurements(athlete);
		thresholdHistoryService.recomputeForActivity(trigger);
		thresholdHistoryService.rerateFirstMeasurements(athlete, before);
		assertThat(thresholdHistoryRepository.findBySourceActivityId(winner.getId())).isNotEmpty();
		assertThat(activityRepository.findById(early.getId()).orElseThrow().getIntensity()).isEqualTo(0.877);
	}

	@Test
	void batchMeasurementCanComeFromAMultisportLeg() {
		User athlete = newAthlete("multi-leg-765@example.cc");
		Activity early = newPowerActivity(athlete, Instant.now().minusSeconds(86400L), 200, 60);
		var before = thresholdHistoryService.firstMeasurements(athlete);
		Activity parent = newPowerActivity(athlete, Instant.now(), 0, 0);
		parent.setSport(Sport.MULTISPORT);
		activityRepository.save(parent);
		Activity leg = newPowerActivity(athlete, Instant.now(), 240, 60);
		leg.setParentActivity(parent);
		activityRepository.save(leg);
		ThresholdHistory row = newEntry(athlete, ThresholdField.FTP, 228, LocalDate.now(), ThresholdHistoryKind.MEASURED);
		row.setSourceActivity(leg);
		thresholdHistoryRepository.save(row);
		thresholdHistoryService.rerateBatch(athlete, before);
		assertThat(activityRepository.findById(early.getId()).orElseThrow().getIntensity()).isEqualTo(0.877);
	}

	@Test
	void refreshStillReplacesAManualValueWithALaterBetterActivity() {
		User athlete = newAthlete("refresh-manual-replaced@example.cc");
		Activity early = newPowerActivity(athlete, Instant.now().minusSeconds(30 * 86400L), 200, 60);
		newEntry(athlete, ThresholdField.FTP, 255, LocalDate.now().minusDays(20), ThresholdHistoryKind.MANUAL);
		Activity later = newPowerActivity(athlete, Instant.now().minus(10, java.time.temporal.ChronoUnit.DAYS), 300, 1200);

		boolean changed = thresholdHistoryService.refreshField(athlete, ThresholdField.FTP);

		assertThat(changed).isTrue();
		List<ThresholdHistory> entries = thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP);
		assertThat(entries).hasSize(2);
		assertThat(entries.get(0).getSourceActivity().getId()).isEqualTo(later.getId());
		assertThat(activityRepository.findById(early.getId()).orElseThrow().getIntensity()).isEqualTo(0.702);
		assertThat(entries.get(0).getKind()).isEqualTo(ThresholdHistoryKind.MEASURED);
		assertThat(entries.get(0).getValueNumeric()).isEqualTo(Math.round(0.95 * 300));
	}

	// Regression test for a real bug found live: thresholdPace's implied value is a raw,
	// sub-second double (unlike ftp/criticalRunPower, which round before this comparison), while
	// the "already recorded" value is reconstructed from the stored whole-second "M:SS" string -
	// so a fractional-second mismatch (near-certain on real data) made every re-trigger insert
	// another identical dead row, bumping currentFrom to today, even though nothing had actually
	// changed. Seen for real: a run import unrelated to running power/pace re-triggered the
	// ingest hook, which re-evaluated an already-current 15-days-old best effort and inserted a
	// duplicate ledger row for it.
	@Test
	void refreshDoesNotRecordADuplicateRowForAStillCurrentFractionalPace() {
		User athlete = newAthlete("refresh-fractional-pace@example.cc");
		// 274.6 s/km - deliberately not a whole number, so the raw best-pace calculation lands on
		// a fractional value that only becomes "4:35" (275s) once rounded for storage/display.
		newPaceActivity(athlete, Instant.now().minus(14, java.time.temporal.ChronoUnit.DAYS), 274.6, 3600);

		boolean first = thresholdHistoryService.refreshField(athlete, ThresholdField.THRESHOLD_PACE);
		boolean second = thresholdHistoryService.refreshField(athlete, ThresholdField.THRESHOLD_PACE);

		assertThat(first).isTrue();
		assertThat(second).isFalse();
		List<ThresholdHistory> entries = thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.THRESHOLD_PACE);
		assertThat(entries).hasSize(1);
		assertThat(entries.get(0).getValuePace()).isEqualTo("4:35");
	}

	// Regression test for a real bug found live: deleteByAthleteIdAndField used to be a plain
	// Spring Data derived method, whose removal is only pending in the persistence context until
	// the next flush - but replayFullHistory's entityManager.clear() (called right after, inside
	// this same transaction) discards pending unflushed operations along with everything else, so
	// the old rows never actually got deleted and every rebuild appended a duplicate copy of the
	// whole ledger on top of the last one.
	@Test
	void rebuildingTwiceReplacesTheLedgerInsteadOfDuplicatingIt() {
		User athlete = newAthlete("rebuild-idempotent@example.cc");
		newPowerActivity(athlete, Instant.parse("2024-01-01T00:00:00Z"), 200, 1200);
		newPowerActivity(athlete, Instant.parse("2024-02-01T00:00:00Z"), 250, 1200);

		int firstCount = thresholdHistoryService.rebuildHistory(athlete, ThresholdField.FTP, (a, b) -> { });
		int secondCount = thresholdHistoryService.rebuildHistory(athlete, ThresholdField.FTP, (a, b) -> { });

		assertThat(firstCount).isEqualTo(2);
		assertThat(secondCount).isEqualTo(firstCount);
		assertThat(thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP)).hasSize(2);
	}

	// Issue #504: a rebuild used to delete the *entire* ledger (every kind), then write back only
	// measured rows from the replay and set the profile field from the replay's last entry - so a
	// manual or backdated-correction row, and any profile value it implied, was silently lost on
	// every rebuild. These three cover the fix: a manual row survives and the profile value comes
	// from the existing current-row lookup, a still-valid manual row correctly suppresses a lower
	// later activity during the replay (not just in currentWindowValue - issue #484 generalized to
	// the bulk rebuild), and a correction-only row survives without ever becoming current.
	@Test
	void rebuildKeepsAManualRowAndDerivesTheProfileValueFromIt() {
		User athlete = newAthlete("rebuild-keeps-manual@example.cc");
		newPowerActivity(athlete, Instant.parse("2024-01-01T00:00:00Z"), 200, 1200);
		newEntry(athlete, ThresholdField.FTP, 247, LocalDate.of(2024, 6, 1), ThresholdHistoryKind.MANUAL);

		int measuredCount = thresholdHistoryService.rebuildHistory(athlete, ThresholdField.FTP, (a, b) -> { });

		assertThat(measuredCount).isEqualTo(1);
		List<ThresholdHistory> ledger = thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP);
		assertThat(ledger).hasSize(2);
		assertThat(ledger).anyMatch(e -> e.getKind() == ThresholdHistoryKind.MANUAL);
		assertThat(userRepository.findById(athlete.getId()).orElseThrow().getFtp()).isEqualTo(247);
	}

	@Test
	void rebuildDoesNotLetALowerMeasuredActivityOverrideAStillValidManualRow() {
		User athlete = newAthlete("rebuild-manual-suppresses-lower@example.cc");
		newEntry(athlete, ThresholdField.FTP, 247, LocalDate.of(2024, 1, 1), ThresholdHistoryKind.MANUAL);
		// Within the default 112-day window and the default 30% sanity band either way, so it's
		// only the manual row's own dominance (issue #484's rule) keeping this from winning -
		// not sanity filtering or the window aging it out.
		newPowerActivity(athlete, Instant.parse("2024-02-01T00:00:00Z"), 220, 1200);

		thresholdHistoryService.rebuildHistory(athlete, ThresholdField.FTP, (a, b) -> { });

		assertThat(userRepository.findById(athlete.getId()).orElseThrow().getFtp()).isEqualTo(247);
		List<ThresholdHistory> current = thresholdHistoryRepository
				.findByAthleteIdAndFieldAndCorrectionOnlyFalseOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP);
		assertThat(current).hasSize(1);
		assertThat(current.get(0).getKind()).isEqualTo(ThresholdHistoryKind.MANUAL);
	}

	@Test
	void rebuildKeepsACorrectionOnlyRowWithoutLettingItBecomeCurrent() {
		User athlete = newAthlete("rebuild-keeps-correction-only@example.cc");
		newPowerActivity(athlete, Instant.parse("2024-01-01T00:00:00Z"), 200, 1200);
		ThresholdHistory correction = newEntry(athlete, ThresholdField.FTP, 180, LocalDate.of(2023, 1, 1), ThresholdHistoryKind.MANUAL);
		correction.setCorrectionOnly(true);
		thresholdHistoryRepository.save(correction);

		thresholdHistoryService.rebuildHistory(athlete, ThresholdField.FTP, (a, b) -> { });

		List<ThresholdHistory> ledger = thresholdHistoryRepository
				.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP);
		assertThat(ledger).anyMatch(e -> e.getKind() == ThresholdHistoryKind.MANUAL && e.isCorrectionOnly());
		assertThat(userRepository.findById(athlete.getId()).orElseThrow().getFtp()).isNotEqualTo(180);
	}

	@Test
	void recordManualValueDefaultsSetByToTheAthleteItself() {
		User athlete = newAthlete("manual-threshold-setby-default@example.cc");

		thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 250, null);

		ThresholdHistory entry = thresholdHistoryRepository
				.findFirstByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP).orElseThrow();
		assertThat(entry.getSetBy().getId()).isEqualTo(athlete.getId());
	}

	@Test
	void recordManualValueRecordsAnExplicitlyPassedActingUser() {
		User athlete = newAthlete("manual-threshold-setby-coach-athlete@example.cc");
		User coach = newAthlete("manual-threshold-setby-coach@example.cc");

		thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 250, null, coach);

		ThresholdHistory entry = thresholdHistoryRepository
				.findFirstByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP).orElseThrow();
		assertThat(entry.getSetBy().getId()).isEqualTo(coach.getId());
	}

	@Test
	void autoDerivedEntryHasNoSetBy() {
		User athlete = newAthlete("auto-threshold-setby@example.cc");
		newPowerActivity(athlete, Instant.now().minus(10, java.time.temporal.ChronoUnit.DAYS), 230, 1200);

		boolean changed = thresholdHistoryService.refreshField(athlete, ThresholdField.FTP);

		assertThat(changed).isTrue();
		ThresholdHistory entry = thresholdHistoryRepository
				.findFirstByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP).orElseThrow();
		assertThat(entry.getSetBy()).isNull();
	}

	@Test
	void ledgerForExposesCurrentFromDistinctFromEffectiveFrom() {
		// The history screen's "effective from" date must be currentFrom, not effectiveFrom -
		// see ThresholdHistory.getCurrentFrom()'s Javadoc for why a row's own activity date can
		// differ from the date it actually became current.
		User athlete = newAthlete("ledger-current-from@example.cc");
		Activity better = newPowerActivity(athlete, Instant.parse("2026-01-01T07:00:00Z"), 250, 1200);
		Activity worse = newPowerActivity(athlete, Instant.parse("2026-01-09T07:00:00Z"), 220, 1200);
		newPowerActivity(athlete, Instant.parse("2026-04-25T07:00:00Z"), 999, 600); // trigger, too short to qualify

		thresholdHistoryService.rebuildHistory(athlete, ThresholdField.FTP, (a, b) -> { });
		List<com.cadence.api.athletes.dto.ThresholdHistoryEntryResponse> ledger =
				thresholdHistoryService.ledgerFor(athlete, ThresholdField.FTP);

		assertThat(ledger).hasSize(2);
		// Most recent first: worse (revealed later) comes before better.
		assertThat(ledger.get(0).sourceActivityId()).isEqualTo(worse.getId());
		assertThat(ledger.get(0).effectiveFrom()).isEqualTo(LocalDate.of(2026, 1, 9));
		assertThat(ledger.get(0).currentFrom()).isEqualTo(LocalDate.of(2026, 4, 25));
		assertThat(ledger.get(1).sourceActivityId()).isEqualTo(better.getId());
		assertThat(ledger.get(1).effectiveFrom()).isEqualTo(ledger.get(1).currentFrom());
		// Issue #483: both rows came from a rebuild replay, i.e. a real activity's effort.
		assertThat(ledger.get(0).kind()).isEqualTo(ThresholdHistoryKind.MEASURED);
		assertThat(ledger.get(1).kind()).isEqualTo(ThresholdHistoryKind.MEASURED);
	}

	@Test
	void recordManualValueSetsKindManual() {
		User athlete = newAthlete("manual-kind@example.cc");

		thresholdHistoryService.recordManualValue(athlete, ThresholdField.FTP, 250, null);

		ThresholdHistory entry = thresholdHistoryRepository
				.findFirstByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP).orElseThrow();
		assertThat(entry.getKind()).isEqualTo(ThresholdHistoryKind.MANUAL);
	}

	// --- rebuildHistoryFrom (issue #545) ---

	private List<String> measuredLedgerSnapshot(User athlete) {
		return thresholdHistoryRepository.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP)
				.stream()
				.filter(r -> r.getKind() == ThresholdHistoryKind.MEASURED)
				.sorted(java.util.Comparator.comparing(ThresholdHistory::getCurrentFrom).thenComparing(ThresholdHistory::getEffectiveFrom))
				.map(r -> r.getValueNumeric() + "@" + r.getEffectiveFrom() + "->" + r.getCurrentFrom())
				.toList();
	}

	private User expiredManualFtp(String label, LocalDate today) {
		User owner = newAthlete("equal-789-" + label + "@example.cc");
		owner.setFtp(296);
		userRepository.save(owner);
		newEntry(owner, ThresholdField.FTP, 296, today.minusDays(168), ThresholdHistoryKind.MANUAL);
		return owner;
	}

	@ParameterizedTest
	@ValueSource(ints = {-1, 0, 1})
	void equalFtpAfterExpiryInEitherOrder(int offset) {
		LocalDate today = LocalDate.now();
		User owner = expiredManualFtp("order-" + offset, today);
		Instant start = today.atTime(7, 0).toInstant(ZoneOffset.UTC);
		newPowerActivity(owner, start.minusSeconds(121 * 86400L), 219, 1200);
		Activity winner = newPowerActivity(owner, start, 312, 1200);
		if (offset != 0) {
			newPowerActivity(owner, start.plusSeconds(offset), 100, 60);
		}
		var full = calculator.replayFullHistory(owner, ThresholdField.FTP);
		assertThat(full).containsExactly(new ThresholdHistoryCalculator.ThresholdHistoryEntry(
				ThresholdField.FTP, 296, winner.getId(), today, today));
		assertThat(calculator.replayFrom(owner, ThresholdField.FTP, today)).isEqualTo(full);
	}

	@Test
	void equalFtpPromotesTiedRideOnlyAfterExpiry() {
		User owner = newAthlete("equal-789-tie@example.cc");
		LocalDate today = LocalDate.now();
		Instant start = today.atTime(7, 0).toInstant(ZoneOffset.UTC);
		Activity first = newPowerActivity(owner, start.minusSeconds(120 * 86400L), 295, 1200);
		Activity second = newPowerActivity(owner, start.minusSeconds(70 * 86400L), 295, 1200);
		newPowerActivity(owner, start, 100, 60);
		var full = calculator.replayFullHistory(owner, ThresholdField.FTP);
		assertThat(full).containsExactly(
				new ThresholdHistoryCalculator.ThresholdHistoryEntry(ThresholdField.FTP, 280, first.getId(),
						today.minusDays(120), today.minusDays(120)),
				new ThresholdHistoryCalculator.ThresholdHistoryEntry(ThresholdField.FTP, 280, second.getId(),
						today.minusDays(70), today));
		assertThat(calculator.replayFrom(owner, ThresholdField.FTP, today)).containsExactly(full.get(1));
	}

	@ParameterizedTest
	@ValueSource(booleans = {false, true})
	void equalFtpRenewsExpiredSource(boolean refresh) {
		LocalDate today = LocalDate.now();
		User owner = expiredManualFtp("renew-" + refresh, today);
		Instant start = today.atTime(7, 0).toInstant(ZoneOffset.UTC);
		newPowerActivity(owner, start.minusSeconds(130 * 86400L), 100, 60);
		Activity ride = newPowerActivity(owner, start, 312, 1200);
		assertThat(thresholdHistoryService.isStale(owner, ThresholdField.FTP, today)).isTrue();
		if (refresh) {
			assertThat(thresholdHistoryService.refreshField(owner, ThresholdField.FTP)).isTrue();
		}
		else {
			thresholdHistoryService.recomputeForActivity(ride);
		}
		assertThat(thresholdHistoryService.isStale(owner, ThresholdField.FTP, today)).isFalse();
		thresholdHistoryService.recomputeForActivity(ride);
		assertThat(thresholdHistoryService.refreshField(owner, ThresholdField.FTP)).isFalse();
		var measured = measuredLedgerSnapshot(owner);
		assertThat(measured).containsExactly("296@" + today + "->" + today);
		thresholdHistoryService.rebuildHistory(owner, ThresholdField.FTP, (a, b) -> { });
		assertThat(measuredLedgerSnapshot(owner)).isEqualTo(measured);
	}

	private User uploadAthlete(String label) {
		User owner = newAthlete("upload-replay-" + label + "@example.cc");
		owner.setThresholdWindowDays(14);
		return userRepository.save(owner);
	}

	private Activity uploadRide(User owner, int day, int power) {
		Instant start = LocalDate.now(ZoneOffset.UTC).minusDays(14 - day).atStartOfDay(ZoneOffset.UTC).toInstant();
		Activity ride = newPowerActivity(owner, start, power, 1200);
		thresholdHistoryService.recomputeForActivity(ride);
		return ride;
	}

	private void checkUploadTail(User owner, int power, int expected) {
		Activity probe = uploadRide(owner, 25, power);
		LocalDate start = ThresholdHistoryCalculator.dateOf(probe);
		var tail = calculator.replayFullHistory(owner, ThresholdField.FTP).stream()
				.filter(entry -> !entry.currentFrom().isBefore(start)).toList();
		assertThat(tail).singleElement().satisfies(entry -> {
			assertThat(entry.activityId()).isEqualTo(probe.getId());
			assertThat(entry.value()).isEqualTo((double) expected);
		});
		assertThat(calculator.replayFrom(owner, ThresholdField.FTP, start)).isEqualTo(tail);
	}

	@Test
	void windowCountsFinalSampleAfterClockJump() {
		User owner = uploadAthlete("clock");
		LocalDate day = LocalDate.now(ZoneOffset.UTC);
		Instant start = day.atStartOfDay(ZoneOffset.UTC).toInstant();
		Activity ride = newPowerActivity(owner, start, 200, 1199);
		Record last = new Record();
		last.setId(new RecordId(ride.getId(), start.plusSeconds(49 * 3600)));
		last.setActivity(ride);
		last.setT(1199);
		last.setPower(200);
		recordRepository.save(last);

		var candidate = calculator.currentWindowValue(owner, ThresholdField.FTP, day);
		assertThat(candidate).isNotNull();
		assertThat(candidate.impliedValue()).isEqualTo(190);
		assertThat(calculator.candidateStatuses(owner, ThresholdField.FTP, day, day))
				.extracting(ThresholdHistoryCalculator.CandidateStatusEntry::impliedValue).containsExactly(190.0);
		owner.setThresholdDecayEnabled(true);
		assertThat(decayRecomputeService.simulateSuffixSteps(owner, ThresholdField.FTP, day, day))
				.singleElement().satisfies(step -> {
					assertThat(step.activityId()).isEqualTo(ride.getId());
					assertThat(step.value()).isEqualTo(190);
				});
		owner.setThresholdDecayEnabled(false);
		owner.setFtp(74);
		assertThat(calculator.rejectedCandidates(owner, ThresholdField.FTP, day))
				.extracting(ThresholdHistoryCalculator.RejectedCandidate::activityId).containsExactly(ride.getId());
	}

	@Test
	void deleteMultisportParentInvalidatesLaterWinner() {
		User owner = uploadAthlete("delete-parent");
		uploadRide(owner, 1, 189);
		Activity leg = uploadRide(owner, 3, 242);
		Activity parent = new Activity();
		parent.setAthlete(owner);
		parent.setSport(Sport.MULTISPORT);
		parent.setName("Triathlon");
		parent.setStartDate(leg.getStartDate());
		parent.setMovingTime(3600);
		leg.setParentActivity(activityRepository.save(parent));
		activityRepository.save(leg);
		uploadRide(owner, 5, 305);
		thresholdHistoryService.rebuildHistory(owner, ThresholdField.FTP, (i, total) -> { });
		activityService.deleteActivity(parent.getId());
		assertThat(activityRepository.existsById(leg.getId())).isFalse();
		checkUploadTail(owner, 211, 200);
	}

	@Test
	void deleteInvalidatesLaterWinner() {
		User owner = uploadAthlete("delete");
		uploadRide(owner, 1, 189);
		Activity middle = uploadRide(owner, 3, 242);
		uploadRide(owner, 5, 305);
		thresholdHistoryService.rebuildHistory(owner, ThresholdField.FTP, (i, total) -> { });
		activityService.deleteActivity(middle.getId());
		checkUploadTail(owner, 211, 200);
	}

	@Test
	void acceptAndUndoInvalidateLaterWinners() {
		User owner = uploadAthlete("accept");
		Activity first = uploadRide(owner, 1, 189);
		Activity rejected = uploadRide(owner, 3, 316);
		Activity best = uploadRide(owner, 5, 211);
		thresholdHistoryService.rebuildHistory(owner, ThresholdField.FTP, (i, total) -> { });
		assertThat(lastAnchor(owner)).isEqualTo(best.getId());
		assertThat(suggestions.accept(owner, "ftp:rejected:" + rejected.getId())).isNotNull();
		assertThat(lastAnchor(owner)).isEqualTo(first.getId());

		Activity later = uploadRide(owner, 6, 326);
		thresholdHistoryService.rebuildHistory(owner, ThresholdField.FTP, (i, total) -> { });
		assertThat(lastAnchor(owner)).isEqualTo(later.getId());
		suggestions.undoAccept(owner, ThresholdField.FTP, rejected.getId());
		assertThat(lastAnchor(owner)).isEqualTo(first.getId());
	}

	private String lastAnchor(User owner) {
		return thresholdHistoryRepository.findReplayAnchor(owner.getId(), ThresholdField.FTP,
				ThresholdHistoryKind.MEASURED, LocalDate.now(ZoneOffset.UTC)).orElseThrow().getSourceActivity().getId();
	}

	@Test
	void uploadOrderDoesNotDetermineReplayReference() {
		User owner = uploadAthlete("order");
		uploadRide(owner, 5, 316); // 300 W wins on upload but fails against the earlier 180 W ride.
		uploadRide(owner, 1, 189);
		checkUploadTail(owner, 205, 195);
	}

	@Test
	void uploadBeforeARebuiltWinnerInvalidatesIt() {
		User owner = uploadAthlete("rebuilt");
		uploadRide(owner, 5, 316);
		thresholdHistoryService.rebuildHistory(owner, ThresholdField.FTP, (i, total) -> { });
		uploadRide(owner, 1, 189);
		checkUploadTail(owner, 205, 195);
	}

	@Test
	void uploadWinnerInvalidatedByBackdatedCorrection() {
		User owner = uploadAthlete("correction");
		Activity first = uploadRide(owner, 1, 189);
		Activity later = uploadRide(owner, 5, 237);
		thresholdHistoryService.rebuildHistory(owner, ThresholdField.FTP, (i, total) -> { });
		LocalDate today = LocalDate.now(ZoneOffset.UTC);
		assertThat(thresholdHistoryRepository.findReplayAnchor(owner.getId(), ThresholdField.FTP,
				ThresholdHistoryKind.MEASURED, today).orElseThrow().getSourceActivity().getId()).isEqualTo(later.getId());

		// The correction rules out the 225 W ride. Only the earlier 180 W winner is still safe.
		thresholdHistoryService.recordManualValue(owner, ThresholdField.FTP, 130, null, owner,
				today.minusDays(11), false, false);
		assertThat(thresholdHistoryRepository.findReplayAnchor(owner.getId(), ThresholdField.FTP,
				ThresholdHistoryKind.MEASURED, today).orElseThrow().getSourceActivity().getId()).isEqualTo(first.getId());
		checkUploadTail(owner, 158, 150);
	}

	@Test
	void uploadAfterLowerManualEditDoesNotDetermineReplayReference() {
		User owner = uploadAthlete("manual");
		uploadRide(owner, 1, 264); // 251 W stays best in replay.
		thresholdHistoryService.recordManualValue(owner, ThresholdField.FTP, 180, null, owner,
				LocalDate.now(ZoneOffset.UTC).minusDays(12), false, false);
		uploadRide(owner, 5, 237); // 225 W wins against the upload profile.
		checkUploadTail(owner, 326, 310);
	}

	@Test
	void rebuildHistoryFromRetainsFutureDatedWinner() {
		User athlete = newAthlete("threshold-history-740@example.cc");
		athlete.setThresholdWindowDays(14);
		userRepository.save(athlete);
		LocalDate today = LocalDate.now(ZoneOffset.UTC);
		// Force a measured restart point before the scan, then a winner beyond today.
		newPowerActivity(athlete, today.minusDays(30).atStartOfDay(ZoneOffset.UTC).toInstant(), 200, 1200);
		newPowerActivity(athlete, today.plusDays(7).atStartOfDay(ZoneOffset.UTC).toInstant(), 240, 1200);
		thresholdHistoryService.rebuildHistory(athlete, ThresholdField.FTP, (a, b) -> { });
		List<String> full = measuredLedgerSnapshot(athlete);
		assertThat(full).hasSize(2);

		thresholdHistoryService.rebuildHistoryFrom(athlete, ThresholdField.FTP, today, (a, b) -> { });

		assertThat(measuredLedgerSnapshot(athlete)).isEqualTo(full);
		assertThat(athlete.getFtp()).isEqualTo(228);
	}

	@Test
	void rebuildHistoryFromMatchesAFullRebuildAfterADuplicateChange() {
		// Issue #545's acceptance criterion: for a randomized history, rebuilding from the
		// changed activity's date yields exactly the same ledger (and cached profile value) as a
		// full rebuild. Fixed seed - the geometry is meant to be reproducible, not exhaustive;
		// the targeted seed-boundary cases live in ThresholdHistoryCalculatorTest.
		User athlete = newAthlete("threshold-history-from-differential@example.cc");
		athlete.setThresholdWindowDays(42); // short window: several aging cycles inside the span
		userRepository.save(athlete);

		java.util.Random random = new java.util.Random(545L);
		Instant base = Instant.parse("2026-01-01T07:00:00Z");
		List<Activity> qualifying = new java.util.ArrayList<>();
		for (int i = 0; i < 52; i++) {
			int dayOffset = random.nextInt(150);
			boolean tooShort = i < 6; // no qualifying effort - pure window/aging triggers
			int power = 180 + random.nextInt(141); // implied FTP lands in ~171-304
			Instant start = base.plusSeconds(dayOffset * 86400L + random.nextInt(6) * 3600L);
			Activity activity = newPowerActivity(athlete, start, power, tooShort ? 600 : 1200);
			if (!tooShort) {
				qualifying.add(activity);
			}
		}

		// A backdated manual row in the middle of the history - exercises replayFrom's manual
		// phantom seeding (it can win some windows, so the "manual wins without an entry" path
		// must stay in sync between the two rebuilds).
		ThresholdHistory manual = new ThresholdHistory();
		manual.setAthlete(athlete);
		manual.setField(ThresholdField.FTP);
		manual.setValueNumeric(200);
		manual.setEffectiveFrom(LocalDate.of(2026, 3, 1));
		manual.setCurrentFrom(LocalDate.of(2026, 3, 1));
		manual.setKind(ThresholdHistoryKind.MANUAL);
		thresholdHistoryRepository.save(manual);

		// A correction-only row too (issue #494) - exercises the new sanity-reference seeding
		// path, so rebuildHistoryFrom must agree with a full rebuild on whether it affects which
		// later activities qualify, not just on the manual-phantom path above.
		ThresholdHistory correction = new ThresholdHistory();
		correction.setAthlete(athlete);
		correction.setField(ThresholdField.FTP);
		correction.setValueNumeric(210);
		correction.setEffectiveFrom(LocalDate.of(2026, 2, 1));
		correction.setCurrentFrom(LocalDate.of(2026, 2, 1));
		correction.setKind(ThresholdHistoryKind.MANUAL);
		correction.setCorrectionOnly(true);
		thresholdHistoryRepository.save(correction);

		// Establish the pre-change ledger, then mark a random qualifying activity as a duplicate
		// of another one (direct FK - the point is to compare the two rebuild paths, not
		// markDuplicate's own validation).
		thresholdHistoryService.rebuildHistory(athlete, ThresholdField.FTP, (a, b) -> { });
		List<String> before = measuredLedgerSnapshot(athlete);

		Activity changed = qualifying.get(random.nextInt(qualifying.size()));
		Activity primary = qualifying.get(random.nextInt(qualifying.size()));
		if (primary.getId().equals(changed.getId())) {
			primary = qualifying.get((qualifying.indexOf(primary) + 1) % qualifying.size());
		}
		LocalDate fromDate = changed.getStartDate().atZone(java.time.ZoneOffset.UTC).toLocalDate();
		changed.setPrimaryActivity(primary);
		activityRepository.save(changed);

		// Path 1: the historical full rebuild.
		thresholdHistoryService.rebuildHistory(athlete, ThresholdField.FTP, (a, b) -> { });
		List<String> full = measuredLedgerSnapshot(athlete);
		Integer ftpAfterFull = athlete.getFtp();

		// Reset to the pre-change state (and sanity-check the reset is exact).
		changed.setPrimaryActivity(null);
		activityRepository.save(changed);
		thresholdHistoryService.rebuildHistory(athlete, ThresholdField.FTP, (a, b) -> { });
		assertThat(measuredLedgerSnapshot(athlete)).isEqualTo(before);

		// Path 2: the from-date rebuild, starting at the changed activity's own date.
		changed.setPrimaryActivity(primary);
		activityRepository.save(changed);
		thresholdHistoryService.rebuildHistoryFrom(athlete, ThresholdField.FTP, fromDate, (a, b) -> { });
		List<String> from = measuredLedgerSnapshot(athlete);

		assertThat(from).isEqualTo(full);
		assertThat(athlete.getFtp()).isEqualTo(ftpAfterFull);
	}

	@Test
	void rebuildHistoryFromLeavesEarlierRowsAndTheirRatingsUntouched() {
		// The other half of the acceptance criterion: a duplicate change on a recent activity
		// does work proportional to the tail - rows with currentFrom before the changed date are
		// not even deleted, so activities rated against them keep their stored TSS/intensity.
		User athlete = newAthlete("threshold-history-from-tail-only@example.cc");
		athlete.setThresholdWindowDays(42);
		userRepository.save(athlete);

		// old (230W) defines the ledger until it ages out of the 42-day window; recent (260W)
		// then takes over with its own row. Demoting recent to a duplicate must rewrite only
		// that tail (primary's weaker effort takes over) - old's row and rating stay put.
		Activity old = newPowerActivity(athlete, Instant.parse("2026-01-05T07:00:00Z"), 230, 1200);
		Activity recent = newPowerActivity(athlete, Instant.parse("2026-04-15T07:00:00Z"), 260, 1200);
		Activity primary = newPowerActivity(athlete, Instant.parse("2026-04-15T08:00:00Z"), 230, 1200);

		thresholdHistoryService.rebuildHistory(athlete, ThresholdField.FTP, (a, b) -> { });
		LocalDate oldRowCurrentFrom = thresholdHistoryRepository.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP)
				.stream()
				.filter(r -> r.getKind() == ThresholdHistoryKind.MEASURED && r.getSourceActivity().getId().equals(old.getId()))
				.map(ThresholdHistory::getCurrentFrom)
				.findFirst()
				.orElseThrow();

		Integer oldTssBefore = tssRecomputeService.recomputeForActivity(old.getId());
		recent.setPrimaryActivity(primary); // recent becomes a duplicate of primary
		activityRepository.save(recent);

		LocalDate fromDate = recent.getStartDate().atZone(java.time.ZoneOffset.UTC).toLocalDate();
		assertThat(fromDate).isAfter(oldRowCurrentFrom); // the old row is strictly before the change

		thresholdHistoryService.rebuildHistoryFrom(athlete, ThresholdField.FTP, fromDate, (a, b) -> { });

		// The old row survived the tail rebuild untouched...
		List<ThresholdHistory> afterRows = thresholdHistoryRepository.findByAthleteIdAndFieldOrderByEffectiveFromDescIdDesc(athlete.getId(), ThresholdField.FTP);
		assertThat(afterRows.stream()
				.filter(r -> r.getKind() == ThresholdHistoryKind.MEASURED && r.getSourceActivity().getId().equals(old.getId()))
				.map(ThresholdHistory::getCurrentFrom)
				.findFirst())
				.isPresent();
		// ...and the old activity's rating is exactly what it was (its reference didn't move).
		assertThat(tssRecomputeService.recomputeForActivity(old.getId())).isEqualTo(oldTssBefore);
	}
}
