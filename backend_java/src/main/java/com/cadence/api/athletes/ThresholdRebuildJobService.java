package com.cadence.api.athletes;

import com.cadence.api.activities.Activity;
import com.cadence.api.activities.ActivityService;
import com.cadence.api.athletes.dto.ThresholdRebuildJobResponse;
import com.cadence.api.common.error.NotFoundException;
import com.cadence.api.users.User;
import com.cadence.api.users.UserRepository;
import java.time.Instant;
import java.time.LocalDate;
import java.util.Arrays;
import java.util.EnumSet;
import java.util.List;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.Executor;
import java.util.concurrent.Executors;
import java.util.concurrent.locks.ReentrantLock;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.context.event.ApplicationReadyEvent;
import org.springframework.context.event.EventListener;
import org.springframework.stereotype.Service;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.TransactionDefinition;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.transaction.support.TransactionSynchronization;
import org.springframework.transaction.support.TransactionSynchronizationManager;
import org.springframework.transaction.support.TransactionTemplate;

/**
 * Runs the athlete-wide threshold-ledger/TSS rebuild ({@link
 * ActivityService#recomputeAfterDuplicateChange}) as a {@link ThresholdRebuildJob} after the
 * change that needs it has committed, instead of inside that change's request.
 *
 * <p>Why: a merge used to run this rebuild synchronously. From an activity months old it re-reads
 * every later activity's streams, which took about two minutes on staging - past CloudFront's
 * 120s origin timeout - so the merge committed but the browser got a 504. Now the merge commits
 * in seconds and returns the job id; the client either moves on or polls {@code GET
 * /v1/athletes/{id}/threshold-rebuild-jobs/{job_id}} to show a progress bar.
 *
 * <p>Jobs for one athlete run one at a time, in the order they were dispatched, and at most
 * {@link #MAX_CONCURRENT_JOBS} run at once overall. The rebuild itself also takes {@link
 * com.cadence.api.common.AthleteRebuildLock}, so it never overlaps any other rewrite of the same
 * athlete's ledgers or TSS (a manual rebuild, an unmerge's or duplicate change's inline cascade) -
 * it waits for one already running, and those wait briefly for it, then fail with a 409. A job
 * left queued/processing by a restart (a deploy mid-rebuild rolls its transaction back) is picked
 * up again at startup.
 *
 * <p>{@code cadence.threshold-rebuild-jobs.inline=true} runs each job on the committing thread
 * instead of in the background - for tests that assert on the rebuild's effects straight after
 * the call that queued it. Mirrors backend's athletes/threshold_rebuild.py.
 */
@Service
public class ThresholdRebuildJobService {

	private static final Logger log = LoggerFactory.getLogger(ThresholdRebuildJobService.class);

	/** Progress rows are written at most this often (plus on every phase change and at the end
	 * of each phase), so a rebuild over thousands of activities isn't also thousands of commits. */
	private static final long PROGRESS_WRITE_INTERVAL_MS = 1000;

	/** At most this many jobs run at once; the rest wait their turn. Each running job holds one
	 * database connection for its rebuild transaction and briefly takes a second for every
	 * progress write, so an unbounded number (say, every job a restart left unfinished, resumed
	 * together) could drain Hikari's pool and stall ordinary requests. */
	static final int MAX_CONCURRENT_JOBS = 2;

	/** Shown to the athlete; the real cause is logged. An exception message can carry SQL or
	 * internal ids, so it isn't passed through. */
	static final String FAILURE_MESSAGE = "The rebuild failed. Run it again from Preferences > Best efforts.";

	private final ThresholdRebuildJobRepository jobRepository;
	private final UserRepository userRepository;
	private final ActivityService activityService;
	private final TransactionTemplate newTransaction;
	private final boolean inline;
	private final Executor executor = Executors.newFixedThreadPool(MAX_CONCURRENT_JOBS,
			Thread.ofVirtual().name("threshold-rebuild-", 0).factory());
	private final ConcurrentHashMap<String, ReentrantLock> athleteLocks = new ConcurrentHashMap<>();

	public ThresholdRebuildJobService(ThresholdRebuildJobRepository jobRepository, UserRepository userRepository,
			ActivityService activityService, PlatformTransactionManager transactionManager,
			@Value("${cadence.threshold-rebuild-jobs.inline:false}") boolean inline) {
		this.jobRepository = jobRepository;
		this.userRepository = userRepository;
		this.activityService = activityService;
		this.newTransaction = new TransactionTemplate(transactionManager);
		// REQUIRES_NEW: a job dispatched inline runs from an afterCommit callback, where the
		// committed transaction's resources are still bound - a plain REQUIRED would join it and
		// its writes would never be committed.
		this.newTransaction.setPropagationBehavior(TransactionDefinition.PROPAGATION_REQUIRES_NEW);
		this.inline = inline;
	}

	/** Records a queued rebuild of {@code fields} from {@code fromDate} for {@code athlete}, and
	 * starts it once the caller's transaction commits (straight away if there is none). Returns
	 * null, queuing nothing, when {@code fields} is empty - the rebuild would be a no-op. */
	public ThresholdRebuildJob queue(User athlete, Activity activity, Set<ThresholdField> fields, LocalDate fromDate) {
		if (fields.isEmpty()) {
			return null;
		}
		ThresholdRebuildJob job = new ThresholdRebuildJob();
		job.setAthlete(athlete);
		job.setActivity(activity);
		// ThresholdField's declaration order - the order recomputeAfterDuplicateChange rebuilds in.
		job.setFields(Arrays.stream(ThresholdField.values()).filter(fields::contains)
				.map(ThresholdField::wireValue).toList());
		job.setFromDate(fromDate);
		job = jobRepository.save(job);

		String jobId = job.getId();
		if (TransactionSynchronizationManager.isSynchronizationActive()) {
			TransactionSynchronizationManager.registerSynchronization(new TransactionSynchronization() {
				@Override
				public void afterCommit() {
					dispatch(jobId);
				}
			});
		}
		else {
			dispatch(jobId);
		}
		return job;
	}

