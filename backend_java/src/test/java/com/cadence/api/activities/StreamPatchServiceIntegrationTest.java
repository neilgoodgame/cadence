package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.cadence.api.activities.ActivityMergeApplyService.Segment;
import com.cadence.api.activities.ActivityStreamFlagService.Kind;
import com.cadence.api.activities.ActivityStreamPatchService.StreamPatchResult;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.common.error.ConflictException;
import com.cadence.api.common.error.UnprocessableEntityException;
import com.cadence.api.common.error.ValidationException;
import com.cadence.api.support.IntegrationTest;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CyclicBarrier;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;

/** Issue #540 (phase 6): mirrors backend's activities/tests/test_stream_patch_service.py -
 * ActivityStreamPatchService.patchStream/unpatchStream, the write side of GET .../streams/flags. */
class StreamPatchServiceIntegrationTest extends IntegrationTest {

	private static final Instant START = Instant.parse("2026-06-01T18:00:00Z");

	@Autowired
	private ActivityStreamPatchService streamPatchService;
	@Autowired
	private ActivitySourceService sourceService;
	@Autowired
	private ActivityRepository activityRepository;
	@Autowired
	private RecordRepository recordRepository;
	@Autowired
	private StreamPatchRepository streamPatchRepository;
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

	private record Fixture(Activity target, ActivitySourceService.AttachResult attach) {
	}

	private Fixture targetAndAttachedPowerSource(String athleteSuffix) {
		User athlete = newAthlete("java-patch-" + athleteSuffix + "@example.cc");
		Activity target = newActivity(athlete, "Target", "Edge 530");
		Activity source = newActivity(athlete, "Source", "Favero Assioma");
		addRecordsWith(target, 10, (record, t) -> record.setPower(t == 4 || t == 5 ? 0 : 200));
		addConstant(source, 10, "power", 220);
		ActivitySourceService.AttachResult attach = sourceService.attachStream(target.getId(), source.getId(), "power",
				0, false, null);
		return new Fixture(target, attach);
	}

	private Integer powerAt(Activity target, int t) {
		return recordRepository.findByActivityIdOrderByT(target.getId()).stream()
				.filter(r -> r.getT() == t).findFirst().orElseThrow().getPower();
	}

	@Test
	void patchAppliesExplicitSegmentsAndCreatesAnAuditRow() {
		Fixture fixture = targetAndAttachedPowerSource("explicit-commit");

		StreamPatchResult result = streamPatchService.patchStream(fixture.target().getId(), "power",
				fixture.attach().sourceId(), List.of(new Segment(4, 5)), null, null, false);

		assertThat(result.patchId()).isNotNull();
		assertThat(result.segments()).containsExactly(new Segment(4, 5));
		assertThat(result.detectedKind()).isNull();

		assertThat(powerAt(fixture.target(), 4)).isEqualTo(220);
		assertThat(powerAt(fixture.target(), 5)).isEqualTo(220);
		assertThat(powerAt(fixture.target(), 3)).isEqualTo(200); // untouched - outside the patched segment

		StreamPatch patch = streamPatchRepository.findById(result.patchId()).orElseThrow();
		assertThat(patch.getField()).isEqualTo("power");
		assertThat(patch.getFromSource().getId()).isEqualTo(fixture.attach().sourceId());
		assertThat(patch.getSegments()).containsExactly(List.of(4, 5));
		assertThat(patch.getPreviousValues()).containsOnly(Map.entry("4", 0), Map.entry("5", 0));
		assertThat(patch.getUndoneAt()).isNull();
	}

	@Test
	void patchNeverWritesANullOverAValue() {
		User athlete = newAthlete("java-patch-keep-original@example.cc");
		Activity target = newActivity(athlete, "Target", "Edge 530");
		Activity source = newActivity(athlete, "Source", "Favero Assioma");
		addConstant(target, 10, "power", 200);
		addRecordsWith(source, 10, (record, t) -> record.setPower(t == 5 ? null : 220));
		ActivitySourceService.AttachResult attach = sourceService.attachStream(target.getId(), source.getId(), "power",
				0, false, null);

		streamPatchService.patchStream(target.getId(), "power", attach.sourceId(), List.of(new Segment(4, 5)), null,
				null, false);

		assertThat(powerAt(target, 4)).isEqualTo(220);
		assertThat(powerAt(target, 5)).isEqualTo(200);
	}

