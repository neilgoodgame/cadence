package com.cadence.api.uploads.batch;

import com.cadence.api.uploads.Upload;
import com.cadence.api.uploads.UploadProcessingException;
import com.cadence.api.uploads.UploadRepository;
import com.cadence.api.uploads.UploadStatus;
import java.time.Instant;
import org.springframework.batch.core.BatchStatus;
import org.springframework.batch.core.job.JobExecution;
import org.springframework.batch.core.listener.JobExecutionListener;
import org.springframework.stereotype.Component;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.TransactionDefinition;
import org.springframework.transaction.support.TransactionTemplate;

/**
 * Sets the terminal {@link Upload} status whether the job succeeded or failed, and - regardless
 * of outcome - checks whether the parent {@link UploadBatch} (if any) is now fully settled.
 * Registered once on the {@code Job}, not per step, so it runs exactly once per file.
 */
@Component
public class UploadJobExecutionListener implements JobExecutionListener {

	private final UploadRepository uploadRepository;
	private final UploadBatchFinalizer batchFinalizer;
	private final UploadJobContextRegistry contextRegistry;
	private final TransactionTemplate ownTransaction;

	public UploadJobExecutionListener(UploadRepository uploadRepository, UploadBatchFinalizer batchFinalizer,
			UploadJobContextRegistry contextRegistry, PlatformTransactionManager transactionManager) {
		this.uploadRepository = uploadRepository;
		this.batchFinalizer = batchFinalizer;
		this.contextRegistry = contextRegistry;
		this.ownTransaction = new TransactionTemplate(transactionManager);
		// REQUIRES_NEW, so the status write commits before maybeFinalize even if a caller ever
		// runs afterJob inside a transaction of its own.
		this.ownTransaction.setPropagationBehavior(TransactionDefinition.PROPAGATION_REQUIRES_NEW);
	}

	@Override
	public void afterJob(JobExecution jobExecution) {
		String uploadId = jobExecution.getJobParameters().getString("uploadId");
		if (uploadId == null) {
			return;
		}
		// Runs exactly once per execution regardless of outcome - the only place every code
		// path (success, failure, or a step throwing before FinalizeUploadTasklet ever runs)
		// is guaranteed to pass through, so it's the one safe place to release this execution's
		// entry from UploadJobContextRegistry without leaking it on a failure path.
		contextRegistry.release(uploadId);
		// Issue #659: the terminal status is committed (its own transaction) before the batch
		// check below, as backend's tasks.process_upload does under autocommit. Written in the
		// same transaction as the check, two children failing together would each count the
		// other as still PROCESSING (its FAILED write not yet committed), both would return
		// early, and with nothing left to settle the batch would stay PROCESSING forever. That
		// can't happen today only because UploadJobLauncher runs one job at a time, so two
		// afterJob calls never overlap; committing first removes the dependency on that. Then
		// whichever call counts last sees both failures and completes the batch, and if both
		// see them, the finalizer's claim (issue #656) still lets only one through.
		String batchId = settleUpload(uploadId, jobExecution);
		if (batchId != null) {
			batchFinalizer.maybeFinalize(batchId);
		}
	}

	/** Writes a failed job's FAILED status and returns the upload's batch id (null for a single
	 * upload, or an upload deleted meanwhile). A successful job's READY status was already
	 * committed by its own step. */
	private String settleUpload(String uploadId, JobExecution jobExecution) {
		return ownTransaction.execute(status -> {
			Upload upload = uploadRepository.findById(uploadId).orElse(null);
			if (upload == null) {
				return null;
			}
			if (jobExecution.getStatus() == BatchStatus.FAILED) {
				Throwable cause = jobExecution.getAllFailureExceptions().stream().findFirst().orElse(null);
				upload.setStatus(UploadStatus.FAILED);
				if (cause instanceof UploadProcessingException upe) {
					upload.setErrorCode(upe.getCode());
					upload.setErrorMessage(upe.getMessage());
				}
				else {
					upload.setErrorCode("corrupt_file");
					upload.setErrorMessage(cause != null ? cause.getMessage() : "Unknown error.");
				}
				upload.setCompletedAt(Instant.now());
				uploadRepository.save(upload);
			}
			return upload.getBatch() == null ? null : upload.getBatch().getId();
		});
	}
}
