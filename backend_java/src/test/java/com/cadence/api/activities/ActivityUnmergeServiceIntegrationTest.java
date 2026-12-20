package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.assertj.core.api.Assertions.within;

import com.cadence.api.activities.ActivityMergeApplyService.NullPolicy;
import com.cadence.api.athletes.BikePowerSource;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.common.error.UnprocessableEntityException;
import com.cadence.api.gear.Bike;
import com.cadence.api.gear.BikeRepository;
import com.cadence.api.gear.Component;
import com.cadence.api.gear.ComponentInstallation;
import com.cadence.api.gear.ComponentInstallationRepository;
import com.cadence.api.gear.ComponentRepository;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.uploads.Upload;
import com.cadence.api.uploads.UploadRepository;
import com.cadence.api.uploads.UploadService;
import com.cadence.api.uploads.UploadStatus;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.io.InputStream;
import java.time.Duration;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.mock.web.MockMultipartFile;

/** Issue #501 (phase 1, part 5): mirrors backend's activities/tests/test_unmerge_service.py. */
class ActivityUnmergeServiceIntegrationTest extends IntegrationTest {

	@Autowired
	private ActivityMergeService mergeService;
	@Autowired
	private ActivityUnmergeService unmergeService;
	@Autowired
	private UploadService uploadService;
	@Autowired
	private UploadRepository uploadRepository;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private MergeRepository mergeRepository;
	@Autowired
	private UserRepository userRepository;
	@Autowired
	private ActivitySourceRepository sourceRepository;
	@Autowired
	private ActivitySourceService sourceService;
	@Autowired
	private ActivityService activityService;
	@Autowired
	private BikeRepository bikeRepository;
	@Autowired
	private ComponentRepository componentRepository;
	@Autowired
	private ComponentInstallationRepository installationRepository;

	private User newAthlete(String email) {
		User user = new User();
		user.setEmail(email);
		user.setName("Athlete");
		user.setPassword("irrelevant-for-this-test");
		return userRepository.save(user);
	}

	/** A real, ingested-from-a-file activity - unlike a hand-built one, this has a genuine
	 * Upload row with a stored path, so undoMerge can actually re-parse it. */
	private Activity uploadedTarget(User athlete) throws Exception {
		byte[] fitBytes;
		try (InputStream in = getClass().getClassLoader()
				.getResourceAsStream("fit-fixtures/indoor_ride_zwift_core_sensor.fit")) {
			assertThat(in).isNotNull();
			fitBytes = in.readAllBytes();
		}
		MockMultipartFile file = new MockMultipartFile(
				"file", "indoor_ride_zwift_core_sensor.fit", "application/octet-stream", fitBytes);
		Upload upload = uploadService.createSingleUpload(athlete, file, null, null, null, null, null);
		return awaitReadyActivity(upload.getId());
	}

	private Activity awaitReadyActivity(String uploadId) throws InterruptedException {
		long deadline = System.currentTimeMillis() + Duration.ofSeconds(30).toMillis();
		while (System.currentTimeMillis() < deadline) {
			Upload current = uploadRepository.findById(uploadId).orElseThrow();
			if (current.getStatus() == UploadStatus.READY) {
				return activityRepository.findById(current.getActivity().getId()).orElseThrow();
			}
			if (current.getStatus() != UploadStatus.QUEUED && current.getStatus() != UploadStatus.PROCESSING) {
				throw new AssertionError("Upload finished in unexpected status: " + current.getStatus());
			}
			Thread.sleep(200);
		}
		throw new AssertionError("Timed out waiting for upload to finish processing");
	}