	@Test
	void flaggedPatchWithAReferenceSkipsUnconfirmedSegments() {
		User athlete = newAthlete("java-patch-unconfirmed@example.cc");
		Activity target = newActivity(athlete, "Target", "Epix");
		Activity source = newActivity(athlete, "Source", "Tickr");
		addRecordsWith(target, 60, (record, t) -> {
			record.setHeartrate(160);
			record.setCadence(80);
		});
		// Reference covers under half of the locked stretch, so the segment stays unconfirmed.
		addRecordsWith(source, 60, (record, t) -> record.setHeartrate(t < 10 ? 120 : null));
		ActivitySourceService.AttachResult attach = sourceService.attachStream(target.getId(), source.getId(),
				"heartrate", 0, false, "strap");

		StreamPatchResult result = streamPatchService.patchStream(target.getId(), "heartrate", attach.sourceId(), null,
				ActivityStreamFlagService.Kind.CADENCE_LOCK, attach.sourceId(), false);

		assertThat(result.segments()).isEmpty();
		assertThat(result.patchId()).isNull();
		assertThat(streamPatchRepository.findByActivityId(target.getId())).isEmpty();
	}

	@Test
	void patchPreviewWritesNothing() {
		Fixture fixture = targetAndAttachedPowerSource("preview");

		// See StreamPatchPreviewRollbackSignal - patchStream(preview=true) never returns
		// normally; it throws this to force its own transaction to roll back, carrying the
		// already-computed result. The REST controller/MCP tool catch it the same way.
		StreamPatchResult result;
		try {
			streamPatchService.patchStream(fixture.target().getId(), "power", fixture.attach().sourceId(),
					List.of(new Segment(4, 5)), null, null, true);
			throw new AssertionError("Expected a preview to throw StreamPatchPreviewRollbackSignal.");
		}
		catch (StreamPatchPreviewRollbackSignal signal) {
			result = signal.result();
		}

		assertThat(result.patchId()).isNull();
		assertThat(streamPatchRepository.findByActivityId(fixture.target().getId())).isEmpty();
		assertThat(powerAt(fixture.target(), 4)).isEqualTo(0);
		assertThat(powerAt(fixture.target(), 5)).isEqualTo(0);
	}

	@Test
	void patchWithFlaggedSegmentsUsesLiveDetectionAndRecordsDetectedKind() {
		Fixture fixture = targetAndAttachedPowerSource("flagged");

		StreamPatchResult result = streamPatchService.patchStream(fixture.target().getId(), "power",
				fixture.attach().sourceId(), null, Kind.CONTACT_LOSS, fixture.attach().sourceId(), false);

		assertThat(result.segments()).containsExactly(new Segment(4, 5));
		assertThat(result.detectedKind()).isEqualTo("contact_loss");
		StreamPatch patch = streamPatchRepository.findById(result.patchId()).orElseThrow();
		assertThat(patch.getDetectedKind()).isEqualTo("contact_loss");
	}

	@Test
	void anOverlappingPatchIsRejectedThenAcceptedAfterUnpatch() {
		Fixture fixture = targetAndAttachedPowerSource("overlap");
		StreamPatchResult first = streamPatchService.patchStream(fixture.target().getId(), "power",
				fixture.attach().sourceId(), List.of(new Segment(4, 5)), null, null, false);

		assertThatThrownBy(() -> streamPatchService.patchStream(fixture.target().getId(), "power",
				fixture.attach().sourceId(), List.of(new Segment(5, 6)), null, null, false))
				.isInstanceOf(ConflictException.class);

		streamPatchService.unpatchStream(fixture.target().getId(), first.patchId());

		StreamPatchResult second = streamPatchService.patchStream(fixture.target().getId(), "power",
				fixture.attach().sourceId(), List.of(new Segment(5, 6)), null, null, false);
		assertThat(second.patchId()).isNotNull();
	}

	@Test
	void explicitSegmentsOverTheSanityCapAreRejected() {
		Fixture fixture = targetAndAttachedPowerSource("too-big");

		assertThatThrownBy(() -> streamPatchService.patchStream(fixture.target().getId(), "power",
				fixture.attach().sourceId(), List.of(new Segment(0, 4000)), null, null, false))
				.isInstanceOf(ValidationException.class);
	}

	@Test
	void unpatchRestoresPreviousValuesAndMarksUndone() {
		Fixture fixture = targetAndAttachedPowerSource("unpatch");
		StreamPatchResult applied = streamPatchService.patchStream(fixture.target().getId(), "power",
				fixture.attach().sourceId(), List.of(new Segment(4, 5)), null, null, false);

		StreamPatch patch = streamPatchService.unpatchStream(fixture.target().getId(), applied.patchId());

		assertThat(patch.getUndoneAt()).isNotNull();
		assertThat(powerAt(fixture.target(), 4)).isEqualTo(0);
		assertThat(powerAt(fixture.target(), 5)).isEqualTo(0);
	}

