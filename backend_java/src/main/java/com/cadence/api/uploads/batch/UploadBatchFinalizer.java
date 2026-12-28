package com.cadence.api.uploads.batch;

import com.cadence.api.athletes.ThresholdHistoryService;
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
import com.cadence.api.uploads.UploadStatus;
import com.cadence.api.webhooks.UploadBatchCompletedEvent;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.Comparator;
import java.util.EnumSet;
import java.util.List;
import java.util.Optional;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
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

	private static final Logger log = LoggerFactory.getLogger(UploadBatchFinalizer.class);

	private final UploadRepository uploadRepository;
	private final UploadBatchRepository uploadBatchRepository;
	private final ApplicationEventPublisher eventPublisher;
	private final ThresholdRebuildJobService rebuildJobService;
	private final ActivityRepository activityRepository;

	private final ThresholdHistoryService thresholdHistoryService;

	public UploadBatchFinalizer(UploadRepository uploadRepository, UploadBatchRepository uploadBatchRepository,
			ApplicationEventPublisher eventPublisher, ThresholdRebuildJobService rebuildJobService,
			ActivityRepository activityRepository, ThresholdHistoryService thresholdHistoryService) {
		this.thresholdHistoryService = thresholdHistoryService;
		this.uploadRepository = uploadRepository;
		this.uploadBatchRepository = uploadBatchRepository;
		this.eventPublisher = eventPublisher;
		this.rebuildJobService = rebuildJobService;
		this.activityRepository = activityRepository;
	}

	@Transactional
	public void maybeFinalize(String batchId) {
		long pending = uploadRepository.countByBatchIdAndStatusIn(batchId, List.of(UploadStatus.QUEUED, UploadStatus.PROCESSING));
		if (pending > 0) {
			return;
		}
		// Issue #656: claim the batch with one conditional UPDATE instead of read-check-then-write.
		// Two calls can legitimately overlap - the last two children's jobs finish together, or a
		// job races the staging sweep in UploadService - and the old read-then-write let both
		// through: two queued rebuilds and two upload_batch.completed events. Only the caller
		// whose UPDATE matched a row continues (see UploadBatchRepository.markCompletedIfNotAlready
		// for how the loser is made to match none); if the claim's transaction later rolls back,
		// the claim goes with it and a later call can still finalize the batch.
		if (uploadBatchRepository.markCompletedIfNotAlready(batchId, UploadBatchStatus.COMPLETED, Instant.now()) == 0) {
			return; // no such batch, already completed, or a concurrent call won the claim
		}
		UploadBatch batch = uploadBatchRepository.findById(batchId).orElse(null);
		if (batch == null) {
			return; // unreachable bar a concurrent delete; the claim had matched the row
		}
		try {
			thresholdHistoryService.rerateBatch(batch.getAthlete(),
					new ThresholdHistoryService.FirstMeasurements(batch.getInitialFtp(), batch.getInitialRunPower()));
		}
		catch (RuntimeException e) {
			log.error("Post-batch rating failed for batch {}", batchId, e);
		}
		// Issue #498: runs once for the whole batch, rather than once per marked file (see
		// ParseFileTasklet's own call site, skipped for a batch child precisely so this is the
		// one place it happens).
		if (uploadRepository.existsByBatchIdAndOverlapAction(batchId, OverlapAction.MARKED)) {
			// Issue #653: queued as a ThresholdRebuildJob rather than run here, where it held the
			// finalizer's transaction open for as long as it ran. Issue #656 review (round 2):
			// queue() in this transaction was tried first, to keep the racing loser's row-lock wait
			// off a second pool connection - but a failed save in the caller's transaction marks it
			// rollback-only, the catch swallows the error, and the commit then throws
			// UnexpectedRollbackException, undoing the claim and (from afterJob) the failed
			// upload's FAILED status: the batch stays PROCESSING forever, which is exactly the
			// failure #653 moved this call into queueInOwnTransaction to prevent. Own transaction,
			// own connection: a failure rolls back only the job row and the batch still completes
			// (without its rebuild, logged). The pool concern is bounded in practice -
			// UploadJobLauncher serializes job execution, so at most the staging sweep can race
			// one job's afterJob here; and the savepoint alternative (PROPAGATION_NESTED) shares
			// the Hibernate session, which savepoint rollback does not unwind.
			try {
				queueRebuild(batch, uploadRepository.findByBatchIdWithActivity(batchId));
			}
			catch (RuntimeException e) {
				log.error("Post-batch duplicate recompute failed for batch {} (its uploads are unaffected)", batchId, e);
			}
		}
		eventPublisher.publishEvent(new UploadBatchCompletedEvent(batch.getId(), batch.getAthlete().getId()));
	}

	/** Issue #545: one rebuild from the earliest marked upload's activity date - a duplicate-status
	 * change can only alter the ledger from that date onward. If every marked upload's activity has
	 * since been deleted (shouldn't normally happen) there's no date to start from, so the whole
	 * history is rebuilt, from the athlete's first activity. */
	private void queueRebuild(UploadBatch batch, List<Upload> uploads) {
		Optional<Activity> earliest = uploads.stream()
				.filter(u -> u.getOverlapAction() == OverlapAction.MARKED && u.getActivity() != null)
				.map(Upload::getActivity)
				.min(Comparator.comparing(Activity::getStartDate));
		Activity activity = earliest.orElse(null);
		Optional<LocalDate> fromDate = earliest.map(a -> dateOf(a.getStartDate()))
				.or(() -> activityRepository.findEarliestStartDate(batch.getAthlete().getId()).map(UploadBatchFinalizer::dateOf));
		fromDate.ifPresent(date -> rebuildJobService.queueInOwnTransaction(batch.getAthlete(), activity,
				EnumSet.allOf(ThresholdField.class), date));
	}

	private static LocalDate dateOf(Instant instant) {
		return instant.atZone(ZoneOffset.UTC).toLocalDate();
	}
}
