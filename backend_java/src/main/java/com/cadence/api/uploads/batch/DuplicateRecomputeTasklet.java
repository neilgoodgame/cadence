package com.cadence.api.uploads.batch;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdHistory;
import com.cadence.api.athletes.ThresholdHistoryKind;
import com.cadence.api.athletes.ThresholdHistoryRepository;
import com.cadence.api.athletes.ThresholdRebuildJobService;
import com.cadence.api.uploads.Upload;
import com.cadence.api.uploads.UploadRepository;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.EnumSet;
import java.util.Set;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.batch.core.scope.context.ChunkContext;
import org.springframework.batch.core.step.StepContribution;
import org.springframework.batch.core.step.tasklet.Tasklet;
import org.springframework.batch.infrastructure.repeat.RepeatStatus;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Transactional;

/**
 * Final step of {@code processUploadJob}: after the upload is already READY, rebuilds the
 * threshold ledger (and re-rates TSS) if ingest-time overlap handling marked a duplicate.
 *
 * <p>This used to run inline in {@link ParseFileTasklet}'s transaction, rebuilding every field
 * across the athlete's whole history before the upload even left "queued". Now it (a) runs after
 * the upload is READY, and (b) is scoped: only fields the sport can define (bike: FTP; run:
 * critical run power and threshold pace), and only those where the demoted duplicate is actually
 * a measured ledger source. A duplicate that was never a source can't change any window's winner
 * (the new activity, if it's the demoted side, was already excluded from the ledger by the
 * duplicate filter before {@code thresholdHistoryStep} ran), so nothing needs rebuilding.
 *
 * <p>Issue #653: the rebuild is queued as a {@link com.cadence.api.athletes.ThresholdRebuildJob},
 * as a merge's is (issue #648), rather than run here - inside the step it held a second pooled
 * connection for as long as it ran, which can be minutes. The job replays only from the demoted
 * activity's date onward (issue #545). It is queued in a transaction of its own (see
 * {@link ThresholdRebuildJobService#queueInOwnTransaction}).
 *
 * <p>Failures are logged, not propagated: the upload has already succeeded and a failed job here
 * would make {@link UploadJobExecutionListener} flip it to FAILED.
 */
@Component
public class DuplicateRecomputeTasklet implements Tasklet {

	private static final Logger log = LoggerFactory.getLogger(DuplicateRecomputeTasklet.class);

	private final UploadJobContextRegistry contextRegistry;
	private final UploadRepository uploadRepository;
	private final ThresholdHistoryRepository thresholdHistoryRepository;
	private final ActivityRepository activityRepository;
	private final ThresholdRebuildJobService rebuildJobService;

	public DuplicateRecomputeTasklet(UploadJobContextRegistry contextRegistry, UploadRepository uploadRepository,
			ThresholdHistoryRepository thresholdHistoryRepository, ActivityRepository activityRepository,
			ThresholdRebuildJobService rebuildJobService) {
		this.contextRegistry = contextRegistry;
		this.uploadRepository = uploadRepository;
		this.thresholdHistoryRepository = thresholdHistoryRepository;
		this.activityRepository = activityRepository;
		this.rebuildJobService = rebuildJobService;
	}

	@Override
	@Transactional
	public RepeatStatus execute(StepContribution contribution, ChunkContext chunkContext) {
		String uploadId = chunkContext.getStepContext().getStepExecution().getJobParameters().getString("uploadId");
		UploadJobContext.DuplicateChange change = contextRegistry.forUpload(uploadId).getDuplicateChange();
		if (change == null) {
			return RepeatStatus.FINISHED;
		}
		try {
			Upload upload = uploadRepository.findById(uploadId).orElse(null);
			if (upload == null) {
				return RepeatStatus.FINISHED;
			}
			// A demoted activity deleted in the meantime took its threshold history with it (ON
			// DELETE CASCADE), so there is nothing of its to rebuild.
			Activity demoted = activityRepository.findById(change.demotedActivityId()).orElse(null);
			if (demoted == null) {
				return RepeatStatus.FINISHED;
			}
			Set<ThresholdField> fields = affectedFields(change);
			// Issue #545: the rebuild can start at the demoted activity's own date - its duplicate
			// status is the only thing that changed. No fields: queue() queues nothing.
			LocalDate fromDate = demoted.getStartDate().atZone(ZoneOffset.UTC).toLocalDate();
			// Its own transaction: a failed insert must not mark this step's rollback-only, which would
			// fail the (already READY) upload despite the catch below. The upload and the duplicate
			// mark were committed by earlier steps, so the job can start as soon as it is saved.
			rebuildJobService.queueInOwnTransaction(upload.getAthlete(), demoted, fields, fromDate);
		}
		catch (RuntimeException e) {
			log.error("Post-upload duplicate recompute failed for upload {} (upload itself is unaffected)", uploadId, e);
		}
		return RepeatStatus.FINISHED;
	}

	Set<ThresholdField> affectedFields(UploadJobContext.DuplicateChange change) {
		Set<ThresholdField> candidates = ThresholdField.forSport(change.sport());
		Set<ThresholdField> affected = EnumSet.noneOf(ThresholdField.class);
		if (candidates.isEmpty()) {
			return affected;
		}
		for (ThresholdHistory row : thresholdHistoryRepository.findBySourceActivityId(change.demotedActivityId())) {
			if (row.getKind() == ThresholdHistoryKind.MEASURED && candidates.contains(row.getField())) {
				affected.add(row.getField());
			}
		}
		return affected;
	}
}
