package com.cadence.api.uploads.batch;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.RETURNS_DEEP_STUBS;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdHistory;
import com.cadence.api.athletes.ThresholdHistoryKind;
import com.cadence.api.athletes.ThresholdHistoryRepository;
import com.cadence.api.athletes.ThresholdRebuildJobService;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.uploads.Upload;
import com.cadence.api.uploads.UploadRepository;
import com.cadence.api.users.User;
import java.time.Instant;
import java.time.LocalDate;
import java.util.EnumSet;
import java.util.List;
import java.util.Optional;
import org.junit.jupiter.api.Test;
import org.springframework.batch.core.scope.context.ChunkContext;

class DuplicateRecomputeTaskletTest {

	private final ThresholdHistoryRepository repo = mock(ThresholdHistoryRepository.class);
	private final UploadJobContextRegistry contextRegistry = mock(UploadJobContextRegistry.class);
	private final UploadRepository uploadRepository = mock(UploadRepository.class);
	private final ActivityRepository activityRepository = mock(ActivityRepository.class);
	private final ThresholdRebuildJobService rebuildJobService = mock(ThresholdRebuildJobService.class);
	private final DuplicateRecomputeTasklet tasklet = new DuplicateRecomputeTasklet(contextRegistry, uploadRepository,
			repo, activityRepository, rebuildJobService);

	/** Runs execute() for upload upl_1, whose ingest demoted act_demoted (a run). */
	private void executeWithDemoted(Activity demoted) {
		UploadJobContext context = mock(UploadJobContext.class);
		when(context.getDuplicateChange()).thenReturn(change(Sport.RUN));
		when(contextRegistry.forUpload("upl_1")).thenReturn(context);
		when(uploadRepository.findById("upl_1")).thenReturn(Optional.of(upload));
		when(activityRepository.findById("act_demoted")).thenReturn(Optional.ofNullable(demoted));
		ChunkContext chunk = mock(ChunkContext.class, RETURNS_DEEP_STUBS);
		when(chunk.getStepContext().getStepExecution().getJobParameters().getString("uploadId")).thenReturn("upl_1");
		tasklet.execute(null, chunk);
	}

	private final User athlete = new User();
	private final Upload upload = uploadOf(athlete);

	private static Upload uploadOf(User athlete) {
		Upload upload = new Upload();
		upload.setAthlete(athlete);
		return upload;
	}

	private static ThresholdHistory row(ThresholdField field, ThresholdHistoryKind kind) {
		ThresholdHistory row = new ThresholdHistory();
		row.setField(field);
		row.setKind(kind);
		return row;
	}

	private UploadJobContext.DuplicateChange change(Sport sport) {
		return new UploadJobContext.DuplicateChange("act_demoted", sport);
	}

	@Test
	void duplicateThatNeverDefinedAThresholdAffectsNothing() {
		when(repo.findBySourceActivityId("act_demoted")).thenReturn(List.of());
		assertThat(tasklet.affectedFields(change(Sport.BIKE))).isEmpty();
	}

	@Test
	void onlyFieldsTheDemotedActivityWasAMeasuredSourceForAreRebuilt() {
		when(repo.findBySourceActivityId("act_demoted")).thenReturn(List.of(
				row(ThresholdField.CRITICAL_RUN_POWER, ThresholdHistoryKind.MEASURED),
				row(ThresholdField.THRESHOLD_PACE, ThresholdHistoryKind.MANUAL)));
		assertThat(tasklet.affectedFields(change(Sport.RUN))).containsExactly(ThresholdField.CRITICAL_RUN_POWER);
	}

	@Test
	void fieldsOutsideTheActivitysSportAreIgnoredEvenIfALedgerRowExists() {
		when(repo.findBySourceActivityId("act_demoted"))
				.thenReturn(List.of(row(ThresholdField.FTP, ThresholdHistoryKind.MEASURED)));
		assertThat(tasklet.affectedFields(change(Sport.RUN))).isEmpty();
	}

	@Test
	void sportsWithNoThresholdsNeverTouchTheRepository() {
		assertThat(tasklet.affectedFields(change(Sport.SWIM))).isEmpty();
	}

	@Test
	void queuesARebuildJobOfTheAffectedFieldsFromTheDemotedActivitysDate() {
		// Issue #653: a job, not the inline cascade inside the step's transaction.
		Activity demoted = new Activity();
		demoted.setStartDate(Instant.parse("2026-03-14T07:30:00Z"));
		when(repo.findBySourceActivityId("act_demoted"))
				.thenReturn(List.of(row(ThresholdField.THRESHOLD_PACE, ThresholdHistoryKind.MEASURED)));

		executeWithDemoted(demoted);

		verify(rebuildJobService).queueInOwnTransaction(athlete, demoted, EnumSet.of(ThresholdField.THRESHOLD_PACE),
				LocalDate.of(2026, 3, 14));
	}

	@Test
	void aDemotedActivityDeletedInTheMeantimeQueuesNothing() {
		// Its threshold history went with it (ON DELETE CASCADE): nothing of its to rebuild.
		executeWithDemoted(null);

		verify(rebuildJobService, never()).queueInOwnTransaction(any(), any(), any(), any());
	}
}
