package com.cadence.api.uploads.batch;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.OverlapAction;
import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdRebuildJobService;
import com.cadence.api.uploads.Upload;
import com.cadence.api.uploads.UploadBatch;
import com.cadence.api.uploads.UploadBatchRepository;
import com.cadence.api.uploads.UploadBatchStatus;
import com.cadence.api.uploads.UploadRepository;
import com.cadence.api.users.User;
import com.cadence.api.webhooks.UploadBatchCompletedEvent;
import java.time.Instant;
import java.time.LocalDate;
import java.util.EnumSet;
import java.util.List;
import java.util.Optional;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.context.ApplicationEventPublisher;

/** Issue #653: the batch's threshold rebuild is queued, never run inline, and never stops the
 * batch completing. Issue #656: only the call whose conditional UPDATE claimed the batch gets
 * that far - a racing call (or one after the batch is already completed) queues and fires
 * nothing, and does not even read the batch. */
class UploadBatchFinalizerTest {

	private final UploadRepository uploadRepository = mock(UploadRepository.class);
	private final UploadBatchRepository uploadBatchRepository = mock(UploadBatchRepository.class);
	private final ApplicationEventPublisher eventPublisher = mock(ApplicationEventPublisher.class);
	private final ThresholdRebuildJobService rebuildJobService = mock(ThresholdRebuildJobService.class);
	private final ActivityRepository activityRepository = mock(ActivityRepository.class);
	private final com.cadence.api.athletes.ThresholdHistoryService history = mock(com.cadence.api.athletes.ThresholdHistoryService.class);
	private final UploadBatchFinalizer finalizer = new UploadBatchFinalizer(uploadRepository, uploadBatchRepository,
			eventPublisher, rebuildJobService, activityRepository, history);

	private final User athlete = mock(User.class);
	private final UploadBatch batch = mock(UploadBatch.class);

	@BeforeEach
	void markedBatch() {
		when(athlete.getId()).thenReturn("usr_1");
		when(batch.getId()).thenReturn("bat_1");
		when(batch.getAthlete()).thenReturn(athlete);
		// The claim's UPDATE matched the row: this call owns the batch's completion.
		when(uploadBatchRepository.markCompletedIfNotAlready(eq("bat_1"), eq(UploadBatchStatus.COMPLETED),
				any(Instant.class))).thenReturn(1);
		when(uploadBatchRepository.findById("bat_1")).thenReturn(Optional.of(batch));
		when(uploadRepository.existsByBatchIdAndOverlapAction("bat_1", OverlapAction.MARKED)).thenReturn(true);
	}

	private static Upload marked(Activity activity) {
		Upload upload = new Upload();
		upload.setOverlapAction(OverlapAction.MARKED);
		upload.setActivity(activity);
		return upload;
	}

	private static Activity activityOn(String isoInstant) {
		Activity activity = new Activity();
		activity.setStartDate(Instant.parse(isoInstant));
		return activity;
	}

	@Test
	void ratingFailureDoesNotPreventRebuildOrCompletion() {
		org.mockito.Mockito.doThrow(new IllegalStateException("rating failed")).when(history).rerateBatch(eq(athlete), any());
		Activity source = activityOn("2026-03-10T08:00:00Z");
		when(uploadRepository.findByBatchIdWithActivity("bat_1")).thenReturn(List.of(marked(source)));
		finalizer.maybeFinalize("bat_1");
		var order = org.mockito.Mockito.inOrder(history, rebuildJobService, eventPublisher);
		order.verify(history).rerateBatch(eq(athlete), any());
		order.verify(rebuildJobService).queueInOwnTransaction(eq(athlete), eq(source), any(), any());
		order.verify(eventPublisher).publishEvent(any(UploadBatchCompletedEvent.class));
	}

	@Test
	void queuesEveryFieldFromTheEarliestMarkedActivity() {
		Activity later = activityOn("2026-03-14T08:00:00Z");
		Activity earlier = activityOn("2026-03-10T08:00:00Z");
		when(uploadRepository.findByBatchIdWithActivity("bat_1")).thenReturn(List.of(marked(later), marked(earlier)));

		finalizer.maybeFinalize("bat_1");

		verify(rebuildJobService).queueInOwnTransaction(athlete, earlier, EnumSet.allOf(ThresholdField.class),
				LocalDate.of(2026, 3, 10));
		verify(eventPublisher).publishEvent(any(UploadBatchCompletedEvent.class));
	}

	@Test
	void noMarkedActivityLeftRebuildsTheWholeHistory() {
		when(uploadRepository.findByBatchIdWithActivity("bat_1")).thenReturn(List.of(marked(null)));
		when(activityRepository.findEarliestStartDate("usr_1")).thenReturn(Optional.of(Instant.parse("2025-01-02T06:00:00Z")));

		finalizer.maybeFinalize("bat_1");

		verify(rebuildJobService).queueInOwnTransaction(athlete, null, EnumSet.allOf(ThresholdField.class),
				LocalDate.of(2025, 1, 2));
	}

	@Test
	void noActivitiesAtAllQueuesNothing() {
		when(uploadRepository.findByBatchIdWithActivity("bat_1")).thenReturn(List.of(marked(null)));
		when(activityRepository.findEarliestStartDate("usr_1")).thenReturn(Optional.empty());

		finalizer.maybeFinalize("bat_1");

		verify(rebuildJobService, never()).queueInOwnTransaction(any(), any(), any(), any());
		verify(eventPublisher).publishEvent(any(UploadBatchCompletedEvent.class));
	}

	@Test
	void aFailureToQueueStillCompletesTheBatch() {
		Activity activity = activityOn("2026-03-14T08:00:00Z");
		when(uploadRepository.findByBatchIdWithActivity("bat_1")).thenReturn(List.of(marked(activity)));
		when(rebuildJobService.queueInOwnTransaction(any(), any(), any(), any())).thenThrow(new IllegalStateException("db down"));

		finalizer.maybeFinalize("bat_1");

		verify(eventPublisher).publishEvent(any(UploadBatchCompletedEvent.class));
	}

	@Test
	void aCallThatLosesTheClaimDoesNothingAtAll() {
		// The conditional UPDATE matched no row: the batch is already completed, or a racing
		// finalize is mid-claim. No rebuild queueing, no event - not even a batch read, since
		// the claim has to come first for it to serialize the racers.
		when(uploadBatchRepository.markCompletedIfNotAlready(eq("bat_1"), eq(UploadBatchStatus.COMPLETED),
				any(Instant.class))).thenReturn(0);

		finalizer.maybeFinalize("bat_1");

		verify(uploadBatchRepository, never()).findById(any());
		verify(rebuildJobService, never()).queueInOwnTransaction(any(), any(), any(), any());
		verify(eventPublisher, never()).publishEvent(any());
	}

	@Test
	void aBatchWithPendingUploadsNeverReachesTheClaim() {
		when(uploadRepository.countByBatchIdAndStatusIn("bat_1",
				List.of(com.cadence.api.uploads.UploadStatus.QUEUED, com.cadence.api.uploads.UploadStatus.PROCESSING)))
				.thenReturn(1L);

		finalizer.maybeFinalize("bat_1");

		verify(uploadBatchRepository, never()).markCompletedIfNotAlready(any(), any(), any());
		verify(eventPublisher, never()).publishEvent(any());
	}
}