	private Activity sourceWithRecords(User athlete, Instant start, int count, int power) {
		Activity source = new Activity();
		source.setAthlete(athlete);
		source.setSport(Sport.BIKE);
		source.setName("Source");
		source.setStartDate(start);
		source = activityRepository.save(source);
		List<Record> records = new ArrayList<>();
		for (int t = 0; t < count; t++) {
			Record record = new Record();
			record.setId(new RecordId(source.getId(), start.plusSeconds(t)));
			record.setActivity(source);
			record.setT(t);
			record.setPower(power);
			records.add(record);
		}
		recordRepository.saveAll(records);
		return source;
	}

	private Bike newBike(User athlete, String name) {
		Bike bike = new Bike();
		bike.setAthlete(athlete);
		bike.setName(name);
		return bikeRepository.save(bike);
	}

	private Bike reload(Bike bike) {
		return bikeRepository.findById(bike.getId()).orElseThrow();
	}

	private void link(Activity activity, String bikeId) {
		activityService.updateActivity(activityRepository.findById(activity.getId()).orElseThrow(),
				Map.of("bike_id", bikeId));
	}

	private Component newComponent(User athlete, String type, String name) {
		Component component = new Component();
		component.setAthlete(athlete);
		component.setType(type);
		component.setName(name);
		return componentRepository.save(component);
	}

	private void fit(Component component, Bike bike, LocalDate from, LocalDate to) {
		ComponentInstallation installation = new ComponentInstallation();
		installation.setComponent(component);
		installation.setBike(bike);
		installation.setInstalledOn(from);
		installation.setRemovedOn(to);
		installationRepository.save(installation);
	}

	private Component reload(Component component) {
		return componentRepository.findById(component.getId()).orElseThrow();
	}

	@Test
	void restoresStreamAndActivityLevelFieldsAndMarksTheMergeUndone() throws Exception {
		User athlete = newAthlete("unmerge-restore@example.cc");
		Activity target = uploadedTarget(athlete);
		Integer originalAvgPower = target.getAvgPower();
		String originalName = target.getName();
		Activity source = sourceWithRecords(athlete, target.getStartDate(), 999, 500);

		ActivityMergeService.MergeResult result = mergeService.runMerge(target.getId(), source.getId(),
				List.of("power", "name"), NullPolicy.OVERWRITE, 0, false, false);
		Activity merged = activityRepository.findById(target.getId()).orElseThrow();
		assertThat(merged.getAvgPower()).isNotEqualTo(originalAvgPower);
		assertThat(merged.getName()).isEqualTo("Source");

		unmergeService.undoMerge(target.getId());

		Activity restored = activityRepository.findById(target.getId()).orElseThrow();
		assertThat(restored.getAvgPower()).isEqualTo(originalAvgPower);
		assertThat(restored.getName()).isEqualTo(originalName);
		Merge merge = mergeRepository.findById(result.mergeId()).orElseThrow();
		assertThat(merge.getUndoneAt()).isNotNull();
	}

	@Test
	void unhidesTheSourceWhenTheMergeHadHiddenIt() throws Exception {
		User athlete = newAthlete("unmerge-unhide@example.cc");
		Activity target = uploadedTarget(athlete);
		Activity source = sourceWithRecords(athlete, target.getStartDate(), 999, 500);

		mergeService.runMerge(target.getId(), source.getId(), List.of("power"), NullPolicy.OVERWRITE, 0, true, false);
		Activity hiddenSource = activityRepository.findById(source.getId()).orElseThrow();
		assertThat(hiddenSource.getPrimaryActivity()).isNotNull();

		unmergeService.undoMerge(target.getId());

		Activity unhiddenSource = activityRepository.findById(source.getId()).orElseThrow();
		assertThat(unhiddenSource.getPrimaryActivity()).isNull();
	}

	@Test
	void throwsWhenThereIsNoActiveMerge() throws Exception {
		User athlete = newAthlete("unmerge-no-merge@example.cc");
		Activity target = uploadedTarget(athlete);

		assertThatThrownBy(() -> unmergeService.undoMerge(target.getId()))
				.isInstanceOf(UnprocessableEntityException.class);
	}

