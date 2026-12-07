package com.cadence.api.athletes;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anySet;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.doAnswer;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;

import com.cadence.api.activities.ActivityService;
import com.cadence.api.common.AthleteRebuildLock;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.time.LocalDate;
import java.util.List;
import java.util.Optional;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.SimpleTransactionStatus;

class ThresholdRebuildJobServiceTest {

	private static final String JOB_ID = "trb_unit";
	private static final String ATHLETE_ID = "usr_unit";

	private final ThresholdRebuildJobRepository jobRepository = mock(ThresholdRebuildJobRepository.class);
	private final UserRepository userRepository = mock(UserRepository.class);
	private final ActivityService activityService = mock(ActivityService.class);
	private final AthleteRebuildLock rebuildLock = mock(AthleteRebuildLock.class);
	private final PlatformTransactionManager transactionManager = mock(PlatformTransactionManager.class);
	private final User athlete = mock(User.class);
	private ThresholdRebuildJob job;
	private ThresholdRebuildJobService service;

	@BeforeEach
	void setUp() {
		when(transactionManager.getTransaction(any())).thenAnswer(invocation -> new SimpleTransactionStatus());
		when(athlete.getId()).thenReturn(ATHLETE_ID);
		when(userRepository.findById(ATHLETE_ID)).thenReturn(Optional.of(athlete));
		job = new ThresholdRebuildJob();
		job.setAthlete(athlete);
		job.setFields(List.of("ftp"));
		job.setFromDate(LocalDate.of(2026, 2, 21));
		when(jobRepository.findById(JOB_ID)).thenReturn(Optional.of(job));
		when(jobRepository.findStatusById(JOB_ID)).thenAnswer(invocation -> Optional.of(job.getStatus()));
		when(jobRepository.markFinished(eq(JOB_ID), any(), anyString(), any())).thenAnswer(invocation -> {
			job.setStatus(invocation.getArgument(1));
			job.setErrorMessage(invocation.getArgument(2));
			job.setCompletedAt(invocation.<Instant>getArgument(3));
			return 1;
		});
		service = new ThresholdRebuildJobService(jobRepository, userRepository, activityService, rebuildLock,
				transactionManager, true);
	}

	@Test
	void aFailingRebuildMarksTheJobFailedWithAGenericMessage() {
		doThrow(new IllegalStateException("could not execute statement [select secret_column ...]"))
				.when(activityService).recomputeAfterDuplicateChange(eq(athlete), anySet(), any(), any());

		service.run(JOB_ID);

		assertThat(job.getStatus()).isEqualTo(ThresholdRebuildJobStatus.FAILED);
		assertThat(job.getErrorMessage()).isEqualTo(ThresholdRebuildJobService.FAILURE_MESSAGE);
		assertThat(job.getCompletedAt()).isNotNull();
	}

	@Test
	void anErrorAlsoMarksTheJobFailedRatherThanLeavingItProcessing() {
		doThrow(new OutOfMemoryError("simulated"))
				.when(activityService).recomputeAfterDuplicateChange(eq(athlete), anySet(), any(), any());

		service.run(JOB_ID);

		assertThat(job.getStatus()).isEqualTo(ThresholdRebuildJobStatus.FAILED);
	}

	@Test
	void progressIsRecordedPerPhaseAndAtTheEndOfEachPhase() {
		doAnswer(invocation -> {
			ActivityService.RebuildProgress progress = invocation.getArgument(3);
			progress.report("ftp", 1, 3);
			// Within the write interval and mid-phase: not written.
			progress.report("ftp", 2, 3);
			assertThat(job.getProcessedItems()).isEqualTo(1);
			// End of a phase is always written.
			progress.report("ftp", 3, 3);
			assertThat(job.getProcessedItems()).isEqualTo(3);
			// A new phase is always written.
			progress.report("tss", 0, 7);
			assertThat(job.getPhase()).isEqualTo("tss");
			assertThat(job.getTotalItems()).isEqualTo(7);
			return null;
		}).when(activityService).recomputeAfterDuplicateChange(eq(athlete), anySet(), any(), any());

		service.run(JOB_ID);

		assertThat(job.getStatus()).isEqualTo(ThresholdRebuildJobStatus.READY);
		// The finishing write leaves the last progress as it was.
		assertThat(job.getProcessedItems()).isZero();
		assertThat(job.getPhase()).isEqualTo("tss");
	}

	@Test
	void aFinishedJobIsNotRunAgain() {
		job.setStatus(ThresholdRebuildJobStatus.READY);

		service.run(JOB_ID);

		verifyNoInteractions(activityService);
	}

	@Test
	void givingUpOnTheLockLeavesTheJobAloneRatherThanFailingIt() {
		// A duplicate run that waited out the whole lock wait while the first run is still going.
		job.setStatus(ThresholdRebuildJobStatus.PROCESSING);
		doThrow(new com.cadence.api.common.error.ConflictException(AthleteRebuildLock.BUSY_MESSAGE))
				.when(rebuildLock).acquire(ATHLETE_ID);

		service.run(JOB_ID);

		assertThat(job.getStatus()).isEqualTo(ThresholdRebuildJobStatus.PROCESSING);
		verifyNoInteractions(activityService);
	}

	@Test
	void aJobThatAnotherInstanceFinishesWhileThisOneWaitsForTheLockIsNotRunAgain() {
		// Rolling deploy: the new instance resumes a job the old one is still running. Its run
		// waits for the athlete's rebuild lock; by the time it has it, the job is done.
		job.setStatus(ThresholdRebuildJobStatus.PROCESSING);
		job.setProcessedItems(40);
		doAnswer(invocation -> {
			job.setStatus(ThresholdRebuildJobStatus.READY);
			return null;
		}).when(rebuildLock).acquire(ATHLETE_ID);

		service.run(JOB_ID);

		verifyNoInteractions(activityService);
		assertThat(job.getProcessedItems()).isEqualTo(40);
	}
}
