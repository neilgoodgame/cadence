package com.cadence.api.athletes;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyList;
import static org.mockito.ArgumentMatchers.anySet;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.doAnswer;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.activities.ActivityService;
import com.cadence.api.activities.TssRecomputeService;
import com.cadence.api.common.AthleteRebuildLock;
import com.cadence.api.common.error.ConflictException;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.time.LocalDate;
import java.util.ArrayList;
import java.util.List;
import java.util.Optional;
import java.util.stream.IntStream;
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
	private final ActivityRepository activityRepository = mock(ActivityRepository.class);
	private final TssRecomputeService tssRecomputeService = mock(TssRecomputeService.class);
	private final AthleteRebuildLock rebuildLock = mock(AthleteRebuildLock.class);
	private final AthleteRebuildLock.Hold hold = mock(AthleteRebuildLock.Hold.class);
	private final PlatformTransactionManager transactionManager = mock(PlatformTransactionManager.class);
	private final User athlete = mock(User.class);
	private ThresholdRebuildJob job;
	private ThresholdRebuildJobService service;

	@BeforeEach
	void setUp() {
		when(transactionManager.getTransaction(any())).thenAnswer(invocation -> new SimpleTransactionStatus());
		when(athlete.getId()).thenReturn(ATHLETE_ID);
		when(userRepository.findById(ATHLETE_ID)).thenReturn(Optional.of(athlete));
		when(rebuildLock.holdForThread(ATHLETE_ID)).thenReturn(hold);
		when(activityRepository.findRecomputeCandidateIdsAfter(eq(ATHLETE_ID), any())).thenReturn(List.of());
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
		service = new ThresholdRebuildJobService(jobRepository, userRepository, activityService, activityRepository,
				tssRecomputeService, rebuildLock, transactionManager, true);
	}

	@Test
	void aFailingRebuildMarksTheJobFailedWithAGenericMessageAndLetsGoOfTheLock() {
		doThrow(new IllegalStateException("could not execute statement [select secret_column ...]"))
				.when(activityService).rebuildLedgers(eq(athlete), anySet(), any(), any());

		service.run(JOB_ID);

		assertThat(job.getStatus()).isEqualTo(ThresholdRebuildJobStatus.FAILED);
		assertThat(job.getErrorMessage()).isEqualTo(ThresholdRebuildJobService.FAILURE_MESSAGE);
		assertThat(job.getCompletedAt()).isNotNull();
		verify(hold).close();
	}

	@Test
	void anErrorAlsoMarksTheJobFailedRatherThanLeavingItProcessing() {
		doThrow(new OutOfMemoryError("simulated"))
				.when(activityService).rebuildLedgers(eq(athlete), anySet(), any(), any());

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
			return null;
		}).when(activityService).rebuildLedgers(eq(athlete), anySet(), any(), any());

		service.run(JOB_ID);

		assertThat(job.getStatus()).isEqualTo(ThresholdRebuildJobStatus.READY);
		// The TSS phase reports itself too - a new phase is always written.
		assertThat(job.getPhase()).isEqualTo("tss");
		assertThat(job.getTotalItems()).isZero();
	}

	@Test
	void tssIsReRatedInBatchesOfItsOwn() {
		int count = ThresholdRebuildJobService.TSS_BATCH_SIZE * 2 + 3;
		List<String> ids = IntStream.range(0, count).mapToObj(i -> "act_" + i).toList();
		when(activityRepository.findRecomputeCandidateIdsAfter(eq(ATHLETE_ID), any())).thenReturn(ids);
		List<Integer> batchSizes = new ArrayList<>();
		when(activityRepository.findAllById(anyList())).thenAnswer(invocation -> {
			List<String> batch = invocation.getArgument(0);
			batchSizes.add(batch.size());
			return batch.stream().map(id -> new Activity()).toList();
		});
		when(tssRecomputeService.rate(any(), eq(athlete))).thenReturn(true);

		service.run(JOB_ID);

		assertThat(batchSizes).containsExactly(ThresholdRebuildJobService.TSS_BATCH_SIZE,
				ThresholdRebuildJobService.TSS_BATCH_SIZE, 3);
		assertThat(job.getStatus()).isEqualTo(ThresholdRebuildJobStatus.READY);
		assertThat(job.getProcessedItems()).isEqualTo(count);
		assertThat(job.getTotalItems()).isEqualTo(count);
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
		when(rebuildLock.holdForThread(ATHLETE_ID)).thenThrow(new ConflictException(AthleteRebuildLock.BUSY_MESSAGE));

		service.run(JOB_ID);

		assertThat(job.getStatus()).isEqualTo(ThresholdRebuildJobStatus.PROCESSING);
		verifyNoInteractions(activityService);
		verify(jobRepository, never()).markFinished(anyString(), any(), anyString(), any());
	}

	@Test
	void aJobThatAnotherInstanceFinishesWhileThisOneWaitsForTheLockIsNotRunAgain() {
		// Rolling deploy: the new instance resumes a job the old one is still running. Its run
		// waits for the athlete's rebuild lock; by the time it has it, the job is done.
		job.setStatus(ThresholdRebuildJobStatus.PROCESSING);
		job.setProcessedItems(40);
		when(rebuildLock.holdForThread(ATHLETE_ID)).thenAnswer(invocation -> {
			job.setStatus(ThresholdRebuildJobStatus.READY);
			return hold;
		});

		service.run(JOB_ID);

		verifyNoInteractions(activityService);
		assertThat(job.getProcessedItems()).isEqualTo(40);
		verify(hold).close();
	}
}