	@Test
	void throwsWhenTheTargetHasNoStoredUploadFile() {
		User athlete = newAthlete("unmerge-no-file@example.cc");
		Instant start = Instant.parse("2026-06-01T18:00:00Z");
		Activity target = sourceWithRecords(athlete, start, 5, 100);
		target.setName("No file");
		activityRepository.save(target);
		Activity source = sourceWithRecords(athlete, start, 5, 250);

		mergeService.runMerge(target.getId(), source.getId(), List.of("power"), NullPolicy.OVERWRITE, 0, false, false);

		assertThatThrownBy(() -> unmergeService.undoMerge(target.getId()))
				.isInstanceOf(UnprocessableEntityException.class);
	}

	@Test
	void blocksUndoWhenMoreThanOneMergeIsActive() throws Exception {
		User athlete = newAthlete("unmerge-chain@example.cc");
		Activity target = uploadedTarget(athlete);
		Activity sourceA = sourceWithRecords(athlete, target.getStartDate(), 999, 500);
		Activity sourceB = sourceWithRecords(athlete, target.getStartDate(), 999, 600);

		mergeService.runMerge(target.getId(), sourceA.getId(), List.of("power"), NullPolicy.OVERWRITE, 0, false, false);
		mergeService.runMerge(target.getId(), sourceB.getId(), List.of("power"), NullPolicy.OVERWRITE, 0, false, false);

		assertThatThrownBy(() -> unmergeService.undoMerge(target.getId()))
				.isInstanceOf(UnprocessableEntityException.class);
	}

	/** Issue #542: an attach that never became primary is harmless while attached - undo just
	 * removes it, no Record/stats change. */
	@Test
	void undoesANonPrimaryAttachByDeletingTheSourceWithoutTouchingRecord() throws Exception {
		User athlete = newAthlete("unmerge-attach-non-primary@example.cc");
		Activity target = uploadedTarget(athlete);
		Activity source = sourceWithRecords(athlete, target.getStartDate(), 999, 250);

		ActivityMergeService.MergeResult result = mergeService.runMerge(target.getId(), source.getId(),
				List.of("power"), null, 0, false, false, MergeCopyMode.ATTACH, null);
		Merge merge = mergeRepository.findById(result.mergeId()).orElseThrow();
		assertThat(merge.getCopyMode()).isEqualTo(MergeCopyMode.ATTACH);
		assertThat(merge.getDemotedSource()).isNull(); // bikePowerSource default is ANY - no auto-swap

		unmergeService.undoMerge(target.getId());

		Activity restored = activityRepository.findById(target.getId()).orElseThrow();
		assertThat(restored.getAvgPower()).isNotEqualTo(250);
		assertThat(sourceRepository.findById(merge.getAttachedSource().getId())).isEmpty();
		Merge undoneMerge = mergeRepository.findById(result.mergeId()).orElseThrow();
		assertThat(undoneMerge.getUndoneAt()).isNotNull();
	}

	/** Issue #542: when the attach auto-promoted to primary (the athlete's sensor preference
	 * matched), undo must swap Record back to the pre-merge values, not just delete a row. */
	@Test
	void undoesAPromotedAttachByRestoringThePriorPrimaryStream() throws Exception {
		User athlete = newAthlete("unmerge-attach-promoted@example.cc");
		athlete.setBikePowerSource(BikePowerSource.PEDALS);
		athlete = userRepository.save(athlete);
		Activity target = uploadedTarget(athlete);
		target.setDevice("Zwift"); // classifies "trainer" - current primary isn't "pedals" yet
		target = activityRepository.save(target);
		Activity source = sourceWithRecords(athlete, target.getStartDate(), 999, 250);
		source.setDevice("Wahoo"); // classifies "pedals", matches the preference -> auto-swap
		source = activityRepository.save(source);

		ActivityMergeService.MergeResult result = mergeService.runMerge(target.getId(), source.getId(),
				List.of("power"), null, 0, false, false, MergeCopyMode.ATTACH, null);
		Merge merge = mergeRepository.findById(result.mergeId()).orElseThrow();
		assertThat(merge.getDemotedSource()).isNotNull();
		Activity promoted = activityRepository.findById(target.getId()).orElseThrow();
		assertThat(promoted.getAvgPower()).isEqualTo(250);

		unmergeService.undoMerge(target.getId());

		Activity restored = activityRepository.findById(target.getId()).orElseThrow();
		assertThat(restored.getAvgPower()).isNotEqualTo(250);
		assertThat(sourceRepository.findById(merge.getAttachedSource().getId())).isEmpty();
		Merge undoneMerge = mergeRepository.findById(result.mergeId()).orElseThrow();
		assertThat(undoneMerge.getUndoneAt()).isNotNull();
	}

