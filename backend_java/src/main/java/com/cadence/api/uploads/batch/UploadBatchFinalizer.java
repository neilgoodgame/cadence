package com.cadence.api.uploads.batch;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.OverlapAction;
import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdRebuildJobService;
import com.cadence.api.uploads.Upload;
import com.cadence.api.uploads.UploadBatch;
import com.cadence.api.uploads.UploadBatchRepository;
import com.cadence.api.uploads.UploadBatchStatus;
import com.cadence.api.uploads.UploadRepository;
import com.cadence.api.uploads.UploadStatus;
import com.cadence.api.webhooks.UploadBatchCompletedEvent;
import java.time.Instant;
import java.util.Comparator;
import java.util.EnumSet;
import java.util.List;
import org.springframework.context.ApplicationEventPublisher;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Transactional;

/**
 * Marks an {@link UploadBatch} completed once none of its uploads are still queued or
 * processing. Called after every parse job finishes, and once right after staging - a
 * batch whose files all short-circuit at staging (e.g. every one a duplicate) never
 * launches a job, so no job completion would ever settle it.
 */
@Component
public class UploadBatchFinalizer {

	private final UploadRepository uploadRepository;
	private final UploadBatchRepository uploadBatchRepository;
	private final ApplicationEventPublisher eventPublisher;
	private final ThresholdRebuildJobService rebuildJobService;

	public UploadBatchFinalizer(UploadRepository uploadRepository, UploadBatchRepository uploadBatchRepository,
			ApplicationEventPublisher eventPublisher, ThresholdRebuildJobService rebuildJobService) {
		this.uploadRepository = uploadRepository;
		this.uploadBatchRepository = uploadBatchRepository;
		this.eventPublisher = eventPublisher;
		this.rebuildJobService = rebuildJobService;
	}

	@Transactional
	public void maybeFinalize(String batchId) {
		long pending = uploadRepository.countByBatchIdAndStatusIn(batchId, List.of(UploadStatus.QUEUED, UploadStatus.PROCESSING));
		if (pending > 0) {
			return;
		}
		UploadBatch batch = uploadBatchRepository.findById(batchId).orElse(null);
		if (batch == null || batch.getStatus() == UploadBatchStatus.COMPLETED) {
			return;
		}
		// Issue #498: runs once for the whole batch, rather than once per marked file (see
		// ParseFileTasklet's own call site, skipped for a batch child precisely so this is the
		// one place it happens).
		if (uploadRepository.existsByBatchIdAndOverlapAction(batchId, OverlapAction.MARKED)) {
			// Issue #545: one rebuild from the earliest marked upload's activity date - a
			// duplicate-status change can only alter the ledger from that date onward. Issue #653:
			// queued as a ThresholdRebuildJob, started once this transaction commits, rather than
			// run here, where it held the finalizer's transaction open for as long as it ran. No
			// marked upload with an activity (shouldn't happen): nothing changed, nothing queued.
			uploadRepository.findByBatchIdWithActivity(batchId).stream()
					.filter(u -> u.getOverlapAction() == OverlapAction.MARKED && u.getActivity() != null)
					.map(Upload::getActivity)
					.min(Comparator.comparing(Activity::getStartDate))
					.ifPresent(earliest -> rebuildJobService.queue(batch.getAthlete(), earliest,
							EnumSet.allOf(ThresholdField.class),
							earliest.getStartDate().atZone(java.time.ZoneOffset.UTC).toLocalDate()));
		}
		batch.setStatus(UploadBatchStatus.COMPLETED);
		batch.setCompletedAt(Instant.now());
		uploadBatchRepository.save(batch);
		eventPublisher.publishEvent(new UploadBatchCompletedEvent(batch.getId(), batch.getAthlete().getId()));
	}
}
