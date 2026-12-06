package com.cadence.api.athletes;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anySet;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.doAnswer;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

import com.cadence.api.activities.ActivityService;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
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
		service = new ThresholdRebuildJobService(jobRepository, userRepository, activityService, transactionManager,
				true);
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
	}

	@Test
	void aFinishedJobIsNotRunAgain() {
		job.setStatus(ThresholdRebuildJobStatus.READY);

		service.run(JOB_ID);

		org.mockito.Mockito.verifyNoInteractions(activityService);
	}
}