	/** Issue #542: an overwrite merge on one field and an attach merge on another can now both be
	 * active at once - undo must be told which one via mergeId. */
	@Test
	void mergeIdDisambiguatesBetweenTwoSimultaneousMerges() throws Exception {
		User athlete = newAthlete("unmerge-merge-id@example.cc");
		Activity target = uploadedTarget(athlete);
		Activity overwriteSource = sourceWithRecords(athlete, target.getStartDate(), 999, 250);
		Activity attachSource = sourceWithRecords(athlete, target.getStartDate(), 999, 300);

		ActivityMergeService.MergeResult overwriteResult = mergeService.runMerge(target.getId(),
				overwriteSource.getId(), List.of("name"), NullPolicy.OVERWRITE, 0, false, false);
		ActivityMergeService.MergeResult attachResult = mergeService.runMerge(target.getId(), attachSource.getId(),
				List.of("power"), null, 0, false, false, MergeCopyMode.ATTACH, null);

		assertThatThrownBy(() -> unmergeService.undoMerge(target.getId()))
				.isInstanceOf(UnprocessableEntityException.class);

		unmergeService.undoMerge(target.getId(), attachResult.mergeId());
		assertThat(mergeRepository.findById(overwriteResult.mergeId()).orElseThrow().getUndoneAt()).isNull();
		assertThat(mergeRepository.findById(attachResult.mergeId()).orElseThrow().getUndoneAt()).isNotNull();
	}

	/** Code review finding: undo must not trust a stale demotedSource once something else (here,
	 * a direct setPrimarySource call unrelated to this merge) has since changed the field's
	 * actual current primary - it must check the live data, not the merge-time fact, or it would
	 * silently discard the athlete's later, intentional choice. */
	@Test
	void undoingAPromotedAttachNeverClobbersALaterUnrelatedPrimarySwap() throws Exception {
		User athlete = newAthlete("unmerge-attach-later-swap@example.cc");
		athlete.setBikePowerSource(BikePowerSource.PEDALS);
		athlete = userRepository.save(athlete);
		Activity target = uploadedTarget(athlete);
		target.setDevice("Zwift"); // classifies "trainer" - current primary isn't "pedals" yet
		target = activityRepository.save(target);
		Activity attachSource = sourceWithRecords(athlete, target.getStartDate(), 999, 250);
		attachSource.setDevice("Wahoo"); // classifies "pedals", matches the preference -> auto-swap
		attachSource = activityRepository.save(attachSource);

		ActivityMergeService.MergeResult result = mergeService.runMerge(target.getId(), attachSource.getId(),
				List.of("power"), null, 0, false, false, MergeCopyMode.ATTACH, null);
		Merge merge = mergeRepository.findById(result.mergeId()).orElseThrow();
		assertThat(merge.getDemotedSource()).isNotNull(); // ground truth: this merge did promote

		// Something else - unrelated to this merge - changes the field's primary afterward.
		Activity laterSource = sourceWithRecords(athlete, target.getStartDate(), 999, 999);
		ActivitySourceService.AttachResult laterAttach = sourceService.attachStream(target.getId(), laterSource.getId(),
				"power", 0, false, null);
		sourceService.setPrimarySource(target.getId(), "power", laterAttach.sourceId());
		Activity afterLaterSwap = activityRepository.findById(target.getId()).orElseThrow();
		assertThat(afterLaterSwap.getAvgPower()).isEqualTo(999);

		unmergeService.undoMerge(target.getId(), merge.getId());

		Activity restored = activityRepository.findById(target.getId()).orElseThrow();
		assertThat(restored.getAvgPower()).isEqualTo(999); // untouched - the later swap must survive undo
	}