	@Transactional(readOnly = true)
	public ThresholdRebuildJobResponse getJob(String athleteId, String jobId) {
		return jobRepository.findByIdAndAthleteId(jobId, athleteId).map(ThresholdRebuildJobResponse::from)
				.orElseThrow(() -> new NotFoundException("No such threshold rebuild job."));
	}

	/** Restarts every job a previous process left unfinished. Skipped in inline mode, where there
	 * is no background work to lose and a test database can hold other tests' leftovers. */
	@EventListener(ApplicationReadyEvent.class)
	public void resumeUnfinishedOnStartup() {
		if (!inline) {
			resumeUnfinished();
		}
	}

	void resumeUnfinished() {
		List<ThresholdRebuildJob> unfinished = jobRepository.findByStatusInOrderByCreatedAt(
				EnumSet.of(ThresholdRebuildJobStatus.QUEUED, ThresholdRebuildJobStatus.PROCESSING));
		for (ThresholdRebuildJob job : unfinished) {
			log.info("Resuming threshold rebuild job {} left {} by a previous run", job.getId(),
					job.getStatus().wireValue());
			dispatch(job.getId());
		}
	}

	private void dispatch(String jobId) {
		if (inline) {
			run(jobId);
		}
		else {
			executor.execute(() -> run(jobId));
		}
	}

	void run(String jobId) {
		String athleteId = newTransaction.execute(status -> jobRepository.findById(jobId)
				.map(job -> job.getAthlete().getId()).orElse(null));
		if (athleteId == null) {
			return;
		}
		ReentrantLock lock = athleteLocks.computeIfAbsent(athleteId, id -> new ReentrantLock(true));
		lock.lock();
		try {
			execute(jobId, athleteId);
		}
		finally {
			lock.unlock();
		}
	}

	private record Claimed(Set<ThresholdField> fields, LocalDate fromDate) {
	}

	private void execute(String jobId, String athleteId) {
		Claimed claimed = newTransaction.execute(status -> {
			ThresholdRebuildJob job = jobRepository.findById(jobId).orElse(null);
			if (job == null || job.getStatus().isFinished()) {
				return null;
			}
			job.setStatus(ThresholdRebuildJobStatus.PROCESSING);
			job.setStartedAt(Instant.now());
			job.setPhase(null);
			job.setProcessedItems(0);
			job.setTotalItems(null);
			Set<ThresholdField> fields = EnumSet.noneOf(ThresholdField.class);
			job.getFields().forEach(field -> fields.add(ThresholdField.fromWireValue(field)));
			return new Claimed(fields, job.getFromDate());
		});
		if (claimed == null) {
			return;
		}

		long startedNanos = System.nanoTime();
		log.info("Threshold rebuild job {} started: athlete {}, fields {}, from {}", jobId, athleteId,
				claimed.fields(), claimed.fromDate());
		try {
			ProgressWriter progress = new ProgressWriter(jobId);
			newTransaction.executeWithoutResult(status -> {
				User athlete = userRepository.findById(athleteId)
						.orElseThrow(() -> new NotFoundException("No such athlete."));
				activityService.recomputeAfterDuplicateChange(athlete, claimed.fields(), claimed.fromDate(), progress);
			});
			finish(jobId, ThresholdRebuildJobStatus.READY, "");
			log.info("Threshold rebuild job {} finished in {} ms", jobId, (System.nanoTime() - startedNanos) / 1_000_000);
		}
		catch (RuntimeException e) {
			log.error("Threshold rebuild job {} failed after {} ms", jobId, (System.nanoTime() - startedNanos) / 1_000_000, e);
			finish(jobId, ThresholdRebuildJobStatus.FAILED, FAILURE_MESSAGE);
		}
	}

	private void finish(String jobId, ThresholdRebuildJobStatus status, String errorMessage) {
		newTransaction.executeWithoutResult(tx -> jobRepository.findById(jobId).ifPresent(job -> {
			job.setStatus(status);
			job.setErrorMessage(errorMessage);
			job.setCompletedAt(Instant.now());
		}));
	}

	/** Writes progress in its own transaction, so a poller sees it while the rebuild's own
	 * (much longer) transaction is still open. */
	private final class ProgressWriter implements ActivityService.RebuildProgress {

		private final String jobId;
		private String lastPhase;
		private long lastWriteMillis;

		ProgressWriter(String jobId) {
			this.jobId = jobId;
		}

		@Override
		public void report(String phase, int current, int total) {
			long now = System.currentTimeMillis();
			boolean phaseChanged = !phase.equals(lastPhase);
			if (!phaseChanged && current < total && now - lastWriteMillis < PROGRESS_WRITE_INTERVAL_MS) {
				return;
			}
			lastPhase = phase;
			lastWriteMillis = now;
			newTransaction.executeWithoutResult(tx -> jobRepository.findById(jobId).ifPresent(job -> {
				job.setPhase(phase);
				job.setProcessedItems(current);
				job.setTotalItems(total);
			}));
		}
	}
}
