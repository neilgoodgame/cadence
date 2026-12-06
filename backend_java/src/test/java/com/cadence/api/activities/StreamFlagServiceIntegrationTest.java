package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.cadence.api.activities.ActivityStreamFlagService.FlagSegment;
import com.cadence.api.activities.ActivityStreamFlagService.Kind;
import com.cadence.api.activities.ActivityStreamFlagService.StreamFlagsResult;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.common.error.ValidationException;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;

/** Issue #540 (phase 6): mirrors backend's activities/tests/test_stream_flag_service.py -
 * ActivityStreamFlagService.detectStreamFlags, dispatching to each detector and normalizing its
 * output into one FlagSegment shape. */
class StreamFlagServiceIntegrationTest extends IntegrationTest {

	private static final Instant START = Instant.parse("2026-06-01T18:00:00Z");

	@Autowired
	private ActivityStreamFlagService streamFlagService;
	@Autowired
	private ActivitySourceService sourceService;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private UserRepository userRepository;

	private User newAthlete(String email) {
		User user = new User();
		user.setEmail(email);
		user.setName("Athlete");
		user.setPassword("irrelevant-for-this-test");
		return userRepository.save(user);
	}

	private Activity newActivity(User athlete, String name, String device) {
		Activity activity = new Activity();
		activity.setAthlete(athlete);
		activity.setSport(Sport.RUN);
		activity.setName(name);
		activity.setDevice(device);
		activity.setStartDate(START);
		return activityRepository.save(activity);
	}

	private void addRecordsWith(Activity activity, int count, java.util.function.BiConsumer<Record, Integer> customize) {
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
	}

	private void addConstant(Activity activity, int count, String field, int value) {
		addRecordsWith(activity, count, (record, t) -> ActivityMergeApplyService.setRecordFieldValue(record, field, value));
	}

	@Test
	void contactLossPowerDelegatesToDropoutDetection() {
		User athlete = newAthlete("java-flags-power-dropout@example.cc");
		Activity target = newActivity(athlete, "Target", "Edge 530");
		Activity source = newActivity(athlete, "Source", "Favero Assioma");
		addRecordsWith(target, 10, (record, t) -> record.setPower(t == 4 || t == 5 ? 0 : 200));
		addConstant(source, 10, "power", 220);
		ActivitySourceService.AttachResult attach = sourceService.attachStream(target.getId(), source.getId(), "power",
				0, false, null);

		StreamFlagsResult result = streamFlagService.detectStreamFlags(target.getId(), "power", Kind.CONTACT_LOSS,
				attach.sourceId());

		assertThat(result.field()).isEqualTo("power");
		assertThat(result.kind()).isEqualTo(Kind.CONTACT_LOSS);
		assertThat(result.segments()).containsExactly(new FlagSegment(4, 5, true, List.of("contact_loss"), null));
	}

	@Test
	void contactLossHeartrateDelegatesToImplausibleJumpDetection() {
		User athlete = newAthlete("java-flags-hr-jump@example.cc");
		Activity target = newActivity(athlete, "Target", "Epix");
		Activity source = newActivity(athlete, "Source", "Tickr");
		addRecordsWith(target, 10, (record, t) -> record.setHeartrate(t == 4 || t == 5 ? 180 : 80));
		addConstant(source, 10, "heartrate", 150);
		ActivitySourceService.AttachResult attach = sourceService.attachStream(target.getId(), source.getId(),
				"heartrate", 0, false, "strap");

		StreamFlagsResult result = streamFlagService.detectStreamFlags(target.getId(), "heartrate", Kind.CONTACT_LOSS,
				attach.sourceId());

		assertThat(result.segments()).containsExactly(new FlagSegment(4, 5, true, List.of("contact_loss"), null));
	}