	/** Code review finding: passing mergeId must not bypass the merge-chain safety check -
	 * undoing an older overwrite merge by id while a newer one still touches the same field
	 * would otherwise re-parse the original file and silently erase the newer merge's effect. */
	@Test
	void undoByMergeIdIsBlockedWhenAnotherActiveMergeSharesAField() throws Exception {
		User athlete = newAthlete("unmerge-shared-field@example.cc");
		Activity target = uploadedTarget(athlete);
		Activity sourceA = sourceWithRecords(athlete, target.getStartDate(), 999, 250);
		Activity sourceB = sourceWithRecords(athlete, target.getStartDate(), 999, 300);

		ActivityMergeService.MergeResult older = mergeService.runMerge(target.getId(), sourceA.getId(),
				List.of("power"), NullPolicy.OVERWRITE, 0, false, false);
		mergeService.runMerge(target.getId(), sourceB.getId(), List.of("power"), NullPolicy.OVERWRITE, 0, false, false);

		assertThatThrownBy(() -> unmergeService.undoMerge(target.getId(), older.mergeId()))
				.isInstanceOf(UnprocessableEntityException.class);
	}

	@Test
	void mergeMovesGearTotalsOntoTheCopiedBikeAndUndoMovesThemBack() throws Exception {
		// PR #707 review (finding 4): merging bike_id moves the target ride's gear link, so it
		// must also move the ride's hours/rides - the merged-in bike may not accumulate a ride
		// that no longer links to it (a later delete would then subtract it twice), and undo
		// has to hand the totals back to the restored bike.
		User athlete = newAthlete("unmerge-gear@example.cc");
		Activity target = uploadedTarget(athlete);
		Bike bikeA = newBike(athlete, "Undo gear A");
		Bike bikeB = newBike(athlete, "Undo gear B");
		Activity source = sourceWithRecords(athlete, target.getStartDate(), 999, 500);
		// sourceWithRecords builds no ride time; give the source ride one so its bike carries
		// a nonzero hours delta (the vacuous-hours guard below would otherwise trip).
		source.setMovingTime(1800);
		source.setElapsedSeconds(1800);
		source = activityRepository.save(source);
		link(target, bikeA.getId());
		link(source, bikeB.getId());
		double hoursA = reload(bikeA).getHours();
		double hoursB = reload(bikeB).getHours();
		assertThat(reload(bikeA).getRides()).isEqualTo(1); // each bike carries exactly its own ride
		assertThat(reload(bikeB).getRides()).isEqualTo(1);
		assertThat(hoursA).isGreaterThan(0.0); // else the hours assertions below would be vacuous
		assertThat(hoursB).isGreaterThan(0.0);

		mergeService.runMerge(target.getId(), source.getId(), List.of("bike_id"), NullPolicy.OVERWRITE, 0, false, false);

		assertThat(reload(bikeA).getRides()).isZero(); // the copy moved the target ride onto bikeB
		assertThat(reload(bikeA).getHours()).isCloseTo(0.0, within(1e-6));
		assertThat(reload(bikeB).getRides()).isEqualTo(2);
		assertThat(reload(bikeB).getHours()).isCloseTo(hoursA + hoursB, within(1e-6));

		unmergeService.undoMerge(target.getId());

		Activity restored = activityRepository.findById(target.getId()).orElseThrow();
		assertThat(restored.getBike()).isNotNull();
		assertThat(restored.getBike().getId()).isEqualTo(bikeA.getId()); // the merge snapshot restored it
		assertThat(reload(bikeA).getRides()).isEqualTo(1); // ...and undo moved the totals with it
		assertThat(reload(bikeA).getHours()).isCloseTo(hoursA, within(1e-6));
		assertThat(reload(bikeB).getRides()).isEqualTo(1);
		assertThat(reload(bikeB).getHours()).isCloseTo(hoursB, within(1e-6));
	}