	@Test
	void unpatchIsAmbiguousWithoutPatchIdWhenMoreThanOneActive() {
		Fixture fixture = targetAndAttachedPowerSource("ambiguous");
		streamPatchService.patchStream(fixture.target().getId(), "power", fixture.attach().sourceId(),
				List.of(new Segment(4, 4)), null, null, false);
		streamPatchService.patchStream(fixture.target().getId(), "power", fixture.attach().sourceId(),
				List.of(new Segment(5, 5)), null, null, false);

		assertThatThrownBy(() -> streamPatchService.unpatchStream(fixture.target().getId(), null))
				.isInstanceOf(UnprocessableEntityException.class);
	}

	@Test
	void unpatchWithAnUnknownPatchIdErrors() {
		Fixture fixture = targetAndAttachedPowerSource("unknown-id");

		assertThatThrownBy(() -> streamPatchService.unpatchStream(fixture.target().getId(), "pat_doesnotexist"))
				.isInstanceOf(UnprocessableEntityException.class);
	}

	/** Issue #687: the restore became one bulk UPDATE per 500 seconds instead of one UPDATE per
	 * row (889 per-row UPDATEs were the staging Undo's 13.5 s). 1200 seconds exercises all
	 * three chunks and both boundaries, and every second must come back - a chunk that skipped,
	 * duplicated, or wrote the wrong second would show up in this sweep. */
	@Test
	void unpatchRestoresEverySecondAcrossTheChunkBoundary() {
		User athlete = newAthlete("java-patch-bulk-undo@example.cc");
		Activity target = newActivity(athlete, "Bulk undo", "Edge 530");
		Activity source = newActivity(athlete, "Bulk source", "FR24");
		addRecordsWith(target, 1200, (record, t) -> record.setPower(t % 2 == 0 ? 200 : 210));
		addConstant(source, 1200, "power", 220);
		var attach = sourceService.attachStream(target.getId(), source.getId(), "power", 0, false, null);

		StreamPatchResult applied = streamPatchService.patchStream(target.getId(), "power", attach.sourceId(),
				List.of(new Segment(0, 1199)), null, null, false);

		// The patch itself must have rewritten the whole range, or the undo asserts nothing.
		assertThat(recordRepository.findByActivityIdOrderByT(target.getId()))
				.allSatisfy(record -> assertThat(record.getPower()).isEqualTo(220));

		streamPatchService.unpatchStream(target.getId(), applied.patchId());

		assertThat(recordRepository.findByActivityIdOrderByT(target.getId())).hasSize(1200)
				.allSatisfy(record -> assertThat(record.getPower())
						.isEqualTo(record.getT() % 2 == 0 ? 200 : 210));
	}

	/** Issue #687 + #636 part 3b. The old per-row loop cleared hr_excluded on a second whose
	 * value it rewrote and, when the patch was flagged, on every second it covered; the bulk
	 * UPDATE's WHERE clause reproduces that (`IS DISTINCT FROM ... OR hr_excluded`). Seconds
	 * 20..29 exist for exactly that flag-only case: the value already equals the original, so
	 * only the flag changes. 40..49 must not be touched at all (no value difference, no flag
	 * set), and only the patch's own seconds 10..49 are in play. */
	@Test
	void unpatchRestoresHeartRateAndClearsTheHrExcludedFlagOnItsSeconds() {
		Activity activity = newActivity(newAthlete("java-patch-hr-undo@example.cc"), "Hr undo", "H10");
		addRecordsWith(activity, 50, (record, t) -> {
			if (t >= 10) {
				record.setHeartrate(t < 20 ? 150 : t < 40 ? (t >= 30 ? 160 : 140) : 140);
				record.setHrExcluded(t < 30);
			}
		});
		Map<String, Object> previousValues = new LinkedHashMap<>();
		for (int t = 10; t < 50; t++) {
			previousValues.put(String.valueOf(t), 140);
		}
		StreamPatch patch = new StreamPatch();
		patch.setActivity(activity);
		patch.setField("heartrate");
		patch.setMode("interpolate");
		patch.setExcludeFromHrMetrics(true);
		patch.setSegments(List.of(List.of(10, 49)));
		patch.setPreviousValues(previousValues);
		patch = streamPatchRepository.saveAndFlush(patch);

		streamPatchService.unpatchStream(activity.getId(), patch.getId());

		List<Record> records = recordRepository.findByActivityIdOrderByT(activity.getId());
		for (int t = 10; t < 50; t++) {
			assertThat(records.get(t).getHeartrate()).as("restored at t=" + t).isEqualTo(140);
			assertThat(records.get(t).isHrExcluded()).as("flag cleared at t=" + t).isFalse();
		}
		assertThat(records.get(9).getHeartrate()).isNull(); // the patch's seconds start at 10
		assertThat(records.get(9).isHrExcluded()).isFalse();
	}