	@Test
	void contactLossRejectsAnUnsupportedField() {
		User athlete = newAthlete("java-flags-bad-field@example.cc");
		Activity target = newActivity(athlete, "Target", "Edge 530");
		addConstant(target, 10, "power", 200);

		assertThatThrownBy(
				() -> streamFlagService.detectStreamFlags(target.getId(), "distance_km", Kind.CONTACT_LOSS, null))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void cadenceLockDelegatesToCadenceLockDetection() {
		User athlete = newAthlete("java-flags-cadence-lock@example.cc");
		Activity target = newActivity(athlete, "Target", "Epix");
		Activity source = newActivity(athlete, "Source", "Tickr");
		addLock(target, 60);
		addConstant(source, 60, "heartrate", 120);
		ActivitySourceService.AttachResult attach = sourceService.attachStream(target.getId(), source.getId(),
				"heartrate", 0, false, "strap");

		StreamFlagsResult result = streamFlagService.detectStreamFlags(target.getId(), "heartrate", Kind.CADENCE_LOCK,
				attach.sourceId());

		assertThat(result.segments()).containsExactly(new FlagSegment(0, 59, true, List.of("cadence_lock"), 2));
	}

	/** HR = 2 x cadence (160 on 80) for count seconds. */
	private void addLock(Activity activity, int count) {
		addRecordsWith(activity, count, (record, t) -> {
			record.setHeartrate(160);
			record.setCadence(80);
		});
	}

	@Test
	void cadenceLockWithoutAReferenceIsFlaggedUnconfirmed() {
		User athlete = newAthlete("java-flags-cadence-lock-noref@example.cc");
		Activity target = newActivity(athlete, "Target", "Epix");
		addLock(target, 60);

		StreamFlagsResult result = streamFlagService.detectStreamFlags(target.getId(), "heartrate", Kind.CADENCE_LOCK,
				null);

		assertThat(result.segments()).containsExactly(new FlagSegment(0, 59, false, List.of("cadence_lock"), 2));
	}

	/** HR genuinely at step rate (the strap reads the same): not a lock. */
	@Test
	void aReferenceThatAgreesWithThePrimaryDropsTheSegment() {
		User athlete = newAthlete("java-flags-cadence-lock-agree@example.cc");
		Activity target = newActivity(athlete, "Target", "Epix");
		Activity source = newActivity(athlete, "Source", "Tickr");
		addLock(target, 60);
		addConstant(source, 60, "heartrate", 161);
		ActivitySourceService.AttachResult attach = sourceService.attachStream(target.getId(), source.getId(),
				"heartrate", 0, false, "strap");

		assertThat(streamFlagService.detectStreamFlags(target.getId(), "heartrate", Kind.CADENCE_LOCK,
				attach.sourceId()).segments()).isEmpty();
	}

	@Test
	void hrModelNeedsPower() {
		User athlete = newAthlete("java-flags-hr-model-no-power@example.cc");
		Activity target = newActivity(athlete, "Target", "Epix");
		addConstant(target, 60, "heartrate", 150);

		assertThatThrownBy(() -> streamFlagService.detectStreamFlags(target.getId(), "heartrate", Kind.HR_MODEL, null))
				.isInstanceOf(ValidationException.class);
	}

	/** HR = 60 + 0.4 x power smoothed over 45 s, power alternating 160/260 W every 300 s, +40 bpm
	 * in block. */
	private void addModelFollowingRecords(Activity activity, int count, int blockStart, int blockEnd) {
		double alpha = 1 - Math.exp(-1.0 / 45);
		double[] smoothed = { 0.0 };
		addRecordsWith(activity, count, (record, t) -> {
			int power = (t / 300) % 2 == 0 ? 160 : 260;
			smoothed[0] += alpha * (power - smoothed[0]);
			// Python's round() is banker's rounding; Math.rint matches it.
			int hr = (int) Math.rint(60 + 0.4 * smoothed[0]) + (t >= blockStart && t < blockEnd ? 40 : 0);
			record.setPower(power);
			record.setHeartrate(hr);
		});
	}

	private Activity newActivityAt(User athlete, String name, Instant start) {
		Activity activity = newActivity(athlete, name, "Edge 530");
		activity.setStartDate(start);
		return activityRepository.save(activity);
	}

	@Test
	void hrModelFlagsABlockAndReturnsItsFit() {
		User athlete = newAthlete("java-flags-hr-model-block@example.cc");
		Activity target = newActivity(athlete, "Target", "Edge 530");
		addModelFollowingRecords(target, 1500, 900, 1000);

		StreamFlagsResult result = streamFlagService.detectStreamFlags(target.getId(), "heartrate", Kind.HR_MODEL, null);

		assertThat(result.segments()).containsExactly(new FlagSegment(900, 999, false, List.of("hr_model"), null));
		assertThat(result.model().fitSource()).isEqualTo("activity");
		assertThat(result.model().b()).isCloseTo(0.4, org.assertj.core.data.Offset.offset(0.05));
	}

	@Test
	void hrModelFallsBackToRecentActivitiesForAShortOne() {
		User athlete = newAthlete("java-flags-hr-model-recent@example.cc");
		for (int daysBefore : new int[] { 3, 6 }) {
			Activity earlier = newActivityAt(athlete, "Earlier", START.minus(java.time.Duration.ofDays(daysBefore)));
			addModelFollowingRecords(earlier, 1500, 0, 0);
		}
		Activity target = newActivity(athlete, "Target", "Edge 530");
		addModelFollowingRecords(target, 400, 250, 320);

		StreamFlagsResult result = streamFlagService.detectStreamFlags(target.getId(), "heartrate", Kind.HR_MODEL, null);

		assertThat(result.model().fitSource()).isEqualTo("recent");
		assertThat(result.segments()).containsExactly(new FlagSegment(250, 319, false, List.of("hr_model"), null));
	}

	@Test
	void hrModelWithTooLittleDataAnywhereIsSkipped() {
		User athlete = newAthlete("java-flags-hr-model-skip@example.cc");
		Activity target = newActivity(athlete, "Target", "Edge 530");
		addModelFollowingRecords(target, 300, 0, 0);

		StreamFlagsResult result = streamFlagService.detectStreamFlags(target.getId(), "heartrate", Kind.HR_MODEL, null);

		assertThat(result.segments()).isEmpty();
		assertThat(result.model()).isNull();
		assertThat(result.skipped()).containsExactly("hr_model");
	}

	@Test
	void spikeFlagsASingleHeartrateGlitch() {
		User athlete = newAthlete("java-flags-spike-hr@example.cc");
		Activity target = newActivity(athlete, "Target", "Epix");
		addRecordsWith(target, 120, (record, t) -> record.setHeartrate(t == 60 ? 178 : 155));

		assertThat(streamFlagService.detectStreamFlags(target.getId(), "heartrate", Kind.SPIKE, null).segments())
				.containsExactly(new FlagSegment(60, 60, false, List.of("spike"), null));
	}

	@Test
	void primaryAsReferenceIsRejectedForReferenceFreeKinds() {
		User athlete = newAthlete("java-flags-primary-ref@example.cc");
		Activity target = newActivity(athlete, "Target", "Epix");

		assertThatThrownBy(
				() -> streamFlagService.detectStreamFlags(target.getId(), "heartrate", Kind.CADENCE_LOCK, "primary"))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void recentPoolIsTenEvenWhenTheTargetsPrimaryIsInTheWindow() {
		User athlete = newAthlete("java-flags-pool@example.cc");
		List<Activity> earlier = new java.util.ArrayList<>();
		for (int daysBefore = 1; daysBefore <= 12; daysBefore++) {
			earlier.add(newActivityAt(athlete, "Earlier", START.minus(java.time.Duration.ofDays(daysBefore))));
		}
		Activity target = newActivity(athlete, "Target", "Epix");

		for (String excludedId : new String[] { target.getId(), earlier.get(0).getId() }) {
			assertThat(activityRepository
					.findTop10ByAthleteIdAndSportAndStartDateGreaterThanEqualAndStartDateLessThanAndPrimaryActivityIsNullAndIdNotOrderByStartDateDesc(
							athlete.getId(), target.getSport(), START.minus(java.time.Duration.ofDays(30)), START, excludedId))
					.hasSize(10).extracting(Activity::getId).doesNotContain(excludedId);
		}
	}

	@Test
	void hrModelIsSkippedForAMultisportSession() {
		User athlete = newAthlete("java-flags-multisport-model@example.cc");
		Activity target = newActivity(athlete, "Target", "Edge 530");
		target.setSport(Sport.MULTISPORT);
		activityRepository.save(target);
		addModelFollowingRecords(target, 900, 400, 500);

		for (Kind kind : new Kind[] { Kind.HR_MODEL, Kind.ALL }) {
			StreamFlagsResult result = streamFlagService.detectStreamFlags(target.getId(), "heartrate", kind, null);

			assertThat(result.segments()).isEmpty();
			assertThat(result.model()).isNull();
			assertThat(result.skipped()).contains("hr_model");
		}
	}

	@Test
	void cadenceLockIsSkippedForARide() {
		User athlete = newAthlete("java-flags-bike-lock@example.cc");
		Activity target = newActivity(athlete, "Target", "Edge 530");
		target.setSport(Sport.BIKE);
		activityRepository.save(target);
		addRecordsWith(target, 90, (record, t) -> {
			record.setHeartrate(160);
			record.setCadence(80);
		});

		for (Kind kind : new Kind[] { Kind.CADENCE_LOCK, Kind.ALL }) {
			StreamFlagsResult result = streamFlagService.detectStreamFlags(target.getId(), "heartrate", kind, null);

			assertThat(result.segments()).isEmpty();
			assertThat(result.skipped()).contains("cadence_lock");
		}
	}

	@Test
	void spikeRejectsCadence() {
		User athlete = newAthlete("java-flags-spike-cadence@example.cc");
		Activity target = newActivity(athlete, "Target", "Epix");
		addConstant(target, 60, "cadence", 80);

		assertThatThrownBy(() -> streamFlagService.detectStreamFlags(target.getId(), "cadence", Kind.SPIKE, null))
				.isInstanceOf(ValidationException.class);
	}

	/** A lock with a glitch inside it, no power: one segment - the glitch is folded into the lock
	 * (spikeAdjacentS) rather than listed as a spike - and hr_model reported as skipped rather than
	 * failing the whole request. */
	@Test
	void allMergesOverlappingKindsAndReportsSkipped() {
		User athlete = newAthlete("java-flags-all@example.cc");
		Activity target = newActivity(athlete, "Target", "Epix");
		addRecordsWith(target, 300, (record, t) -> {
			record.setHeartrate(t == 100 ? 178 : (t < 200 ? 160 : 120));
			record.setCadence(80);
		});

		StreamFlagsResult result = streamFlagService.detectStreamFlags(target.getId(), "heartrate", Kind.ALL, null);

		assertThat(result.segments())
				.containsExactly(new FlagSegment(0, 199, false, List.of("cadence_lock"), 2));
		assertThat(result.skipped()).containsExactly("hr_model");
	}

	@Test
	void paramsAreValidatedAndAnEvenWindowIsRoundedUpToOdd() {
		assertThatThrownBy(() -> ActivityStreamFlagService.FlagParams.of(null, null, null, null, null, 1000, null, null, null, null, null))
				.isInstanceOf(ValidationException.class);
		assertThat(ActivityStreamFlagService.FlagParams.of(null, null, null, null, null, 20, null, null, null, null, null).windowS())
				.isEqualTo(21);
	}

	@Test
	void cadenceLockRejectsAFieldOtherThanHeartrate() {
		User athlete = newAthlete("java-flags-cadence-lock-bad-field@example.cc");
		Activity target = newActivity(athlete, "Target", "Edge 530");
		addConstant(target, 10, "power", 200);

		assertThatThrownBy(() -> streamFlagService.detectStreamFlags(target.getId(), "power", Kind.CADENCE_LOCK, null))
				.isInstanceOf(ValidationException.class);
	}
}