	@Test
	void mergeMovesComponentContributionsWithTheBikeCopyAndUndoMovesThemBack() throws Exception {
		// #690 counterpart to mergeMovesGearTotalsOntoTheCopiedBikeAndUndoMovesThemBack: the
		// merge/undo bike-copy path drives components through the same applyBikeChange, so a
		// component's ride contribution travels with the bike its installation is on. Copying
		// bike_id off bikeA onto bikeB drags the target ride's component contribution off
		// bikeA's part and onto bikeB's, and undo hands it back exactly.
		User athlete = newAthlete("component-merge-copy@example.cc");
		Activity target = uploadedTarget(athlete);
		LocalDate rideDate = target.getStartDate().atZone(ZoneOffset.UTC).toLocalDate();
		Bike bikeA = newBike(athlete, "Comp merge A");
		Bike bikeB = newBike(athlete, "Comp merge B");
		Activity source = sourceWithRecords(athlete, target.getStartDate(), 999, 500);
		source.setMovingTime(1800);
		source.setElapsedSeconds(1800);
		source = activityRepository.save(source);

		Component chainOnA = newComponent(athlete, "chain", "Comp merge chain A");
		Component chainOnB = newComponent(athlete, "chain", "Comp merge chain B");
		fit(chainOnA, bikeA, rideDate, null); // open window covering both rides' date
		fit(chainOnB, bikeB, rideDate, null);

		link(target, bikeA.getId()); // target's contribution lands on chainOnA
		link(source, bikeB.getId()); // source's contribution lands on chainOnB
		double hoursOnA = reload(chainOnA).getHours();
		double hoursOnB = reload(chainOnB).getHours();
		assertThat(reload(chainOnA).getRides()).isEqualTo(1);
		assertThat(reload(chainOnB).getRides()).isEqualTo(1);
		assertThat(hoursOnA).isGreaterThan(0.0);
		assertThat(hoursOnB).isGreaterThan(0.0);

		mergeService.runMerge(target.getId(), source.getId(), List.of("bike_id"), NullPolicy.OVERWRITE, 0, false, false);

		// The copy moved target's bike A -> B: its contribution left chainOnA and joined
		// source's on chainOnB (two rides now), exactly mirroring the bike-counter move.
		assertThat(reload(chainOnA).getRides()).isZero();
		assertThat(reload(chainOnA).getHours()).isCloseTo(0.0, within(1e-6));
		assertThat(reload(chainOnB).getRides()).isEqualTo(2);
		assertThat(reload(chainOnB).getHours()).isCloseTo(hoursOnA + hoursOnB, within(1e-6));

		unmergeService.undoMerge(target.getId());

		Activity restored = activityRepository.findById(target.getId()).orElseThrow();
		assertThat(restored.getBike().getId()).isEqualTo(bikeA.getId()); // snapshot restored the link
		assertThat(reload(chainOnA).getRides()).isEqualTo(1); // and undo moved the part's contribution back
		assertThat(reload(chainOnA).getHours()).isCloseTo(hoursOnA, within(1e-6));
		assertThat(reload(chainOnB).getRides()).isEqualTo(1);
		assertThat(reload(chainOnB).getHours()).isCloseTo(hoursOnB, within(1e-6));
	}
}