	/** A null in previousValues is a recorded absence, not junk: the per-row loop restored it
	 * via the setter (coerceToInteger(null) == null), and the bulk form must keep restoring the
	 * gap - a repaired second whose original was empty comes back empty. */
	@Test
	void unpatchRestoresNullOriginalsAsGaps() {
		Activity activity = newActivity(newAthlete("java-patch-null-undo@example.cc"), "Null undo", "H10");
		addRecordsWith(activity, 10, (record, t) -> record.setHeartrate(170 + t));
		Map<String, Object> previousValues = new LinkedHashMap<>();
		previousValues.put("3", null);
		previousValues.put("4", 141);
		StreamPatch patch = new StreamPatch();
		patch.setActivity(activity);
		patch.setField("heartrate");
		patch.setMode("interpolate");
		patch.setSegments(List.of(List.of(3, 4)));
		patch.setPreviousValues(previousValues);
		patch = streamPatchRepository.saveAndFlush(patch);

		streamPatchService.unpatchStream(activity.getId(), patch.getId());

		List<Record> records = recordRepository.findByActivityIdOrderByT(activity.getId());
		assertThat(records.get(3).getHeartrate()).isNull();
		assertThat(records.get(4).getHeartrate()).isEqualTo(141);
		assertThat(records.get(5).getHeartrate()).isEqualTo(175); // untouched
	}

	/** Code review finding: segments="flagged" skipped the sanity cap entirely on the theory
	 * that a detector's own run-length cap already bounds it - true for contact_loss's two
	 * detectors, but CadenceLockDetector's merged runs have no length cap of their own, so a
	 * long-running lock episode could otherwise patch an unbounded span. The cap is now applied
	 * to the resolved segments regardless of path; a real 3700s level lock (HR = 2 x cadence
	 * throughout, which the strap reference disagrees with) is long enough to exceed the 3600s cap
	 * without needing to shrink the constant for the test. */
	@Test
	void flaggedCadenceLockSegmentsAreStillCapped() {
		User athlete = newAthlete("java-patch-cadence-lock-cap@example.cc");
		Activity target = newActivity(athlete, "Target", "Epix");
		Activity source = newActivity(athlete, "Source", "Tickr");
		addRecordsWith(target, 3700, (record, t) -> {
			record.setHeartrate(160);
			record.setCadence(80);
		});
		addConstant(source, 3700, "heartrate", 120);
		ActivitySourceService.AttachResult attach = sourceService.attachStream(target.getId(), source.getId(),
				"heartrate", 0, false, "strap");

		assertThatThrownBy(() -> streamPatchService.patchStream(target.getId(), "heartrate", attach.sourceId(), null,
				Kind.CADENCE_LOCK, attach.sourceId(), false))
				.isInstanceOf(ValidationException.class);
	}

	/** Code review follow-up: closes the TOCTOU race between rejectOverlap's read and this
	 * method's own write - two concurrent patchStream calls on the same activity/field with
	 * overlapping segments must never both succeed. A CyclicBarrier starts both threads at
	 * (as close to) the same instant; repeated trials give real DB round-trip timing a good
	 * chance of actually overlapping at the critical section on at least one of them, and the
	 * invariant - never more than one of the two ever succeeds - must hold on every trial
	 * regardless. */
	@Test
	void concurrentOverlappingPatchesAreSerializedNotARace() throws Exception {
		for (int trial = 0; trial < 5; trial++) {
			Fixture fixture = targetAndAttachedPowerSource("concurrent-" + trial);
			CyclicBarrier barrier = new CyclicBarrier(2);
			List<StreamPatchResult> results = new ArrayList<>();
			List<Exception> errors = new ArrayList<>();

			Runnable attempt1 = concurrentAttempt(barrier, fixture, new Segment(4, 5), results, errors);
			Runnable attempt2 = concurrentAttempt(barrier, fixture, new Segment(5, 6), results, errors);
			Thread t1 = new Thread(attempt1);
			Thread t2 = new Thread(attempt2);
			t1.start();
			t2.start();
			t1.join();
			t2.join();

			assertThat(results).hasSize(1);
			assertThat(errors).hasSize(1);
			assertThat(errors.get(0)).isInstanceOf(ConflictException.class);
		}
	}

	private Runnable concurrentAttempt(CyclicBarrier barrier, Fixture fixture, Segment segment,
			List<StreamPatchResult> results, List<Exception> errors) {
		return () -> {
			try {
				barrier.await();
				StreamPatchResult result = streamPatchService.patchStream(fixture.target().getId(), "power",
						fixture.attach().sourceId(), List.of(segment), null, null, false);
				synchronized (results) {
					results.add(result);
				}
			}
			catch (ConflictException ex) {
				synchronized (errors) {
					errors.add(ex);
				}
			}
			catch (Exception ex) {
				throw new RuntimeException(ex);
			}
		};
	}
}
